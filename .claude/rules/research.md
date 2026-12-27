---
paths:
  - "src/{parse,label,graph,features,models,eval,rag}/**"
  - "analysis/**"
  - "paper/**"
  - "data/**"
  - "docs/SCHEMAS.md"
  - "tests/fixtures/{holdout,holdout_v3,holdout_v4,holdout_v5,logs,regression}/**"
  - "vendor/graphify-br/**"
  - "Makefile"
---

# Research pipeline

The contribution is the dataset and honest measurement (D-02, D-56). A negative result is a result, so never tune
for a better number at the cost of correctness.

## Numbers
- Never invent a number, a paper title or how an API behaves. Say when you don't know.
- Every published number comes from a script in `analysis/` or `src/` that a `make` target runs: `make tables`
  for the paper, `make repair-eval` for E3. If its script is gone, the number is only a claim.
- The same input gives the same output: fix seeds, pin versions, and sort sets before summing or ranking (D-64).
- No LLM calls in harvesting, parsing, labels, graph, features, models, E1, E2 or `make tables` (D-17).
- A count of zero proves nothing until you've seen that counter go up on an input that should raise it.

## Data
- `data/raw/` and `data/interim/` are read-only. Derived tables go to `data/processed/`.
- `test_id` joins the whole dataset (`src/parse/test_ids.py`, D-25, D-39). If a change alters it for any existing
  input, stop and say so; don't update the expected values.
- For a new or changed table, show the schema and wait for approval before writing the code.
- Split by time, 60/20/20 on `run_started_at` with ties by `run_id`, plus leave-one-repo-out; never at random
  (D-57). Features use only data from before `run_started_at`; `analysis/leakage_audit.py` checks that.

## Tests and held-out logs
- Test code that touches data against real checked-in files with expected output written by hand, not mocks.
- Change an `EXPECTED.md` only on evidence from outside our own parsers, never to match a parser (D-27, D-29).
- A holdout set is scored once, against labels a person made blind (D-37, D-38). Holdout v5 is still unscored
  (D-53): don't score it, and don't read `docs/phase/029-holdout-v5-worksheet.md` by any route, git history included.

## Graph
- The graph runs in memory with NetworkX and is stored in DuckDB and Parquet. No graph database and no data-flow
  layer (D-05, D-06).
- `vendor/graphify-br/` is a fork with its LLM pass removed. Keep it that way, and keep `LICENSE`, `LICENSE-MIT`
  and `NOTICE`.
