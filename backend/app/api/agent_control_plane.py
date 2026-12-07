"""Agent control-plane API.

This router exposes the self-configuration surface used by the GUI and by the
agent itself.  Protected changes are represented as proposals so the user can
review risk before they are applied.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError, computed_field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import model_runtime_store
from app.ai.agent_config import (
    BuiltinAgentConfig,
    BuiltinAgentConfigUpdate,
    get_builtin_agent_config,
    update_builtin_agent_config,
)
from app.ai.gateway_config import gateway_config
from app.ai.policy_engine import (
    classify_skill_risk,
    is_full_access_mode,
    is_protected_setting,
    protected_setting_impact,
    setting_risk_level,
)
from app.audit.service import log_action
from app.auth.jwt import get_current_user, is_service_account, require_human_role, require_role
from app.auth.models import UserInfo, UserRole
from app.db.models import (
    AgentAction,
    AgentConfigProposal,
    AgentCron,
    AgentPlugin,
    AgentTask,
    AgentTeam,
    CapabilityProposal,
    DocumentChunk,
    EvidenceSpan,
    KnowledgeEdge,
    KnowledgeNode,
    MemoryEmbeddingRecord,
    MemoryFact,
    RecipeSkill,
    TechnologyLearningRule,
)
from app.db.session import get_db

router = APIRouter()
logger = structlog.get_logger()


def _count_active_skills(config: BuiltinAgentConfig) -> int:
    """Return count of skills actually visible to the chat agent."""
    if gateway_config.skills_mode == "capabilities":
        try:
            from app.ai.capability_manifest import load_capability_manifest

            return len(load_capability_manifest().capabilities)
        except Exception:
            pass
    return len(config.exposed_skills)


def _approval_gates_total(config: BuiltinAgentConfig) -> int:
    """Сколько действий действительно требуют подтверждения человека.

    Считалось по списку `approval_gates` из gateway.yml, который остался от
    registry-режима и пользуется другой схемой имён (`invoice.approve` против
    `invoices.approve`). Оператору показывалось 31 при 41 реально
    закрытом действии. Enforcement идёт по манифесту — по нему и считаем.
    """
    if is_full_access_mode(config):
        return 0
    if gateway_config.skills_mode == "capabilities":
        try:
            from app.ai.capability_manifest import load_capability_manifest

            return sum(len(c.gate_actions or ()) for c in load_capability_manifest().capabilities)
        except Exception:
            pass
    return len(config.approval_gates)


class AgentControlPlaneStatus(BaseModel):
    ok: bool
    autonomy_mode: str
    permission_mode: str
    safe_auto_apply_enabled: bool
    protected_settings: list[str]
    skills_total: int
    approval_gates_total: int
    plugins_total: int
    plugins_enabled: int
    tasks_open: int
    tasks_proposed: int = 0
    tasks_running: int = 0
    crons_enabled: int
    memory_facts_total: int
    memory_promotions_pending: int = 0
    web_sources_proposed: int = 0
    learning_rules_proposed: int = 0
    mcp_servers_total: int
    capability_proposals_open: int


class AgentRuntimeModels(BaseModel):
    provider: str
    orchestrator_model: str | None = None
    worker_model: str | None = None
    auditor_model: str | None = None
    compression_model: str | None = None
    fallback_providers: list[str]


class AgentRuntimeCounters(BaseModel):
    llm_calls_24h: int
    tool_calls_24h: int
    errors_24h: int
    avg_llm_duration_ms_24h: int | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None


class AgentRuntimeAction(BaseModel):
    id: uuid.UUID
    session_id: str
    action_type: str
    tool_name: str | None = None
    model_name: str | None = None
    duration_ms: int | None = None
    error: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class AgentMemoryRuntimeStatus(BaseModel):
    enabled: bool
    episodic_facts_total: int
    pinned_facts_total: int
    memory_facts_total: int
    graph_nodes_total: int
    graph_edges_total: int
    chunks_total: int
    evidence_total: int
    embeddings_total: int
    embeddings_by_status: dict[str, int]
    active_embedding_model: str | None = None
    active_embedding_collection: str | None = None
    qdrant_points: int | None = None
    last_episodic_at: datetime | None = None


class AgentRuntimeStatus(BaseModel):
    ok: bool
    models: AgentRuntimeModels
    counters: AgentRuntimeCounters
    memory: AgentMemoryRuntimeStatus
    recent_actions: list[AgentRuntimeAction]


class ConfigProposalCreate(BaseModel):
    setting_path: str = Field(..., min_length=1, max_length=200)
    proposed_value: Any
    reason: str = Field(..., min_length=1)
    risk_level: Literal["low", "medium", "high", "critical"] = "medium"
    requested_by: str = "sveta"


class ConfigProposalOut(BaseModel):
    id: uuid.UUID
    setting_path: str
    proposed_value: Any
    current_value: Any
    reason: str
    risk_level: str
    protected: bool
    status: str
    requested_by: str
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_comment: str | None = None
    applied_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @computed_field  # type: ignore[prop-decorator]
    @property
    def impact(self) -> str | None:
        """What approving it changes, for the owner's card."""
        return protected_setting_impact(self.setting_path)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def age_days(self) -> int:
        return max(0, (datetime.now(UTC) - self.created_at).days)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def stale(self) -> bool:
        """Pending for weeks: likely left over (a live check, an old idea)."""
        return self.status == "pending" and self.age_days >= _STALE_PROPOSAL_DAYS

    @computed_field  # type: ignore[prop-decorator]
    @property
    def current_changed(self) -> bool:
        """The setting moved since the proposal recorded its current value."""
        if self.status != "pending":
            return False
        try:
            now = _json_value(_current_setting_value(self.setting_path))
        except HTTPException:
            return False
        return now != self.current_value


_STALE_PROPOSAL_DAYS = 14


class ProposalDecision(BaseModel):
    approved: bool
    decided_by: str = "user"
    comment: str | None = None


class AgentTaskCreate(BaseModel):
    objective: str = Field(..., min_length=1)
    description: str | None = None
    role: str = "worker"
    team_id: uuid.UUID | None = None
    metadata: dict | None = None


class AgentTaskPropose(BaseModel):
    objective: str = Field(..., min_length=1)
    description: str | None = None
    role: str = "worker"
    rationale: str | None = None
    suggested_trigger: str | None = None
    metadata: dict | None = None
    # T7a: an open task with the same objective is already_exists; a second
    # one passes only explicitly, and the agent's request is owner-confirmed.
    allow_duplicate: bool = False
    # Open tasks about the same named thing (supplier, customer) that the
    # agent read in a similar_exists answer and judged to be other work.
    not_a_duplicate_of: list[uuid.UUID] = Field(default_factory=list)


class AgentTaskDecision(BaseModel):
    approved: bool
    decided_by: str = "user"
    comment: str | None = None


class AgentTaskOut(BaseModel):
    id: uuid.UUID
    objective: str
    description: str | None = None
    role: str
    status: str
    team_id: uuid.UUID | None = None
    output: str | None = None
    metadata_: dict | None = Field(
        None,
        validation_alias=AliasChoices("metadata_", "metadata"),
        serialization_alias="metadata",
    )
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True, "populate_by_name": True}


class AgentTeamCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    purpose: str | None = None
    metadata: dict | None = None


class AgentTeamOut(BaseModel):
    id: uuid.UUID
    name: str
    status: str
    purpose: str | None = None
    metadata_: dict | None = Field(None, serialization_alias="metadata")
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True, "populate_by_name": True}


class AgentCronCreate(BaseModel):
    schedule: str = Field(..., min_length=1, max_length=120)
    prompt: str = Field(..., min_length=1)
    delegation_grant_id: uuid.UUID
    description: str | None = None
    metadata: dict | None = None


class AgentCronOut(BaseModel):
    id: uuid.UUID
    schedule: str
    prompt: str
    description: str | None = None
    owner_key: str | None = None
    delegation_grant_id: uuid.UUID | None = None
    enabled: bool
    last_run_at: datetime | None = None
    run_count: int
    metadata_: dict | None = Field(None, serialization_alias="metadata")
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True, "populate_by_name": True}


class PluginManifestIn(BaseModel):
    plugin_key: str = Field(..., min_length=1, max_length=200)
    name: str = Field(..., min_length=1, max_length=200)
    version: str = "0.1.0"
    description: str | None = None
    manifest: dict
    risk_level: Literal["low", "medium", "high", "critical"] = "medium"
    installed_by: str = "sveta"


class AgentPluginOut(BaseModel):
    id: uuid.UUID
    plugin_key: str
    name: str
    version: str
    description: str | None = None
    manifest: dict
    enabled: bool
    risk_level: str
    installed_by: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class CapabilityProposalCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    missing_capability: str = Field(..., min_length=1)
    reason: str = Field(..., min_length=1)
    suggested_artifact: Literal["tool", "skill", "script", "workspace_template"] = "tool"
    draft: dict
    risk_level: Literal["low", "medium", "high", "critical"] = "medium"
    rollback_plan: list[str] | None = None
    requested_by: str = "sveta"
    metadata: dict | None = None


class CapabilityProposalOut(BaseModel):
    id: uuid.UUID
    title: str
    missing_capability: str
    reason: str
    suggested_artifact: str
    status: str
    risk_level: str
    sandbox_status: str
    test_status: str
    audit_status: str
    draft: dict
    rollback_plan: list | None = None
    requested_by: str
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_comment: str | None = None
    metadata_: dict | None = Field(None, serialization_alias="metadata")
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True, "populate_by_name": True}


class CapabilityDecision(BaseModel):
    approved: bool
    decided_by: str = "user"
    comment: str | None = None


def _json_value(value: Any) -> dict:
    return {"value": value}


def _unwrap_value(value: dict | None) -> Any:
    if isinstance(value, dict) and set(value.keys()) == {"value"}:
        return value["value"]
    return value


def _current_setting_value(setting_path: str) -> Any:
    from app.ai.agent_config import BuiltinAgentConfig

    top_level = setting_path.split(".")[0]
    known_fields = set(BuiltinAgentConfig.model_fields.keys())
    if top_level not in known_fields:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown setting: {setting_path!r}. Valid top-level keys: {sorted(known_fields)}",
        )
    config = get_builtin_agent_config().model_dump(mode="json")
    value: Any = config
    for part in setting_path.split("."):
        if not isinstance(value, dict) or part not in value:
            raise HTTPException(status_code=404, detail=f"Unknown setting: {setting_path}")
        value = value[part]
    return value


def _setting_update(setting_path: str, value: Any) -> BuiltinAgentConfigUpdate:
    if "." in setting_path:
        raise HTTPException(
            status_code=400,
            detail="Nested setting apply is not supported yet; propose a top-level setting",
        )
    try:
        return BuiltinAgentConfigUpdate(**{setting_path: value})
    except ValidationError as exc:
        # Was a 500 at approval time; a value that cannot apply is refused
        # when proposed.
        raise HTTPException(
            status_code=422, detail=f"Invalid value for {setting_path}: {exc.errors()[0]['msg']}"
        ) from exc


def _apply_setting(setting_path: str, value: Any) -> None:
    update_builtin_agent_config(_setting_update(setting_path, value))


async def _create_config_proposal(
    payload: ConfigProposalCreate,
    db: AsyncSession,
) -> AgentConfigProposal:
    current_value = _current_setting_value(payload.setting_path)
    _setting_update(payload.setting_path, payload.proposed_value)
    protected = is_protected_setting(payload.setting_path)
    proposal = AgentConfigProposal(
        setting_path=payload.setting_path,
        proposed_value=_json_value(payload.proposed_value),
        current_value=_json_value(current_value),
        reason=payload.reason,
        risk_level=setting_risk_level(payload.setting_path, payload.risk_level),
        protected=protected,
        requested_by=payload.requested_by,
        status="pending" if protected else "applied",
    )
    if not protected:
        _apply_setting(payload.setting_path, payload.proposed_value)
        await model_runtime_store.persist_current_agent_config(db)
        proposal.applied_at = datetime.now(UTC)
    db.add(proposal)
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def _create_agent_task(payload: AgentTaskCreate, db: AsyncSession) -> AgentTask:
    task = AgentTask(
        objective=payload.objective,
        description=payload.description,
        role=payload.role,
        team_id=payload.team_id,
        metadata_=payload.metadata,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


_OPEN_TASK_STATUSES = ("proposed", "created", "running")


def _quoted_names(text: str) -> set[str]:
    return {n.strip().lower().replace("ё", "е") for n in re.findall(r"«([^»]+)»", text)}


def _word_matches(word: str, words: set[str]) -> bool:
    """The same word up to an ending (сверять/сверка, цены/цен)."""
    for other in words:
        common = len(os.path.commonprefix([word, other]))
        if word == other or (common >= 3 and common >= min(len(word), len(other)) - 1):
            return True
    return False


def _same_objective(a: str, b: str) -> bool:
    """The same task reworded. Quoted names must match exactly — a share of
    common words alone would merge two tasks that differ only in the supplier
    (7 of 9 words shared) — and most other words must match both ways.

    E52 run 3: «Ежемесячная сверка цен ООО «Эвал-Сталь» с их прайсом» was
    proposed next to the open «Сверять цены ООО «Эвал-Сталь» с их прайсом раз
    в месяц»; an equal-stems rule let it through."""
    if _quoted_names(a) != _quoted_names(b):
        return False
    left = {w for w in re.findall(r"[0-9a-zа-я]+", a.lower().replace("ё", "е")) if len(w) >= 3}
    right = {w for w in re.findall(r"[0-9a-zа-я]+", b.lower().replace("ё", "е")) if len(w) >= 3}
    if not left or not right:
        return False
    there = sum(_word_matches(w, right) for w in left) / len(left)
    back = sum(_word_matches(w, left) for w in right) / len(right)
    return min(there, back) >= 0.6


async def _propose_agent_task(
    payload: AgentTaskPropose,
    db: AsyncSession,
    *,
    commit: bool = True,
) -> AgentTask:
    if not payload.allow_duplicate:
        # E52: the employee re-proposed an open task, reworded, in 3 runs of 3.
        open_tasks = (
            await db.execute(
                select(AgentTask)
                .where(AgentTask.status.in_(_OPEN_TASK_STATUSES))
                .order_by(AgentTask.created_at.desc())
                .limit(500)
            )
        ).scalars()
        open_tasks = list(open_tasks)
        existing = next(
            (t for t in open_tasks if _same_objective(t.objective, payload.objective)), None
        )
        if existing is None:
            # Whether a reworded task is the same work is the model's
            # judgement, not a word count: E52 run 10 «Ежемесячная сверка
            # цен ООО «Эвал-Сталь» с актуальным прайсом» passed next to the
            # open «Сверять цены ООО «Эвал-Сталь» с их прайсом раз в месяц»
            # (5 words of 9). Open tasks about the same named thing go back
            # to the model once; it names the ones it read as other work.
            names = _quoted_names(payload.objective)
            judged = set(payload.not_a_duplicate_of)
            similar = [
                t for t in open_tasks if names & _quoted_names(t.objective) and t.id not in judged
            ]
            if similar:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "similar_exists",
                        "message": (
                            "Задача НЕ создана: есть открытые задачи о том же. Сравни "
                            "по смыслу. Если одна из них — та же работа другими словами "
                            "(то же действие с тем же объектом, иначе названа "
                            "периодичность или формулировка), вторую не предлагай: "
                            "сообщи пользователю о существующей. Если твоя — другая "
                            "работа, повтори task_propose с not_a_duplicate_of: [id "
                            "этих задач]."
                        ),
                        "tasks": [
                            {"id": str(t.id), "objective": t.objective, "status": t.status}
                            for t in similar[:5]
                        ],
                    },
                )
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "already_exists",
                    "message": (
                        "Такая задача уже есть. Не предлагайте вторую — сообщите о существующей. "
                        "Вторую — только если пользователь прямо попросит."
                    ),
                    "task": {
                        "id": str(existing.id),
                        "objective": existing.objective,
                        "status": existing.status,
                    },
                },
            )
    metadata = {
        "proposal_kind": "agent_task",
        "approval_required": True,
        "source": "agent_control.task_propose",
        **(payload.metadata or {}),
    }
    if payload.rationale:
        metadata["rationale"] = payload.rationale
    if payload.suggested_trigger:
        metadata["suggested_trigger"] = payload.suggested_trigger
    task = AgentTask(
        objective=payload.objective,
        description=payload.description,
        role=payload.role,
        status="proposed",
        metadata_=metadata,
    )
    db.add(task)
    if commit:
        await db.commit()
    else:
        await db.flush()
    await db.refresh(task)
    return task


async def _create_capability_proposal(
    payload: CapabilityProposalCreate,
    db: AsyncSession,
) -> CapabilityProposal:
    proposal = CapabilityProposal(
        title=payload.title,
        missing_capability=payload.missing_capability,
        reason=payload.reason,
        suggested_artifact=payload.suggested_artifact,
        draft=payload.draft,
        risk_level=payload.risk_level,
        rollback_plan=payload.rollback_plan,
        requested_by=payload.requested_by,
        metadata_=payload.metadata,
    )
    db.add(proposal)
    await db.commit()
    await db.refresh(proposal)
    # A proposal is a report of a missing capability, not a request to decide:
    # generated capabilities are retired (E48), so no approval card is sent.
    return proposal


@router.get("/control-plane/status", response_model=AgentControlPlaneStatus)
async def control_plane_status(db: AsyncSession = Depends(get_db)) -> AgentControlPlaneStatus:
    config = get_builtin_agent_config()
    plugin_total = await db.scalar(select(func.count()).select_from(AgentPlugin))
    plugin_enabled = await db.scalar(
        select(func.count()).select_from(AgentPlugin).where(AgentPlugin.enabled.is_(True))
    )
    tasks_open = await db.scalar(
        select(func.count())
        .select_from(AgentTask)
        .where(AgentTask.status.notin_(["completed", "failed", "rejected", "stopped"]))
    )
    tasks_proposed = await db.scalar(
        select(func.count()).select_from(AgentTask).where(AgentTask.status == "proposed")
    )
    tasks_running = await db.scalar(
        select(func.count()).select_from(AgentTask).where(AgentTask.status == "running")
    )
    crons_enabled = await db.scalar(
        select(func.count()).select_from(AgentCron).where(AgentCron.enabled.is_(True))
    )
    memory_total = await db.scalar(select(func.count()).select_from(MemoryFact))
    memory_promotions_pending = await db.scalar(
        select(func.count()).select_from(MemoryFact).where(MemoryFact.kind == "proposed_fact")
    )
    web_sources_proposed = await db.scalar(
        select(func.count())
        .select_from(MemoryFact)
        .where(
            MemoryFact.kind == "web_source",
            MemoryFact.metadata_["source_status"].as_string() == "proposed",
        )
    )
    learning_rules_proposed = await db.scalar(
        select(func.count())
        .select_from(TechnologyLearningRule)
        .where(TechnologyLearningRule.status == "proposed")
    )
    capability_open = await db.scalar(
        select(func.count())
        .select_from(CapabilityProposal)
        .where(CapabilityProposal.status.in_(["draft", "sandbox_ready", "pending_approval"]))
    )
    return AgentControlPlaneStatus(
        ok=True,
        autonomy_mode=config.autonomy_mode,
        permission_mode=config.permission_mode,
        safe_auto_apply_enabled=config.safe_auto_apply_enabled,
        protected_settings=sorted(
            name for name in type(config).model_fields if is_protected_setting(name)
        ),
        skills_total=_count_active_skills(config),
        approval_gates_total=_approval_gates_total(config),
        plugins_total=int(plugin_total or 0),
        plugins_enabled=int(plugin_enabled or 0),
        tasks_open=int(tasks_open or 0),
        tasks_proposed=int(tasks_proposed or 0),
        tasks_running=int(tasks_running or 0),
        crons_enabled=int(crons_enabled or 0),
        memory_facts_total=int(memory_total or 0),
        memory_promotions_pending=int(memory_promotions_pending or 0),
        web_sources_proposed=int(web_sources_proposed or 0),
        learning_rules_proposed=int(learning_rules_proposed or 0),
        mcp_servers_total=len(config.mcp_servers or []),
        capability_proposals_open=int(capability_open or 0),
    )


class AgentQualityReport(BaseModel):
    """Как агент работает — по данным, а не по ощущениям."""

    window_days: int
    approvals_total: int
    approvals_approved: int
    approvals_rejected: int
    top_rejected: list[dict]
    triage_corrections: list[dict]
    ratings_up: int
    ratings_down: int
    recent_complaints: list[dict]


@router.get("/quality", response_model=AgentQualityReport)
async def agent_quality(
    days: int = 30,
    db: AsyncSession = Depends(get_db),
) -> AgentQualityReport:
    """Витрина качества работы агента.

    Сырьё собиралось давно: решения по подтверждениям, исправления категорий
    писем, оценки ответов. Посмотреть на это одним взглядом было негде — а
    «какие действия у нас чаще всего отклоняют» это и есть список того, что
    агент делает не так.
    """
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from app.db.models import (
        Approval,
        ApprovalStatus,
        EmailTriageResult,
        MemoryFact,
        MessageRating,
    )

    since = datetime.now(UTC) - timedelta(days=max(1, days))

    rows = (
        await db.execute(
            select(Approval.status, Approval.action_type, func.count(Approval.id))
            .where(Approval.created_at >= since, Approval.requested_by == "sveta")
            .group_by(Approval.status, Approval.action_type)
        )
    ).all()
    approved = rejected = 0
    rejected_by_action: dict[str, int] = {}
    for status, action_type, count in rows:
        label = str(getattr(action_type, "value", action_type))
        if status == ApprovalStatus.approved:
            approved += int(count)
        elif status == ApprovalStatus.rejected:
            rejected += int(count)
            rejected_by_action[label] = rejected_by_action.get(label, 0) + int(count)

    corrections = (
        await db.execute(
            select(
                EmailTriageResult.category,
                EmailTriageResult.corrected_category,
                func.count(EmailTriageResult.id),
            )
            .where(
                EmailTriageResult.corrected_category.isnot(None),
                EmailTriageResult.created_at >= since,
            )
            .group_by(EmailTriageResult.category, EmailTriageResult.corrected_category)
            .order_by(func.count(EmailTriageResult.id).desc())
            .limit(10)
        )
    ).all()

    ratings = (
        await db.execute(
            select(MessageRating.rating, func.count(MessageRating.id))
            .where(MessageRating.created_at >= since)
            .group_by(MessageRating.rating)
        )
    ).all()
    up = sum(int(c) for r, c in ratings if r and r > 0)
    down = sum(int(c) for r, c in ratings if r and r < 0)

    complaints = (
        await db.execute(
            select(MemoryFact.summary, MemoryFact.created_at)
            .where(
                MemoryFact.source == "user_rating",
                MemoryFact.created_at >= since,
            )
            .order_by(MemoryFact.created_at.desc())
            .limit(10)
        )
    ).all()

    return AgentQualityReport(
        window_days=days,
        approvals_total=approved + rejected,
        approvals_approved=approved,
        approvals_rejected=rejected,
        top_rejected=[
            {"action": action, "count": count}
            for action, count in sorted(rejected_by_action.items(), key=lambda kv: -kv[1])[:10]
        ],
        triage_corrections=[
            {"was": was, "now": now_, "count": int(count)} for was, now_, count in corrections
        ],
        ratings_up=up,
        ratings_down=down,
        recent_complaints=[
            {"text": text, "at": at.isoformat() if at else None} for text, at in complaints
        ],
    )


@router.get("/runtime/status", response_model=AgentRuntimeStatus)
async def runtime_status(db: AsyncSession = Depends(get_db)) -> AgentRuntimeStatus:
    """Runtime observability for the built-in agent and memory stack."""
    config = get_builtin_agent_config()
    day_ago = datetime.now(UTC) - timedelta(hours=24)

    llm_calls = await db.scalar(
        select(func.count())
        .select_from(AgentAction)
        .where(AgentAction.action_type == "llm_call", AgentAction.created_at >= day_ago)
    )
    tool_calls = await db.scalar(
        select(func.count())
        .select_from(AgentAction)
        .where(AgentAction.action_type == "tool_call", AgentAction.created_at >= day_ago)
    )
    errors = await db.scalar(
        select(func.count())
        .select_from(AgentAction)
        .where(AgentAction.error.is_not(None), AgentAction.created_at >= day_ago)
    )
    avg_duration = await db.scalar(
        select(func.avg(AgentAction.duration_ms)).where(
            AgentAction.action_type == "llm_call",
            AgentAction.duration_ms.is_not(None),
            AgentAction.created_at >= day_ago,
        )
    )
    last_error_action = (
        (
            await db.execute(
                select(AgentAction)
                .where(AgentAction.error.is_not(None))
                .order_by(AgentAction.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    recent_actions = list(
        (await db.execute(select(AgentAction).order_by(AgentAction.created_at.desc()).limit(12)))
        .scalars()
        .all()
    )

    memory_facts = await db.scalar(select(func.count()).select_from(MemoryFact))
    episodic_facts = await db.scalar(
        select(func.count()).select_from(MemoryFact).where(MemoryFact.kind == "chat_turn")
    )
    pinned_facts = await db.scalar(
        select(func.count()).select_from(MemoryFact).where(MemoryFact.pinned.is_(True))
    )
    last_episodic_at = await db.scalar(
        select(func.max(MemoryFact.created_at)).where(MemoryFact.kind == "chat_turn")
    )
    graph_nodes = await db.scalar(select(func.count()).select_from(KnowledgeNode))
    graph_edges = await db.scalar(select(func.count()).select_from(KnowledgeEdge))
    chunks = await db.scalar(select(func.count()).select_from(DocumentChunk))
    evidence = await db.scalar(select(func.count()).select_from(EvidenceSpan))
    embedding_rows = (
        await db.execute(
            select(MemoryEmbeddingRecord.status, func.count()).group_by(
                MemoryEmbeddingRecord.status
            )
        )
    ).all()
    embeddings_by_status = {str(status): int(count) for status, count in embedding_rows}
    embeddings_total = sum(embeddings_by_status.values())
    active_embedding_model: str | None = None
    active_embedding_collection: str | None = None
    qdrant_points: int | None = None
    try:
        from app.ai.embeddings import get_active_embedding_profile
        from app.vector.qdrant_store import collection_count_for

        profile = get_active_embedding_profile()
        active_embedding_model = profile.model_key
        active_embedding_collection = profile.collection_name
        loop = asyncio.get_event_loop()
        qdrant_points = await asyncio.wait_for(
            loop.run_in_executor(None, collection_count_for, profile.collection_name),
            timeout=3.0,
        )
    except Exception:
        pass

    return AgentRuntimeStatus(
        ok=True,
        models=AgentRuntimeModels(
            provider=config.provider,
            orchestrator_model=config.orchestrator_model,
            worker_model=config.worker_model or config.model,
            auditor_model=config.auditor_model or config.worker_model or config.model,
            compression_model=config.compression_model,
            fallback_providers=list(config.fallback_providers or []),
        ),
        counters=AgentRuntimeCounters(
            llm_calls_24h=int(llm_calls or 0),
            tool_calls_24h=int(tool_calls or 0),
            errors_24h=int(errors or 0),
            avg_llm_duration_ms_24h=int(avg_duration) if avg_duration is not None else None,
            last_error=last_error_action.error if last_error_action else None,
            last_error_at=last_error_action.created_at if last_error_action else None,
        ),
        memory=AgentMemoryRuntimeStatus(
            enabled=config.memory_enabled,
            episodic_facts_total=int(episodic_facts or 0),
            pinned_facts_total=int(pinned_facts or 0),
            memory_facts_total=int(memory_facts or 0),
            graph_nodes_total=int(graph_nodes or 0),
            graph_edges_total=int(graph_edges or 0),
            chunks_total=int(chunks or 0),
            evidence_total=int(evidence or 0),
            embeddings_total=embeddings_total,
            embeddings_by_status=embeddings_by_status,
            active_embedding_model=active_embedding_model,
            active_embedding_collection=active_embedding_collection,
            qdrant_points=qdrant_points,
            last_episodic_at=last_episodic_at,
        ),
        recent_actions=recent_actions,
    )


@router.post("/config/proposals", response_model=ConfigProposalOut)
async def create_config_proposal(
    payload: ConfigProposalCreate,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentConfigProposal:
    return await _create_config_proposal(payload, db)


@router.post("/config/propose", response_model=ConfigProposalOut)
async def propose_config_change(
    payload: ConfigProposalCreate,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentConfigProposal:
    """Skill: config.propose — Propose an agent configuration change."""
    return await _create_config_proposal(payload, db)


@router.get("/config/proposals", response_model=list[ConfigProposalOut])
async def list_config_proposals(
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[AgentConfigProposal]:
    stmt = select(AgentConfigProposal).order_by(AgentConfigProposal.created_at.desc())
    if status:
        stmt = stmt.where(AgentConfigProposal.status == status)
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.post("/config/proposals/{proposal_id}/decide", response_model=ConfigProposalOut)
async def decide_config_proposal(
    proposal_id: uuid.UUID,
    payload: ProposalDecision,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentConfigProposal:
    proposal = await db.get(AgentConfigProposal, proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if proposal.status not in {"pending", "applied"}:
        raise HTTPException(status_code=409, detail="Proposal already decided")

    now = datetime.now(UTC)
    proposal.decided_by = payload.decided_by
    proposal.decided_at = now
    proposal.decision_comment = payload.comment
    if payload.approved:
        _apply_setting(proposal.setting_path, _unwrap_value(proposal.proposed_value))
        await model_runtime_store.persist_current_agent_config(db)
        proposal.status = "approved"
        proposal.applied_at = now
    else:
        proposal.status = "rejected"
    # Protected settings are never changed silently: the decision is audited.
    await log_action(
        db,
        action=f"agent_config.proposal_{proposal.status}",
        entity_type="agent_config_proposal",
        entity_id=proposal.id,
        user_id=_user.sub,
        details={
            "setting_path": proposal.setting_path,
            "proposed_value": proposal.proposed_value,
            "previous_value": proposal.current_value,
            "risk_level": proposal.risk_level,
            "decided_by": payload.decided_by,
        },
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


@router.get("/skills")
async def list_skills() -> dict:
    config = get_builtin_agent_config()
    registry_path = gateway_config.registry_path
    if not registry_path.exists():
        return {"skills": []}
    import yaml

    data = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
    approval_gates = set(config.approval_gates)
    full_access = is_full_access_mode(config)
    exposed = set(config.exposed_skills)
    skills = []
    for skill in data.get("skills") or data.get("tools") or []:
        name = str(skill.get("name") or "")
        if not name:
            continue
        skills.append(
            {
                "name": name,
                "description": skill.get("description", ""),
                "method": skill.get("method", ""),
                "path": skill.get("path", ""),
                "enabled": name in exposed,
                "approval_required": False if full_access else (name in approval_gates),
                "risk_level": classify_skill_risk(name),
            }
        )
    return {"skills": skills}


@router.post("/tasks", response_model=AgentTaskOut)
async def create_agent_task(
    payload: AgentTaskCreate,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentTask:
    return await _create_agent_task(payload, db)


@router.post("/tasks/create", response_model=AgentTaskOut)
async def create_agent_task_tool(
    payload: AgentTaskCreate,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentTask:
    """Skill: task.create — Create an agent work item."""
    return await _create_agent_task(payload, db)


@router.post("/tasks/propose", response_model=AgentTaskOut)
async def propose_agent_task_tool(
    payload: AgentTaskPropose,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> AgentTask | dict:
    """Skill: task.propose — Propose autonomous work without executing it."""
    if idempotency_key is None:
        return await _propose_agent_task(payload, db)
    from app.domain.action_receipts import prepare_proposal_receipt, record_proposal_receipt

    action, receipt = await prepare_proposal_receipt(
        db,
        idempotency_key,
        _user,
        payload,
        AgentTaskPropose,
    )
    if receipt is not None:
        return receipt["response"]
    task = await _propose_agent_task(payload, db, commit=False)
    response = AgentTaskOut.model_validate(task).model_dump(mode="json", by_alias=True)
    await record_proposal_receipt(db, action, response)
    await db.commit()
    return response


@router.post("/tasks/{task_id}/decide", response_model=AgentTaskOut)
async def decide_agent_task(
    task_id: uuid.UUID,
    payload: AgentTaskDecision,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_human_role(UserRole.admin)),
) -> AgentTask:
    """Approve/reject an autonomous task proposal."""
    task = await db.get(AgentTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Agent task not found")
    if task.status != "proposed":
        raise HTTPException(status_code=409, detail=f"Task is not proposed (status={task.status})")
    metadata = dict(task.metadata_ or {})
    metadata.update(
        {
            "decision_status": "approved" if payload.approved else "rejected",
            "decided_by": payload.decided_by,
            "decision_comment": payload.comment,
            "decided_at": datetime.now(UTC).isoformat(),
        }
    )
    task.metadata_ = metadata
    task.status = "created" if payload.approved else "rejected"
    await db.commit()
    await db.refresh(task)
    return task


@router.post("/tasks/{task_id}/run", response_model=AgentTaskOut)
async def run_agent_task(
    task_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_human_role(UserRole.admin)),
) -> AgentTask:
    """Bind a fresh approved task to the common durable intake and run it once."""
    task = await db.get(AgentTask, task_id, with_for_update=True)
    if not task:
        raise HTTPException(status_code=404, detail="Agent task not found")
    if task.status not in {"created", "running"}:
        raise HTTPException(status_code=409, detail=f"Task is not runnable (status={task.status})")

    started_at = datetime.now(UTC)
    from app.db.agent_runtime_models import DurableChatRun
    from app.db.models import ChatMessage, ChatSession, User, WorkOrder

    prompt = task.objective + (
        f"\n\nКонтекст задачи:\n{task.description}" if task.description else ""
    )
    work_order = (
        await db.execute(
            select(WorkOrder).where(WorkOrder.legacy_agent_task_id == task.id).with_for_update()
        )
    ).scalar_one_or_none()
    durable_run = None
    should_execute = False
    if work_order is not None:
        from app.db.work_budget_models import WorkBudgetLedger

        durable_run = await db.scalar(
            select(DurableChatRun).where(DurableChatRun.work_order_id == work_order.id)
        )
        durable_session = (
            await db.get(ChatSession, durable_run.session_id) if durable_run is not None else None
        )
        user_message = (
            await db.get(ChatMessage, durable_run.user_message_id)
            if durable_run is not None
            else None
        )
        ledger = (
            await db.get(WorkBudgetLedger, work_order.budget_ledger_id)
            if work_order.budget_ledger_id is not None
            else None
        )
        active_owner = await db.scalar(select(User.is_active).where(User.sub == _user.sub))
        expected_external_id = f"agent-task:{task.id}"
        expected_request_id = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"agent-task:{task.id}:owner:{_user.sub}",
        )
        task_metadata = dict(task.metadata_ or {})
        binding_valid = (
            work_order.owner_key == _user.sub
            and work_order.source == "durable_chat"
            and work_order.objective == prompt
            and durable_run is not None
            and durable_run.owner_key == _user.sub
            and durable_run.intake_channel == "http"
            and durable_run.external_message_id == expected_external_id
            and durable_run.request_id == expected_request_id
            and durable_session is not None
            and durable_session.user_key == _user.sub
            and user_message is not None
            and user_message.session_id == durable_session.id
            and user_message.role == "user"
            and user_message.content == prompt
            and ledger is not None
            and ledger.owner_key == _user.sub
            and ledger.root_work_order_id == work_order.id
            and (work_order.metadata_ or {}).get("chat_session_id") == str(durable_session.id)
            and task_metadata.get("work_order_id") == str(work_order.id)
            and task_metadata.get("durable_chat_run_id") == str(durable_run.id)
            and task_metadata.get("chat_session_id") == str(durable_session.id)
        )
        if active_owner is False or not binding_valid:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "agent_task_durable_migration_required",
                    "message": (
                        "Existing AgentTask work is not a current owner-bound durable intake; "
                        "automatic migration or replay is disabled"
                    ),
                },
            )
        # Idempotent retry after the atomic intake commit never starts another
        # executor. The durable scheduler owns any still-ready work, while an
        # already-running/unknown attempt keeps its existing fence and ledger.
    elif task.status == "running":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "agent_task_durable_binding_missing",
                "message": "Running AgentTask has no durable WorkOrder binding",
            },
        )
    else:
        from app.domain.agent_intake import (
            AgentIntakeError,
            AgentIntakeRequest,
            VerifiedIntakeIdentity,
            submit_agent_intake,
        )

        external_message_id = f"agent-task:{task.id}"
        try:
            intake = await submit_agent_intake(
                db,
                identity=VerifiedIntakeIdentity(account_key=_user.sub, channel="http"),
                request=AgentIntakeRequest(
                    channel="http",
                    external_message_id=external_message_id,
                    request_id=uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"agent-task:{task.id}:owner:{_user.sub}",
                    ),
                    content=prompt,
                ),
                commit=False,
            )
        except AgentIntakeError as exc:
            # Intake validation is normally completed before the first write,
            # but the whole adapter boundary is atomic even if a future intake
            # validator rejects after staging the session/run/order graph.
            # Never leave those staged rows available to a later commit on the
            # request session.
            await db.rollback()
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if not intake.created:
            # A previously committed intake without the unique AgentTask link
            # is not safe to adopt: it may have already dispatched under a
            # different lifecycle. Do not manufacture the missing provenance.
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "agent_task_durable_binding_missing",
                    "message": "Existing durable intake is not bound to this AgentTask",
                },
            )
        work_order = intake.order
        durable_run = intake.run
        work_order.legacy_agent_task_id = task.id
        work_order.metadata_ = {
            **dict(work_order.metadata_ or {}),
            "legacy_agent_task_role": task.role,
            "legacy_agent_team_id": str(task.team_id) if task.team_id else None,
        }
        metadata = dict(task.metadata_ or {})
        metadata.update(
            {
                "run_status": "running",
                "run_started_at": started_at.isoformat(),
                "run_dispatch_claimed_at": started_at.isoformat(),
                "work_order_id": str(work_order.id),
                "durable_chat_run_id": str(durable_run.id),
                "chat_session_id": str(durable_run.session_id),
            }
        )
        task.metadata_ = metadata
        task.status = "running"
        # Task state, owner-bound run, WorkOrder, plan and fresh ledger become
        # visible atomically. No `running` AgentTask is committed before intake
        # validation succeeds.
        await db.commit()
        should_execute = True

    execution_error: str | None = None
    if should_execute:
        try:
            from app.config import settings
            from app.tasks.work_orders import execute_work_order_now

            execution_factory = (
                async_sessionmaker(bind=db.bind, expire_on_commit=False)
                if settings.app_env == "test"
                else None
            )
            await execute_work_order_now(work_order.id, session_factory=execution_factory)
        except Exception as exc:
            logger.exception("durable_agent_task_execution_failed", task_id=str(task.id))
            execution_error = str(exc)

    await db.refresh(work_order)
    await db.refresh(task)
    metadata = dict(task.metadata_ or {})
    metadata.update(
        {
            "run_status": "completed" if work_order.status == "completed" else work_order.status,
            "work_order_id": str(work_order.id),
            "work_order_status": work_order.status,
            "durable_chat_run_id": str(durable_run.id),
        }
    )
    if execution_error:
        metadata["run_error"] = execution_error[:1000]
    if work_order.status == "completed":
        finished_at = datetime.now(UTC)
        task.status = "completed"
        task.output = work_order.result_summary or None
        metadata.update(
            {
                "run_finished_at": finished_at.isoformat(),
                "run_duration_ms": int((finished_at - started_at).total_seconds() * 1000),
            }
        )
    elif work_order.status in {"failed", "canceled"}:
        task.status = "failed"
        task.output = (
            str((work_order.blocker or {}).get("reason") or work_order.blocker or "") or None
        )
    else:
        # waiting_approval, blocked partial/outcome_unknown, and other durable
        # nonterminal/intervention states are not ordinary AgentTask failure and
        # must never authorize a fresh run on the next POST.
        task.status = "running"
    task.metadata_ = metadata
    await db.commit()
    await db.refresh(task)
    return task


@router.get("/tasks", response_model=list[AgentTaskOut])
async def list_agent_tasks(db: AsyncSession = Depends(get_db)) -> list[AgentTask]:
    result = await db.execute(select(AgentTask).order_by(AgentTask.created_at.desc()))
    return list(result.scalars().all())


@router.post("/teams", response_model=AgentTeamOut)
async def create_agent_team(
    payload: AgentTeamCreate,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentTeam:
    team = AgentTeam(name=payload.name, purpose=payload.purpose, metadata_=payload.metadata)
    db.add(team)
    await db.commit()
    await db.refresh(team)
    return team


@router.get("/teams", response_model=list[AgentTeamOut])
async def list_agent_teams(db: AsyncSession = Depends(get_db)) -> list[AgentTeam]:
    result = await db.execute(select(AgentTeam).order_by(AgentTeam.created_at.desc()))
    return list(result.scalars().all())


@router.post("/cron", response_model=AgentCronOut)
async def create_agent_cron(
    payload: AgentCronCreate,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_human_role(UserRole.admin)),
) -> AgentCron:
    from app.db.agent_runtime_models import DelegationGrant
    from app.domain.delegations import arguments_match

    cron_arguments = {
        "schedule": payload.schedule,
        "prompt_sha256": hashlib.sha256(payload.prompt.encode()).hexdigest(),
    }

    grant = await db.scalar(
        select(DelegationGrant).where(
            DelegationGrant.id == payload.delegation_grant_id,
            DelegationGrant.owner_key == _user.sub,
            DelegationGrant.revoked_at.is_(None),
            DelegationGrant.expires_at > datetime.now(UTC),
            DelegationGrant.used_actions < DelegationGrant.max_actions,
        )
    )
    if (
        grant is None
        or grant.actions != ["agent.cron.run"]
        or set(grant.constraints) != {"schedule", "prompt_sha256"}
        or not arguments_match(grant.constraints, cron_arguments)
    ):
        raise HTTPException(status_code=422, detail="An active owner delegation grant is required")
    cron = AgentCron(
        schedule=payload.schedule,
        prompt=payload.prompt,
        description=payload.description,
        owner_key=_user.sub,
        delegation_grant_id=grant.id,
        metadata_=payload.metadata,
    )
    db.add(cron)
    await db.commit()
    await db.refresh(cron)
    return cron


@router.get("/cron", response_model=list[AgentCronOut])
async def list_agent_crons(db: AsyncSession = Depends(get_db)) -> list[AgentCron]:
    result = await db.execute(select(AgentCron).order_by(AgentCron.created_at.desc()))
    return list(result.scalars().all())


class AgentCronPatch(BaseModel):
    enabled: bool | None = None
    description: str | None = None


@router.patch("/cron/{cron_id}", response_model=AgentCronOut)
async def patch_agent_cron(
    cron_id: uuid.UUID,
    payload: AgentCronPatch,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentCron:
    cron = await db.get(AgentCron, cron_id)
    if not cron:
        raise HTTPException(status_code=404, detail="Cron job not found")
    if payload.enabled is not None:
        cron.enabled = payload.enabled
    if payload.description is not None:
        cron.description = payload.description
    await db.commit()
    await db.refresh(cron)
    return cron


@router.post("/plugins", response_model=AgentPluginOut)
async def install_plugin_draft(
    payload: PluginManifestIn,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentPlugin:
    existing = await db.scalar(
        select(AgentPlugin).where(AgentPlugin.plugin_key == payload.plugin_key)
    )
    if existing:
        existing.name = payload.name
        existing.version = payload.version
        existing.description = payload.description
        existing.manifest = payload.manifest
        existing.risk_level = payload.risk_level
        plugin = existing
    else:
        plugin = AgentPlugin(
            plugin_key=payload.plugin_key,
            name=payload.name,
            version=payload.version,
            description=payload.description,
            manifest=payload.manifest,
            risk_level=payload.risk_level,
            installed_by=payload.installed_by,
        )
        db.add(plugin)
    await db.commit()
    await db.refresh(plugin)
    return plugin


@router.get("/plugins", response_model=list[AgentPluginOut])
async def list_plugins(db: AsyncSession = Depends(get_db)) -> list[AgentPlugin]:
    result = await db.execute(select(AgentPlugin).order_by(AgentPlugin.created_at.desc()))
    return list(result.scalars().all())


@router.post("/plugins/{plugin_key}/enable", response_model=AgentPluginOut)
async def enable_plugin(
    plugin_key: str,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentPlugin:
    plugin = await db.scalar(select(AgentPlugin).where(AgentPlugin.plugin_key == plugin_key))
    if not plugin:
        raise HTTPException(status_code=404, detail="Plugin not found")
    plugin.enabled = True
    await db.commit()
    await db.refresh(plugin)
    return plugin


@router.post("/plugins/{plugin_key}/disable", response_model=AgentPluginOut)
async def disable_plugin(
    plugin_key: str,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> AgentPlugin:
    plugin = await db.scalar(select(AgentPlugin).where(AgentPlugin.plugin_key == plugin_key))
    if not plugin:
        raise HTTPException(status_code=404, detail="Plugin not found")
    plugin.enabled = False
    await db.commit()
    await db.refresh(plugin)
    return plugin


@router.post("/capabilities", response_model=CapabilityProposalOut)
async def create_capability_proposal(
    payload: CapabilityProposalCreate,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> CapabilityProposal:
    return await _create_capability_proposal(payload, db)


@router.post("/capabilities/propose", response_model=CapabilityProposalOut)
async def propose_capability(
    payload: CapabilityProposalCreate,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> CapabilityProposal:
    """Skill: capability.propose — Propose a missing capability draft."""
    return await _create_capability_proposal(payload, db)


@router.get("/capabilities", response_model=list[CapabilityProposalOut])
async def list_capability_proposals(
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[CapabilityProposal]:
    stmt = select(CapabilityProposal).order_by(CapabilityProposal.created_at.desc())
    if status:
        stmt = stmt.where(CapabilityProposal.status == status)
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.get("/capabilities/{proposal_id}/status", response_model=CapabilityProposalOut)
async def get_capability_status(
    proposal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> CapabilityProposal:
    """Skill: capability.status — Read capability proposal lifecycle state."""
    proposal = await db.get(CapabilityProposal, proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="Capability proposal not found")
    return proposal


@router.post("/capabilities/{proposal_id}/sandbox-apply", include_in_schema=False)
async def sandbox_apply_capability(
    proposal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> None:
    raise HTTPException(410, "Capability generation is retired; use task-scoped scripts")


@router.post("/capabilities/{proposal_id}/decide", include_in_schema=False)
async def decide_capability_proposal(
    proposal_id: uuid.UUID,
    payload: CapabilityDecision,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> None:
    raise HTTPException(410, "Capability promotion is an engineering release operation")


@router.post("/capabilities/{proposal_id}/promote", include_in_schema=False)
async def promote_capability_proposal(
    proposal_id: uuid.UUID,
    decided_by: str = "user",
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> None:
    raise HTTPException(410, "Capability promotion is an engineering release operation")


# ── Recipe skills (learned declarative macros) ────────────────────────────────


class RecipeSkillOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    role: str
    intent: str | None = None
    output_channel: str | None = None
    trigger_examples: list
    steps: list
    param_slots: dict | None = None
    capability_schema_hash: str | None = None
    success_count: int
    fail_count: int
    # Trust/activation transparency: why a recipe still asks before replaying.
    worker_confirmations: int = 0
    confirmed_replays: int = 0
    last_used_at: datetime | None = None
    status: str
    created_by: str
    created_at: datetime

    model_config = {"from_attributes": True}


class RecipeDecision(BaseModel):
    decided_by: str = "user"


class ProcedureSummaryOut(BaseModel):
    name: str
    description: str


class ProcedureOut(ProcedureSummaryOut):
    text: str


@router.get("/procedures", response_model=list[ProcedureSummaryOut])
async def list_agent_procedures() -> list[ProcedureSummaryOut]:
    """Procedures the agent reads on demand (index shown in its prompt)."""
    from app.ai.procedures import list_procedures

    return [ProcedureSummaryOut(name=p.name, description=p.description) for p in list_procedures()]


@router.get("/procedures/{name}", response_model=ProcedureOut)
async def get_agent_procedure(name: str, db: AsyncSession = Depends(get_db)) -> ProcedureOut:
    from app.ai.procedures import read_procedure, record_use, refresh_learned

    await refresh_learned(db)
    proc = read_procedure(name)
    if proc is None:
        raise HTTPException(status_code=404, detail=f"Procedure '{name}' not found")
    if proc.learned:
        await record_use(db, proc.name)
        await db.commit()
    return ProcedureOut(name=proc.name, description=proc.description, text=proc.text)


class ProcedureProposalIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=300)
    text: str = Field(min_length=1, max_length=20000)
    reason: str | None = Field(default=None, max_length=2000)


class AgentProcedureOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str
    text: str
    status: str
    origin: str
    reason: str | None
    source_work_order_id: uuid.UUID | None
    proposed_by: str
    decided_by: str | None
    decided_at: datetime | None
    pinned: bool
    uses: int
    last_used_at: datetime | None
    created_at: datetime
    # The live text of the same name, for the owner to compare a new version.
    current_text: str | None = None


@router.post("/procedures-proposals", response_model=AgentProcedureOut, status_code=201)
async def propose_agent_procedure(
    payload: ProcedureProposalIn,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
) -> AgentProcedureOut:
    """The agent (or a person) proposes a procedure; nothing changes until the
    owner approves it on «Настройки → Процедуры»."""
    from app.ai.procedures import ProcedureError, propose, read_procedure, refresh_learned

    await refresh_learned(db)
    try:
        row = await propose(
            db,
            name=payload.name,
            description=payload.description,
            text=payload.text,
            reason=payload.reason,
            actor=current_user.sub,
            origin="owner" if not is_service_account(current_user) else "agent",
        )
    except ProcedureError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await log_action(
        db,
        action="procedure.proposed",
        entity_type="agent_procedure",
        entity_id=row.id,
        user_id=current_user.sub,
        details={"name": row.name},
    )
    await db.commit()
    current = read_procedure(row.name)
    out = AgentProcedureOut.model_validate(row)
    out.current_text = current.text if current else None
    return out


@router.get("/procedures-registry", response_model=list[AgentProcedureOut])
async def list_procedure_registry(
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_human_role(UserRole.admin)),
) -> list[AgentProcedureOut]:
    """Learned procedures and proposals, newest first, with the live text of each name."""
    from app.ai.procedures import builtin_procedures, read_procedure, refresh_learned
    from app.db.models import AgentProcedure

    await refresh_learned(db)
    stmt = select(AgentProcedure).order_by(AgentProcedure.created_at.desc()).limit(300)
    if status:
        stmt = stmt.where(AgentProcedure.status == status)
    builtins = {p.name: p.text for p in builtin_procedures()}
    out = []
    for row in (await db.scalars(stmt)).all():
        item = AgentProcedureOut.model_validate(row)
        if row.status == "proposed":
            live = read_procedure(row.name)
            item.current_text = live.text if live else builtins.get(row.name)
        out.append(item)
    return out


class ProcedureDecisionIn(BaseModel):
    approve: bool
    description: str | None = Field(default=None, max_length=300)
    text: str | None = Field(default=None, max_length=20000)


async def _registry_row(db: AsyncSession, procedure_id: uuid.UUID):
    from app.db.models import AgentProcedure

    row = await db.get(AgentProcedure, procedure_id, with_for_update=True)
    if row is None:
        raise HTTPException(status_code=404, detail="Procedure not found")
    return row


@router.post("/procedures-registry/{procedure_id}/decide", response_model=AgentProcedureOut)
async def decide_agent_procedure(
    procedure_id: uuid.UUID,
    payload: ProcedureDecisionIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(require_human_role(UserRole.admin)),
) -> AgentProcedureOut:
    """Approve (optionally edited) or reject a proposal. A procedure is a rule
    for the model like the prompt: only a person decides, and it is audited."""
    from app.ai.procedures import ProcedureError, decide

    row = await _registry_row(db, procedure_id)
    try:
        await decide(
            db,
            row,
            approve=payload.approve,
            actor=user.sub,
            text=payload.text,
            description=payload.description,
        )
    except ProcedureError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    await log_action(
        db,
        action="procedure.approved" if payload.approve else "procedure.rejected",
        entity_type="agent_procedure",
        entity_id=row.id,
        user_id=user.sub,
        details={"name": row.name, "edited": payload.text is not None},
    )
    await db.commit()
    return AgentProcedureOut.model_validate(row)


class ProcedurePinIn(BaseModel):
    pinned: bool


@router.post("/procedures-registry/{procedure_id}/pin", response_model=AgentProcedureOut)
async def pin_agent_procedure(
    procedure_id: uuid.UUID,
    payload: ProcedurePinIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(require_human_role(UserRole.admin)),
) -> AgentProcedureOut:
    """A pinned procedure is never moved to stale or the archive."""
    row = await _registry_row(db, procedure_id)
    row.pinned = payload.pinned
    await log_action(
        db,
        action="procedure.pinned" if payload.pinned else "procedure.unpinned",
        entity_type="agent_procedure",
        entity_id=row.id,
        user_id=user.sub,
        details={"name": row.name},
    )
    await db.commit()
    return AgentProcedureOut.model_validate(row)


@router.post("/procedures-registry/{procedure_id}/archive", response_model=AgentProcedureOut)
async def archive_agent_procedure(
    procedure_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(require_human_role(UserRole.admin)),
) -> AgentProcedureOut:
    row = await _registry_row(db, procedure_id)
    if row.status not in {"active", "stale"}:
        raise HTTPException(status_code=409, detail="В архив уходит только действующая процедура")
    row.status = "archived"
    await log_action(
        db,
        action="procedure.archived",
        entity_type="agent_procedure",
        entity_id=row.id,
        user_id=user.sub,
        details={"name": row.name},
    )
    await db.commit()
    return AgentProcedureOut.model_validate(row)


@router.post("/procedures-registry/{procedure_id}/restore", response_model=AgentProcedureOut)
async def restore_agent_procedure(
    procedure_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(require_human_role(UserRole.admin)),
) -> AgentProcedureOut:
    from app.ai.procedures import ProcedureError, restore

    row = await _registry_row(db, procedure_id)
    try:
        await restore(db, row, actor=user.sub)
    except ProcedureError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    await log_action(
        db,
        action="procedure.restored",
        entity_type="agent_procedure",
        entity_id=row.id,
        user_id=user.sub,
        details={"name": row.name},
    )
    await db.commit()
    return AgentProcedureOut.model_validate(row)


class ClarifyOption(BaseModel):
    label: str = Field(min_length=1, max_length=200)
    value: str | None = Field(default=None, max_length=500)


class ClarifyRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    # No options = an open question («какому поставщику?»): the person answers
    # in words. With options there are at least two to choose from.
    options: list[ClarifyOption] = Field(default_factory=list, max_length=5)
    recommended: bool = False


class ClarifyOut(BaseModel):
    question: str
    options: list[dict]
    recommended: bool


@router.post("/clarify", response_model=ClarifyOut)
async def clarify_question(payload: ClarifyRequest) -> ClarifyOut:
    """A question to the person with answer buttons (from hermes-agent's clarify).

    Nothing is stored here: the agent ends its turn with the question, the
    chat shows the options as buttons, and the choice comes back as the next
    message. Repeated labels are dropped so two buttons never say the same.
    """
    seen: set[str] = set()
    options = []
    for option in payload.options:
        label = " ".join(option.label.split())
        if label.casefold() in seen:
            continue
        seen.add(label.casefold())
        options.append({"label": label, "value": (option.value or "").strip() or label})
    if len(options) == 1:
        raise HTTPException(
            status_code=422,
            detail="A choice needs at least two distinct options; ask without options instead",
        )
    return ClarifyOut(
        question=" ".join(payload.question.split()),
        options=options,
        recommended=payload.recommended,
    )


class MentionOut(BaseModel):
    type: Literal["invoice", "document", "supplier"]
    id: uuid.UUID
    label: str
    hint: str | None = None


@router.get("/mentions", response_model=list[MentionOut])
async def search_mentions(
    q: str = Query("", max_length=100),
    limit: int = Query(8, ge=1, le=20),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
) -> list[MentionOut]:
    """Records for an @ reference in the chat: invoices, documents, suppliers.

    The person picks the exact record, so the agent is handed its id instead
    of searching by a number and taking a look-alike (hermes-agent's context
    references). Only rows this user may see are offered.
    """
    from app.db.models import Document, Invoice, Party
    from app.domain.access import document_visibility_filter, invoice_visibility_clause

    term = q.strip()
    like = f"%{term}%"
    found: list[MentionOut] = []

    invoices = select(Invoice, Party.name).outerjoin(Party, Party.id == Invoice.supplier_id)
    if term:
        invoices = invoices.where(or_(Invoice.invoice_number.ilike(like), Party.name.ilike(like)))
    clause = await invoice_visibility_clause(db, current_user)
    if clause is not None:
        invoices = invoices.where(clause)
    for invoice, supplier in (
        await db.execute(invoices.order_by(Invoice.created_at.desc()).limit(limit))
    ).all():
        found.append(
            MentionOut(
                type="invoice",
                id=invoice.id,
                label=invoice.invoice_number or "без номера",
                hint=supplier,
            )
        )

    suppliers = select(Party)
    if term:
        suppliers = suppliers.where(or_(Party.name.ilike(like), Party.inn.ilike(like)))
    for party in (await db.scalars(suppliers.order_by(Party.name).limit(limit))).all():
        found.append(MentionOut(type="supplier", id=party.id, label=party.name, hint=party.inn))

    documents = select(Document)
    if term:
        documents = documents.where(Document.file_name.ilike(like))
    clause = await document_visibility_filter(db, current_user)
    if clause is not None:
        documents = documents.where(clause)
    for doc in (
        await db.scalars(documents.order_by(Document.created_at.desc()).limit(limit))
    ).all():
        found.append(MentionOut(type="document", id=doc.id, label=doc.file_name))
    return found


@router.get("/recipes", response_model=list[RecipeSkillOut])
async def list_recipes(
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[RecipeSkill]:
    """Learned recipes (draft/active/retired)."""
    stmt = select(RecipeSkill).order_by(RecipeSkill.created_at.desc()).limit(200)
    if status:
        stmt = stmt.where(RecipeSkill.status == status)
    return list((await db.execute(stmt)).scalars().all())


@router.get("/recipes/{recipe_id}", response_model=RecipeSkillOut)
async def get_recipe(recipe_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> RecipeSkill:
    recipe = await db.get(RecipeSkill, recipe_id)
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return recipe


@router.post("/recipes/{recipe_id}/activate", response_model=RecipeSkillOut)
async def activate_recipe(
    recipe_id: uuid.UUID,
    payload: RecipeDecision | None = None,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> RecipeSkill:
    """Manually promote a draft recipe to active (replayable)."""
    recipe = await db.get(RecipeSkill, recipe_id)
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    recipe.status = "active"
    recipe.created_by = (payload.decided_by if payload else None) or recipe.created_by
    await db.commit()
    await db.refresh(recipe)
    return recipe


@router.post("/recipes/{recipe_id}/retire", response_model=RecipeSkillOut)
async def retire_recipe(
    recipe_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> RecipeSkill:
    recipe = await db.get(RecipeSkill, recipe_id)
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    recipe.status = "retired"
    await db.commit()
    await db.refresh(recipe)
    return recipe


@router.delete("/recipes/{recipe_id}")
async def delete_recipe(
    recipe_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
) -> dict:
    recipe = await db.get(RecipeSkill, recipe_id)
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    await db.delete(recipe)
    await db.commit()
    return {"status": "deleted", "id": str(recipe_id)}


# ── Diagnostics ───────────────────────────────────────────────────────────────


@router.get("/diagnostics")
async def get_agent_diagnostics() -> dict:
    """System health snapshot: LLM, Redis, workspace blocks, recent errors."""
    import httpx

    config = get_builtin_agent_config()
    result: dict = {
        "model": config.worker_model or config.model,
        "provider": config.provider,
        "ollama_url": config.ollama_url,
        "llm": {"status": "unknown"},
        "redis": {"status": "unknown"},
        "workspace": {"status": "unknown", "block_count": 0},
        "recent_errors": [],
    }

    # --- LLM health ---
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{config.ollama_url.rstrip('/')}/api/tags")
        if resp.status_code == 200:
            models = [m.get("name") for m in resp.json().get("models", [])]
            result["llm"] = {
                "status": "ok",
                "available_models": models,
                "worker_model_present": config.worker_model in models,
            }
        else:
            result["llm"] = {"status": "error", "http_status": resp.status_code}
    except Exception as exc:
        result["llm"] = {"status": "error", "error": str(exc)}

    # --- Redis health ---
    try:
        from app.utils.redis_client import get_sync_redis

        r = get_sync_redis()
        r.ping()
        result["redis"] = {"status": "ok"}
    except Exception as exc:
        result["redis"] = {"status": "error", "error": str(exc)}

    # --- Workspace blocks ---
    try:
        from app.domain.workspace import list_workspace_blocks

        blocks = list_workspace_blocks()
        result["workspace"] = {
            "status": "ok",
            "block_count": len(blocks),
            "latest_block_id": blocks[0].get("id") if blocks else None,
            "latest_updated_at": blocks[0].get("updated_at") if blocks else None,
        }
    except Exception as exc:
        result["workspace"] = {"status": "error", "error": str(exc)}

    # --- Recent agent errors (from DB action log) ---
    try:
        from app.db.session import _get_session_factory

        factory = _get_session_factory()
        async with factory() as db:
            rows = (
                (
                    await db.execute(
                        select(AgentAction)
                        .where(AgentAction.action_type == "error")
                        .order_by(AgentAction.created_at.desc())
                        .limit(5)
                    )
                )
                .scalars()
                .all()
            )
            result["recent_errors"] = [
                {
                    "created_at": str(row.created_at),
                    "error": row.error,
                    "iteration": row.iteration,
                }
                for row in rows
            ]
    except Exception:
        pass

    return result
