"""Issue#375 §6.1 过程事件契约（白名单制，零原文）。

**过程 ≠ 判定**：本模块只承载「agent 在哪一步/动没动/跑了多久」——
stage 枚举 + 页数 + 计数（账本条数/替换处数/存疑值数）+ 轮次 + 耗时 + 机读码。
判定面（quote/note/location/存疑图/stdout/prompt/自由文本）**没有通道**：
白名单里没有这些字段名，误传即整事件拒写（不是静默丢弃，计数可查）。

与 ``page_event_log``（Issue#279 诊断面）的关系：**两套存储、两套 schema**。
page_event_log 是运维诊断面（DATA_DIR/logs/<job_id>/<item_id>.jsonl，字段多、含
message_sanitized/traceback_frames）；本模块是用户面（DATA_DIR/agent_runs/<task_id>/
events.jsonl，字段只有 8 个白名单位）。两者不共享写入器、不共享目录、不共享计数。

落地三件（§6.1）：① schema 白名单（本模块 ``validate_event``）；② CI 正则用例
（``probe_hits``，身份证/手机号/长数字命中即拒写）；③ 事件继承任务级鉴权
（run_events 按 task_id 分目录，鉴权在任务详情 API 层按 job 归属校验）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 五段式过程模型（含 page_render）（§6.1）：解析 / 判读 / 自检 / 出产物。
# 不是五步等分——五步时长语义不同（判读分钟级、改文秒级）。
STAGES: tuple[str, ...] = ("parse", "page_render", "ledger", "apply", "package")


@dataclass(frozen=True)
class EventSchema:
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


# 白名单只允许 8 个字段位：stage / 页数 / 计数×3 / 轮次 / 耗时 / 机读码。
# 任何其它字段名（quote/note/location/suspect_png/stdout/prompt/message…）= 拒写整事件。
EVENT_SCHEMAS: dict[str, EventSchema] = {
    "run_started": EventSchema(required=("stage",), optional=("pages",)),
    "stage_started": EventSchema(required=("stage",), optional=("pages", "round")),
    "stage_done": EventSchema(
        required=("stage",),
        # code（Issue#401）：降级披露面（如 PAGE_RENDER_SKIPPED_NON_PDF）——读侧白名单
        # 不收就会被静默剥掉，恰好违反 D6 禁静默；向后兼容（旧事件无 code）。
        optional=("pages", "entries", "replacements", "suspects", "round", "ms", "code"),
    ),
    "stage_failed": EventSchema(
        required=("stage", "code"), optional=("pages", "round", "ms"),
    ),
    "run_done": EventSchema(
        required=("stage",),
        optional=("entries", "replacements", "round", "ms"),
    ),
    "run_failed": EventSchema(
        required=("stage", "code"), optional=("pages", "round", "ms"),
    ),
}

# 计数/页数/轮次/耗时必须是 int（bool 是 int 子类，显式排除）；机读码只允许大写字母数字下划线。
_CODE_RE = re.compile(r"^[A-Z0-9_]+$")
_INT_FIELDS = ("pages", "entries", "replacements", "suspects", "round", "ms")

# PII 探针（与 page_event_log 同族表；用户面再独立钉一份，避免两套存储互相牵连）
PII_PROBE_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("id_card", re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")),
    ("mobile", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("bank_card", re.compile(r"(?<!\d)\d{13,19}(?!\d)")),
    ("long_cjk", re.compile(r"[\u4e00-\u9fff]{20,}")),
)


def probe_hits(text: str) -> list[str]:
    """返回命中的 PII 探针名（空列表=干净）。CI 正则用例与写入器共用本表。"""
    return [name for name, pattern in PII_PROBE_RES if pattern.search(text or "")]


def _short_hash(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8", "ignore")).hexdigest()[:10]


def sanitize_text(text: str, *, limit: int = 200) -> str:
    """截断 + PII 探针替换（替换值带内容哈希：同值同替、可对账、不可逆）。"""
    raw = str(text or "")
    if not raw:
        return ""
    out = raw
    for name, pattern in PII_PROBE_RES:
        out = pattern.sub(lambda m, _n=name: f"<redacted:{_n}:{_short_hash(m.group(0))}>", out)
    return out[:limit]


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_event(event: str, fields: dict[str, Any]) -> str | None:
    """纯函数校验。返回拒绝原因码；``None``=通过。

    原因码：``unknown_event`` / ``unknown_field``（含缺必填、类型/取值非法）。
    """
    schema = EVENT_SCHEMAS.get(event)
    if schema is None:
        return "unknown_event"
    allowed = set(schema.required) | set(schema.optional)
    if any(k not in allowed for k in fields):
        return "unknown_field"
    if any(k not in fields for k in schema.required):
        return "unknown_field"
    stage = fields.get("stage")
    if stage is not None and stage not in STAGES:
        return "unknown_field"
    for key in _INT_FIELDS:
        if key in fields and not _is_int(fields[key]):
            return "unknown_field"
    if "round" in fields and fields["round"] < 1:
        return "unknown_field"
    code = fields.get("code")
    if code is not None and (not isinstance(code, str) or not _CODE_RE.match(code)):
        return "unknown_field"
    for value in fields.values():
        if isinstance(value, str) and probe_hits(value):
            return "pii"
    return None


# ---------------------------------------------------------------------------
# 用户面 run_events 存储（与 page_event_log 诊断面解耦）
# ---------------------------------------------------------------------------

_stats_lock = threading.Lock()
_stats: dict[str, int] = {
    "written": 0,
    "dropped_unknown_event": 0,
    "dropped_unknown_field": 0,
    "dropped_pii": 0,
    "dropped_unserializable": 0,
    "write_errors": 0,
}
_warned: set[str] = set()


def _bump(counter: str) -> None:
    with _stats_lock:
        _stats[counter] = _stats.get(counter, 0) + 1


def _warn_once(cause: str, message: str) -> None:
    with _stats_lock:
        first = cause not in _warned
        _warned.add(cause)
    if first:
        logger.warning("%s", message)


def reset_stats() -> None:
    """清计数器与一次性告警（仅测试注入路径使用）。"""
    global _stats, _warned
    with _stats_lock:
        _stats = {k: 0 for k in _stats}
        _warned = set()


def stats() -> dict[str, int]:
    with _stats_lock:
        return dict(_stats)


def safe_component(value: str) -> str:
    """路径成分消毒：只留字母数字 _ - .；前导点剥掉、空/纯点钉成 '_'（不逃逸存储根）。"""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or "")).lstrip(".")
    return cleaned or "_"


class RunEventStore:
    """用户面过程事件存储：``<root>/<task_id>/events.jsonl``（每任务一文件）。

    ``root`` 缺省 = ``settings.DATA_DIR/agent_runs``（可用 ``AGENT_MD_RUN_DIR`` 覆盖）；
    与 ``page_event_log`` 的 ``DATA_DIR/logs`` 完全分离——用户面停摆不牵连诊断面。
    """

    def __init__(self, root: str | Path | None = None) -> None:
        self._root_override = str(root) if root else ""

    def root(self) -> Path:
        if self._root_override:
            return Path(self._root_override)
        configured = str(getattr(settings, "AGENT_MD_RUN_DIR", "") or "").strip()
        if configured:
            return Path(configured)
        return Path(str(settings.DATA_DIR)) / "agent_runs"

    def task_dir(self, task_id: str) -> Path:
        return self.root() / safe_component(task_id)

    def append(self, task_id: str, event: str, /, **fields: Any) -> bool:
        """唯一写入口。返回是否落盘；任何丢弃/失败只计数与一次性告警，绝不上抛。

        前两个形参 positional-only：调用方字段名与 task_id/event 同名时落入 **fields，
        不会触发 TypeError（docstring 承诺「绝不上抛」的边界情况）。
        """
        reason = validate_event(event, fields)
        if reason == "unknown_event":
            _bump("dropped_unknown_event")
            _warn_once("unknown_event", f"run_events: unknown event type rejected: {event!r}")
            return False
        if reason == "unknown_field":
            _bump("dropped_unknown_field")
            _warn_once("unknown_field", f"run_events: event {event} rejected (reason={reason})")
            return False
        if reason == "pii":
            _bump("dropped_pii")
            _warn_once("pii", f"run_events: event {event} rejected (reason=pii)")
            return False
        record: dict[str, Any] = {
            "ts": _utc_iso(),
            "task_id": str(task_id),
            "event": event,
        }
        record.update(fields)
        try:
            line = (json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        except (TypeError, ValueError):
            _bump("dropped_unserializable")
            _warn_once("unserializable", f"run_events: event {event} has unserializable value, dropped")
            return False
        try:
            directory = self.task_dir(task_id)
            directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(directory / "events.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                os.write(fd, line)  # O_APPEND：单次 write
            finally:
                os.close(fd)
            _bump("written")
            return True
        except OSError as exc:
            _bump("write_errors")
            _warn_once("write_error", f"run_events: write failed ({getattr(exc, 'errno', '?')})")
            return False

    def stats(self) -> dict[str, int]:
        """写入器计数快照（written + 各 dropped_* + write_errors）。"""
        return stats()

    def read(self, task_id: str) -> list[dict[str, Any]]:
        """读某任务全部事件（坏行跳过，不抛）。"""
        path = self.task_dir(task_id) / "events.jsonl"
        if not path.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out


def _utc_iso() -> str:
    from datetime import UTC, datetime
    return datetime.now(UTC).isoformat(timespec="milliseconds")


# 惰性导入 settings，避免模块导入期就把配置拖进来（测试注入 root 时更干净）。
from app.core.config import settings  # noqa: E402
