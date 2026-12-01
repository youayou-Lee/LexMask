"""Issue#375 §1/§2 skill 引擎执行段（``_run_agent_md`` 的 flag=skill 分支实现）。

五步中的 ①③④（②由 agent 进程跑，见 :mod:`app.services.agent_runtime.scheduler`）：

    ① 解析    redact_skill.parse.parse_file       → run 目录（原文.md + middle.json）
    ② 判读    AgentRuntime.submit/wait            → ledger.json（agent 进程产物）
    ③ 自检    redact_skill.ledger.apply_ledger    → 三件套 + apply-report.json（fail-closed 12 项）
    ④ 草稿    {structured_md, mapping(账本派生), ledger, run_summary, segs: []}

口径（Issue 正文 v3）：
  * **模型不直接改文**——判定在账本，改文是确定性程序（#248 地基）；
  * 失败一律显式上抛（``AgentRuntimeError`` / ``LedgerError`` / ``ParseError``），
    **不回落 local**（§4/§7-1）；调用方把 item 标 FAILED 并给人话错误；
  * 过程事件走 ``RunEventStore``（用户面），零原文（§6.1 白名单）；
  * 草稿 ``segs`` 空数组——下游 ``load_draft``/审阅/commit 契约不变（§1「零改动」收窄面）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.agent_runtime.events import RunEventStore
from app.services.agent_runtime.scheduler import AgentRuntime, AgentRuntimeError

logger = logging.getLogger(__name__)

ENGINE = "skill"
# 超时随页数伸缩（§1）：base + 每页增量。固定超时在大卷制造伪失败。
_TIMEOUT_BASE_SEC = 1800.0
_TIMEOUT_PER_PAGE_SEC = 120.0


def run_root() -> Path:
    """run 目录根：``AGENT_MD_RUN_DIR`` > ``DATA_DIR/agent_runs``。"""
    configured = str(getattr(settings, "AGENT_MD_RUN_DIR", "") or "").strip()
    if configured:
        return Path(configured)
    return Path(str(settings.DATA_DIR)) / "agent_runs"


def resolve_timeout(pages: int) -> float:
    base = float(getattr(settings, "AGENT_MD_AGENT_TIMEOUT", 0.0) or 0.0)
    if base > 0:
        return base + _TIMEOUT_PER_PAGE_SEC * max(0, int(pages or 0))
    return _TIMEOUT_BASE_SEC + _TIMEOUT_PER_PAGE_SEC * max(0, int(pages or 0))


def ledger_to_mapping(ledger: dict[str, Any]) -> list[dict[str, Any]]:
    """账本 → 映射表条目（审阅面数据契约 ``{id, original_text, entity_type, replacement, excluded}``）。

    ``action=keep`` → ``excluded=True``（保留原文）；``mask``/``pseudonym`` → 替换值。
    额外带 ``action``/``page``/``note`` 供审阅增强（§3「为什么没打」可见性），
    既有 ``MappingItem`` 反序列化只读五键，多余键不影响下游。
    """
    out: list[dict[str, Any]] = []
    for e in ledger.get("entries") or []:
        if not isinstance(e, dict):
            continue
        action = str(e.get("action") or "")
        out.append({
            "id": str(e.get("id") or ""),
            "original_text": str(e.get("quote") or ""),
            "entity_type": str(e.get("type") or ""),
            "replacement": "" if action == "keep" else str(e.get("replacement") or ""),
            "excluded": action == "keep",
            "action": action,
            "page": e.get("page"),
            "note": str(e.get("note") or ""),
        })
    return out


async def run_skill_engine(
    file_info: dict[str, Any],
    *,
    job_id: str,
    item_id: str,
    on_progress: Callable[[str, int, int, str], None] | None = None,
    runtime: AgentRuntime | None = None,
    events: RunEventStore | None = None,
    parse_fn: Callable[..., dict] | None = None,
) -> dict[str, Any]:
    """跑完整 skill 引擎，返回草稿 dict（调用方写 file_store）。

    ``on_progress(stage, done, total, code)`` 为进度回调（stage ∈ STAGES，code 为机读码）。
    ``runtime``/``events``/``parse_fn`` 可注入（测试用假 agent / 假解析）。
    """
    from app.services.redact_skill.ledger import apply_ledger
    from app.services.redact_skill.parse import parse_file

    started = time.perf_counter()
    parse_fn = parse_fn or parse_file
    events = events or RunEventStore()
    runtime = runtime or AgentRuntime(events=events)

    src = Path(str(file_info.get("file_path") or ""))
    if not src.is_file():
        raise FileNotFoundError(f"file not found: {src}")
    run_dir = run_root() / _safe(job_id) / _safe(item_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    event_key = _task_id(job_id, item_id)

    def _emit(stage: str, done: int, total: int, code: str) -> None:
        if on_progress is not None:
            on_progress(stage, done, total, code)

    # ① 解析（阻塞 IO → 线程）
    events.append(event_key, "run_started", stage="parse")
    _emit("parse", 0, 1, "agent_md_parse_running")
    parse_ms = 0
    t0 = time.perf_counter()
    summary = await asyncio.to_thread(
        parse_fn, src, run_dir=run_dir,
        base_url=str(getattr(settings, "MINERU_API_BASE_URL", "") or "") or None,
    )
    parse_ms = int((time.perf_counter() - t0) * 1000)
    pages = int(summary.get("pages") or 0) or _count_pages(summary)
    if not pages:
        pages = count_middle_pages(run_dir / "middle.json")
    events.append(event_key, "stage_done", stage="parse", pages=pages, ms=parse_ms)
    _emit("parse", 1, 1, "agent_md_parse_done")

    # ② 判读（agent 进程；未配置 → AgentNotConfiguredError，fail-closed）
    ledger_path = run_dir / "ledger.json"
    spec = {
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        "ledger_path": str(ledger_path),
        "spec_version": str(summary.get("spec_version") or "1.0"),
        "pages": pages,
        "timeout_sec": resolve_timeout(pages),
        "event_key": event_key,
    }
    try:
        task_id = runtime.submit(run_dir, spec)
    except AgentRuntimeError as exc:
        # 未配置/无法起进程：用户面事件流也要留一条显式失败（§4 三段式卡要读它）
        events.append(event_key, "run_failed", stage="ledger", code=exc.code)
        raise
    _emit("ledger", 0, 1, "agent_md_ledger_running")
    result = await asyncio.to_thread(runtime.wait, task_id, resolve_timeout(pages) + 60.0)
    if result["status"] != "succeeded":
        err = result.get("error") or {}
        # 机读码原样上抛（§4 失败三段式要用它给人话），message 已过 PII 探针
        raise AgentRuntimeError(
            f"agent_runtime_failed: {err.get('code') or 'UNKNOWN'} {err.get('message') or ''}".strip(),
            code=str(err.get("code") or "AGENT_RUNTIME_ERROR"),
        )
    ledger = result["ledger"] or {}
    agent_ms = _agent_ms(result)
    _emit("ledger", 1, 1, "agent_md_ledger_done")

    # ③ 自检（确定性改文，fail-closed 12 项）
    _emit("apply", 0, 1, "agent_md_apply_running")
    t0 = time.perf_counter()
    report = await asyncio.to_thread(apply_ledger, run_dir / "原文.md", ledger_path, run_dir)
    apply_ms = int((time.perf_counter() - t0) * 1000)
    entries = int(report.get("entries_total") or 0)
    replacements = sum(int(a.get("occurrences") or 0) for a in report.get("replacements") or [])
    events.append(event_key, "stage_done", stage="apply",
                  entries=entries, replacements=replacements, round=1, ms=apply_ms)
    _emit("apply", 1, 1, "agent_md_apply_done")

    total_ms = int((time.perf_counter() - started) * 1000)
    structured_md = (run_dir / "原文.md").read_text(encoding="utf-8")
    return {
        "carrier": "mineru",
        "created_at": _now_iso(),
        "structured_md": structured_md,
        "segs": [],
        "entities": [],
        "mapping": ledger_to_mapping(ledger),
        "ledger": {
            "ledger_version": ledger.get("ledger_version"),
            "spec_version": ledger.get("spec_version"),
            "source_file": ledger.get("source_file"),
            "entries": ledger.get("entries") or [],
        },
        "run_summary": {
            "engine": ENGINE,
            "spec_version": ledger.get("spec_version") or spec["spec_version"],
            "task_id": task_id,
            "event_key": event_key,
            "run_dir": str(run_dir),
            "pages": pages,
            "entries": entries,
            "replacements": replacements,
            "keep_entries": int(report.get("keep_entries") or 0),
            "rounds": 1,
            "parse_ms": parse_ms,
            "agent_ms": agent_ms,
            "apply_ms": apply_ms,
            "total_ms": total_ms,
            "warnings": report.get("warnings") or [],
            "outputs": report.get("outputs") or {},
        },
    }


def _agent_ms(result: dict[str, Any]) -> int:
    """判读段耗时：取 agent 运行时最后一条 stage 事件的 ``ms``（无事件=0）。"""
    for event in reversed(result.get("events") or []):
        if event.get("stage") == "ledger" and isinstance(event.get("ms"), int):
            return int(event["ms"])
    return 0


def _task_id(job_id: str, item_id: str) -> str:
    """用户面事件的任务句柄（与 run 目录同坐标系，便于详情页按 job/item 取事件）。"""
    return f"{_safe(job_id)}-{_safe(item_id)}"


def _safe(value: str) -> str:
    from app.services.agent_runtime.events import safe_component
    return safe_component(value)


def _count_pages(summary: dict[str, Any]) -> int:
    for key in ("pages", "page_count"):
        v = summary.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return 0


def count_middle_pages(middle_path: Path) -> int:
    """middle.json → 页数（1-based 最大页号）；形状不可识别/不可读 = 0（不阻断）。

    页数只用于「超时随页数伸缩」与过程事件计数，取不到时按 0 处理（退化为 base 超时），
    绝不因页数取不到而失败——解析产物本身才是判据。
    """
    try:
        from app.services.redact_skill.review_pack import load_page_texts

        loaded = load_page_texts(Path(middle_path))
    except Exception:  # noqa: BLE001 - 页数旁路证据，任何异常按 0
        return 0
    if not loaded:
        return 0
    pages = loaded[0] if isinstance(loaded, tuple) else None
    return max(pages) if isinstance(pages, dict) and pages else 0


def _now_iso() -> str:
    from datetime import UTC, datetime
    return datetime.now(UTC).isoformat(timespec="seconds")
