"""Issue#375 §1 agent 运行时调度器（MVP：进程内起 agent 进程）。

接口按「未来独立服务」形状设计（submit / get_result 两个动词，task_id 句柄），
MVP 实现是进程内线程 + 子进程；将来换成独立服务时调用方零改动。

    task_id = rt.submit(run_dir, spec)          # 立即返回，后台跑
    result  = rt.get_result(task_id)            # {status, ledger, outputs, events, error}
    result  = rt.wait(task_id, timeout=...)     # 阻塞到终态（或超时返回 running）

职责边界：**只跑 agent 进程**（第②步判读 → ledger.json）。解析（第①步）与
改文（第③步 apply_ledger）由调用方（``task_queue_pipelines._run_agent_md``）负责，
本模块不碰。这样调度器可独立演进/独立部署，而 fail-closed 判据留在库化三件套里。

失败一律显式（``status=failed`` + 机读码），**绝不回落 local 引擎**（§4/§7-1）。
agent 未配置（``AGENT_MD_AGENT_CMD`` 空且 spec 未给）= ``AgentNotConfiguredError``
（``code=AGENT_NOT_CONFIGURED``），fail-closed。
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.agent_runtime.events import RunEventStore, sanitize_text

logger = logging.getLogger(__name__)

PENDING = "pending"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
TERMINAL = (SUCCEEDED, FAILED)


class AgentRuntimeError(RuntimeError):
    """agent 运行时显式失败（``code`` 为机读码，message 已过 PII 探针）。"""

    def __init__(self, message: str, code: str = "AGENT_RUNTIME_ERROR"):
        super().__init__(message)
        self.code = code


class AgentNotConfiguredError(AgentRuntimeError):
    """agent 命令未配置——fail-closed，不回落 local。"""

    def __init__(self, message: str = "agent 命令未配置（AGENT_MD_AGENT_CMD 为空且 spec 未给 agent_cmd）"):
        super().__init__(message, code="AGENT_NOT_CONFIGURED")


class UnknownTaskError(AgentRuntimeError):
    """task_id 不存在（进程重启/写错句柄）——显式失败，不静默返回空。"""

    def __init__(self, task_id: str):
        super().__init__(f"未知 task_id: {task_id}", code="UNKNOWN_TASK")


def resolve_agent_cmd(spec: dict[str, Any]) -> list[str]:
    """命令三级解析：spec.agent_cmd > settings.AGENT_MD_AGENT_CMD > 未配置。

    ``AGENT_MD_AGENT_CMD`` 支持 JSON 数组（``["python3","/path/agent.py"]``）或
    普通命令行字符串（按 shell 词法切分）。空/空白 = 未配置。
    """
    raw = spec.get("agent_cmd")
    if isinstance(raw, (list, tuple)) and raw:
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        return _split_cmd(raw)

    configured = str(getattr(settings, "AGENT_MD_AGENT_CMD", "") or "").strip()
    if not configured:
        raise AgentNotConfiguredError()
    return _split_cmd(configured)


def _split_cmd(raw: str) -> list[str]:
    raw = raw.strip()
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list) and parsed:
            return [str(x) for x in parsed]
    return shlex.split(raw)


def _agent_env(spec: dict[str, Any]) -> dict[str, str]:
    env = dict(os.environ)
    env["AGENT_LEDGER_PATH"] = str(spec["ledger_path"])
    env["AGENT_MD_PATH"] = str(spec.get("md_path") or "")
    env["AGENT_RUN_DIR"] = str(spec.get("run_dir") or "")
    env["AGENT_SPEC_VERSION"] = str(spec.get("spec_version") or "")
    env["AGENT_PAGES"] = str(spec.get("pages") or 0)
    # Issue#385：源卷路径（疑值看图渲染源；缺省空 = wrapper 不拷贝，看图 fallback zip_extracted）
    env["AGENT_SOURCE_PATH"] = str(spec.get("source_path") or "")
    return env


class AgentRuntime:
    """进程内 agent 运行时（MVP 形态；接口按独立服务形状设计）。"""

    def __init__(self, root: str | Path | None = None, events: RunEventStore | None = None) -> None:
        self._events = events or RunEventStore(root=root)
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}

    # -- 生命周期 ---------------------------------------------------------

    def submit(self, run_dir: str | Path, spec: dict[str, Any]) -> str:
        """登记任务并后台起 agent 进程，立即返回 task_id。

        ``spec["event_key"]`` 为用户面事件流的键（缺省 = task_id）；调用方（skill 引擎）
        传 job/item 坐标系的键，让解析/判读/自检三段事件落在同一条流里。
        agent 未配置 → ``AgentNotConfiguredError``（fail-closed，不建任务）。
        """
        cmd = resolve_agent_cmd(spec)  # 未配置在此抛错
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        spec = dict(spec)
        spec.setdefault("run_dir", str(run_dir))
        spec.setdefault("ledger_path", str(run_dir / "ledger.json"))
        spec.setdefault("md_path", str(run_dir / "原文.md"))
        spec.setdefault("spec_version", "1.0")
        spec.setdefault("pages", 0)
        spec.setdefault("timeout_sec", 1800.0)
        stage = str(spec.get("stage") or "ledger")
        task_id = uuid.uuid4().hex[:16]

        record: dict[str, Any] = {
            "task_id": task_id,
            "event_key": str(spec.get("event_key") or task_id),
            "status": PENDING,
            "spec": spec,
            "cmd": cmd,
            "stage": stage,
            "ledger": None,
            "outputs": {},
            "events": [],
            "error": None,
            "started_at": time.time(),
        }
        with self._lock:
            self._tasks[task_id] = record

        self._events.append(record["event_key"], "stage_started", stage=stage,
                            pages=int(spec.get("pages") or 0))

        record["status"] = RUNNING
        thread = threading.Thread(
            target=self._run_task, args=(record,), name=f"agent-runtime-{task_id}", daemon=True,
        )
        thread.start()
        return task_id

    def get_result(self, task_id: str) -> dict[str, Any]:
        """任务当前状态快照（不阻塞）。未知 task_id → ``UnknownTaskError``。"""
        record = self._get(task_id)
        return self._snapshot(record)

    def wait(self, task_id: str, timeout: float | None = None) -> dict[str, Any]:
        """阻塞到终态；超时返回当前快照（status 仍为 running）。"""
        record = self._get(task_id)
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while record["status"] not in TERMINAL:
            if deadline is not None and time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        return self._snapshot(record)

    def _get(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            record = self._tasks.get(str(task_id))
        if record is None:
            raise UnknownTaskError(str(task_id))
        return record

    def _snapshot(self, record: dict[str, Any]) -> dict[str, Any]:
        events = self._events.read(record["event_key"])
        return {
            "task_id": record["task_id"],
            "event_key": record["event_key"],
            "status": record["status"],
            "stage": record["stage"],
            "ledger": record["ledger"],
            "outputs": dict(record["outputs"]),
            "events": events,
            "error": dict(record["error"]) if record["error"] else None,
        }

    # -- 执行 -------------------------------------------------------------

    def _run_task(self, record: dict[str, Any]) -> None:
        task_id = record["task_id"]
        spec = record["spec"]
        stage = record["stage"]
        started = time.perf_counter()
        try:
            ledger_path = Path(spec["ledger_path"])
            if ledger_path.exists():
                ledger_path.unlink()  # 续跑不重判：旧账本先清，避免假成功
            proc = subprocess.run(  # noqa: S603 - 命令由运维配置（AGENT_MD_AGENT_CMD），非用户输入
                record["cmd"],
                cwd=str(spec.get("run_dir") or "."),
                env=_agent_env(spec),
                capture_output=True,
                timeout=float(spec.get("timeout_sec") or 1800.0),
                check=False,
            )
            ms = int((time.perf_counter() - started) * 1000)
            if proc.returncode != 0:
                self._fail(record, f"AGENT_EXIT_{proc.returncode}",
                           f"agent 进程退出码 {proc.returncode}", stage=stage, ms=ms)
                return
            if not ledger_path.is_file():
                self._fail(record, "AGENT_NO_LEDGER",
                           "agent 进程成功退出但未产出 ledger.json", stage=stage, ms=ms)
                return
            try:
                ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                self._fail(record, "LEDGER_UNREADABLE",
                           f"ledger.json 不可读/非法 JSON: {type(exc).__name__}", stage=stage, ms=ms)
                return
            entries = ledger.get("entries") if isinstance(ledger, dict) else None
            count = len(entries) if isinstance(entries, list) else 0
            record["ledger"] = ledger
            record["outputs"] = {"ledger": str(ledger_path), "run_dir": str(spec.get("run_dir") or "")}
            record["status"] = SUCCEEDED
            self._events.append(record["event_key"], "stage_done", stage=stage, entries=count, ms=ms)
            self._events.append(record["event_key"], "run_done", stage=stage, entries=count, ms=ms)
            logger.info("[agent-runtime] task=%s stage=%s entries=%d ms=%d", task_id[:8], stage, count, ms)
        except subprocess.TimeoutExpired:
            ms = int((time.perf_counter() - started) * 1000)
            self._fail(record, "AGENT_TIMEOUT",
                       f"agent 进程超时（{spec.get('timeout_sec')}s）", stage=stage, ms=ms)
        except OSError as exc:
            ms = int((time.perf_counter() - started) * 1000)
            self._fail(record, "AGENT_SPAWN_ERROR",
                       f"agent 进程无法启动: {type(exc).__name__}", stage=stage, ms=ms)
        except Exception as exc:  # noqa: BLE001 - 运行时任何异常都必须显式落账，不许静默
            ms = int((time.perf_counter() - started) * 1000)
            self._fail(record, "AGENT_RUNTIME_ERROR",
                       f"agent 运行时异常: {type(exc).__name__}", stage=stage, ms=ms)

    def _fail(self, record: dict[str, Any], code: str, message: str, *, stage: str, ms: int) -> None:
        record["status"] = FAILED
        record["error"] = {"code": code, "message": sanitize_text(message)}
        self._events.append(record["event_key"], "stage_failed", stage=stage, code=code, ms=ms)
        self._events.append(record["event_key"], "run_failed", stage=stage, code=code, ms=ms)
        logger.warning("[agent-runtime] task=%s failed code=%s %s",
                       record["task_id"][:8], code, message)
