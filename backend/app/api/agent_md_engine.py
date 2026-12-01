"""供料模式脱敏引擎（``AGENT_MD_ENGINE``）运行时配置 API。

Issue#375 §1：env + **运行时 API** 双通道，对齐 ``app/api/ner_backend.py`` 模式
（持久化 ``DATA_DIR/agent_md_engine.json``，立即生效无需重启）。

**不设用户面切换入口**（Issue 正文 §7-1）：本路由 super_admin only——
``local`` 仅运维/对照/救火用；普通用户看不到、也调不到。
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, HTTPException

from app.core.agent_md_runtime import (
    DEFAULT_ENGINE,
    VALID_ENGINES,
    AgentMdEngineRuntime,
    load_agent_md_runtime,
    resolve_agent_md_engine,
    save_agent_md_runtime,
)
from app.core.config import get_settings

router = APIRouter(prefix="/agent-md-engine", tags=["供料脱敏引擎"])
logger = logging.getLogger(__name__)


def _config_path() -> str:
    return os.path.join(get_settings().DATA_DIR, "agent_md_engine.json")


@router.get("", response_model=AgentMdEngineRuntime)
async def get_agent_md_engine():
    """当前生效引擎（无运行时 json 时返回 env/默认值）。"""
    return AgentMdEngineRuntime(engine=resolve_agent_md_engine())


@router.put("", response_model=AgentMdEngineRuntime)
async def put_agent_md_engine(body: AgentMdEngineRuntime):
    """保存引擎选择（立即生效，无需重启）。"""
    if body.engine not in VALID_ENGINES:
        raise HTTPException(status_code=422, detail=f"engine 只允许 {'/'.join(VALID_ENGINES)}")
    save_agent_md_runtime(body)
    logger.info("agent_md_engine 运行时配置已更新: %s", body.engine)
    return body


@router.delete("")
async def delete_agent_md_engine():
    """清除运行时覆盖，恢复 env / 默认值。"""
    path = _config_path()
    if os.path.exists(path):
        os.remove(path)
    return {
        "ok": True,
        "engine": resolve_agent_md_engine(),
        "default": DEFAULT_ENGINE,
        "message": "已清除运行时覆盖，使用环境变量 / 默认值",
    }


@router.get("/effective")
async def get_effective_engine():
    """生效值 + 来源（``runtime``/``env``/``default``），供运维排障。"""
    has_runtime = load_agent_md_runtime() is not None
    engine = resolve_agent_md_engine()
    source = "runtime" if has_runtime else ("env" if os.environ.get("AGENT_MD_ENGINE") else "default")
    return {"engine": engine, "source": source, "valid": list(VALID_ENGINES)}
