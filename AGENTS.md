# Instructions for coding agents

Read `CLAUDE.md`, then the file in `.claude/rules/` whose `paths` cover what you're changing.

Claude Code enforces these four through `.claude/settings.json`. Any other tool has to follow them itself:
- Never read or print `.env`; `uv run --env-file .env <command>` is fine.
- Never read `docs/phase/029-holdout-v5-worksheet.md`.
- Stage files by name, never with `git add -A` or `git add .`.
- No AI attribution or other trailers on commits or pull requests.
