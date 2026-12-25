"""Python loads this at start-up in every process that has this folder on its path: it switches the watcher on.

Then it hands over to the ``sitecustomize`` it stands in front of, if the user's Python has one.
"""

import os
import sys

if os.environ.get("BR_CHECK") and sys.version_info >= (3, 8):
    import br_check_guard  # noqa: F401


def _next():
    here = os.path.dirname(os.path.abspath(__file__))
    finder = next(f for f in sys.meta_path if getattr(f, "__name__", "") == "PathFinder")
    spec = finder.find_spec("sitecustomize", [p for p in sys.path if os.path.abspath(p) != here])
    if spec is not None and spec.loader is not None:
        module = type(sys)("sitecustomize")
        module.__spec__, module.__loader__, module.__file__ = spec, spec.loader, spec.origin
        spec.loader.exec_module(module)


_next()
