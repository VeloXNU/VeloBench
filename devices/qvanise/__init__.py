"""qvanise device package: NT01 (PQ83P02) adapter, parser, state worker and executor.

Submodules are imported lazily (PEP 562) so that ``python -m devices.qvanise.worker``
does not execute the package's own imports of worker/executor first.  Eager imports
here trigger runpy's "found in sys.modules prior to execution" warning.
"""
from __future__ import annotations

_LAZY = {
    "QvaniseAdapter": (".adapter", "QvaniseAdapter"),
    "load_config": (".adapter", "load_config"),
    "parse": (".parser", "parse"),
    "parse_bytes": (".parser", "parse_bytes"),
    "StateWorker": (".worker", "StateWorker"),
    "HttpService": (".worker", "HttpService"),
    "worker_main": (".worker", "main"),
    "TaskExecutor": (".executor", "TaskExecutor"),
    "executor_main": (".executor", "main"),
}

__all__ = sorted(_LAZY)


def __getattr__(name: str):
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError("module %r has no attribute %r" % (__name__, name))
    import importlib

    module_path, attribute = target
    module = importlib.import_module(module_path, __name__)
    value = getattr(module, attribute)
    globals()[name] = value
    return value
