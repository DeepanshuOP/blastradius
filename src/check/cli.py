"""Command line: ``blastradius check``.

Exit codes: 0 CHECKED, 3 NOT READY, 4 NO TESTS, 5 COULD NOT CHECK, 6 NEEDS A LOOK. 1 and 2 are never an answer (a crash, wrong
arguments), and a check stopped by a signal ends with 128 + the signal's number.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path


class Stopped(BaseException):
    """Ctrl-C, or someone asked the process to end."""

    def __init__(self, number: int) -> None:
        super().__init__(number)
        self.number = number


def _stop(number: int, frame) -> None:
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, signal.SIG_IGN)          # let the clean-up finish
    raise Stopped(number)


def _seconds(text: str) -> float:
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError("must be more than 0")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="blastradius", description="Tells you what your latest code change broke.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check", help="run the tests on the old and the new code and compare them",
                       description="Runs your tests on the old and the new code, in temporary copies, and compares them. "
                                   "Your files and your git history are not changed.",
                       epilog="Exit codes: 0 CHECKED, 3 NOT READY, 4 NO TESTS, 5 COULD NOT CHECK, 6 NEEDS A LOOK.")
    p.add_argument("--json", action="store_true", help="print the answer as JSON")
    p.add_argument("--base", metavar="COMMIT", help="compare with this commit")
    p.add_argument("--python", metavar="PATH", help="the Python your project uses")
    p.add_argument("--timeout", type=_seconds, default=600, metavar="SECONDS", help="limit for one test run (default 600)")
    p.add_argument("--total-timeout", type=_seconds, default=2400, metavar="SECONDS",
                   help="limit for the whole check (default 2400)")
    p.add_argument("--related", nargs="*", metavar="FILE",
                   help="don't try the whole suite: run the tests most related to the change, these test files first")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the command and return its exit code."""
    args = _parser().parse_args(argv)
    from src.check import decide as d
    from src.check import report
    from src.check.project import CannotCheck
    from src.check.runner import Outcome, Settings, check

    def cannot(reason: str, notices: list[str] = ()) -> Outcome:
        return Outcome(d.decide([], "", untrusted=[reason]), notices=list(notices))

    if sys.platform == "win32":
        outcome = cannot("Windows is not supported yet. Linux, macOS and WSL are.")
    else:
        old = {s: signal.signal(s, _stop) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            settings = Settings(args.timeout, args.total_timeout,
                                lambda text: print(f"BlastRadius: {text}...", file=sys.stderr, flush=True), args.related)
            outcome = check(Path.cwd(), args.base, args.python, settings)
        except CannotCheck as exc:
            outcome = cannot(str(exc), exc.notices)
        except Stopped as exc:
            print("BlastRadius: stopped. There is no answer.", file=sys.stderr)
            return 128 + exc.number
        except Exception as exc:  # noqa: BLE001  (a bug here must never look like a verdict about the user's code)
            outcome = cannot(f"BlastRadius ran into a problem of its own: {type(exc).__name__}: {exc}")
        finally:
            for s, handler in old.items():
                signal.signal(s, handler)
    report.name_cases(outcome.decision)
    text = json.dumps(report.as_json(outcome), indent=2) if args.json else report.as_text(outcome)
    shown = sys.stdout.encoding or "utf-8"
    print(text.encode(shown, "backslashreplace").decode(shown))      # a file name need not be valid text
    return outcome.decision.exit_code


if __name__ == "__main__":
    sys.exit(main())
