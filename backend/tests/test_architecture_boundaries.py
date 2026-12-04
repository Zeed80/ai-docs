"""ARCH-02/ARCH-04: architecture boundaries and monolith decomposition contracts."""

from __future__ import annotations

import ast
import configparser
import pathlib

BACKEND = pathlib.Path(__file__).resolve().parents[1]
APP = BACKEND / "app"

# Zero-debt ratchet (ARCH-04): domain layer has no direct upward imports.
KNOWN_DOMAIN_UPWARD_IMPORTS: set[tuple[str, str]] = set()


def _imports(path: pathlib.Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            out.add(node.module)
        elif isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
    return out


def _module_name(path: pathlib.Path) -> str:
    return ".".join(path.relative_to(BACKEND).with_suffix("").parts)


def _upward(layer: str, forbidden: tuple[str, ...]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in (APP / layer).rglob("*.py"):
        for mod in _imports(path):
            if any(mod == f or mod.startswith(f + ".") for f in forbidden):
                target = next(f for f in forbidden if mod == f or mod.startswith(f + "."))
                found.add((_module_name(path), mod if target != "app.main" else "app.main"))
    return found


def test_domain_has_no_new_upward_imports():
    found = _upward("domain", ("app.api", "app.main"))
    new = {pair for pair in found if pair not in KNOWN_DOMAIN_UPWARD_IMPORTS}
    assert not new, f"New domain -> api/main imports (ARCH-04): {sorted(new)}"


def test_db_and_observability_are_leaf_layers():
    assert not _upward("db", ("app.api", "app.main", "app.ai", "app.tasks", "app.domain"))
    assert not _upward(
        "observability", ("app.api", "app.main", "app.ai", "app.tasks", "app.domain", "app.db")
    )


def test_importlinter_config_matches_known_debt():
    cfg = configparser.ConfigParser()
    cfg.read(BACKEND / ".importlinter")
    section = cfg["importlinter:contract:domain-not-api"]
    ignored = section.get("ignore_imports", "")
    pairs = {
        tuple(part.strip() for part in line.split("->"))
        for line in ignored.splitlines()
        if "->" in line and not line.strip().startswith("#")
    }
    assert pairs == KNOWN_DOMAIN_UPWARD_IMPORTS


def test_streaming_adapters_extracted_and_reexported():
    from app.ai import agent_loop, streaming_providers

    for name in (
        "_call_ollama_streaming",
        "_call_openai_streaming",
        "_call_responses_streaming",
        "_call_anthropic_streaming",
        "_merge_system_messages",
        "_convert_messages_to_anthropic",
        "_normalize_openai_messages",
    ):
        assert getattr(agent_loop, name) is getattr(streaming_providers, name)
    # The dispatcher must live in agent_loop so patches on agent_loop adapters apply.
    assert agent_loop._call_provider_streaming.__module__ == "app.ai.agent_loop"
    assert len((APP / "ai" / "agent_loop.py").read_text(encoding="utf-8").splitlines()) < 5500


def test_streaming_config_helpers_resolve_through_agent_loop(monkeypatch):
    from app.ai import agent_loop, streaming_providers

    monkeypatch.setattr(agent_loop, "_get_agent_model", lambda *_a, **_k: "patched-model")
    assert streaming_providers._get_agent_model(None) == "patched-model"


def test_orm_leaf_models_extracted_and_reexported():
    from app.db import models, models_ai_providers, models_cad_studio

    for name in ("ProviderInstance", "ModelCatalogRuntimeEntry", "TaskRoutingOverride"):
        assert getattr(models, name) is getattr(models_ai_providers, name)
    for name in ("ComfyWorkflow", "ImageGeneration", "CadIrRevision", "LoraTrainingRun"):
        assert getattr(models, name) is getattr(models_cad_studio, name)
    assert len((APP / "db" / "models.py").read_text(encoding="utf-8").splitlines()) < 4700
