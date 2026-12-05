"""供料引擎 LLM API 运行时配置管理面（Issue#419）——super_admin only。

多 profile CRUD + 设默认 + 连通测试 + 一键回落 env。对齐
``app/api/agent_md_engine.py`` 模式：持久化 ``DATA_DIR/agent_md_llm.json``，
保存即时生效（调度器逐 run 注入，免重启）。

安全红线（不变）：
  * ``api_key`` write-only——明文只在服务端落盘文件里；GET/列表/测试结果/
    审计/日志只回 ``****尾4``；
  * 非 super_admin 一律 403（路由级 ``require_super_admin``，main.py 注册）；
  * 连通测试不落 key 进任何日志。
"""
from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.agent_llm_runtime import (
    AgentLlmConfig,
    AgentLlmProfile,
    _utc_now_iso,
    load_llm_runtime,
    new_profile_id,
    public_profile,
    resolve_effective,
    save_llm_runtime,
)
from app.core.audit import audit_log
from app.core.auth import require_super_admin

router = APIRouter(prefix="/agent-md-llm", tags=["供料引擎LLM配置"])
logger = logging.getLogger(__name__)


class ProfileIn(BaseModel):
    """创建/更新入参。``api_key`` 缺省（None）= 保留原值（仅更新语义）。

    形状校验走端点内手动 422（对齐 agent_md_engine.py 惯例）——共享
    ``validation_exception_handler`` 序列化不了 pydantic v2 ``value_error`` 的
    ``ctx.error``，仓内此前也无 field_validator 先例。
    """

    name: str
    base_url: str
    api_key: str | None = None
    model: str = ""
    max_tokens: int | None = None
    reasoning_effort: Literal["default", "off"] | None = None


class DraftTestIn(BaseModel):
    """草稿连通测试：前端把未保存的值整包发来（含用户输入的 key）。"""

    base_url: str
    api_key: str
    model: str = ""


class ProfileTestOverrideIn(BaseModel):
    """门⑥ I-2：档级测试的草稿覆盖——key 永远用存盘值，端点/模型可用
    编辑中尚未保存的草稿值（否则「改完端点先测试」测的是旧端点，误导保存）。"""

    base_url: str | None = None
    model: str | None = None


def _require_base_url(v: str) -> str:
    v = (v or "").strip().rstrip("/")
    if not v.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="base_url 必须是 http(s) 端点")
    return v


def _validated_profile_body(body: ProfileIn, *, creating: bool) -> dict:
    """手动形状校验（422 人话）；返回归一化字段。"""
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="名称不能为空")
    base_url = _require_base_url(body.base_url)
    api_key = None
    if body.api_key is not None:
        api_key = body.api_key.strip()
        if not api_key:
            raise HTTPException(status_code=422, detail="api_key 不能为空（留空请省略字段=保留原值）")
        # A6（①.5）：换行/控制字符进 env 会让子进程环境注入破碎，必须在入口挡住
        if any(ord(ch) < 32 for ch in api_key):
            raise HTTPException(status_code=422, detail="api_key 含非法控制字符")
    if creating and not api_key:
        raise HTTPException(status_code=422, detail="新建 profile 必须提供 api_key")
    if body.max_tokens is not None and body.max_tokens <= 0:
        raise HTTPException(status_code=422, detail="max_tokens 必须是正整数")
    return {
        "name": name,
        "base_url": base_url,
        "api_key": api_key,
        # 纯空白 = 用 patch 现役值（Issue A 口径：模型名可选）
        "model": (body.model or "").strip(),
        "max_tokens": body.max_tokens,
        "reasoning_effort": body.reasoning_effort,
    }


def _load_or_empty() -> AgentLlmConfig:
    return load_llm_runtime() or AgentLlmConfig()


def _find(cfg: AgentLlmConfig, pid: str) -> AgentLlmProfile:
    for p in cfg.profiles:
        if p.id == pid:
            return p
    raise HTTPException(status_code=404, detail="profile 不存在")


@router.get("")
async def list_profiles(subject: str = Depends(require_super_admin)):
    """profile 列表（key 掩码）+ 默认指向。"""
    cfg = _load_or_empty()
    return {
        "profiles": [public_profile(p) for p in cfg.profiles],
        "default_profile_id": cfg.default_profile_id,
        "updated_at": cfg.updated_at,
    }


@router.post("/profiles", status_code=201)
async def create_profile(body: ProfileIn, subject: str = Depends(require_super_admin)):
    v = _validated_profile_body(body, creating=True)
    cfg = _load_or_empty()
    profile = AgentLlmProfile(
        id=new_profile_id(),
        **v,
        updated_at=_utc_now_iso(),
    )
    cfg.profiles.append(profile)
    save_llm_runtime(cfg)
    audit_log("create", "agent_md_llm", profile.id, user=subject, detail={
        "name": profile.name,
        "model": profile.model or None,
        "max_tokens": profile.max_tokens,
        "reasoning_effort": profile.reasoning_effort,
        "fields": ["api_key"],
    })
    return public_profile(profile)


@router.put("/profiles/{pid}")
async def update_profile(pid: str, body: ProfileIn, subject: str = Depends(require_super_admin)):
    cfg = _load_or_empty()
    profile = _find(cfg, pid)
    v = _validated_profile_body(body, creating=False)
    changed_key = v["api_key"] is not None
    profile.name = v["name"]
    profile.base_url = v["base_url"]
    if changed_key:
        profile.api_key = v["api_key"]
    profile.model = v["model"]
    profile.max_tokens = v["max_tokens"]
    profile.reasoning_effort = v["reasoning_effort"]
    profile.updated_at = _utc_now_iso()
    save_llm_runtime(cfg)
    audit_log("update", "agent_md_llm", pid, user=subject, detail={
        "name": profile.name,
        "model": profile.model or None,
        "max_tokens": profile.max_tokens,
        "reasoning_effort": profile.reasoning_effort,
        # 只记「改了哪些字段名」，永不记值
        "fields": ["name", "base_url", "model", "max_tokens", "reasoning_effort"] + (["api_key"] if changed_key else []),
    })
    return public_profile(profile)


@router.delete("/profiles/{pid}")
async def delete_profile(pid: str, subject: str = Depends(require_super_admin)):
    cfg = _load_or_empty()
    profile = _find(cfg, pid)
    was_default = cfg.default_profile_id == pid
    cfg.profiles = [p for p in cfg.profiles if p.id != pid]
    if was_default:
        # 删默认 = 显式回落 env 现状（不猜下一个默认——fail-closed 不静默）
        cfg.default_profile_id = None
    save_llm_runtime(cfg)
    audit_log("delete", "agent_md_llm", pid, user=subject, detail={
        "name": profile.name, "was_default": was_default,
    })
    return {
        "ok": True,
        "fell_back_to_env": was_default,
        "message": (
            "已删除默认 profile，生效配置回落到部署环境变量（env + vendored patch 现状）"
            if was_default else "已删除 profile"
        ),
    }


@router.put("/profiles/{pid}/default")
async def set_default_profile(pid: str, subject: str = Depends(require_super_admin)):
    cfg = _load_or_empty()
    profile = _find(cfg, pid)
    if not profile.complete_for_activation():
        raise HTTPException(status_code=422, detail="该 profile 缺少 api_key 或 base_url，不能设为默认生效配置")
    cfg.default_profile_id = pid
    save_llm_runtime(cfg)
    audit_log("set_default", "agent_md_llm", pid, user=subject, detail={"name": profile.name})
    return {"ok": True, "default_profile_id": pid, "message": "已设为默认，下一供料任务按此配置跑（免重启）"}


@router.post("/test")
async def test_draft(body: DraftTestIn, subject: str = Depends(require_super_admin)):
    """测未保存草稿值（key 由前端本次输入，不落盘、不落日志）。"""
    from app.services.agent_llm_probe import probe_anthropic

    base_url = _require_base_url(body.base_url)
    api_key = (body.api_key or "").strip()
    if not api_key:
        raise HTTPException(status_code=422, detail="api_key 不能为空")
    result = await probe_anthropic(base_url=base_url, api_key=api_key, model=(body.model or "").strip())
    return result.to_dict()


@router.post("/profiles/{pid}/test")
async def test_profile(
    pid: str,
    body: ProfileTestOverrideIn | None = None,
    subject: str = Depends(require_super_admin),
):
    """测存盘 profile——服务端自己取 key，前端从不回传。

    门⑥ I-2：``body`` 可带编辑中的草稿 base_url/model（覆盖存盘值参与测试，
    key 仍用存盘值），「改完端点先测试」测的才是新端点。
    """
    from app.services.agent_llm_probe import probe_anthropic

    cfg = _load_or_empty()
    profile = _find(cfg, pid)
    if not profile.complete_for_activation():
        raise HTTPException(status_code=422, detail="该 profile 缺少 api_key 或 base_url，无法测试")
    base_url = profile.base_url
    model = profile.model.strip()
    if body is not None:
        if body.base_url is not None:
            base_url = _require_base_url(body.base_url)
        if body.model is not None:
            model = body.model.strip()
    result = await probe_anthropic(
        base_url=base_url, api_key=profile.api_key, model=model,
    )
    # 最近测试结果随 profile 持久化（结果形状永无 key）
    profile.last_test = {**result.to_dict(), "tested_at": _utc_now_iso()}
    save_llm_runtime(cfg)
    return result.to_dict()


@router.delete("")
async def clear_runtime(subject: str = Depends(require_super_admin)):
    """清除全部运行时配置（删文件）→ 回落 env + vendored patch 现状。"""
    import os

    from app.core.config import get_settings

    path = os.path.join(get_settings().DATA_DIR, "agent_md_llm.json")
    existed = os.path.exists(path)
    if existed:
        os.remove(path)
        audit_log("clear", "agent_md_llm", "", user=subject, detail={})
    return {
        "ok": True,
        "source": "env",
        "message": "已清除全部运行时配置，生效配置回落到部署环境变量" if existed else "本就没有运行时配置",
    }


@router.get("/effective")
async def effective(subject: str = Depends(require_super_admin)):
    """生效值 + 来源（runtime/env），供面板显示「当前生效值与来源」。"""
    return resolve_effective()
