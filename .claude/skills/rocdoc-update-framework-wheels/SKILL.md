---
name: rocdoc-update-framework-wheels
description: >-
  Discover and update pinned pip wheels, companion device-gfx* extras, and
  direct .whl URLs in framework and inference install include files (PyTorch,
  JAX, TensorFlow, vLLM, ONNX Runtime). Covers both mid-release wheel bumps
  (such as vLLM nightly build dates or newly added Windows PyTorch wheels) and
  scaffolding new rocm<ver>-pip-install.rst includes for a ROCm release. Uses
  tools/discover-wheels.py to inspect live AMD package indexes and
  tools/validate-wheels.py to verify every edited requirement. Keywords: update
  wheels, bump wheel, update pip install, vllm wheel update, pytorch windows
  wheels, scaffold pip install, rocm pip wheels.
allowed-tools: Bash, Read, Edit, Write, Grep, Glob
---

# Update framework pip wheels and install includes

The framework and inference install guides embed version-pinned `pip install` /
`uv pip install` commands and direct `.whl` URLs in per-release RST include
files:

| Framework | Parent page | Per-release include | Package index (ROCm 10+ / ROCm 7.x) |
|-----------|-------------|---------------------|-------------------------------------|
| PyTorch | `docs/frameworks/pytorch/install.rst` | `docs/frameworks/pytorch/include/rocm<ver>-pip-install.rst` | `https://stable.repo.amd.com/rocm/whl-next/` / `https://repo.amd.com/rocm/whl-multi-arch/` |
| JAX | `docs/frameworks/jax/install.rst` | `docs/frameworks/jax/include/rocm<ver>-pip-install.rst` | `https://stable.repo.amd.com/rocm/whl-next/` / `https://repo.amd.com/rocm/whl-multi-arch/` (+ PyPI `jax`/`jaxlib`) |
| TensorFlow | `docs/frameworks/tensorflow/install.rst` | `docs/frameworks/tensorflow/include/rocm<ver>-pip-install.rst` | `https://rocm.frameworks.amd.com/whl-multi-arch/` |
| vLLM | `docs/inference/vllm.rst` | `docs/inference/include/vllm/rocm<ver>-pip-install.rst` | `https://rocm.frameworks.amd.com/whl-multi-arch/vllm/` / `.../vllm-{cdna,rdna}/` (+ PyTorch repo) |
| ONNX Runtime | `docs/inference/onnxruntime.rst` | `docs/inference/include/onnxruntime/rocm<ver>-pip-install.rst` | `https://stable.repo.amd.com/rocm/onnxruntime/whl-next/` (`onnxruntime-ep-migraphx`) / `https://rocm.frameworks.amd.com/whl-multi-arch/` (`onnxruntime-migraphx`) |

This skill is the write-side companion to `rocdoc-validate-framework-wheels`.
Never invent wheel versions, git hashes, build dates, or URLs — always discover
them from the live index first.

## 1. Discover live wheels

From the repository root (uses only the Python standard library — works with
either `python3` or `.venv/bin/python`, read-only):

```sh
python3 tools/discover-wheels.py --rocm-ver <ver>
```

`tools/discover-wheels.py` automatically selects the ROCm 10+ indexes vs. the
legacy ROCm 7.x indexes (`repo.amd.com/rocm/whl-multi-arch/`, split
`vllm-cdna`/`vllm-rdna`, and `onnxruntime-migraphx`) based on `--rocm-ver`. Or
target specific frameworks:

```sh
python3 tools/discover-wheels.py --rocm-ver <ver> --framework pytorch --framework vllm
python3 tools/discover-wheels.py --rocm-ver <ver> --framework pytorch --no-devices
```

Use `--whl-repo`, `--tf-repo`, `--vllm-repo` (repeatable), or `--ort-repo` if a
release uses a non-default index URL.

Inspect the output for:
- Exact version pins (`torch`, `torchvision`, `torchaudio`, `jax-rocm*-plugin`,
  `jax-rocm*-pjrt`, `tensorflow-rocm`, `onnxruntime-ep-migraphx`).
- Linux vs. Windows wheel availability (do not add `os=windows` blocks unless
  `win(...)` wheels actually exist in the index, including `amd-torch-device-*`
  companion packages).
- Supported Python versions (`cp311`, `cp312`, `cp313`, `cp314`) — use this to
  keep Python venv tabs and Prerequisites bullets accurate on the parent page.
- Available `device-gfx*` / `device-all` targets — confirm every `.. selected:: gfx=...`
  block has a published companion wheel.
- Direct vLLM `.whl` URLs (already URL-encoded with `%2B` for `+`).

## 2. Workflow A: Mid-release wheel fix or bump

Common cases: a vLLM `.whl` build date rolled forward (previous build returns
HTTP 403), a `torchvision`/`torchaudio` pin was corrected, or Windows wheels
landed after initial release.

1. Run `python3 tools/validate-wheels.py --rocm-ver <ver>` (or on the specific
   include file) to see exact failures.
2. Run `python3 tools/discover-wheels.py --rocm-ver <ver> --framework <fw>` to
   get the live replacement version or URL.
3. Update the include file:
   - Update `.. |ALIAS| replace::` definitions and/or version pins.
   - If a vLLM wheel URL changed (e.g., `d20261116` → `d20261119`), also update
     the example verification output (`vLLM version: ...`) at the bottom of
     `docs/inference/include/vllm/rocm<ver>-pip-install.rst` so it matches.
   - If adding Windows support for a PyTorch version, add both the
     `.. selected:: os=windows` code blocks in the include file AND the
     matching `.. selector-option::` under `.. selector:: PyTorch version`
     (`:show-cond: os=windows`) in `docs/frameworks/pytorch/install.rst`.
4. Verify (see step 4 below).

## 3. Workflow B: Scaffold a new ROCm release include

When adding a new ROCm release `<ver>` (e.g., `10.3.0`, compact suffix `1030`):

1. Copy the previous release's include file as a starting point
   (e.g., `rocm10.2.0-pip-install.rst` → `rocm10.3.0-pip-install.rst`).
2. Update all release-scoped RST substitution names and values so they never
   collide with other included files on the same page:
   - PyTorch / JAX / TensorFlow: `|PKG_REPO_<NUM>|`, `|ROCM_VER_<NUM>|`, `|FW_REPO_<NUM>|`
   - vLLM: `|PKG_REPO_<NUM>|`, `|ROCM_VER_<NUM>|`, `|FW_REPO_<NUM>|`,
     `|VLLM_VERSION_<NUM>P|`, `|VLLM_USAGE_DOC_<NUM>P|`, `|VLLM_PIP_INSTALL_DOC_<NUM>P|`,
     `|VLLM_WHL_<NUM>|`
   - ONNX Runtime: `|PKG_REPO_<NUM>|`, `|WHL_<NUM>|`
3. Update the enclosing `.. selected:: rocm-ver=<ver>` guard and every prose
   ROCm version reference / `docs-<ver>` link inside the include.
4. Update pinned package versions, `device-gfx*` blocks, and OS blocks using
   the exact output from `tools/discover-wheels.py`.
   - For vLLM, confirm the PyTorch version required by the new vLLM build,
     plus `flash-attn`, `amd-aiter`, and `triton` pins (including the
     `overrides.txt` heredoc and expected dependency-conflict snippet if
     Triton is overridden).
   - For JAX, confirm whether `jax_rocm<MAJOR>_plugin` / `jax_rocm<MAJOR>_pjrt`
     kept the same ROCm major number.
5. Wire `.. include:: ./include/rocm<ver>-pip-install.rst` (newest first) in
   the parent install page, and ensure the parent page's:
   - `rocm-ver` and framework-version selectors match,
   - Python virtual-environment tabs match the published `cp3XX` wheels, and
   - verification example outputs include a block for every new framework version.

## 4. Guardrails and verification

- Every `.. code-block::` that references `|ALIAS|` **must** have
  `:substitutions:` immediately beneath it.
- Never silently drop an older release's include file unless explicitly asked.
- Re-run the wheel validator on the edited release or file:

  ```sh
  python3 tools/validate-wheels.py --rocm-ver <ver>
  ```

  Every check must return `OK` (unless explicitly staging an unreleased draft
  where packages have not landed yet).
- Rebuild the docs with `-E` to verify substitutions and includes render with
  zero new Sphinx warnings:

  ```sh
  .venv/bin/python -m sphinx -j auto -T -E docs/ _build/
  ```
