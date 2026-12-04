"""Dependency-inversion ports for domain modules needing API/app adapters (ARCH-04).

Domain modules must not statically import ``app.api.*`` or ``app.main``.
These thin runtime ports resolve the target adapters lazily via
``importlib.import_module`` so both the architectural layer boundary stays clean
and existing test patches (e.g. ``patch("app.api.web_search.fetch_page", ...)``)
continue to intercept calls transparently.
"""

from __future__ import annotations

import importlib
import uuid
from typing import Any


def get_openapi_spec() -> dict[str, Any]:
    """Return the live FastAPI OpenAPI schema without a static domain -> main import."""
    main_mod = importlib.import_module("app.main")
    return main_mod.app.openapi()


async def decide_approval_port(
    approval_id: uuid.UUID,
    payload: Any,
    db: Any,
    actor: Any,
) -> Any:
    """Invoke the canonical approval decision handler via runtime port."""
    approvals_mod = importlib.import_module("app.api.approvals")
    return await approvals_mod.decide_approval(approval_id, payload, db, actor)


async def fetch_web_page_port(
    url: str,
    *,
    screenshot: bool = False,
    max_chars: int = 20000,
) -> Any:
    """Fetch a web page through the web_search adapter via runtime port."""
    ws_mod = importlib.import_module("app.api.web_search")
    req = ws_mod.WebFetchRequest(url=url, screenshot=screenshot, max_chars=max_chars)
    return await ws_mod.fetch_page(req)
