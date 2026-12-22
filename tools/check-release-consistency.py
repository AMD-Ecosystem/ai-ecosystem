#!/usr/bin/env python3
"""Static consistency checker for ROCm release install guides.

Usage:
    python3 tools/check-release-consistency.py --rocm-ver 10.2.0
    python3 tools/check-release-consistency.py --all

Checks cross-file invariants that Sphinx itself does not warn about:
  1. `rocm-ver` selector option widths sum cleanly (to 100% or 12).
  2. Every `rocm-ver` listed on a page has a matching `.. include::` for its
     per-release pip/install include file, and that file exists on disk.
  3. Framework-version selectors (`pytorch-ver`, `jax-ver`, `tensorflow-ver`,
     `vllm-ver`, `sgl-ver`) match the variants recorded in
     `docs/data/docker-tags/<fw>.yaml` for the same `rocm_ver`.
  4. Versioned `rocm-ver=<ver>` blocks do not contain staging URLs
     (`rocm-stg.amd.com`), mismatched `/en/docs-<other>/` links, or unversioned
     `/en/latest/compatibility/compatibility-matrix.html` links.
  5. `amdgpu-docs/en/docs-<driver>` versions agree across all guides for a given
     `rocm_ver`.
  6. `gfx` targets exposed in each page's GPU selector (`gpus.yaml` or inline
     dropdowns) have matching `.. selected:: gfx=...` blocks in the page's
     `rocm<ver>-pip-install.rst` (when the include branches by `gfx=`).
  7. Pages that branch verification output by framework version cover every
     selectable framework version for `<ver>`.
  8. Inline GPU/family `:show-cond:` lists referencing the previous release
     (e.g. `gpu-selector-jax.rst`, `tensorflow/install.rst`) are checked so a
     new `rocm-ver` is not accidentally omitted.

Uses only the Python standard library; no third-party packages are required.
Exit status is non-zero if any ERROR is found.
"""

import argparse
from collections import defaultdict
import os
import re
import sys

DIRECTIVE_RE = re.compile(r"^(\s*)\.\.\s+([a-zA-Z0-9_-]+)::\s*(.*?)\s*$")
OPTION_RE = re.compile(r"^(\s+):([a-zA-Z0-9_-]+):\s*(.*?)\s*$")

GUIDES = [
    {
        "name": "pytorch",
        "page": "docs/frameworks/pytorch/install.rst",
        "docker_yaml": "docs/data/docker-tags/pytorch.yaml",
        "ver_key": "pytorch-ver",
        "include_tpl": "docs/frameworks/pytorch/include/rocm{ver}-pip-install.rst",
        "gpu_source": "gpus_yaml",
        "ver_output_branch": True,
        "optional_lag": False,
    },
    {
        "name": "jax",
        "page": "docs/frameworks/jax/install.rst",
        "docker_yaml": "docs/data/docker-tags/jax.yaml",
        "ver_key": "jax-ver",
        "include_tpl": "docs/frameworks/jax/include/rocm{ver}-pip-install.rst",
        "gpu_source": "docs/frameworks/include/gpu-selector-jax.rst",
        "ver_output_branch": True,
        "optional_lag": False,
    },
    {
        "name": "tensorflow",
        "page": "docs/frameworks/tensorflow/install.rst",
        "docker_yaml": "docs/data/docker-tags/tensorflow.yaml",
        "ver_key": "tensorflow-ver",
        "include_tpl": "docs/frameworks/tensorflow/include/rocm{ver}-pip-install.rst",
        "gpu_source": "inline",
        "ver_output_branch": False,
        "optional_lag": False,
    },
    {
        "name": "vllm",
        "page": "docs/inference/vllm.rst",
        "docker_yaml": "docs/data/docker-tags/vllm.yaml",
        "ver_key": "vllm-ver",
        "include_tpl": "docs/inference/include/vllm/rocm{ver}-pip-install.rst",
        "gpu_source": "inline",
        "ver_output_branch": False,
        "optional_lag": False,
    },
    {
        "name": "sglang",
        "page": "docs/inference/sglang.rst",
        "docker_yaml": "docs/data/docker-tags/sglang.yaml",
        "ver_key": "sgl-ver",
        "include_tpl": None,
        "gpu_source": "inline",
        "ver_output_branch": False,
        "optional_lag": True,
    },
    {
        "name": "onnxruntime",
        "page": "docs/inference/onnxruntime.rst",
        "docker_yaml": None,
        "ver_key": None,
        "include_tpl": "docs/inference/include/onnxruntime/rocm{ver}-pip-install.rst",
        "gpu_source": None,
        "ver_output_branch": False,
        "optional_lag": False,
    },
    {
        "name": "llamacpp",
        "page": "docs/inference/llamacpp.rst",
        "docker_yaml": None,
        "ver_key": None,
        "include_tpl": "docs/inference/include/llamacpp/rocm{ver}-llamacpp-install.rst",
        "gpu_source": "gpus_yaml",
        "ver_output_branch": False,
        "optional_lag": True,
    },
]


def parse_directives(path):
    """Parse an RST file into a flat list of directive records with scope context."""
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()

    records = []
    # Stack of (indent, name, arg, options_dict, body_lines)
    scope_stack = []
    i = 0
    n = len(lines)

    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped:
            i += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        while scope_stack and indent <= scope_stack[-1][0]:
            scope_stack.pop()

        dm = DIRECTIVE_RE.match(raw)
        if dm:
            d_indent = len(dm.group(1))
            d_name = dm.group(2)
            d_arg = dm.group(3)
            line_no = i + 1
            opts = {}
            i += 1
            while i < n:
                om = OPTION_RE.match(lines[i])
                if om and len(om.group(1)) > d_indent:
                    opts[om.group(2)] = om.group(3)
                    i += 1
                    continue
                break
            rec = {
                "line": line_no,
                "indent": d_indent,
                "name": d_name,
                "arg": d_arg,
                "options": opts,
                "ancestors": [
                    (s[1], s[2], s[3]) for s in scope_stack
                ],
                "body": [],
            }
            records.append(rec)
            scope_stack.append((d_indent, d_name, d_arg, opts, rec))
            continue

        # Attach non-directive line to the innermost enclosing directive record(s).
        if scope_stack:
            for s in scope_stack:
                s[4]["body"].append((i + 1, raw.rstrip("\r\n")))
        i += 1

    return records


def extract_tokens(expr, key):
    """Return list of values for `key=...` tokens in a selector/show-cond string."""
    if not expr:
        return []
    return [tok.split("=", 1)[1] for tok in expr.split() if tok.startswith(f"{key}=")]


def active_rocm_vers(rec):
    """Collect rocm-ver values from enclosing `.. selected::`, enclosing `.. selector::`, or own `:show-cond:`."""
    vers = []
    # Check innermost first, narrowing if multiple scopes constrain rocm-ver.
    for a_name, a_arg, a_opts in rec["ancestors"]:
        if a_name == "selected":
            v = extract_tokens(a_arg, "rocm-ver")
            if v:
                vers = v if not vers else [x for x in vers if x in v]
        sc = a_opts.get("show-cond", "")
        if sc:
            v = extract_tokens(sc, "rocm-ver")
            if v:
                vers = v if not vers else [x for x in vers if x in v]
    sc_own = rec["options"].get("show-cond", "")
    if sc_own:
        v = extract_tokens(sc_own, "rocm-ver")
        if v:
            vers = v if not vers else [x for x in vers if x in v]
    if rec["name"] == "selected":
        v = extract_tokens(rec["arg"], "rocm-ver")
        if v:
            vers = v if not vers else [x for x in vers if x in v]
    return vers


def parse_docker_yaml(path):
    """Parse docs/data/docker-tags/<fw>.yaml into {rocm_ver: [variant_version, ...]}."""
    releases = {}
    if not path or not os.path.exists(path):
        return releases

    is_sglang = os.path.basename(path) == "sglang.yaml"
    cur_rocm = None
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m_rel = re.match(r"^\s*-\s+rocm_ver:\s+['\"]?([^'\"\s#]+)['\"]?", line)
            if m_rel:
                cur_rocm = m_rel.group(1)
                releases[cur_rocm] = []
                continue
            if cur_rocm is not None:
                m_ver = re.match(
                    r"^\s*-\s+(?:version|vllm_release):\s+['\"]?([^'\"\s#]+)['\"]?",
                    line,
                )
                if m_ver:
                    val = m_ver.group(1)
                    # For vLLM, selector uses short X.Y while YAML uses 3-part vllm_release X.Y.Z.
                    if "vllm_release:" in line and val.count(".") == 2:
                        val = val.rsplit(".", 1)[0]
                    # For SGLang, YAML `version` is display prose (may include `postN`).
                    if is_sglang:
                        val = re.sub(r"\.?post\d+$", "", val)
                    releases[cur_rocm].append(val)
    return releases


def parse_gpus_yaml_gfx(path, target_rocm_ver):
    """Extract active `gfx` targets from docs/data/gpus.yaml for `target_rocm_ver`."""
    if not os.path.exists(path):
        return set()
    gfx_targets = set()
    cur_gfx = None
    cur_rocm_vers = None
    in_rocm_vers_list = False

    def flush():
        nonlocal cur_gfx, cur_rocm_vers
        if cur_gfx:
            if cur_rocm_vers is None or target_rocm_ver in cur_rocm_vers:
                gfx_targets.add(cur_gfx)
        cur_gfx = None
        cur_rocm_vers = None

    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0:
                flush()
                in_rocm_vers_list = False
                continue
            if indent == 2 and stripped.endswith(":"):
                flush()
                in_rocm_vers_list = False
                continue
            if indent == 4:
                in_rocm_vers_list = False
                m_gfx = re.match(r"^gfx:\s*['\"]?([^'\"\s#]+)['\"]?", stripped)
                if m_gfx:
                    cur_gfx = m_gfx.group(1)
                    continue
                if stripped.startswith("rocm_versions:"):
                    rest = stripped.split(":", 1)[1].strip()
                    if rest.startswith("["):
                        cur_rocm_vers = [
                            x.strip().strip("'\"")
                            for x in rest.strip("[]").split(",")
                            if x.strip()
                        ]
                    else:
                        cur_rocm_vers = []
                        in_rocm_vers_list = True
                    continue
            if in_rocm_vers_list and stripped.startswith("- "):
                cur_rocm_vers.append(stripped[2:].strip().strip("'\""))
    flush()
    return gfx_targets


def get_active_fams(records, target_rocm_ver):
    """Return set of `fam` values selectable for `target_rocm_ver` (or empty if no fam selector)."""
    fams = set()
    for rec in records:
        if rec["name"] != "selector-option":
            continue
        in_fam_sel = any(
            a_name == "selector" and a_opts.get("key") == "fam"
            for a_name, _, a_opts in rec["ancestors"]
        )
        if not in_fam_sel:
            continue
        rv = active_rocm_vers(rec)
        if rv and target_rocm_ver not in rv:
            continue
        val = (rec["options"].get("value") or rec["arg"]).split()[0]
        fams.add(val)
    return fams


def parse_inline_gpu_gfx(records, target_rocm_ver, active_fams=None):
    """Extract `gfx=...` values from `.. selector-dropdown::` options active for `target_rocm_ver`."""
    gfxs = set()
    for rec in records:
        if rec["name"] != "selector-option":
            continue
        gpu_dd_opts = None
        for a_name, _, a_opts in rec["ancestors"]:
            if a_name == "selector-dropdown" and a_opts.get("key") == "gpu":
                gpu_dd_opts = a_opts
                break
        if gpu_dd_opts is None:
            continue
        rv = active_rocm_vers(rec)
        if rv and target_rocm_ver not in rv:
            continue
        if active_fams:
            dd_fams = extract_tokens(gpu_dd_opts.get("show-cond", ""), "fam")
            if dd_fams and not any(f in active_fams for f in dd_fams):
                continue
        val = rec["options"].get("value", "")
        for g in extract_tokens(val, "gfx"):
            gfxs.add(g)
    return gfxs


def check_width_sum(widths):
    """Validate selector option `:width:` values sum to 100% or 12."""
    if not widths:
        return True, ""
    if all(w.endswith("%") for w in widths):
        try:
            total = sum(float(w[:-1]) for w in widths)
        except ValueError:
            return False, f"non-numeric percentage widths: {widths}"
        if abs(total - 100.0) > 0.5:
            return False, f"percentage widths sum to {total:.1f}% (expected 100%): {widths}"
        return True, ""
    if all(not w.endswith("%") for w in widths):
        try:
            total = sum(int(w) for w in widths)
        except ValueError:
            return False, f"non-integer grid widths: {widths}"
        if total != 12:
            return False, f"grid widths sum to {total} (expected 12): {widths}"
        return True, ""
    return False, f"mixed % and grid widths: {widths}"


def get_rocm_ver_options(records):
    """Return (list_of_versions, list_of_widths) from the page's `rocm-ver` selector."""
    vers = []
    widths = []
    for rec in records:
        if rec["name"] != "selector-option":
            continue
        in_rocm_sel = any(
            a_name == "selector" and a_opts.get("key") == "rocm-ver"
            for a_name, _, a_opts in rec["ancestors"]
        )
        if in_rocm_sel:
            val = rec["options"].get("value") or rec["arg"]
            vers.append(val.split()[0])
            if "width" in rec["options"]:
                widths.append(rec["options"]["width"])
    return vers, widths


def get_framework_ver_options(records, ver_key, target_rocm_ver):
    """Return ordered unique framework versions selectable for `target_rocm_ver`."""
    vers = []
    for rec in records:
        if rec["name"] != "selector-option":
            continue
        in_ver_sel = any(
            a_name == "selector" and a_opts.get("key") == ver_key
            for a_name, _, a_opts in rec["ancestors"]
        )
        if not in_ver_sel:
            continue
        rv = active_rocm_vers(rec)
        if rv and target_rocm_ver not in rv:
            continue
        val = (rec["options"].get("value") or rec["arg"]).split()[0]
        if val not in vers:
            vers.append(val)
    return vers


def check_guide(guide, target_rocm_ver, require_all_guides, driver_versions_by_guide):
    errors = []
    warnings = []
    notes = []

    name = guide["name"]
    page = guide["page"]
    if not os.path.exists(page):
        errors.append(f"{page}: file missing")
        return errors, warnings, notes

    records = parse_directives(page)
    rocm_vers, widths = get_rocm_ver_options(records)

    # 1. Check rocm-ver selector width sum (page-level invariant).
    w_ok, w_msg = check_width_sum(widths)
    if not w_ok:
        errors.append(f"{page}: rocm-ver selector {w_msg}")

    if target_rocm_ver not in rocm_vers:
        if guide["optional_lag"] and not require_all_guides:
            notes.append(
                f"{page}: does not list rocm-ver={target_rocm_ver} "
                f"(latest on page: {rocm_vers[0] if rocm_vers else 'none'})"
            )
            # Still verify docker YAML doesn't have an orphaned entry for this version.
            if guide["docker_yaml"]:
                yaml_map = parse_docker_yaml(guide["docker_yaml"])
                if target_rocm_ver in yaml_map:
                    errors.append(
                        f"{guide['docker_yaml']}: has rocm_ver={target_rocm_ver}, "
                        f"but {page} does not list it in `rocm-ver` selector"
                    )
            return errors, warnings, notes
        errors.append(
            f"{page}: missing `rocm-ver` selector option for {target_rocm_ver} "
            f"(present: {', '.join(rocm_vers)})"
        )
        return errors, warnings, notes

    # 2. Check include wiring and file existence.
    inc_path = None
    if guide["include_tpl"]:
        inc_path = guide["include_tpl"].format(ver=target_rocm_ver)
        inc_basename = os.path.basename(inc_path)
        included_files = [
            rec["arg"] for rec in records if rec["name"] == "include"
        ]
        if not any(inc_basename in inc for inc in included_files):
            errors.append(
                f"{page}: missing `.. include::` referencing {inc_basename}"
            )
        if not os.path.exists(inc_path):
            errors.append(f"{inc_path}: expected include file does not exist")

    # 3. Check framework-version selector <-> docker-tags YAML parity.
    fw_vers = []
    if guide["ver_key"]:
        fw_vers = get_framework_ver_options(records, guide["ver_key"], target_rocm_ver)
        if not fw_vers:
            errors.append(
                f"{page}: no `{guide['ver_key']}` selector options active for rocm-ver={target_rocm_ver}"
            )

    if guide["docker_yaml"]:
        yaml_map = parse_docker_yaml(guide["docker_yaml"])
        if target_rocm_ver not in yaml_map:
            errors.append(
                f"{guide['docker_yaml']}: missing release entry for rocm_ver={target_rocm_ver}"
            )
        elif guide["ver_key"] and fw_vers:
            yaml_vers = yaml_map[target_rocm_ver]
            missing_in_yaml = [v for v in fw_vers if v not in yaml_vers]
            extra_in_yaml = [v for v in yaml_vers if v not in fw_vers]
            if missing_in_yaml:
                errors.append(
                    f"{guide['docker_yaml']}: rocm_ver={target_rocm_ver} missing variant(s) "
                    f"present in {page} selector: {', '.join(missing_in_yaml)}"
                )
            if extra_in_yaml:
                errors.append(
                    f"{guide['docker_yaml']}: rocm_ver={target_rocm_ver} has variant(s) "
                    f"not selectable in {page}: {', '.join(extra_in_yaml)}"
                )

    # 4. Check versioned blocks for staging URLs, stale /en/latest/ compat links,
    #    mismatched /en/docs-<other>/ links, and amdgpu-docs consistency.
    has_rocm_selected = False
    for rec in records:
        if rec["name"] != "selected":
            continue
        own_rvs = extract_tokens(rec["arg"], "rocm-ver")
        if target_rocm_ver not in own_rvs:
            continue
        has_rocm_selected = True
        for line_no, text in rec["body"]:
            if "rocm-stg.amd.com" in text:
                errors.append(
                    f"{page}:{line_no}: staging URL `rocm-stg.amd.com` in rocm-ver={target_rocm_ver} block"
                )
            if "/en/latest/compatibility/compatibility-matrix.html" in text:
                warnings.append(
                    f"{page}:{line_no}: uses `/en/latest/compatibility/compatibility-matrix.html` "
                    f"inside `rocm-ver={target_rocm_ver}` (prefer `/en/docs-{target_rocm_ver}/...`)"
                )
            # Check ROCm docs version links when this block is exclusively for target_rocm_ver.
            if own_rvs == [target_rocm_ver]:
                for m_doc in re.finditer(
                    r"https://rocm\.docs\.amd\.com/en/docs-(\d+\.\d+\.\d+)/", text
                ):
                    linked = m_doc.group(1)
                    if linked != target_rocm_ver:
                        errors.append(
                            f"{page}:{line_no}: links `docs-{linked}` inside `rocm-ver={target_rocm_ver}` block"
                        )
            for m_drv in re.finditer(
                r"amdgpu-docs/en/docs-(\d+\.\d+\.\d+)/", text
            ):
                driver_versions_by_guide[name].add(m_drv.group(1))

    if not has_rocm_selected and guide["name"] != "llamacpp":
        warnings.append(
            f"{page}: no `.. selected:: rocm-ver={target_rocm_ver}` blocks found on page"
        )

    # 5. Check inline GPU / family `:show-cond:` lists if the previous release was listed
    #    explicitly (catches forgetting to append the new release to `gpu-selector-jax.rst`
    #    or `tensorflow/install.rst` Radeon/Instinct show-conds).
    if len(rocm_vers) >= 2 and rocm_vers[0] == target_rocm_ver:
        prev_ver = rocm_vers[1]
        files_to_scan = [page]
        if guide["gpu_source"] and guide["gpu_source"] not in ("gpus_yaml", "inline"):
            files_to_scan.append(guide["gpu_source"])
        for scan_path in files_to_scan:
            if not os.path.exists(scan_path):
                continue
            for rec in parse_directives(scan_path):
                if rec["name"] not in ("selector-dropdown", "selector-option"):
                    continue
                # Skip framework-version selectors (which naturally differ per ROCm release).
                if guide["ver_key"] and any(
                    a_name == "selector" and a_opts.get("key") == guide["ver_key"]
                    for a_name, _, a_opts in rec["ancestors"]
                ):
                    continue
                sc = rec["options"].get("show-cond", "")
                sc_rvs = extract_tokens(sc, "rocm-ver")
                if prev_ver in sc_rvs and target_rocm_ver not in sc_rvs:
                    warnings.append(
                        f"{scan_path}:{rec['line']}: `:show-cond:` includes `rocm-ver={prev_ver}` "
                        f"but not `rocm-ver={target_rocm_ver}` ({rec['name']} {rec['arg']})"
                    )

    # 6. Check `gfx` target coverage in `rocm<ver>-pip-install.rst` when it branches by `gfx=`.
    if inc_path and os.path.exists(inc_path) and guide["gpu_source"]:
        inc_records = parse_directives(inc_path)
        inc_gfxs = set()
        for rec in inc_records:
            if rec["name"] == "selected":
                for g in extract_tokens(rec["arg"], "gfx"):
                    inc_gfxs.add(g)
        if inc_gfxs:
            active_fams = get_active_fams(records, target_rocm_ver)
            if guide["gpu_source"] == "gpus_yaml":
                page_gfxs = parse_gpus_yaml_gfx("docs/data/gpus.yaml", target_rocm_ver)
            elif guide["gpu_source"] == "inline":
                page_gfxs = parse_inline_gpu_gfx(records, target_rocm_ver, active_fams)
            else:
                gpu_recs = parse_directives(guide["gpu_source"])
                page_gfxs = parse_inline_gpu_gfx(gpu_recs, target_rocm_ver, active_fams)

            missing_gfx = sorted(page_gfxs - inc_gfxs)
            if missing_gfx:
                warnings.append(
                    f"{inc_path}: selectable gfx target(s) missing `.. selected:: gfx=...` block: "
                    f"{', '.join(missing_gfx)}"
                )

        # Also check include file itself for staging URLs or wrong `rocm-ver=` guard.
        inc_rvs = set()
        for rec in inc_records:
            if rec["name"] == "selected":
                for v in extract_tokens(rec["arg"], "rocm-ver"):
                    inc_rvs.add(v)
            for line_no, text in rec["body"]:
                if "rocm-stg.amd.com" in text:
                    errors.append(f"{inc_path}:{line_no}: staging URL `rocm-stg.amd.com`")
        if inc_rvs and target_rocm_ver not in inc_rvs:
            errors.append(
                f"{inc_path}: `.. selected:: rocm-ver=...` does not match {target_rocm_ver} "
                f"(found: {', '.join(sorted(inc_rvs))})"
            )

    # 7. Check verification example-output parity on pages that branch output by version.
    if guide["ver_output_branch"] and guide["ver_key"] and fw_vers:
        # Look for `.. selected:: <ver_key>=...` inside a `.. selected:: rocm-ver=<ver>`
        # that contains a `.. code-block:: text` verification output.
        covered_output_vers = set()
        has_output_for_ver = False
        for rec in records:
            if rec["name"] == "code-block" and rec["arg"].lower() == "text":
                rvs = active_rocm_vers(rec)
                if target_rocm_ver in rvs:
                    has_output_for_ver = True
                    for a_name, a_arg, _ in rec["ancestors"]:
                        if a_name == "selected":
                            for v in extract_tokens(a_arg, guide["ver_key"]):
                                covered_output_vers.add(v)
        if has_output_for_ver and covered_output_vers:
            missing_out = [v for v in fw_vers if v not in covered_output_vers]
            if missing_out:
                warnings.append(
                    f"{page}: verification output for rocm-ver={target_rocm_ver} missing "
                    f"`{guide['ver_key']}` block(s): {', '.join(missing_out)}"
                )

    return errors, warnings, notes


def collect_all_included_paths(docs_root="docs"):
    """Return set of normalized relative paths referenced by `.. include::` anywhere under docs/."""
    included = set()
    for root, _, files in os.walk(docs_root):
        for fname in files:
            if not fname.endswith(".rst"):
                continue
            fpath = os.path.join(root, fname)
            for rec in parse_directives(fpath):
                if rec["name"] != "include":
                    continue
                target = rec["arg"].strip()
                if not target:
                    continue
                if target.startswith("/"):
                    resolved = os.path.normpath(os.path.join(docs_root, target.lstrip("/")))
                else:
                    resolved = os.path.normpath(os.path.join(root, target))
                included.add(resolved)
    return included


def find_orphaned_includes(target_rocm_ver, all_included_paths, docs_root="docs"):
    """Return sorted list of `rocm<ver>-*.rst` files under docs/ not referenced by any `.. include::`."""
    prefix = f"rocm{target_rocm_ver}-"
    orphans = []
    for root, _, files in os.walk(docs_root):
        parts = os.path.normpath(root).split(os.sep)
        if "include" not in parts:
            continue
        for fname in files:
            if fname.startswith(prefix) and fname.endswith(".rst"):
                rel = os.path.normpath(os.path.join(root, fname))
                if rel not in all_included_paths:
                    orphans.append(rel)
    return sorted(orphans)


def collect_all_rocm_vers():
    vers = []
    seen = set()
    for guide in GUIDES:
        if not os.path.exists(guide["page"]):
            continue
        vlist, _ = get_rocm_ver_options(parse_directives(guide["page"]))
        for v in vlist:
            if v not in seen:
                seen.add(v)
                vers.append(v)
    return vers


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Check cross-file consistency of ROCm release install guides."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--rocm-ver",
        action="append",
        help="ROCm version to check (repeatable, e.g. --rocm-ver 10.2.0).",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Check every ROCm version currently listed in the install guides.",
    )
    parser.add_argument(
        "--require-all-guides",
        action="store_true",
        help="Treat missing rocm-ver in lagging/optional guides (sglang, llamacpp) as errors.",
    )
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    rocm_vers = collect_all_rocm_vers() if args.all else args.rocm_ver

    total_errors = 0
    total_warnings = 0
    all_included_paths = collect_all_included_paths()

    for ver in rocm_vers:
        print(f"=== ROCm {ver} ===")
        driver_versions_by_guide = defaultdict(set)
        ver_errors = []
        ver_warnings = []
        ver_notes = []

        for guide in GUIDES:
            errs, warns, notes = check_guide(
                guide, ver, args.require_all_guides, driver_versions_by_guide
            )
            ver_errors.extend(errs)
            ver_warnings.extend(warns)
            ver_notes.extend(notes)

        for orphan in find_orphaned_includes(ver, all_included_paths):
            ver_warnings.append(
                f"{orphan}: orphaned include file (not referenced by any `.. include::` under docs/)"
            )

        # Cross-guide amdgpu-docs version agreement check.
        all_drivers = {d for ds in driver_versions_by_guide.values() for d in ds}
        if len(all_drivers) > 1:
            detail = ", ".join(
                f"{g}={sorted(ds)}"
                for g, ds in sorted(driver_versions_by_guide.items())
                if ds
            )
            ver_errors.append(
                f"amdgpu-docs version mismatch across guides for ROCm {ver}: {detail}"
            )
        elif len(all_drivers) == 1:
            ver_notes.append(f"amdgpu-docs driver version: docs-{next(iter(all_drivers))}")

        for e in ver_errors:
            print(f"  ERROR: {e}")
        for w in ver_warnings:
            print(f"  WARN:  {w}")
        for n in ver_notes:
            print(f"  NOTE:  {n}")
        if not ver_errors and not ver_warnings:
            print("  OK: no errors or warnings")
        print()

        total_errors += len(ver_errors)
        total_warnings += len(ver_warnings)

    print(
        f"Summary: checked {len(rocm_vers)} release(s); "
        f"{total_errors} error(s), {total_warnings} warning(s)"
    )
    return 1 if total_errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
