"""Unit tests for Qdrant atomic alias repointing and orphan collection hygiene (RAG-01)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from qdrant_client.models import CreateAliasOperation, DeleteAliasOperation

from app.vector import qdrant_store


class _FakeQdrantClient:
    def __init__(
        self,
        collections: dict[str, tuple[int, int, bool]],
        aliases: dict[str, str] | None = None,
    ) -> None:
        # name -> (points_count, vector_size, has_sparse_bm25)
        self.collections = dict(collections)
        self.aliases = dict(aliases or {})
        self.alias_batches: list[list] = []
        self.deleted: list[str] = []

    def get_collections(self):
        return SimpleNamespace(
            collections=[SimpleNamespace(name=n) for n in sorted(self.collections)]
        )

    def get_collection(self, name: str):
        pts, vsize, has_sparse = self.collections[name]
        sparse_cfg = {"bm25": object()} if has_sparse else None
        return SimpleNamespace(
            points_count=pts,
            config=SimpleNamespace(
                params=SimpleNamespace(
                    vectors=SimpleNamespace(size=vsize),
                    sparse_vectors=sparse_cfg,
                )
            ),
        )

    def get_aliases(self):
        return SimpleNamespace(
            aliases=[
                SimpleNamespace(alias_name=a, collection_name=c)
                for a, c in sorted(self.aliases.items())
            ]
        )

    def update_collection_aliases(self, *, change_aliases_operations: list):
        self.alias_batches.append(list(change_aliases_operations))
        for op in change_aliases_operations:
            if isinstance(op, DeleteAliasOperation):
                self.aliases.pop(op.delete_alias.alias_name, None)
            elif isinstance(op, CreateAliasOperation):
                self.aliases[op.create_alias.alias_name] = op.create_alias.collection_name

    def delete_collection(self, name: str):
        self.collections.pop(name, None)
        self.deleted.append(name)


def _patch_profile(monkeypatch: pytest.MonkeyPatch):
    prof = SimpleNamespace(
        model_key="qwen3_embedding_4b_ollama",
        provider_model="qwen3-embedding:4b-q8_0",
        dimension=2560,
        distance_metric="cosine",
        collection_name="documents__qwen3_embedding_4b_ollama__2560_cosine",
    )
    monkeypatch.setattr("app.ai.embeddings.get_active_embedding_profile", lambda: prof)
    return prof


def test_ensure_collection_alias_atomically_repoints_existing_alias():
    fake = _FakeQdrantClient(
        collections={
            "documents__old__4096_cosine": (0, 4096, True),
            "documents__new__2560_cosine": (10, 2560, True),
        },
        aliases={"documents_active": "documents__old__4096_cosine"},
    )
    ok = qdrant_store.ensure_collection_alias(
        "documents_active", "documents__new__2560_cosine", client=fake
    )
    assert ok is True
    assert fake.aliases["documents_active"] == "documents__new__2560_cosine"
    assert len(fake.alias_batches) == 1
    assert isinstance(fake.alias_batches[0][0], DeleteAliasOperation)
    assert isinstance(fake.alias_batches[0][1], CreateAliasOperation)

    # Calling again when already aligned is a fast no-op
    assert (
        qdrant_store.ensure_collection_alias(
            "documents_active", "documents__new__2560_cosine", client=fake
        )
        is True
    )
    assert len(fake.alias_batches) == 1


def test_hygiene_prunes_empty_orphans_and_never_deletes_non_empty_documents(
    monkeypatch: pytest.MonkeyPatch,
):
    _patch_profile(monkeypatch)
    fake = _FakeQdrantClient(
        collections={
            "documents__qwen3_embedding_4b_ollama__2560_cosine": (318, 2560, True),
            "documents__qwen3_embedding_8b_ollama__4096_cosine": (0, 4096, True),
            "documents__legacy_backup__4096_cosine": (42, 4096, True),
            "correction_triggers__qwen3_embedding_8b_ollama__4096_cosine": (0, 4096, True),
            "connector_triggers__qwen3_embedding_4b_ollama__2560_cosine": (85, 2560, True),
            "connector_triggers__qwen3_embedding_8b_ollama__4096_cosine": (137, 4096, True),
            "tool_catalog": (45272, 2560, True),
            "tool_catalog_visual": (32961, 1024, False),
        },
    )

    report = qdrant_store.sync_qdrant_aliases_and_hygiene(
        prune_empty_inactive=True,
        prune_inactive_triggers=False,
        client=fake,
    )
    # Empty 8B shells deleted; non-empty legacy documents and 8B triggers preserved
    assert sorted(report["deleted_collections"]) == [
        "correction_triggers__qwen3_embedding_8b_ollama__4096_cosine",
        "documents__qwen3_embedding_8b_ollama__4096_cosine",
    ]
    assert "documents__legacy_backup__4096_cosine" in fake.collections
    assert "documents__legacy_backup__4096_cosine" in report["skipped_non_empty_collections"]
    assert "connector_triggers__qwen3_embedding_8b_ollama__4096_cosine" in fake.collections

    # All active aliases synced
    assert fake.aliases["documents_active"] == "documents__qwen3_embedding_4b_ollama__2560_cosine"
    assert (
        fake.aliases["connector_triggers_active"]
        == "connector_triggers__qwen3_embedding_4b_ollama__2560_cosine"
    )
    assert fake.aliases["tool_catalog_visual_active"] == "tool_catalog_visual"

    # Now prune inactive triggers when explicitly enabled (still never touches documents!)
    report2 = qdrant_store.sync_qdrant_aliases_and_hygiene(
        prune_empty_inactive=True,
        prune_inactive_triggers=True,
        client=fake,
    )
    assert report2["deleted_collections"] == [
        "connector_triggers__qwen3_embedding_8b_ollama__4096_cosine"
    ]
    assert "documents__legacy_backup__4096_cosine" in fake.collections
