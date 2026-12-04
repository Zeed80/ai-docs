"""Regression tests for Package 2B: Qdrant hybrid BM25+dense RRF, aliases, and visual skip-starvation."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from qdrant_client.models import Fusion, FusionQuery, Modifier, SparseVector, SparseVectorParams

from app.db.models import Party, ToolCatalogEntry, ToolSupplier, ToolTypeEnum
from app.vector import qdrant_store
from app.vector.sparse_bm25 import encode_sparse_bm25


def _make_mock_qdrant_client(
    collections: dict[str, tuple[int, dict | None]] | None = None,
) -> MagicMock:
    """Build an in-memory mock QdrantClient tracking collections, aliases, and queries."""
    state: dict[str, tuple[int, dict | None]] = dict(collections or {})
    aliases: dict[str, str] = {}
    client = MagicMock()

    def _get_collections():
        return SimpleNamespace(
            collections=[SimpleNamespace(name=name) for name in state],
        )

    def _get_collection(name: str):
        if name not in state:
            raise KeyError(f"Collection {name} not found")
        dim, sparse_cfg = state[name]
        return SimpleNamespace(
            config=SimpleNamespace(
                params=SimpleNamespace(
                    vectors=SimpleNamespace(size=dim),
                    sparse_vectors=sparse_cfg,
                )
            ),
            points_count=0,
        )

    def _create_collection(**kwargs):
        name = kwargs["collection_name"]
        dim = kwargs["vectors_config"].size
        sparse_cfg = kwargs.get("sparse_vectors_config")
        state[name] = (dim, sparse_cfg)

    def _update_collection(**kwargs):
        name = kwargs["collection_name"]
        dim, _ = state[name]
        state[name] = (dim, kwargs.get("sparse_vectors_config"))

    def _delete_collection(name: str):
        state.pop(name, None)

    def _update_collection_aliases(*, change_aliases_operations):
        for op in change_aliases_operations:
            aliases[op.create_alias.alias_name] = op.create_alias.collection_name

    def _query_points(**kwargs):
        return SimpleNamespace(points=[])

    client.get_collections.side_effect = _get_collections
    client.get_collection.side_effect = _get_collection
    client.create_collection.side_effect = _create_collection
    client.update_collection.side_effect = _update_collection
    client.delete_collection.side_effect = _delete_collection
    client.update_collection_aliases.side_effect = _update_collection_aliases
    client.query_points.side_effect = _query_points
    client._state = state
    client._aliases = aliases
    return client


def test_encode_sparse_bm25_industrial_tokens_and_homoglyphs():
    text = "Фреза CNMG 120408-PM 4425 ГОСТ 12820-80 сталь 12Х18Н10Т"
    sv1 = encode_sparse_bm25(text)
    sv2 = encode_sparse_bm25(text)

    assert isinstance(sv1, SparseVector)
    assert len(sv1.indices) > 0
    assert len(sv1.indices) == len(sv1.values)
    assert all(idx > 0 for idx in sv1.indices)
    assert all(val > 0.0 for val in sv1.values)
    assert sv1.indices == sorted(sv1.indices)
    assert sv1.indices == sv2.indices
    assert sv1.values == pytest.approx(sv2.values)

    # Homoglyph normalization: Cyrillic "12Х18Н10Т" overlaps with Latin "12x18h10t".
    cyr_vec = encode_sparse_bm25("12Х18Н10Т")
    lat_vec = encode_sparse_bm25("12x18h10t")
    assert cyr_vec is not None and lat_vec is not None
    assert set(lat_vec.indices).issubset(set(cyr_vec.indices))

    # Compound code and prefixed single-digit diameter indexing.
    compound = encode_sparse_bm25("12820-80")
    assert compound is not None
    assert len(compound.indices) == 3  # 12820, 80, 12820-80

    assert encode_sparse_bm25("") is None
    assert encode_sparse_bm25("   ") is None
    assert encode_sparse_bm25(None) is None


def test_ensure_collection_creates_upgrades_sparse_and_updates_documents_alias(monkeypatch):
    client = _make_mock_qdrant_client(collections={"documents__legacy": (4096, None)})
    monkeypatch.setattr(qdrant_store, "get_client", lambda: client)

    # New normal collection gets sparse "bm25" with Modifier.IDF and documents_active alias.
    qdrant_store.ensure_collection("documents", vector_size=4096)
    create_kwargs = client.create_collection.call_args.kwargs
    assert create_kwargs["collection_name"] == "documents"
    assert qdrant_store.SPARSE_BM25_VECTOR_NAME in create_kwargs["sparse_vectors_config"]
    assert create_kwargs["sparse_vectors_config"][
        qdrant_store.SPARSE_BM25_VECTOR_NAME
    ] == SparseVectorParams(modifier=Modifier.IDF)
    assert client._aliases["documents_active"] == "documents"

    # Existing collection lacking "bm25" is upgraded via update_collection + alias updated.
    qdrant_store.ensure_collection("documents__legacy", vector_size=4096)
    update_kwargs = client.update_collection.call_args.kwargs
    assert update_kwargs["collection_name"] == "documents__legacy"
    assert update_kwargs["sparse_vectors_config"][
        qdrant_store.SPARSE_BM25_VECTOR_NAME
    ] == SparseVectorParams(modifier=Modifier.IDF)
    assert client._aliases["documents_active"] == "documents__legacy"

    # Visual collection stays dense-only (no sparse_vectors_config).
    client.create_collection.reset_mock()
    qdrant_store.ensure_collection(qdrant_store.COLLECTION_TOOL_CATALOG_VISUAL, vector_size=1536)
    visual_kwargs = client.create_collection.call_args.kwargs
    assert "sparse_vectors_config" not in visual_kwargs


def test_resolve_scoped_collection_preserves_legacy_2560_and_versions_4096(monkeypatch):
    sparse_cfg = {qdrant_store.SPARSE_BM25_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF)}
    client = _make_mock_qdrant_client(collections={"tool_catalog": (2560, sparse_cfg)})
    monkeypatch.setattr(qdrant_store, "get_client", lambda: client)

    fake_profile = SimpleNamespace(
        model_key="qwen3_embedding_8b",
        dimension=4096,
        distance_metric="cosine",
    )
    monkeypatch.setattr("app.ai.embeddings.get_active_embedding_profile", lambda: fake_profile)

    # Matching 2560-d reuses existing concrete "tool_catalog" without touching it.
    reused = qdrant_store.resolve_scoped_collection("tool_catalog", vector_size=2560)
    assert reused == "tool_catalog"
    assert client._aliases["tool_catalog_active"] == "tool_catalog"
    client.delete_collection.assert_not_called()

    # Switching to 4096-d creates versioned collection, keeps "tool_catalog" intact.
    versioned = qdrant_store.resolve_scoped_collection("tool_catalog", vector_size=4096)
    assert versioned == "tool_catalog__qwen3_embedding_8b__4096_cosine"
    assert "tool_catalog" in client._state
    assert client._state["tool_catalog"][0] == 2560
    assert versioned in client._state
    assert client._state[versioned][0] == 4096
    assert client._aliases["tool_catalog_active"] == versioned
    assert client._aliases.get("tool_catalog") is None
    client.delete_collection.assert_not_called()


def test_hybrid_search_sends_two_prefetch_branches_and_rrf(monkeypatch):
    sparse_cfg = {qdrant_store.SPARSE_BM25_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF)}
    client = _make_mock_qdrant_client(
        collections={
            "documents": (4, sparse_cfg),
            "tool_catalog": (4, sparse_cfg),
        }
    )
    monkeypatch.setattr(qdrant_store, "get_client", lambda: client)

    # 1. search_similar with query_text uses Prefetch(["", "bm25"]) + Fusion.RRF
    qdrant_store.search_similar(
        [0.1, 0.2, 0.3, 0.4],
        collection_name="documents",
        limit=10,
        score_threshold=0.25,
        query_text="ГОСТ 12820-80",
    )
    sim_kwargs = client.query_points.call_args.kwargs
    assert sim_kwargs["collection_name"] == "documents"
    assert isinstance(sim_kwargs["query"], FusionQuery)
    assert sim_kwargs["query"].fusion == Fusion.RRF
    assert len(sim_kwargs["prefetch"]) == 2
    assert sim_kwargs["prefetch"][0].using == ""
    assert sim_kwargs["prefetch"][0].score_threshold == 0.25
    assert sim_kwargs["prefetch"][1].using == "bm25"
    assert isinstance(sim_kwargs["prefetch"][1].query, SparseVector)

    # 2. search_tool_catalog with query_text uses Prefetch(["", "bm25"]) + Fusion.RRF
    client.query_points.reset_mock()
    qdrant_store.search_tool_catalog(
        [0.1, 0.2, 0.3, 0.4],
        limit=15,
        query_text="CNMG 120408",
    )
    cat_kwargs = client.query_points.call_args.kwargs
    assert cat_kwargs["collection_name"] == "tool_catalog"
    assert isinstance(cat_kwargs["query"], FusionQuery)
    assert cat_kwargs["query"].fusion == Fusion.RRF
    assert len(cat_kwargs["prefetch"]) == 2
    assert cat_kwargs["prefetch"][0].using == ""
    assert cat_kwargs["prefetch"][1].using == "bm25"
    assert isinstance(cat_kwargs["prefetch"][1].query, SparseVector)

    # 3. Upsert attaches both dense and sparse vectors when collection supports bm25
    qdrant_store.upsert_tool_catalog_entry(
        "entry-1",
        [0.1, 0.2, 0.3, 0.4],
        tool_type="insert",
        name="Пластина CNMG 120408-PM",
        part_number="CNMG 120408-PM",
        diameter_mm=12.7,
    )
    upserted_point = client.upsert.call_args.kwargs["points"][0]
    assert isinstance(upserted_point.vector, dict)
    assert "" in upserted_point.vector
    assert isinstance(upserted_point.vector["bm25"], SparseVector)


@pytest.mark.asyncio
async def test_catalog_visual_marks_missing_image_skipped_to_prevent_starvation(
    db_session, monkeypatch
):
    from app.tasks import catalog_visual

    party = Party(name="ООО СкипТест", inn="7700000099")
    db_session.add(party)
    await db_session.flush()
    supplier = ToolSupplier(name="ООО СкипТест", is_active=True, main_supplier_id=party.id)
    db_session.add(supplier)
    await db_session.flush()

    entry = ToolCatalogEntry(
        supplier_id=supplier.id,
        part_number="SKIP-1",
        name="Фреза с потерянной картинкой",
        tool_type=ToolTypeEnum.endmill,
        is_active=True,
        image_path="tool-catalogs/missing/crop_1.webp",
        image_kind="crop",
        metadata_=None,
    )
    db_session.add(entry)
    await db_session.commit()

    async def _fake_vl_info():
        return {"model": "vl-test-model", "dim": 4}

    def _missing_file(_path: str):
        raise FileNotFoundError("object missing in minio")

    @asynccontextmanager
    async def _use_existing_session():
        yield db_session

    async def _fake_session_factory():
        return _use_existing_session

    requeue_mock = MagicMock()
    monkeypatch.setattr("app.ai.vl_embeddings.vl_info", _fake_vl_info)
    monkeypatch.setattr("app.storage.download_file", _missing_file)
    monkeypatch.setattr(
        "app.vector.qdrant_store.ensure_visual_catalog_collection", lambda dim: None
    )
    monkeypatch.setattr(catalog_visual, "_session", _fake_session_factory)
    monkeypatch.setattr(catalog_visual.visual_index_batch, "apply_async", requeue_mock)

    result = await catalog_visual._visual_index_async(document_id=None, model=None)

    assert result["status"] == "complete"
    assert result["indexed"] == 0
    assert result["skipped"] == 1
    assert result["remaining"] == 0
    requeue_mock.assert_not_called()

    await db_session.refresh(entry)
    assert entry.metadata_[catalog_visual.SKIP_MODEL_KEY] == "vl-test-model"

    # Re-running must immediately report complete with 0 entries instead of re-downloading.
    second = await catalog_visual._visual_index_async(document_id=None, model=None)
    assert second == {"status": "complete", "indexed": 0}
