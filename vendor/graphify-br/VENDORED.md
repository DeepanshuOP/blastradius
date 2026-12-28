# Vendored: graphify-br

- **Upstream Repository**: https://github.com/safishamsi/graphify.git
- **Upstream Full SHA**: 0738af373af9cf5c95f862cc5f3327fd96b4ea23
- **Date Vendored**: 2026-09-02 (initial snapshot 2026-08-17)
- **T7 Vendoring Rule**: Committed as a flat vendored tree, not a git submodule. This tree is never git pulled or updated after Week 2 without re-running the full BlastRadius pipeline and verifying all invariants.

## Changes since then

- **2026-12-28, security fix** (GHSA-pcc4-rvhr-2pr8): `_cpp_preprocess` and its helper in `graphify/extractors/fortran.py`
  are copied from upstream commit `e1d9deed6a437f2c85458ef3c42519159f322b7b`. A Fortran file could pull other files from
  the computer into the graph with `#include`. The rest of that file is unchanged. The BlastRadius pipeline was not run
  again: it reads only `.java` and `.py` files, so it never reaches this code. Test: `tests/test_vendored_fortran_fix.py`.
- **2026-12-28**: `uv.lock` removed. Nothing here installs from it; the packages come from the `uv.lock` at the top of
  this repository. The upstream workflow in `.github/` that mentions it doesn't run here.
