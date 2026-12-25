# Example project for `blastradius check`

A tiny shop with one test of every kind the command reports.

- `before/`: the project as committed. `gitignore.txt` becomes `.gitignore`.
- `after/`: the files an agent then changed (copied over `before/`, not committed).
- `local/env.txt`: becomes `.env`, which git ignores. Stored under another name because this repository ignores `.env*`.
- `EXPECTED.json`, `EXPECTED.txt`: the right answers, written by hand on 2026-12-24 before the command existed.
  If the command disagrees with them, the command is wrong.

`tests/check_projects.py` builds a real git repository from these files in a temporary folder.
