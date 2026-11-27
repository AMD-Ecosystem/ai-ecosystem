---
name: rocdoc-prepare-rocm-release
description: >-
  End-to-end runbook for onboarding a new ROCm release across the ROCm AI
  Ecosystem documentation (PyTorch, JAX, TensorFlow, vLLM, SGLang, ONNX
  Runtime, llama.cpp). Orchestrates GPU catalog sync, selector and prerequisite
  updates, Docker tag updates, pip wheel include scaffolding, cross-guide
  consistency checks via tools/check-release-consistency.py, live artifact
  validation, and a clean Sphinx -E build. Use when asked to update the docs
  for a new ROCm release, prepare a ROCm release PR, or sign off on an
  in-progress ROCm release. Keywords: ROCm release update, new ROCm release,
  release docs, add ROCm version, release checklist, release sign-off.
allowed-tools: Bash, Read, Edit, Write, Grep, Glob
---

# ROCm release documentation update

Onboarding a new ROCm release spans ~30–40 files across GPU data, install page
selectors, prerequisites, Docker tag YAML files, and per-release pip install
includes. Follow these phases in order so every selector, link, tag, and wheel
stays consistent.

## Phase 0 — Gather release inputs

Before editing files, confirm these inputs (ask the user for anything not yet
known or derivable from live repos):

1. **Target ROCm version** (e.g., `10.3.0`; compact alias suffix `1030`).
2. **AMD GPU Driver (`amdgpu-docs`) version** (e.g., `31.80.0` for
   `https://instinct.docs.amd.com/projects/amdgpu-docs/en/docs-31.80.0/index.html`).
3. **Windows Adrenalin Edition release notes URL** (if updated for PyTorch
   Windows prerequisites).
4. **Scope of guides shipping in this release:**
   - Core install guides: PyTorch, JAX, TensorFlow, vLLM, ONNX Runtime.
   - Lagging/optional guides: SGLang (`docs/inference/sglang.rst`) and
     llama.cpp (`docs/inference/llamacpp.rst`) — only add `<ver>` if images or
     upstream prebuilt packages exist for `<ver>`.
5. **Release stage:**
   - **Pre-release draft:** Docker images / wheels may not be published yet;
     consistency checks and Sphinx build must pass, while 404/403 artifact
     checks are expected until publish.
   - **Release sign-off:** all live Docker tags and pip wheels must resolve.

## Phase 1 — Sync the GPU catalog

1. Run the `rocdoc-update-gpus-list` skill workflow to refresh
   `docs/data/gpus.yaml` from upstream `ROCm/rocm-docs` (release branch
   `docs/<ver>` once published, or `develop`).
2. Commit `docs/data/gpus.yaml` on its own if doing separate commits.
3. Check pages with **inline GPU dropdowns** (not rendered from `gpus.yaml`)
   for any newly added or dropped SKUs, and verify `:show-cond:` lists include
   `rocm-ver=<ver>`:
   - `docs/frameworks/include/gpu-selector-jax.rst` (Radeon `:show-cond:`)
   - `docs/frameworks/tensorflow/install.rst` (device family + Instinct GPU `:show-cond:`)
   - `docs/inference/vllm.rst`
   - `docs/inference/sglang.rst`

## Phase 2 — Update page selectors, prerequisites, and verification outputs

For each shipping guide (`docs/frameworks/{pytorch,jax,tensorflow}/install.rst`,
`docs/inference/{vllm,sglang,onnxruntime,llamacpp}.rst`):

1. **`rocm-ver` selector:** prepend `.. selector-option:: <ver>` at the top and
   recalculate `:width:` values across all options so they sum cleanly to `100%`
   (e.g., 5 options → `20%`) or `12` (e.g., 4 options → `3`, 6 options → `2`).
2. **Framework-version selectors:** add the new `rocm-ver=<ver>` block (or
   append `rocm-ver=<ver>` to `:show-cond:`):
   - PyTorch: Linux `pytorch-ver` (Instinct/All vs. Radeon/Ryzen) **and**
     Windows `pytorch-ver` (`:show-cond: os=windows`).
   - JAX: `jax-ver` (All/Instinct vs. Radeon).
   - TensorFlow: `tensorflow-ver` (Instinct vs. Radeon).
   - vLLM / SGLang: `vllm-ver` / `sgl-ver`.
3. **Prerequisites (all device families and OSes):**
   - Add `.. selected:: rocm-ver=<ver>` blocks for every driver prerequisite
     section (`fam=instinct fam=radeon`, `fam=all` Linux, `fam=all` Windows on
     PyTorch, and both `i=docker` and `i=pip` on vLLM).
   - Use **version-matched** compatibility-matrix links:
     `https://rocm.docs.amd.com/en/docs-<ver>/compatibility/compatibility-matrix.html`
     (never `/en/latest/` inside a `rocm-ver=<ver>` block, and never
     `rocm-stg.amd.com`).
   - Use the same `amdgpu-docs/en/docs-<driver>/index.html` version across every
     guide for `<ver>`.
   - Update ROCm Core SDK / Install ROCm prerequisite links to
     `https://rocm.docs.amd.com/en/docs-<ver>/install/rocm.html`.
   - Update supported Python version bullets and `venv` tab-sets to match the
     published wheels (verify via `tools/discover-wheels.py --rocm-ver <ver>`).
4. **Verification example outputs:** on pages that branch example output by
   ROCm/framework version (`pytorch/install.rst`, `jax/install.rst`), add a
   `.. selected:: rocm-ver=<ver>` block covering every selectable framework
   version for `<ver>`.

## Phase 3 — Update Docker image tags

Follow the `rocdoc-update-framework-docker-tags` skill:

```sh
python3 tools/discover-docker-tags.py --rocm-ver <ver>
```

Update `docs/data/docker-tags/{pytorch,jax,tensorflow,vllm,sglang}.yaml` (newest
release first) so variants match each page's selectors from Phase 2.

## Phase 4 — Update pip wheels and install includes

Follow the `rocdoc-update-framework-wheels` skill:

```sh
python3 tools/discover-wheels.py --rocm-ver <ver>
```

Create `rocm<ver>-pip-install.rst` for PyTorch, JAX, TensorFlow, vLLM, and ONNX
Runtime (and `docs/inference/include/llamacpp/rocm<ver>-llamacpp-install.rst`
if llama.cpp ships `<ver>`), and add `.. include::` directives (newest first) in
each parent page.

## Phase 5 — Validate and build

Run all four verification steps from the repository root:

1. **Cross-guide static consistency check** (uses Python stdlib only):

   ```sh
   python3 tools/check-release-consistency.py --rocm-ver <ver>
   ```

   Fix every `ERROR` and review every `WARN` (such as missing `gfx` targets,
   missing `:show-cond:` updates, or stale `/en/latest/` compatibility links).

2. **Docker tag validation** (uses `.venv` with `requests`/`pyyaml`, or a venv
   installed from `docs/sphinx/requirements.txt`):

   ```sh
   .venv/bin/python tools/validate-docker-tags.py --rocm-ver <ver>
   ```

3. **Pip wheel and URL validation** (uses Python stdlib only):

   ```sh
   python3 tools/validate-wheels.py --rocm-ver <ver>
   ```

4. **Full Sphinx rebuild (`-E` required after YAML/template changes):**

   ```sh
   .venv/bin/python -m sphinx -j auto -T -E docs/ _build/
   ```

   If intersphinx fetching is rate-limited, append
   `-D external_projects_remote_repository=""` (see `AGENTS.md`). Confirm zero
   new Sphinx warnings or errors.

5. **Linting hygiene:** if the release introduces new technical terms or product
   names, add them to `.wordlist.txt` in alphabetical order. Ensure no
   generated files (`_build/`, `docs/sphinx/_toc.yml`, `*.bak`) are staged.

## Interpreting results by stage

- **Pre-release draft:** `check-release-consistency.py` and the Sphinx `-E`
  build must pass cleanly. Any 404/403 from `validate-docker-tags.py` or
  `validate-wheels.py` for `<ver>` should be reported explicitly as pending
  upstream publication (re-run before release sign-off).
- **Release sign-off:** all four checks above must pass with zero failures for
  `<ver>`.
