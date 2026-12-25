"""Agentic CAD digitization runtime (P2.3+)."""

from app.ai.cad_agent.arbiter import (
    ArbiterThresholds,
    ArbiterVerdict,
    evaluate_agent_outcome,
    evaluate_agent_outcome_async,
)
from app.ai.cad_agent.budget import CadAgentBudget
from app.ai.cad_agent.build_tools import register_build_tools
from app.ai.cad_agent.cancel import (
    clear_cad_agent_cancel,
    is_cad_agent_cancelled,
    request_cad_agent_cancel,
)
from app.ai.cad_agent.context import compact_context, count_images_in_messages
from app.ai.cad_agent.loop import CadAgentRunResult, run_cad_agent_loop
from app.ai.cad_agent.methods import format_methods_index, list_methods, read_method
from app.ai.cad_agent.perception import register_perception_tools, render_coordinate_frame_png
from app.ai.cad_agent.pipeline import CadAgentBuildOutcome, run_cad_agent_pipeline
from app.ai.cad_agent.prompts import (
    build_cad_agent_initial_user_message,
    build_cad_agent_system_prompt,
)
from app.ai.cad_agent.tools import (
    CadToolDef,
    CadToolRegistry,
    ToolEnvelope,
    build_default_core_registry,
    to_wire_tool_name,
)
from app.ai.cad_agent.trace import CadAgentTracer, human_tool_label
from app.ai.cad_agent.verify_tools import (
    register_verify_tools,
    run_verify_envelope,
    run_verify_labels,
    run_verify_mass,
    run_verify_reproject,
)
from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry

__all__ = [
    "ArbiterThresholds",
    "ArbiterVerdict",
    "BuildRecord",
    "CadAgentBudget",
    "CadAgentBuildOutcome",
    "CadAgentRunResult",
    "CadAgentTracer",
    "CadAgentWorkspace",
    "CadToolDef",
    "CadToolRegistry",
    "ToolEnvelope",
    "ViewEntry",
    "build_cad_agent_initial_user_message",
    "build_cad_agent_system_prompt",
    "build_default_core_registry",
    "clear_cad_agent_cancel",
    "compact_context",
    "count_images_in_messages",
    "evaluate_agent_outcome",
    "evaluate_agent_outcome_async",
    "format_methods_index",
    "human_tool_label",
    "is_cad_agent_cancelled",
    "list_methods",
    "read_method",
    "register_build_tools",
    "register_perception_tools",
    "register_verify_tools",
    "render_coordinate_frame_png",
    "request_cad_agent_cancel",
    "run_cad_agent_loop",
    "run_cad_agent_pipeline",
    "run_verify_envelope",
    "run_verify_labels",
    "run_verify_mass",
    "run_verify_reproject",
    "to_wire_tool_name",
]
