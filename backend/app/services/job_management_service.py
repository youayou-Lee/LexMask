"""
任务管理业务逻辑服务层 — 从 api/jobs.py 提取。

Job 状态推导、进度计算、导航提示、文件元数据收集、
向导状态管理、RedactionConfig 构建、队列投递、审核逻辑等。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime
from typing import Any

from app.core.errors import AppError
from app.core.persistence import to_jsonable
from app.core.sqlite_base import connect_sqlite
from app.models.common import ReplacementMode
from app.models.errors import ConflictError, NotFoundError, ValidationError
from app.models.schemas import (
    BoundingBox,
    RedactionConfig,
)
from app.services.batch_mode_validation import validate_file_allowed_for_job_type
from app.services.job_metadata import (
    _is_structured_job,
    _recognition_queue_meta_for_item,
    _recognition_queue_sort_key,
    _redacted_output_state,
    _safe_entity_count,
    _safe_file_info,
    _safe_int,
    _status_value,
    assert_job_owner,
    item_to_out,
    job_config_dict,
    job_type_from_str,
    lock_job_config,
)

# file_meta_for_item 未被父模块内部调用，但属公共 API，显式再导出（保持 _jms.file_meta_for_item 可用）。
from app.services.job_metadata import file_meta_for_item as file_meta_for_item
from app.services.job_store import (
    InvalidStatusTransition,
    JobItemStatus,
    JobStatus,
    JobStore,
    JobType,
)
from app.services.job_visual_evidence import (
    _empty_visual_evidence,
    _iter_bounding_boxes,
    _merge_visual_evidence,
    _sorted_visual_evidence,
    _visual_evidence_summary,
    _visual_review_quality,
)
from app.services.wizard_furthest import coerce_wizard_furthest_step, infer_batch_step1_configured

logger = logging.getLogger(__name__)

DELETABLE_JOB_STATUSES = frozenset(
    {
        JobStatus.DRAFT.value,
        JobStatus.AWAITING_REVIEW.value,
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    }
)

REVIEWABLE_ITEM_STATUSES = frozenset({JobItemStatus.AWAITING_REVIEW.value})

# ---------------------------------------------------------------------------
# Job status inference
# ---------------------------------------------------------------------------

def refresh_job_status(store: JobStore, job_id: str) -> None:
    """从 item 状态推导 job 状态（简化版）。"""
    job = store.get_job(job_id)
    if not job or job["status"] == JobStatus.CANCELLED.value:
        return
    items = store.list_items(job_id)
    if not items:
        return
    sts = [i["status"] for i in items]
    try:
        if all(s == JobItemStatus.COMPLETED.value for s in sts):
            store.update_job_status(job_id, JobStatus.COMPLETED)
        elif any(s == JobItemStatus.PROCESSING.value for s in sts):
            store.update_job_status(job_id, JobStatus.PROCESSING)
        elif any(s == JobItemStatus.AWAITING_REVIEW.value for s in sts):
            store.update_job_status(job_id, JobStatus.AWAITING_REVIEW)
        elif any(s == JobItemStatus.FAILED.value for s in sts):
            store.update_job_status(job_id, JobStatus.FAILED)
    except Exception:
        pass  # 状态已是目标值或转换不合法，忽略

    # Issue#403：供料批量案级规则层——全部 item 已到可审阅/完成（无处理中）时自动跑，
    # 指纹幂等（同账本快照只跑一次）。fail-open：规则层失败只落 state=failed + 日志，
    # 确认入口按 state 闸出显式失败（不在状态刷新热路径上抛错、不阻断 item 流转）。
    if str(job.get("job_type") or "") == "agent_batch":
        reviewable = {JobItemStatus.AWAITING_REVIEW.value, JobItemStatus.COMPLETED.value}
        if sts and all(s in reviewable for s in sts) and len(sts) > 1:
            try:
                from app.services.case_unify_orchestrator import run_rule_stage

                run_rule_stage(store, job_id)
            except Exception:
                logger.exception("case_unify rule stage failed for job %s", job_id[:8])


# ---------------------------------------------------------------------------
# Progress & nav hints
# ---------------------------------------------------------------------------

def progress_from_items(items: list[dict[str, Any]]) -> dict[str, int]:
    total = len(items)
    by = {s.value: 0 for s in JobItemStatus}
    for it in items:
        st = it.get("status") or ""
        if st in by:
            by[st] += 1
    return {
        "total_items": total,
        "pending": by[JobItemStatus.PENDING.value],
        "processing": by.get(JobItemStatus.PROCESSING.value, 0),
        "queued": by[JobItemStatus.QUEUED.value],
        "parsing": by[JobItemStatus.PARSING.value],
        "ner": by[JobItemStatus.NER.value],
        "vision": by[JobItemStatus.VISION.value],
        "awaiting_review": by[JobItemStatus.AWAITING_REVIEW.value],
        "review_approved": by[JobItemStatus.REVIEW_APPROVED.value],
        "redacting": by[JobItemStatus.REDACTING.value],
        "completed": by[JobItemStatus.COMPLETED.value],
        "failed": by[JobItemStatus.FAILED.value],
        "cancelled": by[JobItemStatus.CANCELLED.value],
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_JOB_STORE_RETRYABLE_MESSAGES = (
    "database is locked",
    "database table is locked",
    "database is busy",
    "disk i/o error",
)
_REVIEW_DRAFT_BUSY_RETRY_AFTER_MS = 500


def _is_retryable_sqlite_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return any(token in msg for token in _JOB_STORE_RETRYABLE_MESSAGES)


def _empty_review_draft_response(*, degraded: bool = False) -> dict[str, Any]:
    response: dict[str, Any] = {
        "exists": False,
        "entities": [],
        "bounding_boxes": [],
        "updated_at": None,
    }
    if degraded:
        response["degraded"] = True
        response["retry_after_ms"] = _REVIEW_DRAFT_BUSY_RETRY_AFTER_MS
    return response



def job_to_summary(row: dict[str, Any], store: JobStore) -> dict[str, Any]:
    """Build job summary dict including progress and nav hints."""
    items = store.list_items(row["id"])
    is_structured = _is_structured_job(row)
    structured_export_dataset_ids: set[str] = set()
    if is_structured:
        try:
            from app.services.structured_store import get_structured_store

            structured_export_dataset_ids = {
                str(export.get("dataset_id"))
                for export in get_structured_store().list_exports(
                    owner_id=str(row.get("owner_id") or "local_user"),
                    job_id=str(row["id"]),
                )
                if export.get("dataset_id")
            }
        except Exception:
            logger.debug("unable to read structured exports for job %s", row["id"], exc_info=True)
    first_awaiting: str | None = None
    redacted_count = 0
    reviewable_count = 0
    skip_item_review = bool(row.get("skip_item_review"))
    for i in items:
        fid = str(i["file_id"])
        status = _status_value(i.get("status"))
        if is_structured:
            has_output = status == JobItemStatus.COMPLETED.value or fid in structured_export_dataset_ids
        else:
            info, _ = _safe_file_info(fid)
            has_output, _ = _redacted_output_state(info)
        if has_output:
            redacted_count += 1
        if status in REVIEWABLE_ITEM_STATUSES:
            reviewable_count += 1
            if first_awaiting is None:
                first_awaiting = str(i["id"])
    cfg = job_config_dict(row)
    item_count = len(items)
    nav_hints: dict[str, Any] = {
        "item_count": item_count,
        "first_awaiting_review_item_id": first_awaiting,
        "batch_step1_configured": infer_batch_step1_configured(cfg, str(row["job_type"])),
        "redacted_count": redacted_count,
        "awaiting_review_count": reviewable_count,
    }
    wf = coerce_wizard_furthest_step(cfg.get("wizard_furthest_step"))
    if wf is not None:
        nav_hints["wizard_furthest_step"] = wf
    return {
        "id": row["id"],
        "job_type": row["job_type"],
        "title": row["title"],
        "status": _status_value(row.get("status")),
        "skip_item_review": skip_item_review,
        "config": cfg,
        "error_message": row.get("error_message"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "progress": progress_from_items(items),
        "nav_hints": nav_hints,
    }


# ---------------------------------------------------------------------------
# Task enqueue
# ---------------------------------------------------------------------------

def enqueue_task(
    task_type: str,
    job_id: str,
    item_id: str,
    file_id: str,
    meta: dict[str, Any] | None = None,
) -> None:
    """投递任务到进程内队列。"""
    try:
        from app.services.task_queue import TaskItem, get_task_queue
        queue = get_task_queue()
        queue.enqueue(TaskItem(
            job_id=job_id,
            item_id=item_id,
            file_id=file_id,
            task_type=task_type,
            meta=dict(meta or {}),
        ))
    except Exception:
        logger.exception("enqueue_task: 投递 %s 失败（item=%s）", task_type, item_id[:8])


# ---------------------------------------------------------------------------
# RedactionConfig construction
# ---------------------------------------------------------------------------

def build_redaction_config(job_row: dict[str, Any]) -> RedactionConfig:
    cfg = job_config_dict(job_row)
    return RedactionConfig(
        replacement_mode=cfg.get("replacement_mode", "structured"),
        entity_types=cfg.get("entity_type_ids") or [],
        custom_replacements=cfg.get("custom_replacements") or {},
        image_redaction_method=cfg.get("image_redaction_method"),
        image_redaction_strength=cfg.get("image_redaction_strength") or 75,
        image_fill_color=cfg.get("image_fill_color") or "#000000",
    )


def group_boxes_by_page(boxes: list[BoundingBox]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for box in boxes:
        page = int(getattr(box, "page", 1) or 1)
        grouped.setdefault(page, []).append(to_jsonable(box))
    return grouped




# ---------------------------------------------------------------------------
# Job / item validation helpers
# ---------------------------------------------------------------------------

def get_job_and_item(store: JobStore, job_id: str, item_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Look up job and item, raise ValueError if not found."""
    job = store.get_job(job_id)
    if not job:
        raise NotFoundError("job not found")
    item = store.get_item(item_id)
    if not item or item["job_id"] != job_id:
        raise NotFoundError("item not found")
    return job, item


def _review_draft_from_row(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("review_draft_json")
    if not raw:
        return _empty_review_draft_response()
    try:
        draft = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return _empty_review_draft_response()
    if not isinstance(draft, dict):
        return _empty_review_draft_response()
    return {
        "exists": True,
        "entities": draft.get("entities") or [],
        "bounding_boxes": draft.get("bounding_boxes") or [],
        "updated_at": row.get("review_draft_updated_at"),
    }


def _read_review_draft_fast(store: JobStore, job_id: str, item_id: str) -> dict[str, Any]:
    db_path = getattr(store, "_path", None)
    if not isinstance(db_path, str) or not db_path:
        get_job_and_item(store, job_id, item_id)
        return review_draft_response(store, item_id)

    with connect_sqlite(
        db_path,
        timeout=0.35,
        busy_timeout_ms=_REVIEW_DRAFT_BUSY_RETRY_AFTER_MS,
        wal=False,
    ) as conn:
        row = conn.execute(
            """
            SELECT
                i.review_draft_json,
                i.review_draft_updated_at
            FROM job_items AS i
            INNER JOIN jobs AS j ON j.id = i.job_id
            WHERE j.id = ? AND i.id = ?
            LIMIT 1
            """,
            (job_id, item_id),
        ).fetchone()
        if row:
            return _review_draft_from_row(dict(row))

        job_exists = conn.execute("SELECT 1 FROM jobs WHERE id = ? LIMIT 1", (job_id,)).fetchone()
        if not job_exists:
            raise NotFoundError("job not found")
        raise NotFoundError("item not found")


def review_draft_response(store: JobStore, item_id: str) -> dict[str, Any]:
    item = store.get_item(item_id)
    if not item:
        raise NotFoundError("item not found")
    draft = store.get_item_review_draft(item_id)
    if draft is None:
        return _empty_review_draft_response()
    return {
        "exists": True,
        "entities": draft.get("entities") or [],
        "bounding_boxes": draft.get("bounding_boxes") or [],
        "updated_at": draft.get("updated_at"),
    }


# ---------------------------------------------------------------------------
# File detaching
# ---------------------------------------------------------------------------

async def detach_job_from_files(job_id: str, items: list[dict[str, Any]]) -> int:
    from app.services.file_management_service import _file_store_lock, file_store

    detached = 0
    file_ids = {str(item["file_id"]) for item in items if item.get("file_id")}
    async with _file_store_lock:
        for file_id in file_ids:
            info = file_store.get(file_id)
            if not isinstance(info, dict):
                continue
            if info.get("job_id") != job_id:
                continue
            info.pop("job_id", None)
            info["upload_source"] = "batch"
            file_store.set(file_id, info)
            detached += 1
    return detached


# ---------------------------------------------------------------------------
# CRUD operations
# ---------------------------------------------------------------------------

def _reject_batch_pseudonym(config: Any) -> None:
    """批量×化名门控：create / update_draft / submit 三入口统一校验。

    同批多文件化名对齐（job 级统一映射、预览与成品同源）未上线，旧路径按文件独立
    分配化名，同一人在不同文件会分到不同化名。单次处理（非 job 路径）不受限。
    update_draft 是前端提交主路径的配置写入口（先 PUT config 再 submit），漏掉即绕过。
    上线 T3 后移除（frontend 同步放开 BATCH_PSEUDONYM_AVAILABLE）。
    """
    cfg = config if isinstance(config, dict) else {}
    if str(cfg.get("replacement_mode") or "").strip().lower() == "pseudonym":
        raise ValueError(
            "批量化名替换暂未上线：多文件同批化名对齐开发中，请改用打码/结构化标签；"
            "单文件处理已支持化名替换"
        )


def create_job(store: JobStore, job_type_str: str, title: str, config: Any,
               skip_item_review: bool, priority: int, owner_id: str = "local_user") -> dict[str, Any]:
    """Create a new job and return its summary."""
    _reject_batch_pseudonym(config)
    jt = job_type_from_str(job_type_str)
    jid = store.create_job(
        job_type=jt,
        title=title,
        config=config,
        skip_item_review=skip_item_review,
        priority=priority,
        owner_id=owner_id,
    )
    row = store.get_job(jid)
    if not row:
        raise RuntimeError("internal invariant: row is unexpectedly missing")
    return job_to_summary(row, store)


def _job_status_filter_values(status_filter: str | None) -> list[str] | None:
    if not status_filter:
        return None
    value = str(status_filter).strip().lower()
    if value in ("all", ""):
        return None
    if value == "active":
        return [
            JobStatus.QUEUED.value,
            JobStatus.PROCESSING.value,
            JobStatus.RUNNING.value,
            JobStatus.REDACTING.value,
        ]
    if value == "risk":
        return [JobStatus.FAILED.value, JobStatus.CANCELLED.value]
    allowed = {
        JobStatus.DRAFT.value,
        JobStatus.AWAITING_REVIEW.value,
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    }
    if value not in allowed:
        raise ValueError("invalid job status filter")
    return [value]


def list_jobs(
    store: JobStore,
    job_type: str | None,
    page: int,
    page_size: int,
    status_filter: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """List jobs with pagination and optional type filter."""
    jt_filter: JobType | None = job_type_from_str(job_type) if job_type else None
    status_values = _job_status_filter_values(status_filter)
    rows, total = store.list_jobs(
        job_type=jt_filter,
        status_values=status_values,
        owner_id=owner_id,
        page=page,
        page_size=page_size,
    )
    jobs = [job_to_summary(r, store) for r in rows]
    return {
        "jobs": jobs,
        "total": total,
        "page": page,
        "page_size": page_size,
        "stats": store.job_list_stats(job_type=jt_filter, owner_id=owner_id),
    }


def get_job_detail(store: JobStore, job_id: str, owner_id: str | None = None) -> dict[str, Any]:
    """Get full job detail with items. Raises ValueError if not found."""
    row = store.get_job(job_id)
    assert_job_owner(row, owner_id)
    if not row:
        raise RuntimeError("internal invariant: row is unexpectedly missing")
    items = store.list_items(job_id)
    base = job_to_summary(row, store)
    base["items"] = [
        item_to_out(i, owner_id=str(row.get("owner_id") or owner_id or "local_user"), job_id=job_id)
        for i in items
    ]
    return base


def _count_by_status(items: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        status = str(item.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return counts


def _failed_pages_export_warning(failed_pages: list[int]) -> str:
    """失败页的导出侧警示文案（中性英文，前端/报告按需本地化；冷审 C1b）。"""
    if not failed_pages:
        return ""
    ids = ", ".join(str(p) for p in failed_pages[:20])
    suffix = "" if len(failed_pages) <= 20 else " …"
    return (
        f"{len(failed_pages)} page(s) failed recognition (pages {ids}{suffix}); "
        "these pages were NOT scanned for sensitive data"
    )


def _recognition_failed_page_ids(item: dict[str, Any]) -> list[int]:
    """识别失败页号（升序）。来源 = performance_json.recognition.failed_pages（Issue#199）。

    error_message 会活不过打码完成迁移，导出报告的「失败页」信号必须走结构化
    performance（冷审 C1b：成品/交付侧对失败页的可见性）。
    """
    try:
        performance = json.loads(item.get("performance_json") or "{}")
        pages = (performance.get("recognition") or {}).get("failed_pages") or {}
        if not isinstance(pages, dict):
            return []
        out: list[int] = []
        for key in pages:
            try:
                out.append(int(key))
            except (TypeError, ValueError):
                continue
        return sorted(out)
    except (ValueError, TypeError):
        return []


def _manual_verified_pages_of(item: dict[str, Any]) -> list[dict[str, Any]]:
    """人工补框页清单（Issue#280，页号升序）。

    来源 = performance_json.recognition.manual_verified_pages。条目语义（r2 裁定）：
    只代表「该页曾人工补框且未撤销」，不代表该页当前仍是失败态——整卷重跑自动
    成功后条目仍保留（人工框与自动框共存，由用户在审阅画布裁决/撤销）。
    """
    try:
        performance = json.loads(item.get("performance_json") or "{}")
        pages = (performance.get("recognition") or {}).get("manual_verified_pages") or {}
        if not isinstance(pages, dict):
            return []
        out: list[dict[str, Any]] = []
        for key, entry in pages.items():
            try:
                page = int(key)
            except (TypeError, ValueError):
                continue
            if page <= 0 or not isinstance(entry, dict):
                continue
            try:
                box_count = int(entry.get("box_count") or 0)
            except (TypeError, ValueError):
                box_count = 0
            out.append(
                {
                    "page": page,
                    "box_count": box_count,
                    "verified_at": str(entry.get("verified_at") or ""),
                    "operator": str(entry.get("operator") or ""),
                }
            )
        out.sort(key=lambda entry: entry["page"])
        return out
    except (ValueError, TypeError):
        return []


def _manual_pages_export_note(manual_pages: list[dict[str, Any]]) -> str:
    """人工补框页的导出侧警示（中性英文，与 _failed_pages_export_warning 同风格）。

    只在无失败页但有人工页时用作 ``error``（失败页警示优先——error 字段先报
    交付闸正在阻断的那一侧）；说明「人工标注未经自动识别校验」是包内披露语义。
    """
    if not manual_pages:
        return ""
    ids = "pages " + ", ".join(str(entry["page"]) for entry in manual_pages[:20])
    suffix = "" if len(manual_pages) <= 20 else " …"
    return (
        f"{len(manual_pages)} page(s) manually annotated after recognition failure "
        f"({ids}{suffix}); manual annotations were NOT verified by the automated pipeline"
    )


def _review_confirmed(item: dict[str, Any], has_output: bool, skip_item_review: bool) -> bool:
    if skip_item_review and has_output:
        return True
    status = str(item.get("status") or "")
    if status == JobItemStatus.COMPLETED.value:
        return has_output
    return status in (JobItemStatus.REVIEW_APPROVED.value, JobItemStatus.REDACTING.value)


def _is_ready_for_delivery(
    item: dict[str, Any],
    has_output: bool,
    review_confirmed: bool,
    redacted_skip_reason: str | None,
    recognition_failed_pages: list[int],
) -> bool:
    """交付裁定单一真源（build_export_report 与 iter_report_file_rows 共用）。

    除 item 级失败/缺成品/未确认/跳过打码外，**页级识别失败**同样不可交付——失败页
    「未被扫过敏感数据」，结构化清单已落 performance，展示面不得再报 ready_for_delivery
    （门⑥ 二段 F4：旧实现只把失败页写进 error 文案，交付裁定与展示面脱节）。

    Issue#280：谓词表达式**不变**——``manual_verified`` 页放行的前提是 ledger 维护
    正确：verify 物理把页移出 ``failed_pages``、撤销把页写回。任何把 ledger 条目页
    重新写回 ``failed_pages`` 的路径（整卷重跑再失败、revoke）都会让本闸重新阻断
    ——这是 #199 红线不退让的机制保证（失败页永不悄悄进包）。
    """
    return (
        _status_value(item.get("status")) != JobItemStatus.FAILED.value
        and has_output
        and review_confirmed
        and redacted_skip_reason is None
        and not recognition_failed_pages
    )


def _delivery_blocking_reasons(
    item: dict[str, Any],
    has_output: bool,
    review_confirmed: bool,
    redacted_skip_reason: str | None,
    recognition_failed_pages: list[int],
) -> list[str]:
    reasons: list[str] = []
    if str(item.get("status")) == JobItemStatus.FAILED.value:
        reasons.append("failed")
    if recognition_failed_pages:
        reasons.append("recognition_failed_pages")
    if not has_output:
        reasons.append("missing_redacted_output")
    elif redacted_skip_reason is not None:
        reasons.append(redacted_skip_reason)
    if not review_confirmed:
        reasons.append("review_not_confirmed")
    return list(dict.fromkeys(reasons))


def _file_delivery_status(is_selected: bool, ready_for_delivery: bool) -> str:
    if not is_selected:
        return "not_selected"
    return "ready_for_delivery" if ready_for_delivery else "action_required"


def _summary_delivery_status(selected_count: int, action_required_count: int) -> str:
    if selected_count == 0:
        return "no_selection"
    return "ready_for_delivery" if action_required_count == 0 else "action_required"


def build_export_report(
    store: JobStore,
    job_id: str,
    selected_file_ids: list[str] | None = None,
    include_files: bool = True,
) -> dict[str, Any]:
    """Build an authoritative batch export report from job_items and file_store.

    include_files=False（summary_only）：只做聚合、不保留每文件明细——十万级
    item 的 job 拉全量明细会同时压垮后端内存与浏览器；明细走 CSV 分卷导出。
    """
    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")

    items = store.list_items(job_id)
    all_file_ids = [str(item["file_id"]) for item in items]
    selected = set(selected_file_ids) if selected_file_ids is not None else set(all_file_ids)
    skip_item_review = bool(row.get("skip_item_review"))

    report_files: list[dict[str, Any]] = []
    selected_items: list[dict[str, Any]] = []
    selected_detected_entities = 0
    redacted_selected_count = 0
    review_confirmed_selected_count = 0
    failed_selected_count = 0
    action_required_count = 0
    zip_included_count = 0
    zip_skipped: list[dict[str, str]] = []
    selected_visual_review_issue_count = 0
    selected_visual_review_issue_files = 0
    selected_visual_review_issue_pages_count = 0
    selected_visual_review_by_issue: dict[str, int] = {}
    selected_visual_evidence = _empty_visual_evidence()
    manual_verified_selected_pages = 0

    for item in items:
        file_id = str(item["file_id"])
        info, metadata_warning = _safe_file_info(file_id)
        is_selected = file_id in selected
        has_output, redacted_skip_reason = _redacted_output_state(info)
        review_confirmed = _review_confirmed(item, has_output, skip_item_review)
        recognition_failed_pages = _recognition_failed_page_ids(item)
        manual_verified_pages = _manual_verified_pages_of(item)
        ready_for_delivery = _is_ready_for_delivery(
            item,
            has_output,
            review_confirmed,
            redacted_skip_reason,
            recognition_failed_pages,
        )
        blocking_reasons = _delivery_blocking_reasons(
            item,
            has_output,
            review_confirmed,
            redacted_skip_reason,
            recognition_failed_pages,
        )
        delivery_status = _file_delivery_status(is_selected, ready_for_delivery)
        detected_entities = _safe_entity_count(info)
        visual_quality = _visual_review_quality(info)
        visual_evidence = _visual_evidence_summary(info)
        if is_selected:
            selected_items.append(item)
            selected_detected_entities += detected_entities
            manual_verified_selected_pages += len(manual_verified_pages)
            _merge_visual_evidence(selected_visual_evidence, visual_evidence)
            if visual_quality["issue_count"] > 0:
                selected_visual_review_issue_files += 1
                selected_visual_review_issue_count += int(visual_quality["issue_count"])
                for issue, count in visual_quality["by_issue"].items():
                    selected_visual_review_by_issue[issue] = selected_visual_review_by_issue.get(issue, 0) + int(count)
            if visual_quality["review_hint"]:
                selected_visual_review_issue_pages_count += len(visual_quality["issue_pages"])
            if has_output:
                redacted_selected_count += 1
            if review_confirmed:
                review_confirmed_selected_count += 1
            if _status_value(item.get("status")) == JobItemStatus.FAILED.value:
                failed_selected_count += 1
            if not ready_for_delivery:
                action_required_count += 1
            if redacted_skip_reason is None:
                zip_included_count += 1
            else:
                zip_skipped.append({"file_id": file_id, "reason": redacted_skip_reason})

        if not include_files:
            continue
        raw_file_type = info.get("file_type") if info else None
        # Issue#280：error 的优先级 = error_message / metadata_warning / 失败页警示 /
        # 人工补框警示（后者只在无失败页时兜底——失败页警示报的是闸正在阻断的一侧）。
        error_text = item.get("error_message") or metadata_warning or (
            _failed_pages_export_warning(recognition_failed_pages)
        ) or _manual_pages_export_note(manual_verified_pages)
        report_files.append(
            {
                "item_id": item["id"],
                "file_id": file_id,
                "filename": (info or {}).get("original_filename") or item.get("filename") or "",
                "file_type": getattr(raw_file_type, "value", raw_file_type) or "",
                "file_size": int((info or {}).get("file_size") or 0),
                "status": _status_value(item.get("status")),
                "has_output": has_output,
                "review_confirmed": review_confirmed,
                "entity_count": detected_entities,
                "page_count": _safe_int((info or {}).get("page_count")) or None,
                "selected_for_export": is_selected,
                "delivery_status": delivery_status,
                "error": error_text,
                "manual_verified_pages": manual_verified_pages,
                "recognition_failed_pages": recognition_failed_pages,
                "metadata_warning": metadata_warning,
                "ready_for_delivery": ready_for_delivery,
                "action_required": not ready_for_delivery,
                "blocking": not ready_for_delivery,
                "blocking_reasons": blocking_reasons,
                "redacted_export_skip_reason": redacted_skip_reason,
                "visual_review_hint": bool(visual_quality["review_hint"]),
                "visual_evidence": visual_evidence,
                "visual_review": visual_quality,
            }
        )

    selected_count = len(selected_items)
    delivery_status = _summary_delivery_status(selected_count, action_required_count)
    selected_visual_review_issue_labels = sorted(selected_visual_review_by_issue)
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "job": {
            "id": row["id"],
            "job_type": row["job_type"],
            "status": _status_value(row.get("status")),
            "skip_item_review": skip_item_review,
            "config": job_config_dict(row),
        },
        "summary": {
            "total_files": len(items),
            "selected_files": selected_count,
            "redacted_selected_files": redacted_selected_count,
            "unredacted_selected_files": selected_count - redacted_selected_count,
            "review_confirmed_selected_files": review_confirmed_selected_count,
            "failed_selected_files": failed_selected_count,
            "detected_entities": selected_detected_entities,
            # Issue#280：选中件的人工补框页总数（完成度「N 自动 + M 人工」口径）。
            "manual_verified_selected_pages": manual_verified_selected_pages,
            "redaction_coverage": redacted_selected_count / selected_count if selected_count else 0,
            "delivery_status": delivery_status,
            "action_required_files": action_required_count,
            "action_required": action_required_count > 0,
            "blocking_files": action_required_count,
            "blocking": action_required_count > 0,
            "ready_for_delivery": selected_count > 0 and action_required_count == 0,
            "by_status": _count_by_status(selected_items),
            "zip_redacted_included_files": zip_included_count,
            "zip_redacted_skipped_files": len(zip_skipped),
            "visual_review_hint": selected_visual_review_issue_count > 0,
            "visual_review_issue_files": selected_visual_review_issue_files,
            "visual_review_issue_count": selected_visual_review_issue_count,
            "visual_review_issue_pages_count": selected_visual_review_issue_pages_count,
            "visual_review_issue_labels": selected_visual_review_issue_labels,
            "visual_review_by_issue": dict(sorted(selected_visual_review_by_issue.items())),
            "visual_evidence": _sorted_visual_evidence(selected_visual_evidence),
        },
        "redacted_zip": {
            "included_count": zip_included_count,
            "skipped_count": len(zip_skipped),
            "skipped": zip_skipped,
        },
        "files": report_files,
    }


REPORT_FILE_CSV_HEADERS = [
    "item_id", "file_id", "filename", "file_type", "file_size", "page_count",
    "status", "has_output", "review_confirmed", "ready_for_delivery",
    "entity_count", "blocking_reasons", "error",
]

ENTITY_CSV_HEADERS = [
    "file_id", "filename", "record_kind", "page", "type", "text",
    "source", "confidence", "start", "end", "x", "y", "width", "height", "selected",
]


def iter_report_file_rows(
    store: JobStore,
    job_id: str,
    selected_file_ids: list[str] | None = None,
):
    """逐 item 产出文件级明细行（CSV 友好扁平结构），内存 O(1)。

    与 build_export_report 的 per-file 字段同源（同一批 helper），供十万级
    job 的明细导出使用——评测场景"每个文件一行"的可分析数据。
    """
    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")
    skip_item_review = bool(row.get("skip_item_review"))
    selected = set(selected_file_ids) if selected_file_ids is not None else None

    for item in store.list_items(job_id):
        file_id = str(item["file_id"])
        if selected is not None and file_id not in selected:
            continue
        info, metadata_warning = _safe_file_info(file_id)
        has_output, redacted_skip_reason = _redacted_output_state(info)
        review_confirmed = _review_confirmed(item, has_output, skip_item_review)
        recognition_failed_pages = _recognition_failed_page_ids(item)
        manual_verified_pages = _manual_verified_pages_of(item)
        ready_for_delivery = _is_ready_for_delivery(
            item,
            has_output,
            review_confirmed,
            redacted_skip_reason,
            recognition_failed_pages,
        )
        blocking_reasons = _delivery_blocking_reasons(
            item,
            has_output,
            review_confirmed,
            redacted_skip_reason,
            recognition_failed_pages,
        )
        raw_file_type = info.get("file_type") if info else None
        yield {
            "item_id": item["id"],
            "file_id": file_id,
            "filename": (info or {}).get("original_filename") or item.get("filename") or "",
            "file_type": getattr(raw_file_type, "value", raw_file_type) or "",
            "file_size": int((info or {}).get("file_size") or 0),
            "page_count": _safe_int((info or {}).get("page_count")) or "",
            "status": _status_value(item.get("status")),
            "has_output": has_output,
            "review_confirmed": review_confirmed,
            "ready_for_delivery": ready_for_delivery,
            "entity_count": _safe_entity_count(info),
            "blocking_reasons": ";".join(blocking_reasons or []),
            # Issue#280：与 build_export_report 同源（同一批 helper）——人工补框警示
            # 只在无失败页时兜底，error 优先级与报告面一致。
            "error": item.get("error_message") or metadata_warning or (
                _failed_pages_export_warning(recognition_failed_pages)
            ) or _manual_pages_export_note(manual_verified_pages),
            "manual_verified_pages": manual_verified_pages,
        }


def iter_entity_rows(
    store: JobStore,
    job_id: str,
    selected_file_ids: list[str] | None = None,
):
    """逐条产出识别结果明细行（文本实体 + 视觉区域），内存 O(1)。"""
    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")
    selected = set(selected_file_ids) if selected_file_ids is not None else None

    for item in store.list_items(job_id):
        file_id = str(item["file_id"])
        if selected is not None and file_id not in selected:
            continue
        info, _warning = _safe_file_info(file_id)
        if not info:
            continue
        filename = info.get("original_filename") or ""
        for entity in info.get("entities") or []:
            if not isinstance(entity, dict):
                continue
            yield {
                "file_id": file_id,
                "filename": filename,
                "record_kind": "entity",
                "page": entity.get("page"),
                "type": entity.get("type"),
                "text": entity.get("text"),
                "source": entity.get("source"),
                "confidence": entity.get("confidence"),
                "start": entity.get("start"),
                "end": entity.get("end"),
            }
        for box in _iter_bounding_boxes(info):
            yield {
                "file_id": file_id,
                "filename": filename,
                "record_kind": "region",
                "page": box.get("page"),
                "type": box.get("type"),
                "text": box.get("text"),
                "source": box.get("source"),
                "confidence": box.get("confidence"),
                "x": box.get("x"),
                "y": box.get("y"),
                "width": box.get("width"),
                "height": box.get("height"),
                "selected": box.get("selected"),
            }


def update_draft(store: JobStore, job_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Update a draft job. Raises ValueError on errors."""
    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")
    if row["status"] != JobStatus.DRAFT.value:
        raise ConflictError("job config is locked")
    if not patch:
        return job_to_summary(row, store)
    _reject_batch_pseudonym(patch)
    _reject_batch_pseudonym(patch.get("config"))
    if not store.update_job_draft(job_id, patch):
        raise ValueError("nothing to update")
    store.touch_job_updated(job_id)
    row2 = store.get_job(job_id)
    if not row2:
        raise RuntimeError("internal invariant: row2 is unexpectedly missing")
    return job_to_summary(row2, store)


def add_item(store: JobStore, job_id: str, file_id: str, sort_order: int | None) -> dict[str, Any]:
    """Add an item to a draft job. Raises ValueError on errors."""
    from app.services.file_management_service import file_store

    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")
    if row["status"] not in (JobStatus.DRAFT.value,):
        raise ValueError("only draft jobs accept new items")
    if _is_structured_job(row):
        from app.services.structured_store import get_structured_store

        owner_id = str(row.get("owner_id") or "local_user")
        if not get_structured_store().get_dataset(file_id, owner_id=owner_id):
            raise NotFoundError("dataset not found")
        iid = store.add_item(job_id, file_id, sort_order=sort_order)
        store.touch_job_updated(job_id)
        ir = store.get_item(iid)
        if not ir:
            raise RuntimeError("internal invariant: ir is unexpectedly missing")
        return item_to_out(ir, owner_id=owner_id, job_id=job_id)
    validate_file_allowed_for_job_type(
        job_type=row["job_type"],
        file_info=file_store.get(file_id),
        file_id=file_id,
    )
    iid = store.add_item(job_id, file_id, sort_order=sort_order)
    store.touch_job_updated(job_id)
    ir = store.get_item(iid)
    if not ir:
        raise RuntimeError("internal invariant: ir is unexpectedly missing")
    return item_to_out(ir)


def submit_job(store: JobStore, job_id: str) -> dict[str, Any]:
    """Submit a job for processing. Raises ValueError on errors."""
    from app.services.file_management_service import file_store

    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")
    items = store.list_items(job_id)
    if not items:
        raise ValueError("no items to submit")
    # 提交口兜底：门控前建的存量 pseudonym 草稿在此拦截（改用其他方式后可提交）
    _reject_batch_pseudonym(job_config_dict(row))
    if _is_structured_job(row):
        from app.services.structured_service import get_or_create_policy, profile_dataset
        from app.services.structured_store import get_structured_store

        structured_store = get_structured_store()
        owner_id = str(row.get("owner_id") or "local_user")
        for it in items:
            dataset_id = str(it["file_id"])
            if not structured_store.get_dataset(dataset_id, owner_id=owner_id):
                raise NotFoundError(f"dataset not found: {dataset_id}")
            if not structured_store.get_profile(dataset_id, owner_id=owner_id):
                profile_dataset(dataset_id, owner_id=owner_id, store=structured_store)
            get_or_create_policy(dataset_id, owner_id=owner_id, store=structured_store)
    else:
        for it in items:
            validate_file_allowed_for_job_type(
                job_type=row["job_type"],
                file_info=file_store.get(str(it["file_id"])),
                file_id=str(it["file_id"]),
            )
    try:
        lock_job_config(store, job_id, row)
        store.submit_job(job_id)
    except ValueError:
        raise
    # 将所有 PENDING item 入队
    pending_items = [
        it for it in store.list_items(job_id)
        if it["status"] == JobItemStatus.PENDING.value
    ]
    if _is_structured_job(row):
        for it in pending_items:
            enqueue_task(
                "structured",
                job_id,
                it["id"],
                it["file_id"],
                meta={"priority_class": 0, "estimated_work_units": 1},
            )
    else:
        for it in sorted(pending_items, key=_recognition_queue_sort_key):
            meta = _recognition_queue_meta_for_item(it)
            logger.info(
                "submit_job enqueue recognition item=%s priority=%s work=%s",
                str(it["id"])[:8],
                meta.get("priority_class"),
                meta.get("estimated_work_units"),
            )
            enqueue_task("recognition", job_id, it["id"], it["file_id"], meta=meta)
    row2 = store.get_job(job_id)
    if not row2:
        raise RuntimeError("internal invariant: row2 is unexpectedly missing")
    return job_to_summary(row2, store)


def cancel_job(store: JobStore, job_id: str) -> dict[str, Any]:
    """Cancel a job. Raises ValueError if not found."""
    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")
    store.cancel_job(job_id)
    row2 = store.get_job(job_id)
    if not row2:
        raise RuntimeError("internal invariant: row2 is unexpectedly missing")
    return job_to_summary(row2, store)


def requeue_failed(store: JobStore, job_id: str) -> dict[str, Any]:
    """Re-queue all failed items. Raises ValueError on errors."""
    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")
    items = store.list_items(job_id)
    count = 0
    errors: list[str] = []
    for it in items:
        if it["status"] == JobItemStatus.FAILED.value:
            try:
                store.update_item_status(it["id"], JobItemStatus.PENDING)
                count += 1
            except InvalidStatusTransition as e:
                errors.append(str(e))
    if count == 0 and not errors:
        raise ConflictError("没有失败的项可以重新排队")
    if count == 0 and errors:
        raise ConflictError(f"状态转换失败: {'; '.join(errors)}")
    # 把 job 拉回可运行状态
    try:
        job_status = row["status"]
        if job_status in (JobStatus.FAILED.value, JobStatus.COMPLETED.value):
            store.update_job_status(job_id, JobStatus.QUEUED)
        elif job_status == JobStatus.CANCELLED.value:
            pass
    except InvalidStatusTransition:
        pass
    # 重新入队
    pending_items = [
        it for it in store.list_items(job_id)
        if it["status"] == JobItemStatus.PENDING.value
    ]
    if _is_structured_job(row):
        for it in pending_items:
            enqueue_task(
                "structured",
                job_id,
                it["id"],
                it["file_id"],
                meta={"priority_class": 0, "estimated_work_units": 1},
            )
    else:
        for it in sorted(pending_items, key=_recognition_queue_sort_key):
            enqueue_task(
                "recognition",
                job_id,
                it["id"],
                it["file_id"],
                meta=_recognition_queue_meta_for_item(it),
            )
    row2 = store.get_job(job_id)
    if not row2:
        raise RuntimeError("internal invariant: row2 is unexpectedly missing")
    return job_to_summary(row2, store)


async def delete_job(store: JobStore, job_id: str) -> dict[str, Any]:
    """Delete a job and detach its files. Raises ValueError on errors."""
    row = store.get_job(job_id)
    if not row:
        raise NotFoundError("job not found")
    if row["status"] not in DELETABLE_JOB_STATUSES:
        raise ConflictError("active jobs must be cancelled before deletion")

    items = store.list_items(job_id)
    try:
        store.delete_job(job_id)
    except KeyError:
        raise NotFoundError("job not found")
    # Issue#279 A5.1：事件日志随任务删除（fail-open，删除失败不阻断任务删除）。
    try:
        from app.services.page_event_log import delete_job_logs
        delete_job_logs(job_id)
    except Exception:  # noqa: BLE001
        logger.warning("page event logs cleanup failed for job %s", job_id, exc_info=True)
    detached_file_count = await detach_job_from_files(job_id, items)
    return {
        "id": job_id,
        "deleted": True,
        "deleted_item_count": len(items),
        "detached_file_count": detached_file_count,
    }


# ---------------------------------------------------------------------------
# Review operations
# ---------------------------------------------------------------------------

def get_review_draft(store: JobStore, job_id: str, item_id: str) -> dict[str, Any]:
    try:
        return _read_review_draft_fast(store, job_id, item_id)
    except sqlite3.OperationalError as exc:
        if not _is_retryable_sqlite_error(exc):
            raise
        logger.warning(
            "review draft read degraded for job %s item %s: %s",
            job_id,
            item_id,
            exc,
        )
        return _empty_review_draft_response(degraded=True)
    except KeyError:
        raise NotFoundError("item not found")


def get_agent_md_mapping(store: JobStore, job_id: str, item_id: str) -> dict[str, Any]:
    """供料批量（Issue#196）：item 的映射表草稿 + 已存决策就地套用。

    映射表本体在 file_store（agent_md_draft.mapping）；决策在 review draft
    （agent_md_decisions）。响应形状与单文件供料 mapping 端点同构（{items:[...]}），
    前端映射确认表两线共用同一数据契约。

    Issue#375 接线修复 + 审阅可见性（§3）：
      * 投影从 5 键放行到 8 键——action/page/note 随条目透出（「为什么没打」
        可见性）；local 旧草稿没有这三键 → 缺省 ``""``/``None``/``""``，旧字段
        （id/original_text/entity_type/replacement/excluded）形状不变。
      * ``agent_md_ledger_revisions``（账本修订）随决策一并就地套用，前端看到
        的映射表 = commit 将采用的确认后备账本视图。此处的套用是**展示态**
        （宽松：未知 id 跳过）；契约级校验只在 commit 的 apply_ledger（严格）。
      * ``run_summary`` 透出（引擎/各步耗时/自检轮次/条目数/spec_version）；
        local 旧草稿无 run_summary → None。
    """
    from app.services.agent_md_batch import load_draft
    from app.services.file_management_service import file_store

    job, item = get_job_and_item(store, job_id, item_id)
    if str(job.get("job_type") or "") != JobType.AGENT_BATCH.value:
        raise NotFoundError("not an agent_batch job")
    info = file_store.get(str(item["file_id"]))
    draft = load_draft(info)
    if draft is None:
        raise ConflictError("mapping not ready: recognition still running or failed")
    mapping = [
        {
            "id": str(m.get("id") or ""),
            "original_text": str(m.get("original_text") or ""),
            "entity_type": str(m.get("entity_type") or ""),
            "replacement": str(m.get("replacement") or ""),
            "excluded": bool(m.get("excluded")),
            # Issue#375：审计三件套透传；旧草稿缺键给中性缺省，形状对前端稳定
            "action": str(m.get("action") or ""),
            "page": m.get("page"),
            "note": str(m.get("note") or ""),
        }
        for m in draft.get("mapping") or []
    ]
    try:
        saved = store.get_item_review_draft(item_id) or {}
    except Exception:
        saved = {}
    by_id = {str(m["id"]): m for m in mapping}
    for d in saved.get("agent_md_decisions") or []:
        target = by_id.get(str(d.get("id")))
        if target is None:
            continue
        action = d.get("action")
        if action == "exclude":
            target["excluded"] = True
            target["action"] = "keep"  # 与 commit 的账本改判一致（exclude=保留原文）
        elif action == "keep":
            target["excluded"] = False
        elif action == "custom":
            target["replacement"] = str(d.get("replacement") or target["replacement"])
            target["excluded"] = False
    # 门⑥ Important-4：展示面与出稿面一致——用户在 decisions 里显式改判过的 id，
    # 案级 revisions 不再覆盖（commit 侧同口径 _drop_decided_revisions）。
    _decided_ids = {
        str(d.get("id")) for d in (saved.get("agent_md_decisions") or [])
        if isinstance(d, dict) and d.get("id")
    }
    for r in saved.get("agent_md_ledger_revisions") or []:
        target = by_id.get(str(r.get("id")))
        if target is None:
            continue
        if str(r.get("id")) in _decided_ids:
            continue
        action = r.get("action")
        if action not in ("mask", "pseudonym", "keep"):
            continue
        target["action"] = str(action)
        target["excluded"] = action == "keep"
        if action == "keep":
            target["replacement"] = ""
        else:
            rep = r.get("replacement")
            if isinstance(rep, str) and rep:
                target["replacement"] = rep
        note = r.get("note")
        if isinstance(note, str) and note:
            target["note"] = note
    run_summary = draft.get("run_summary")
    return {
        "items": mapping,
        "run_summary": run_summary if isinstance(run_summary, dict) else None,
    }


def get_agent_md_run_events(store: JobStore, job_id: str, item_id: str) -> dict[str, Any]:
    """供料 item 的过程事件流读取（Issue#375 §6.1/§6.2 任务详情时间线数据源）。

    **只读白名单事件**：读侧对每条记录重跑 ``validate_event``（与写入器同一契约），
    被篡改/越权字段的记录整条剥掉并计入 ``dropped``——纵深防御，即使存储文件被
    直接改写（quote/note/自由文本/PII 注入），响应也只会出现白名单位。

    响应形状::

        {"task_id": "<job>-<item>", "engine": str|None, "dropped": int,
         "events": [...], "summary": {pages, entries, replacements, rounds,
                                      review_pack, failed_code}}

    ``summary`` 由事件派生（固定摘要区「账本 N 条 · 自检 N 轮 · 复核包已生成」的
    数据源）：entries/replacements/rounds/pages 取最后一次出现；``review_pack``
    只在存在 package 段完成事件时为真（引擎今天不产复核包 → 恒 False，不许编造）；
    ``failed_code`` 取最后一条 run_failed 的机读码（失败三段式卡）。未产生任何
    运行（local 草稿/识别未跑）= 空事件流 + None 摘要，200 而非 404——轮询期间
    这是常态而非错误。
    """
    from app.services.agent_runtime.events import EVENT_SCHEMAS, RunEventStore, validate_event
    from app.services.agent_runtime.skill_engine import event_task_id

    get_job_and_item(store, job_id, item_id)  # item 必须属于该 job（跨 job 挂靠 → NotFound）

    engine: str | None = None
    try:
        from app.services.agent_md_batch import load_draft
        from app.services.file_management_service import file_store

        item = store.get_item(item_id) or {}
        info = file_store.get(str(item.get("file_id") or ""))
        draft = load_draft(info)
        rs = (draft or {}).get("run_summary")
        if isinstance(rs, dict) and isinstance(rs.get("engine"), str) and rs["engine"]:
            engine = str(rs["engine"])
    except Exception:  # noqa: BLE001 - 引擎标识是增强信息，草稿读不到不影响事件流
        engine = None

    raw = RunEventStore().read(event_task_id(job_id, item_id))
    events: list[dict[str, Any]] = []
    dropped = 0
    for rec in raw:
        if not isinstance(rec, dict):
            dropped += 1
            continue
        name = rec.get("event")
        fields = {k: v for k, v in rec.items() if k not in ("ts", "task_id", "event")}
        if (
            not isinstance(name, str)
            or name not in EVENT_SCHEMAS
            or validate_event(name, fields) is not None
        ):
            dropped += 1
            continue
        events.append(rec)

    summary = _summarize_run_events(events)
    return {
        "task_id": event_task_id(job_id, item_id),
        "engine": engine,
        "dropped": dropped,
        "events": events,
        "summary": summary,
    }


def _summarize_run_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """事件流 → 固定摘要（取最后一次出现的计数字段；轮次取 max；失败取最后机读码）。"""
    pages = entries = replacements = rounds = None
    failed_code: str | None = None
    review_pack = False
    for e in events:
        if not isinstance(e, dict):
            continue
        if isinstance(e.get("pages"), int) and e["pages"] > 0:
            pages = e["pages"]
        if isinstance(e.get("entries"), int) and e["entries"] >= 0:
            entries = e["entries"]
        if isinstance(e.get("replacements"), int) and e["replacements"] >= 0:
            replacements = e["replacements"]
        if isinstance(e.get("round"), int) and e["round"] >= 1:
            rounds = e["round"] if rounds is None else max(rounds, e["round"])
        if e.get("stage") == "package" and e.get("event") in ("stage_done", "run_done"):
            review_pack = True
        if e.get("event") == "run_failed" and isinstance(e.get("code"), str):
            failed_code = e["code"]
    return {
        "pages": pages,
        "entries": entries,
        "replacements": replacements,
        "rounds": rounds,
        "review_pack": review_pack,
        "failed_code": failed_code,
    }


def _drop_decided_revisions(revisions: list, decisions: list) -> list:
    """门⑥ I7：用户显式改判（decisions）优先——被用户操作过的条目不再被案级修订覆盖。"""
    decided = {
        str(d.get("id")) for d in (decisions or [])
        if isinstance(d, dict) and d.get("id")
    }
    return [
        r for r in (revisions or [])
        if isinstance(r, dict) and str(r.get("id") or "") not in decided
    ]


def save_review_draft(store: JobStore, job_id: str, item_id: str, payload: dict) -> dict[str, Any]:
    get_job_and_item(store, job_id, item_id)
    # 门⑥ C5：payload 未携带 agent_md_ledger_revisions 时保留草稿里已有的（案级通道
    # 维护的修订不能被 UI autosave 整份覆盖擦除）；payload 显式携带则以 payload 为准。
    merged = dict(payload or {})
    existing = store.get_item_review_draft(item_id) or {}
    if not merged.get("agent_md_ledger_revisions"):
        if existing.get("agent_md_ledger_revisions"):
            merged["agent_md_ledger_revisions"] = existing["agent_md_ledger_revisions"]
    # 门⑥ Minor-6：同机制保护 decisions——autosave 只带当前会话 edits，切文件返回后
    # payload decisions 为空会清掉已存决策（#375 既有问题，与本修复同机制）。
    if not merged.get("agent_md_decisions") and existing.get("agent_md_decisions"):
        merged["agent_md_decisions"] = existing["agent_md_decisions"]
    store.save_item_review_draft(item_id, merged)
    store.touch_job_updated(job_id)
    return review_draft_response(store, item_id)


def approve_review(store: JobStore, job_id: str, item_id: str, reviewer: str = "local") -> dict[str, Any]:
    """Approve an item review and enqueue redaction. Raises ValueError on errors."""
    get_job_and_item(store, job_id, item_id)
    try:
        store.approve_item_review(item_id, reviewer=reviewer)
    except ValueError:
        raise
    ir = store.get_item(item_id)
    if not ir:
        raise RuntimeError("internal invariant: ir is unexpectedly missing")
    store.touch_job_updated(job_id)
    refresh_job_status(store, job_id)
    # 触发匿名化任务
    enqueue_task("redaction", job_id, item_id, ir["file_id"])
    return item_to_out(ir)


async def reject_review(store: JobStore, job_id: str, item_id: str, reviewer: str = "local") -> dict[str, Any]:
    """Reject an item review and re-enqueue recognition. Raises ValueError on errors."""
    from app.services.agent_md_batch import AGENT_MD_DRAFT_KEY
    from app.services.file_management_service import _file_store_lock, file_store

    job, _item = get_job_and_item(store, job_id, item_id)
    try:
        store.reject_item_review(item_id, reviewer=reviewer)
    except ValueError:
        raise
    ir = store.get_item(item_id)
    if not ir:
        raise RuntimeError("internal invariant: ir is unexpectedly missing")
    # 供料件（Issue#196）：reject 语义 = 重识别——清掉映射草稿，否则工人幂等短路
    # 会原样送回 AWAITING_REVIEW，reject 成为空转。
    if str(job.get("job_type") or "") == JobType.AGENT_BATCH.value:
        # 门⑥ I3：与其余 agent RMW 同锁——不持锁可与在飞 stage1 写互相覆盖
        async with _file_store_lock:
            info = file_store.get(str(ir["file_id"]))
            if isinstance(info, dict) and info.get(AGENT_MD_DRAFT_KEY):
                info.pop(AGENT_MD_DRAFT_KEY, None)
                file_store.set(str(ir["file_id"]), info)
    store.touch_job_updated(job_id)
    refresh_job_status(store, job_id)
    enqueue_task("recognition", job_id, item_id, ir["file_id"])
    return item_to_out(ir)


async def seed_file_store_from_draft_payload(file_id: str, draft: dict) -> None:
    """Push a saved review draft into the file store so the async redaction
    worker (which reads recognized regions from the file store) honours the
    reviewer's edits. No-op when the item has no draft (un-opened files keep
    their recognized regions).

    Issue#194：升为公开名——单文件打码提交（submit_single_redaction）把前端
    确认后的实体从同一入口 seed 进 file_store；旧名保留为别名兼容既有调用
    （test_bulk_confirm 等按旧名 monkeypatch 的判据不受影响）。
    """
    from app.services.file_management_service import _file_store_lock, file_store

    entities = draft.get("entities")
    boxes = draft.get("bounding_boxes")
    if not entities and not boxes:
        return
    async with _file_store_lock:
        info = file_store.get(file_id)
        if not isinstance(info, dict):
            return
        if entities is not None:
            info["entities"] = to_jsonable(entities)
        if boxes is not None:
            # The redaction worker accepts a flat list of box dicts directly.
            info["bounding_boxes"] = to_jsonable(boxes)
        file_store.set(file_id, info)


# 旧名别名：既有调用面（commit_all_reviews / 批量线）与测试 monkeypatch 不动。
_seed_file_store_from_draft_payload = seed_file_store_from_draft_payload


async def commit_all_reviews(
    store: JobStore, job_id: str, reviewer: str = "local"
) -> dict[str, Any]:
    """Batch one-click confirm: approve every awaiting-review item in a job at once.

    Scale path（万级 job）: drafts are fetched in one query, approval is one
    bulk transaction（per-item approve + per-item job-status refresh 在 6000+
    条时是分钟级 O(N²)）, then items are enqueued for async redaction so the
    worker pool honours JOB_CONCURRENCY. Items whose review was edited use
    their draft; un-opened items keep recognized regions.
    """
    job = store.get_job(job_id)
    if not job:
        raise NotFoundError("job not found")

    # 供料批量（Issue#196）：一键确认走映射表渲染路径（同步串行、无 redaction 入队）。
    if str(job.get("job_type") or "") == JobType.AGENT_BATCH.value:
        return await commit_all_agent_md_reviews(store, job_id, reviewer=reviewer)

    awaiting = [
        it
        for it in store.list_items(job_id)
        if it["status"] == JobItemStatus.AWAITING_REVIEW.value
    ]
    if not awaiting:
        return {"job_id": job_id, "total_awaiting": 0, "confirmed": 0, "failed": []}

    awaiting_ids = [it["id"] for it in awaiting]
    awaiting_id_set = set(awaiting_ids)

    failed: list[dict[str, Any]] = []
    try:
        drafts = store.list_item_review_drafts(job_id)
    except Exception:
        logger.exception("commit_all_reviews: draft prefetch failed for job %s", job_id[:8])
        drafts = {}
    for item_id, (file_id, draft) in drafts.items():
        if item_id not in awaiting_id_set:
            continue
        try:
            await _seed_file_store_from_draft_payload(file_id, draft)
        except Exception as exc:  # draft seeding must not abort the batch
            logger.warning("commit_all_reviews: draft seed failed for %s: %s", item_id[:8], exc)

    approved = store.approve_items_review_bulk(awaiting_ids, reviewer=reviewer)
    approved_ids = {item_id for item_id, _ in approved}
    for item_id in awaiting_ids:
        if item_id not in approved_ids:
            failed.append({"item_id": item_id, "error": "not approvable (status changed)"})

    for item_id, file_id in approved:
        enqueue_task("redaction", job_id, item_id, file_id)

    store.touch_job_updated(job_id)
    refresh_job_status(store, job_id)
    return {
        "job_id": job_id,
        "total_awaiting": len(awaiting),
        "confirmed": len(approved),
        "failed": failed,
    }


async def commit_agent_md_review(
    store: JobStore,
    job: dict[str, Any],
    item: dict[str, Any],
    decisions: list,
    *,
    ledger_revisions: list | None = None,
    reviewer: str = "local",
) -> dict[str, Any]:
    """供料批量确认（Issue#196）：应用映射决策 → 渲染三产物 → file_store 登记 → COMPLETED。

    Issue#375：skill 草稿改判走「修订账本 → 重跑库化 apply_ledger」（``ledger_revisions``
    为账本修订通道，decisions 语义不变）；校验不过 = 显式失败不产出。
    失败打回 AWAITING_REVIEW 带 error_message（可改后重提），与 Redactor 路径语义对齐；
    草稿缺失（如识别段未跑完）同样打回，由用户重跑识别修复。
    """
    _assert_case_unify_ready(store, job)
    from app.services.agent_md_batch import commit_agent_md_item
    from app.services.file_management_service import _file_store_lock, file_store

    file_id = str(item["file_id"])
    async with _file_store_lock:
        file_info = file_store.get(file_id)
    if not file_info:
        # 门⑥ I1：同状态迁移是 no-op，error_message 须走 #199 权威载体
        store.set_item_error_message(item["id"], "file not found")
        refresh_job_status(store, str(job["id"]))
        raise NotFoundError("file not found")

    try:
        patch = commit_agent_md_item(file_info, decisions, ledger_revisions=ledger_revisions)
    except Exception as exc:
        logger.error("agent_md commit failed for item %s: %s", item["id"][:8], exc)
        store.set_item_error_message(item["id"], str(exc)[:500])
        refresh_job_status(store, str(job["id"]))
        raise ValidationError(f"agent_md commit failed: {exc}") from exc

    async with _file_store_lock:
        info = file_store.get(file_id) or dict(file_info)
        info.update(patch)
        # 决策留痕：audit 需要时可在 review_draft 查（complete_item_review 会清草稿，
        # 故把决策摘要落 file_store；不含原文，只含 id/action 计数）
        info["agent_md_commit_meta"] = {
            "decisions_count": len(decisions or []),
            "excluded": sum(1 for d in (decisions or []) if d.get("action") == "exclude"),
            "custom": sum(1 for d in (decisions or []) if d.get("action") == "custom"),
            # Issue#375：账本修订条数（审计摘要口径补全；修订明细仍在 review_draft/run 目录）
            "ledger_revisions": len(ledger_revisions or []),
        }
        file_store.set(file_id, info)

    store.complete_item_review(item["id"], reviewer=reviewer)
    store.touch_job_updated(str(job["id"]))
    refresh_job_status(store, str(job["id"]))
    item_done = store.get_item(item["id"])
    if not item_done:
        raise RuntimeError("internal invariant: item_done is unexpectedly missing")
    return item_to_out(item_done)


def _assert_case_unify_ready(store, job: dict[str, Any]) -> None:
    """案级归一确认闸（Issue#403 D8/失败语义）：未处置建议或规则层失败 → 409。

    规则层未跑（如单文件案/历史 job）不拦（零回归）；显式失败用 AppError 让
    jobs API 层映射 409 + 机读 code。
    """
    from app.services.case_unify_orchestrator import _job_config, ensure_rule_stage
    from app.services.case_unify_service import load_case_state, pending_suggestion_count

    if str(job.get("job_type") or "") == "agent_batch":
        from app.services.case_unify_orchestrator import CaseUnifyError

        # 门⑥五审 C1：识别未收口时禁止确认——部分账本先跑归一，已完成件将永远拿不到
        # 案级修订（_write_item_revisions 只写 AWAITING_REVIEW），会静默产出跨文件不一致。
        busy = {
            JobItemStatus.PENDING.value, JobItemStatus.QUEUED.value,
            JobItemStatus.PROCESSING.value, JobItemStatus.PARSING.value,
            JobItemStatus.NER.value, JobItemStatus.VISION.value,
            JobItemStatus.REDACTING.value, JobItemStatus.REVIEW_APPROVED.value,
        }
        unsettled = [it for it in store.list_items(str(job.get("id") or ""))
                     if str(it.get("status")) in busy]
        if unsettled:
            raise AppError(
                status_code=409,
                error_code="CASE_NOT_SETTLED",
                message=f"仍有 {len(unsettled)} 个文件在识别中——全部文件就绪后才能整案确认（案级归一需要全案账本）",
            )
        try:
            ensure_rule_stage(store, job)  # C1 兜底：refresh 钩子未跑（如历史 job）时补跑
        except CaseUnifyError as exc:
            # Important-6：规则层失败必须是 409 机读码（此前首请求 500、重试才 409）
            raise AppError(
                status_code=409,
                error_code="CASE_UNIFY_FAILED",
                message=f"案级归一规则层失败，未出稿：{exc}",
            ) from exc
    state = load_case_state(_job_config(job))
    if not state:
        return
    if state.get("status") == "failed":
        raise AppError(
            status_code=409,
            error_code="CASE_UNIFY_FAILED",
            message=state.get("error") or "案级归一规则层失败，未出稿（请重跑案级归一）",
        )
    pending = pending_suggestion_count(state)
    if pending:
        raise AppError(
            status_code=409,
            error_code="CASE_SUGGESTIONS_PENDING",
            message=f"存在 {pending} 条未处置的案级别名建议，请先逐条确认或驳回",
        )


async def commit_all_agent_md_reviews(
    store: JobStore, job_id: str, reviewer: str = "local"
) -> dict[str, Any]:
    """供料批量一键确认（Issue#196）：逐份按草稿决策渲染产物；响应形状与通用路径一致。

    渲染是 CPU 毫秒级，直接同步串行（万级供料批不受 JOB_CONCURRENCY 影响——
    供料批次天然是文档级，几千份的渲染仍在秒级）；单份失败记入 failed 不中断。
    重复调用幂等：已 COMPLETED 的件不在 awaiting 列表里，不会被二次渲染。
    """
    from app.services.agent_md_batch import commit_agent_md_item
    from app.services.file_management_service import _file_store_lock, file_store

    job = store.get_job(job_id)
    if not job:
        raise NotFoundError("job not found")
    _assert_case_unify_ready(store, job)
    awaiting = [
        it for it in store.list_items(job_id)
        if it["status"] == JobItemStatus.AWAITING_REVIEW.value
    ]
    if not awaiting:
        return {"job_id": job_id, "total_awaiting": 0, "confirmed": 0, "failed": []}

    try:
        drafts = store.list_item_review_drafts(job_id)
    except Exception:
        logger.exception("commit_all_agent_md_reviews: draft prefetch failed for job %s", job_id[:8])
        drafts = {}

    confirmed = 0
    failed: list[dict[str, Any]] = []
    for item in awaiting:
        item_id = str(item["id"])
        try:
            _file_id, draft = drafts.get(item_id, (item.get("file_id"), {}))
            decisions = (draft or {}).get("agent_md_decisions") or []
            revisions = _drop_decided_revisions(
                (draft or {}).get("agent_md_ledger_revisions") or [], decisions,
            )
            async with _file_store_lock:
                file_info = file_store.get(str(item["file_id"]))
            if not file_info:
                raise ValueError("file not found")
            patch = commit_agent_md_item(file_info, decisions, ledger_revisions=revisions)
            async with _file_store_lock:
                info = file_store.get(str(item["file_id"])) or dict(file_info)
                info.update(patch)
                # 门⑥ M5：一键确认与单件 confirm 同留痕（决策计数摘要，不含原文）
                info["agent_md_commit_meta"] = {
                    "decisions_count": len(decisions or []),
                    "excluded": sum(1 for d in (decisions or []) if d.get("action") == "exclude"),
                    "custom": sum(1 for d in (decisions or []) if d.get("action") == "custom"),
                    # Issue#375：账本修订条数（与单件 confirm 同口径）
                    "ledger_revisions": len(revisions or []),
                }
                file_store.set(str(item["file_id"]), info)
            store.complete_item_review(item_id, reviewer=reviewer)
            confirmed += 1
        except Exception as exc:
            logger.warning("commit_all_agent_md_reviews: item %s failed: %s", item_id[:8], exc)
            # 门⑥ I1：同状态迁移是 no-op，走 set_item_error_message（#199 载体）
            try:
                store.set_item_error_message(item_id, str(exc)[:500])
            except (KeyError, ValueError):
                pass
            failed.append({"item_id": item_id, "error": str(exc)[:200]})

    store.touch_job_updated(job_id)
    refresh_job_status(store, job_id)
    return {
        "job_id": job_id,
        "total_awaiting": len(awaiting),
        "confirmed": confirmed,
        "failed": failed,
    }


async def commit_review(
    store: JobStore,
    job_id: str,
    item_id: str,
    entities: list,
    bounding_boxes: list,
    payload: dict,
    reviewer: str = "local",
) -> dict[str, Any]:
    """
    Commit item review: save draft, run redaction, update file_store.
    Raises ValueError on errors.
    """
    from app.services.file_management_service import _file_store_lock, file_store
    from app.services.redactor import Redactor

    job, item = get_job_and_item(store, job_id, item_id)
    if item["status"] in (JobItemStatus.CANCELLED.value, JobItemStatus.FAILED.value):
        raise ValidationError(f"item not committable: {item['status']}")
    if item["status"] == JobItemStatus.COMPLETED.value:
        return item_to_out(item)

    # 门⑥ C5：payload 未带 revisions 时保留草稿里已有的（UI 单条确认不传 revisions）
    merged_payload = dict(payload or {})
    if not merged_payload.get("agent_md_ledger_revisions"):
        existing = store.get_item_review_draft(item_id) or {}
        if existing.get("agent_md_ledger_revisions"):
            merged_payload["agent_md_ledger_revisions"] = existing["agent_md_ledger_revisions"]
    store.save_item_review_draft(item_id, merged_payload)
    if item["status"] == JobItemStatus.PENDING.value:
        store.update_item_status(item_id, JobItemStatus.AWAITING_REVIEW)

    # 供料批量（Issue#196）：确认对象是映射表，渲染三产物替代 Redactor；
    # 渲染为 CPU 毫秒级同步完成，不经 redacting 态、不入队 redaction。
    # Issue#375：账本修订（agent_md_ledger_revisions）随决策一并传入——skill 草稿
    # 按确认后备账本重跑 apply_ledger（改判=修订账本，零模型调用）。
    if str(job.get("job_type") or "") == JobType.AGENT_BATCH.value:
        decisions = merged_payload.get("agent_md_decisions") or []
        revisions = _drop_decided_revisions(
            merged_payload.get("agent_md_ledger_revisions") or [], decisions,
        )
        return await commit_agent_md_review(
            store, job, item,
            decisions,
            ledger_revisions=revisions,
            reviewer=reviewer,
        )

    store.mark_item_redacting(item_id)
    store.touch_job_updated(job_id)
    refresh_job_status(store, job_id)

    async with _file_store_lock:
        file_info = file_store.get(item["file_id"])
    if not file_info:
        store.update_item_status(item_id, JobItemStatus.AWAITING_REVIEW, error_message="file not found")
        refresh_job_status(store, job_id)
        raise NotFoundError("file not found")

    config = build_redaction_config(job)
    # 化名模式：批量导出同样按租户注入词池，保证与单文件流程同一套化名
    _job_owner = str(job.get("owner_id") or file_info.get("owner_id") or "local_user")
    if config.replacement_mode == ReplacementMode.PSEUDONYM and not config.word_pools:
        from app.services import word_pool_service

        config.word_pools = word_pool_service.load_word_pools(owner_id=_job_owner)

    try:
        redactor = Redactor()
        result = await redactor.redact(
            file_info=file_info,
            entities=entities,
            bounding_boxes=bounding_boxes,
            config=config,
        )
        async with _file_store_lock:
            info = file_store.get(item["file_id"])
            if info is None:
                info = dict(file_info)
            info["output_path"] = result["output_path"]
            info["entity_map"] = result.get("entity_map", {})
            info["redacted_count"] = int(result.get("redacted_count", 0))
            info["entities"] = to_jsonable(entities)
            info["bounding_boxes"] = group_boxes_by_page(bounding_boxes)
            file_store.set(item["file_id"], info)

        store.complete_item_review(item_id, reviewer=reviewer)
        store.touch_job_updated(job_id)
        refresh_job_status(store, job_id)
    except Exception as exc:
        import traceback
        logger.error("commit_review Exception for item %s: %s\n%s", item_id, str(exc), traceback.format_exc())
        try:
            store.update_item_status(item_id, JobItemStatus.AWAITING_REVIEW, error_message=str(exc))
        except Exception:
            store.update_item_status(item_id, JobItemStatus.FAILED, error_message=str(exc))
        store.touch_job_updated(job_id)
        refresh_job_status(store, job_id)
        raise

    item_done = store.get_item(item_id)
    if not item_done:
        raise RuntimeError("internal invariant: item_done is unexpectedly missing")
    return item_to_out(item_done)
