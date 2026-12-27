---
paths:
  - "src/harvest/**"
  - "analysis/fetch_base_logs.py"
  - "analysis/resolve_bases.py"
  - "analysis/verify_exact_green.py"
  - "run_supervised.sh"
---

# Harvesting from GitHub

- The harvest is finished and no harvester is running. Ask before starting one: more base logs move the pinned
  corpus (`data/interim/CORPUS_PIN.json`), and every published number depends on it.
- Never change or delete anything in `data/raw/`. GitHub deletes logs after at most 90 days, often sooner
  (D-26, D-28), so most of it can't be fetched again.
- Read GitHub only through `get_with_backoff()` in `src/harvest/ratelimit.py`. It handles the three tokens and
  their limit of 5,000 requests an hour each. It raises on a 4xx it doesn't retry, so code after it that tests
  for such a status never runs.
- Credentials load with `uv run --env-file .env`; plain `uv run` finds no token. Refer to keys by name, and never
  print a value or part of one.
- Runs must survive a dropped connection or a crash: keep the cursors resumable (D-20, D-22).
- After parsing, logs of successful runs may be pruned. Logs of failed runs are kept.
