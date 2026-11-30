"""Unified memory access layer for AgentSession.

Wraps the existing /api/memory endpoints so the agent loop doesn't
need to know the HTTP details.  All calls are async (httpx) and
fire-and-forget where appropriate.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_MEMORY_CONTEXT_TAG_OPEN = "<memory-context>"
_MEMORY_CONTEXT_TAG_CLOSE = "</memory-context>"

# Max chars for the evidence pack injected into the model context. Retrieval can
# inspect far more records server-side; this only bounds the final LLM payload.
_MAX_MEMORY_CHARS = 8000
_MEMORY_PAGE_SIZE = 20


class MemoryManager:
    """Thin async wrapper around the project's /api/memory HTTP endpoints.

    Usage in AgentSession::

        mgr = MemoryManager(base_url="http://localhost:8000", headers={"X-API-Key": key})
        context_block = await mgr.prefetch(user_text)
        # inject context_block as a system-level user message before the LLM call

        asyncio.create_task(mgr.sync_turn(user_text, assistant_text))
    """

    def __init__(
        self,
        base_url: str,
        max_chars: int = _MAX_MEMORY_CHARS,
        timeout: float = 25.0,
        headers: dict | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._max_chars = max_chars
        self._timeout = timeout
        self._headers: dict = headers or {}

    async def prefetch(self, query: str, session_id: str = "") -> str:
        """Search memory for context relevant to *query*.

        Calls ``POST /api/memory/search``.

        Returns a formatted ``<memory-context>`` block, or an empty string
        if nothing relevant was found or the call failed.
        """
        if not query.strip():
            return ""
        try:
            async with httpx.AsyncClient(timeout=self._timeout, headers=self._headers) as client:
                data = await self._read_memory_pages(client, query, session_id=session_id)
        except Exception as exc:
            logger.debug("memory prefetch failed (non-fatal): %s", exc)
            return ""

        hits: list[dict] = data
        if not hits:
            return ""

        # Deduplicate: auto_hybrid may return the same fact from SQL and vector paths.
        # Keep first occurrence by canonical_key, falling back to (title, source) pair.
        seen: set[str] = set()
        deduped: list[dict] = []
        for hit in hits:
            key = str(
                hit.get("canonical_key") or f"{hit.get('title', '')}\x00{hit.get('source', '')}"
            )
            if key not in seen:
                seen.add(key)
                deduped.append(hit)
        hits = deduped

        lines: list[str] = []
        total_chars = 0
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            title = str(hit.get("title") or hit.get("kind") or "memory")
            summary = str(hit.get("summary") or "")[:800]
            source = str(hit.get("source") or "memory")
            refs: list[str] = []
            doc_id = hit.get("source_document_id") or hit.get("document_id")
            if doc_id:
                refs.append(f"doc_id={doc_id}")
            if hit.get("evidence_page"):
                refs.append(f"page={hit['evidence_page']}")
            if source == "graph_node" and hit.get("id"):
                refs.append(f"node_id={hit['id']}")
            ref_str = f" ({', '.join(refs)})" if refs else ""
            line = f"- [{source}] {title}{ref_str}: {summary}".strip()
            if not summary and not title:
                continue
            if total_chars + len(line) > self._max_chars:
                break
            lines.append(line)
            total_chars += len(line)

        if not lines:
            return ""

        return self.build_context_block("\n".join(lines))

    async def _read_memory_pages(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        session_id: str = "",
    ) -> list[dict]:
        body: dict[str, Any] = {
            "query": query[:500],
            "limit": _MEMORY_PAGE_SIZE,
            "include_graph": True,
            # The 4B reranker took 14-26 s on the CPU node, past the turn's
            # 12 s wait, so it was off here (2026-10-20). The 0.6B one takes
            # 4-6 s and ranks memory better (MRR 0.82 vs 0.52 unreranked).
            "rerank": True,
        }
        if session_id:
            body["session_id"] = session_id
            body["scope"] = "session"
        resp = await client.post(
            f"{self._base_url}/api/memory/query",
            json=body,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        pack = [h for h in (data.get("evidence_pack") or []) if isinstance(h, dict)]
        # Preserve compact graph relations instead of discarding graph_nodes/edges
        graph_nodes = {
            str(n.get("id")): n.get("title") or n.get("node_type") or str(n.get("id"))[:8]
            for n in (data.get("graph_nodes") or [])
            if isinstance(n, dict) and n.get("id")
        }
        for edge in (data.get("graph_edges") or [])[:8]:
            if not isinstance(edge, dict):
                continue
            src = graph_nodes.get(str(edge.get("source_node_id")), "")
            dst = graph_nodes.get(str(edge.get("target_node_id")), "")
            etype = edge.get("edge_type") or "related"
            if src and dst:
                pack.append(
                    {
                        "source": "graph_edge",
                        "title": f"{src} —[{etype}]→ {dst}",
                        "summary": str(edge.get("reason") or ""),
                        "id": edge.get("source_node_id"),
                    }
                )
        return pack

    async def sync_turn(
        self,
        user_text: str,
        assistant_text: str,
        *,
        session_id: str = "",
    ) -> None:
        """Persist chat turn into long-term memory.

        The server stores this as episodic memory. Failures are non-fatal
        because chat delivery must not depend on memory indexing.
        """
        if not user_text.strip() and not assistant_text.strip():
            return
        try:
            async with httpx.AsyncClient(timeout=self._timeout, headers=self._headers) as client:
                await client.post(
                    f"{self._base_url}/api/memory/chat-turn",
                    json={
                        "user_text": user_text,
                        "assistant_text": assistant_text,
                        "session_id": session_id or None,
                        "scope": "session",
                        "metadata": {"source": "agent_auto_memory"},
                    },
                )
        except Exception as exc:
            logger.debug("memory sync_turn failed (non-fatal): %s", exc)

    @staticmethod
    def build_context_block(raw: str) -> str:
        return f"{_MEMORY_CONTEXT_TAG_OPEN}\n{raw}\n{_MEMORY_CONTEXT_TAG_CLOSE}"
