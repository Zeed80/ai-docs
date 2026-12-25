"""Agentic CAD digitization runtime (P2.3+)."""

from app.ai.cad_agent.arbiter import ArbiterVerdict, evaluate_agent_outcome
from app.ai.cad_agent.budget import CadAgentBudget
from app.ai.cad_agent.cancel import (
    clear_cad_agent_cancel,
    is_cad_agent_cancelled,
    request_cad_agent_cancel,
)
from app.ai.cad_agent.context import compact_context, count_images_in_messages
from app.ai.cad_agent.loop import CadAgentRunResult, run_cad_agent_loop
from app.ai.cad_agent.methods import format_methods_index, list_methods, read_method
from app.ai.cad_agent.perception import register_perception_tools, render_coordinate_frame_png
from app.ai.cad_agent.tools import (
    CadToolDef,
    CadToolRegistry,
    ToolEnvelope,
    build_default_core_registry,
    to_wire_tool_name,
)
from app.ai.cad_agent.trace import CadAgentTracer, human_tool_label
from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry

__all__ = [
    "ArbiterVerdict",
    "BuildRecord",
    "CadAgentBudget",
    "CadAgentRunResult",
    "CadAgentTracer",
    "CadAgentWorkspace",
    "CadToolDef",
    "CadToolRegistry",
    "ToolEnvelope",
    "ViewEntry",
    "build_default_core_registry",
    "clear_cad_agent_cancel",
    "compact_context",
    "count_images_in_messages",
    "evaluate_agent_outcome",
    "format_methods_index",
    "human_tool_label",
    "is_cad_agent_cancelled",
    "list_methods",
    "read_method",
    "register_perception_tools",
    "render_coordinate_frame_png",
    "request_cad_agent_cancel",
    "run_cad_agent_loop",
    "to_wire_tool_name",
]
