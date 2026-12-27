"""Which test files to run when there is no time for all of them (D-75).

This only chooses what runs. Whether something is broken is still decided by the tests, by the same rules as always.

A test file has a link to the change when it was changed itself, when it is named after a changed file, or when it uses
the name of something that was changed: a function, a class, a constant or the file. A name that more than half of the
test files use says nothing. Files with a link come first, then those that share the most uncommon words with the change.
"""

from __future__ import annotations

import ast
import math
import re
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath

from src.check import project as pj

BEST = 5                    # files that run when none has a link; also how many that already failed go first
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_BIG = 1_000_000            # a longer file is data: only its name counts
_DOCUMENTS = (".md", ".rst")


def _read(file: Path) -> str:
    try:
        return file.read_text(encoding="utf-8", errors="replace") if file.stat().st_size <= _BIG else ""
    except OSError:
        return ""


def _own_name(path: str) -> str:
    """What a file is called: ``timed`` for ``timed.py``, and the folder's name for its ``__init__.py``."""
    p = PurePosixPath(path)
    return p.parent.name if p.name in ("__init__.py", "__main__.py") else p.name.partition(".")[0]


def _plain(name: str) -> str:
    """A file's name without the marks of a test or of something private: ``test_timed`` and ``_timed`` are ``timed``."""
    return re.sub(r"^tests?_|_tests?$", "", name.lower()).strip("_")


def _around(text: str, lines: set[int]) -> tuple[set[str], set[str]]:
    """Names of the functions, classes and constants that hold these lines, and the words of the lines and functions."""
    rows = text.splitlines()
    names: set[str] = set()
    wanted = set(lines)

    def look(node: ast.AST, outer: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if not hasattr(child, "lineno"):
                continue
            first = min([child.lineno, *(x.lineno for x in getattr(child, "decorator_list", []))])
            here = lines & set(range(first, child.end_lineno + 1))
            if not here:
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.update((*outer, child.name))
                if not isinstance(child, ast.ClassDef):
                    wanted.update(range(first, child.end_lineno + 1))
                look(child, (*outer, child.name))
            elif isinstance(node, (ast.Module, ast.ClassDef)) and isinstance(child, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                names.update((*outer, *(t.id for t in targets if isinstance(t, ast.Name))))
            elif isinstance(node, (ast.Module, ast.If, ast.Try, ast.With)):
                look(child, outer)

    try:
        look(ast.parse(text), ())
    except (SyntaxError, ValueError, RecursionError):
        pass                                             # not Python, or not yet valid: the words of the lines are left
    return names, {w for n in wanted if 0 < n <= len(rows) for w in _WORD.findall(rows[n - 1])}


def what_changed(cmp: pj.Comparison, copies: pj.Copies, tests: set[str]) -> tuple[set[str], set[str], set[str]]:
    """Names of what was changed, words of the changed code, and the plain names of the changed files. Tests don't count."""
    names: set[str] = set()
    words: set[str] = set()
    files: set[str] = set()
    for path in cmp.changed:
        if path in tests or path in cmp.moved.values():
            continue
        own = _own_name(path)
        names.add(own)
        files.add(_plain(own))
        if path.lower().endswith(_DOCUMENTS):
            continue
        old, new = _read(copies.old / path), _read(copies.new / path)
        gone, come = set(), set()
        for tag, a, b, x, y in SequenceMatcher(None, old.splitlines(), new.splitlines()).get_opcodes():
            if tag != "equal":
                gone.update(range(a + 1, b + 1))
                come.update(range(x + 1, y + 1))
        for text, lines in ((old, gone), (new, come)):
            if lines:
                found, near = _around(text, lines)
                names |= found
                words |= near
    names = {n for n in names if len(n) > 2 and not n.startswith("__")}
    return names, words | names, files - {""}


def order(files: set[str], cmp: pj.Comparison, copies: pj.Copies, first: list[str] = (), failed: set[str] = frozenset()) -> list[tuple[str, bool]]:
    """Every test file, the most related one first, and whether it has a link to the change.

    Args:
        files: All files with tests, also those this change deleted.
        cmp: What changed.
        copies: The old and the new code.
        first: Files that go before all others, because something in them was broken when they last ran.
        failed: Files in which something already failed on the new code; the best few of them go next.
    """
    names, words, changed_files = what_changed(cmp, copies, files)
    text = {f: set(_WORD.findall(_read(copies.new / f) or _read(copies.old / f))) for f in files}
    used_by = Counter(w for has in text.values() for w in has)
    telling = {n for n in names if used_by[n] <= len(files) / 2}

    def rank(f: str) -> tuple:
        shared = sum(math.log(len(files) / used_by[w]) for w in words & text[f])
        kind = (1 if f in cmp.changed else 2 if _plain(_own_name(f)) in changed_files else 3 if telling & text[f] else 4)
        return kind, -round(shared, 6), f

    ranks = {f: rank(f) for f in files}
    ahead = [f for f in dict.fromkeys(first) if f in files]
    ahead += [f for f in sorted(failed & files, key=ranks.get) if f not in ahead][:BEST]
    return [(f, True) for f in ahead] + [(f, ranks[f][0] < 4) for f in sorted(files, key=ranks.get) if f not in ahead]
