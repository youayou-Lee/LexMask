"""
Issue#75 喂Agent模式 API 路由

Thin routing layer — business logic lives in
app.services.agent_md_pipeline_service.

六端点：上传（含加密 PDF 处理，复用 Issue#30 file_parser 既有链路与结构化
错误码）/ 状态轮询 / 映射表 / 确认出稿 / 三件套产物下载 / 本人未完成任务列表
（Issue#282）。所有结构化错误走
AppError envelope（前端 localizeError 按 error_code 映射）。
"""
import asyncio
import logging
import os
import uuid

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import FileResponse

from app.core.audit import audit_log
from app.core.auth import require_auth
from app.core.config import settings
from app.core.errors import AppError
from app.core.file_validation import safe_path_in_dir
from app.services import agent_md_pipeline_service as pipeline_mod
from app.services import file_management_service as fms
from app.services.agent_md_types import TaskState
from app.services.file_parser import (
    PdfEncryptedError,
    decrypt_pdf_with_password,
    ensure_pdf_accessible,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_ARTIFACT_SUFFIX = {"md": ".md", "mapping": ".mapping.json", "retained": ".retained_fields.json"}
# Issue#375 run4：本线（playground /agent-md 单文件动线）已接 skill 引擎——
# ``AGENT_MD_ENGINE`` flag 双分支作用于本线 Stage1（skill=账本引擎 / local=旧 NER 链），
# 引擎标识数据源 = 该任务真实引擎（``agent_md_pipeline_service.line_engine``）。


async def _prepare_pdf(file_bytes: bytes, password: str | None, stored_path: str) -> None:
    """字节落盘 + 加密态处理（Issue#30 既有链路复用，阻塞解密放线程池）。

    未给密码：ensure_pdf_accessible——未加密原样通过；仅权限密码空密码自动
    解除；设了打开密码抛 PdfEncryptedError(PDF_ENCRYPTED_NEEDS_PASSWORD)。
    给了密码：decrypt_pdf_with_password——密码错误抛 PDF_WRONG_PASSWORD，
    正确则解密版本原子替换；未加密幂等通过。
    """
    with open(stored_path, "wb") as f:
        f.write(file_bytes)
    if password:
        await asyncio.to_thread(decrypt_pdf_with_password, stored_path, password)
    else:
        await asyncio.to_thread(ensure_pdf_accessible, stored_path)


@router.post("/agent-md/upload")
async def upload(
    file: UploadFile | None = File(None),
    file_id: str | None = Form(None),
    password: str | None = Form(None),
    owner_id: str = Depends(require_auth),
):
    """上传 PDF 建任务：返回管线 task_id，Stage1（解析→NER）后台进行。

    密码仅在表单出现一次、即用即弃：不落日志、不进错误响应。
    file_id 二选一：给 file_id 时复用 file_store 已登记的上传文件（跳过重复
    上传，playground 分流入口）；给 file 时走常规 multipart 上传。
    """
    if file_id:
        # 门⑥ I5：入口也必须校验 owner——否则 B 可用 A 的 file_id 建"自己的"任务，
        # 再从 /mapping、/artifacts 读到 A 的未脱敏原文，绕过 _get_owned。
        try:
            info = (
                fms.assert_file_owner(file_id, owner_id)
                if owner_id and owner_id != "anonymous"
                else fms.file_store.get(file_id)
            )
        except Exception:  # noqa: BLE001 —— NotFoundError 统一折成 404 语义
            info = None
        if not isinstance(info, dict):
            raise AppError(status_code=404, error_code="FILE_NOT_FOUND", message="文件不存在")
        path = info.get("file_path")
        if not path or not os.path.exists(path):
            raise AppError(status_code=404, error_code="FILE_NOT_FOUND", message="原上传文件已缺失，请重新上传")
        if os.path.splitext(str(path))[1].lower() != ".pdf":
            raise AppError(status_code=400, error_code="UNSUPPORTED_FILE_TYPE", message="仅支持 PDF 文件")
        if not safe_path_in_dir(os.path.realpath(str(path)), settings.UPLOAD_DIR):
            raise AppError(status_code=403, error_code="FORBIDDEN_PATH", message="禁止访问该路径")
        stored = os.path.realpath(str(path))
        filename = str(info.get("original_filename") or info.get("filename") or "upload.pdf")
    else:
        if file is None:
            raise AppError(status_code=400, error_code="MISSING_FILE", message="缺少文件或 file_id")
        ext = os.path.splitext(file.filename or "")[1].lower()
        if ext != ".pdf":
            raise AppError(status_code=400, error_code="UNSUPPORTED_FILE_TYPE", message="仅支持 PDF 文件")
        file_bytes = await file.read()
        os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
        stored = os.path.realpath(os.path.join(settings.UPLOAD_DIR, f"{uuid.uuid4()}.pdf"))
        filename = file.filename or "upload.pdf"
        try:
            await _prepare_pdf(file_bytes, password, stored)
        except PdfEncryptedError as exc:
            # 对齐 files.py decrypt 端点：结构化错误码供前端弹密码框；409=补密码可重试
            raise AppError(status_code=409, error_code=exc.error_code, message=exc.user_message)
    task = await pipeline_mod.get_agent_md_pipeline().create_task(
        stored, filename, owner_id=owner_id
    )
    # 注意：落盘文件名是本端点的 uuid4，返回的是管线 task.task_id，二者不是同一个
    return {"task_id": task.task_id}


@router.get("/agent-md/tasks")
async def list_tasks(
    limit: int = Query(50, ge=1, le=200),
    owner_id: str = Depends(require_auth),
):
    """Issue#282：当前 owner 的未完成供料任务（active / awaiting_review / failed）。

    completed 不出现在这里——已完成回看走 /files 历史页，避免两个列表重复。
    """
    from app.services.agent_md_task_store import get_agent_md_task_store

    store = get_agent_md_task_store()
    return {
        "items": store.list_for_owner(owner_id, limit=limit),
        "counts": store.counts_for_owner(owner_id),
    }


@router.get("/agent-md/{task_id}/status")
async def status(task_id: str, owner_id: str = Depends(require_auth)):
    """任务状态轮询（Stage1 进度 / 失败原因 / 解析丢弃计数）。

    Issue#212：`dropped_blocks` 与 `chars` 恒存在（0 / 空 dict 也显式返回），
    使"解析成功但表格全空"这类静默失败可被前端与运维按码取数；`warnings`
    只回前 20 条，`warnings_total` 给全量条数。
    Issue#375 run4：`engine` 透出**本线真实引擎**（``line_engine(task)``）——
    Stage1 分支那一刻的记录为准（skill=账本引擎·全可逆 / local=旧 NER 链·仅化名
    可逆），重启恢复从 payload 还原；旧任务缺记按历史事实报 ``local``。引擎分支
    文案（前端）以此为准，**不许**把 flag 值当既有任务引擎报。
    """
    task = _get_owned(task_id, owner_id)
    dropped = task.dropped_blocks or {}
    return {
        "task_id": task.task_id,
        "state": task.state.value,
        "stage": task.stage,
        # 该任务真实引擎（见 pipeline_mod.line_engine）
        "engine": pipeline_mod.line_engine(task),
        "pages_done": task.pages_done,
        "pages_total": task.pages_total,
        "message": task.message,
        "warnings_count": len(task.warnings),
        "warnings": task.warnings[:20],
        "warnings_total": len(task.warnings),
        "dropped_blocks": {
            "empty_table": int(dropped.get("empty_table", 0)),
            "empty_table_pages": [int(p) for p in (dropped.get("empty_table_pages") or [])],
            "unhandled": dict(dropped.get("unhandled") or {}),
            "source": str(dropped.get("source") or "none"),
        },
        "chars": task.chars,
    }


@router.get("/agent-md/{task_id}/mapping")
async def mapping(task_id: str, owner_id: str = Depends(require_auth)):
    """映射表草稿（仅 MAPPING_READY 可读；仅任务 owner 可读）。"""
    task = _require_ready(task_id, owner_id)
    return {"items": [m.__dict__ for m in task.mapping]}


@router.post("/agent-md/{task_id}/confirm")
async def confirm(task_id: str, body: dict, owner_id: str = Depends(require_auth)):
    """确认决策并出稿：返回 output_file_id 与三件套下载地址。

    Issue#212 安全闸：0 实体时默认拒绝出稿（否则等于交付未脱敏原文），必须
    显式 `acknowledge_zero_entities=true`；若用户主动停用了全部实体类型
    （`entity_types_used` 为空）则豁免——那不是"没识别出来"而是"没让它识别"。
    """
    task = _get_owned(task_id, owner_id)
    if task.state == TaskState.COMPLETED and task.output_file_id:
        # Issue#282：重复 confirm 返回既有结果（与管线幂等语义一致），
        # 否则用户在网络重试/双击时会拿到 409 而不是已产出的三件套。
        return _confirm_response(task)
    if task.state != TaskState.MAPPING_READY:
        raise AppError(status_code=409, error_code="TASK_NOT_READY", message="映射表尚未就绪")
    zero_entities = not task.mapping
    acknowledged = body.get("acknowledge_zero_entities") is True
    # Issue#375 run4：skill 任务（ledger 审计区在）0 条目同样闸住——出稿=未脱敏
    # 原文，不因类型清单为空（skill 不按类型清单跑）而豁免知情确认。
    if zero_entities and (task.entity_types_used or task.ledger is not None) and not acknowledged:
        raise AppError(
            status_code=409,
            error_code="ZERO_ENTITIES_NOT_ACKNOWLEDGED",
            message="本次未识别到任何敏感实体，确认出稿将得到未脱敏原文；请先勾选已知晓",
        )
    task = await pipeline_mod.get_agent_md_pipeline().confirm(task_id, body.get("decisions", []))
    if task.state == TaskState.FAILED:
        # 门⑥ I1（#248）：confirm 可在 MAPPING_READY 之后因渲染闸（结构字符/
        # 表示失配/零残留/结构对账）转 FAILED——原因必须送达 owner，不许
        # 200+output_file_id:null 让前端拿 404 兜底文案。机读码=消息前缀
        # （replacement_structural_chars / representation_mismatch /
        # zero_residual_violation / structure_integrity_violation）。
        code = task.message.split(":", 1)[0] if task.message else "RENDER_GATE_REJECTED"
        raise AppError(status_code=422, error_code=code, message=task.message or "产物渲染闸拒绝出稿")
    if zero_entities:
        # 门⑥ m4：豁免路径（停用全部类型）同样交付未脱敏原文，必须一并留痕
        audit_log(
            "agent_md_confirm_zero_entities",
            "agent_md_task",
            task_id,
            user=owner_id,
            detail={
                "exempt_all_types_disabled": not task.entity_types_used,
                "acknowledged": acknowledged,
                "filename": task.filename,
                "pages_total": task.pages_total,
                "chars": task.chars,
                "entity_types_used": list(task.entity_types_used),
                "warnings_total": len(task.warnings),
            },
        )
    return _confirm_response(task)


def _confirm_response(task):
    base = f"{settings.API_PREFIX}/agent-md/{task.task_id}/artifacts"
    return {
        "output_file_id": task.output_file_id,
        "downloads": {"md": f"{base}/md", "mapping": f"{base}/mapping", "retained": f"{base}/retained"},
    }


@router.get("/agent-md/{task_id}/artifacts/{kind}")
async def artifacts(task_id: str, kind: str, owner_id: str = Depends(require_auth)):
    """下载产物：kind ∈ md | mapping | retained。"""
    task = _get_owned(task_id, owner_id, not_found_message="产物不存在或任务未完成")
    suffix = _ARTIFACT_SUFFIX.get(kind)
    if task is None or task.state != TaskState.COMPLETED or not task.output_file_id or suffix is None:
        raise AppError(status_code=404, error_code="ARTIFACT_NOT_FOUND", message="产物不存在或任务未完成")
    # 产物路径以 file_store 登记为准（confirm 落盘友好文件名，uuid 拼路径在 3f5c36c 后全 404）
    record = fms.file_store.get(task.output_file_id)
    if record is None:
        raise AppError(status_code=404, error_code="ARTIFACT_NOT_FOUND", message="产物不存在或任务未完成")
    if kind == "md":
        path = record.get("output_path")
    else:
        meta = record.get("vl_md_meta") or {}
        path = meta.get("mapping_path") if kind == "mapping" else meta.get("retained_path")
    if not path or not os.path.exists(path):
        raise AppError(status_code=404, error_code="ARTIFACT_NOT_FOUND", message="产物文件缺失")
    return FileResponse(path, filename=os.path.basename(path))


@router.get("/agent-md/{task_id}/restore")
async def restore_task(task_id: str, owner_id: str = Depends(require_auth)):
    """产品内一键还原（Issue#375 §3 还原双入口之一，单文件结果页还原入口）。

    映射表与成品 md 直取 file_store 登记路径，服务端完成还原，**免上传**；上传式
    restore 页（skill 离线产物/外部映射）契约不变保留。还原把原文带回用户面，
    必须审计（§3 安全面「下载审计」同源）。错误显式：未出稿 409 / 产物缺失 404 /
    映射表损坏 422（人话 + 下一步动作，§4 错误表行 5）。
    """
    from app.services.restore_entry import RestoreArtifactMissing, restore_file_record
    from app.services.restore_service import MappingError

    task = _get_owned(task_id, owner_id)
    if task.state != TaskState.COMPLETED or not task.output_file_id:
        raise AppError(
            status_code=409, error_code="TASK_NOT_COMPLETED", message="任务尚未出稿，无法还原"
        )
    record = fms.file_store.get(task.output_file_id)
    if record is None:
        raise AppError(status_code=404, error_code="ARTIFACT_NOT_FOUND", message="产物不存在或任务未完成")
    try:
        result = restore_file_record(record)
    except RestoreArtifactMissing as exc:
        raise AppError(status_code=404, error_code="RESTORE_ARTIFACT_MISSING", message=str(exc)) from exc
    except MappingError as exc:
        raise AppError(status_code=422, error_code="RESTORE_MAPPING_INVALID", message=str(exc)) from exc
    audit_log(
        "restore", "agent_md_task", task_id, user=owner_id,
        detail={
            "engine": result["engine"],
            "restored_count": result["restored_count"],
            "ambiguous": len(result["ambiguous"]),
            "unknown": len(result["unknown"]),
        },
    )
    return result


@router.get("/agent-md/{task_id}/run-events")
async def run_events(task_id: str, owner_id: str = Depends(require_auth)):
    """单文件供料线的 AI 判读过程事件流（Issue#375 run5 残留③：结果页时间线数据源）。

    与批量线 ``GET /jobs/{job}/items/{item}/agent-md/run-events`` 同一契约：
    **只读白名单事件**（读侧对每条记录重跑 ``validate_event``，被篡改/越权字段的
    记录整条剥掉并计 ``dropped``——与写入器同一契约的纵深防御），未产生事件 =
    200 空流（轮询常态）。差异只在：归属走 agent-md 任务 owner（``_get_owned``）；
    事件句柄 = ``event_task_id(task_id, task_id)``（skill 引擎在单文件线以
    ``job_id=item_id=task_id`` 写事件）；``engine`` 与 /status 同源
    （``line_engine(task)``，不猜）。
    """
    from app.services.agent_runtime.events import EVENT_SCHEMAS, RunEventStore, validate_event
    from app.services.agent_runtime.skill_engine import event_task_id
    from app.services.job_management_service import _summarize_run_events

    task = _get_owned(task_id, owner_id)
    raw = RunEventStore().read(event_task_id(task_id, task_id))
    events: list[dict] = []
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
    return {
        "task_id": event_task_id(task_id, task_id),
        "engine": pipeline_mod.line_engine(task),
        "dropped": dropped,
        "events": events,
        "summary": _summarize_run_events(events),
    }


def _get_owned(task_id: str, owner_id: str, *, not_found_message: str = "任务不存在"):
    """Issue#212：任务一律按 owner 隔离（此前 status/mapping/confirm/artifacts
    完全不校验，新增的 warnings/dropped_blocks 会跨用户暴露内部路径与解析细节）。"""
    task = pipeline_mod.get_agent_md_pipeline().get_task(task_id)
    if task is None or task.owner_id != owner_id:
        raise AppError(status_code=404, error_code="TASK_NOT_FOUND", message=not_found_message)
    return task


def _require_ready(task_id: str, owner_id: str):
    task = _get_owned(task_id, owner_id)
    if task.state != TaskState.MAPPING_READY:
        raise AppError(status_code=409, error_code="TASK_NOT_READY", message="映射表尚未就绪")
    return task
