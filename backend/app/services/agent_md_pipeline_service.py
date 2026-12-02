"""Issue#75 管线服务：状态机 + 两阶段编排（解析→NER→映射草稿；确认→出稿落盘）。

状态机约定：
- ``create_task``：同步登记任务（PARSING）后以 ``asyncio.ensure_future`` 后台驱动
  Stage1，立即返回，不等待解析完成；
- ``confirm``：仅 MAPPING_READY 可确认；否则任务置 FAILED（message="task not ready"）；
- ``confirm`` 收到未知 task_id 时抛 ``ValueError("unknown task: ...")``——router 层
  应先用 ``get_task`` 拦截（404），不应依赖此异常；
- ``get_task`` 未知 task_id 返回 None。

依赖注入：``mineru_client`` / ``ocr`` / ``ner`` 构造参数，缺省时惰性构建真实单例
（``_default_*`` 全部函数内 import，避免模块导入期拉起真实依赖）。``entity_types``
显式传入时原样透传给 NER；缺省空列表则 Stage1 起点按 #66 同款口径
（``resolve_requested_entity_types`` × 默认九类）解析 owner 缺省启用类型（终审 C2）。
"""
import asyncio
import json
import logging
import re
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from app.core.config import settings
from app.models.schemas import Entity, FileType
from app.services import file_management_service as fms
from app.services.agent_md_adapter import (
    CleanStats,
    clean_segments,
    enrich_image_blocks,
    markdown_body_chars,
    normalize_content_list,
    normalize_docvortex,
)
from app.services.agent_md_ner import (
    build_mapping_draft,
    chunk_segments,
    merge_regex_entities,
    run_ner,
)
from app.services.agent_md_replace import (
    apply_decisions,
    render_outputs,
    render_outputs_on_structure,
    verify_structure_integrity,
)
from app.services.agent_md_task_store import (
    PAYLOAD_CORRUPT_MESSAGE,
    AgentMdTaskStore,
    get_agent_md_task_store,
)
from app.services.agent_md_types import AgentMdTask, MappingItem, Seg, TaskState

# payload 结构版本：未知版本按不可恢复处理（fail-closed），不猜测字段语义。
PAYLOAD_SCHEMA_VERSION = 1

# Issue#212：两版正文量相差超过 5%（= 比值低于 0.95）即视为某一版丢了东西。
# 阈值来源：修复前真实案卷 v2/v1 = 138/187,119 = 0.0007、合成夹具 33/258 = 0.128，
# 修复后两路应逐段一致（比值 1.0）；取 0.95 只在"确实少了一截"时触发。
GUARD_RATIO = 0.95

# Issue#219（I2）：4.x 单表示对 zip 内官方 .md 的比值守卫。探针锚点 0.9684
# （canary-issue219 三页样本 v4=429 / md=443，2026-11-01 实测）；取 0.7——下方
# 余量覆盖 md 剥除口径噪声（HTML 实体/页注释/图片 alt），上方紧到能抓住整类
# 部件丢失（丢 text 部件类 ⇒ 比值趋 0）。门④ 端到端复测，跌破须修映射或重锚。
DOC_VORTEX_MD_RATIO = 0.7


def _body_chars(segs: list[Seg]) -> int:
    """正文量口径：只数真正进 NER 的 text/table 段（哨兵/OCR 占位不计）。"""
    return sum(len(s.text) for s in segs if s.source in ("text", "table"))

logger = logging.getLogger(__name__)

# Issue#375：引擎常量（与 app.core.agent_md_runtime 同值；此处独立定义避免导入环）
ENGINE_SKILL = "skill"
ENGINE_LOCAL = "local"


def line_engine(task: "AgentMdTask | None") -> str:
    """该任务所在供料线的**真实引擎**（Issue#375 run4 单文件线接线后的数据源）。

    判据真相优先级：
      1. Stage1 分支那一刻的记录（``task.engine``）——链路在开工瞬间即已确定，
        此后 flag 变化不改变既有任务归属；
      2. 草稿形状（``ledger`` 审计区在 = skill 产物）——重启恢复路径；
      3. 缺记（旧数据）→ ``local``（历史事实：旧代码只有 local 链）。

    **不读 flag**——把 flag 值报给实际走旧链的任务，会把「全可逆」承诺说给
    仅化名可逆的产物（验收 A1 教训）。status 端点据此透出 ``engine``。
    """
    engine = str(getattr(task, "engine", "") or "").strip()
    if engine in (ENGINE_SKILL, ENGINE_LOCAL):
        return engine
    ledger = getattr(task, "ledger", None)
    if isinstance(ledger, dict) and isinstance(ledger.get("entries"), list):
        return ENGINE_SKILL
    return ENGINE_LOCAL


def _skill_failure_message(exc: BaseException) -> str:
    """skill 分支失败消息：机读码前缀（失败三段式卡按 ``CODE: …`` 前缀取码），人话随后。"""
    from app.services.agent_runtime.scheduler import AgentRuntimeError
    from app.services.redact_skill.ledger import LedgerError
    from app.services.redact_skill.parse import ParseError

    if isinstance(exc, AgentRuntimeError):
        return f"{exc.code}: {exc}"
    if isinstance(exc, ParseError):
        return f"PARSE_EXIT_{exc.exit_code}: {exc}"
    if isinstance(exc, LedgerError):
        return f"APPLY_LEDGER_REJECTED: {exc}"
    return f"{type(exc).__name__}: {exc}"


class AgentMdPipelineService:
    """喂Agent模式管线：解析（MinerU）→ NER → 映射草稿 → 确认 → 出稿落盘。"""

    def __init__(
        self,
        mineru_client=None,
        ocr=None,
        ner=None,
        entity_types: list | None = None,
        output_dir: str | None = None,
        task_store: AgentMdTaskStore | None = None,
    ):
        self.mineru = mineru_client if mineru_client is not None else _default_mineru()
        self.ocr = ocr if ocr is not None else _default_ocr()
        self.ner = ner if ner is not None else _default_ner()
        self.entity_types = list(entity_types) if entity_types else []
        self.output_dir = Path(output_dir or settings.OUTPUT_DIR)
        self._tasks: dict[str, AgentMdTask] = {}
        self._lock = asyncio.Lock()  # 全局串行解析（spec §1）
        # Issue#282：任务索引持久层。None = 不落盘（单测裸构造）；生产 singleton
        # 由 get_agent_md_pipeline() 注入全局 store。
        self.task_store = task_store
        # 并发 confirm 串行化：后到者看到 COMPLETED 直接返回，不得把已完成任务判死
        self._confirm_lock = asyncio.Lock()
        self._sync_loop: asyncio.AbstractEventLoop | None = None  # 仅 *_nowait 测试驱动用

    # ---- 对外（router）----
    async def create_task(
        self, file_path: str, filename: str, owner_id: str = "local_user"
    ) -> AgentMdTask:
        """登记任务（PARSING）并后台启动 Stage1，立即返回。"""
        task = self._register(file_path, filename, owner_id)
        asyncio.ensure_future(self._run_stage1(task))
        return task

    def get_task(self, task_id: str) -> AgentMdTask | None:
        # Issue#282：内存未命中回落 DB——重启后待审阅任务仍可 status/mapping/confirm/下载
        task = self._tasks.get(task_id)
        if task is not None:
            return task
        if self.task_store is None:
            return None
        row = self.task_store.load(task_id)
        if row is None:
            return None
        return self._restore_task(row)

    async def confirm(self, task_id: str, decisions: list[dict]) -> AgentMdTask:
        """Stage2：应用决策→占位替换出稿→三件套落盘→file_store 登记→COMPLETED。

        未知 task_id 抛 ValueError（router 先 get_task 拦截）；非 MAPPING_READY
        时任务置 FAILED（message="task not ready"）并原样返回。并发重复 confirm
        由 ``_confirm_lock`` 串行化：后到者看到 COMPLETED 直接返回既有任务。

        写盘顺序（Issue#282 两阶段提交）：先落 output_file_id → 写三产物 →
        登记 file_store → 单条 UPDATE 置 completed 且清 payload。任一步崩溃
        都停在 mapping_ready 且可重试；id 复用，重启时记录齐全则自愈。
        """
        async with self._confirm_lock:
            task = self.get_task(task_id)
            if task is None:
                raise ValueError(f"unknown task: {task_id}")
            if task.state == TaskState.COMPLETED:
                return task  # 幂等：并发/重复确认直接返回既有结果
            if task.state != TaskState.MAPPING_READY:
                task.state = TaskState.FAILED
                task.message = "task not ready"
                self._persist_meta(task)
                return task
            # Issue#375 run4：skill 草稿（ledger 审计区在）改走账本重跑渲染——
            # 与批量线 commit 分流同判据（按草稿形状，不按 flag）；**绝不**走下方
            # 占位符渲染链（映射值不是占位符，模型改文面不存在）。
            if task.ledger is not None:
                return self._confirm_skill(task, decisions)
            apply_decisions(task.mapping, decisions)
            # Issue#248：结构保全主路径——替换应用在 zip 官方结构化 md 上；
            # md 缺失回落拍平重建（legacy render_outputs，显式 warning 不静默）。
            # 渲染/对账任一闸失败 ⇒ 任务 FAILED（产物拒绝出厂），message 点名原因。
            if task.structured_md and task.structured_md.strip():
                try:
                    md, mapping_json, retained_json = render_outputs_on_structure(
                        task.structured_md, task.segs, task.entities, task.mapping)
                    verify_structure_integrity(task.structured_md, md)
                except ValueError as exc:
                    task.state = TaskState.FAILED
                    task.message = str(exc)
                    self._persist_meta(task)
                    return task
            else:
                task.warnings.append(
                    "structured_md_missing: zip 官方 .md 缺失，回落拍平重建（产物无表格结构保全）")
                md, mapping_json, retained_json = render_outputs(
                    task.segs, task.entities, task.mapping)
            # Issue#282 两阶段提交：先落 output_file_id，再写产物/登记；
            # 崩溃后重试复用同一 id，不会给同一任务留下重复产物行。
            output_file_id = task.output_file_id or str(uuid.uuid4())
            task.output_file_id = output_file_id
            self._persist_output_pending(task)
            stem = _friendly_stem(task.filename)
            ts = datetime.now().strftime("%Y%m%d_%H%M")
            short4 = output_file_id[:4]
            md_path = self.output_dir / f"{stem}_脱敏MD_{ts}_{short4}.md"
            mapping_path = self.output_dir / f"{stem}_映射表_{ts}_{short4}.json"
            retained_path = self.output_dir / f"{stem}_保留清单_{ts}_{short4}.json"
            self.output_dir.mkdir(parents=True, exist_ok=True)
            md_path.write_text(md, encoding="utf-8")
            mapping_path.write_text(
                json.dumps(mapping_json, ensure_ascii=False, indent=2), encoding="utf-8")
            retained_path.write_text(
                json.dumps(retained_json, ensure_ascii=False, indent=2), encoding="utf-8")
            task.output_file_id = output_file_id
            task.state = TaskState.COMPLETED
            task.stage = ""
            # file_store 登记（orphan 清理尊重 file_store 引用，main.py cleanup_orphan_files；
            # 键名必须是 vl_md_meta——main.py _known_file_store_paths 只认 output_path+vl_md_meta，
            # 终审 C3：旧键 agent_md_meta 不被识别，mapping/retained 会被孤儿清理删除）
            # Issue#282：来源显式标 agent_md + task_id，历史列表据此单独成页签并可「打开结果」。
            fms.file_store[output_file_id] = {
                "file_id": output_file_id,
                "filename": md_path.name,
                # original_filename 镜像：处理历史列表（GET /files）与行下载文件名都读这个键
                "original_filename": md_path.name,
                "output_path": str(md_path),
                "owner_id": task.owner_id,
                "file_type": FileType.TXT.value,
                "upload_source": "agent_md",
                "agent_md_task_id": task.task_id,
                "created_at": datetime.now().isoformat(),
                "vl_md_meta": {
                    "mapping_path": str(mapping_path),
                    "retained_path": str(retained_path),
                },
            }
            self._persist_completed(task)
            return task

    # ---- 测试驱动（同步骨架）----
    def create_task_nowait(
        self, file_path: str, filename: str, owner_id: str = "local_user"
    ) -> AgentMdTask:
        """仅测试用：同步驱动完整 Stage1。"""
        task = self._register(file_path, filename, owner_id)
        return self._run_sync(self._run_stage1(task))

    def confirm_nowait(self, task_id: str, decisions: list[dict]) -> AgentMdTask:
        """仅测试用：同步驱动 confirm。"""
        return self._run_sync(self.confirm(task_id, decisions))

    # ---- 内部 ----
    def _confirm_skill(self, task: AgentMdTask, decisions: list[dict]) -> AgentMdTask:
        """skill 草稿确认渲染（Issue#375 run4）：改判 = 修订账本 → 重跑 apply_ledger。

        与批量线 ``commit_agent_md_item`` 的 skill 分流完全同引擎（``commit_skill_ledger_item``）：
        先算后写（apply_ledger 校验不过零产物、任务 FAILED 带机读码）；产物三件套落
        OUTPUT_DIR，``_映射表_*.json`` 落映射表 v2（``engine: "skill"``），file_store
        登记 ``vl_md_meta.engine="skill"``（还原 v2 路由用）。
        """
        from app.services.agent_runtime.skill_engine import commit_skill_ledger_item

        file_info = {
            "file_id": task.task_id,
            "file_path": task.file_path,
            "filename": task.filename,
            "original_filename": task.filename,
            "owner_id": task.owner_id,
            "agent_md_draft": {
                "carrier": "mineru",
                "structured_md": task.structured_md,
                "segs": [],
                "entities": [],
                "mapping": [asdict(m) for m in task.mapping],
                "ledger": task.ledger,
                "run_summary": dict(task.run_summary or {}),
            },
        }
        try:
            patch = commit_skill_ledger_item(file_info, list(decisions or []), None)
        except Exception as exc:  # noqa: BLE001 —— LedgerError/ValueError 等校验面：显式失败，零半成品
            task.state = TaskState.FAILED
            task.message = _skill_failure_message(exc)
            self._persist_meta(task)
            return task
        # 两阶段提交（同 local 路径）：先落 output_file_id → 写登记 → completed
        output_file_id = task.output_file_id or str(uuid.uuid4())
        task.output_file_id = output_file_id
        self._persist_output_pending(task)
        meta = patch.get("vl_md_meta") if isinstance(patch.get("vl_md_meta"), dict) else {}
        fms.file_store[output_file_id] = {
            "file_id": output_file_id,
            "filename": str(patch.get("original_filename") or ""),
            "original_filename": str(patch.get("original_filename") or ""),
            "output_path": str(patch.get("output_path") or ""),
            "owner_id": task.owner_id,
            "file_type": FileType.TXT.value,
            "upload_source": "agent_md",
            "agent_md_task_id": task.task_id,
            "created_at": datetime.now().isoformat(),
            "vl_md_meta": {
                "mapping_path": str(meta.get("mapping_path") or ""),
                "retained_path": str(meta.get("retained_path") or ""),
                "engine": str(meta.get("engine") or ENGINE_SKILL),
                "carrier": str(meta.get("carrier") or "mineru"),
            },
        }
        task.state = TaskState.COMPLETED
        task.stage = ""
        self._persist_completed(task)
        return task

    def _register(self, file_path: str, filename: str, owner_id: str) -> AgentMdTask:
        task = AgentMdTask(
            task_id=str(uuid.uuid4()), state=TaskState.PARSING,
            stage="mineru", file_path=file_path, filename=filename, owner_id=owner_id,
        )
        self._tasks[task.task_id] = task
        self._persist_meta(task)
        return task

    # ---- Issue#282 持久化（best-effort，写盘失败不打断任务）----
    def _persist_meta(self, task: AgentMdTask) -> None:
        if self.task_store is None:
            return
        try:
            self.task_store.upsert_meta(task)
        except Exception:  # noqa: BLE001 —— 磁盘满/库损坏只降级列表，不影响任务
            logger.warning("agent_md task meta persist failed: %s", task.task_id, exc_info=True)

    def _persist_payload(self, task: AgentMdTask) -> None:
        if self.task_store is None:
            return
        try:
            self.task_store.save_payload(task, self._serialize_payload(task))
        except Exception:  # noqa: BLE001
            logger.warning("agent_md task payload persist failed: %s", task.task_id, exc_info=True)
            # 至少保住元数据，重启后会按「有元数据、无 payload」显式判 corrupt
            self._persist_meta(task)

    def _persist_output_pending(self, task: AgentMdTask) -> None:
        if self.task_store is None:
            return
        # 两阶段提交第一步失败必须中止：否则产物/登记已写而 id 未落库，
        # 重启后重试会换新 id，同一任务出现两条产物行（评审 M2）。
        try:
            self.task_store.mark_output_pending(task)
        except Exception:
            logger.error(
                "agent_md output id persist failed, abort confirm: %s", task.task_id,
                exc_info=True,
            )
            raise

    def _persist_completed(self, task: AgentMdTask) -> None:
        if self.task_store is None:
            return
        try:
            self.task_store.mark_completed(task)
        except Exception:  # noqa: BLE001
            logger.warning("agent_md task completed persist failed: %s", task.task_id, exc_info=True)

    @staticmethod
    def _serialize_payload(task: AgentMdTask) -> dict:
        return {
            "schema_version": PAYLOAD_SCHEMA_VERSION,
            "segs": [asdict(s) for s in task.segs],
            "entities": [e.model_dump(mode="json") for e in task.entities],
            "mapping": [asdict(m) for m in task.mapping],
            "structured_md": task.structured_md,
            "warnings": list(task.warnings),
            "dropped_blocks": dict(task.dropped_blocks or {}),
            "chars": int(task.chars or 0),
            "entity_types_used": list(task.entity_types_used or []),
            # Issue#375 run4：skill 引擎审计区（旧 payload 缺键 → 中性缺省，版本不变——
            # 旧形状严格为新增可选键，双向兼容）
            "ledger": task.ledger,
            "run_summary": dict(task.run_summary or {}),
            "engine": str(task.engine or ""),
        }

    def _restore_task(self, row: dict) -> AgentMdTask | None:
        """DB 行 → 内存任务；payload 坏/未知版本 fail-closed 为 failed。"""
        try:
            state = TaskState(str(row.get("state")))
        except ValueError:
            logger.error("agent_md task %s has unknown state %r", row.get("task_id"), row.get("state"))
            return None
        task = AgentMdTask(
            task_id=str(row["task_id"]),
            state=state,
            stage=str(row.get("stage") or ""),
            pages_done=int(row.get("pages_done") or 0),
            pages_total=int(row.get("pages_total") or 0),
            message=str(row.get("message") or ""),
            file_path=str(row.get("file_path") or ""),
            filename=str(row.get("filename") or ""),
            output_file_id=row.get("output_file_id"),
            owner_id=str(row.get("owner_id") or "local_user"),
        )
        if state == TaskState.MAPPING_READY:
            payload = self._load_payload(row)
            if payload is None:
                if self.task_store is not None:
                    try:
                        self.task_store.mark_payload_corrupt(task.task_id)
                    except Exception:  # noqa: BLE001
                        logger.warning("agent_md payload corrupt mark failed: %s", task.task_id, exc_info=True)
                task.state = TaskState.FAILED
                task.message = PAYLOAD_CORRUPT_MESSAGE
            else:
                task.segs = payload["segs"]
                task.entities = payload["entities"]
                task.mapping = payload["mapping"]
                task.structured_md = payload["structured_md"]
                task.warnings = payload["warnings"]
                task.dropped_blocks = payload["dropped_blocks"]
                task.chars = payload["chars"]
                task.entity_types_used = payload["entity_types_used"]
                task.ledger = payload["ledger"]
                task.run_summary = payload["run_summary"]
                task.engine = payload["engine"]
        if state == TaskState.MAPPING_READY:
            self._heal_pending_output(task)
        self._tasks[task.task_id] = task
        return task

    def _heal_pending_output(self, task: AgentMdTask) -> bool:
        """Recover a crash between artifact registration and completed UPDATE.

        Only heals when the registered record and all three files are present;
        otherwise the task stays mapping_ready and the retry reuses the id.
        """
        if not task.output_file_id:
            return False
        try:
            record = fms.file_store.get(task.output_file_id)
        except Exception:  # noqa: BLE001
            logger.warning("agent_md heal: file_store lookup failed", exc_info=True)
            return False
        if not isinstance(record, dict):
            return False
        meta = record.get("vl_md_meta") if isinstance(record.get("vl_md_meta"), dict) else {}
        paths = (record.get("output_path"), meta.get("mapping_path"), meta.get("retained_path"))
        if not all(isinstance(p, str) and p and Path(p).exists() for p in paths):
            return False
        task.state = TaskState.COMPLETED
        task.message = ""
        if self.task_store is not None:
            try:
                self.task_store.mark_completed(task)
            except Exception:  # noqa: BLE001
                logger.warning("agent_md heal: mark_completed failed", exc_info=True)
        logger.info("agent_md task healed to completed: %s", task.task_id)
        return True

    def _load_payload(self, row: dict) -> dict | None:
        raw = row.get("payload_json")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            logger.error("agent_md task %s payload is not valid json", row.get("task_id"))
            return None
        if not isinstance(data, dict) or data.get("schema_version") != PAYLOAD_SCHEMA_VERSION:
            logger.error("agent_md task %s payload schema unsupported", row.get("task_id"))
            return None
        try:
            ledger = data.get("ledger")
            # 草稿形状判据（is_skill_draft 同款）：非 dict / entries 非数组一律按无账本
            # 处理（旧 payload / 损坏 payload 都落 local 归属，不猜 skill）。
            if not (isinstance(ledger, dict) and isinstance(ledger.get("entries"), list)):
                ledger = None
            return {
                "segs": [Seg(**x) for x in data.get("segs") or []],
                "entities": [Entity.model_validate(x) for x in data.get("entities") or []],
                "mapping": [MappingItem(**x) for x in data.get("mapping") or []],
                "structured_md": data.get("structured_md"),
                "warnings": [str(w) for w in data.get("warnings") or []],
                "dropped_blocks": dict(data.get("dropped_blocks") or {}),
                "chars": int(data.get("chars") or 0),
                "entity_types_used": [str(t) for t in data.get("entity_types_used") or []],
                "ledger": ledger,
                "run_summary": dict(data.get("run_summary") or {}),
                "engine": str(data.get("engine") or ""),
            }
        except (TypeError, ValueError, KeyError):
            logger.error("agent_md task %s payload shape invalid", row.get("task_id"), exc_info=True)
            return None

    def _run_sync(self, coro):
        """在服务私有事件循环上跑协程（复用同一循环，保持 Lock 绑定一致）。"""
        if self._sync_loop is None or self._sync_loop.is_closed():
            self._sync_loop = asyncio.new_event_loop()
        return self._sync_loop.run_until_complete(coro)

    async def _run_stage1(self, task: AgentMdTask) -> AgentMdTask:
        """Stage1：读文件→MinerU 解析（全局串行锁）→清洗→NER→映射草稿。

        Issue#375 run4：``AGENT_MD_ENGINE=skill``（默认）走 skill 引擎（与批量线
        ``_run_agent_md`` 同引擎同契约，见 :meth:`_run_stage1_skill`）；``local``
        走下方旧 NER 链（**字节级不动**，对照/救火用）。
        """
        from app.core.agent_md_runtime import resolve_agent_md_engine

        engine_now = resolve_agent_md_engine()
        if engine_now == ENGINE_SKILL:
            return await self._run_stage1_skill(task)
        task.engine = engine_now  # 分支即记录真实引擎（此行之外 local 链字节级不动）
        # 评审 rider：Stage1 进行中（等锁/解析/NER 的任一 await 窗口）confirm 都会把
        # 任务判 FAILED（"task not ready"）——此后状态机不得再推进（复活会导致迟到
        # 的 confirm 绕过就绪校验出稿）。was_failed 覆盖等锁窗口被 line 内
        # ``task.state = PARSING/NER_RUNNING`` 覆写丢失的情况。
        was_failed = task.state == TaskState.FAILED
        dead = False  # 终审 I1：锁内任一 await 窗口后被判死，后续一律不覆写不推进
        try:
            async with self._lock:
                file_bytes = Path(task.file_path).read_bytes()
                task.pages_total = max(1, _pdf_page_count(file_bytes))
                job_id = await self.mineru.submit(file_bytes=file_bytes, filename=task.filename)
                if task.state == TaskState.FAILED:  # submit 窗口内被判死不得覆写回 PARSING
                    dead = True
                else:
                    task.state = TaskState.PARSING

                def on_progress(done: int, total: int) -> None:
                    task.pages_done, task.pages_total = done, total

                result = await self.mineru.wait_result(job_id, on_progress=on_progress)
            # 门⑥挂账②：sidecar 任务级 warnings（去重/部分 range/page_count 缺失）留痕日志
            for _sw in getattr(result, "warnings", ()) or []:
                logger.warning("mineru sidecar warning: %s", _sw)
            if dead or task.state == TaskState.FAILED or was_failed:
                return task
            task.state = TaskState.NER_RUNNING
            task.stage = "ner"
            self._persist_meta(task)
            # Issue#248：留存 zip 官方结构化 md（#248 确认渲染的替换载体）；
            # 缺失置 None（confirm 回落拍平重建并显式 warning）
            task.structured_md = (getattr(result, "md", "") or "").strip() or None
            # 终审 C1：sidecar v2 为外层按页嵌套形态（Task 0 §6c），先归一化成扁平 v1
            segs, warns, dropped, source = self._choose_representation(result)
            task.dropped_blocks = {
                "empty_table": dropped.empty_table_blocks,
                "empty_table_pages": list(dropped.empty_table_pages),
                "unhandled": dict(dropped.dropped_block_types),
                "source": source,
            }
            if segs is None:  # 两路都解析不出正文：显式失败，禁"0 映射静默就绪"
                task.state = TaskState.FAILED
                # Issue#219：失败形态区分（AC5 矩阵）——4.x 单路空 / 未知形状点名 /
                # 3.x 双路空，机读原因码统一 parse_no_text（前端零改动）
                if getattr(result, "mineru4_docs", None):
                    task.message = ("parse_no_text: MinerU 4.x 产物未解析出任何正文"
                                    "（docvortex_middle 路 0 字符或文档 pages 不一致）")
                elif getattr(result, "unknown_jsons", None):
                    # 只点名文件名（owner 自见面）；产物内容不进任何告警
                    task.message = ("parse_no_text: MinerU 产物 schema 无法识别"
                                    f"（未知 JSON: {', '.join(result.unknown_jsons)}）")
                else:
                    task.message = "parse_no_text: MinerU 未解析出任何正文（v1/v2 两路均 0 字符）"
                task.warnings.extend(warns)
                self._persist_meta(task)
                return task
            task.chars = _body_chars(segs)
            segs, more = enrich_image_blocks(segs, result.images, self.ocr)
            task.warnings.extend(warns)
            task.warnings.extend(more)
            task.segs = segs
            chunks = chunk_segments(segs)
            # run_ner 就地平移 Entity 偏移——每任务只调一次
            entity_types = self.entity_types or self._resolve_entity_types(task.owner_id)
            task.entity_types_used = sorted(_entity_type_ids(entity_types))
            entities, _ = await run_ner(chunks, entity_types, self.ner)
            # Issue#281 续：数字类 PII/微信 ID 正则补层（模型召回兜底）
            entities = merge_regex_entities(
                entities, segs, _entity_type_ids(entity_types))
            task.entities = entities
            task.mapping = build_mapping_draft(entities)
            if task.state == TaskState.FAILED:  # NER await 窗口内被判死同样不复活
                self._persist_meta(task)
                return task
            task.state = TaskState.MAPPING_READY
            self._persist_payload(task)
        except Exception as exc:  # noqa: BLE001 —— 单任务失败不拖垮服务
            task.state = TaskState.FAILED
            task.message = f"{type(exc).__name__}: {exc}"
            self._persist_meta(task)
        return task

    async def _run_stage1_skill(self, task: AgentMdTask) -> AgentMdTask:
        """Stage1 skill 分支（Issue#375 run4）：与批量线 ``_run_agent_md`` 同引擎同契约。

        ``run_skill_engine``（parse → agent 账本 → apply_ledger 全量 fail-closed）
        → 任务态 = 草稿契约 ``{structured_md, mapping(账本派生), ledger, run_summary,
        segs: []}``。失败显式 FAILED（机读码前缀，失败三段式卡按 ``CODE: …`` 取码），
        **不回落 local**（§4/§7-1：自动降级会产出未经本引擎校验的脱敏件）。与
        local 链共用全局解析锁（旧链 NER 本就在锁内，并发语义不变）；确认在飞时
        判死语义与 local 链同款（评审 rider）。
        """
        from app.services.agent_runtime.skill_engine import run_skill_engine

        was_failed = task.state == TaskState.FAILED
        try:
            async with self._lock:
                if was_failed or task.state == TaskState.FAILED:
                    return task
                task.engine = ENGINE_SKILL
                task.state = TaskState.PARSING
                task.stage = "parse"
                self._persist_meta(task)

                def _on_progress(stage: str, done: int, total: int, code: str) -> None:
                    # 过程面：只透 stage（§6.1 不许插值伪造——页级计数在解析完成后
                    # 一次性给真实值，解析中途无分度）。判死窗口内不覆写。
                    if task.state == TaskState.FAILED:
                        return
                    task.stage = stage

                file_info = {
                    "file_id": task.task_id,
                    "file_path": task.file_path,
                    "filename": task.filename,
                    "original_filename": task.filename,
                    "owner_id": task.owner_id,
                }
                draft = await run_skill_engine(
                    file_info,
                    job_id=task.task_id,
                    item_id=task.task_id,
                    on_progress=_on_progress,
                )
                if was_failed or task.state == TaskState.FAILED:
                    return task  # 判死不得推进（与 local 链同款 rider）
                self._apply_skill_draft(task, draft)
                task.state = TaskState.MAPPING_READY
                self._persist_payload(task)
        except Exception as exc:  # noqa: BLE001 —— 单任务失败不拖垮服务
            task.state = TaskState.FAILED
            task.message = _skill_failure_message(exc)
            self._persist_meta(task)
        return task

    def _apply_skill_draft(self, task: AgentMdTask, draft: dict) -> None:
        """skill 草稿 → 任务态（与批量线 file_store 草稿同一契约形状）。"""
        task.segs = []
        task.entities = []
        task.structured_md = str(draft.get("structured_md") or "")
        task.mapping = [
            MappingItem(
                id=str(m.get("id") or ""),
                original_text=str(m.get("original_text") or ""),
                entity_type=str(m.get("entity_type") or ""),
                replacement=str(m.get("replacement") or ""),
                excluded=bool(m.get("excluded")),
                action=str(m.get("action") or ""),
                page=m.get("page") if isinstance(m.get("page"), int) else None,
                note=str(m.get("note") or ""),
            )
            for m in draft.get("mapping") or []
            if isinstance(m, dict)
        ]
        ledger = draft.get("ledger")
        task.ledger = ledger if isinstance(ledger, dict) else None
        task.run_summary = dict(draft.get("run_summary") or {})
        pages = int(task.run_summary.get("pages") or 0)
        if pages > 0:
            task.pages_total = pages
            task.pages_done = pages
        task.stage = ""

    @staticmethod
    def _choose_representation(result) -> tuple[list[Seg] | None, list[str], CleanStats, str]:
        """Issue#212 双表示守卫 + Issue#219 4.x 分流：按产物 schema 选表示并告警。

        返回 (segs, warns, 观测侧 stats, 命中来源)；选不出正文时 segs 为 None
        （调用方判 FAILED，按来源写 parse_no_text 形态消息）。

        Issue#219 v4 分支（起手先探，优先于 3.x）：docvortex.middle 单表示，
        不走 v1/v2 双表示守卫（守卫空转）——但以 zip 内官方 .md 为参照做比值守卫
        ``docvortex_shortfall``（无回落可用，warning-only）；文档 pages 去重后
        仍 >1 份 ⇒ fail-closed。

        3.x 双表示守卫（Issue#212，逐字保持）：
        - v1 缺失（客户端未拿到）→ 用 v2 + `dual_representation_unavailable`；
        - v2 丢表或整体归零，且正文明显少于 v1 → 回落 v1（`winner=content_list_v1`）；
        - v1 反而更多但 v2 没有丢表（典型=水印/重复放大把 v1 撑大）→ 留在 v2；
        - 两路接近 → 用 v2（管线主路径），不告警。
        """
        if getattr(result, "mineru4_docs", None):
            flat, norm_warns = normalize_docvortex(result.mineru4_docs)
            v4_stats = CleanStats()
            v4_segs, v4_warns = clean_segments(flat, stats=v4_stats)
            # 门⑥ M-4：归一层告警与 clean 层告警统一 v4: 前缀（grep 取数一个口径）
            warns = [f"v4: {w}" for w in norm_warns]
            if getattr(result, "unknown_jsons", None):
                warns.append(f"schema_unknown_json: {', '.join(result.unknown_jsons)}")
            if getattr(result, "content_list_v1", None) or getattr(result, "content_list_v2", None):
                warns.append("mixed_schema_v4_wins: zip 同时含 4.x 与 3.x 表示，已按 4.x 解析")
            if any("mineru4_multiple_docs" in w for w in norm_warns):
                # pages 去重后仍 >1 份（R1）：fail-closed，盲拼会把导出 md 全文翻倍；
                # 门⑥ M-1：失败路径也要带上 clean 层告警（观测面不缺一截）
                warns.extend(f"v4: {w}" for w in v4_warns)
                return None, warns, v4_stats, "docvortex_middle"
            # 挂账③：mixed 线索只在上方统一 append 一次（此前此处重复 append 同一条）
            v4_chars = _body_chars(v4_segs)
            if v4_chars == 0:
                warns.extend(f"v4: {w}" for w in v4_warns)
                return None, warns, v4_stats, "docvortex_middle"
            md = getattr(result, "md", "") or ""
            md_chars = markdown_body_chars(md) if md.strip() else 0
            if md_chars == 0:
                # R4 + 门⑥ M-2：md 缺位与 md 无正文同一显式语义——守卫跳过必须留痕
                warns.append("docvortex_md_missing: zip 内 .md 缺失或无正文字符，比值守卫跳过")
            elif v4_chars < DOC_VORTEX_MD_RATIO * md_chars:
                    warns.append("docvortex_shortfall: v4 正文显著少于 zip 内官方 md "
                                 f"v4={v4_chars} md={md_chars}")
            warns.extend(f"v4: {w}" for w in v4_warns)
            return v4_segs, warns, v4_stats, "docvortex_middle"

        warns: list[str] = []
        if getattr(result, "unknown_jsons", None):
            # 对称行为（R3）：3.x 有正文仍出稿，但未知形状必须点名不静默
            warns.append(f"schema_unknown_json: {', '.join(result.unknown_jsons)}")
        v2_stats = CleanStats()
        v2_segs, v2_warns = clean_segments(
            normalize_content_list(result.content_list_v2), stats=v2_stats)
        v1_stats = CleanStats()
        v1_segs, v1_warns = clean_segments(
            normalize_content_list(result.content_list_v1), stats=v1_stats)
        v2_chars, v1_chars = _body_chars(v2_segs), _body_chars(v1_segs)

        # 门⑥ I6：两路皆空必须判"没解析出正文"——即使 v1 缺失也不能当"识别完 0 实体"
        if v1_chars == 0 and v2_chars == 0:
            if getattr(result, "unknown_jsons", None):
                return None, warns, v2_stats, "unknown"  # AC5③：点名形态
            return None, warns, v2_stats, "none"
        if not result.content_list_v1:
            warns.append("dual_representation_unavailable: mineru 产物缺 v1 content_list")
            warns.extend(f"v2: {w}" for w in v2_warns)
            return v2_segs, warns, v2_stats, "content_list_v2"
        if v1_chars == 0:
            warns.append(
                f"dual_representation_shortfall: winner=content_list_v2 v1=0 v2={v2_chars}")
            warns.extend(f"v2: {w}" for w in v2_warns)
            return v2_segs, warns, v2_stats, "content_list_v2"
        if v2_chars == 0:
            warns.append(
                f"dual_representation_shortfall: winner=content_list_v1 v1={v1_chars} v2=0")
            warns.extend(f"v1: {w}" for w in v1_warns)
            return v1_segs, warns, v2_stats, "content_list_v1"
        short = v2_chars < GUARD_RATIO * v1_chars
        if short and v2_stats.empty_table_blocks > 0:
            warns.append("dual_representation_shortfall: winner=content_list_v1 "
                         f"v1={v1_chars} v2={v2_chars}")
            warns.extend(f"v1: {w}" for w in v1_warns)
            return v1_segs, warns, v2_stats, "content_list_v1"
        if short:
            # v2 没丢表但正文比 v1 少一截：多半是 v1 侧被水印/重复文本撑大，不盲取较大者
            warns.append("dual_representation_shortfall: winner=content_list_v2 "
                         f"v1={v1_chars} v2={v2_chars}")
            warns.extend(f"v2: {w}" for w in v2_warns)
            return v2_segs, warns, v2_stats, "content_list_v2"
        if v1_chars < GUARD_RATIO * v2_chars:
            warns.append("dual_representation_shortfall: winner=content_list_v2 "
                         f"v1={v1_chars} v2={v2_chars}")
        warns.extend(f"v2: {w}" for w in v2_warns)
        return v2_segs, warns, v2_stats, "content_list_v2"

    @staticmethod
    def _resolve_entity_types(owner_id: str | None) -> list:
        """缺省实体类型解析（终审 C2）：与 #66 同款口径——默认九类清单经
        ``resolve_requested_entity_types`` 按 owner 三态配置过滤（停用不识别、
        自定义项一等公民）。显式构造参数优先，仅在 entity_types 为空时调用。"""
        from app.services.entity_type_service import (
            EntityTypeConfig,
            resolve_requested_entity_types,
        )
        from app.services.vl_md_pipeline_service import VL_MD_DEFAULT_TYPE_IDS

        defaults = list(VL_MD_DEFAULT_TYPE_IDS)
        # 供料产物面向下游 AI：微信/支付宝账号是身份类标识，默认纳入兜底范围；
        # owner 在识别范围里显式停用则仍按配置过滤（resolve 负责三态）。
        if "WECHAT_ALIPAY" not in defaults:
            defaults.append("WECHAT_ALIPAY")
        resolved = resolve_requested_entity_types(defaults, owner_id or None)
        # 2026-11-12 真卷事故：该类型未登记进类型库，`resolve` 对未知 id 静默
        # continue → 补层拿到的 type_ids 里没有它，正则命中全被「未启用」过滤，
        # 微信/支付宝 ID 静默漏打码（当时 0 残留纯属 NER 恰好标成电话）。这里在
        # 供料链路内补一个**只走正则**的合成配置（use_llm=False，不喂模型）。
        if not any(getattr(t, "id", "") == "WECHAT_ALIPAY" for t in resolved):
            resolved.append(EntityTypeConfig(
                id="WECHAT_ALIPAY",
                name="支付账号",
                use_llm=False,
                description="微信/支付宝账号（wxid_ 等），仅正则兜底，不参与 NER 打标",
            ))
        return resolved


def _entity_type_ids(types) -> set[str]:
    """把类型配置对象/字符串/dict 统一成类型 id 集合。

    ``resolve_requested_entity_types`` 返回 ``EntityTypeConfig`` 对象，直接
    ``str(t)`` 出来的是 repr（不是 id）——2026-11-12 真卷回归：正则补层拿到
    这串 repr 后把所有项当「未启用」全部过滤，86 页卷 24 个身份证号静默漏打码。
    """
    ids: set[str] = set()
    for t in types or []:
        if isinstance(t, str):
            ids.add(t)
            continue
        if isinstance(t, dict):
            value = t.get("id") or t.get("type_id")
        else:
            value = getattr(t, "id", None) or getattr(t, "type_id", None)
        if value:
            ids.add(str(value))
    return ids


_ILLEGAL_FILENAME_CHARS = re.compile(r'[/\\:*?"<>|]')


def _friendly_stem(filename: str) -> str:
    """原文件名 → 导出文件名前缀:去扩展名、非法字符与路径分隔符→下划线、
    空白折叠、截断 60 字符;清空后兜底 "document"。"""
    stem = (filename or "").rsplit(".", 1)[0] if filename else ""
    stem = _ILLEGAL_FILENAME_CHARS.sub("_", stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    stem = stem[:60].strip()
    return stem or "document"


def _pdf_page_count(pdf_bytes: bytes) -> int:
    import fitz

    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        return doc.page_count


def _default_mineru():
    from app.services.mineru_parse_client import MineruParseClient

    return MineruParseClient()


def _default_ocr():
    from app.services.ocr_service import ocr_service  # 该文件底部全局单例

    return ocr_service


def _default_ner():
    from app.services.hybrid_ner_service import HybridNERService

    return HybridNERService()


_pipeline: AgentMdPipelineService | None = None


def get_agent_md_pipeline() -> AgentMdPipelineService:
    """惰性单例工厂：首次调用才构建真实依赖（router 每请求调用；测试 monkeypatch 接缝）。"""
    global _pipeline
    if _pipeline is None:
        # 生产 singleton 注入全局任务索引；单测裸构造（task_store=None）不落盘
        _pipeline = AgentMdPipelineService(task_store=get_agent_md_task_store())
    return _pipeline
