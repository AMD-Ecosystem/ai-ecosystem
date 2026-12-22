---
name: rocdoc-validate-framework-wheels
description: >-
  Validate that pinned pip wheels, companion device-gfx* extras, direct .whl
  URLs, and tarball URLs recorded in the framework and inference install
  include files (PyTorch, JAX, TensorFlow, vLLM, MIGraphX, ONNX Runtime)
  actually resolve against the AMD package repositories and PyPI. Use when
  asked to validate, check, verify, or audit pip wheels, wheel URLs, pip
  install commands, or tarballs in the install/inference guides, or
  before/after a ROCm release to confirm published wheels match the docs. Runs
  tools/validate-wheels.py, reports missing versions or 403/404 artifact
  URLs alongside closest available versions/filenames, and helps distinguish
  unreleased wheels from genuine doc errors. Keywords: validate wheels, check
  pip install, verify wheel URLs, audit pip wheels, whl 404, whl 403, migraphx
  tarball, vllm wheel, pytorch wheels, jax wheels, tensorflow wheels.
allowed-tools: Bash, Read, Grep, Glob
---

# Validate framework pip wheels and tarballs

The framework and inference install guides embed version-pinned `pip install` /
`uv pip install` commands, direct `.whl` URLs (such as vLLM, legacy MIGraphX,
and ONNX Runtime), and `wget` tarball URLs (MIGraphX) in per-release RST
include files:

- `docs/frameworks/*/include/*-pip-install.rst` (PyTorch, JAX, TensorFlow)
- `docs/inference/include/*/*-pip-install.rst` (vLLM, MIGraphX, ONNX Runtime)
- `docs/inference/include/*/*-tar-install.rst` (MIGraphX)

This skill checks that every recorded requirement and artifact URL actually
**resolves** against the live AMD package repositories (`stable.repo.amd.com`,
`repo.amd.com`, `rocm.frameworks.amd.com`) and PyPI. It does not auto-edit
documentation files.

## What the validator checks

For each RST file, `tools/validate-wheels.py` expands `.. |ALIAS| replace::`
substitutions, tracks the enclosing `.. selected::` context (`rocm-ver=`,
`os=`, `gfx=`, framework version), and verifies:

1. **Pinned PEP 503 index requirements** (`--index-url` / `--extra-index-url`
   with `"pkg[extras]==version"`): fetches `<index>/<normalized-pkg>/`, checks
   that a matching version exists (following PEP 440 `==` rules, where a public
   pin without `+local` matches `+local` wheels) and that a wheel exists for
   the selected OS (`os=linux` vs `os=windows`).
2. **Companion device/library extras**: for `torch[device-gfx*]`,
   `torchvision[device-gfx*]`, and `rocm[libraries,device-gfx*]`, also checks
   the corresponding `amd-torch-device-gfx*`, `amd-torchvision-device-gfx*`,
   `rocm-sdk-device-gfx*`, and `rocm-sdk-libraries` index packages for the same
   version and OS.
3. **Direct artifact URLs** (`https://.../*.whl`, `https://.../*.tar.gz`):
   issues an HTTP `HEAD` (falling back to a 1-byte `Range` `GET` on HTTP 405),
   printing the file size on 200 and listing closest sibling files from the
   parent index directory on failure.
4. **Plain PyPI pins** (e.g., `jax==...`, `jaxlib==...`, `tensorizer==...`):
   queries `https://pypi.org/pypi/<pkg>/<version>/json` (also used as fallback
   when `--extra-index-url` is passed without `--index-url`).
5. **Malformed substitutions**: flags unresolved `|ALIAS|` tokens or defined
   substitutions referenced inside a `.. code-block::` missing
   `:substitutions:`.

## Run the validator

From the repository root (uses only the Python standard library — works with
either `python3` or `.venv/bin/python`):

```sh
python3 tools/validate-wheels.py
```

Useful filters and options:

```sh
# Validate only a specific ROCm release (repeatable)
python3 tools/validate-wheels.py --rocm-ver 10.2.0

# Validate a single file or framework directory
python3 tools/validate-wheels.py docs/inference/include/vllm/rocm10.2.0-pip-install.rst
python3 tools/validate-wheels.py docs/frameworks/pytorch/include/

# Skip PyPI lookups or skip companion device-gfx* extra checks
python3 tools/validate-wheels.py --no-pypi
python3 tools/validate-wheels.py --no-extras
```

The script caches each PEP 503 index page per run, retries transient 429/5xx
responses with backoff, prints a per-file report, and exits non-zero if any
requirement or artifact fails to resolve. A full run across all ~37 include
files (~1,000 checks) typically finishes in a few seconds.

## Interpreting failures

A `FAIL` (or `MALFORMED`) means a recorded pin, extra, or URL does not
currently resolve. Check which cause applies before touching any docs:

1. **Not yet published.** During an active ROCm release, docs are often drafted
   before wheels and tarballs are published to `repo.amd.com` /
   `stable.repo.amd.com` / `rocm.frameworks.amd.com`. If every failure in a run
   belongs to the same (newest) `rocm-ver` across multiple frameworks while all
   older releases pass, the release artifacts simply have not landed yet — not
   a docs bug. Note that `rocm.frameworks.amd.com` is backed by S3/CloudFront
   and returns **HTTP 403** (rather than 404) for missing `.whl` object keys;
   check the `available in <parent-dir>:` hint printed underneath to confirm.
   Don't "fix" placeholder versions in this case; re-run the validator once
   packages are published.
2. **Genuine data error.** Suspect this when failures are isolated within an
   otherwise-published release, or affect a single package, OS (`no windows
   wheel`), or `gfx` target. Common causes:
   - Wrong version pin, git hash, or build date in a direct `.whl` URL (e.g.,
     vLLM or MIGraphX).
   - Wrong `--index-url` (e.g., `whl-multi-arch` vs `whl-next`).
   - A `device-gfx*` wheel missing for a specific GPU target or OS.
   - A `|SUBSTITUTION|` used in a code block without `:substitutions:` or
     misspelled (`MALFORMED`).

   Use the `available versions:` or `available in <dir>:` hint from the
   validator, or inspect the live index directly:

   ```sh
   curl -s "https://stable.repo.amd.com/rocm/whl-next/<pkg>/" | grep -i "<fragment>"
   curl -s "https://rocm.frameworks.amd.com/whl-multi-arch/vllm/vllm/"
   ```

   to confirm the exact published version or filename before updating the RST
   include file.

Do not edit RST include files based on a failure alone — confirm which case
applies first, and only change values you've confirmed are wrong (case 2).
Never invent a wheel URL or version; only use one you've verified in the live
index.

## After fixing a genuine error

Re-run the validator on the edited file (or full suite) to confirm the fix,
then rebuild the docs (see `AGENTS.md` for the Sphinx build command) to verify
the rendered pages and substitutions build without new warnings.
