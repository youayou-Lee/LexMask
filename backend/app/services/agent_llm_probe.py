"""LLM 连通测试（Issue#419）：Anthropic 协议 1-token 最小补全探测。

dsh 0.2.1-rc.2 的协议边界 = Anthropic 兼容端点；本探测与生产同协议：
``POST {base_url}/v1/messages``，``x-api-key`` + ``anthropic-version`` 头，
``max_tokens=1``。返回机读码 + 人话（401=key 无效 / 404=模型不存在 /
超时 / 网络），供管理面板「测试连通」按钮直接呈现。

安全：key 只进请求头，不进任何返回值 / 日志 / 异常消息；供应商错误消息
截断 + PII 探针清洗后才出门（复用 events.sanitize_text）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass

import httpx

from app.services.agent_runtime.events import sanitize_text

_TIMEOUT_SEC = 10.0
_ANTHROPIC_VERSION = "2023-06-01"


@dataclass
class ProbeResult:
    ok: bool
    latency_ms: int
    model_echo: str | None = None
    error_code: str | None = None
    message: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "latency_ms": self.latency_ms,
            "model_echo": self.model_echo,
            "error_code": self.error_code,
            "message": self.message,
        }


def _error(code: str, message: str, latency_ms: int) -> ProbeResult:
    return ProbeResult(ok=False, latency_ms=latency_ms, error_code=code, message=message)


async def probe_anthropic(*, base_url: str, api_key: str, model: str, timeout_sec: float = _TIMEOUT_SEC) -> ProbeResult:
    """对草稿值（面板「测试连通」）或存盘 profile 发一次 1-token 补全。"""
    url = base_url.rstrip("/") + "/v1/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": _ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    payload = {
        "model": model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout_sec) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException:
        return _error("TIMEOUT", f"连通超时（{int(timeout_sec)}s）——端点无响应", 0)
    except httpx.HTTPError as exc:
        # 网络层失败；异常消息可能带 URL（无 key），仍过一遍清洗
        return _error("NETWORK_ERROR", f"网络错误：{sanitize_text(str(exc), limit=120)}", 0)

    latency_ms = int((time.perf_counter() - started) * 1000)
    if resp.status_code == 200:
        try:
            echo = str(resp.json().get("model") or "") or None
        except ValueError:
            echo = None
        return ProbeResult(ok=True, latency_ms=latency_ms, model_echo=echo, message="连通正常")
    if resp.status_code == 401:
        return _error("KEY_INVALID", "key 无效或无权限（HTTP 401）", latency_ms)
    if resp.status_code == 403:
        # ①.5 分歧⑨（D5 实证 2026-12-05）：qianfan 对不支持的模型回 **403**（非 404），
        # 响应体含 token_plan_person_model_not_supported / "does not support … model"；
        # 须按响应体分流，否则「错模型名」被误报成「key 无效」。
        try:
            body = resp.text.lower()
        except Exception:  # noqa: BLE001 - 读不出 body 按权限问题处理
            body = ""
        model_markers = (
            "model_not_supported",
            "model_not_found",
            "does not support",
            "not support",
            "does not exist",
            "unknown model",
        )
        if any(m in body for m in model_markers):
            return _error("MODEL_NOT_FOUND", "模型不存在或该端点不支持此模型（HTTP 403）", latency_ms)
        return _error("KEY_INVALID", "key 无效或无权限（HTTP 403）", latency_ms)
    if resp.status_code == 404:
        return _error("MODEL_NOT_FOUND", "模型不存在或端点路径不对（HTTP 404）", latency_ms)
    if resp.status_code == 429:
        return _error("RATE_LIMITED", "供应商限流（HTTP 429）", latency_ms)
    if resp.status_code >= 500:
        return _error("PROVIDER_ERROR", f"供应商服务端错误（HTTP {resp.status_code}）", latency_ms)
    # 400 等：协议/参数被拒——尽量透出供应商的人话（截断+清洗，不含 key）
    # 门⑥ M-2：error 可能是字符串而非 dict（各家网关形状不一），判型防 AttributeError→500
    provider_msg = ""
    try:
        err = resp.json().get("error")
        provider_msg = str(err.get("message") or err) if isinstance(err, dict) else str(err or "")
    except ValueError:
        provider_msg = ""
    detail = sanitize_text(provider_msg, limit=160) if provider_msg else f"HTTP {resp.status_code}"
    return _error("BAD_REQUEST", f"请求被端点拒绝：{detail}", latency_ms)
