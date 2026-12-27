---
paths:
  - "src/agents/**"
  - "src/lab/**"
  - "analysis/rq4_repair.py"
  - "eval/llm_cache/**"
---

# Repair agents, PR bot and Live Lab

`src/agents/testrun.py` and `src/agents/gitops.py` ship inside `blastradius check`: standard library only, no model.

## Model calls
- Only the agents (D-55, D-58, D-61, D-63) and Live Lab (D-65) may call an LLM, through `src/agents/llm.py` and
  `src/agents/llm_provider.py`. Nothing they produce enters `make tables`.
- Groq's free tier comes first. Replies are cached in `eval/llm_cache/` and must replay offline. When the provider
  or model changes, keep the old cache; never overwrite it (D-58).
- Bedrock is only the fallback, on a Groq 429, a used-up daily quota or `BR_LLM_PROVIDER=bedrock` (D-69). The
  fallback uses us-west-2, never ap-south-1, and no boto3. Its spending is logged in
  `logs/agent/bedrock_ledger.jsonl` and refused past `BR_BEDROCK_MAX_USD` (default 5, at most 50). Don't use it
  for E3 numbers.
- `make repair-run` and `make lab-record` spend quota, so run them only when asked. `make repair-eval` replays offline.

## What an agent may change
- `BR_FIX_MODE=suggest` is the default and pushes nothing. `ask` and `auto` may open a PR on
  `blastradius/fix-<sha>`, only for repositories in `BR_FIX_ALLOWLIST` and only after every check and a second
  run in a fresh worktree pass; `ask` also needs the owner's recorded approval (D-70).
- Never merge, force-push or push to the author's branch.

## Records
- Every step is a hash-chained record in `logs/agent/<run_id>.jsonl` with hashes, never model text (D-71). Check
  one with `uv run python -m src.agents.audit verify <run>`.
- Graph localisation (`src/agents/localize.py`) uses no model. It is the repair context only with
  `BR_LOCALIZE=graph`.
