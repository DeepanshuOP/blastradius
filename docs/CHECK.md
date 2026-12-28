# `blastradius check`: the check without Claude

The same check as in the [Claude Code plugin](../integrations/claude-code/README.md), run by hand. It compares your uncommitted changes with your last commit.

## Set it up

You need Linux, macOS or WSL, git, and [uv](https://docs.astral.sh/uv/), which brings the Python 3.11 it runs on.

```
git clone https://github.com/DeepanshuOP/blastradius
```

The folder takes about 300 MB, because the research is in the same repository. The plugin is under 0.3 MB.

## Run it

In your own project's folder, with the path to that clone:

```
uv run --project ~/blastradius blastradius check
```

In a small shop project, after one line was changed, it ended with:

```
BlastRadius   1 file changed
Compared with commit 9e3361e (your last commit)

BROKEN BY THIS CHANGE (1)
  test_gift_wrap   worked before, fails now
Verdict: NOT READY. Fix test_gift_wrap.
```

| Option | What it does |
|---|---|
| `--base COMMIT` | compares with another commit |
| `--python PATH` | uses this Python for your project, if it picks the wrong one |
| `--timeout SECONDS` | limit for one test run, 600 if you don't say |
| `--total-timeout SECONDS` | limit for the whole check, 2400 if you don't say |
| `--related [FILE ...]` | runs only the tests most related to the change, these test files first |
| `--json` | prints the answer as JSON |

## The answers

| Answer | Exit code | What it means |
|---|---|---|
| CHECKED | 0 | Nothing that worked before is broken. It doesn't mean the code is right. |
| NOT READY | 3 | Something that worked is broken, or a test was removed or skipped. |
| NO TESTS | 4 | No tests ran, so nothing was checked. |
| COULD NOT CHECK | 5 | There is no full answer, and it says why. |
| NEEDS A LOOK | 6 | A test passes only because the test was changed, or nobody can tell. |

Exit codes 1 and 2 are never an answer.

## How it decides, and what it can't see

The rules and their known limits are written down in [decisions D-72, D-73 and D-75](DECISIONS.md). The exams, their rules and every single answer are in [`scripts/`](../scripts): `check_exam*`, `check_edit_exam*` and `check_part_exam*`.
