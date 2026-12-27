"""Runs ``blastradius check`` for Claude Code: when Claude is about to finish, and for ``/blastradius:check`` (D-74).

    start    a session starts, or its first message arrives: save the commit and the state of the code
    stop     Claude is about to finish: check, and send it back if something broke
    check    the person asked

Two rules hold whatever happens. Claude is never sent back twice for the same code, nor more than BLOCKS times for one
message of the person. And what the check found is told to the person directly, not only through Claude.

Standard library only. Never writes to the project.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lib"))
# The check refuses its own Python and takes it off the tests' PATH, so that nobody's tests run in BlastRadius's
# environment. The plugin has no environment: the Python running this may well be the person's own.
sys.prefix = str(HERE)
if sys.version_info < (3, 11):
    sys.path.insert(0, str(HERE))
    import older_python
    older_python.prepare()

from src.check import cli  # noqa: E402
from src.check import project as pj  # noqa: E402

WAIT = 120                      # seconds Claude and the person wait for an automatic check
BLOCKS = 3                      # how often Claude is sent back for one message of the person
DOCUMENTS = (".md", ".rst")     # edits to these alone are not a change of the code
KEEP = 30 * 86400               # seconds the notes of a session are kept


# ---- what is remembered of a session --------------------------------------------------------------------------------
class Notes:
    """One small JSON file per session, in the plugin's own data folder."""

    def __init__(self, data: str, session: str) -> None:
        self.file = Path(data) / "sessions" / (re.sub(r"[^\w-]", "", session) + ".json")
        self.base = ""                      # the commit the session started from; empty when there was none
        self.folder = ""                    # where it started
        self.seen = ""                      # the state of the code that was last dealt with
        self.message = ""                   # the person's message Claude is working on, and
        self.blocks = 0                     # how often Claude was sent back for it
        self.pending = ""                   # what the person hears if Claude finishes without changing anything more
        self.asked: list[str] = []          # what Claude was last sent back for
        self.answered: list[str] = []       # what Claude has said something about; it is not sent back for that again
        self.told: list[str] = []           # reasons the person has heard for not checking
        self.slow = False                   # a check did not finish within WAIT

    def load(self) -> bool:
        """Read the notes; False when there are none."""
        try:
            saved = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        vars(self).update({k: v for k, v in saved.items() if k in vars(self) and k != "file"})
        return True

    def save(self) -> bool:
        """Write the notes; False when that is not possible."""
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            new = self.file.with_suffix(f".{os.getpid()}")
            new.write_text(json.dumps({k: v for k, v in vars(self).items() if k != "file"}), encoding="utf-8")
            os.replace(new, self.file)
        except OSError:
            return False
        return True


# ---- the project ----------------------------------------------------------------------------------------------------
def state(folder: Path, base: str) -> str:
    """A fingerprint of the code that differs from the starting commit; empty when none does.

    Raises:
        project.CannotCheck: When there is no way to tell; the message says why.
    """
    try:
        changes = pj.compare(folder, base or None)
    except pj.NothingChanged:
        return ""
    rows = []
    for path in sorted(changes.changed):
        if not path.lower().endswith(DOCUMENTS):
            try:
                info = (changes.top / path).lstat()
                rows.append([path, info.st_size, info.st_mtime_ns, info.st_mode])
            except OSError:
                rows.append([path])
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest() if rows else ""


def commit(folder: Path, first: bool = False) -> str:
    """The project's current commit, or its very first one; empty when it has none."""
    args = ("rev-list", "--max-parents=0", "HEAD") if first else ("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    return pj.git(folder, *args, check=False).partition("\n")[0]


def where(start: Path, now: Path) -> Path:
    """The folder to check: where the session started, or the same place in a git worktree that Claude moved to."""
    def ask(folder: Path, what: str) -> str:
        return pj.git(folder, "rev-parse", "--path-format=absolute", what, check=False) if folder.is_dir() else ""

    old, new = ask(start, "--show-toplevel"), ask(now, "--show-toplevel")
    if not old or not new or old == new or ask(start, "--git-common-dir") != ask(now, "--git-common-dir"):
        return start
    there = Path(new) / os.path.relpath(start.resolve(), Path(old).resolve())
    return there if there.is_dir() else Path(new)


def has_python(folder: Path) -> bool:
    """Whether the project, or a folder that is not a git project, holds any Python file."""
    if pj.git(folder, "rev-parse", "--show-toplevel", check=False):
        return bool(pj.git(folder, "ls-files", "--cached", "--others", "--exclude-standard", "--", ":/*.py", check=False))
    return any(next(folder.glob(p), None) for p in ("*.py", "*/*.py"))


# ---- what is said ---------------------------------------------------------------------------------------------------
def say(text: str) -> dict:
    """Something the person sees, in the plugin's own words."""
    return {"systemMessage": f"BlastRadius: {text}"} if text else {}


def names(answer: dict, *lists: str) -> str:
    """The names in some lists of the answer, as words."""
    from src.check.decide import join
    found = [c["name"] for k in lists for c in answer[k]]
    return join(found) if found else ""


def for_the_person(answer: dict) -> str:
    """The answer in plain words, for someone who may not read code."""
    edited, unclear = names(answer, "passes_only_because_edited"), names(answer, "edit_cannot_tell")
    looks = []
    if edited:
        looks.append(f"{edited}: passes only because the test was changed. If you asked for something to work differently, "
                     "that can be right. If you didn't, something may be broken, so ask Claude to put the old test back.")
    if unclear:
        looks.append(f"{unclear}: nobody can tell whether the edited tests hide something that broke. Ask Claude what was changed, and why.")
    if answer["verdict"] == "NOT_READY":
        broken, gone = names(answer, "broken"), names(answer, "removed_or_skipped")
        parts = [f"Failing now, and not when this session started: {broken}."] if broken else []
        parts += [f"No longer tested, because the test was removed or skipped: {gone}."] if gone else []
        return " ".join(["NOT READY.", *parts, *looks])
    if answer["verdict"] == "NEEDS_A_LOOK":
        return " ".join(["NEEDS A LOOK.", *looks])
    already = answer["summary"].partition(" is broken.")[2].replace(" there ", " then ")
    return "CHECKED. Nothing that worked when this session started is broken." + already


_SECTIONS = {"broken": "Broken by this change:", "removed_or_skipped": "Tests that were removed or skipped:",
             "passes_only_because_edited": "Tests that pass only because they were edited (the old version fails on the new code):",
             "edit_cannot_tell": "Edited tests that could not be compared with their old version:"}


def for_claude(answer: dict) -> str:
    """The list Claude works from, and what is expected of it."""
    lines = [f"BlastRadius ran this project's tests on the code from the start of this session (commit {answer['compared_with']['commit'][:7]}) and on the code as it is now."]
    for key, title in _SECTIONS.items():
        cases = answer[key]
        if cases:
            lines += ["", title]
            lines += [f"- {c['id']}: {c['note']}" + (f": {c['message'][:300]}" if c["message"] and c["message"] not in c["note"] else "") for c in cases[:20]]
            lines += [f"- and {len(cases) - 20} more"] if len(cases) > 20 else []
    if answer["verdict"] == "NOT_READY":
        lines += ["", "Make these work again by fixing the code. Don't weaken, skip or delete a test to get past this.", "",
                  "You may also finish without a fix. Say which of these it is, in plain words, because the person may not read code:",
                  "- A test is meant to fail for now, for example because the person asked for a failing test first. Leave it failing.",
                  "- The person asked for something to work differently, or to be removed. Update the tests to match if that is still to be done.",
                  "- It isn't from your work: a pull, a switch of branches, or edits that were there before this session.",
                  "- You stopped to ask the person something. Ask it again, and say what is broken at the moment."]
    else:
        lines += ["", "The person is told to look at this, but may not be able to read code. Tell them in a few plain sentences what each of these tests "
                  "checked before, what it checks now, and why it was changed.",
                  "If the edit hides something that broke, put the old test back and fix the code instead."]
    return "\n".join(lines)[:9500]


# ---- the check ------------------------------------------------------------------------------------------------------
def automatic(folder: Path, base: str) -> tuple[dict | None, bool]:
    """Run the check, for WAIT seconds at most.

    Returns:
        The answer, None when there is none, and whether time ran out.
    """
    os.chdir(folder)
    started = time.monotonic()
    # The check keeps to its limit by itself, except while it copies a very large project.
    alarm = threading.Timer(WAIT + 30, os.kill, (os.getpid(), signal.SIGTERM))
    alarm.daemon = True
    alarm.start()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(["check", "--json", "--total-timeout", str(WAIT), *(["--base", base] if base else [])])
    alarm.cancel()
    return json.loads(out.getvalue()) if code < 128 else None, time.monotonic() - started >= WAIT


def start(event: dict, notes: Notes) -> dict:
    """Save where a session starts, once."""
    if notes.load():
        return {}
    notes.folder = event["cwd"]
    notes.base = commit(Path(notes.folder))
    with contextlib.suppress(pj.CannotCheck):
        notes.seen = state(Path(notes.folder), notes.base)       # what was already edited is not this session's doing
    notes.save()
    for old in notes.file.parent.iterdir():
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > KEEP:
                old.unlink()
    return {}


def stop(event: dict, notes: Notes) -> dict:
    """Claude is about to finish. What this returns decides whether it does."""
    if event.get("permission_mode") == "plan":
        return {}
    if any(t.get("type") in ("subagent", "workflow") for t in event.get("background_tasks") or []):
        return {}                                                # still at work; Claude finishes once more after them
    if not notes.load():                                         # added in the middle of a message
        notes.folder = event["cwd"]
        notes.base = commit(Path(notes.folder))
    folder = where(Path(notes.folder), Path(event["cwd"]))
    notes.base = notes.base or commit(folder, first=True)        # the session began before there was any commit

    def finish(text: str, reason: str = "") -> dict:
        """Let Claude finish. With a ``reason`` for not checking, the person hears it once per session."""
        # When Claude was sent back just before, silence would look like good news.
        text = "" if reason in notes.told and not notes.pending else text
        notes.told += [reason] if reason and reason not in notes.told else []
        notes.pending, notes.asked = "", []
        notes.save()
        return say(text)

    def unknown(reason: str) -> dict:
        return finish(f"COULD NOT CHECK, so something may be broken. {reason}".replace("blastradius check", "/blastradius:check"), reason)

    try:
        now = state(folder, notes.base)
    except pj.CannotCheck as exc:
        return unknown(str(exc)) if has_python(folder) else {}
    if now == notes.seen:
        notes.answered += [n for n in notes.asked if n not in notes.answered]
        return finish(notes.pending) if notes.pending else {}
    notes.seen = now
    if not now:
        return finish("Everything is back to how it was when this session started." if notes.pending else "")
    if not has_python(folder):
        return finish("This project has no Python files, so nothing here is checked.", "no Python")
    too_slow = f"This project's tests need more than the {WAIT // 60} minutes an automatic check waits. To check anyway, type /blastradius:check"
    if notes.slow:
        return unknown(too_slow)
    answer, late = automatic(folder, notes.base)
    if answer is None and not late:
        return {}                                                # stopped from outside: nothing is saved, the next stop checks
    if answer is None or answer["verdict"] == "COULD_NOT_CHECK" and late:
        notes.slow = True
        return unknown(too_slow)
    if answer["verdict"] == "COULD_NOT_CHECK":
        unsteady = names(answer, "cannot_tell", "unreliable")
        return unknown(answer["summary"] + (f" It is about {unsteady}." if unsteady else ""))
    if answer["verdict"] == "NO_TESTS":
        return finish("NO TESTS ran, so nothing was checked and something may be broken.", "no tests")

    text = for_the_person(answer)
    found = [f"{k}: {c['id']}" for k in _SECTIONS for c in answer[k]]
    notes.answered = [n for n in notes.answered if n in found]   # what works again and breaks again is a new break
    if event.get("prompt_id", "") != notes.message:
        notes.message, notes.blocks = event.get("prompt_id", ""), 0
    if answer["verdict"] == "CHECKED" or set(found) <= set(notes.answered) or notes.blocks >= BLOCKS:
        return finish(text)
    notes.blocks += 1
    notes.pending, notes.asked = text, found
    if answer["verdict"] == "NEEDS_A_LOOK":
        notes.answered += [n for n in found if n not in notes.answered]          # asked for an explanation once
    if not notes.save():
        return say(text)                                         # what can't be counted could go on for ever
    if answer["verdict"] == "NEEDS_A_LOOK":
        return {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": for_claude(answer)}}
    return {"decision": "block", "reason": for_claude(answer)}


def check(options: list[str], notes: Notes) -> str:
    """The person asked: the full report, compared with the start of the session unless they name a commit."""
    known, now = notes.load() and not any(o.startswith("--b") for o in options), ""
    if known:
        os.chdir(where(Path(notes.folder), Path.cwd()))
        with contextlib.suppress(pj.CannotCheck):
            now = state(Path.cwd(), notes.base)
        options = [*options, "--base", notes.base] if notes.base else options
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(["check", *options])
    if known and code < 128:
        notes.seen, notes.pending, notes.asked = now, "", []     # they see the answer now; it needn't be told again
        notes.save()
    text = out.getvalue().replace("blastradius check", "/blastradius:check")
    return text.replace("the commit you named", "where this session started") if known else text


def main(what: str, options: list[str]) -> None:
    """Run one of the three, and never let a bug in here look like an answer or keep Claude from finishing."""
    data = os.environ.get("CLAUDE_PLUGIN_DATA", "")
    if what == "check":
        print(check(options[1:], Notes(data, os.environ.get("CLAUDE_CODE_SESSION_ID", ""))))
        return
    try:
        event = json.load(sys.stdin)
        result = {"start": start, "stop": stop}[what](event, Notes(data, event["session_id"]))
    except Exception as exc:  # noqa: BLE001
        result = say(f"COULD NOT CHECK, so something may be broken. The plugin ran into a problem of its own: {type(exc).__name__}: {exc}") if what == "stop" else {}
    if result:
        print(json.dumps(result))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
