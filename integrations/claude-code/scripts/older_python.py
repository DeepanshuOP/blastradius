"""What the check needs from Python 3.11, for Python 3.9 and 3.10. Newer versions never load this file."""

from __future__ import annotations

import os
import sys
from pathlib import Path


# In Python's own list on every system, but not in the folder of this one; and in the folder, but not in that list.
ELSEWHERE = {"_msi", "_overlapped", "_scproxy", "_winapi", "msilib", "msvcrt", "nis", "nt", "ossaudiodev", "spwd", "winreg", "winsound",
             "_gdbm", "_dbm", "_tkinter", "_frozen_importlib", "_frozen_importlib_external"}
NOT_LISTED = {"test", "sitecustomize", "usercustomize"}


def stdlib_names() -> frozenset[str]:
    """The standard library's module names, read from its folder. Python has its own list from 3.10 on."""
    folder = Path(os.__file__).parent
    files = [*folder.iterdir(), *(folder / "lib-dynload").glob("*")]
    found = {f.name.partition(".")[0] for f in files if f.suffix in (".py", ".so") or (f / "__init__.py").exists()}
    return frozenset((found | set(sys.builtin_module_names) | ELSEWHERE) - NOT_LISTED)


def prepare() -> None:
    """Put the missing pieces where the check looks for them."""
    import tomli                                # lib/tomli: tomllib is this package, taken into Python 3.11
    sys.modules["tomllib"] = tomli
    if not hasattr(sys, "stdlib_module_names"):
        sys.stdlib_module_names = stdlib_names()
