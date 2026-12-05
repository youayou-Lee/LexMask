"""供料引擎 LLM API 运行时配置（Issue#419）——多 profile 管理 + 逐 run 生效。

对齐 ``app/core/agent_md_runtime.py`` 的既有模式（``DATA_DIR/<name>.json`` 覆盖 env）：

  * 存储 ``DATA_DIR/agent_md_llm.json``：``{profiles, default_profile_id, updated_at}``；
  * **无此文件 = 全 env/patch 现状**（零迁移，删文件即回落）；
  * key 明文只落本文件（0600，与 auth.json 同级敏感面）；任何 API 响应/
    日志/审计只回 ``****尾4``；
  * 活跃 profile（= default_profile_id 指向且完整）由调度器**逐 run 注入**：
    ``DEEPSEEK_API_KEY/BASE_URL`` 覆盖 env；模型名 / maxTokens / reasoningEffort
    经生成的 patch（run 目录内 ``agent_md_llm.patch.yml``）换路，vendored
    原件（``agent-profile-patch.yml``）不动。
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel

logger = logging.getLogger(__name__)

# vendored patch 现役值（Issue#375/#395 钉定）；仅作「未覆盖时」的展示与
# 生成 patch 的回填基线，本模块从不改写 vendored 文件本身。
PATCH_BASENAME = "agent-profile-patch.yml"
PATCH_DEFAULT_MODEL = "deepseek-v4.1-flash"
PATCH_DEFAULT_MAX_TOKENS = 65536
RUNTIME_PATCH_NAME = "agent_md_llm.patch.yml"
EFFECTIVE_SUMMARY_NAME = "agent_md_llm_effective.json"
_CONFIG_NAME = "agent_md_llm.json"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class AgentLlmProfile(BaseModel):
    """一套 LLM 连接配置。``api_key`` 是唯一敏感字段：write-only。"""

    id: str = ""
    name: str
    base_url: str
    api_key: str = ""
    # 空 / None = 用 vendored patch 现役值（模型 deepseek-v4.1-flash / 65536 / 默认档）
    model: str = ""
    max_tokens: int | None = None
    reasoning_effort: Literal["default", "off"] | None = None
    # 最近一次连通测试结果（{ok, latency_ms, error_code?, model_echo?, tested_at}）——永无 key
    last_test: dict | None = None
    updated_at: str = ""

    def has_patch_overrides(self) -> bool:
        """模型 / maxTokens / reasoningEffort 任一显式覆盖 → 需要生成 patch 换路。"""
        return bool(self.model.strip()) or self.max_tokens is not None or self.reasoning_effort == "off"

    def complete_for_activation(self) -> bool:
        """可被设为默认（生效）的完整性：端点 + key 缺一不可——半套配置生效
        = 用空 key 覆盖 env 的 fail-open，禁止。"""
        return bool(self.base_url.strip()) and bool(self.api_key.strip())


class AgentLlmConfig(BaseModel):
    profiles: list[AgentLlmProfile] = []
    default_profile_id: str | None = None
    updated_at: str = ""


def _path() -> str:
    from app.core.config import get_settings

    return os.path.join(get_settings().DATA_DIR, _CONFIG_NAME)


def new_profile_id() -> str:
    return uuid.uuid4().hex[:12]


def load_llm_runtime() -> AgentLlmConfig | None:
    """读运行时配置；无文件/坏 JSON/形状非法一律 ``None``（回落 env 现状）。"""
    p = _path()
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return AgentLlmConfig(**json.load(f))
    except Exception as e:  # noqa: BLE001 - 配置读取失败不阻断识别链
        logger.warning("读取 %s 失败: %s", _CONFIG_NAME, e)
        return None


def save_llm_runtime(cfg: AgentLlmConfig) -> None:
    """落盘（0600：文件含 key 明文，与 auth.json 同级敏感面）。

    B12（①.5）：临时文件 + ``os.replace`` 原子写——并发管理操作（两个
    super_admin 同时改配置）下读者永远看到完整 JSON，不会读到半截文件。
    """
    import stat
    import threading

    p = _path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cfg.updated_at = _utc_now_iso()
    # tmp 名带线程 id：同进程并发 save 不互踩（门⑥ 险些漏掉的真并发 bug）
    tmp = f"{p}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg.model_dump(), f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, p)


def resolve_active_profile() -> AgentLlmProfile | None:
    """当前生效 profile = default_profile_id 指向且完整的那套；否则 ``None``
    （回落 env 现状）。默认指向不存在的 profile = 不猜，告警 + None。"""
    cfg = load_llm_runtime()
    if cfg is None or not cfg.default_profile_id:
        return None
    for p in cfg.profiles:
        if p.id == cfg.default_profile_id:
            if not p.complete_for_activation():
                logger.warning(
                    "默认 LLM profile %s 不完整（缺 key/端点），回落 env 现状", p.id,
                )
                return None
            return p
    logger.warning("default_profile_id=%s 不存在于 profiles，回落 env 现状", cfg.default_profile_id)
    return None


def mask_key(key: str) -> str:
    """write-only 回显：``****尾4``；长度 ≤4 一律全星（不泄露长度节）。"""
    key = key or ""
    if not key:
        return ""
    if len(key) <= 4:
        return "*" * len(key)
    return "****" + key[-4:]


def render_patch(profile: AgentLlmProfile) -> str | None:
    """按 profile 渲染本次 run 的 patch 文本（YAML，dsh ``--patch`` 同形）。

    无任何覆盖 → ``None``（不换路，vendored 原件照用——现状逐字节兼容）。
    生成文本**永不含 api_key**；视觉能力声明（inputModalities，Issue#401）
    对覆盖后的模型同样保留，否则看图链路整体失效。
    """
    if not profile.has_patch_overrides():
        return None
    model = profile.model.strip() or PATCH_DEFAULT_MODEL
    max_tokens = profile.max_tokens or PATCH_DEFAULT_MAX_TOKENS
    lines = [
        "# Issue#419 运行时生成——由活跃 LLM profile 渲染，落 run 目录（不含 key 明文）。",
        "# vendored 原件（agent-profile-patch.yml）不动；本文件是本次 run 的生效 patch。",
        "- id: agent-default-model",
        "  config:",
        "    provider: deepseek-official",
        f"    model: {model}",
    ]
    if profile.reasoning_effort == "off":
        lines.append('    reasoningEffort: "off"')
    lines += [
        "- id: llm-deepseek",
        "  config:",
        f"    maxTokens: {max_tokens}",
        "    models:",
        f"      - id: {model}",
        # 门⑥ M-4 注记：catalog name 用模型 id（展示名缺失时的退化，dsh 仅展示用）；
        # vendored 原件含第二个 llm-deepseek 同 id 块（dsh 按「同 id 后块覆盖」合并），
        # 生成 patch 单块直书终值，语义等价；两处偏差已确认，改动前须对照 dsh 合并语义。
        f"        name: {model}",
        "        contextWindow: 1000000",
        f"        maxTokens: {max_tokens}",
        '        inputModalities: ["text", "image"]',
        '        systemPromptUpdate: "in-history"',
        '        toolUpdate: "addition-only"',
    ]
    return "\n".join(lines) + "\n"


def effective_summary(profile: AgentLlmProfile, *, patch: bool) -> dict:
    """本次 run 的生效配置摘要（落 run 目录作 job 级证据）——**永无 key**。"""
    return {
        "profile_id": profile.id,
        "name": profile.name,
        "base_url": profile.base_url,
        "model": profile.model.strip() or PATCH_DEFAULT_MODEL,
        "model_source": "profile" if profile.model.strip() else "patch_default",
        "max_tokens": profile.max_tokens or PATCH_DEFAULT_MAX_TOKENS,
        "max_tokens_source": "profile" if profile.max_tokens else "patch_default",
        "reasoning_effort": profile.reasoning_effort or "default",
        "patch": RUNTIME_PATCH_NAME if patch else None,
        "applied_at": _utc_now_iso(),
    }


def resolve_effective() -> dict:
    """生效值 + 来源快照（API /effective 用）：runtime = 活跃 profile；env = 现状。"""
    profile = resolve_active_profile()
    patch_defaults = {"model": PATCH_DEFAULT_MODEL, "max_tokens": PATCH_DEFAULT_MAX_TOKENS}
    if profile is None:
        return {
            "source": "env",
            "profile": None,
            "base_url": os.environ.get("DEEPSEEK_BASE_URL", ""),
            "model": PATCH_DEFAULT_MODEL,
            "model_source": "patch_default",
            "max_tokens": PATCH_DEFAULT_MAX_TOKENS,
            "max_tokens_source": "patch_default",
            "reasoning_effort": "default",
            "patch_defaults": patch_defaults,
        }
    return {
        "source": "runtime",
        "profile": public_profile(profile),
        "base_url": profile.base_url,
        "model": profile.model.strip() or PATCH_DEFAULT_MODEL,
        "model_source": "profile" if profile.model.strip() else "patch_default",
        "max_tokens": profile.max_tokens or PATCH_DEFAULT_MAX_TOKENS,
        "max_tokens_source": "profile" if profile.max_tokens else "patch_default",
        "reasoning_effort": profile.reasoning_effort or "default",
        "patch_defaults": patch_defaults,
    }


def public_profile(p: AgentLlmProfile) -> dict:
    """API 外发形状：剥掉 ``api_key``，只回掩码 + has_key。"""
    d = p.model_dump(exclude={"api_key"})
    d["api_key_masked"] = mask_key(p.api_key)
    d["has_key"] = bool(p.api_key.strip())
    return d
