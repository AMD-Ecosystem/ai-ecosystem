---
name: rocdoc-update-framework-docker-tags
description: >-
  Discover and update Docker image tags in docs/data/docker-tags/*.yaml
  (pytorch.yaml, jax.yaml, tensorflow.yaml, vllm.yaml, sglang.yaml) for a new
  ROCm release or mid-release tag correction. Queries Docker Hub via
  tools/discover-docker-tags.py, preserves each file's schema and comments,
  reconciles variants against page selectors, validates every tag via
  tools/validate-docker-tags.py, and rebuilds the docs with Sphinx -E. Use when
  asked to update, add, populate, or fix framework Docker tags for a ROCm
  release. Keywords: update docker tags, add docker tags, docker-tags yaml,
  new ROCm docker images, populate docker tags, fix docker tag.
allowed-tools: Bash, Read, Edit, Grep, Glob
---

# Update docs/data/docker-tags/*.yaml

`docs/data/docker-tags/*.yaml` (`pytorch.yaml`, `jax.yaml`, `tensorflow.yaml`,
`vllm.yaml`, `sglang.yaml`) are the single source of truth for the Docker
`pull` / `run` instructions rendered in the framework and inference install
guides via `.. datatemplate:yaml::` and `docs/templates/*-docker.rst.jinja`.

This skill is the write-side companion to `rocdoc-validate-framework-docker-tags`.
Never invent or guess a Docker tag string — always discover and verify live tags
on Docker Hub before editing YAML.

## Per-file schemas and templates

| File | Parent page | Template | Variant key | Dimensions (`tags` keys) |
|------|-------------|----------|-------------|--------------------------|
| `pytorch.yaml` | `docs/frameworks/pytorch/install.rst` | `framework-version-docker.rst.jinja` (`layout: flat`) | `version` (matches `pytorch-ver`) | `py314`, `py313`, `py312`, `py311`, `py310` |
| `jax.yaml` | `docs/frameworks/jax/install.rst` | `framework-version-docker.rst.jinja` (`layout: nested`) | `version` (matches `jax-ver`) | `py314`, `py313`, `py312`, `py311` |
| `tensorflow.yaml` | `docs/frameworks/tensorflow/install.rst` | `framework-version-docker.rst.jinja` (`layout: flat`) | `version` (matches `tensorflow-ver`) + optional `display_version` | `ub24`, `ub22` |
| `vllm.yaml` | `docs/inference/vllm.rst` | `vllm-docker.rst.jinja` | `vllm_release` (3-part, e.g. `"0.32.0"`) | `default` (unified) OR `cdna` + `rdna` (split) |
| `sglang.yaml` | `docs/inference/sglang.rst` | `sglang-docker.rst.jinja` | `version` (display string, e.g. `"0.5.15"`) | `default` |

Notes on schema details:
- `releases` are ordered **newest ROCm version first**; `variants` within a release are ordered **newest framework version first**.
- For `pytorch.yaml`, `jax.yaml`, and `tensorflow.yaml`, only keys declared in the top-level `dimensions` list render tabs. If a new Python or Ubuntu version appears (for example, `ub26` or `py315`), add it to `dimensions` in display order before referencing it in `tags`.
- If a variant has only one dimension key (for example, `ub24` only in TensorFlow), the template renders a single code block instead of a tab-set.
- In `vllm.yaml`, `vllm-docker.rst.jinja` derives the short prose version (`0.32`) and the vLLM docs link (`https://docs.vllm.ai/en/v0.32.0/usage/`) from `vllm_release`.

## Workflow

### 1. Discover published tags on Docker Hub

From the repository root, run `tools/discover-docker-tags.py` (uses only the
Python standard library — works with either `python3` or `.venv/bin/python`,
read-only):

```sh
python3 tools/discover-docker-tags.py --rocm-ver <ver>
```

Or target specific frameworks and inspect unmatched/dev tags:

```sh
python3 tools/discover-docker-tags.py --rocm-ver <ver> --framework pytorch --framework vllm
python3 tools/discover-docker-tags.py --rocm-ver <ver> --framework vllm --raw
```

Review the output carefully:
- **Matched release tags:** check image sizes and `updated` dates to spot unexpectedly small/broken pushes.
- **Ambiguities:** if multiple tags matched the same variant + dimension (for example, two Ubuntu versions for the same Python version, or a new dimension not yet in `dimensions`), inspect `--raw` output and confirm which tag is the official release image.
- **Unmatched tags:** if upstream changed a tag naming pattern (for example, `_vllm_` → `_vllm-`, or `rocm10.0` vs `rocm10.2.0`), `--raw` shows the real tag names so you don't miss them.
- **No tags found:** during an active pre-release, images may not be pushed to Docker Hub yet. Do **not** fabricate placeholder tags unless the user explicitly provides confirmed pre-release tag names to stage.

### 2. Reconcile variants with each page's selectors

Before editing a YAML file, check the corresponding parent page (`docs/frameworks/<fw>/install.rst` or `docs/inference/<fw>.rst`):
- Confirm the `rocm-ver` selector includes `<ver>`.
- For PyTorch, JAX, and TensorFlow, confirm the framework-version selector (`pytorch-ver`, `jax-ver`, `tensorflow-ver`) for `rocm-ver=<ver>` matches the exact `version` values you are adding to YAML. A variant in YAML without a matching `.. selector-option::` is unreachable; a selector option without a matching YAML variant renders an empty Docker section.
- For vLLM and SGLang, confirm the `vllm-ver` / `sgl-ver` selector option for `rocm-ver=<ver>` matches the release being added.
- If the selector options haven't been updated yet (for example, as part of a full release), update them or flag the mismatch to the user.

### 3. Edit the YAML files

Use `Edit` to prepend the new `rocm_ver` block at the top of `releases:` (or update the existing release entry in place for a mid-release fix):
- Preserve each file's header comments, blank-line separation between releases, and double-quoted strings.
- Never overwrite or remove older releases unless explicitly requested.

### 4. Validate and rebuild

1. Run the Docker tag validator against the target release (or edited files):

   ```sh
   .venv/bin/python tools/validate-docker-tags.py --rocm-ver <ver>
   ```

   Every edited tag must return `OK` (HTTP 200) unless intentionally staging an unreleased tag with user confirmation.

2. Rebuild the docs with `-E` (required because Sphinx incremental builds can miss changes in YAML data files):

   ```sh
   .venv/bin/python -m sphinx -j auto -T -E docs/ _build/
   ```

   If intersphinx is rate-limited, append `-D external_projects_remote_repository=""` as documented in `AGENTS.md`. Confirm zero new Sphinx errors or warnings.
