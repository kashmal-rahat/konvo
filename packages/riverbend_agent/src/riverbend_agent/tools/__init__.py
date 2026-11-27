"""All 12 typed scheduling tools packaged as ADK FunctionTools."""

from __future__ import annotations

from google.adk.tools.function_tool import FunctionTool

from riverbend_agent.tools._common import AgentToolCode, ToolDependencies
from riverbend_agent.tools.availability import build_availability_tools
from riverbend_agent.tools.catalog import build_catalog_tools
from riverbend_agent.tools.commit import build_commit_tools, execute_pending_action
from riverbend_agent.tools.proposals import build_proposal_tools
from riverbend_agent.tools.verification import build_verification_tools


def build_tools(deps: ToolDependencies) -> list[FunctionTool]:
    """Construct all 12 typed ADK FunctionTools bound to the provided dependencies."""
    funcs = [
        *build_catalog_tools(deps),
        *build_availability_tools(deps),
        *build_verification_tools(deps),
        *build_proposal_tools(deps),
        *build_commit_tools(deps),
    ]
    return [FunctionTool(fn) for fn in funcs]


__all__ = [
    "AgentToolCode",
    "ToolDependencies",
    "build_tools",
    "execute_pending_action",
]
