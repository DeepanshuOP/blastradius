"""Stops shell commands that must never run in this repository. Claude Code runs it before every shell command.

It blocks reading .env or the holdout v5 worksheet, `git add -A` and `git add .`, and AI attribution on commits and
pull requests. Exit code 2 blocks the command and shows Claude the reason; 0 lets it run. Claude's own file tools are
covered by the deny rules in `.claude/settings.json`. It reads the command's text, so it stops mistakes, not someone
set on getting around it: it can't see what a script does once it runs.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import sys
from fnmatch import fnmatch

WORKSHEET = "docs/phase/029-holdout-v5-worksheet.md"
WORKSHEET_NAME = os.path.basename(WORKSHEET)

ENV_FILE = re.compile(r"(?<![\w-])\.env(?![\w-]|\.\w)")
# `uv run --env-file .env` loads the file without showing it.
LOADS_ENV = re.compile(r"--env-file(?:=|\s+)[\"']?[\w./~-]*\.env(?![\w.-])[\"']?")
# --exclude=NAME, -g '!NAME' and ':!NAME' keep a search away from a file.
LEAVES_OUT = re.compile(r"(?:--exclude(?:=|\s+)[\"']?|:\(exclude\)|:?!)[\w./*-]+")
ATTRIBUTION = re.compile(
    r"(?:co-authored-by|claude-session|generated-(?:with|by))\s*[:=]"
    r"|generated (?:with|by) \[?claude|claude\.ai/code/session|noreply@anthropic\.com",
    re.IGNORECASE,
)
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}


def split(command: str) -> list[list[str]]:
    """The simple commands in ``command``, each as a list of words."""
    try:
        lexer = shlex.shlex(command.replace("\\\n", " ").replace("\n", " ; "), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:  # an apostrophe in a heredoc, for example
        return [re.sub(r"[\"']", "", part).split() for part in re.split(r"[;&|()\n]+", command)]
    parts: list[list[str]] = [[]]
    for word in words:
        if word and set(word) <= set(";&|()"):
            parts.append([])
        else:
            parts[-1].append(word)
    return parts


def git_call(words: list[str], cwd: str) -> tuple[str, list[str], str]:
    """The git subcommand in ``words``, its arguments and the folder it runs in ("" when there is none)."""
    at = next((i for i, w in enumerate(words) if os.path.basename(w) == "git"), None)
    if at is None:
        return "", [], cwd
    i = at + 1
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "-C" and i + 1 < len(words):
            cwd = os.path.join(cwd, os.path.expanduser(words[i + 1]))
        i += 2 if words[i] in GIT_OPTIONS_WITH_VALUE else 1
    return (words[i], words[i + 1:], cwd) if i < len(words) else ("", [], cwd)


def adds_everything(args: list[str], cwd: str) -> bool:
    """Whether these arguments of ``git add`` stage a whole folder tree from here or from above."""
    here = os.path.realpath(cwd)
    for arg in args:
        if arg in ("--all", "--no-ignore-removal", ":", ":/", "*", ":/*") or re.match(r"-[a-zA-Z]*A", arg):
            return True
        if not arg.startswith("-"):
            path = os.path.realpath(os.path.join(cwd, arg))
            if (here + os.sep).startswith(path.rstrip(os.sep) + os.sep):
                return True
    return False


def swept_up(words: list[str], cwd: str) -> str:
    """The protected file that a search through whole folders would read, or ""."""
    sub, args, base = git_call(words, cwd)
    names = [os.path.basename(w) for w in words]
    if sub == "grep":
        kind = "git"
    elif "rg" in names:
        kind, args = "rg", words[names.index("rg") + 1:]
    else:
        at = next((i for i, n in enumerate(names) if n in ("grep", "egrep", "fgrep")), None)
        if at is None:
            return ""
        kind, args = "grep", words[at + 1:]
        if not any(re.match(r"-[a-zA-Z]*[rR]", a) or a.endswith("recursive") for a in args):
            return ""
    folders, only = [], []
    for before, arg in zip([""] + args, args):
        if arg.startswith("--include=") or arg.startswith("--glob="):
            only.append(arg.split("=", 1)[1])
        elif before in ("-g", "--glob", "--include"):
            only.append(arg)
        elif before in ("-t", "--type"):
            only.append("*." + arg)
        elif arg.startswith("-") or before in ("-e", "-f"):
            continue
        elif os.path.exists(os.path.join(base, arg)):
            folders.append(arg)
        elif kind == "git" and "--" in args[: args.index(arg)]:
            only.append(arg)
    only = [o for o in only if not o.startswith((":", "!"))]
    for folder in folders or ["."]:
        top = os.path.realpath(os.path.join(base, folder))
        found = [os.path.join(top, ".env")] if kind == "grep" else []  # git and rg skip ignored files
        parent = top
        while True:
            sheet = os.path.join(parent, WORKSHEET)
            if os.path.exists(sheet):
                found += [sheet] if sheet == top or sheet.startswith(top + os.sep) else []
                break
            if parent == os.path.dirname(parent):
                break
            parent = os.path.dirname(parent)
        for path in found:
            name = os.path.basename(path)
            left_out = any(name in m for m in LEAVES_OUT.findall(" ".join(words)))
            if os.path.isfile(path) and not left_out and (not only or any(fnmatch(name, o) for o in only)):
                return name
    return ""


def problem(command: str, cwd: str) -> str:
    """Why ``command`` must not run, or "" when it may."""
    shown = LEAVES_OUT.sub(" ", LOADS_ENV.sub(" ", command))
    hint = " If you only mention it in text, write that text to a file with the Write tool."
    if ENV_FILE.search(shown):
        return ".env holds secrets and must not be read. `uv run --env-file .env <command>` is allowed." + hint
    if WORKSHEET_NAME.removesuffix(".md") in shown:
        return "The holdout v5 worksheet must not be read (D-53)." + hint

    parts = split(command)
    for words in parts:
        names = [os.path.basename(w) for w in words]
        if LOADS_ENV.search(" ".join(words)) and {"env", "printenv"} & set(names):
            return "This would print the secrets in .env."
        for word in words:
            if re.search(r"[*?\[]", word) and not re.search(r"\s", word):
                hits = {os.path.basename(p) for p in glob.glob(os.path.join(cwd, word))} & {".env", WORKSHEET_NAME}
                if hits and not LEAVES_OUT.fullmatch(word):
                    return f"`{word}` includes {hits.pop()}, which must not be read. Name the files you need."
        if name := swept_up(words, cwd):
            return (f"This search would read {name}, which must not be read. Search a narrower folder, or leave it out: "
                    f"`--exclude={name}` for grep, `-g '!{name}'` for rg, `':!*{name}'` for git grep.")
        if {"bash", "sh", "zsh", "eval"} & set(names):
            for word in words:
                if " " in word and (why := problem(word, cwd)):
                    return why

        sub, args, base = git_call(words, cwd)
        if sub in ("add", "stage") and adds_everything(args, base):
            return "Stage files by name, not everything at once (CLAUDE.md, Git)."
        if sub in ("commit", "merge", "tag", "notes") or ("gh" in names and "pr" in names):
            texts = [command]
            for before, word in zip([""] + words, words):
                path = word if before in ("-F", "--file", "--body-file") else ""
                if m := re.match(r"(?:--file=|--body-file=|-F)(.+)", word):
                    path = m[1]
                if path and os.path.isfile(os.path.join(base, path)):
                    with open(os.path.join(base, path), encoding="utf-8", errors="replace") as fh:
                        texts.append(fh.read())
            if any(ATTRIBUTION.search(t) for t in texts):
                return "No AI attribution or other trailers on commits and pull requests (CLAUDE.md, Git). Remove it."
    return ""


if __name__ == "__main__":
    call = json.load(sys.stdin)
    reason = problem(call.get("tool_input", {}).get("command", ""), call.get("cwd") or os.getcwd())
    if reason:
        print(reason, file=sys.stderr)
        sys.exit(2)
