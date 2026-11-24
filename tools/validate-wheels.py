#!/usr/bin/env python3
"""Validate pinned pip wheels, direct .whl URLs, and tarball URLs in the
framework/inference install guides against the AMD package repositories (and
PyPI for plain PyPI pins).

Usage:
    tools/validate-wheels.py [options] [file_or_dir ...]

With no positional arguments, validates every:
  - docs/frameworks/*/include/*-pip-install.rst
  - docs/inference/include/*/*-pip-install.rst
  - docs/inference/include/*/*-tar-install.rst

For each file, the script expands RST `.. |ALIAS| replace::` substitutions,
tracks active `.. selected::` context (ROCm version, OS, device/gfx, framework
version), and checks:
  1. Direct artifact URLs (`https://.../*.whl`, `https://.../*.tar.gz`) via
     HTTP HEAD, reporting the file size on 200 and listing sibling files from
     the parent index directory on 404.
  2. Pinned PEP 503 index requirements (`--index-url` / `--extra-index-url`
     with `"pkg[extras]==version"`) against `<index>/<normalized-pkg>/`,
     verifying version and OS-platform wheel availability (Linux vs Windows),
     and also checking `device-gfx*` / `libraries` companion packages.
  3. Plain PyPI pinned requirements (e.g. `jax==...`, `jaxlib==...`,
     `tensorizer==...`) against PyPI's JSON API (disable with `--no-pypi`).

Uses only the Python standard library; no third-party packages are required.
Exit status is non-zero if any artifact fails to resolve.
"""

import argparse
import glob
from html.parser import HTMLParser
import json
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "rocdoc-validate-framework-wheels/1.0"

DEFAULT_PATTERNS = (
    "docs/frameworks/*/include/*-pip-install.rst",
    "docs/inference/include/*/*-pip-install.rst",
    "docs/inference/include/*/*-tar-install.rst",
)

SUBST_DEF_RE = re.compile(r"^\.\.\s+\|([A-Za-z0-9_.-]+)\|\s+replace::\s+(.*?)\s*$")
SUBST_USE_RE = re.compile(r"\|([A-Za-z0-9_.-]+)\|")
DIRECTIVE_RE = re.compile(r"^(\s*)\.\.\s+([a-zA-Z0-9_-]+)::\s*(.*?)\s*$")
REQ_PIN_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([A-Za-z0-9._,-]+)\])?==([^\s;]+)$"
)
DIRECT_ARTIFACT_RE = re.compile(
    r"^https?://\S+\.(?:whl|tar\.gz|tgz|zip)(?:[?#]\S*)?$", re.IGNORECASE
)

# Map (normalized_base_pkg, extra_name) -> companion package name in the same index.
DEVICE_EXTRA_PREFIX = {
    "torch": "amd-torch-",
    "torchvision": "amd-torchvision-",
    "rocm": "rocm-sdk-",
}


class SimpleIndexParser(HTMLParser):
    """Extract (href, link_text) pairs from a PEP 503 simple index HTML page."""

    def __init__(self):
        super().__init__()
        self.links = []
        self._href = None
        self._text_parts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            attr_map = dict(attrs)
            if "href" in attr_map:
                self._href = attr_map["href"]
                self._text_parts = []

    def handle_data(self, data):
        if self._href is not None:
            self._text_parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            text = "".join(self._text_parts).strip()
            self.links.append((self._href, text))
            self._href = None
            self._text_parts = []


def normalize_pkg(name):
    """PEP 503 package name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


def human_size(num_bytes):
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def parse_artifact_filename(filename, expected_norm_pkg=None):
    """Parse a wheel or sdist filename into (version, py_tag, plat_tag) or None."""
    name = urllib.parse.unquote(filename.split("#", 1)[0].split("?", 1)[0])
    name = os.path.basename(name)

    if name.endswith(".whl"):
        stem = name[:-4]
        parts = stem.split("-")
        # PEP 427: {dist}-{version}(-{build})?-{py}-{abi}-{plat}
        if len(parts) not in (5, 6):
            return None
        dist, version = parts[0], parts[1]
        py_tag, plat_tag = parts[-3], parts[-1]
        if expected_norm_pkg and normalize_pkg(dist) != expected_norm_pkg:
            return None
        return (version, py_tag, plat_tag)

    for ext in (".tar.gz", ".zip"):
        if name.endswith(ext):
            stem = name[: -len(ext)]
            if expected_norm_pkg:
                # Match normalized prefix followed by '-' or '_' and version.
                prefix_re = re.escape(expected_norm_pkg).replace(r"\-", "[-_.]")
                m = re.match(rf"^{prefix_re}-(.+)$", stem, re.IGNORECASE)
                if m:
                    return (m.group(1), "sdist", "sdist")
            elif "-" in stem:
                _, version = stem.rsplit("-", 1)
                return (version, "sdist", "sdist")
    return None


def matches_version(candidate, target):
    """PEP 440 `==` matching: a public target (no '+local') matches candidate+local."""
    if candidate == target:
        return True
    if "+" not in target and candidate.startswith(target + "+"):
        return True
    return False


def matches_os(plat_tag, os_filter):
    if not os_filter:
        return True
    plat = plat_tag.lower()
    if plat in ("any", "sdist"):
        return True
    if os_filter == "windows":
        return "win" in plat
    if os_filter == "linux":
        return "linux" in plat
    return True


def summarize_artifacts(artifacts):
    """Format a compact summary like 'cp311-cp314, linux' or 'py3, linux/win'."""
    py_tags = sorted({a[1] for a in artifacts})
    plats = set()
    for _, _, plat in artifacts:
        p = plat.lower()
        if p == "sdist":
            plats.add("sdist")
        elif "win" in p:
            plats.add("win")
        elif "linux" in p:
            plats.add("linux")
        elif p == "any":
            plats.add("any")
        else:
            plats.add(p)

    # Compact contiguous cp3XX tags when there are 3+.
    cp_nums = []
    other_py = []
    for tag in py_tags:
        m = re.fullmatch(r"cp3(\d+)", tag)
        if m:
            cp_nums.append(int(m.group(1)))
        else:
            other_py.append(tag)
    py_parts = []
    if len(cp_nums) >= 3 and cp_nums == list(range(min(cp_nums), max(cp_nums) + 1)):
        py_parts.append(f"cp3{min(cp_nums)}-cp3{max(cp_nums)}")
    else:
        py_parts.extend(f"cp3{n}" for n in cp_nums)
    py_parts.extend(other_py)

    plat_str = "/".join(sorted(plats))
    if py_parts == ["sdist"]:
        return "sdist"
    return f"{','.join(py_parts)}; {plat_str}"


def format_context(ctx_list):
    """Build a short human-readable context string from active `.. selected::` expressions."""
    if not ctx_list:
        return ""
    return " ".join(ctx_list)


def extract_context_fields(ctx_list):
    """Extract (rocm_vers, os_filter) from active `.. selected::` expressions."""
    rocm_vers = set()
    os_vals = set()
    for expr in ctx_list:
        for tok in expr.split():
            if tok.startswith("rocm-ver="):
                rocm_vers.add(tok.split("=", 1)[1])
            elif tok.startswith("os="):
                os_vals.add(tok.split("=", 1)[1])
    os_filter = None
    if len(os_vals) == 1:
        val = next(iter(os_vals))
        if val in ("linux", "windows"):
            os_filter = val
    return rocm_vers, os_filter


def parse_rst_file(path):
    """Parse an RST include file and return a list of check items.

    Each item is a dict with:
      kind: 'index_req' | 'pypi_req' | 'direct_url' | 'malformed'
      line: 1-based line number
      context: str (active selected conditions)
      rocm_vers: set[str]
      os_filter: 'linux' | 'windows' | None
      ... plus kind-specific fields.
    """
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()

    # Pass 1: collect substitution definitions.
    substs = {}
    for raw in lines:
        m = SUBST_DEF_RE.match(raw)
        if m:
            substs[m.group(1)] = m.group(2)

    # Infer file-level ROCm version fallback from filename (e.g. rocm10.2.0-pip-install.rst).
    file_rocm_m = re.search(r"rocm(\d+\.\d+\.\d+)", os.path.basename(path))
    file_rocm_ver = file_rocm_m.group(1) if file_rocm_m else None

    # Pass 2: walk lines tracking `.. selected::` scopes and `.. code-block::` blocks.
    items = []
    sel_stack = []  # list of (indent, expr)
    i = 0
    n = len(lines)

    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped:
            i += 1
            continue

        indent = len(raw) - len(raw.lstrip(" "))
        # Pop any `.. selected::` scopes that have ended.
        while sel_stack and indent <= sel_stack[-1][0]:
            sel_stack.pop()

        dm = DIRECTIVE_RE.match(raw)
        if dm:
            d_indent = len(dm.group(1))
            d_name = dm.group(2)
            d_arg = dm.group(3)

            if d_name == "selected":
                sel_stack.append((d_indent, d_arg))
                i += 1
                continue

            if d_name == "code-block":
                lang = d_arg.lower()
                block_start = i + 1
                i += 1
                use_subst = False
                # Consume directive options (indented more than directive, starting with ':').
                while i < n:
                    opt_raw = lines[i]
                    opt_s = opt_raw.strip()
                    if not opt_s:
                        i += 1
                        break
                    opt_indent = len(opt_raw) - len(opt_raw.lstrip(" "))
                    if opt_indent > d_indent and opt_s.startswith(":"):
                        if opt_s == ":substitutions:":
                            use_subst = True
                        i += 1
                        continue
                    break

                # Collect code block body lines.
                body = []  # list of (1-based line_no, text)
                while i < n:
                    b_raw = lines[i]
                    b_s = b_raw.strip()
                    if not b_s:
                        body.append((i + 1, ""))
                        i += 1
                        continue
                    b_indent = len(b_raw) - len(b_raw.lstrip(" "))
                    if b_indent <= d_indent:
                        break
                    body.append((i + 1, b_raw.rstrip("\r\n")))
                    i += 1

                if lang in ("bash", "sh", "shell", "bat", "powershell", ""):
                    ctx_list = [expr for _, expr in sel_stack]
                    rocm_vers, os_filter = extract_context_fields(ctx_list)
                    if not rocm_vers and file_rocm_ver:
                        rocm_vers = {file_rocm_ver}
                    ctx_str = format_context(ctx_list)
                    items.extend(
                        extract_commands_from_code_block(
                            body,
                            substs,
                            use_subst,
                            ctx_str,
                            rocm_vers,
                            os_filter,
                            block_start,
                        )
                    )
                continue

        i += 1

    return items


def expand_substitutions(text, substs):
    """Expand |NAME| occurrences present in substs; return (expanded, unresolved_names)."""
    unresolved = []

    def repl(match):
        key = match.group(1)
        if key in substs:
            return substs[key]
        unresolved.append(key)
        return match.group(0)

    expanded = SUBST_USE_RE.sub(repl, text)
    return expanded, unresolved


def extract_commands_from_code_block(
    body, substs, use_subst, ctx_str, rocm_vers, os_filter, block_start
):
    """Join continuation lines and extract pip/uv/wget/curl artifact checks."""
    items = []
    # Join backslash-continued lines; skip heredocs (e.g. `cat > overrides.txt <<'EOF'`).
    commands = []  # list of (line_no, command_str)
    cur_line = None
    cur_parts = []
    heredoc_delim = None

    for line_no, raw in body:
        s = raw.strip()
        if heredoc_delim is not None:
            if s == heredoc_delim:
                heredoc_delim = None
            continue

        if not s or s.startswith("#"):
            if cur_parts:
                commands.append((cur_line, " ".join(cur_parts)))
                cur_parts = []
                cur_line = None
            continue

        # Detect heredoc start on a standalone command (skip its body).
        hd = re.search(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?\s*$", s)
        if hd and not cur_parts:
            heredoc_delim = hd.group(1)
            continue

        if cur_line is None:
            cur_line = line_no

        if s.endswith("\\"):
            cur_parts.append(s[:-1].rstrip())
        else:
            cur_parts.append(s)
            commands.append((cur_line, " ".join(cur_parts)))
            cur_parts = []
            cur_line = None

    if cur_parts:
        commands.append((cur_line, " ".join(cur_parts)))

    for line_no, cmd in commands:
        if use_subst:
            cmd, unresolved = expand_substitutions(cmd, substs)
            for key in unresolved:
                # Ignore shell pipes that aren't substitution tokens; SUBST_USE_RE only matches |WORD|.
                items.append(
                    {
                        "kind": "malformed",
                        "line": line_no,
                        "context": ctx_str,
                        "rocm_vers": rocm_vers,
                        "os_filter": os_filter,
                        "detail": f"unresolved substitution |{key}| in command: {cmd}",
                    }
                )
        elif any(f"|{k}|" in cmd for k in substs):
            # Defined substitution used in a block missing `:substitutions:`.
            matched_keys = [k for k in substs if f"|{k}|" in cmd]
            items.append(
                {
                    "kind": "malformed",
                    "line": line_no,
                    "context": ctx_str,
                    "rocm_vers": rocm_vers,
                    "os_filter": os_filter,
                    "detail": (
                        f"substitution |{matched_keys[0]}| used without "
                        f"`:substitutions:` on code-block (line {block_start})"
                    ),
                }
            )
            cmd, _ = expand_substitutions(cmd, substs)

        try:
            tokens = shlex.split(cmd, posix=True)
        except ValueError:
            tokens = cmd.split()

        if not tokens:
            continue

        # Handle `wget <url>` / `curl ... <url>`
        if tokens[0] in ("wget", "curl"):
            for tok in tokens[1:]:
                if DIRECT_ARTIFACT_RE.match(tok):
                    items.append(
                        {
                            "kind": "direct_url",
                            "line": line_no,
                            "context": ctx_str,
                            "rocm_vers": rocm_vers,
                            "os_filter": os_filter,
                            "url": tok,
                        }
                    )
            continue

        # Detect pip / uv pip install invocations.
        install_idx = find_pip_install_args(tokens)
        if install_idx is None:
            continue

        args = tokens[install_idx:]
        index_url = None
        extra_index_urls = []
        positionals = []

        j = 0
        while j < len(args):
            tok = args[j]
            if tok in ("--index-url", "-i") and j + 1 < len(args):
                index_url = args[j + 1]
                j += 2
            elif tok.startswith("--index-url="):
                index_url = tok.split("=", 1)[1]
                j += 1
            elif tok == "--extra-index-url" and j + 1 < len(args):
                extra_index_urls.append(args[j + 1])
                j += 2
            elif tok.startswith("--extra-index-url="):
                extra_index_urls.append(tok.split("=", 1)[1])
                j += 1
            elif tok in (
                "--override",
                "-r",
                "--requirement",
                "-c",
                "--constraint",
                "-f",
                "--find-links",
                "--python",
                "-p",
                "--target",
                "-t",
            ) and j + 1 < len(args):
                j += 2
            elif tok.startswith("-"):
                j += 1
            else:
                positionals.append(tok)
                j += 1

        for arg in positionals:
            if DIRECT_ARTIFACT_RE.match(arg):
                items.append(
                    {
                        "kind": "direct_url",
                        "line": line_no,
                        "context": ctx_str,
                        "rocm_vers": rocm_vers,
                        "os_filter": os_filter,
                        "url": arg,
                    }
                )
                continue

            m = REQ_PIN_RE.match(arg)
            if not m:
                continue

            pkg = m.group(1)
            extras = [e.strip() for e in m.group(2).split(",") if e.strip()] if m.group(2) else []
            version = m.group(3)

            if index_url:
                items.append(
                    {
                        "kind": "index_req",
                        "line": line_no,
                        "context": ctx_str,
                        "rocm_vers": rocm_vers,
                        "os_filter": os_filter,
                        "index_url": index_url,
                        "is_extra_index": False,
                        "pkg": pkg,
                        "extras": extras,
                        "version": version,
                    }
                )
            elif extra_index_urls:
                items.append(
                    {
                        "kind": "index_req",
                        "line": line_no,
                        "context": ctx_str,
                        "rocm_vers": rocm_vers,
                        "os_filter": os_filter,
                        "index_url": extra_index_urls[0],
                        "is_extra_index": True,
                        "pkg": pkg,
                        "extras": extras,
                        "version": version,
                    }
                )
            else:
                items.append(
                    {
                        "kind": "pypi_req",
                        "line": line_no,
                        "context": ctx_str,
                        "rocm_vers": rocm_vers,
                        "os_filter": os_filter,
                        "pkg": pkg,
                        "extras": extras,
                        "version": version,
                    }
                )

    return items


def find_pip_install_args(tokens):
    """Return index of first arg after `install` for pip / uv pip commands, or None."""
    # e.g. python -m pip install ..., python3 -m pip install ..., py -3.12 -m pip install ...
    # e.g. pip install ..., pip3 install ..., uv pip install ...
    if len(tokens) >= 2 and tokens[0] in ("pip", "pip3") and tokens[1] == "install":
        return 2
    if len(tokens) >= 3 and tokens[0] == "uv" and tokens[1] == "pip" and tokens[2] == "install":
        return 3
    if tokens[0] in ("python", "python3", "py") or tokens[0].startswith("python3."):
        for idx in range(1, len(tokens) - 2):
            if tokens[idx] == "-m" and tokens[idx + 1] == "pip" and tokens[idx + 2] == "install":
                return idx + 3
    return None


class RepoClient:
    """Cached HTTP client for PEP 503 indexes, direct artifact HEAD checks, and PyPI."""

    def __init__(self, timeout=15, retries=3):
        self.timeout = timeout
        self.retries = retries
        self._index_cache = {}  # (index_url, norm_pkg) -> (status, parsed_artifacts)
        self._dir_cache = {}  # dir_url -> list[str]
        self._url_cache = {}  # url -> (status, size_or_None)
        self._pypi_cache = {}  # (norm_pkg, version) -> status

    def _request(self, url, method="GET"):
        req = urllib.request.Request(
            url, method=method, headers={"User-Agent": USER_AGENT}
        )
        last_status = 0
        for attempt in range(self.retries):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read().decode("utf-8", errors="replace") if method == "GET" else ""
                    length = resp.headers.get("Content-Length")
                    size = int(length) if length and length.isdigit() else None
                    return resp.status, size, body
            except urllib.error.HTTPError as e:
                last_status = e.code
                if e.code in (429, 502, 503, 504) and attempt + 1 < self.retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                return e.code, None, ""
            except urllib.error.URLError as e:
                if attempt + 1 < self.retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                return f"ERR:{e.reason}", None, ""
        return last_status, None, ""

    def check_direct_url(self, url):
        if url in self._url_cache:
            return self._url_cache[url]
        status, size, _ = self._request(url, method="HEAD")
        if status == 405:
            # Fallback to Range GET if server disallows HEAD.
            req = urllib.request.Request(
                url,
                method="GET",
                headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    cr = resp.headers.get("Content-Range", "")
                    m = re.search(r"/(\d+)$", cr)
                    size = int(m.group(1)) if m else None
                    status = 200 if resp.status in (200, 206) else resp.status
            except urllib.error.HTTPError as e:
                status, size = e.code, None
            except urllib.error.URLError as e:
                status, size = f"ERR:{e.reason}", None
        self._url_cache[url] = (status, size)
        return status, size

    def list_dir_artifacts(self, dir_url):
        if dir_url in self._dir_cache:
            return self._dir_cache[dir_url]
        status, _, body = self._request(dir_url, method="GET")
        if status != 200:
            self._dir_cache[dir_url] = []
            return []
        parser = SimpleIndexParser()
        parser.feed(body)
        files = []
        for href, text in parser.links:
            candidate = text or os.path.basename(urllib.parse.unquote(href))
            if candidate.endswith((".whl", ".tar.gz", ".tgz", ".zip")):
                files.append(candidate)
        self._dir_cache[dir_url] = files
        return files

    def fetch_index_pkg(self, index_url, norm_pkg):
        key = (index_url.rstrip("/") + "/", norm_pkg)
        if key in self._index_cache:
            return self._index_cache[key]
        pkg_url = urllib.parse.urljoin(key[0], norm_pkg + "/")
        status, _, body = self._request(pkg_url, method="GET")
        if status != 200:
            self._index_cache[key] = (status, [])
            return status, []
        parser = SimpleIndexParser()
        parser.feed(body)
        artifacts = []
        for href, text in parser.links:
            parsed = parse_artifact_filename(text, expected_norm_pkg=norm_pkg)
            if parsed is None:
                parsed = parse_artifact_filename(href, expected_norm_pkg=norm_pkg)
            if parsed is not None:
                artifacts.append(parsed)
        self._index_cache[key] = (200, artifacts)
        return 200, artifacts

    def check_pypi(self, norm_pkg, version):
        key = (norm_pkg, version)
        if key in self._pypi_cache:
            return self._pypi_cache[key]
        url = f"https://pypi.org/pypi/{urllib.parse.quote(norm_pkg)}/{urllib.parse.quote(version)}/json"
        status, _, _ = self._request(url, method="GET")
        self._pypi_cache[key] = status
        return status


def suggest_versions(target_version, artifacts, os_filter, limit=5):
    """Pick closest available versions from an index for helpful failure hints."""
    avail = sorted({a[0] for a in artifacts if matches_os(a[2], os_filter)})
    if not avail:
        avail = sorted({a[0] for a in artifacts})
    if not avail:
        return []

    # Prioritize versions sharing the same +rocm... local tag or major.minor prefix.
    local_tag = target_version.split("+", 1)[1] if "+" in target_version else ""
    base_prefix = ".".join(target_version.split("+", 1)[0].split(".")[:2])

    ranked = []
    for v in avail:
        score = 0
        if local_tag and f"+{local_tag}" in v:
            score += 2
        if base_prefix and v.startswith(base_prefix + "."):
            score += 1
        ranked.append((score, v))

    # Prefer higher score; within same score, show newest-looking entries last/first.
    ranked.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [v for _, v in ranked[:limit]]


def suggest_sibling_files(url, siblings, limit=5):
    """Pick sibling wheel/tarball filenames closest to the missing URL."""
    if not siblings:
        return []
    fname = urllib.parse.unquote(os.path.basename(url.split("?", 1)[0]))
    # Match prefix up to first '-' (distribution name) or rocm version tag.
    dist = fname.split("-", 1)[0].lower()
    rocm_m = re.search(r"rocm\d+(?:\.\d+)*", fname, re.IGNORECASE)
    rocm_tok = rocm_m.group(0).lower() if rocm_m else ""

    scored = []
    for s in siblings:
        sl = s.lower()
        score = 0
        if sl.startswith(dist + "-"):
            score += 2
        if rocm_tok and rocm_tok in sl:
            score += 2
        scored.append((score, s))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [s for _, s in scored[:limit]]


def resolve_input_files(paths):
    if not paths:
        found = []
        for pat in DEFAULT_PATTERNS:
            found.extend(glob.glob(pat))
        return sorted(set(found))

    result = []
    for p in paths:
        if os.path.isdir(p):
            for root, _, filenames in os.walk(p):
                for fn in sorted(filenames):
                    if fn.endswith(("-pip-install.rst", "-tar-install.rst")):
                        result.append(os.path.join(root, fn))
        else:
            result.append(p)
    return result


def validate_file(path, client, args, failures):
    items = parse_rst_file(path)
    if args.rocm_ver:
        wanted = set(args.rocm_ver)
        items = [it for it in items if not it["rocm_vers"] or (it["rocm_vers"] & wanted)]

    if not items:
        return 0

    print(f"== {path} ==")
    checked = 0

    # Deduplicate per file so repeated gfx blocks don't spam identical base-pkg lines,
    # while collecting every device extra to verify individually.
    seen_direct = set()
    seen_pypi = set()
    seen_base_req = {}  # (index_url, norm_pkg, version, os_filter) -> first item
    device_extra_groups = {}  # (index_url, base_norm, version, os_filter) -> dict[extra_pkg -> item]

    for it in items:
        kind = it["kind"]
        if kind == "malformed":
            checked += 1
            loc = f"line {it['line']}" + (f"; {it['context']}" if it["context"] else "")
            print(f"  MALFORMED  {it['detail']}  [{loc}]")
            failures.append((path, loc, it["detail"]))
        elif kind == "direct_url":
            if it["url"] in seen_direct:
                continue
            seen_direct.add(it["url"])
            checked += 1
            status, size = client.check_direct_url(it["url"])
            loc = f"line {it['line']}" + (f"; {it['context']}" if it["context"] else "")
            if status == 200:
                size_str = human_size(size) if size is not None else "unknown size"
                print(f"  OK    {it['url']}  ({size_str})")
            else:
                print(f"  FAIL  {it['url']}  (HTTP {status})  [{loc}]")
                parent = it["url"].rsplit("/", 1)[0] + "/"
                siblings = client.list_dir_artifacts(parent)
                hints = suggest_sibling_files(it["url"], siblings)
                if hints:
                    print(f"        available in {parent}: {', '.join(hints)}")
                failures.append((path, loc, f"{it['url']} (HTTP {status})"))
        elif kind == "pypi_req":
            if args.no_pypi:
                continue
            norm = normalize_pkg(it["pkg"])
            key = (norm, it["version"])
            if key in seen_pypi:
                continue
            seen_pypi.add(key)
            checked += 1
            status = client.check_pypi(norm, it["version"])
            loc = f"line {it['line']}" + (f"; {it['context']}" if it["context"] else "")
            if status == 200:
                print(f"  OK    pypi:{it['pkg']}=={it['version']}")
            else:
                print(f"  FAIL  pypi:{it['pkg']}=={it['version']}  (HTTP {status})  [{loc}]")
                failures.append((path, loc, f"pypi:{it['pkg']}=={it['version']} (HTTP {status})"))
        elif kind == "index_req":
            norm = normalize_pkg(it["pkg"])
            base_key = (it["index_url"], norm, it["version"], it["os_filter"])
            if base_key not in seen_base_req:
                seen_base_req[base_key] = it
            if not args.no_extras and norm in DEVICE_EXTRA_PREFIX:
                prefix = DEVICE_EXTRA_PREFIX[norm]
                for extra in it["extras"]:
                    if extra.startswith("device-gfx") or (norm == "rocm" and extra == "libraries"):
                        comp_pkg = f"{prefix}{extra}"
                        grp = device_extra_groups.setdefault(base_key, {})
                        grp.setdefault(comp_pkg, it)

    # Check deduplicated index requirements.
    for (index_url, norm, version, os_filter), it in seen_base_req.items():
        checked += 1
        status, artifacts = client.fetch_index_pkg(index_url, norm)
        os_tag = f" [{os_filter}]" if os_filter else ""
        loc = f"line {it['line']}" + (f"; {it['context']}" if it["context"] else "")
        if status != 200:
            # For --extra-index-url (without --index-url), pip falls back to PyPI.
            if it.get("is_extra_index") and not args.no_pypi:
                pypi_status = client.check_pypi(norm, version)
                if pypi_status == 200:
                    print(f"  OK    pypi:{it['pkg']}=={version}  (via fallback from --extra-index-url)")
                    continue
            print(f"  FAIL  {it['pkg']}=={version}{os_tag} @ {index_url}  (index HTTP {status})  [{loc}]")
            failures.append((path, loc, f"{it['pkg']}=={version}{os_tag} @ {index_url} (HTTP {status})"))
            continue

        matched = [
            a for a in artifacts if matches_version(a[0], version) and matches_os(a[2], os_filter)
        ]
        if matched:
            local_vers = sorted({a[0] for a in matched if a[0] != version})
            extra_note = f"matched {', '.join(local_vers)}; " if local_vers else ""
            print(f"  OK    {it['pkg']}=={version}{os_tag}  ({extra_note}{summarize_artifacts(matched)})")
        else:
            other_os = [a for a in artifacts if matches_version(a[0], version)]
            if other_os:
                reason = f"no {os_filter} wheel; found {summarize_artifacts(other_os)}"
            else:
                reason = "version not found in index"
            print(f"  FAIL  {it['pkg']}=={version}{os_tag} @ {index_url}  ({reason})  [{loc}]")
            hints = suggest_versions(version, artifacts, os_filter)
            if hints:
                print(f"        available versions: {', '.join(hints)}")
            failures.append((path, loc, f"{it['pkg']}=={version}{os_tag} @ {index_url} ({reason})"))

        # Check associated device/libraries extras if any.
        extras_map = device_extra_groups.get((index_url, norm, version, os_filter), {})
        if extras_map:
            ok_extras = []
            failed_extras = []  # list of (comp_pkg, ext_it, reason, hints)
            for comp_pkg, ext_it in sorted(extras_map.items()):
                checked += 1
                e_status, e_arts = client.fetch_index_pkg(index_url, comp_pkg)
                if e_status != 200:
                    failed_extras.append((comp_pkg, ext_it, f"index HTTP {e_status}", []))
                    continue
                e_matched = [
                    a
                    for a in e_arts
                    if matches_version(a[0], version) and matches_os(a[2], os_filter)
                ]
                if e_matched:
                    ok_extras.append(comp_pkg)
                else:
                    e_other = [a for a in e_arts if matches_version(a[0], version)]
                    e_reason = (
                        f"no {os_filter} wheel; found {summarize_artifacts(e_other)}"
                        if e_other
                        else "version not found in index"
                    )
                    e_hints = suggest_versions(version, e_arts, os_filter)
                    failed_extras.append((comp_pkg, ext_it, e_reason, e_hints))

            prefix = DEVICE_EXTRA_PREFIX[norm]
            if ok_extras:
                short_names = [p[len(prefix) :] for p in sorted(ok_extras)]
                print(
                    f"  OK    {prefix}*=={version}{os_tag}  "
                    f"({len(ok_extras)} extra(s): {', '.join(short_names)})"
                )
            if failed_extras:
                unique_reasons = {r for _, _, r, _ in failed_extras}
                # Collapse bulk identical failures (e.g. an unpublished release) into one line,
                # while still listing individual extras when only 1-2 or mixed reasons fail.
                if not ok_extras and len(failed_extras) >= 3 and len(unique_reasons) == 1:
                    only_reason = next(iter(unique_reasons))
                    short_names = [p[len(prefix) :] for p, _, _, _ in failed_extras]
                    summary_desc = (
                        f"{prefix}*=={version}{os_tag} @ {index_url} "
                        f"({only_reason}; {len(failed_extras)} extra(s): {', '.join(short_names)})"
                    )
                    print(f"  FAIL  {summary_desc}")
                    failures.append((path, loc, summary_desc))
                else:
                    for comp_pkg, ext_it, e_reason, e_hints in failed_extras:
                        e_loc = f"line {ext_it['line']}" + (
                            f"; {ext_it['context']}" if ext_it["context"] else ""
                        )
                        print(
                            f"  FAIL  {comp_pkg}=={version}{os_tag} @ {index_url}  "
                            f"({e_reason})  [{e_loc}]"
                        )
                        if e_hints:
                            print(f"        available versions: {', '.join(e_hints)}")
                        failures.append(
                            (path, e_loc, f"{comp_pkg}=={version}{os_tag} @ {index_url} ({e_reason})")
                        )

    return checked


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Validate pinned pip wheels, direct .whl URLs, and tarball URLs in "
            "framework/inference install guides."
        )
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="RST files or directories to validate (default: all *-pip-install.rst and *-tar-install.rst includes).",
    )
    parser.add_argument(
        "--rocm-ver",
        action="append",
        help="Only check entries matching this ROCm version (repeatable, e.g. --rocm-ver 10.2.0).",
    )
    parser.add_argument(
        "--no-pypi",
        action="store_true",
        help="Skip validating plain PyPI pins (jax, jaxlib, tensorizer).",
    )
    parser.add_argument(
        "--no-extras",
        action="store_true",
        help="Skip validating companion device-gfx* / libraries extra packages.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=15,
        help="HTTP request timeout in seconds (default: 15).",
    )
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    files = resolve_input_files(args.paths)
    if not files:
        print("no pip/tarball install include files found", file=sys.stderr)
        return 1

    client = RepoClient(timeout=args.timeout)
    failures = []
    total_checks = 0
    files_with_checks = 0

    for path in files:
        count = validate_file(path, client, args, failures)
        if count:
            files_with_checks += 1
            total_checks += count

    print()
    print(
        f"checked {total_checks} requirement(s)/artifact(s) across "
        f"{files_with_checks} file(s); {len(failures)} failed"
    )
    if failures:
        print()
        print("Failures:")
        for path, loc, desc in failures:
            print(f"  {path}: {desc}  [{loc}]")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
