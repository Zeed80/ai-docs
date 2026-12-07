"""Policy checks for agent tool execution and self-configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.ai.agent_config import BuiltinAgentConfig

PROTECTED_SETTINGS = {
    "agent_name",
    "system_prompt",
    "memory_enabled",
    "audit_enabled",
    "approval_gates",
    "allow_capability_builder",
    "capability_builder_requires_approval",
    "permission_mode",
    "safe_auto_apply_enabled",
    # High-impact operational settings — changes affect agent behaviour significantly
    "disable_thinking",
    "max_steps",
    "llm_timeout_seconds",
    "backend_timeout_seconds",
    "autonomy_mode",
    # RCE vector: StdioMCPClient executes `command` from this config via subprocess
    "mcp_servers",
    # Prevent silent model-provider switching or skill surface expansion
    "provider",
    "exposed_skills",
    # Data-flow boundary: quality checks may only go to cloud after an
    # explicit human decision (Dual AI principle).
    "auditor_allow_cloud",
    # Data-access boundary: every model, cloud ones included, reading every
    # non-secret table through SQL — only the operator's explicit decision.
    "sql_full_access",
    # Which slots may send their content to cloud models.
    "cloud_allowed_slots",
    # Physical hardware: fan curves and presets are a human-only decision.
    # A wrong value here overheats the machine, so the agent may not even
    # propose one — see backend/app/api/cooling_api.py.
    "cooling",
}

# Ф7 (AGENT_AUTONOMY_ROADMAP.md): agent_tone (BuiltinAgentConfig) is
# deliberately NOT here. It is a pure response-style modifier — wording
# register only, applied as a suffix in agent_loop._effective_system — and
# never touches system_prompt, capability access, approval gates, memory/
# audit, or any decision/outcome logic. The identity/safety surface this set
# protects is untouched by changing how the same decision gets phrased, so
# it applies immediately through the ordinary non-protected config-proposal
# path (see agent_control_plane._create_config_proposal) like any other
# cosmetic setting — no risk diff, no human confirmation gate.

EXTERNAL_SKILL_PREFIXES = ("email.", "telegram.", "export.", "procurement.")

# Markers that indicate a high-risk legacy registry skill (dot-separated names).
# Capability-mode tools (no dots) have their gate_actions handled by agent_loop
# directly from capabilities.yml, so these markers only apply to registry tools.
DESTRUCTIVE_SKILL_MARKERS = (
    ".delete",
    ".bulk_delete",
    ".send",
    ".approve",
    ".reject",
    ".decide",
    ".mark_paid",
    ".activate_rule",
    ".confirm_receipt",
    ".resolve",
    ".apply_diff",
)

RISKY_CAPABILITY_ACTIONS = {
    "approve",
    "reject",
    "delete",
    "bulk_delete",
    "bulk_approve",
    "bulk_reject",
    "send",
    "send_rfq",
    "mark_paid",
    "activate_rule",
    "apply_rules",
    "confirm_receipt",
    "bulk_confirm",
    "issue_stock",
    "resolve",
    "apply_diff",
    "decide",
    "export_1c",
    "create_contract",
    "process_plan_approve",
    "norm_estimate_approve",
    "learning_rule_activate",
    "table_apply_diff",
    "table_import_excel",
    "compare_decide",
    "delete_template",
    "templates.delete",
    "spec_table_cell_edit",
    "ai_config_set",
}


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str = ""
    required_approval: bool = False
    risk_level: str = "low"


def is_protected_setting(setting_path: str) -> bool:
    root = setting_path.split(".", 1)[0]
    return root in PROTECTED_SETTINGS


_RISK_ORDER = ("low", "medium", "high", "critical")

# What approving a protected setting does, in the owner's words. The card
# showed only the path, the requester's own risk level and two raw values: on
# 2026-10-21 a two-month-old live-check proposal for system_prompt was
# approved in a batch and replaced the whole base prompt for two days.
PROTECTED_SETTING_IMPACT: dict[str, tuple[str, str]] = {
    "system_prompt": (
        "critical",
        "Заменит ВЕСЬ основной промпт агента (base.md) этим текстом: правила "
        "работы, писем и подтверждений перестанут действовать. Пустое значение "
        "возвращает основной промпт.",
    ),
    "approval_gates": (
        "critical",
        "Меняет список действий, которые агент делает только после вашего подтверждения.",
    ),
    "permission_mode": ("critical", "Меняет, что агенту разрешено делать без вас."),
    "autonomy_mode": ("critical", "Меняет, насколько самостоятельно агент действует."),
    "safe_auto_apply_enabled": (
        "critical",
        "Разрешает агенту применять изменения без вашего подтверждения.",
    ),
    "mcp_servers": ("critical", "Запускает внешние программы на сервере от имени агента."),
    "exposed_skills": ("high", "Меняет набор инструментов, доступных агенту."),
    "memory_enabled": ("high", "Включает или выключает долговременную память агента."),
    "audit_enabled": ("critical", "Включает или выключает журнал действий агента."),
    "agent_name": ("high", "Меняет имя, которым агент представляется."),
    "provider": ("high", "Переключает агента на другого провайдера моделей."),
    "sql_full_access": (
        "critical",
        "Даёт моделям, включая облачные, чтение всех несекретных таблиц.",
    ),
    "auditor_allow_cloud": ("high", "Разрешает отправлять проверку качества в облако."),
    "cloud_allowed_slots": ("high", "Разрешает слотам отправлять содержимое в облачные модели."),
}


def protected_setting_impact(setting_path: str) -> str | None:
    """What approving this setting changes, or None for unprotected ones."""
    root = setting_path.split(".", 1)[0]
    if root not in PROTECTED_SETTINGS:
        return None
    known = PROTECTED_SETTING_IMPACT.get(root)
    return known[1] if known else "Защищённая настройка: меняет поведение агента."


def setting_risk_level(setting_path: str, claimed: str) -> str:
    """The requester's risk level, never below the setting's own floor.

    The level used to be whatever the proposer said, so the agent (or a test)
    could file a whole-prompt replacement as «medium».
    """
    root = setting_path.split(".", 1)[0]
    floor = "low"
    if root in PROTECTED_SETTINGS:
        floor = PROTECTED_SETTING_IMPACT.get(root, ("high", ""))[0]
    if claimed not in _RISK_ORDER:
        return floor
    return max(claimed, floor, key=_RISK_ORDER.index)


def classify_skill_risk(skill_name: str) -> str:
    # Capability-mode tools have no dot — risk is handled via gate_actions in capabilities.yml.
    if "." not in skill_name and not skill_name.startswith(EXTERNAL_SKILL_PREFIXES):
        return "low"
    if any(marker in skill_name for marker in DESTRUCTIVE_SKILL_MARKERS):
        return "high"
    if skill_name.startswith(EXTERNAL_SKILL_PREFIXES):
        return "medium"
    return "low"


def classify_capability_action_risk(action: str | None) -> str:
    """Risk class for broad capability-mode actions.

    Broad tools such as ``invoices`` or ``documents`` hide the specific action
    from the tool name, so dotted-name marker checks cannot protect them. This
    conservative marker list makes missing ``gate_actions`` fail closed.
    """
    normalized = str(action or "").strip()
    if not normalized:
        return "low"
    if normalized == "learning_rule_reject":
        return "low"
    if normalized in RISKY_CAPABILITY_ACTIONS:
        return "high"
    if normalized.startswith(("delete_", "bulk_", "approve_", "reject_", "send_")):
        return "high"
    if normalized.endswith(("_approve", "_reject", "_delete", "_send", "_export_1c")):
        return "high"
    return "low"


def is_full_access_mode(config: BuiltinAgentConfig | None) -> bool:
    """Return True when the owner enabled unrestricted tool execution."""
    if config is None:
        return False
    return (config.permission_mode or "").strip().lower() == "danger_full_access"


def check_tool_execution(
    *,
    skill_name: str,
    args: dict[str, Any],
    config: BuiltinAgentConfig,
    approval_gates: set[str],
) -> PolicyDecision:
    """Return a policy decision before a skill/tool is executed."""
    risk = classify_skill_risk(skill_name)
    action = args.get("action")
    action_risk = classify_capability_action_risk(str(action)) if "." not in skill_name else "low"
    if action_risk == "high":
        risk = "high"
    mode = (config.permission_mode or "workspace_write").lower()
    local_only = bool(args.get("local_only") is True or args.get("confidential") is True)

    from app.ai.tool_catalog import TOOLS, get_tool

    definition = get_tool(skill_name, str(action or "")) or TOOLS.get(skill_name)

    if mode in {"read_only", "read-only"} and (definition is None or definition.effect != "read"):
        return PolicyDecision(
            allowed=False,
            reason=f"{skill_name} requires write/external permission in read-only mode",
            required_approval=True,
            risk_level=risk,
        )

    if skill_name.startswith(EXTERNAL_SKILL_PREFIXES) and local_only:
        return PolicyDecision(
            allowed=False,
            reason=f"{skill_name} is external but request is local_only/confidential",
            required_approval=True,
            risk_level="high",
        )

    if is_full_access_mode(config):
        return PolicyDecision(allowed=True, required_approval=False, risk_level=risk)

    gate_names = {skill_name}
    if action and "." not in skill_name:
        gate_names.add(f"{skill_name}.{action}")

    if risk == "high" and not (gate_names & approval_gates):
        return PolicyDecision(
            allowed=False,
            reason=(
                f"{skill_name}"
                + (f".{action}" if action and "." not in skill_name else "")
                + " is high-risk and must be listed in approval_gates"
            ),
            required_approval=True,
            risk_level=risk,
        )

    return PolicyDecision(allowed=True, risk_level=risk)
