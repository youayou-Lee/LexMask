"""
Batch job API: draft creation, queue submission, review draft persistence, and review commit.

Thin routing layer — business logic lives in
app.services.job_management_service.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from starlette.responses import StreamingResponse

import app.services.job_management_service as _jms
import app.services.single_task_service as _sts
from app.core.audit import audit_log
from app.core.auth import require_auth, require_bulk_confirm
from app.core.errors import AppError
from app.models.errors import ConflictError, NotFoundError, ValidationError
from app.models.job_schemas import ItemExportRequest, ManualVerifyRequest, SubsetPreviewRequest
from app.models.schemas import (
    BatchDetailsBody,
    BatchDetailsResponse,
    JobCreateBody,
    JobDeleteResponse,
    JobDetailResponse,
    JobExportReportResponse,
    JobItemResponse,
    JobListResponse,
    JobResponse,
    JobUpdateBody,
    ReviewCommitBody,
    ReviewDraftBody,
    ReviewDraftResponse,
)
from app.models.single_task_schemas import SingleRedactBody, SingleRedactResult
from app.services import (
    file_operations,
    page_manual_service,
    page_retry_service,
    page_status_service,
    partial_export_service,
    subset_preview_service,
)
from app.services.job_store import JobItemStatus, JobStatus, JobStore, get_job_store

router = APIRouter(prefix="/jobs", tags=["batch jobs"])


def _sorted_recognition_pages(performance: dict[str, Any]) -> list[dict[str, Any]]:
    recognition = performance.get("recognition")
    if not isinstance(recognition, dict):
        return []
    pages = recognition.get("pages")
    if isinstance(pages, list):
        return [p for p in pages if isinstance(p, dict)]
    if not isinstance(pages, dict):
        return []

    def page_key(item: tuple[str, Any]) -> int:
        value = item[1]
        raw_page = value.get("page", item[0]) if isinstance(value, dict) else item[0]
        try:
            return int(raw_page)
        except (TypeError, ValueError):
            return 0

    sorted_pages: list[dict[str, Any]] = []
    for key, value in sorted(pages.items(), key=page_key):
        if not isinstance(value, dict):
            continue
        page = dict(value)
        page.setdefault("page", page_key((key, value)))
        sorted_pages.append(page)
    return sorted_pages


def _sum_page_durations_ms(pages: list[dict[str, Any]]) -> int:
    total = 0
    for page in pages:
        if not isinstance(page, dict):
            continue
        try:
            total += int(page.get("duration_ms") or 0)
        except (TypeError, ValueError):
            continue
    return total


def _duration_aliases(performance: dict[str, Any]) -> dict[str, Any]:
    recognition = performance.get("recognition") if isinstance(performance.get("recognition"), dict) else {}
    redaction = performance.get("redaction") if isinstance(performance.get("redaction"), dict) else {}
    queue = performance.get("queue") if isinstance(performance.get("queue"), dict) else {}
    queue_wait = recognition.get("queue_wait_ms") if isinstance(recognition, dict) else None
    if queue_wait is None and isinstance(queue, dict):
        queue_wait = queue.get("last_wait_ms")
    recognition_pages = _sorted_recognition_pages(performance)
    page_duration_sum_ms = _sum_page_durations_ms(recognition_pages)
    recognition_duration_ms = recognition.get("duration_ms") if isinstance(recognition, dict) else None
    recognition_wall_ms = recognition.get("vision_ms") if isinstance(recognition, dict) else None
    if not isinstance(recognition_wall_ms, (int, float)) or recognition_wall_ms <= 0:
        recognition_wall_ms = recognition_duration_ms
    parallelism_ratio = None
    if (
        isinstance(recognition_wall_ms, (int, float))
        and recognition_wall_ms > 0
        and page_duration_sum_ms > 0
    ):
        parallelism_ratio = round(page_duration_sum_ms / recognition_wall_ms, 2)
    return {
        "queue_wait_ms": queue_wait,
        "recognition_duration_ms": recognition_duration_ms,
        "redaction_duration_ms": redaction.get("duration_ms") if isinstance(redaction, dict) else None,
        "recognition_pages": recognition_pages,
        "recognition_page_concurrency": recognition.get("page_concurrency") if isinstance(recognition, dict) else None,
        "recognition_page_concurrency_configured": (
            recognition.get("page_concurrency_configured") if isinstance(recognition, dict) else None
        ),
        "recognition_page_duration_sum_ms": page_duration_sum_ms or None,
        "recognition_parallelism_ratio": parallelism_ratio,
    }


def _enrich_job_detail_with_performance(detail: dict[str, Any], store: JobStore) -> dict[str, Any]:
    job_id = str(detail.get("id") or "")
    if not job_id:
        return detail
    try:
        performance_by_item = store.get_item_performance_map(job_id)
    except Exception:
        logger.debug("unable to load job performance diagnostics for job %s", job_id, exc_info=True)
        return detail
    for item in detail.get("items") or []:
        if not isinstance(item, dict):
            continue
        performance = performance_by_item.get(str(item.get("id"))) or {}
        item["performance"] = performance
        item.update(_duration_aliases(performance))
    return detail


@router.post("", response_model=JobResponse)
async def create_job(
    body: JobCreateBody,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    try:
        result = _jms.create_job(
            store=store,
            job_type_str=body.job_type,
            title=body.title,
            config=body.config,
            skip_item_review=body.skip_item_review,
            priority=0,
            owner_id=owner_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    audit_log("create", "job", result["id"])
    return result


@router.get("", response_model=JobListResponse)
async def list_jobs(
    job_type: str | None = Query(None),
    status: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    try:
        return _jms.list_jobs(store, job_type, page, page_size, status, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/batch-details", response_model=BatchDetailsResponse)
async def batch_job_details(
    body: BatchDetailsBody,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """Return full details for multiple jobs in a single request.

    Unknown IDs are silently skipped (no 404). Duplicates are deduplicated.
    """
    unique_ids = list(dict.fromkeys(body.ids))  # deduplicate, preserve order
    results: list[dict[str, Any]] = []
    for jid in unique_ids:
        try:
            detail = _jms.get_job_detail(store, jid, owner_id=owner_id)
            results.append(_enrich_job_detail_with_performance(detail, store))
        except ValueError:
            # Job not found — skip silently
            continue
    return {"jobs": results}


@router.put("/{job_id}", response_model=JobResponse)
async def update_job_draft(
    job_id: str,
    body: JobUpdateBody,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    patch = body.model_dump(exclude_unset=True)
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return _jms.update_draft(store, job_id, patch)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/{job_id}", response_model=JobDetailResponse)
async def get_job_detail(
    job_id: str,
    performance: bool = Query(
        True,
        description="false=轻量模式（不带每文件性能数据）。万级任务全量载荷可达 38MB，"
        "向导恢复/轮询只需 items 的状态字段。",
    ),
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    try:
        detail = _jms.get_job_detail(store, job_id, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if not performance:
        for item in detail.get("items") or []:
            if isinstance(item, dict):
                item.pop("performance", None)
        return detail
    return _enrich_job_detail_with_performance(detail, store)


@router.get("/{job_id}/export-report", response_model=JobExportReportResponse)
async def get_job_export_report(
    job_id: str,
    file_ids: list[str] | None = Query(
        None,
        description=(
            "Optional repeated file id filter. When omitted, the report selects every file in the job. "
            "The response still includes all job files; use files[].selected_for_export and files[].delivery_status "
            "to distinguish selected, actionable, and not_selected files."
        ),
    ),
    summary_only: bool = Query(
        False,
        description="True 时只返回聚合汇总（files 为空数组）——十万级 item 的 job 请用它 + 明细 CSV 导出。",
    ),
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    _jms.assert_job_owner(store.get_job(job_id), owner_id)
    if file_ids is not None:
        unique_file_ids = list(dict.fromkeys(file_ids))
        if not store.get_job(job_id):
            raise HTTPException(status_code=404, detail="job not found")
        job_file_ids = {str(item["file_id"]) for item in store.list_items(job_id)}
        missing_from_job = [file_id for file_id in unique_file_ids if file_id not in job_file_ids]
        if missing_from_job:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "export report file selection does not belong to the job",
                    "missing": missing_from_job,
                },
            )
        file_ids = unique_file_ids
    try:
        return _jms.build_export_report(
            store, job_id, selected_file_ids=file_ids, include_files=not summary_only
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{job_id}/export-data", status_code=202)
async def export_job_data(
    job_id: str,
    file_ids: list[str] | None = Body(None, embed=True),
    include_entities: bool = Body(True, embed=True),
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """异步导出批量结果明细：summary.json + files-partNN.csv (+ entities-partNN.csv)。

    进度与下载复用 /files/batch/export/{export_id}(/volumes/{name}) 端点。
    """
    row = store.get_job(job_id)
    _jms.assert_job_owner(row, owner_id)
    if not row:
        raise HTTPException(status_code=404, detail="job not found")
    import app.services.export_service as _export

    task = _export.export_task_manager.submit(
        owner_id=owner_id,
        kind="job_data",
        runner=_export.make_job_data_runner(store, job_id, file_ids, include_entities),
        title=f"job_data_{job_id[:8]}",
    )
    audit_log("export", "job_data", task.export_id, detail={"job_id": job_id})
    return task.public()


# ---------------------------------------------------------------------------
# Issue#257 一期：页级韧性（页状态投影 / 部分导出 / 导出记录）
# ---------------------------------------------------------------------------


def _require_item(
    store: JobStore, job_id: str, item_id: str, owner_id: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """job 归属 + item 归属校验；一律 404（不泄露"存在但不是你的"）。"""
    job = store.get_job(job_id)
    try:
        _jms.assert_job_owner(job, owner_id)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="job not found")
    item = store.get_item(item_id)
    if not item or str(item.get("job_id") or "") != str(job_id):
        raise HTTPException(status_code=404, detail="item not found")
    return job or {}, item


def _job_config_of(job: dict[str, Any]) -> dict[str, Any]:
    """job 行的 config_json → dict（坏 JSON 回落空 dict，不阻断导出）。"""
    raw = job.get("config_json") if isinstance(job, dict) else None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _redactable_pages_of(file_info: dict[str, Any] | None) -> set[int]:
    """框账里「已选框都能落到本页」的页集合（已迁至 partial_export_service，
    保留薄包装兼容既有 import 面——框账口径唯一出处 = 服务层，防口径分裂）。"""
    return partial_export_service.redactable_pages_of(file_info)


def _boxes_pages_of(file_info: dict[str, Any] | None) -> set[int]:
    """框账里有条目的页号集合（已迁至 partial_export_service，同上）。"""
    return partial_export_service.boxes_pages_of(file_info)


def _load_file_info(file_id: Any) -> dict[str, Any] | None:
    if not file_id:
        return None
    try:
        info = file_operations.get_file_info(str(file_id))
    except Exception:  # noqa: BLE001 - 文件元数据读取失败按"文件不可用"处理
        logger.warning("unable to load file info for %s", file_id, exc_info=True)
        return None
    return info if isinstance(info, dict) else None


@router.get("/items/by-file/{file_id}")
async def get_item_ref_by_file(
    file_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """按文件反查所属 job/item（Issue#257 单文件页格的解析链兜底）。

    单文件任务在识别完成后，前端 provider 账本条目会被清理、草稿也可能缺
    ``taskJobId``；没有这条兜底，刷新后页格就永久解析不出 job/item。
    """
    ref = store.find_item_ref_by_file_id(file_id, owner_id=owner_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="item not found")
    return ref


@router.get("/{job_id}/items/{item_id}/page-status")
async def get_item_page_status(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """页格矩阵/选页器的数据源：每页 success/failed/pending 三态 + 失败原因。

    单独端点而非塞进 job detail：150 页卷 × 每页一张卡的详情接口已经到 38MB 量级
    （轻量 `?performance=false` 就是为这个加的），页格要高频轮询，必须是独立小响应。
    """
    _, item = _require_item(store, job_id, item_id, owner_id)
    file_info = _load_file_info(item.get("file_id"))
    if file_info is None:
        raise HTTPException(status_code=404, detail="file not found")
    return page_status_service.build_page_status(item, file_info)


@router.post("/{job_id}/items/{item_id}/export", status_code=202)
async def export_item(
    job_id: str,
    item_id: str,
    body: ItemExportRequest,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """统一 item 级导出（Issue#278）：完整导出与选页导出同一条链。

    * ``kind="partial"``：切页重渲染（快照包），``pages`` 必填；
    * ``kind="full"``：主产物直取/结构级切页（成品包），缺省 = 全部可导出页
      （自动成功页 ∪ 人工补框页），失败页永不进包（#199）。
    产物 = 一个包（脱敏 PDF + manifest.json + 可选 说明.txt），异步任务走
    /files/batch/export 下载。
    """
    job, item = _require_item(store, job_id, item_id, owner_id)
    file_info = _load_file_info(item.get("file_id"))
    if file_info is None:
        raise HTTPException(status_code=404, detail="file not found")

    try:
        # Issue#280（r2 F-I3）同源口径：准入白名单（exportable_page_numbers = auto ∪
        # manual − failed）的唯一出处是统一导出服务内的 validate_export_pages，
        # 端点不再各自拼口径。
        config = partial_export_service.config_from_job_config(_job_config_of(job))
        task = await partial_export_service.submit_item_export(
            owner_id=owner_id,
            store=store,
            job_row=job,
            item_row=item,
            file_info=file_info,
            config=config,
            kind=body.kind,
            pages=body.pages,
            include_summary=body.include_summary,
            bounding_boxes=body.bounding_boxes,
        )
    except partial_export_service.PartialExportError as exc:
        # 409 = 可重试、需要用户动作（主产物未就绪 / 无可导出页）；参数错误 = 400。
        # 走 AppError 的统一信封：前端按 error_code 路由文案，message 是人话。
        raise AppError(
            status_code=409
            if exc.code in {"export_not_ready", "export_no_pages", "failed_pages_ack_required"}
            else 400,
            error_code=exc.code,
            message=exc.message or exc.code,
            detail=exc.detail,
        )

    audit_log(
        "export",
        "item_export",
        task.export_id,
        detail={
            "job_id": job_id,
            "item_id": item_id,
            "kind": body.kind,
            "pages": body.pages,
            "include_summary": body.include_summary,
        },
    )
    return task.public()


_SUBSET_PREVIEW_REJECT_STATUSES = frozenset(
    {
        # Issue#330 门⑥ 必修：全卷成品已存在或即将覆盖 ⇒ 子集预览一律拒。
        JobItemStatus.COMPLETED.value,
        JobItemStatus.REVIEW_APPROVED.value,
        JobItemStatus.REDACTING.value,
        JobItemStatus.CANCELLED.value,
    }
)


@router.post("/{job_id}/items/{item_id}/subset-preview")
async def create_item_subset_preview(
    job_id: str,
    item_id: str,
    body: SubsetPreviewRequest,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """Issue#325：对「已处理页」生成子集预览打码产物。

    识别运行中即可调用（不迁移 item/job 状态、不写主产物）；产物走
    ``preview_output_path``，页集合与框账快照只读 file_store。

    Issue#330 门⑥ 必修：终态一律拒（409）——全卷成品已存在/即将覆盖时再造预览，
    产物没有任何迁移会再清它（``COMPLETED`` 不在产物失效状态集合里），
    ``preview=true`` 会长期返回一份陈旧子集，误导用户以为那是交付物。
    """
    job, item = _require_item(store, job_id, item_id, owner_id)
    if item.get("status") in _SUBSET_PREVIEW_REJECT_STATUSES:
        raise AppError(
            status_code=409,
            error_code="subset_preview_item_not_in_flight",
            message=(
                "当前任务状态不支持子集预览（全卷成品已生成或正在生成）；"
                "请刷新页面后改用完整脱敏/下载入口"
            ),
            detail={"status": item.get("status")},
        )
    file_info = _load_file_info(item.get("file_id"))
    if file_info is None:
        raise HTTPException(status_code=404, detail="file not found")
    config = partial_export_service.config_from_job_config(_job_config_of(job))
    from app.services.file_management_service import file_store

    try:
        return await subset_preview_service.create_subset_preview(
            file_store=file_store,
            store=store,
            job_row=job,
            item_row=item,
            file_info=file_info,
            config=config,
            pages=body.pages,
            bounding_boxes=body.bounding_boxes,
            entities=body.entities,
        )
    except partial_export_service.PartialExportError as exc:
        raise AppError(
            status_code=400,
            error_code=exc.code,
            message=exc.message or exc.code,
            detail=exc.detail,
        )


@router.get("/{job_id}/items/{item_id}/exports")
async def get_item_exports(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """该 item 的历史导出记录（含重启后的记录——从 export-status.json 扫盘重建）。"""
    _require_item(store, job_id, item_id, owner_id)
    return partial_export_service.list_item_exports(
        owner_id=owner_id, job_id=job_id, item_id=item_id
    )


@router.post("/{job_id}/items/{item_id}/retry-pages", status_code=202)
async def retry_item_pages(
    job_id: str,
    item_id: str,
    pages: list[int] = Body(..., embed=True, description="要重试的失败页号（1-based）"),
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """单页重试（Issue#257 能力 2）：只跑这些失败页，跑完回审阅态。

    准入：仅 ``awaiting_review``、仅视觉类文件、仅失败清单里的页、且该 item
    没有在飞的重试（``recognition.page_retry_pages`` 非空即 busy）。
    """
    job, item = _require_item(store, job_id, item_id, owner_id)
    file_info = _load_file_info(item.get("file_id"))
    if file_info is None:
        raise HTTPException(status_code=404, detail="file not found")

    page_count = page_status_service.page_count_of(item, file_info)
    try:
        selection = page_retry_service.validate_page_retry(
            item,
            pages,
            page_count=page_count,
            failed_pages=page_status_service.failed_page_reasons(item),
            file_type=file_info.get("file_type"),
        )
    except page_retry_service.PageRetryError as exc:
        # 忙 / 状态不允许 = 409（等一会儿或换路径就能做）；参数错 = 400。
        raise AppError(
            status_code=409
            if exc.code in {"item_busy", "retry_requires_awaiting_review"}
            else 400,
            error_code=exc.code,
            message=exc.message or exc.code,
            detail=exc.detail,
        )

    result = await page_retry_service.submit_page_retry(
        store=store, job=job, item=item, pages=selection
    )
    audit_log(
        "job",
        "page_retry",
        job_id,
        detail={"job_id": job_id, "item_id": item_id, "pages": selection},
    )
    return result


# Issue#280 端点级错误映射：忙/状态不允许/冲突 = 409（可重试、需要用户动作）；# 参数错 = 400。与 retry_item_pages 的映射方式逐字同款。
_MANUAL_VERIFY_409_CODES = frozenset(
    {
        "item_busy",
        "manual_verify_requires_awaiting_review",
        "page_not_failed",
        "page_already_manual_verified",
        "manual_boxes_conflict",
        "page_not_manual_verified",
    }
)


@router.post(
    "/{job_id}/items/{item_id}/pages/{page}/manual-verify",
    status_code=202,
)
async def manual_verify_page(
    job_id: str,
    item_id: str,
    page: int,
    request: ManualVerifyRequest,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """失败页人工拉框兜底（Issue#280 能力 4）：框必填、文本可选。

    保存后该页从 ``recognition.failed_pages`` 移出、写入
    ``recognition.manual_verified_pages``，人工框以 ``source=manual`` 落
    file_store 与审阅草稿；交付闸随之放行（#199 红线由账本维护承载，见
    ``_is_ready_for_delivery`` docstring）。撤销走同路径 DELETE。
    """
    job, item = _require_item(store, job_id, item_id, owner_id)
    file_info = _load_file_info(item.get("file_id"))
    if file_info is None:
        raise HTTPException(status_code=404, detail="file not found")

    page_count = page_status_service.page_count_of(item, file_info)
    try:
        page_manual_service.validate_manual_verify(
            item,
            page,
            [box.model_dump() for box in request.boxes],
            page_count=page_count,
            file_type=file_info.get("file_type"),
            page_boxes=file_info.get("bounding_boxes"),
        )
    except page_manual_service.PageManualError as exc:
        raise AppError(
            status_code=409 if exc.code in _MANUAL_VERIFY_409_CODES else 400,
            error_code=exc.code,
            message=exc.message or exc.code,
            detail=exc.detail,
        )

    return await page_manual_service.submit_manual_verify(
        store=store,
        job=job,
        item=item,
        page=page,
        boxes=[box.model_dump() for box in request.boxes],
        operator=owner_id,
        file_info=file_info,
    )


@router.delete(
    "/{job_id}/items/{item_id}/pages/{page}/manual-verify",
    status_code=202,
)
async def revoke_manual_verify_page(
    job_id: str,
    item_id: str,
    page: int,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """撤销人工补框（Issue#280）：页回 failed（写回原失败原因码）并重新阻断交付。"""
    job, item = _require_item(store, job_id, item_id, owner_id)
    try:
        return await page_manual_service.revoke_manual_verify(
            store=store, job=job, item=item, page=page, operator=owner_id
        )
    except page_manual_service.PageManualError as exc:
        raise AppError(
            status_code=409 if exc.code in _MANUAL_VERIFY_409_CODES else 400,
            error_code=exc.code,
            message=exc.message or exc.code,
            detail=exc.detail,
        )


@router.get("/{job_id}/case-mapping")
async def get_case_mapping(
    job_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """案级映射表（派生视图，Issue#403）：实体 → 替换值 → 文件×页 聚合。

    投影规则（门⑥ I4）：各 item 账本先套该 item 的 `agent_md_ledger_revisions`
    （案级/手工修订），再聚合——与单条映射视图（get_agent_md_mapping）同源，
    规则层统一后的实体在案级表里是一行。另带失败 item 显式挂账（I2）与建议全量（I8）。
    """
    from app.services import case_unify_orchestrator as cu
    from app.services.case_unify_service import pending_suggestion_count

    job = store.get_job(job_id)
    try:
        _jms.assert_job_owner(job, owner_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if str(job.get("job_type") or "") != "agent_batch":
        raise HTTPException(status_code=400, detail="仅供料批量任务有案级映射表")

    ledgers = cu.collect_case_ledgers(store, job_id)
    state = cu.load_case_state(cu._job_config(job))
    failed_items = cu.collect_failed_items(store, job_id)

    # I4/Important-3：套 revisions 投影后再聚合。revisions 来源=规则层状态快照
    # （state.rule.revisions_by_item，完成态 review_draft 被清空后仍有效）+ 草稿合并。
    agg: dict[str, dict[str, Any]] = {}
    rule_revs_by_item = (state.get("rule") or {}).get("revisions_by_item") or {}
    from app.services.case_unify_service import suggestions_as_revisions as _sugg_revs

    # I-2（三审）：已确认建议的修订同样要投影（完成态 review_draft 被清后不回落 base）
    accepted_revs_by_item = _sugg_revs(state, ledgers)
    for case in ledgers:
        revisions: dict[str, dict] = {}
        for r in rule_revs_by_item.get(case.item_id) or []:
            if isinstance(r, dict) and r.get("id"):
                revisions[str(r["id"])] = r
        for r in accepted_revs_by_item.get(case.item_id) or []:
            if isinstance(r, dict) and r.get("id"):
                revisions[str(r["id"])] = r
        try:
            draft = store.get_item_review_draft(case.item_id) or {}
        except KeyError:
            draft = {}
        for r in draft.get("agent_md_ledger_revisions") or []:
            if isinstance(r, dict) and r.get("id"):
                revisions[str(r["id"])] = r  # 草稿最新优先
        for e in (case.ledger.get("entries") or []):
            if not isinstance(e, dict) or e.get("action") in ("keep", "describe"):
                continue  # describe=图块说明（长文本），案级表噪音（门⑥ Minor-3）
            eid = str(e.get("id") or "")
            action = str(e.get("action") or "")
            rep = e.get("replacement")
            rev = revisions.get(eid)
            if isinstance(rev, dict):
                action = str(rev.get("action") or action)
                rep = rev.get("replacement")
            quote = str(e.get("quote") or "")
            key = f"{action}|{quote}|{rep}"
            slot = agg.get(key)
            if slot is None:
                slot = agg[key] = {
                    "id": e.get("id"),
                    "action": action,
                    "original_text": quote,
                    "replacement": rep,
                    "entity_type": str(e.get("type") or ""),
                    "files": [],
                }
            pages = [e.get("page")] if isinstance(e.get("page"), int) else []
            slot["files"].append({
                "item_id": case.item_id,
                "filename": case.filename,
                "pages": pages,
            })
    rows = sorted(agg.values(), key=lambda r: (r["entity_type"], str(r["original_text"])))
    return {
        "job_id": job_id,
        "status": state.get("status") or "not_run",
        "rule_summary": (state.get("rule") or {}).get("summary") or {},
        "conflicts": (state.get("rule") or {}).get("conflicts") or [],
        "same_value_groups": (state.get("rule") or {}).get("same_value_groups") or [],
        "failed_items": failed_items,
        "suggestions_status": state.get("suggestions_status") or "not_generated",
        "suggestions_error": state.get("suggestions_error"),
        "pending_suggestions": pending_suggestion_count(state),
        "suggestions": state.get("suggestions") or [],
        "suggestions_history": state.get("suggestions_history") or [],
        "rows": rows,
    }


@router.post("/{job_id}/case-suggestions/generate")
async def generate_case_suggestions(
    job_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """生成别名建议（一案一次 agent 调用；后台线程执行，立即返回 started）。

    C4：agent 等待是阻塞调用，放 ``asyncio.to_thread`` 里跑；端点先返回
    ``{started: true}``，前端轮询 case-mapping 的 suggestions_status。
    C7：owner 校验（建议内容含原文真值，仅 job 归属者可触发）。
    """
    from app.services import case_unify_orchestrator as cu

    job = store.get_job(job_id)
    try:
        _jms.assert_job_owner(job, owner_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if str(job.get("job_type") or "") != "agent_batch":
        raise HTTPException(status_code=400, detail="仅供料批量任务有案级建议")
    state = cu.load_case_state(cu._job_config(job))
    if state.get("suggestions_status") == "running":
        raise HTTPException(status_code=409, detail="建议生成中，请稍候")
    # running 由 generate_suggestions 首行自写（防止窗口期竞态：这里同步预置）
    from app.services.case_unify_service import save_case_state

    pre = {**state, "suggestions_status": "running", "suggestions_error": None}
    store.update_job_config(job_id, save_case_state(cu._job_config(job), pre))

    async def _run() -> None:
        try:
            await asyncio.to_thread(cu.generate_suggestions, store, job_id)
        except Exception:
            logger.exception("case-suggestions background task failed for job %s", job_id[:8])

    asyncio.create_task(_run())
    return {"job_id": job_id, "started": True}


@router.post("/{job_id}/case-suggestions/{suggestion_id}/decide")
async def decide_case_suggestion(
    job_id: str,
    suggestion_id: str,
    body: dict[str, Any],
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """别名建议裁决（建议制，D2）：accept → 折成修订并入各 item；reject → 持久标记。

    C7：owner 校验。I8：建议与历史都可从 case-mapping 读取（驳回持久可观察）。
    """
    from app.services import case_unify_orchestrator as cu
    from app.services.case_unify_service import save_case_state

    job = store.get_job(job_id)
    try:
        _jms.assert_job_owner(job, owner_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    decide = str(body.get("decide") or "")
    if decide not in ("accept", "reject"):
        raise HTTPException(status_code=400, detail="decide 只能是 accept/reject")
    config = cu._job_config(job)
    state = cu.load_case_state(config)
    suggestions = state.get("suggestions") or []
    target = next((s for s in suggestions if isinstance(s, dict) and s.get("id") == suggestion_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="suggestion not found")
    if target.get("status") != "pending":
        raise HTTPException(status_code=409, detail=f"建议已处置（{target.get('status')}）")
    # 三审 C1：先写修订（失败即抛、内存状态回滚、不落库），成功后才持久化裁决——
    # 此前先落 accepted 再写修订，写失败（如调用点签名不一致）会造成「已接受但无效果」半状态。
    prev_status = target.get("status")
    target["status"] = "accepted" if decide == "accept" else "rejected"
    written = 0
    if decide == "accept":
        from app.services.case_unify_service import suggestions_as_revisions

        try:
            ledgers = cu.collect_case_ledgers(store, job_id)
            revs = suggestions_as_revisions(state, ledgers)
            if revs:
                written = cu._write_item_revisions(store, revs, source="suggestion")
        except Exception:
            target["status"] = prev_status
            raise
    store.update_job_config(job_id, save_case_state(config, state))
    return {
        "job_id": job_id,
        "suggestion_id": suggestion_id,
        "status": target["status"],
        "revisions_written": written,
    }


@router.post("/{job_id}/submit", response_model=JobResponse)
async def submit_job(
    job_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return _jms.submit_job(store, job_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{job_id}/cancel", response_model=JobResponse)
async def cancel_job(
    job_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return _jms.cancel_job(store, job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{job_id}/requeue-failed", response_model=JobResponse)
async def requeue_failed_items(
    job_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """将该 Job 下所有 FAILED 的 item 重新设为 QUEUED，由 Worker 重新处理。"""
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        result = _jms.requeue_failed(store, job_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    audit_log("requeue_failed", "job", job_id)
    return result


@router.delete("/{job_id}", response_model=JobDeleteResponse)
async def delete_job(
    job_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        result = await _jms.delete_job(store, job_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    audit_log("delete", "job", job_id)
    return result


@router.delete("/{job_id}/items/{item_id}")
async def delete_job_item(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """Remove an item from a draft batch job and delete its underlying file."""
    job = store.get_job(job_id)
    if not job or str(job.get("owner_id") or "local_user") != owner_id:
        raise HTTPException(status_code=404, detail="job not found")
    if job.get("status") != JobStatus.DRAFT.value:
        raise HTTPException(status_code=409, detail="only draft jobs allow item deletion")
    item = store.get_item(item_id)
    if not item or item.get("job_id") != job_id:
        raise HTTPException(status_code=404, detail="item not found")
    deleted = store.delete_item(item_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="item not found")
    file_id = deleted.get("file_id")
    if file_id:
        from app.services.file_management_service import delete_file as _delete_file
        try:
            await _delete_file(file_id)
        except Exception as exc:  # best-effort cleanup; item row is already gone
            logger.warning("job item %s: file %s cleanup failed: %s", item_id, file_id, exc)
    audit_log("delete", "job_item", item_id, detail={"job_id": job_id, "file_id": file_id})
    return {"deleted": True, "item_id": item_id, "file_id": file_id}


@router.get("/{job_id}/items/{item_id}/review-draft", response_model=ReviewDraftResponse)
async def get_item_review_draft(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return _jms.get_review_draft(store, job_id, item_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/{job_id}/items/{item_id}/agent-md-mapping")
async def get_item_agent_md_mapping(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """供料批量（Issue#196）：读该 item 的映射表草稿，供第 4 步映射确认。

    响应与单文件供料 ``GET /agent-md/{task_id}/mapping`` 同构：
    ``{items: [{id, original_text, entity_type, replacement, excluded}]}``；
    已保存的 review 草稿决策（agent_md_decisions）就地套用，前端看到的是
    「上次保存到哪」的状态。识别未完成（草稿缺失）返回 409。
    """
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return _jms.get_agent_md_mapping(store, job_id, item_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/{job_id}/items/{item_id}/agent-md/run-events")
async def get_item_agent_md_run_events(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """供料 item 的 AI 判读过程事件流（Issue#375 §6.2 任务详情时间线数据源）。

    只读、白名单事件（读侧重跑 ``validate_event``，越权/篡改记录整条剥掉并计
    ``dropped``）；继承任务级鉴权：job 归属（owner）+ item 归属（跨 job 挂靠
    一律 404）。识别尚未产生事件（local 草稿/未开跑）= 200 空流——轮询常态。
    """
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return _jms.get_agent_md_run_events(store, job_id, item_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.put("/{job_id}/items/{item_id}/review-draft", response_model=ReviewDraftResponse)
async def put_item_review_draft(
    job_id: str,
    item_id: str,
    body: ReviewDraftBody,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        payload = body.model_dump(mode="json")
        return _jms.save_review_draft(store, job_id, item_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{job_id}/items/{item_id}/review/approve", response_model=JobItemResponse)
async def approve_item_review(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
    reviewer: str = "local",
) -> dict[str, Any]:
    job = store.get_job(job_id)
    try:
        # Important-7：先 owner 后 job_type（否则非归属者可探测 job 类型存在性）
        _jms.assert_job_owner(job, owner_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if str((job or {}).get("job_type") or "") == "agent_batch":
        raise AppError(
            status_code=409,
            error_code="AGENT_BATCH_REQUIRES_CASE_CONFIRM",
            message="供料批量的确认走映射表确认（单条/一键），不支持裸审批出码",
        )
    try:
        return _jms.approve_review(store, job_id, item_id, reviewer=owner_id or reviewer)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{job_id}/items/{item_id}/review/reject", response_model=JobItemResponse)
async def reject_item_review(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
    reviewer: str = "local",
) -> dict[str, Any]:
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return await _jms.reject_review(store, job_id, item_id, reviewer=owner_id or reviewer)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/{job_id}/items/{item_id}/restore")
async def restore_job_item(
    job_id: str,
    item_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """供料 item 一键还原（Issue#375 §3 还原双入口之产品内入口，agent_batch 结果页）。

    映射表与成品 md 直取该 item file 记录的 file_store 登记（``output_path`` +
    ``vl_md_meta.mapping_path``），服务端完成还原，免上传。skill 引擎映射表 v2
    走严格校验（坏映射表显式 422 人话，§4 错误表行 5）；local/旧格式回落宽松路径。
    还原把原文带回用户面 → 必须审计（§3 安全面）。响应带 ``engine`` 数据位（前端
    按引擎给不同承诺，文案在前端子任务落）。
    """
    from app.services.file_management_service import file_store
    from app.services.restore_entry import RestoreArtifactMissing, restore_file_record
    from app.services.restore_service import MappingError

    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        item = store.get_item(item_id)
        if not item or str(item.get("job_id") or "") != str(job_id):
            raise NotFoundError("item not found")
        if str(item.get("status") or "") != JobItemStatus.COMPLETED.value:
            raise ConflictError("该件尚未出稿，无法还原")
        file_id = str(item.get("file_id") or "")
        record = file_store.get(file_id)
        if record is None:
            raise NotFoundError("file not found")
        try:
            result = restore_file_record(record)
        except RestoreArtifactMissing as exc:
            # 产物缺失 = 404，与 agent-md 端点同契约（「未出稿 409 / 产物缺失 404 /
            # 映射表损坏 422」两级端点一致，§4 错误表行 5）；未出稿 409 只留给
            # 上面 item 状态门。
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except MappingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    audit_log(
        "restore", "job_item", item_id, user=owner_id,
        detail={
            "job_id": job_id,
            "engine": result["engine"],
            "restored_count": result["restored_count"],
            "ambiguous": len(result["ambiguous"]),
            "unknown": len(result["unknown"]),
        },
    )
    return result


@router.post("/{job_id}/items/{item_id}/review/commit", response_model=JobItemResponse)
async def commit_item_review(
    job_id: str,
    item_id: str,
    body: ReviewCommitBody,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
    reviewer: str = "local",
) -> dict[str, Any]:
    payload = body.model_dump(mode="json")
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return await _jms.commit_review(
            store=store,
            job_id=job_id,
            item_id=item_id,
            entities=body.entities,
            bounding_boxes=body.bounding_boxes,
            payload=payload,
            reviewer=owner_id or reviewer,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/{job_id}/items/{item_id}/redact", response_model=SingleRedactResult)
async def redact_job_item(
    job_id: str,
    item_id: str,
    body: SingleRedactBody,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
) -> dict[str, Any]:
    """Issue#194: 单文件任务确认后打码。前端调整后的实体 seed 进 file_store，
    item 从 awaiting_review 推进入队打码（复用批量线打码工人）。
    pseudonym 在单文件允许（批量守卫不适用）。"""
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
        return await _sts.submit_single_redaction(
            store,
            job_id=job_id,
            item_id=item_id,
            entities=body.entities,
            bounding_boxes=body.bounding_boxes,
            redact_config=body.config,
            owner_id=owner_id or "",
        )
    except _sts.SingleTaskConflictError as exc:
        raise HTTPException(status_code=409, detail=f"有文件正在处理：{exc.running_filename}，请等它完成")
    except KeyError:
        raise HTTPException(status_code=404, detail="job or item not found")
    except NotFoundError as exc:
        # assert_job_owner 的缺失/非本人 job（评审 Important-2：须在 ValueError 之前接住→404）
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{job_id}/review/commit-all", response_model=dict)
async def commit_all_item_reviews(
    job_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_bulk_confirm),
) -> dict[str, Any]:
    """Batch one-click confirm: approve every awaiting-review item in the job.

    Gated by the per-user ``bulk_confirm`` permission (super admins always pass).
    万级 job 在后台执行（批量事务 + 逐条入队仍要几十秒），立即返回
    total_awaiting；前端靠既有轮询看着 已确认 计数爬升。重复调用幂等
    （bulk approve 带 status 守卫）。
    """
    try:
        _jms.assert_job_owner(store.get_job(job_id), owner_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    # 门⑥ I1：闸在后台前同步执行（毫秒级），AppError 走全局 409 信封用户可见
    _jms._assert_case_unify_ready(store, store.get_job(job_id))
    awaiting_count = sum(
        1
        for it in store.list_items(job_id)
        if it["status"] == JobItemStatus.AWAITING_REVIEW.value
    )
    if awaiting_count == 0:
        return {
            "job_id": job_id,
            "total_awaiting": 0,
            "confirmed": 0,
            "failed": [],
            "started": False,
        }

    async def _run_commit_all() -> None:
        try:
            result = await _jms.commit_all_reviews(store, job_id, reviewer=owner_id)
            audit_log(
                "commit_all",
                "job",
                job_id,
                detail={
                    "confirmed": result.get("confirmed"),
                    "failed": len(result.get("failed") or []),
                },
            )
        except Exception:
            logger.exception("commit-all background task failed for job %s", job_id[:8])

    asyncio.create_task(_run_commit_all())
    return {
        "job_id": job_id,
        "total_awaiting": awaiting_count,
        "confirmed": 0,
        "failed": [],
        "started": True,
    }


@router.get("/{job_id}/stream")
async def stream_job_progress(
    job_id: str,
    store: JobStore = Depends(get_job_store),
    owner_id: str = Depends(require_auth),
):
    """SSE stream for real-time job progress updates."""
    job = store.get_job(job_id)
    _jms.assert_job_owner(job, owner_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")

    async def event_generator():
        last_data = None
        last_sent = time.monotonic()
        while True:
            job = store.get_job(job_id)
            if not job:
                yield f"data: {json.dumps({'error': 'job_not_found'})}\n\n"
                break

            items = store.list_items(job_id)
            progress = _jms.progress_from_items(items)
            progress["status"] = job["status"]

            current_data = json.dumps(progress, ensure_ascii=False)
            if current_data != last_data:
                yield f"data: {current_data}\n\n"
                last_data = current_data
                last_sent = time.monotonic()
            elif time.monotonic() - last_sent >= 15.0:
                # Periodic SSE comment so a dropped client surfaces as
                # CancelledError instead of leaking this coroutine forever.
                yield ": keep-alive\n\n"
                last_sent = time.monotonic()

            # Terminal states - send final and close
            if job["status"] in ("completed", "failed", "cancelled"):
                break

            await asyncio.sleep(1.5)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
