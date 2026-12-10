"""Qdrant vector store — collection management, upsert, search."""

import uuid

import structlog
from qdrant_client import QdrantClient
from qdrant_client.models import (
    CreateAlias,
    CreateAliasOperation,
    DeleteAlias,
    DeleteAliasOperation,
    Distance,
    FieldCondition,
    Filter,
    Fusion,
    FusionQuery,
    HnswConfigDiff,
    MatchValue,
    Modifier,
    PayloadSchemaType,
    PointStruct,
    Prefetch,
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    SparseVectorParams,
    VectorParams,
)

from app.config import settings
from app.vector.sparse_bm25 import encode_sparse_bm25

logger = structlog.get_logger()

SPARSE_BM25_VECTOR_NAME = "bm25"

COLLECTION = "documents"
COLLECTION_DRAWINGS = "drawings"
COLLECTION_DRAWING_FEATURES = "drawing_features"
COLLECTION_TOOL_CATALOG = "tool_catalog"
# Visual/multimodal vectors of catalog positions (infra/vl-embedding). Kept
# apart from COLLECTION_TOOL_CATALOG on purpose: a different model and a
# different dimension, and one collection holding both would silently compare
# vectors that are not comparable. Its size comes from the running sidecar
# (`/info`), never from a constant here.
COLLECTION_TOOL_CATALOG_VISUAL = "tool_catalog_visual"
# Legacy default, kept only as a last-resort fallback. The real dimension comes
# from the ACTIVE embedding profile — hardcoding it meant that switching the
# embedding model left the fixed-name collections (drawings, drawing_features,
# tool_catalog) on the old size and every write failed on a dimension mismatch.
VECTOR_SIZE = 4096


def active_vector_size(default: int = VECTOR_SIZE) -> int:
    """Vector dimension of the currently assigned embedding model."""
    try:
        from app.ai.embeddings import get_active_embedding_profile

        return int(get_active_embedding_profile().dimension) or default
    except Exception:  # noqa: BLE001 — never block a write path on config lookup
        return default


def get_client() -> QdrantClient:
    kwargs: dict = {"url": settings.qdrant_url, "timeout": 10}
    if getattr(settings, "qdrant_api_key", ""):
        kwargs["api_key"] = settings.qdrant_api_key
    return QdrantClient(**kwargs)


def _collection_vector_size(client: QdrantClient, name: str) -> int | None:
    """Configured vector dimension of an existing collection (None if unknown)."""
    try:
        params = client.get_collection(name).config.params.vectors
    except Exception:  # noqa: BLE001
        return None
    size = getattr(params, "size", None)
    if size:
        return int(size)
    if isinstance(params, dict):
        for value in params.values():
            inner = getattr(value, "size", None)
            if inner:
                return int(inner)
    return None


def _collection_has_sparse_bm25(client: QdrantClient, name: str) -> bool:
    """Return True if the collection is configured with the sparse BM25 vector."""
    try:
        sparse_cfg = client.get_collection(name).config.params.sparse_vectors
    except Exception:  # noqa: BLE001
        return False
    return isinstance(sparse_cfg, dict) and SPARSE_BM25_VECTOR_NAME in sparse_cfg


def ensure_collection_alias(
    alias_name: str,
    target_collection: str,
    *,
    client: QdrantClient | None = None,
) -> bool:
    """Atomically point a Qdrant alias to target_collection without touching concrete collections."""
    if alias_name == target_collection:
        return False
    client = client or get_client()
    try:
        concrete = {c.name for c in client.get_collections().collections}
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "qdrant_alias_collections_check_failed",
            alias=alias_name,
            target=target_collection,
            error=str(exc),
        )
        return False
    if alias_name in concrete:
        return False

    existing_target: str | None = None
    try:
        for item in client.get_aliases().aliases:
            if item.alias_name == alias_name:
                existing_target = item.collection_name
                break
    except Exception:  # noqa: BLE001 — fallback to direct CreateAliasOperation
        existing_target = None

    if existing_target == target_collection:
        return True

    ops: list = []
    if existing_target is not None:
        ops.append(DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=alias_name)))
    ops.append(
        CreateAliasOperation(
            create_alias=CreateAlias(
                collection_name=target_collection,
                alias_name=alias_name,
            )
        )
    )
    try:
        client.update_collection_aliases(change_aliases_operations=ops)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "qdrant_alias_update_failed",
            alias=alias_name,
            target=target_collection,
            error=str(exc),
        )
        return False


SCOPED_VECTOR_SCOPES = (
    "documents",
    "recipe_triggers",
    "connector_triggers",
    "correction_triggers",
)
TRIGGER_VECTOR_SCOPES = (
    "recipe_triggers",
    "connector_triggers",
    "correction_triggers",
)
FIXED_VECTOR_COLLECTIONS = (
    COLLECTION_DRAWINGS,
    COLLECTION_DRAWING_FEATURES,
    COLLECTION_TOOL_CATALOG,
    COLLECTION_TOOL_CATALOG_VISUAL,
)


def _collection_points_count(client: QdrantClient, name: str) -> int:
    try:
        info = client.get_collection(name)
        return int(getattr(info, "points_count", 0) or 0)
    except Exception:  # noqa: BLE001
        return 0


def _infer_collection_scope(name: str) -> str | None:
    if name in FIXED_VECTOR_COLLECTIONS or name in SCOPED_VECTOR_SCOPES:
        return name
    for scope in SCOPED_VECTOR_SCOPES:
        if name.startswith(f"{scope}__"):
            return scope
    return None


def inspect_qdrant_vector_health(*, client: QdrantClient | None = None) -> dict:
    """Inspect Qdrant collections and aliases against the active embedding profile."""
    from app.ai.embeddings import embedding_collection_name, get_active_embedding_profile

    client = client or get_client()
    prof = get_active_embedding_profile()
    active_targets = {
        scope: embedding_collection_name(
            scope=scope,
            model_key=prof.model_key,
            dimension=prof.dimension,
            distance_metric=prof.distance_metric,
        )
        for scope in SCOPED_VECTOR_SCOPES
    }
    concrete = sorted(c.name for c in client.get_collections().collections)
    aliases: dict[str, str] = {}
    try:
        for item in client.get_aliases().aliases:
            aliases[item.alias_name] = item.collection_name
    except Exception:  # noqa: BLE001
        aliases = {}

    collections_info: list[dict] = []
    split_scopes: set[str] = set()
    for name in concrete:
        scope = _infer_collection_scope(name)
        pts = _collection_points_count(client, name)
        vsize = _collection_vector_size(client, name)
        has_sparse = _collection_has_sparse_bm25(client, name)
        if scope in FIXED_VECTOR_COLLECTIONS:
            is_active = True
            is_orphan = False
        elif scope in SCOPED_VECTOR_SCOPES:
            is_active = name == active_targets[scope]
            is_orphan = not is_active
            if is_orphan and pts > 0:
                split_scopes.add(scope)
        else:
            is_active = True
            is_orphan = False
        collections_info.append(
            {
                "name": name,
                "scope": scope,
                "points_count": pts,
                "vector_size": vsize,
                "has_sparse_bm25": has_sparse,
                "is_active_target": is_active,
                "is_inactive_orphan": is_orphan,
            }
        )

    return {
        "active_profile": {
            "model_key": prof.model_key,
            "provider_model": prof.provider_model,
            "dimension": prof.dimension,
            "distance_metric": prof.distance_metric,
            "collection_name": prof.collection_name,
        },
        "active_targets": active_targets,
        "aliases": aliases,
        "collections": collections_info,
        "split_scopes": sorted(split_scopes),
    }


def sync_qdrant_aliases_and_hygiene(
    *,
    prune_empty_inactive: bool = True,
    prune_inactive_triggers: bool = False,
    client: QdrantClient | None = None,
) -> dict:
    """Sync `<scope>_active` aliases to the active embedding profile and safely prune orphans.

    Safety invariant: NEVER deletes a non-empty `documents__*` collection.
    """
    client = client or get_client()
    before = inspect_qdrant_vector_health(client=client)
    concrete_map = {c["name"]: c for c in before["collections"]}
    active_targets: dict[str, str] = before["active_targets"]
    aliases_synced: dict[str, str] = {}

    # 1. Ensure `<scope>_active` (and `<scope>` when not a concrete name) for scoped collections
    for scope, target in active_targets.items():
        if target in concrete_map:
            if ensure_collection_alias(f"{scope}_active", target, client=client):
                aliases_synced[f"{scope}_active"] = target
            if scope not in concrete_map:
                if ensure_collection_alias(scope, target, client=client):
                    aliases_synced[scope] = target

    # 2. Ensure `<fixed>_active` for fixed-name collections
    for fixed in FIXED_VECTOR_COLLECTIONS:
        if fixed in concrete_map:
            if ensure_collection_alias(f"{fixed}_active", fixed, client=client):
                aliases_synced[f"{fixed}_active"] = fixed

    # 3. Safely prune inactive orphan collections
    deleted_collections: list[str] = []
    skipped_non_empty: list[str] = []
    for col in before["collections"]:
        if not col["is_inactive_orphan"]:
            continue
        name = col["name"]
        scope = col["scope"]
        pts = int(col["points_count"])

        should_delete = False
        if pts == 0 and prune_empty_inactive:
            should_delete = True
        elif (
            pts > 0
            and prune_inactive_triggers
            and scope in TRIGGER_VECTOR_SCOPES
            and active_targets.get(scope) in concrete_map
        ):
            should_delete = True
        elif pts > 0:
            skipped_non_empty.append(name)

        if not should_delete:
            continue

        try:
            client.delete_collection(name)
            deleted_collections.append(name)
            logger.info(
                "qdrant_orphan_collection_pruned",
                collection=name,
                scope=scope,
                points_count=pts,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "qdrant_orphan_collection_prune_failed",
                collection=name,
                error=str(exc),
            )

    after = inspect_qdrant_vector_health(client=client)
    return {
        "active_profile": after["active_profile"],
        "aliases_synced": aliases_synced,
        "deleted_collections": deleted_collections,
        "skipped_non_empty_collections": skipped_non_empty,
        "health": after,
    }


def resolve_scoped_collection(
    scope: str,
    vector_size: int | None = None,
    *,
    client: QdrantClient | None = None,
) -> str:
    """Resolve the active concrete collection for a logical scope and maintain aliases."""
    size = vector_size or active_vector_size()
    client = client or get_client()
    existing = {c.name for c in client.get_collections().collections}
    if scope in existing and _collection_vector_size(client, scope) == size:
        ensure_collection_alias(f"{scope}_active", scope, client=client)
        return scope

    target = f"{scope}__dim_{size}_cosine"
    try:
        from app.ai.embeddings import embedding_collection_name, get_active_embedding_profile

        prof = get_active_embedding_profile()
        target = embedding_collection_name(
            scope=scope,
            model_key=prof.model_key,
            dimension=size,
            distance_metric=prof.distance_metric,
        )
    except Exception:  # noqa: BLE001 — fallback to dimension-scoped name
        pass

    ensure_collection(collection_name=target, vector_size=size)
    ensure_collection_alias(f"{scope}_active", target, client=client)
    if scope not in existing:
        ensure_collection_alias(scope, target, client=client)
    return target


def _build_point_vector(
    client: QdrantClient,
    collection_name: str,
    dense_vector: list[float],
    lexical_text: str | None,
) -> list[float] | dict:
    """Attach sparse BM25 vector alongside dense vector when supported by collection."""
    if lexical_text and _collection_has_sparse_bm25(client, collection_name):
        sparse = encode_sparse_bm25(lexical_text)
        if sparse is not None:
            return {"": dense_vector, SPARSE_BM25_VECTOR_NAME: sparse}
    return dense_vector


def ensure_collection(
    collection_name: str = COLLECTION,
    vector_size: int | None = None,
    distance_metric: str = "cosine",
    *,
    recreate_on_mismatch: bool = False,
) -> None:
    """Create Qdrant collection if it doesn't exist.

    When it exists with a DIFFERENT vector size (the embedding model changed),
    either recreate it — losing its points, so the caller must reindex — or
    leave it alone and log loudly. Silently keeping the old size is the worst
    option: every subsequent upsert fails on a dimension mismatch.
    """
    vector_size = vector_size or active_vector_size()
    client = get_client()
    existing = {c.name for c in client.get_collections().collections}
    if collection_name in existing:
        current = _collection_vector_size(client, collection_name)
        if current is not None and current != vector_size:
            if not recreate_on_mismatch:
                logger.warning(
                    "qdrant_collection_dimension_mismatch",
                    collection=collection_name,
                    existing=current,
                    expected=vector_size,
                )
                return
            logger.warning(
                "qdrant_collection_recreated_for_new_dimension",
                collection=collection_name,
                existing=current,
                expected=vector_size,
            )
            client.delete_collection(collection_name)
            existing.discard(collection_name)
    if collection_name not in existing:
        create_kwargs: dict = {
            "collection_name": collection_name,
            "vectors_config": VectorParams(
                size=vector_size,
                distance=_distance(distance_metric),
                hnsw_config=HnswConfigDiff(m=16, ef_construct=100),
            ),
            "quantization_config": ScalarQuantization(
                scalar=ScalarQuantizationConfig(
                    type=ScalarType.INT8,
                    always_ram=True,
                )
            ),
        }
        if collection_name != COLLECTION_TOOL_CATALOG_VISUAL:
            create_kwargs["sparse_vectors_config"] = {
                SPARSE_BM25_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF)
            }
        client.create_collection(**create_kwargs)
        for field, schema_type in [
            ("doc_type", PayloadSchemaType.KEYWORD),
            ("status", PayloadSchemaType.KEYWORD),
            ("content_type", PayloadSchemaType.KEYWORD),
            ("document_id", PayloadSchemaType.KEYWORD),
            ("acl.owner", PayloadSchemaType.KEYWORD),
            ("acl.dept", PayloadSchemaType.KEYWORD),
            ("acl.shared", PayloadSchemaType.BOOL),
        ]:
            client.create_payload_index(
                collection_name=collection_name,
                field_name=field,
                field_schema=schema_type,
            )
        logger.info("qdrant_collection_created", collection=collection_name)
    else:
        if collection_name != COLLECTION_TOOL_CATALOG_VISUAL and not _collection_has_sparse_bm25(
            client, collection_name
        ):
            try:
                client.update_collection(
                    collection_name=collection_name,
                    sparse_vectors_config={
                        SPARSE_BM25_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF)
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "qdrant_sparse_upgrade_skipped",
                    collection=collection_name,
                    error=str(exc),
                )
        logger.debug("qdrant_collection_exists", collection=collection_name)

    if collection_name == COLLECTION or collection_name.startswith(f"{COLLECTION}__"):
        ensure_collection_alias("documents_active", collection_name, client=client)


def ensure_drawing_collections(
    vector_size: int | None = None, *, recreate_on_mismatch: bool = False
) -> None:
    """Create drawing-related Qdrant collections if they don't exist.

    ``vector_size`` defaults to the active embedding model's dimension.
    ``recreate_on_mismatch`` drops and rebuilds a collection whose stored
    dimension differs — data is lost, so only the explicit reindex path passes
    it; normal write paths log the mismatch instead of silently deleting.
    """
    vector_size = vector_size or active_vector_size()
    for base_name, payload_indexes in [
        (
            COLLECTION_DRAWINGS,
            [("status", PayloadSchemaType.KEYWORD), ("drawing_number", PayloadSchemaType.KEYWORD)],
        ),
        (
            COLLECTION_DRAWING_FEATURES,
            [
                ("drawing_id", PayloadSchemaType.KEYWORD),
                ("feature_type", PayloadSchemaType.KEYWORD),
            ],
        ),
        (
            COLLECTION_TOOL_CATALOG,
            [
                ("tool_type", PayloadSchemaType.KEYWORD),
                ("supplier_id", PayloadSchemaType.KEYWORD),
                ("is_active", PayloadSchemaType.KEYWORD),
                # Scoping a vector search to one catalog needs this indexed too.
                ("catalog_document_id", PayloadSchemaType.KEYWORD),
                ("has_image", PayloadSchemaType.KEYWORD),
            ],
        ),
    ]:
        if not recreate_on_mismatch:
            target = resolve_scoped_collection(base_name, vector_size=vector_size)
            if target == base_name:
                ensure_collection(
                    collection_name=target,
                    vector_size=vector_size,
                    recreate_on_mismatch=False,
                )
        else:
            target = base_name
            ensure_collection(
                collection_name=target,
                vector_size=vector_size,
                recreate_on_mismatch=recreate_on_mismatch,
            )
        client = get_client()
        # Коллекцию только что обеспечил ensure_collection выше; вызов
        # оставлен как явная проверка, что она действительно есть.
        client.get_collection(target)
        for field, schema_type in payload_indexes:
            try:
                client.create_payload_index(
                    collection_name=target,
                    field_name=field,
                    field_schema=schema_type,
                )
            except Exception:
                pass


def ensure_visual_catalog_collection(
    vector_size: int, *, recreate_on_mismatch: bool = False
) -> None:
    """Collection for multimodal (image+text) catalog vectors.

    ``vector_size`` is the sidecar's reported dimension — pass what /info says,
    because a collection created with the wrong size rejects every later upsert.
    """
    ensure_collection(
        collection_name=COLLECTION_TOOL_CATALOG_VISUAL,
        vector_size=vector_size,
        recreate_on_mismatch=recreate_on_mismatch,
    )
    client = get_client()
    for field in ("supplier_id", "catalog_document_id", "is_active", "image_kind", "tool_type"):
        try:
            client.create_payload_index(
                collection_name=COLLECTION_TOOL_CATALOG_VISUAL,
                field_name=field,
                field_schema=PayloadSchemaType.KEYWORD,
            )
        except Exception:
            pass


def upsert_visual_catalog_entries(points: list[dict]) -> None:
    """Batch-upsert visual vectors. Each dict: entry_id, vector, payload fields."""
    if not points:
        return
    client = get_client()
    client.upsert(
        collection_name=COLLECTION_TOOL_CATALOG_VISUAL,
        points=[
            PointStruct(
                id=_stable_point_uuid(f"tool_catalog_visual:{item['entry_id']}"),
                vector=item["vector"],
                payload={
                    "entry_id": item["entry_id"],
                    "name": item.get("name") or "",
                    "part_number": item.get("part_number") or "",
                    "supplier_id": item.get("supplier_id") or "",
                    "catalog_document_id": item.get("catalog_document_id") or "",
                    "catalog_page": item.get("catalog_page"),
                    "tool_type": item.get("tool_type") or "",
                    # "crop" is the product's own picture, "page" is the page it
                    # sits on — a page-level match is a much weaker claim, and
                    # the UI says so rather than presenting them as equal.
                    "image_kind": item.get("image_kind") or "",
                    "is_active": str(item.get("is_active", True)).lower(),
                    "embedding_model": item.get("embedding_model") or "",
                },
            )
            for item in points
        ],
    )


def search_visual_catalog(
    query_vector: list[float],
    *,
    supplier_id: str | None = None,
    catalog_document_id: str | None = None,
    image_kind: str | None = None,
    exclude_entry_id: str | None = None,
    limit: int = 20,
    score_threshold: float = 0.0,
) -> list[dict]:
    """Nearest catalog positions in the shared image+text space."""
    client = get_client()
    must: list = [FieldCondition(key="is_active", match=MatchValue(value="true"))]
    if supplier_id:
        must.append(FieldCondition(key="supplier_id", match=MatchValue(value=supplier_id)))
    if catalog_document_id:
        must.append(
            FieldCondition(key="catalog_document_id", match=MatchValue(value=catalog_document_id))
        )
    if image_kind:
        must.append(FieldCondition(key="image_kind", match=MatchValue(value=image_kind)))
    must_not: list = []
    if exclude_entry_id:
        # "Similar to this one" must not answer with the position itself.
        must_not.append(FieldCondition(key="entry_id", match=MatchValue(value=exclude_entry_id)))
    response = client.query_points(
        collection_name=COLLECTION_TOOL_CATALOG_VISUAL,
        query=query_vector,
        query_filter=Filter(must=must, must_not=must_not or None),
        limit=limit,
        score_threshold=score_threshold,
    )
    return [
        {
            "entry_id": hit.payload.get("entry_id", ""),
            "name": hit.payload.get("name", ""),
            "part_number": hit.payload.get("part_number", ""),
            "image_kind": hit.payload.get("image_kind", ""),
            "score": hit.score,
            "payload": hit.payload or {},
        }
        for hit in response.points
    ]


def delete_visual_catalog_entries(entry_ids: list[str]) -> None:
    """Remove visual vectors — used when a catalog or its positions are deleted."""
    if not entry_ids:
        return
    client = get_client()
    try:
        client.delete(
            collection_name=COLLECTION_TOOL_CATALOG_VISUAL,
            points_selector=[
                _stable_point_uuid(f"tool_catalog_visual:{entry_id}") for entry_id in entry_ids
            ],
        )
    except Exception as exc:  # noqa: BLE001 — a missing collection is not an error here
        logger.warning("qdrant_visual_delete_failed", error=str(exc), count=len(entry_ids))


def upsert_drawing(
    drawing_id: str,
    vector: list[float],
    *,
    drawing_number: str | None,
    status: str,
    filename: str,
    title: str | None = None,
    embedding_model: str | None = None,
) -> None:
    """Upsert drawing embedding into Qdrant."""
    client = get_client()
    client.upsert(
        collection_name=COLLECTION_DRAWINGS,
        points=[
            PointStruct(
                id=_stable_point_uuid(f"drawing:{drawing_id}"),
                vector=vector,
                payload={
                    "drawing_id": drawing_id,
                    "drawing_number": drawing_number or "",
                    "status": status,
                    "filename": filename,
                    "title": title or "",
                    "embedding_model": embedding_model or "",
                },
            )
        ],
    )


def upsert_drawing_feature(
    feature_id: str,
    vector: list[float],
    *,
    drawing_id: str,
    feature_type: str,
    name: str,
    description: str | None = None,
    embedding_model: str | None = None,
) -> None:
    """Upsert drawing feature embedding into Qdrant."""
    client = get_client()
    client.upsert(
        collection_name=COLLECTION_DRAWING_FEATURES,
        points=[
            PointStruct(
                id=_stable_point_uuid(f"drawing_feature:{feature_id}"),
                vector=vector,
                payload={
                    "feature_id": feature_id,
                    "drawing_id": drawing_id,
                    "feature_type": feature_type,
                    "name": name,
                    "description": description or "",
                    "embedding_model": embedding_model or "",
                },
            )
        ],
    )


def upsert_tool_catalog_entry(
    entry_id: str,
    vector: list[float],
    *,
    tool_type: str,
    name: str,
    supplier_id: str | None = None,
    diameter_mm: float | None = None,
    material: str | None = None,
    is_active: bool = True,
    embedding_model: str | None = None,
    part_number: str | None = None,
    catalog_document_id: str | None = None,
    catalog_page: int | None = None,
    has_image: bool = False,
    price_value: float | None = None,
) -> None:
    """Upsert tool catalog entry embedding into Qdrant.

    The payload carries the catalog and page so a vector hit can be filtered
    the same way the SQL branch is — a search scoped to one catalog must not
    quietly return positions from another one.
    """
    client = get_client()
    target_collection = resolve_scoped_collection(
        COLLECTION_TOOL_CATALOG,
        vector_size=len(vector) if vector else None,
        client=client,
    )
    lexical_text = " ".join(
        filter(
            None,
            [
                part_number,
                name,
                tool_type,
                material,
                f"Ø{diameter_mm}" if diameter_mm else None,
            ],
        )
    )
    point_vector = _build_point_vector(client, target_collection, vector, lexical_text)
    client.upsert(
        collection_name=target_collection,
        points=[
            PointStruct(
                id=_stable_point_uuid(f"tool_catalog:{entry_id}"),
                vector=point_vector,
                payload={
                    "entry_id": entry_id,
                    "tool_type": tool_type,
                    "name": name,
                    "supplier_id": supplier_id or "",
                    "diameter_mm": diameter_mm,
                    "material": material or "",
                    "is_active": str(is_active).lower(),
                    "embedding_model": embedding_model or "",
                    "part_number": part_number or "",
                    "catalog_document_id": catalog_document_id or "",
                    "catalog_page": catalog_page,
                    "has_image": str(bool(has_image)).lower(),
                    "price_value": price_value,
                },
            )
        ],
    )


def search_drawing_features(
    query_vector: list[float],
    *,
    drawing_id: str | None = None,
    feature_type: str | None = None,
    limit: int = 20,
    score_threshold: float = 0.0,
) -> list[dict]:
    """Search drawing features by embedding similarity."""
    client = get_client()
    must = []
    if drawing_id:
        must.append(FieldCondition(key="drawing_id", match=MatchValue(value=drawing_id)))
    if feature_type:
        must.append(FieldCondition(key="feature_type", match=MatchValue(value=feature_type)))
    query_filter = Filter(must=must) if must else None
    response = client.query_points(
        collection_name=COLLECTION_DRAWING_FEATURES,
        query=query_vector,
        query_filter=query_filter,
        limit=limit,
        score_threshold=score_threshold,
    )
    return [
        {
            "feature_id": hit.payload.get("feature_id", ""),
            "drawing_id": hit.payload.get("drawing_id", ""),
            "feature_type": hit.payload.get("feature_type", ""),
            "name": hit.payload.get("name", ""),
            "description": hit.payload.get("description", ""),
            "score": hit.score,
            "payload": hit.payload or {},
        }
        for hit in response.points
    ]


def _query_points_hybrid(
    client: QdrantClient,
    *,
    collection_name: str,
    query_vector: list[float],
    query_text: str | None,
    query_filter: Filter | None,
    limit: int,
    score_threshold: float,
):
    """Run dense+sparse RRF query when collection supports BM25, otherwise dense only."""
    if (
        query_text
        and _collection_has_sparse_bm25(client, collection_name)
        and (sparse_q := encode_sparse_bm25(query_text)) is not None
    ):
        return client.query_points(
            collection_name=collection_name,
            prefetch=[
                Prefetch(
                    query=query_vector,
                    using="",
                    filter=query_filter,
                    limit=max(limit * 2, 20),
                    score_threshold=score_threshold if score_threshold > 0 else None,
                ),
                Prefetch(
                    query=sparse_q,
                    using=SPARSE_BM25_VECTOR_NAME,
                    filter=query_filter,
                    limit=max(limit * 2, 20),
                ),
            ],
            query=FusionQuery(fusion=Fusion.RRF),
            query_filter=query_filter,
            limit=limit,
        )
    return client.query_points(
        collection_name=collection_name,
        query=query_vector,
        query_filter=query_filter,
        limit=limit,
        score_threshold=score_threshold,
    )


def search_tool_catalog(
    query_vector: list[float],
    *,
    tool_type: str | None = None,
    supplier_id: str | None = None,
    catalog_document_id: str | None = None,
    has_image: bool | None = None,
    limit: int = 20,
    score_threshold: float = 0.0,
    query_text: str | None = None,
) -> list[dict]:
    """Search tool catalog entries by embedding similarity."""
    client = get_client()
    target_collection = resolve_scoped_collection(
        COLLECTION_TOOL_CATALOG,
        vector_size=len(query_vector) if query_vector else None,
        client=client,
    )
    must: list = [FieldCondition(key="is_active", match=MatchValue(value="true"))]
    if tool_type:
        must.append(FieldCondition(key="tool_type", match=MatchValue(value=tool_type)))
    if supplier_id:
        must.append(FieldCondition(key="supplier_id", match=MatchValue(value=supplier_id)))
    if catalog_document_id:
        must.append(
            FieldCondition(key="catalog_document_id", match=MatchValue(value=catalog_document_id))
        )
    if has_image is not None:
        must.append(FieldCondition(key="has_image", match=MatchValue(value=str(has_image).lower())))
    query_filter = Filter(must=must)
    response = _query_points_hybrid(
        client,
        collection_name=target_collection,
        query_vector=query_vector,
        query_text=query_text,
        query_filter=query_filter,
        limit=limit,
        score_threshold=score_threshold,
    )
    return [
        {
            "entry_id": hit.payload.get("entry_id", ""),
            "tool_type": hit.payload.get("tool_type", ""),
            "name": hit.payload.get("name", ""),
            "supplier_id": hit.payload.get("supplier_id", ""),
            "diameter_mm": hit.payload.get("diameter_mm"),
            "material": hit.payload.get("material", ""),
            "score": hit.score,
            "payload": hit.payload or {},
        }
        for hit in response.points
    ]


def delete_drawing(drawing_id: str) -> None:
    """Delete all Qdrant points for a drawing."""
    from qdrant_client.models import FilterSelector

    client = get_client()
    for collection in [COLLECTION_DRAWINGS, COLLECTION_DRAWING_FEATURES]:
        try:
            if collection == COLLECTION_DRAWINGS:
                client.delete(
                    collection_name=collection,
                    points_selector=FilterSelector(
                        filter=Filter(
                            must=[
                                FieldCondition(key="drawing_id", match=MatchValue(value=drawing_id))
                            ]
                        )
                    ),
                )
            else:
                client.delete(
                    collection_name=collection,
                    points_selector=FilterSelector(
                        filter=Filter(
                            must=[
                                FieldCondition(key="drawing_id", match=MatchValue(value=drawing_id))
                            ]
                        )
                    ),
                )
        except Exception:
            pass


def upsert_document(
    doc_id: str,
    vector: list[float],
    *,
    file_name: str,
    doc_type: str | None,
    status: str,
    source_channel: str | None = None,
    collection_name: str = COLLECTION,
    embedding_model: str | None = None,
    extra_payload: dict | None = None,
    lexical_text: str | None = None,
) -> None:
    """Upsert document embedding into Qdrant."""
    client = get_client()
    target_collection = (
        resolve_scoped_collection(
            collection_name,
            vector_size=len(vector) if vector else None,
            client=client,
        )
        if collection_name == COLLECTION
        else collection_name
    )
    combined_lexical = " ".join(
        filter(
            None,
            [
                file_name,
                doc_type,
                lexical_text,
                (extra_payload or {}).get("text_preview"),
            ],
        )
    )
    point_vector = _build_point_vector(client, target_collection, vector, combined_lexical)
    client.upsert(
        collection_name=target_collection,
        points=[
            PointStruct(
                id=_uuid_to_uint64(doc_id),
                vector=point_vector,
                payload={
                    "doc_id": doc_id,
                    "file_name": file_name,
                    "doc_type": doc_type or "",
                    "status": status,
                    "source_channel": source_channel or "",
                    "embedding_model": embedding_model or "",
                    **(extra_payload or {}),
                },
            )
        ],
    )


def upsert_memory_embedding(
    *,
    point_id: str,
    vector: list[float],
    collection_name: str,
    payload: dict,
) -> None:
    client = get_client()
    target_collection = (
        resolve_scoped_collection(
            collection_name,
            vector_size=len(vector) if vector else None,
            client=client,
        )
        if collection_name == COLLECTION
        else collection_name
    )
    lexical_text = str(
        payload.get("text_preview") or payload.get("trigger") or payload.get("text") or ""
    )
    point_vector = _build_point_vector(client, target_collection, vector, lexical_text)
    client.upsert(
        collection_name=target_collection,
        points=[
            PointStruct(
                id=_stable_point_uuid(point_id),
                vector=point_vector,
                payload={**payload, "point_id": point_id},
            )
        ],
    )


def search_similar(
    query_vector: list[float],
    *,
    limit: int = 20,
    doc_type: str | None = None,
    status: str | None = None,
    content_types: list[str] | None = None,
    score_threshold: float = 0.0,
    collection_name: str = COLLECTION,
    acl: Filter | None = None,
    query_text: str | None = None,
) -> list[dict]:
    """Search Qdrant for similar points. Returns list of {doc_id, score, payload}.

    ``content_types`` restricts the search to points of those payload
    content_type values (e.g. ["document_chunk", "evidence_span"]) — without it,
    document-level vectors crowd out chunk/evidence points in the shared
    collection, starving memory.search of fragment-level hits.
    """
    from qdrant_client.models import MatchAny

    client = get_client()

    must = []
    if doc_type:
        must.append(FieldCondition(key="doc_type", match=MatchValue(value=doc_type)))
    if status:
        must.append(FieldCondition(key="status", match=MatchValue(value=status)))
    if content_types:
        must.append(FieldCondition(key="content_type", match=MatchAny(any=content_types)))

    if acl is not None:
        # E41: the user's document rights, applied inside the search.
        must.append(acl)
    query_filter = Filter(must=must) if must else None

    response = _query_points_hybrid(
        client,
        collection_name=collection_name,
        query_vector=query_vector,
        query_text=query_text,
        query_filter=query_filter,
        limit=limit,
        score_threshold=score_threshold,
    )

    return [
        {
            "doc_id": hit.payload.get("doc_id", ""),
            "score": hit.score,
            "file_name": hit.payload.get("file_name", ""),
            "doc_type": hit.payload.get("doc_type", ""),
            "status": hit.payload.get("status", ""),
            "payload": hit.payload or {},
        }
        for hit in response.points
    ]


def delete_tool_catalog_entry(entry_id: str) -> None:
    """Delete a single tool catalog entry from Qdrant by entry_id."""
    from qdrant_client.models import FilterSelector

    client = get_client()
    try:
        client.delete(
            collection_name=COLLECTION_TOOL_CATALOG,
            points_selector=FilterSelector(
                filter=Filter(
                    must=[FieldCondition(key="entry_id", match=MatchValue(value=entry_id))]
                )
            ),
        )
    except Exception as exc:
        logger.warning("qdrant_delete_tool_entry_failed", entry_id=entry_id, error=str(exc))


def delete_tool_catalog_by_supplier(supplier_id: str) -> None:
    """Delete all tool catalog entries for a given supplier from Qdrant."""
    from qdrant_client.models import FilterSelector

    client = get_client()
    try:
        client.delete(
            collection_name=COLLECTION_TOOL_CATALOG,
            points_selector=FilterSelector(
                filter=Filter(
                    must=[FieldCondition(key="supplier_id", match=MatchValue(value=supplier_id))]
                )
            ),
        )
    except Exception as exc:
        logger.warning(
            "qdrant_delete_supplier_catalog_failed", supplier_id=supplier_id, error=str(exc)
        )


def delete_document(doc_id: str) -> None:
    """Remove every point of a document: its vector, chunks and evidence.

    Only the legacy "documents" collection was cleaned before, by one point
    id; the per-profile "documents__*" collections kept the vectors and
    chunk texts of every deleted document (308 such points found live).
    """
    from app.vector.acl import _document_collections

    client = get_client()
    selector = Filter(
        should=[
            FieldCondition(key="doc_id", match=MatchValue(value=doc_id)),
            FieldCondition(key="document_id", match=MatchValue(value=doc_id)),
        ]
    )
    for name in _document_collections(client):
        client.delete(collection_name=name, points_selector=selector)


def collection_count() -> int:
    return collection_count_for(COLLECTION)


def collection_count_for(collection_name: str = COLLECTION) -> int:
    client = get_client()
    try:
        info = client.get_collection(collection_name)
        return info.points_count or 0
    except Exception:
        return 0


def _uuid_to_uint64(uuid_str: str) -> int:
    """Convert UUID string to uint64 for Qdrant point ID."""
    import uuid as uuid_mod

    return uuid_mod.UUID(uuid_str).int & 0xFFFFFFFFFFFFFFFF


def _stable_point_uuid(point_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"document-invoices-ai:{point_id}"))


def _distance(distance_metric: str) -> Distance:
    normalized = distance_metric.lower()
    if normalized == "dot":
        return Distance.DOT
    if normalized == "euclid":
        return Distance.EUCLID
    return Distance.COSINE


def set_tool_catalog_payload(entry_id: str, payload: dict) -> None:
    """Update a catalog point's payload WITHOUT re-embedding it.

    Positions indexed before the catalog/page/image fields existed are invisible
    to the new filters ("в этом каталоге", "только с картинкой"). Re-embedding
    thousands of rows to add three keys would cost hours of GPU for nothing.
    """
    client = get_client()
    client.set_payload(
        collection_name=COLLECTION_TOOL_CATALOG,
        payload=payload,
        points=[_stable_point_uuid(f"tool_catalog:{entry_id}")],
    )
