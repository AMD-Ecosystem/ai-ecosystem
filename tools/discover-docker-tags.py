#!/usr/bin/env python3
"""Discover published ROCm framework Docker tags on Docker Hub for a given ROCm
release and print candidate YAML blocks matching docs/data/docker-tags/*.yaml.

Usage:
    python3 tools/discover-docker-tags.py --rocm-ver 10.2.0 [options]

This script is read-only: it never modifies docs/data/docker-tags/*.yaml. It
queries Docker Hub's public tag-listing API for each selected framework repo,
matches release tags against the repo's known naming conventions, surfaces any
unmatched tags for manual review (helpful when upstream changes a tag naming
pattern), and prints candidate YAML blocks ready to paste into the
corresponding data file.

Uses only the Python standard library; no third-party packages are required.
"""

import argparse
from collections import defaultdict
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LIST_API = "https://hub.docker.com/v2/repositories/{repo}/tags/"
REQUEST_DELAY = 0.35
USER_AGENT = "rocdoc-update-framework-docker-tags/1.0"

FRAMEWORKS = {
    "pytorch": {
        "repo": "rocm/pytorch",
        "yaml": "docs/data/docker-tags/pytorch.yaml",
    },
    "jax": {
        "repo": "rocm/jax",
        "yaml": "docs/data/docker-tags/jax.yaml",
    },
    "tensorflow": {
        "repo": "rocm/tensorflow",
        "yaml": "docs/data/docker-tags/tensorflow.yaml",
    },
    "vllm": {
        "repo": "rocm/vllm",
        "yaml": "docs/data/docker-tags/vllm.yaml",
    },
    "sglang": {
        "repo": "rocm/sgl-dev",
        "yaml": "docs/data/docker-tags/sglang.yaml",
    },
}

PYTORCH_RE = re.compile(
    r"^rocm(?P<rocm>\d+\.\d+(?:\.\d+)?)_ubuntu(?P<ub>\d+\.\d+)"
    r"_py(?P<py>\d+\.\d+)_pytorch_release_(?P<ver>\d+\.\d+(?:\.\d+)?)$"
)
JAX_NEW_RE = re.compile(
    r"^rocm(?P<rocm>\d+\.\d+(?:\.\d+)?)_ubuntu(?P<ub>\d+\.\d+)"
    r"_py(?P<py>\d+\.\d+)_jax_release_(?P<ver>\d+\.\d+(?:\.\d+)?)$"
)
JAX_OLD_RE = re.compile(
    r"^rocm(?P<rocm>\d+\.\d+(?:\.\d+)?)-jax(?P<ver>\d+\.\d+(?:\.\d+)?)"
    r"-py(?P<py>\d+\.\d+)$"
)
TF_RE = re.compile(
    r"^rocm(?P<rocm>\d+\.\d+(?:\.\d+)?)-ubuntu(?P<ub>\d+\.\d+)"
    r"-py(?P<py>\d+\.\d+)-tf(?P<ver>\d+\.\d+(?:\.\d+)?)$"
)
VLLM_RE = re.compile(
    r"^rocm(?P<rocm>\d+\.\d+(?:\.\d+)?)(?:_(?P<arch>cdna|rdna))?"
    r"_ubuntu(?P<ub>\d+\.\d+)_py(?P<py>\d+\.\d+)"
    r"[_-]pytorch[_-](?P<pt>\d+\.\d+(?:\.\d+)?)"
    r"[_-]vllm[_-](?P<ver>\d+\.\d+(?:\.\d+)?)$"
)
SGLANG_RE = re.compile(
    r"^v(?P<ver>\d+\.\d+\.\d+(?:\.?post\d+)?)-ubuntu(?P<ub>\d+\.\d+)"
    r"-py(?P<py>\d+\.\d+)-rocm(?P<rocm>\d+\.\d+(?:\.\d+)?)$"
)


def human_size(num_bytes):
    if num_bytes is None:
        return "unknown size"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def ver_tuple(ver_str):
    """Sortable version key (newest-first when reversed)."""
    parts = re.findall(r"\d+|[a-zA-Z]+", ver_str)
    out = []
    for p in parts:
        if p.isdigit():
            out.append((1, int(p), ""))
        else:
            out.append((0, 0, p))
    return tuple(out)


def rocm_ver_aliases(rocm_ver):
    """Return acceptable ROCm version tokens in Docker tags (e.g. 10.2.0 -> {'10.2.0', '10.2'})."""
    aliases = {rocm_ver}
    parts = rocm_ver.split(".")
    if len(parts) == 3 and parts[2] == "0":
        aliases.add(f"{parts[0]}.{parts[1]}")
    return aliases


def search_fragments(rocm_ver):
    """Build Docker Hub `name=` search fragments for a ROCm version.

    For X.Y.0, querying `rocmX.Y` returns both `rocmX.Y.0...` and `rocmX.Y-...`
    in a single search; for non-zero patch versions (X.Y.Z), query `rocmX.Y.Z`.
    """
    parts = rocm_ver.split(".")
    if len(parts) == 3 and parts[2] == "0":
        return [f"rocm{parts[0]}.{parts[1]}"]
    return [f"rocm{rocm_ver}"]


def http_get_json(url, retries=3):
    """GET a JSON URL with User-Agent, retry on HTTP 429/5xx. Returns (status, data_or_None)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                wait = 5 * (attempt + 1)
                print(
                    f"  HTTP {e.code} on {url}, waiting {wait}s...",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            return e.code, None
        except urllib.error.URLError as e:
            if attempt + 1 < retries:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"  network error on {url}: {e.reason}", file=sys.stderr)
            return 0, None
    return 429, None


def fetch_matching_tags(repo, rocm_ver, max_pages=10):
    """Fetch Docker Hub tag objects whose name contains a ROCm version fragment."""
    seen = {}
    aliases = rocm_ver_aliases(rocm_ver)
    # Match `rocm<alias>` not immediately followed by a digit or dot-digit
    # (prevents `rocm10.2` from matching `rocm10.20` or `rocm10.2.1` when
    # searching for `10.2.0`).
    alias_re = re.compile(
        r"rocm(?:"
        + "|".join(re.escape(a) for a in sorted(aliases, key=len, reverse=True))
        + r")(?![0-9]|\.\d)"
    )

    for frag in search_fragments(rocm_ver):
        query = urllib.parse.urlencode({"page_size": 100, "name": frag})
        url = f"{LIST_API.format(repo=repo)}?{query}"
        pages = 0
        while url and pages < max_pages:
            status, payload = http_get_json(url)
            if status != 200 or payload is None:
                print(
                    f"  warning: {repo} query failed (HTTP {status})",
                    file=sys.stderr,
                )
                break
            for item in payload.get("results", []) or []:
                name = item.get("name", "")
                if alias_re.search(name):
                    seen[name] = {
                        "name": name,
                        "full_size": item.get("full_size"),
                        "last_updated": (item.get("last_updated") or "")[:10],
                    }
            url = payload.get("next")
            pages += 1
            if url:
                time.sleep(REQUEST_DELAY)
        time.sleep(REQUEST_DELAY)

    return sorted(seen.values(), key=lambda x: x["name"])


def read_yaml_metadata(yaml_path):
    """Extract (dimensions_order, existing_rocm_vers) from a docker-tags YAML file without PyYAML."""
    dims = []
    existing = set()
    if not os.path.exists(yaml_path):
        return dims, existing

    in_dimensions = False
    with open(yaml_path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not line.startswith(" "):
                in_dimensions = stripped == "dimensions:"
                continue
            if in_dimensions:
                m = re.match(r"^\s*-\s+key:\s+['\"]?([^'\"\s#]+)['\"]?", line)
                if m:
                    dims.append(m.group(1))
            m_rel = re.match(r"^\s*-\s+rocm_ver:\s+['\"]?([^'\"\s#]+)['\"]?", line)
            if m_rel:
                existing.add(m_rel.group(1))
    return dims, existing


def classify_framework_tags(fw, repo, tags, rocm_ver, dim_order):
    """Parse discovered tags into structured variants, ambiguities, and unmatched tags."""
    aliases = rocm_ver_aliases(rocm_ver)
    grouped = defaultdict(lambda: defaultdict(list))
    variant_meta = {}
    unmatched = []

    for item in tags:
        name = item["name"]
        full_ref = f"{repo}:{name}"

        if fw == "pytorch":
            m = PYTORCH_RE.match(name)
            if not m or m.group("rocm") not in aliases:
                unmatched.append(item)
                continue
            ver = m.group("ver")
            dim = "py" + m.group("py").replace(".", "")
            grouped[ver][dim].append((full_ref, item))

        elif fw == "jax":
            m = JAX_NEW_RE.match(name) or JAX_OLD_RE.match(name)
            if not m or m.group("rocm") not in aliases:
                unmatched.append(item)
                continue
            ver = m.group("ver")
            dim = "py" + m.group("py").replace(".", "")
            grouped[ver][dim].append((full_ref, item))

        elif fw == "tensorflow":
            m = TF_RE.match(name)
            if not m or m.group("rocm") not in aliases:
                unmatched.append(item)
                continue
            full_ver = m.group("ver")
            parts = full_ver.split(".")
            short_ver = f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else full_ver
            dim = "ub" + m.group("ub").split(".")[0]
            grouped[short_ver][dim].append((full_ref, item))
            if len(parts) >= 3:
                variant_meta[short_ver] = {"display_version": full_ver}

        elif fw == "vllm":
            m = VLLM_RE.match(name)
            if not m or m.group("rocm") not in aliases:
                unmatched.append(item)
                continue
            ver = m.group("ver")
            dim = m.group("arch") or "default"
            grouped[ver][dim].append((full_ref, item))

        elif fw == "sglang":
            m = SGLANG_RE.match(name)
            if not m or m.group("rocm") not in aliases:
                unmatched.append(item)
                continue
            ver = m.group("ver")
            dim = "default"
            grouped[ver][dim].append((full_ref, item))

    variants = []
    ambiguities = []
    for ver in sorted(grouped.keys(), key=ver_tuple, reverse=True):
        dim_map = grouped[ver]
        ordered_dims = [d for d in dim_order if d in dim_map]
        extra_dims = [d for d in sorted(dim_map.keys()) if d not in ordered_dims]
        tags_out = {}
        tag_details = {}
        for dim in ordered_dims + extra_dims:
            candidates = sorted(
                dim_map[dim],
                key=lambda pair: (pair[1]["last_updated"], pair[0]),
                reverse=True,
            )
            if len(candidates) > 1:
                ambiguities.append(
                    f"variant={ver} dim={dim} matched {len(candidates)} tags: "
                    + ", ".join(c[0] for c in candidates)
                )
            tags_out[dim] = candidates[0][0]
            tag_details[dim] = candidates[0][1]

        entry = {"key": ver, "tags": tags_out, "details": tag_details}
        if ver in variant_meta:
            entry.update(variant_meta[ver])
        if extra_dims and dim_order:
            ambiguities.append(
                f"variant={ver} has dimension(s) not declared in YAML `dimensions`: {', '.join(extra_dims)}"
            )
        variants.append(entry)

    return variants, ambiguities, unmatched


def format_yaml_block(fw, rocm_ver, variants):
    """Render a candidate release YAML snippet matching docs/data/docker-tags/<fw>.yaml."""
    lines = [f'  - rocm_ver: "{rocm_ver}"', "    variants:"]
    for v in variants:
        if fw == "vllm":
            lines.append(f'      - vllm_release: "{v["key"]}"')
        elif fw == "sglang":
            ver = v["key"]
            base_ver = re.sub(r"\.?post\d+$", "", ver)
            if base_ver != ver:
                lines.append(
                    f'      - version: "{base_ver}"  # full tag version: {ver}; check sgl-ver selector'
                )
            else:
                lines.append(f'      - version: "{ver}"')
        else:
            lines.append(f'      - version: "{v["key"]}"')
            if "display_version" in v:
                lines.append(f'        display_version: "{v["display_version"]}"')
        lines.append("        tags:")
        for dim, ref in v["tags"].items():
            lines.append(f'          {dim}: "{ref}"')
    return "\n".join(lines)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Discover published ROCm framework Docker tags on Docker Hub and "
            "print candidate YAML snippets for docs/data/docker-tags/*.yaml."
        )
    )
    parser.add_argument(
        "--rocm-ver",
        required=True,
        help="Target ROCm version to search for (e.g. 10.2.0).",
    )
    parser.add_argument(
        "--framework",
        action="append",
        choices=sorted(FRAMEWORKS.keys()),
        help="Framework to query (repeatable; default: all five frameworks).",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Also print every matching Docker Hub tag (including non-release / dev tags).",
    )
    parser.add_argument(
        "--yaml-only",
        action="store_true",
        help="Print only candidate YAML blocks (suppress tag tables and unmatched lists).",
    )
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    selected = args.framework or list(FRAMEWORKS.keys())

    found_any = False
    for fw in selected:
        info = FRAMEWORKS[fw]
        repo = info["repo"]
        yaml_path = info["yaml"]
        dim_order, existing = read_yaml_metadata(yaml_path)

        tags = fetch_matching_tags(repo, args.rocm_ver)
        variants, ambiguities, unmatched = classify_framework_tags(
            fw, repo, tags, args.rocm_ver, dim_order
        )

        status_note = " (already in YAML)" if args.rocm_ver in existing else " (not yet in YAML)"
        print(f"== {fw}: {repo} -> {yaml_path}{status_note} ==")

        if not tags:
            print(f"  No Docker Hub tags found matching ROCm {args.rocm_ver}.")
            print()
            continue

        found_any = True

        if not args.yaml_only:
            if variants:
                print("  Matched release tags:")
                for v in variants:
                    for dim, ref in v["tags"].items():
                        meta = v["details"][dim]
                        size_str = human_size(meta["full_size"])
                        updated = meta["last_updated"] or "unknown"
                        print(f"    [{v['key']} / {dim}] {ref}  ({size_str}, updated {updated})")
            else:
                print("  No tags matched the expected release naming pattern.")

            if ambiguities:
                print("  Ambiguities / notes (review before editing):")
                for note in ambiguities:
                    print(f"    ! {note}")

            if unmatched and (args.raw or not variants):
                print("  Unmatched tags (dev/rc or changed naming pattern):")
                for item in unmatched:
                    size_str = human_size(item["full_size"])
                    updated = item["last_updated"] or "unknown"
                    print(f"    - {repo}:{item['name']}  ({size_str}, updated {updated})")
            elif unmatched:
                print(
                    f"  ({len(unmatched)} other non-release/unmatched tag(s) skipped; pass --raw to list)"
                )

        if variants:
            if not args.yaml_only:
                print("  Candidate YAML:")
            print(format_yaml_block(fw, args.rocm_ver, variants))

        print()

    return 0 if found_any else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
