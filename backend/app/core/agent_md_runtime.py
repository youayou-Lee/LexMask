"""供料模式脱敏引擎的运行时配置（优先于环境变量 / .env）。

Issue#375 §1：``AGENT_MD_ENGINE=skill|local``，**env + 运行时 API** 双通道，
对齐 ``app/core/ner_runtime.py`` 的既有模式（``data/<name>.json`` 覆盖 env）。

  * 默认 ``skill``——服务端 agent 运行时（账本先行，全可逆）；
  * ``local``——旧 NER 链，**仅运维/对照/救火用，不设用户面切换入口**（§7-1）；
  * 非法值一律回落默认 ``skill`` 并打一条 WARNING（不静默、不猜）。

运行时配置文件：``DATA_DIR/agent_md_engine.json``（super_admin 面写入）。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Literal

from pydantic import BaseModel

logger = logging.getLogger(__name__)

ENGINE_SKILL = "skill"
ENGINE_LOCAL = "local"
VALID_ENGINES = (ENGINE_SKILL, ENGINE_LOCAL)
DEFAULT_ENGINE = ENGINE_SKILL
_CONFIG_NAME = "agent_md_engine.json"


class AgentMdEngineRuntime(BaseModel):
    engine: Literal["skill", "local"] = DEFAULT_ENGINE


def _path() -> str:
    from app.core.config import get_settings
    return os.path.join(get_settings().DATA_DIR, _CONFIG_NAME)


def load_agent_md_runtime() -> AgentMdEngineRuntime | None:
    """读运行时配置；无文件/坏 JSON/形状非法一律 ``None``（回落 env）。"""
    p = _path()
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return AgentMdEngineRuntime(**json.load(f))
    except Exception as e:  # noqa: BLE001 - 配置读取失败不阻断识别链
        logger.warning("读取 %s 失败: %s", _CONFIG_NAME, e)
        return None


def save_agent_md_runtime(cfg: AgentMdEngineRuntime) -> None:
    p = _path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(cfg.model_dump(), f, ensure_ascii=False, indent=2)


def resolve_agent_md_engine() -> str:
    """当前生效引擎：运行时 json > 环境变量/``settings.AGENT_MD_ENGINE`` > 默认 skill。

    非法值（既不在 ``skill|local`` 内）回落默认并告警——运维配错时行为可预期。
    """
    rt = load_agent_md_runtime()
    if rt is not None and rt.engine in VALID_ENGINES:
        return rt.engine

    # env 显式读一遍（settings 是进程启动时的快照，运行时改 env 也要生效）
    raw = str(os.environ.get("AGENT_MD_ENGINE", "") or "").strip().lower()
    if not raw:
        from app.core.config import get_settings
        raw = str(getattr(get_settings(), "AGENT_MD_ENGINE", "") or "").strip().lower()
    if not raw:
        return DEFAULT_ENGINE
    if raw not in VALID_ENGINES:
        logger.warning(
            "AGENT_MD_ENGINE=%r 非法（只允许 %s），回落默认 %s",
            raw, "/".join(VALID_ENGINES), DEFAULT_ENGINE,
        )
        return DEFAULT_ENGINE
    return raw
