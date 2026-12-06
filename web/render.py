#!/usr/bin/env python3
"""HTML entry points for the plugbench web console.

The UI is a static React SPA (``web/static/app.js`` + ``web/templates/index.html``)
that consumes the JSON API under ``/api/*``.  This module deliberately contains
**no presentation logic**: every historical HTML URL returns the same shell and
the browser app routes on ``location.pathname``:

* ``/``              -> dashboard (current device task list)
* ``/devices/<id>``  -> dashboard for one device
* ``/runs/<tag>``    -> run detail

Keeping the shell here means the existing HTTP routes in ``core/service.py``
(and therefore every existing client/bookmark) keep working unchanged.
"""
from __future__ import annotations

from pathlib import Path

_TEMPLATE = Path(__file__).resolve().parent / "templates" / "index.html"

_FALLBACK = (
    "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
    "<title>plugbench</title><link rel='stylesheet' href='/static/plugbench.css'>"
    "</head><body><div id='root'>plugbench 控制台资源缺失：web/templates/index.html"
    " 未找到。</div>"
    "<script defer src='/static/react.production.min.js'></script>"
    "<script defer src='/static/react-dom.production.min.js'></script>"
    "<script defer src='/static/app.js'></script></body></html>"
)


def shell() -> str:
    """Return the static SPA shell (single source of truth: templates/index.html)."""
    try:
        return _TEMPLATE.read_text(encoding="utf-8")
    except OSError:
        return _FALLBACK


# The core service imports these three names; all routes serve the same shell.
def render_index(devices) -> str:  # noqa: ARG001 - signature kept for core
    return shell()


def render_device(view) -> str:  # noqa: ARG001
    return shell()


def render_run(entry) -> str:  # noqa: ARG001
    return shell()
