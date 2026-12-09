"""Unit tests for the provider instance resolver, secret box, and thinking flow.

These run offline: Redis is monkeypatched so resolution falls back to YAML/env
defaults, and the AIRouter is exercised with a stub provider.
"""

from __future__ import annotations

import pytest

from app.ai import provider_registry as pr
from app.ai import secret_box
from app.ai.router import AIRouter
from app.ai.schemas import (
    AIRequest,
    AIResponse,
    AITask,
    AIUsage,
    ProviderKind,
)

# ── secret_box ──────────────────────────────────────────────────────────────


def test_secret_box_roundtrip():
    ct = secret_box.encrypt("sk-ant-secret-123456")
    assert ct != "sk-ant-secret-123456"
    assert secret_box.decrypt(ct) == "sk-ant-secret-123456"


def test_secret_box_empty_and_invalid():
    assert secret_box.encrypt("") == ""
    assert secret_box.decrypt("") == ""
    assert secret_box.decrypt("not-a-valid-token") == ""  # fail-closed


def test_secret_box_mask_hides_secret():
    masked = secret_box.mask("sk-ant-secret-123456")
    assert masked.endswith("3456")
    assert "secret" not in masked


def test_secret_box_decrypts_legacy_sha256_ciphertext():
    import base64
    import hashlib

    from cryptography.fernet import Fernet, InvalidToken

    from app.config import settings

    legacy_key = base64.urlsafe_b64encode(
        hashlib.sha256(settings.app_secret_key.encode("utf-8")).digest()
    )
    legacy_fernet = Fernet(legacy_key)
    legacy_ct = legacy_fernet.encrypt(b"sk-legacy-value-999").decode("ascii")

    assert secret_box.decrypt(legacy_ct) == "sk-legacy-value-999"
    assert secret_box.key_state(legacy_ct) == "set"

    rotated = secret_box.rotate(legacy_ct)
    assert rotated
    assert rotated != legacy_ct
    assert secret_box.decrypt(rotated) == "sk-legacy-value-999"
    with pytest.raises(InvalidToken):
        legacy_fernet.decrypt(rotated.encode("ascii"))


def test_secret_box_key_rotation_with_previous_keys(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "app_secret_key", "old-secret-key-v1")
    monkeypatch.setattr(settings, "app_previous_secret_keys", "")
    old_ct = secret_box.encrypt("sk-rotate-me-42")
    assert secret_box.decrypt(old_ct) == "sk-rotate-me-42"

    monkeypatch.setattr(settings, "app_secret_key", "new-secret-key-v2")
    monkeypatch.setattr(settings, "app_previous_secret_keys", "old-secret-key-v1")
    assert secret_box.decrypt(old_ct) == "sk-rotate-me-42"
    assert secret_box.key_state(old_ct) == "set"

    new_ct = secret_box.rotate(old_ct)
    assert new_ct
    assert new_ct != old_ct

    monkeypatch.setattr(settings, "app_previous_secret_keys", "")
    assert secret_box.decrypt(old_ct) == ""
    assert secret_box.decrypt(new_ct) == "sk-rotate-me-42"


# ── provider_registry resolution ────────────────────────────────────────────


@pytest.fixture
def no_redis(monkeypatch):
    """Force the empty-cache path so resolution uses YAML/env defaults."""
    monkeypatch.setattr(pr, "_redis_get_instances", lambda: [])
    pr._availability_cache.clear()


def test_default_instance_local_and_cloud(no_redis):
    ollama = pr.list_instances(ProviderKind.OLLAMA)
    assert len(ollama) == 1
    assert ollama[0].is_local is True
    assert ollama[0].base_url.startswith("http")

    anthropic = pr.select_instance(ProviderKind.ANTHROPIC)
    assert anthropic.is_local is False
    assert "anthropic" in anthropic.base_url


def test_select_instance_prefers_named_pin(monkeypatch):
    rows = [
        {
            "id": "1",
            "kind": "ollama",
            "name": "node-a",
            "base_url": "http://a:11434",
            "enabled": True,
            "is_local": True,
        },
        {
            "id": "2",
            "kind": "ollama",
            "name": "node-b",
            "base_url": "http://b:11434",
            "enabled": True,
            "is_local": True,
        },
    ]
    monkeypatch.setattr(pr, "_redis_get_instances", lambda: rows)
    pr._availability_cache.clear()
    sel = pr.select_instance(ProviderKind.OLLAMA, "qwen3.5:9b", preferred_instance="node-b")
    assert sel.base_url == "http://b:11434"


def test_select_instance_routes_to_node_hosting_model(monkeypatch):
    rows = [
        {
            "id": "1",
            "kind": "ollama",
            "name": "node-a",
            "base_url": "http://a:11434",
            "enabled": True,
            "is_local": True,
        },
        {
            "id": "2",
            "kind": "ollama",
            "name": "node-b",
            "base_url": "http://b:11434",
            "enabled": True,
            "is_local": True,
        },
    ]
    monkeypatch.setattr(pr, "_redis_get_instances", lambda: rows)
    pr._availability_cache.clear()

    def fake_models(node):
        return {"qwen3.5:9b"} if "b:" in node.base_url else set()

    monkeypatch.setattr(pr, "_models_on_node", fake_models)
    sel = pr.select_instance(ProviderKind.OLLAMA, "qwen3.5:9b")
    assert sel.base_url == "http://b:11434"


def test_select_instance_raises_when_model_known_missing(monkeypatch):
    rows = [
        {
            "id": "1",
            "kind": "ollama",
            "name": "node-a",
            "base_url": "http://a:11434",
            "enabled": True,
            "is_local": True,
        },
        {
            "id": "2",
            "kind": "ollama",
            "name": "node-b",
            "base_url": "http://b:11434",
            "enabled": True,
            "is_local": True,
        },
    ]
    monkeypatch.setattr(pr, "_redis_get_instances", lambda: rows)
    pr._availability_cache.clear()
    monkeypatch.setattr(pr, "_models_on_node", lambda _node: {"gemma4:e4b"})

    with pytest.raises(RuntimeError, match="not served"):
        pr.select_instance(ProviderKind.OLLAMA, "qwen3.5:9b")


def test_disabled_instances_excluded(monkeypatch):
    rows = [
        {
            "id": "1",
            "kind": "vllm",
            "name": "v-a",
            "base_url": "http://a:8000",
            "enabled": False,
            "is_local": True,
        },
    ]
    monkeypatch.setattr(pr, "_redis_get_instances", lambda: rows)
    pr._availability_cache.clear()
    # Falls back to YAML default since the only row is disabled.
    insts = pr.list_instances(ProviderKind.VLLM)
    assert all(i.base_url != "http://a:8000" for i in insts)


# ── thinking flow through the router ────────────────────────────────────────


class _StubProvider:
    def __init__(self):
        self.last_request: AIRequest | None = None

    async def chat(self, request: AIRequest, model: str) -> AIResponse:
        self.last_request = request
        return AIResponse(
            task=request.task,
            provider=ProviderKind.OLLAMA,
            model=model,
            text="ok",
            usage=AIUsage(input_tokens=1, output_tokens=1),
        )

    async def vision(self, request, model):  # pragma: no cover
        return await self.chat(request, model)


@pytest.fixture
def router_with_stub(monkeypatch):
    r = AIRouter()
    stub = _StubProvider()
    # use_providers, а не присваивание: иначе роутер продолжит выбирать узел по
    # живому инвентарю и упрётся в «модель не обслуживается», хотя запрос
    # уходит в заглушку.
    r.use_providers({kind: stub for kind in r.registry.providers})
    return r, stub


def _route_to(monkeypatch, model_key, *, local_only=True, allow_cloud=False):
    from app.ai import task_routing as tr

    routing = tr.TaskRouting(
        task=AITask.CLASSIFICATION.value,
        models=[model_key],
        profile="balanced",
        local_only=local_only,
        allow_cloud=allow_cloud,
    )
    monkeypatch.setattr(tr, "get_routing_for", lambda t, _r=routing: _r)


@pytest.mark.asyncio
async def test_thinking_defaults_to_model_catalog(monkeypatch, router_with_stub):
    r, stub = router_with_stub
    # gemma4_e4b has thinking_supported=False → effective thinking must be False
    _route_to(monkeypatch, "gemma4_e4b_ollama")
    await r.run(AIRequest(task=AITask.CLASSIFICATION, prompt="hi", confidential=True))
    assert stub.last_request.thinking is False


@pytest.mark.asyncio
async def test_thinking_per_call_override_wins(monkeypatch, router_with_stub):
    r, stub = router_with_stub
    _route_to(monkeypatch, "gemma4_e4b_ollama")
    await r.run(
        AIRequest(task=AITask.CLASSIFICATION, prompt="hi", confidential=True, thinking=True)
    )
    assert stub.last_request.thinking is True


# ── reasoning-effort level resolution ───────────────────────────────────────


def _make_level_capable(
    router: AIRouter,
    model_key: str,
    *,
    default: str = "high",
    levels: list[str] | None = None,
) -> None:
    """Mutate a catalog entry in-place to declare level support for a test."""
    cap = router.registry.models[model_key]
    router.registry.models[model_key] = cap.model_copy(
        update={
            "thinking_supported": True,
            "thinking_enabled": True,
            "thinking_levels": levels or ["low", "medium", "high"],
            "thinking_level_default": default,
        }
    )


@pytest.mark.asyncio
async def test_thinking_level_defaults_to_model_catalog(monkeypatch, router_with_stub):
    r, stub = router_with_stub
    _route_to(monkeypatch, "gemma4_e4b_ollama")
    _make_level_capable(r, "gemma4_e4b_ollama", default="high")
    await r.run(AIRequest(task=AITask.CLASSIFICATION, prompt="hi", confidential=True))
    assert stub.last_request.thinking is True
    assert stub.last_request.thinking_level == "high"


@pytest.mark.asyncio
async def test_thinking_level_per_call_override_wins(monkeypatch, router_with_stub):
    r, stub = router_with_stub
    _route_to(monkeypatch, "gemma4_e4b_ollama")
    _make_level_capable(r, "gemma4_e4b_ollama", default="high")
    await r.run(
        AIRequest(
            task=AITask.CLASSIFICATION,
            prompt="hi",
            confidential=True,
            thinking=True,
            thinking_level="low",
        )
    )
    assert stub.last_request.thinking_level == "low"


@pytest.mark.asyncio
async def test_thinking_level_ignored_when_thinking_off(monkeypatch, router_with_stub):
    r, stub = router_with_stub
    _route_to(monkeypatch, "gemma4_e4b_ollama")
    _make_level_capable(r, "gemma4_e4b_ollama", default="high")
    await r.run(
        AIRequest(
            task=AITask.CLASSIFICATION,
            prompt="hi",
            confidential=True,
            thinking=False,
            thinking_level="low",
        )
    )
    assert stub.last_request.thinking is False
    assert stub.last_request.thinking_level is None


@pytest.mark.asyncio
async def test_thinking_level_clamped_to_supported(monkeypatch, router_with_stub):
    r, stub = router_with_stub
    _route_to(monkeypatch, "gemma4_e4b_ollama")
    # Model only declares low/medium (no "high") — a per-call request for a
    # level the model doesn't support must clamp to the first declared
    # level, not raise or silently pass the unsupported value through.
    _make_level_capable(r, "gemma4_e4b_ollama", default="low", levels=["low", "medium"])
    await r.run(
        AIRequest(
            task=AITask.CLASSIFICATION,
            prompt="hi",
            confidential=True,
            thinking=True,
            thinking_level="high",
        )
    )
    assert stub.last_request.thinking_level == "low"


@pytest.mark.asyncio
async def test_thinking_level_auto_derived_for_anthropic_without_curation(
    monkeypatch,
    router_with_stub,
):
    """claude_sonnet_anthropic's catalog entry has thinking_levels=[] (never
    manually curated) — the level must still appear automatically, because
    Anthropic's budget_tokens knob is a guaranteed wire feature for ANY
    thinking-capable model on that provider (see
    thinking_params.effective_thinking_levels). No model_registry.yaml edit
    should ever be required for this provider class.
    """
    r, stub = router_with_stub
    cap = r.registry.models["claude_sonnet_anthropic"]
    assert cap.thinking_levels == []  # never curated — this is the whole point
    _route_to(monkeypatch, "claude_sonnet_anthropic", local_only=False, allow_cloud=True)
    await r.run(
        AIRequest(
            task=AITask.CLASSIFICATION,
            prompt="hi",
            confidential=False,
            allow_cloud=True,
            thinking=True,
            thinking_level="high",
        )
    )
    assert stub.last_request.thinking_level == "high"


# ── API key normalization on save ───────────────────────────────────────────


def test_api_key_is_trimmed_and_rejects_inner_whitespace():
    from pydantic import ValidationError

    from app.api.providers_api import ProviderInstanceCreate, ProviderInstanceUpdate

    assert ProviderInstanceUpdate(api_key="  sk-abc123\n").api_key == "sk-abc123"
    assert ProviderInstanceUpdate(api_key="").api_key == ""  # "" still clears
    assert ProviderInstanceUpdate().api_key is None  # None leaves it unchanged
    # A key pasted together with its label used to be stored verbatim → 401.
    for model in (ProviderInstanceCreate, ProviderInstanceUpdate):
        kwargs = {"kind": "deepseek", "name": "x"} if model is ProviderInstanceCreate else {}
        with pytest.raises(ValidationError, match="пробел"):
            model(api_key="sk-abc123   my deepseek key", **kwargs)
