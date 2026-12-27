"""The watcher of ``blastradius check`` inside the checked project's Python (standard library only, Python 3.8+).

Loaded by the pytest plugin and, through ``sitecustomize.py`` next to it, by every Python process the tests start. An
audit hook does it, not a replacement for ``open``, so tests that mock ``open`` are unaffected. It

* refuses writes to the real project,
* notes code and changed files read from the real project or another checkout of it,
* refuses to start child Pythons in a way that keeps this file out (their own ``env``, ``-I``, ``-E``, ``-S``, also
  inside a shell command),
* points the import path of an editable install at the copy.

It cannot see what C code or a program that is not Python does, nor what a shell script starts. Tests may look at which
modules a fresh Python has loaded, so nothing is imported here that Python has not loaded by itself.
"""

import os
import sys

_had_atexit = "atexit" in sys.modules
import atexit  # noqa: E402

if not _had_atexit:
    del sys.modules["atexit"]             # built in; the next import finds it again

if os.environ.pop("BR_CHECK_MAIN", None):
    import json, re  # noqa: E401, F401    # pytest itself: before the project's folder, with perhaps a types.py, is on the path

MARK = "BlastRadius stopped a test from changing your real project"
_EACCES = 13                              # errno.EACCES, the same on Linux and macOS
_ENV = os.environ["BR_CHECK"]             # the file with our settings
with open(_ENV, encoding="utf-8") as _f:
    _CFG = eval(_f.read(), {"__builtins__": {}, "true": True, "false": False})  # our own JSON
ROOT = _CFG["root"]                       # the temporary copy (resolved path)
_REAL = tuple(_CFG["real"])               # the real project (and its git folder), resolved
_PREFIX = _CFG["prefix"]                  # the Python environment, which may sit inside the real project
_OTHER = tuple(_CFG["other_sources"])     # another checkout the project is installed from
_NAMES = frozenset(_CFG["names"])         # top-level names the project provides
_CHANGED = frozenset(_CFG["changed"])     # full real paths of the files that changed
ONLY = tuple(_CFG.get("only", ()))        # the tests to run, or folders, files and classes of them; empty: all
LISTING = bool(_CFG.get("listing"))       # only find the files with tests
_OUT = open(_CFG["events"], "a", encoding="utf-8")
_WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_CODE = (".py", ".pyc", ".so", ".pyd")
_FOLLOWS = {"os.truncate": (0,), "os.chmod": (0,), "os.chown": (0,), "os.utime": (0,), "sqlite3.connect": (0,)}
_NAMES_ONLY = {"os.remove": (0,), "os.rename": (0, 1), "os.mkdir": (0,), "os.rmdir": (0,), "os.link": (1,),
               "os.symlink": (1,), "shutil.rmtree": (0,), "shutil.move": (0, 1)}
_dirs = {}
_told = set()
on_refuse = [None]                        # the pytest plugin sets this to learn which test was stopped


def emit(**event):
    import json                           # pytest has loaded it; elsewhere this only runs when something went wrong

    _OUT.write(json.dumps(event) + "\n")
    _OUT.flush()


def _inside(path, roots):
    return any(path == r or path.startswith(r + os.sep) for r in roots)


def _text(path):
    if isinstance(path, int) or path is None:
        return None
    try:
        return os.path.abspath(os.fsdecode(path))
    except (TypeError, ValueError):
        return None


def _refuse(path):
    if on_refuse[0]:
        on_refuse[0]()
    emit(e="blocked", path=path, child=on_refuse[0] is None)
    raise PermissionError(_EACCES, MARK, path)


def _tell(kind, path):
    if path not in _told:
        _told.add(path)
        emit(e="outside", kind=kind, path=path)


def _read(path):
    folder, name = os.path.split(path)
    real = _dirs.get(folder)
    if real is None:
        real = _dirs[folder] = os.path.realpath(folder)
    if _inside(real, (_PREFIX, ROOT)) or not _inside(real, _REAL + _OTHER):
        return
    full = os.path.join(real, name)
    if full in _CHANGED:
        _tell("read", full)
    elif name.endswith(_CODE):
        _tell("code", full)


# ---- child processes ------------------------------------------------------------------------------------------
_SHELLS = ("sh", "bash", "dash", "zsh", "ksh")
_BEFORE = ("env", "exec", "command", "nohup", "time", "timeout", "nice", "setsid", "stdbuf", "sudo", "xargs", "uv", "poetry",
           "pipenv", "hatch", "pdm", "do", "then", "else", "if", "while", "until", "!", "{")   # another program may follow


def _python_kind(word, folder=""):
    """"python" for Python itself, "script" for a script Python runs, None for anything else."""
    name = os.path.basename(word)
    for known in ("python", "pypy"):
        if name.startswith(known) and not name[len(known):].strip("0123456789.t"):
            return "python"
    if word.startswith("$") and "PY" in word.upper():         # $PYTHON, $(which python)
        return "python"
    path = os.path.join(folder, word) if os.sep in word else os.path.join(_PREFIX, "bin", word)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as f:
            head = f.read(300)
    except OSError:
        return None
    return "script" if head[:2] == b"#!" and b"python" in head else None


def _own_flags_keep_out(args):
    """Whether Python's own flags (-I, -E, -S, alone or joined to others) keep this file out."""
    args = iter(args)
    for a in args:
        if not a.startswith("-") or a == "-":
            return False
        if a.startswith("--"):
            if a == "--check-hash-based-pycs":
                next(args, None)
            continue
        for i, letter in enumerate(a[1:], 2):
            if letter in "IES":
                return True
            if letter in "cm":
                return False
            if letter in "WX":            # the rest, or the next word, is its value
                if i == len(a):
                    next(args, None)
                break
    return False


def _drops(word):
    """Whether ``NAME=value`` takes this file off a child's path."""
    name, sep, value = word.partition("=")
    return bool(sep) and (name == "BR_CHECK" or name == "PYTHONPATH" and "$PYTHONPATH" not in value and "${PYTHONPATH" not in value)


def _command_shut_out(words, lost, folder=""):
    """Whether one command starts a Python that will not load this file; ``lost``: its environment already does that."""
    seen_env = started_by = False
    for i, word in enumerate(words):
        name = os.path.basename(word)
        if name in _SHELLS:
            for k, a in enumerate(words[i + 1:], i + 1):
                if a.startswith("-") and not a.startswith("--") and "c" in a:
                    return k + 1 < len(words) and _shell_shut_out(words[k + 1], lost)
            return False
        if name == "eval":
            return _shell_shut_out(" ".join(words[i + 1:]), lost)
        kind = _python_kind(word, folder)
        if kind:
            return lost or kind == "python" and _own_flags_keep_out(words[i + 1:])
        if name in _BEFORE:
            seen_env |= name == "env"
            started_by = True
        elif "=" in word and word.partition("=")[0].isidentifier():
            lost |= _drops(word)
        elif seen_env and (word in ("-i", "-", "--ignore-environment") or word in ("PYTHONPATH", "BR_CHECK") or
                           word.startswith(("-u", "--unset=")) and word.endswith(("PYTHONPATH", "BR_CHECK"))):
            lost = True
        elif not (started_by and (word.startswith("-") or words[i - 1].startswith("-") or word == "run"
                                  or word[0:1].isdigit())):       # options of the program before, and their values
            return False                  # an ordinary program; its arguments are not commands
    return False


def _until(text, i, end):
    """The place of the closing ``end`` for the text that starts at ``i``, past quotes and inner parentheses."""
    depth = 0
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 1
        elif c == end and not depth:
            return i
        elif end == ")" and c == "'":
            i = text.index("'", i + 1)
        elif end == ")" and c == '"':
            i = _until(text, i + 1, '"')
        elif c == "$" and text[i + 1:i + 2] == "(":
            i = _until(text, i + 2, ")")
        elif end == ")" and c in "()":
            depth += 1 if c == "(" else -1
        i += 1
    raise ValueError(end)


def _shell_commands(text):
    """The commands of a shell line as lists of words, without redirections and comments, and what is inside $( ) and ` `."""
    text = text.replace("\\\n", "")
    commands, inner, word, target, ends, i = [[]], [], None, False, [], 0

    def close():
        nonlocal word, target
        if word is not None and not target:
            commands[-1].append(word)
        elif word is not None and target == "<<":
            ends.append(word.lstrip("-"))
        if word is not None:
            word, target = None, False

    def substitution(i):
        """Notes a $( ) or ` ` that starts at ``i``; the place after it, or None."""
        if text[i] == "`" or text[i:i + 2] == "$(":
            start = i + (1 if text[i] == "`" else 2)
            stop = _until(text, start, "`" if text[i] == "`" else ")")
            inner.append(text[start:stop])
            return stop + 1
        return None

    while i < len(text):
        c = text[i]
        past = substitution(i)
        if past:
            word, i = (word or "") + "$(" + inner[-1] + ")", past
        elif c == "'":
            stop = text.index("'", i + 1)
            word, i = (word or "") + text[i + 1:stop], stop + 1
        elif c == '"':
            word, i = word or "", i + 1
            stop = _until(text, i, '"')
            while i < stop:
                past = substitution(i)
                if past:
                    word, i = word + "$(" + inner[-1] + ")", past
                    continue
                if text[i] == "\\" and text[i + 1] in '\\"$`':
                    i += 1
                word, i = word + text[i], i + 1
            i = stop + 1
        elif c == "\\":
            word, i = (word or "") + text[i + 1:i + 2], i + 2
        elif c == "#" and word is None:
            while i < len(text) and text[i] != "\n":
                i += 1
        elif c in "<>" or text[i:i + 2] == "&>":
            if word is not None and word.isdigit():
                word = None                               # 2> and the like
            close()
            stop = i
            while stop < len(text) and text[stop] in "<>&|":
                stop += 1
            target, i = text[i:stop], stop
        elif c in ";|&()\n":
            close()
            target = False
            commands.append([])
            i += 1
            while c == "\n" and ends:                      # the text of a << document is no command
                line, _, _ = text[i:].partition("\n")
                i = min(len(text), i + len(line) + 1)
                if line.strip() == ends[0] or i >= len(text):
                    ends.pop(0)
        else:
            if c in " \t\r":
                close()
            else:
                word = (word or "") + c
            i += 1
    close()
    return commands, inner


def _shell_shut_out(text, lost):
    """The same for a whole shell command line."""
    try:
        commands, inner = _shell_commands(text)
    except (ValueError, IndexError):
        return "python" in text           # not a command line this can read
    for command in commands:
        if _command_shut_out(command, lost):
            return True
        if command and (command[0] in ("export", "unset") or all("=" in w for w in command)):      # stays for what follows
            lost |= any(_drops(w) or command[0] == "unset" and w in ("PYTHONPATH", "BR_CHECK") for w in command)
    return any(_shell_shut_out(part, lost) for part in inner)


def _lost(env):
    """Whether a child with this environment (None: ours) will not load this file. A test may have changed ours."""
    try:
        env = {os.fsdecode(k): os.fsdecode(v) for k, v in dict(os.environ if env is None else env).items()}
    except (TypeError, ValueError):
        env = {}
    return env.get("BR_CHECK") != _ENV or \
        os.path.dirname(os.path.abspath(__file__)) not in env.get("PYTHONPATH", "").split(os.pathsep)


def _shut_out(program, args, env, folder=None):
    """Whether a new process is a Python, or starts one, that will not load this file."""
    if isinstance(args, (str, bytes, os.PathLike)):
        args = [args]
    try:
        words = [os.fsdecode(a) for a in args]
        words[:1] = [os.fsdecode(program) if program else words[0]]
        folder = os.fsdecode(folder or "")
    except (TypeError, IndexError):
        return False
    return _command_shut_out(words, _lost(env), folder)


def _start(shut_out, args):
    if _CFG["installed"] and shut_out:
        _tell("child", (args if isinstance(args, str) else " ".join(map(str, args)))[:200])
        # It would load the real project's code, and could write there (its __pycache__ to begin with).
        raise PermissionError(_EACCES, "BlastRadius did not start a Python it can't watch")


def _audit(event, args):
    if event == "open":
        path = _text(args[0])
        if path is None:
            return
        if isinstance(args[2], int) and args[2] & _WRITE:
            real = os.path.realpath(path)
            if _inside(real, _REAL + _OTHER) and not _inside(real, (ROOT,)):
                _refuse(real)
        else:
            _read(path)
    elif event == "subprocess.Popen":
        _start(_shut_out(args[0], args[1] or [args[0]], args[3], args[2]), args[1] or [args[0]])
    elif event in ("os.posix_spawn", "os.exec"):
        _start(_shut_out(args[0], args[1], args[2]), args[1])
    elif event == "os.system":
        _start(_shell_shut_out(os.fsdecode(args[0]), _lost(None)), os.fsdecode(args[0]))
    elif event in _FOLLOWS:
        for i in _FOLLOWS[event]:
            path = _text(args[i])
            if path is not None and _inside(os.path.realpath(path), _REAL + _OTHER):
                _refuse(os.path.realpath(path))
    elif event in _NAMES_ONLY:
        for i in _NAMES_ONLY[event]:
            path = _text(args[i])
            if path is not None:
                real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
                if _inside(real, _REAL + _OTHER):
                    _refuse(real)


def check_modules():
    """Report modules of the project that did not come from the copy."""
    for name, module in list(sys.modules.items()):
        path = getattr(module, "__file__", None)
        if name == "__main__" or not isinstance(path, str):
            continue
        real = os.path.realpath(path)
        if _inside(real, (ROOT,)):
            continue
        if name.partition(".")[0] in _NAMES or (_inside(real, _REAL + _OTHER) and not _inside(real, (_PREFIX,))):
            _tell("code", real)


def _redirect_imports():
    """Entries of the import path that lead into the real project (an editable install) lead into the copy instead."""
    for i, entry in enumerate(sys.path):
        real = os.path.realpath(entry) if entry else ""
        for home in _CFG["homes"]:
            if _inside(real, (home,)) and not _inside(real, (_PREFIX, ROOT)) and os.path.isdir(ROOT + real[len(home):]):
                sys.path[i] = ROOT + real[len(home):]


_redirect_imports()
sys.addaudithook(_audit)
atexit.register(check_modules)
