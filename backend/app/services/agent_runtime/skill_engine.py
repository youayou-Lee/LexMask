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
import json
import logging
import re
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import datetime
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


def mapping_v2(ledger: dict[str, Any], provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    """账本 → 映射表 v2 文档（Issue#375 §3）。

    顶层 ``{engine, spec_version, items[]}``；items 每条
    ``{id, original_text, entity_type, action, replacement, page, note, excluded}``，
    逐字段从账本 entries 派生：

    * ``original_text`` ← ``quote``（mask/pseudonym 带 original_text → 星号值/化名可逆）；
    * ``action=keep`` → ``excluded=True``、``replacement=None``（账本契约：keep 无替换值）；
    * ``page``/``note`` 审计三件套原样透传（「为什么没打」可见性，§3）；
    * 非对象条目跳过（防御，正常账本在 apply 前已过 fail-closed 校验）。

    Issue#402 provenance（可选）：apply 报告的逐出现 span 表内嵌到映射表 v2——
    非保留条目带 ``occurrences: [[start, end], ...]``（**脱敏 md 坐标系**）、顶层带
    ``md_sha256``（成品指纹）。还原侧（restore_service）sha 快门 + 逐 span 内容
    校验通过后按位回放 → 一对多（同化名不同原文）精确还原；无 provenance 的历史
    映射表形状不变（零回归）。``provenance=None``（apply 对账门未过）时不内嵌，
    文档形状与历史完全一致。

    落盘产物 ``_映射表_*.json`` 即本文档；``spec_version`` 沿用账本所依《脱敏规范》版本。
    """
    entries = ledger.get("entries") if isinstance(ledger, dict) else None
    items: list[dict[str, Any]] = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        action = str(e.get("action") or "")
        rep = e.get("replacement")
        items.append({
            "id": str(e.get("id") or ""),
            "original_text": str(e.get("quote") or ""),
            "entity_type": str(e.get("type") or ""),
            "action": action,
            "replacement": None if action == "keep" else (str(rep) if isinstance(rep, str) else ""),
            "page": e.get("page"),
            "note": str(e.get("note") or ""),
            "excluded": action == "keep",
        })
    spec = str(ledger.get("spec_version") or "") if isinstance(ledger, dict) else ""
    doc: dict[str, Any] = {"engine": ENGINE, "spec_version": spec, "items": items}
    if isinstance(provenance, dict):
        prov_items = provenance.get("items") if isinstance(provenance.get("items"), dict) else {}
        for it in items:
            if it["excluded"]:
                continue  # keep 条目未替换，无 span
            occ = (prov_items.get(it["id"]) or {}).get("occurrences")
            if isinstance(occ, list) and occ:
                it["occurrences"] = occ
        sha = provenance.get("md_sha256")
        if isinstance(sha, str) and sha.strip():
            doc["md_sha256"] = sha.strip()
    return doc


def ledger_to_mapping(ledger: dict[str, Any]) -> list[dict[str, Any]]:
    """账本 → 草稿映射表条目（审阅面数据契约 ``{id, original_text, entity_type, replacement, excluded}``）。

    与 :func:`mapping_v2` 同一派生核心；审阅面差异只有一处：keep 条目
    ``replacement`` 用空串（既有 ``MappingItem``/前端按字符串消费，v1 契约）。
    额外带 ``action``/``page``/``note`` 供审阅增强（§3「为什么没打」可见性），
    既有 ``MappingItem`` 反序列化只读五键，多余键不影响下游。
    """
    out: list[dict[str, Any]] = []
    for item in mapping_v2(ledger)["items"]:
        if item["replacement"] is None:
            item = {**item, "replacement": ""}
        out.append(item)
    return out


def is_skill_draft(draft: dict[str, Any] | None) -> bool:
    """草稿是否 skill 引擎产物（commit 分流判据：**按草稿形状，不按 flag**）。

    skill 草稿必带 ``ledger`` 审计区（entries 数组；全卷无敏感值时空数组）；local
    旧链草稿没有该键。flag 只决定识别段走哪条链，确认/commit 以草稿本身为准
    （识别后 flag 被改不改变既有草稿的归属）。
    """
    ledger = (draft or {}).get("ledger")
    return isinstance(ledger, dict) and isinstance(ledger.get("entries"), list)


def apply_review_to_ledger(
    ledger: dict[str, Any],
    decisions: list[dict[str, Any]] | None = None,
    revisions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """基准账本 + 审阅改判 → 确认后备账本（纯函数，深拷贝，不污染基准）。

    两个改判通道（可同用；先 decisions 后 revisions，revisions 同 id 覆盖）：

    * ``decisions``（映射确认 UI 契约，与 v1 ``apply_decisions`` 语义对齐）：
      ``exclude`` → 该条目改判保留（action=keep、replacement=null）；
      ``keep`` → 维持基准账本的替换判定；``custom`` → replacement 取自定义值
      （action 不变，是否合法交给 apply_ledger 契约校验）。未知 id 静默跳过
      （与 v1 一致：UI 可能持有陈旧条目集）。
    * ``revisions``（账本修订通道，逐条目显式改写）：
      ``{id, action: mask|pseudonym|keep, replacement, note?}``——包括
      「keep 条目改判为替换」这类 decisions 通道表达不了的改判。**严格**：
      未知 id、非法 action、keep 带非空 replacement、replacement 等于原文
      一律 ``ValueError``（显式失败，绝不猜）。

    不做契约级校验（等长/含星/引文命中等）——那是 ``apply_ledger`` 的单一
    fail-closed 判据，本函数只做形状与指向校验。
    """
    from app.services.redact_skill.ledger import ALLOWED_ACTIONS

    confirmed = json.loads(json.dumps(ledger if isinstance(ledger, dict) else {}, ensure_ascii=False))
    entries = confirmed.get("entries")
    if not isinstance(entries, list):
        raise ValueError("草稿缺少合法账本审计区（entries 非数组），无法按确认后备账本重跑")
    by_id: dict[str, dict[str, Any]] = {}
    for e in entries:
        if isinstance(e, dict) and isinstance(e.get("id"), str) and e.get("id"):
            by_id[e["id"]] = e

    for d in decisions or []:
        entry = by_id.get(str((d or {}).get("id") or ""))
        if entry is None:
            continue  # v1 契约：未知 decision id 静默忽略
        action = d.get("action")
        if action == "exclude":
            entry["action"] = "keep"
            entry["replacement"] = None
        elif action == "keep":
            if entry.get("action") == "keep":
                raise ValueError(
                    f"{entry.get('id')} 账本判定为保留（无替换值可恢复）；"
                    "如需改判为替换，请用账本修订指定 action 与 replacement"
                )
        elif action == "custom":
            if entry.get("action") == "keep":
                raise ValueError(
                    f"{entry.get('id')} 账本判定为保留，custom 替换值无处可挂；"
                    "请用账本修订指定 action 与 replacement"
                )
            rep = d.get("replacement")
            if isinstance(rep, str) and rep.strip():
                entry["replacement"] = rep
        # 其它/缺省 action：维持基准判定

    for r in revisions or []:
        eid = str((r or {}).get("id") or "")
        entry = by_id.get(eid)
        if entry is None:
            raise ValueError(f"账本修订指向不存在的条目: {eid!r}")
        action = r.get("action")
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f"{eid} 账本修订 action={action!r} 只允许 {ALLOWED_ACTIONS}")
        entry["action"] = action
        if action == "keep":
            if r.get("replacement") not in (None, ""):
                raise ValueError(f"{eid} 修订 action=keep 时 replacement 必须为空")
            entry["replacement"] = None
        else:
            rep = r.get("replacement")
            if not isinstance(rep, str) or not rep.strip():
                raise ValueError(f"{eid} 账本修订缺非空 replacement")
            if rep == entry.get("quote"):
                raise ValueError(f"{eid} 账本修订 replacement 等于原文（等于没改）")
            entry["replacement"] = rep
        note = r.get("note")
        if isinstance(note, str) and note.strip():
            entry["note"] = note
    return confirmed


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
    event_key = event_task_id(job_id, item_id)

    def _emit(stage: str, done: int, total: int, code: str) -> None:
        if on_progress is not None:
            on_progress(stage, done, total, code)

    def _fail_events(stage: str, code: str, started_at: float) -> None:
        """失败补发（Issue#375 §4）：stage_failed + run_failed 双落，失败三段式卡据此渲染。
        机读码只取 ``[A-Z0-9_]``——异常原文不进用户面事件流（零原文边界）。"""
        ms = int((time.perf_counter() - started_at) * 1000)
        events.append(event_key, "stage_failed", stage=stage, code=code, ms=ms)
        events.append(event_key, "run_failed", stage=stage, code=code, ms=ms)

    # ① 解析（阻塞 IO → 线程）
    events.append(event_key, "run_started", stage="parse")
    _emit("parse", 0, 1, "agent_md_parse_running")
    parse_ms = 0
    t0 = time.perf_counter()
    try:
        summary = await asyncio.to_thread(
            parse_fn, src, run_dir=run_dir,
            base_url=str(getattr(settings, "MINERU_API_BASE_URL", "") or "") or None,
        )
    except Exception as exc:  # noqa: BLE001 - 任何解析失败都要给用户面留失败事件后原样上抛
        _fail_events("parse", _parse_code(exc), t0)
        raise
    parse_ms = int((time.perf_counter() - t0) * 1000)
    pages = int(summary.get("pages") or 0) or _count_pages(summary)
    if not pages:
        pages = count_middle_pages(run_dir / "middle.json")
    events.append(event_key, "stage_done", stage="parse", pages=pages, ms=parse_ms)

    # ①.5 原件对齐输入（Issue#401）：源卷逐页渲染 page_images/pNNN.png。
    # D6 fail-closed：源卷缺失/单页渲染失败 = 显式失败（禁静默回落纯 OCR 流）；
    # 非 PDF（fitz 能力边界）= 显式降级事件（格式支持是 #196 契约，不倒退）。
    page_images_dir = run_dir / "page_images"
    from app.services.redact_skill.parse import ParseError, render_page_images
    try:
        rendered = await asyncio.to_thread(render_page_images, Path(src), run_dir)
    except ParseError as exc:
        events.append(event_key, "stage_failed", stage="parse",
                      code="PAGE_RENDER_FAILED", ms=int((time.perf_counter() - t0) * 1000))
        events.append(event_key, "run_failed", stage="parse", code="PAGE_RENDER_FAILED")
        raise AgentRuntimeError(
            f"agent_runtime_failed: PAGE_RENDER_FAILED {exc}", code="PAGE_RENDER_FAILED",
        ) from exc
    if rendered.get("rendered"):
        events.append(event_key, "stage_done", stage="page_render",
                      pages=len(rendered.get("page_images") or []), ms=0)
    else:
        # 非 PDF：显式降级披露（禁静默；账本官按纯 OCR 口径跑）
        events.append(event_key, "stage_done", stage="page_render",
                      pages=0, ms=0, code="PAGE_RENDER_SKIPPED_NON_PDF")
    _emit("parse", 1, 1, "agent_md_parse_done")

    # ② 判读（agent 进程；未配置 → AgentNotConfiguredError，fail-closed）
    ledger_path = run_dir / "ledger.json"
    spec = {
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        # Issue#385：源卷路径注入（疑值看图 fitz 渲染源；harness wrapper 拷进 run 目录）
        "source_path": str(src),
        # Issue#401：原件对齐双输入——按渲染结果注入（门⑥ I2：非 PDF 降级卷置空，
        # 任务书契约「空=纯 OCR 口径」兑现，不得给 docx 卷活的看图路径）
        "page_images_dir": str(page_images_dir) if rendered.get("rendered") else "",
        "aligned_md_path": str(run_dir / "原文-aligned.md") if rendered.get("rendered") else "",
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
    if result["status"] == "running":
        # 等待墙到点仍 running（引擎侧放弃等待）：调度器稍后可能补终态事件，
        # 这里先给用户面一条显式 run_failed——失败卡不等调度器的迟到终态。
        _fail_events("ledger", "AGENT_TIMEOUT", time.perf_counter())
        raise AgentRuntimeError(
            f"agent_runtime_failed: AGENT_TIMEOUT（等待 {resolve_timeout(pages):.0f}s 仍 running）",
            code="AGENT_TIMEOUT",
        )
    if result["status"] != "succeeded":
        # status=failed：调度器 _fail 已补 stage_failed/run_failed（含机读码），不重写
        err = result.get("error") or {}
        # 机读码原样上抛（§4 失败三段式要用它给人话），message 已过 PII 探针
        raise AgentRuntimeError(
            f"agent_runtime_failed: {err.get('code') or 'UNKNOWN'} {err.get('message') or ''}".strip(),
            code=str(err.get("code") or "AGENT_RUNTIME_ERROR"),
        )
    ledger = result["ledger"] or {}
    agent_ms = _agent_ms(result)
    _emit("ledger", 1, 1, "agent_md_ledger_done")

    # ②.5 原件对齐守恒闸（Issue#401 D6）：agent 产出对齐底稿时，页标记序列必须与
    # OCR 原文完全一致——缺页/多页/乱序 = 对齐底稿不可信，fail-closed 显式失败。
    aligned_path = run_dir / "原文-aligned.md"
    md_for_apply = run_dir / "原文.md"
    if rendered.get("rendered") and not aligned_path.is_file():
        # 门⑥ I3：PDF 卷页图已渲染而 agent 漏写对齐底稿 = 静默回落纯 OCR 的洞——
        # 显式失败（与 AGENT_NO_LEDGER 同款语义），绝不静默降级
        events.append(event_key, "stage_failed", stage="ledger", code="ALIGNED_MISSING")
        events.append(event_key, "run_failed", stage="ledger", code="ALIGNED_MISSING")
        raise AgentRuntimeError(
            "agent_runtime_failed: ALIGNED_MISSING（页图在位但对齐底稿缺失）",
            code="ALIGNED_MISSING",
        )
    if aligned_path.is_file():
        import re as _re

        _marks = _re.compile(r"<!--\s*page \d+ of \d+\s*-->")
        aligned_text = aligned_path.read_text(encoding="utf-8")
        orig_text = (run_dir / "原文.md").read_text(encoding="utf-8")
        if not aligned_text.strip():
            events.append(event_key, "stage_failed", stage="ledger", code="ALIGNED_EMPTY")
            events.append(event_key, "run_failed", stage="ledger", code="ALIGNED_EMPTY")
            raise AgentRuntimeError(
                "agent_runtime_failed: ALIGNED_EMPTY（对齐底稿为空）", code="ALIGNED_EMPTY",
            )
        if _marks.findall(aligned_text) != _marks.findall(orig_text):
            events.append(event_key, "stage_failed", stage="ledger", code="ALIGNED_PAGES_MISMATCH")
            events.append(event_key, "run_failed", stage="ledger", code="ALIGNED_PAGES_MISMATCH")
            raise AgentRuntimeError(
                "agent_runtime_failed: ALIGNED_PAGES_MISMATCH（对齐底稿页标记与原文不一致）",
                code="ALIGNED_PAGES_MISMATCH",
            )
        try:
            _spec_ver = float(str((ledger or {}).get("spec_version") or 0))
        except (TypeError, ValueError):
            _spec_ver = 0.0
        if _spec_ver < 2.2:
            # 门⑥ I1：对齐卷的图块覆盖闸以「本 run 有对齐输入」判，不以 agent 自写
            # 版本字符串判——aligned 在位而 spec<2.2 = 覆盖闸必被逃，显式失败
            events.append(event_key, "stage_failed", stage="ledger",
                          code="ALIGNED_REQUIRES_SPEC_2_2")
            events.append(event_key, "run_failed", stage="ledger",
                          code="ALIGNED_REQUIRES_SPEC_2_2")
            raise AgentRuntimeError(
                "agent_runtime_failed: ALIGNED_REQUIRES_SPEC_2_2（对齐底稿卷账本 spec_version 必须 >= 2.2）",
                code="ALIGNED_REQUIRES_SPEC_2_2",
            )
        md_for_apply = aligned_path  # 账本与改文都在对齐底稿上跑（原件对齐语义）

    # ③ 自检（确定性改文，fail-closed 12 项）
    _emit("apply", 0, 1, "agent_md_apply_running")
    t0 = time.perf_counter()
    try:
        report = await asyncio.to_thread(apply_ledger, md_for_apply, ledger_path, run_dir)
    except Exception as exc:  # noqa: BLE001 - 自检不过/任何异常先补失败事件再原样上抛
        _fail_events("apply", _apply_code(exc), t0)
        raise
    apply_ms = int((time.perf_counter() - t0) * 1000)
    entries = int(report.get("entries_total") or 0)
    replacements = sum(int(a.get("occurrences") or 0) for a in report.get("replacements") or [])
    events.append(event_key, "stage_done", stage="apply",
                  entries=entries, replacements=replacements, round=1, ms=apply_ms)
    _emit("apply", 1, 1, "agent_md_apply_done")

    total_ms = int((time.perf_counter() - started) * 1000)
    structured_md = md_for_apply.read_text(encoding="utf-8")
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
            # Issue#401 原件对齐元数据（页图数 / 是否走对齐底稿）
            "page_images": len(rendered.get("page_images") or []),
            "aligned": md_for_apply.name == "原文-aligned.md",
            "total_ms": total_ms,
            "warnings": report.get("warnings") or [],
            "outputs": report.get("outputs") or {},
        },
    }


def commit_skill_ledger_item(
    file_info: dict[str, Any],
    decisions: list[dict[str, Any]] | None = None,
    ledger_revisions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """skill 草稿的确认渲染（Issue#375 §2/§3：改判 = 修订账本 → 重跑 apply_ledger）。

    与 local 引擎渲染路径的本质差异：**改文只认账本**。基准账本（草稿审计区）
    + 审阅改判（decisions / 账本修订）→ 确认后备账本 → 库化 ``apply_ledger``
    确定性重跑（秒级、**绝不调模型/agent**——若改判触发重判，律师在确认过程
    再撞方差，前功尽弃，§3 判据④）。

    fail-closed：apply_ledger 校验不过（含改判把 mask 改成不等长值、replacement
    撞引文、引文零命中等）原样抛 ``LedgerError``，**先算后写**——本函数在任何
    校验通过之前不向产物目录写一个字节（零半成品）。

    产物契约与 local 路径同形（``output_path`` + ``vl_md_meta``），差异：
    ``_映射表_*.json`` 落 **映射表 v2**（``{engine, spec_version, items[]}``），
    ``vl_md_meta.engine="skill"``（还原 v2 路由用）。run 目录同步留审计区：
    确认后备账本 ``ledger.confirmed.json`` + apply_ledger 三件套。
    """
    from app.services.agent_md_batch import load_draft
    from app.services.redact_skill.ledger import apply_ledger

    draft = load_draft(file_info)
    if draft is None:
        raise ValueError("agent_md draft missing: re-run recognition first")
    ledger = draft.get("ledger")
    if not (isinstance(ledger, dict) and isinstance(ledger.get("entries"), list)):
        raise ValueError("skill 草稿缺少账本审计区（ledger.entries），无法按账本重跑——请重新识别")

    confirmed = apply_review_to_ledger(ledger, decisions, ledger_revisions)

    run_dir = _resolve_run_dir(draft)
    workspace: tempfile.TemporaryDirectory[str] | None = None
    if run_dir is None:
        workspace = tempfile.TemporaryDirectory(prefix="agent-md-commit-")
        ws = Path(workspace.name)
    else:
        ws = run_dir
    try:
        md_path = ws / "原文-aligned.md"
        if not md_path.is_file():
            # 非对齐底稿卷（历史/非 PDF）：改文载体 = OCR 原文；run 目录被清理/迁移时
            # 以草稿快照为准重建（快照即引擎当时产物）
            md_path = ws / "原文.md"
            if not md_path.is_file():
                md_path = ws / "原文-审阅快照.md"
                md_path.write_text(str(draft.get("structured_md") or ""), encoding="utf-8")
        confirmed_path = ws / "ledger.confirmed.json"
        confirmed_path.write_text(
            json.dumps(confirmed, ensure_ascii=False, indent=2), encoding="utf-8")
        # 先算：校验不过 LedgerError 在此抛出，下方零产物
        report = apply_ledger(md_path, confirmed_path, ws)

        from app.core.config import settings
        from app.services.agent_md_pipeline_service import _friendly_stem

        output_dir = Path(str(settings.OUTPUT_DIR))
        output_dir.mkdir(parents=True, exist_ok=True)
        stem = _friendly_stem(
            str(file_info.get("original_filename") or file_info.get("filename") or "document")
        )
        ts = datetime.now().strftime("%Y%m%d_%H%M")
        short4 = uuid.uuid4().hex[:4]
        md_out = output_dir / f"{stem}_脱敏MD_{ts}_{short4}.md"
        map_out = output_dir / f"{stem}_映射表_{ts}_{short4}.json"
        keep_out = output_dir / f"{stem}_保留清单_{ts}_{short4}.json"
        # 后写：到这里契约已全过
        md_out.write_text(
            Path(report["outputs"]["md"]).read_text(encoding="utf-8"), encoding="utf-8")
        map_out.write_text(
            json.dumps(
                mapping_v2(confirmed, provenance=report.get("provenance")),
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8")
        retained = {
            "retained_fields": [
                {"text": str(e.get("quote") or ""), "type": str(e.get("type") or ""),
                 "page": e.get("page")}
                for e in confirmed["entries"] if e.get("action") == "keep"
            ],
        }
        keep_out.write_text(json.dumps(retained, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(
            "[agent-runtime] skill commit ok entries=%d replacements=%d keep=%d -> %s",
            len(confirmed["entries"]),
            sum(int(a.get("occurrences") or 0) for a in report.get("replacements") or []),
            int(report.get("keep_entries") or 0),
            md_out.name,
        )
        return {
            "output_path": str(md_out),
            "original_filename": md_out.name,
            "vl_md_meta": {
                "mapping_path": str(map_out),
                "retained_path": str(keep_out),
                "carrier": str(draft.get("carrier") or "mineru"),
                "engine": ENGINE,
            },
        }
    finally:
        if workspace is not None:
            workspace.cleanup()


def _resolve_run_dir(draft: dict[str, Any]) -> Path | None:
    """草稿 → run 目录（审计区落点）；不可用（缺记/被清且建不出来）= None 走临时工作区。"""
    raw = str((draft.get("run_summary") or {}).get("run_dir") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return path


def _agent_ms(result: dict[str, Any]) -> int:
    """判读段耗时：取 agent 运行时最后一条 stage 事件的 ``ms``（无事件=0）。"""
    for event in reversed(result.get("events") or []):
        if event.get("stage") == "ledger" and isinstance(event.get("ms"), int):
            return int(event["ms"])
    return 0


def _sanitize_code(raw: str) -> str:
    """机读码消毒：只留 ``[A-Z0-9_]``（事件白名单 ``_CODE_RE`` 同款判据）。"""
    return re.sub(r"[^A-Z0-9_]", "_", str(raw or "").upper()).strip("_") or "FAILED"


def _parse_code(exc: BaseException) -> str:
    """解析异常 → 机读码。``ParseError.exit_code`` 保留原 CLI 语义（§4：3=解析能力边界）。"""
    from app.services.redact_skill.parse import ParseError

    if isinstance(exc, ParseError):
        return _sanitize_code(f"PARSE_EXIT_{exc.exit_code}")
    return "PARSE_FAILED"


def _apply_code(exc: BaseException) -> str:
    """自检异常 → 机读码。``LedgerError`` = 校验不过（内建质量门，§4 措辞「程序自检」）。"""
    from app.services.redact_skill.ledger import LedgerError

    if isinstance(exc, LedgerError):
        return "APPLY_LEDGER_REJECTED"
    return "APPLY_FAILED"


def event_task_id(job_id: str, item_id: str) -> str:
    """用户面事件的任务句柄（与 run 目录同坐标系，读取 API/详情页按 job/item 取事件）。"""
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
