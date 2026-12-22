#!/usr/bin/env python3
"""Discover published ROCm framework pip wheels and direct .whl URLs from AMD
package repositories (and PyPI for JAX) for a target ROCm release.

Usage:
    python3 tools/discover-wheels.py --rocm-ver 10.2.0 [options]

This script is read-only: it never modifies any RST include files. It inspects
the live PEP 503 package indexes used by the framework and inference install
guides (PyTorch, JAX, TensorFlow, vLLM, ONNX Runtime) and reports:
  - Exact pinned versions matching the target ROCm release
  - Python tag and OS (linux / win) wheel availability
  - Companion `device-*` / `rocm-sdk-device-*` gfx targets available
  - Direct `.whl` URLs (properly URL-encoded) for vLLM

Uses only the Python standard library; no third-party packages are required.
"""

import argparse
from collections import defaultdict
from html.parser import HTMLParser
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "rocdoc-update-framework-wheels/1.0"

DEFAULT_WHL_REPO = "https://stable.repo.amd.com/rocm/whl-next/"
DEFAULT_TF_REPO = "https://rocm.frameworks.amd.com/whl-multi-arch/"
DEFAULT_VLLM_REPO = "https://rocm.frameworks.amd.com/whl-multi-arch/vllm/"
DEFAULT_ORT_REPO = "https://stable.repo.amd.com/rocm/onnxruntime/whl-next/"

LEGACY_7X_WHL_REPO = "https://repo.amd.com/rocm/whl-multi-arch/"
LEGACY_7X_VLLM_REPOS = (
    "https://rocm.frameworks.amd.com/whl-multi-arch/vllm-cdna/",
    "https://rocm.frameworks.amd.com/whl-multi-arch/vllm-rdna/",
)
LEGACY_7X_ORT_REPO = "https://rocm.frameworks.amd.com/whl-multi-arch/"

ALL_FRAMEWORKS = ("pytorch", "jax", "tensorflow", "vllm", "onnxruntime")


def is_legacy_7x(rocm_ver):
    """Return True for ROCm < 10 (e.g. 7.14.x), which uses the legacy whl-multi-arch indexes."""
    m = re.match(r"^(\d+)", rocm_ver.strip())
    return bool(m and int(m.group(1)) < 10)


class SimpleIndexParser(HTMLParser):
    """Extract (href, link_text) pairs from a PEP 503 simple index HTML page."""

    def __init__(self):
        super().__init__()
        self.links = []
        self._href = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            attr_map = dict(attrs)
            if "href" in attr_map:
                self._href = attr_map["href"]
                self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.links.append((self._href, "".join(self._text).strip()))
            self._href = None
            self._text = []


def normalize_pkg(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def ver_tuple(ver_str):
    parts = re.findall(r"\d+|[a-zA-Z]+", ver_str)
    out = []
    for p in parts:
        if p.isdigit():
            out.append((1, int(p), ""))
        else:
            out.append((0, 0, p))
    return tuple(out)


def parse_artifact(filename, expected_norm_pkg=None):
    """Parse a wheel or sdist filename into (dist, version, py_tag, plat_tag) or None."""
    name = urllib.parse.unquote(filename.split("#", 1)[0].split("?", 1)[0])
    name = os.path.basename(name)
    if name.endswith(".whl"):
        parts = name[:-4].split("-")
        if len(parts) not in (5, 6):
            return None
        dist, version = parts[0], parts[1]
        py_tag, plat_tag = parts[-3], parts[-1]
        if expected_norm_pkg and normalize_pkg(dist) != expected_norm_pkg:
            return None
        return (dist, version, py_tag, plat_tag)
    for ext in (".tar.gz", ".zip"):
        if name.endswith(ext):
            stem = name[: -len(ext)]
            if expected_norm_pkg:
                prefix_re = re.escape(expected_norm_pkg).replace(r"\-", "[-_.]")
                m = re.match(rf"^({prefix_re})-(.+)$", stem, re.IGNORECASE)
                if m:
                    return (m.group(1), m.group(2), "sdist", "sdist")
            elif "-" in stem:
                dist, version = stem.rsplit("-", 1)
                return (dist, version, "sdist", "sdist")
    return None


def summarize_py_tags(py_tags):
    cp_nums = []
    other = []
    for tag in sorted(set(py_tags)):
        m = re.fullmatch(r"cp3(\d+)", tag)
        if m:
            cp_nums.append(int(m.group(1)))
        else:
            other.append(tag)
    parts = []
    if len(cp_nums) >= 3 and cp_nums == list(range(min(cp_nums), max(cp_nums) + 1)):
        parts.append(f"cp3{min(cp_nums)}-cp3{max(cp_nums)}")
    else:
        parts.extend(f"cp3{n}" for n in cp_nums)
    parts.extend(other)
    return ",".join(parts) if parts else "-"


def format_os_summary(entries):
    """entries: list of (py_tag, plat_tag) -> 'linux(cp311-cp314), win(cp311-cp314)'."""
    by_os = defaultdict(list)
    for py_tag, plat_tag in entries:
        p = plat_tag.lower()
        if "win" in p:
            by_os["win"].append(py_tag)
        elif "linux" in p:
            by_os["linux"].append(py_tag)
        elif p == "any":
            by_os["any"].append(py_tag)
        else:
            by_os[p].append(py_tag)
    parts = []
    for key in sorted(by_os.keys()):
        if key == "sdist":
            parts.append("sdist")
        else:
            parts.append(f"{key}({summarize_py_tags(by_os[key])})")
    return ", ".join(parts)


class IndexClient:
    def __init__(self):
        self._html_cache = {}
        self._pypi_cache = {}

    def fetch_links(self, url):
        if url in self._html_cache:
            return self._html_cache[url]
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    html = resp.read().decode("utf-8", errors="replace")
                parser = SimpleIndexParser()
                parser.feed(html)
                self._html_cache[url] = (200, parser.links)
                return self._html_cache[url]
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    time.sleep(2 * (attempt + 1))
                    continue
                self._html_cache[url] = (e.code, [])
                return self._html_cache[url]
            except urllib.error.URLError as e:
                if attempt + 1 < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                print(f"  network error fetching {url}: {e.reason}", file=sys.stderr)
                self._html_cache[url] = (0, [])
                return self._html_cache[url]
        self._html_cache[url] = (429, [])
        return self._html_cache[url]

    def fetch_pkg_wheels(self, index_url, pkg):
        norm = normalize_pkg(pkg)
        pkg_url = f"{index_url.rstrip('/')}/{norm}/"
        status, links = self.fetch_links(pkg_url)
        if status != 200:
            return status, pkg_url, []
        wheels = []
        for href, text in links:
            fname = text or href
            parsed = parse_artifact(fname, expected_norm_pkg=norm)
            if parsed is None:
                parsed = parse_artifact(href, expected_norm_pkg=norm)
            if parsed is not None:
                dist, version, py_tag, plat_tag = parsed
                abs_url = urllib.parse.urljoin(pkg_url, href)
                # Ensure '+' in wheel path is URL-encoded as '%2B' for reliable wget/uv/RST links.
                split = urllib.parse.urlsplit(abs_url)
                enc_path = urllib.parse.quote(urllib.parse.unquote(split.path), safe="/:@!$&'()*,;=-._~")
                clean_url = urllib.parse.urlunsplit((split.scheme, split.netloc, enc_path, "", ""))
                wheels.append((version, py_tag, plat_tag, clean_url))
        return 200, pkg_url, wheels

    def fetch_root_packages(self, index_url):
        root_url = f"{index_url.rstrip('/')}/"
        status, links = self.fetch_links(root_url)
        if status != 200:
            return status, []
        pkgs = []
        for href, text in links:
            name = (text or href).strip().strip("/")
            if name and not name.startswith(".."):
                pkgs.append(normalize_pkg(name))
        return 200, sorted(set(pkgs))

    def check_pypi_version(self, pkg, version):
        key = (normalize_pkg(pkg), version)
        if key in self._pypi_cache:
            return self._pypi_cache[key]
        url = f"https://pypi.org/pypi/{key[0]}/{version}/json"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                urls = data.get("urls") or []
                py_tags = []
                for u in urls:
                    parsed = parse_artifact(u.get("filename", ""))
                    if parsed and "linux" in parsed[3].lower():
                        py_tags.append(parsed[2])
                res = (True, summarize_py_tags(py_tags) if py_tags else "sdist/any")
        except urllib.error.HTTPError:
            res = (False, "")
        except urllib.error.URLError:
            res = (None, "network error")
        self._pypi_cache[key] = res
        return res


def group_by_version(wheels, predicate):
    grouped = defaultdict(list)
    for version, py_tag, plat_tag, url in wheels:
        if predicate(version, url):
            grouped[version].append((py_tag, plat_tag, url))
    return grouped


def rocm_local_matches(version, rocm_ver):
    """True if `version` ends with `+rocm<rocm_ver>` or `.rocm<rocm_ver>`."""
    return (
        version.endswith(f"+rocm{rocm_ver}")
        or version.endswith(f".rocm{rocm_ver}")
        or f"+rocm{rocm_ver}." in version
    )


def discover_pytorch(client, rocm_ver, whl_repo, check_devices):
    print(f"== pytorch ({whl_repo}) ==")
    found = False
    for pkg in ("torch", "torchvision", "torchaudio"):
        status, _, wheels = client.fetch_pkg_wheels(whl_repo, pkg)
        if status != 200:
            print(f"  {pkg}: HTTP {status}")
            continue
        matched = group_by_version(wheels, lambda v, _: rocm_local_matches(v, rocm_ver))
        if not matched:
            print(f"  {pkg}: no wheels matching rocm{rocm_ver}")
            continue
        found = True
        print(f"  {pkg}:")
        for ver in sorted(matched.keys(), key=ver_tuple, reverse=True):
            os_info = format_os_summary([(py, plat) for py, plat, _ in matched[ver]])
            print(f"    {ver}  [{os_info}]")

    if check_devices:
        status, root_pkgs = client.fetch_root_packages(whl_repo)
        if status == 200:
            dev_pkgs = [p for p in root_pkgs if p.startswith("amd-torch-device-")]
            if dev_pkgs:
                # Map torch version -> {os -> [device_extra, ...]}
                ver_devices = defaultdict(lambda: defaultdict(list))
                for dp in dev_pkgs:
                    extra = dp[len("amd-torch-"):]  # e.g. device-gfx950 or device-all
                    st, _, dwheels = client.fetch_pkg_wheels(whl_repo, dp)
                    if st != 200:
                        continue
                    dmatched = group_by_version(
                        dwheels, lambda v, _: rocm_local_matches(v, rocm_ver)
                    )
                    for ver, entries in dmatched.items():
                        plats = {p.lower() for _, p, _ in entries}
                        if any("linux" in p or p == "any" for p in plats):
                            ver_devices[ver]["linux"].append(extra)
                        if any("win" in p or p == "any" for p in plats):
                            ver_devices[ver]["win"].append(extra)
                if ver_devices:
                    print("  torch device extras (amd-torch-device-*):")
                    for ver in sorted(ver_devices.keys(), key=ver_tuple, reverse=True):
                        for os_name in sorted(ver_devices[ver].keys()):
                            extras = ", ".join(sorted(ver_devices[ver][os_name]))
                            print(f"    {ver} ({os_name}): {extras}")
    print()
    return found


def discover_jax(client, rocm_ver, whl_repo, check_devices, check_pypi):
    print(f"== jax ({whl_repo}) ==")
    found = False

    # 1. Check rocm metapackage & rocm-sdk-device-* targets
    status, _, rocm_wheels = client.fetch_pkg_wheels(whl_repo, "rocm")
    if status == 200:
        matched_rocm = group_by_version(rocm_wheels, lambda v, _: v == rocm_ver)
        if matched_rocm:
            found = True
            os_info = format_os_summary([(py, plat) for py, plat, _ in matched_rocm[rocm_ver]])
            print(f"  rocm=={rocm_ver}  [{os_info}]")
        else:
            print(f"  rocm: no wheel matching =={rocm_ver}")
    else:
        print(f"  rocm: HTTP {status}")

    status, root_pkgs = client.fetch_root_packages(whl_repo)
    if status == 200:
        if check_devices:
            sdk_devs = [p for p in root_pkgs if p.startswith("rocm-sdk-device-")]
            avail_linux = []
            for dp in sdk_devs:
                st, _, dwheels = client.fetch_pkg_wheels(whl_repo, dp)
                if st == 200 and any(
                    v == rocm_ver and ("linux" in p.lower() or p.lower() == "any")
                    for v, _, p, _ in dwheels
                ):
                    avail_linux.append(dp[len("rocm-sdk-"):])
            if avail_linux:
                print(f"  rocm-sdk device extras (linux): {', '.join(sorted(avail_linux))}")

        # 2. Discover jax-rocm*-plugin and jax-rocm*-pjrt dynamically
        jax_pkgs = [
            p for p in root_pkgs if re.fullmatch(r"jax-rocm\d+-(?:plugin|pjrt)", p)
        ]
        # Prefer the major version matching rocm_ver first.
        major = rocm_ver.split(".")[0]
        jax_pkgs.sort(key=lambda p: (0 if f"rocm{major}-" in p else 1, p))

        base_versions = set()
        for jp in jax_pkgs:
            st, _, jwheels = client.fetch_pkg_wheels(whl_repo, jp)
            if st != 200:
                continue
            matched = group_by_version(jwheels, lambda v, _: rocm_local_matches(v, rocm_ver))
            if not matched:
                continue
            found = True
            print(f"  {jp}:")
            for ver in sorted(matched.keys(), key=ver_tuple, reverse=True):
                os_info = format_os_summary([(py, plat) for py, plat, _ in matched[ver]])
                print(f"    {ver}  [{os_info}]")
                base_versions.add(ver.split("+", 1)[0])

        if check_pypi and base_versions:
            print("  PyPI matching jax / jaxlib:")
            for bv in sorted(base_versions, key=ver_tuple, reverse=True):
                j_ok, j_info = client.check_pypi_version("jax", bv)
                jl_ok, jl_info = client.check_pypi_version("jaxlib", bv)
                j_str = f"OK ({j_info})" if j_ok else ("MISSING" if j_ok is False else "ERR")
                jl_str = f"OK ({jl_info})" if jl_ok else ("MISSING" if jl_ok is False else "ERR")
                print(f"    {bv}: jax={j_str}, jaxlib={jl_str}")
    print()
    return found


def discover_tensorflow(client, rocm_ver, tf_repo):
    print(f"== tensorflow ({tf_repo}) ==")
    status, _, wheels = client.fetch_pkg_wheels(tf_repo, "tensorflow-rocm")
    if status != 200:
        print(f"  tensorflow-rocm: HTTP {status}\n")
        return False
    matched = group_by_version(wheels, lambda v, _: rocm_local_matches(v, rocm_ver))
    if not matched:
        print(f"  tensorflow-rocm: no wheels matching rocm{rocm_ver}\n")
        return False
    print("  tensorflow-rocm:")
    for ver in sorted(matched.keys(), key=ver_tuple, reverse=True):
        os_info = format_os_summary([(py, plat) for py, plat, _ in matched[ver]])
        print(f"    {ver}  [{os_info}]")
    print()
    return True


def discover_vllm(client, rocm_ver, vllm_repo):
    print(f"== vllm ({vllm_repo}) ==")
    found = False
    parts = rocm_ver.split(".")
    # vLLM wheel filenames encode ROCm 10.2.0 as `rocm102` (or `rocm10.2.0` / `rocm7141`).
    compact_xy = f"rocm{parts[0]}{parts[1]}" if len(parts) >= 2 else f"rocm{rocm_ver}"
    compact_xyz = f"rocm{''.join(parts)}"
    rocm_tokens = {f"rocm{rocm_ver}", compact_xyz}
    if len(parts) == 3 and parts[2] == "0":
        rocm_tokens.add(compact_xy)
    tok_re = re.compile(
        r"(?:^|[.+_-])(?:" + "|".join(re.escape(t) for t in sorted(rocm_tokens, key=len, reverse=True)) + r")(?=$|[.+_-])"
    )

    status, _, vwheels = client.fetch_pkg_wheels(vllm_repo, "vllm")
    if status == 200:
        matched = [
            (v, py, plat, url)
            for v, py, plat, url in vwheels
            if tok_re.search(v)
        ]
        if matched:
            found = True
            matched.sort(key=lambda x: ver_tuple(x[0]), reverse=True)
            print("  vllm direct wheel URLs:")
            for v, py, plat, url in matched:
                print(f"    {v}  [{py}; {plat}]")
                print(f"      {url}")
        else:
            print(f"  vllm: no wheels matching {sorted(rocm_tokens)}")
            if vwheels:
                recent = sorted(vwheels, key=lambda x: ver_tuple(x[0]), reverse=True)[:5]
                print("  latest available vllm wheels in index:")
                for v, py, plat, url in recent:
                    print(f"    - {v}  [{py}; {plat}]  {url}")
    else:
        print(f"  vllm: HTTP {status}")

    # Companion packages in vllm index (not always tagged with rocm_ver; show latest 5 each)
    for comp in ("flash-attn", "amd-aiter", "triton"):
        st, _, cwheels = client.fetch_pkg_wheels(vllm_repo, comp)
        if st != 200:
            print(f"  {comp}: HTTP {st}")
            continue
        by_ver = defaultdict(list)
        for v, py, plat, _ in cwheels:
            by_ver[v].append((py, plat))
        latest = sorted(by_ver.keys(), key=ver_tuple, reverse=True)[:5]
        if latest:
            print(f"  {comp} (latest {len(latest)} in vllm index):")
            for ver in latest:
                print(f"    {ver}  [{format_os_summary(by_ver[ver])}]")
    print()
    return found


def discover_onnxruntime(client, rocm_ver, ort_repo, pkg_name="onnxruntime-ep-migraphx", show_urls=False):
    print(f"== onnxruntime ({ort_repo}) ==")
    status, _, wheels = client.fetch_pkg_wheels(ort_repo, pkg_name)
    if status != 200:
        print(f"  {pkg_name}: HTTP {status}\n")
        return False
    matched = group_by_version(wheels, lambda v, _: rocm_local_matches(v, rocm_ver))
    if not matched:
        print(f"  {pkg_name}: no wheels matching rocm{rocm_ver}")
        all_vers = sorted({v for v, _, _, _ in wheels}, key=ver_tuple, reverse=True)[:5]
        if all_vers:
            print(f"  latest available: {', '.join(all_vers)}")
        print()
        return False
    print(f"  {pkg_name}:")
    for ver in sorted(matched.keys(), key=ver_tuple, reverse=True):
        os_info = format_os_summary([(py, plat) for py, plat, _ in matched[ver]])
        print(f"    {ver}  [{os_info}]")
        if show_urls:
            for py, plat, url in sorted(matched[ver], key=lambda x: (x[0], x[1])):
                print(f"      [{py}; {plat}] {url}")
    print()
    return True


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Discover published ROCm framework pip wheels and direct .whl URLs "
            "from AMD package indexes for a target ROCm release."
        )
    )
    parser.add_argument(
        "--rocm-ver",
        required=True,
        help="Target ROCm version to search for (e.g. 10.2.0 or 7.14.2).",
    )
    parser.add_argument(
        "--framework",
        action="append",
        choices=ALL_FRAMEWORKS,
        help="Framework to query (repeatable; default: all five frameworks).",
    )
    parser.add_argument(
        "--whl-repo",
        default=None,
        help=(
            "Override PyTorch/JAX wheel repo URL "
            f"(default: {DEFAULT_WHL_REPO} for ROCm 10+, {LEGACY_7X_WHL_REPO} for ROCm <10)."
        ),
    )
    parser.add_argument(
        "--tf-repo",
        default=None,
        help=f"Override TensorFlow wheel repo URL (default: {DEFAULT_TF_REPO}).",
    )
    parser.add_argument(
        "--vllm-repo",
        action="append",
        default=None,
        help=(
            "Override vLLM wheel repo URL (repeatable; default: "
            f"{DEFAULT_VLLM_REPO} for ROCm 10+, CDNA+RDNA split repos for ROCm <10)."
        ),
    )
    parser.add_argument(
        "--ort-repo",
        default=None,
        help=(
            "Override ONNX Runtime wheel repo URL "
            f"(default: {DEFAULT_ORT_REPO} for ROCm 10+, {LEGACY_7X_ORT_REPO} for ROCm <10)."
        ),
    )
    parser.add_argument(
        "--no-devices",
        action="store_true",
        help="Skip scanning companion amd-torch-device-* / rocm-sdk-device-* packages.",
    )
    parser.add_argument(
        "--no-pypi",
        action="store_true",
        help="Skip PyPI verification for JAX / jaxlib.",
    )
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    selected = args.framework or list(ALL_FRAMEWORKS)
    legacy = is_legacy_7x(args.rocm_ver)

    whl_repo = args.whl_repo or (LEGACY_7X_WHL_REPO if legacy else DEFAULT_WHL_REPO)
    tf_repo = args.tf_repo or DEFAULT_TF_REPO
    vllm_repos = args.vllm_repo or (LEGACY_7X_VLLM_REPOS if legacy else (DEFAULT_VLLM_REPO,))
    ort_repo = args.ort_repo or (LEGACY_7X_ORT_REPO if legacy else DEFAULT_ORT_REPO)
    ort_pkg = "onnxruntime-migraphx" if legacy and not args.ort_repo else "onnxruntime-ep-migraphx"

    client = IndexClient()

    found_any = False
    for fw in selected:
        if fw == "pytorch":
            found_any |= discover_pytorch(
                client, args.rocm_ver, whl_repo, not args.no_devices
            )
        elif fw == "jax":
            found_any |= discover_jax(
                client, args.rocm_ver, whl_repo, not args.no_devices, not args.no_pypi
            )
        elif fw == "tensorflow":
            found_any |= discover_tensorflow(client, args.rocm_ver, tf_repo)
        elif fw == "vllm":
            for vr in vllm_repos:
                found_any |= discover_vllm(client, args.rocm_ver, vr)
        elif fw == "onnxruntime":
            found_any |= discover_onnxruntime(
                client, args.rocm_ver, ort_repo, pkg_name=ort_pkg, show_urls=legacy
            )

    return 0 if found_any else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
