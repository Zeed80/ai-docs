"""ComfyUI server hook: evict AI Docs LLM servers (Strata, Project Maya, GPU-Ollama,
vLLM, llama.cpp) from VRAM right before ComfyUI queues any prompt.

Works for BOTH:
- direct ComfyUI browser/API sessions on port 8188;
- embedded Studio sessions (backed by a short debounce in AI Docs' gpu_lock).

Zero external dependencies (Python stdlib only). Fails open if AI Docs is unreachable.
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

NODE_CLASS_MAPPINGS: dict[str, Any] = {}
NODE_DISPLAY_NAME_MAPPINGS: dict[str, str] = {}

logger = logging.getLogger("ai_docs_gpu_handoff")
_DEFAULT_ENV_FILE = "/home/project/document-invoices-ai_codex/infra/.env"
_REGISTERED = False


def _read_key_from_env_file(path: str) -> str:
    try:
        for raw_line in Path(path).read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "AGENT_SERVICE_KEY":
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def _resolve_target() -> tuple[str, str]:
    backend_url = (os.environ.get("AI_DOCS_BACKEND_URL") or "").strip().rstrip("/")
    if not backend_url:
        backend_url = "http://backend:8000" if Path("/.dockerenv").exists() else "https://127.0.0.1"
    api_key = (
        os.environ.get("AI_DOCS_SERVICE_KEY") or os.environ.get("AGENT_SERVICE_KEY") or ""
    ).strip()
    if not api_key:
        env_file = (os.environ.get("AI_DOCS_ENV_FILE") or _DEFAULT_ENV_FILE).strip()
        api_key = _read_key_from_env_file(env_file)
    return backend_url, api_key


def _ssl_context_for(url: str) -> ssl.SSLContext | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return None
    if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def evict_llm_vram_before_prompt(json_data: Any) -> Any:
    """ComfyUI ``on_prompt_handler`` callback: ask AI Docs to free LLM VRAM first."""
    if os.environ.get("AI_DOCS_GPU_HANDOFF_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        return json_data
    backend_url, api_key = _resolve_target()
    url = f"{backend_url}/api/comfyui-admin/free-gpu"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25, context=_ssl_context_for(url)) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        if (
            body.get("strata_unloaded")
            or body.get("maya_unloaded")
            or body.get("seppia_unloaded")
            or body.get("ollama_unloaded")
            or body.get("containers_stopped")
        ):
            logger.info("[ai-docs-gpu-handoff] freed LLM VRAM before prompt: %s", body)
    except Exception as exc:  # noqa: BLE001 — fail-open so ComfyUI never breaks
        logger.warning("[ai-docs-gpu-handoff] free-gpu request skipped (%s): %s", url, exc)
    return json_data


def _register() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from server import PromptServer  # type: ignore[import-not-found]

        instance = getattr(PromptServer, "instance", None)
        if instance is not None and hasattr(instance, "add_on_prompt_handler"):
            instance.add_on_prompt_handler(evict_llm_vram_before_prompt)
            _REGISTERED = True
            logger.info("[ai-docs-gpu-handoff] registered on_prompt_handler")
    except Exception as exc:  # noqa: BLE001
        logger.debug("[ai-docs-gpu-handoff] PromptServer unavailable: %s", exc)


_register()
