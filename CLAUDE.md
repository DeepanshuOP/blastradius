# BlastRadius

`blastradius check` tells people who build with AI what a code change broke, by running their tests on the
old and the new code. Code: `src/check/`, plus `testrun.py` and `gitops.py` in `src/agents/`. Claude Code
plugin: `integrations/claude-code/`. The rest is the finished research behind it: the BR-Bench dataset,
experiments E1 to E3 and a demo site.

`docs/DECISIONS.md` holds the decisions in force; read D-72 to D-75 before changing the check or the plugin.
`docs/ROADMAP.md` is the original research plan, and its dates and scope are out of date.

## Commands
- Set up: `uv sync --extra graph --extra ml --extra figures`
- Check and plugin tests: `uv run pytest tests/test_check.py tests/test_check_lies.py tests/test_check_part.py tests/test_claude_plugin.py -q`.
  They take 5 to 10 minutes. Run the four files at the same time, and in the background.
  GitHub runs them on every push (`.github/workflows/check.yml`).
- Everything: `uv run pytest -q`. Many tests skip when `data/` is missing; that's normal.
- Build the plugin: `python3 scripts/build_claude_plugin.py <folder>`

## The check
- Only tests decide a verdict, never a model. Not knowing must never look like a pass.
- It never changes the user's files or git state, and uses only the standard library.
- Write expected answers by hand before the code. If a test disagrees, fix the code. If the expected answer
  is wrong, say why before changing it.

## Don't change without asking
- Published results: `models/`, `paper/generated/`, `eval/seeded/`, `eval/llm_cache/`, and the saved exam scores
  `scripts/check_*_score.*`
- `docs/SCHEMAS.md` and the `test_id` format
- Dependencies

## Explicit non-goals
Ask before building any of these: a hosted service, TypeScript support, impact across repositories, another
IDE plugin, or a verdict from a model or a predicted risk. The check, its Claude Code plugin and its GitHub
Action are approved, and their verdict may block (D-72).

## Git
- Commit when asked, as the person running the session, with files named one by one and no trailers.
  If `git config user.email` isn't theirs, stop and say so; never change the global git config.
- Push, merge or publish only when asked.

## This laptop
- Work in WSL2, not PowerShell. It sometimes crashes and is short of disk space: once a task includes
  committing, commit each working step, and clean up temporary copies.
