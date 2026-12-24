"""
pytest plugin that records real caller -> callee pairs inside one package.

Loaded with `-p trace_plugin`. Reads TRACE_ROOT (package parent directory),
TRACE_OUT (JSON output) and TRACE_TRANSPARENT (comma-separated qualnames of
decorator wrappers to look through, so a call via a wrapper counts as a call to
the wrapped function). Needs Python 3.12+ for sys.monitoring.
"""

import json
import os
import sys

ROOT = os.path.normcase(os.path.realpath(os.environ["TRACE_ROOT"])) + os.sep
OUT = os.environ["TRACE_OUT"]
TRANSPARENT = set(filter(None, os.environ.get("TRACE_TRANSPARENT", "").split(",")))
GENERATED = os.environ.get("TRACE_GENERATED", "")  # prefix of generated wrapper functions to look through
CO_OPTIMIZED = 0x1

_files = {}
_edges = set()
_seen = set()


def _rel(filename):
    """Repo-relative path, "" for generated code, None for code outside the package."""
    try:
        return _files[filename]
    except KeyError:
        if filename.startswith("<"):
            rel = "" if "importlib" not in filename else None
        else:
            full = os.path.normcase(os.path.realpath(filename))
            rel = os.path.realpath(filename)[len(ROOT):].replace("\\", "/") if full.startswith(ROOT) else None
        _files[filename] = rel
        return rel


def _first_arg(frame):
    code = frame.f_code
    return frame.f_locals.get(code.co_varnames[0]) if code.co_argcount else None


def _on_start(code, offset):
    callee_file = _rel(code.co_filename)
    if not callee_file or not code.co_flags & CO_OPTIMIZED or code.co_qualname in TRANSPARENT:
        # Outside the package, a module/class body, or a wrapper: never report this code again.
        return sys.monitoring.DISABLE
    frame = sys._getframe(1)
    caller = frame.f_back
    if caller is None or (code.co_name != "__init__" and (caller.f_code, code) in _seen):
        return
    while caller is not None:
        rel = _rel(caller.f_code.co_filename)
        if rel is None:
            return  # called from the stdlib, a dependency or the test runner
        name = caller.f_code.co_qualname
        if not rel and not (GENERATED and name.startswith(GENERATED)):
            return  # called from exec'd code, which isn't in any source file
        if rel and name not in TRANSPARENT:
            break
        caller = caller.f_back
    if caller is None:
        return

    is_init = code.co_name == "__init__"
    pair = (caller.f_code, code)
    if not is_init and pair in _seen:
        return
    _seen.add(pair)

    callee, module = code.co_qualname, None
    if is_init:
        obj = _first_arg(frame)
        # `Sub()` runs Base.__init__ if Sub doesn't define one: credit Sub. A super().__init__()
        # call has the same object as first argument in the caller: credit the base class.
        if caller.f_code.co_name != "__init__" or _first_arg(caller) is not obj:
            cls = type(obj)
            callee, module = f"{cls.__qualname__}.__init__", cls.__module__
    _edges.add((rel, caller.f_code.co_qualname, callee_file, callee, module))


def pytest_sessionstart(session):
    sys.monitoring.use_tool_id(sys.monitoring.PROFILER_ID, "trace_plugin")
    sys.monitoring.register_callback(sys.monitoring.PROFILER_ID, sys.monitoring.events.PY_START, _on_start)
    sys.monitoring.set_events(sys.monitoring.PROFILER_ID, sys.monitoring.events.PY_START)


def pytest_sessionfinish(session, exitstatus):
    sys.monitoring.set_events(sys.monitoring.PROFILER_ID, 0)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(sorted(_edges, key=str), fh)
