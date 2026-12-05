"""问答 Agent 模块：工具白名单、Schema 校验、两轮编排与独立配额。

入口见 `schema.TOOL_SCHEMAS`、`tools.dispatch` 与 `orchestrator.run`。
本包与离线检索评测路径隔离：`src/eval`、`src/cli/eval`、`scripts/ci_check` 均不依赖它。
"""

from __future__ import annotations

from src.agent.orchestrator import AgentError, run
from src.agent.quota import AgentSettings, Quota, QuotaExceeded
from src.agent.schema import MAX_TOOL_CHARS, TOOL_NAMES, TOOL_SCHEMAS, ToolArgError, validate_args
from src.agent.tools import ToolError, dispatch

__all__ = [
    "MAX_TOOL_CHARS",
    "TOOL_NAMES",
    "TOOL_SCHEMAS",
    "AgentError",
    "AgentSettings",
    "Quota",
    "QuotaExceeded",
    "ToolArgError",
    "ToolError",
    "dispatch",
    "run",
    "validate_args",
]
