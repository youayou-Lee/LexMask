"""Issue#375 §1 agent 运行时（调度器 + 过程事件契约 + 用户面 run_events）。

模块：
  * :mod:`app.services.agent_runtime.events`   过程事件契约（stage 枚举/白名单/零原文探针）
                                               + ``RunEventStore`` 用户面存储
  * :mod:`app.services.agent_runtime.scheduler` ``AgentRuntime`` 调度器（submit/get_result/wait）

设计口径（Issue 正文 v3）：
  * **过程 ≠ 判定**——事件白名单只有 stage/页数/计数/轮次/耗时/机读码，判定面字段
    （quote/note/location/存疑图/stdout/prompt）没有通道，误传即整事件拒写；
  * run_events 用户面存储与 ``page_event_log`` 诊断面**解耦**（两套目录、两套 schema）；
  * 失败一律显式 fail-closed，**不回落 local**（§4/§7-1）；
  * 接口按未来独立服务形状设计（submit → task_id；get_result → 快照），MVP 是进程内实现。

本 ``__init__`` 不 import 子模块的重依赖（scheduler 需 subprocess 环境），按需导入。
"""
from __future__ import annotations

from app.services.agent_runtime.events import (  # noqa: F401 - 再导出，调用方一处导入
    EVENT_SCHEMAS,
    STAGES,
    RunEventStore,
    probe_hits,
    sanitize_text,
    stats,
    validate_event,
)
from app.services.agent_runtime.scheduler import (  # noqa: F401
    AgentNotConfiguredError,
    AgentRuntime,
    AgentRuntimeError,
    UnknownTaskError,
)

__all__ = [
    "EVENT_SCHEMAS",
    "STAGES",
    "RunEventStore",
    "probe_hits",
    "sanitize_text",
    "stats",
    "validate_event",
    "AgentNotConfiguredError",
    "AgentRuntime",
    "AgentRuntimeError",
    "UnknownTaskError",
]
