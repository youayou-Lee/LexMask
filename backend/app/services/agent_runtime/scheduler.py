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
import re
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

# Issue#395 O1 修订（冷评审）：agent_stdout.log 体积上限——--json 流含 thinking/
# tool_result 原文片段，无界落盘会在 run 目录堆出大文件；超限截断（头部保留，
# 时间线前段足够定位轮次）。run 目录本身是敏感位置（原文.md/ledger.json 已在），
# 本日志不新增暴露面，仅继承 run 目录生命周期。
_AGENT_STDOUT_MAX_BYTES = 16 * 1024 * 1024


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


class AgentConfigError(AgentRuntimeError):
    """Issue#419：运行时 LLM 配置无法按声明生效——显式失败，不静默用错配置。"""

    def __init__(self, message: str):
        super().__init__(message, code="AGENT_CONFIG_ERROR")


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


def _agent_env(spec: dict[str, Any], overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    # Issue#419：活跃 LLM profile 的 key/端点逐 run 覆盖（最后写，赢过 os.environ）
    if overrides:
        env.update(overrides)
    env["AGENT_LEDGER_PATH"] = str(spec["ledger_path"])
    env["AGENT_MD_PATH"] = str(spec.get("md_path") or "")
    env["AGENT_RUN_DIR"] = str(spec.get("run_dir") or "")
    env["AGENT_SPEC_VERSION"] = str(spec.get("spec_version") or "")
    env["AGENT_PAGES"] = str(spec.get("pages") or 0)
    # Issue#385：源卷路径（疑值看图渲染源；缺省空 = wrapper 不拷贝，看图 fallback zip_extracted）
    env["AGENT_SOURCE_PATH"] = str(spec.get("source_path") or "")
    # Issue#401：原件对齐双输入——页图目录 + 对齐底稿落点（缺省空 = 任务书按纯 OCR 口径）
    env["AGENT_PAGE_IMAGES_DIR"] = str(spec.get("page_images_dir") or "")
    env["AGENT_ALIGNED_MD_PATH"] = str(spec.get("aligned_md_path") or "")
    return env


# Issue#419：vendored patch 的 --patch 参数形态（与路径同串或相邻 argv 两种 wrapper 写法）。
# 门⑥ I-1：路径可被引号包裹（wrapper 是部署侧配置，引号与否不受本仓控制）——
# 引号必须并入捕获并在替换时原样保留，否则残留尾引号把后续参数吞进未闭合引号。
_PATCH_ARG_INLINE_RE = re.compile(r'(?P<head>--patch\s+)(?P<q>["\']?)(?P<path>\S*agent-profile-patch\.yml)(?P=q)')


def _swap_patch_arg(cmd: list[str], new_path: str) -> tuple[list[str], bool]:
    """把 cmd 里指向 vendored patch 的 ``--patch`` 参数换指到本次 run 的生成 patch。

    覆盖两种 wrapper 形态：``--patch <path>`` 与路径同串（生产 wrapper 的大
    ``bash -c`` 串，含可选引号包裹）、``--patch`` 与路径相邻两个 argv。
    找不到 vendored patch 形态 → ``(原 cmd, False)``，由调用方 fail-closed
    （不静默用错模型）。门⑥ M-1：替换必须走 lambda——替换串若直接拼路径，
    路径含 ``\\g<0>`` 等序列会被 re 当组引用解释。
    """
    swapped = False
    out: list[str] = []
    for part in cmd:
        new_part, n = _PATCH_ARG_INLINE_RE.subn(
            lambda m, _p=new_path: f'{m.group("head")}{m.group("q")}{_p}{m.group("q")}',
            part,
        )
        if n:
            swapped = True
        out.append(new_part)
    if not swapped:
        for i, part in enumerate(out):
            if part.strip() == "--patch" and i + 1 < len(out) and out[i + 1].endswith("agent-profile-patch.yml"):
                out[i + 1] = new_path
                swapped = True
                break
    return out, swapped


def _apply_llm_profile(record: dict[str, Any]) -> None:
    """Issue#419：活跃 LLM profile 逐 run 注入（免重启）。

    无运行时配置 → 什么都不动（现状逐字节兼容）。有活跃 profile：
      1. ``DEEPSEEK_API_KEY/BASE_URL`` 覆盖 env（存 ``record["env_overrides"]``）；
      2. 模型/maxTokens/effort 有覆盖 → 生成 patch 落 run 目录并换 ``--patch``
         指向；wrapper 无 patch 通道 → ``AgentConfigError``（不静默用错模型）；
      3. 生效摘要（永无 key）落 run 目录 ``agent_md_llm_effective.json`` 作
         job 级证据（验收 #1：run 目录 wrapper/patch 可证）。
    """
    from app.core.agent_llm_runtime import (
        EFFECTIVE_SUMMARY_NAME,
        RUNTIME_PATCH_NAME,
        effective_summary,
        render_patch,
        resolve_active_profile,
    )

    profile = resolve_active_profile()
    if profile is None:
        return
    record["env_overrides"] = {
        "DEEPSEEK_API_KEY": profile.api_key,
        "DEEPSEEK_BASE_URL": profile.base_url,
    }
    run_dir = Path(str(record["spec"].get("run_dir") or "."))
    patch_text = render_patch(profile)
    patch_written = False
    if patch_text is not None:
        patch_path = run_dir / RUNTIME_PATCH_NAME
        patch_path.write_text(patch_text, encoding="utf-8")
        new_cmd, swapped = _swap_patch_arg(record["cmd"], str(patch_path))
        if not swapped:
            raise AgentConfigError(
                "LLM profile 声明了模型/推理参数覆盖，但 wrapper 命令里找不到 "
                "--patch agent-profile-patch.yml 通道——拒绝静默用错模型，请检查 AGENT_MD_AGENT_CMD"
            )
        record["cmd"] = new_cmd
        patch_written = True
    summary = effective_summary(profile, patch=patch_written)
    try:
        (run_dir / EFFECTIVE_SUMMARY_NAME).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8",
        )
    except OSError as exc:
        # 证据落盘失败不阻断任务本身，但要留痕（观测面）
        logger.warning("[agent-runtime] task=%s LLM 生效摘要落盘失败: %s",
                       record["task_id"][:8], type(exc).__name__)
    logger.info(
        "[agent-runtime] task=%s LLM profile=%s applied (patch=%s)",
        record["task_id"][:8], profile.id, patch_written,
    )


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
            # Issue#419：活跃 LLM profile 逐 run 注入（env 覆盖 + 可选 patch 换路）。
            # 无运行时配置 = 完全不动（现状逐字节兼容）；配置无法按声明生效 = fail-closed。
            _apply_llm_profile(record)
            ledger_path = Path(spec["ledger_path"])
            if ledger_path.exists():
                ledger_path.unlink()  # 续跑不重判：旧账本先清，避免假成功
            # Issue#415：同一 run_dir 重试复用目录——先清本次 attempt 的日志，
            # 防止「本次无输出」时把上一次现场当成本次（旧日志=误导性伪现场）。
            run_dir = Path(spec.get("run_dir") or ".")
            for name in ("agent_stdout.log", "agent_stderr.log"):
                try:
                    (run_dir / name).unlink(missing_ok=True)
                except OSError as exc:
                    # 清理失败=旧日志可能残留成「本次现场」的误导来源，必须留痕
                    logger.warning("[agent-runtime] task=%s 清理旧日志 %s 失败: %s",
                                   task_id[:8], name, type(exc).__name__)
            proc = subprocess.run(  # noqa: S603 - 命令由运维配置（AGENT_MD_AGENT_CMD），非用户输入
                record["cmd"],
                cwd=str(spec.get("run_dir") or "."),
                env=_agent_env(spec, overrides=record.get("env_overrides")),
                capture_output=True,
                timeout=float(spec.get("timeout_sec") or 1800.0),
                check=False,
            )
            # Issue#395 O1：agent stdout 落 run 目录 agent_stdout.log——wrapper 用
            # `dsh headless --json` 时即逐轮 NDJSON 事件流（step_start/step_end），
            # 离线可解析逐轮时间线；无输出=空文件（不伪造内容）。
            # Issue#415：生产 wrapper 在 shell 内把 agent 输出重定向进同名日志
            # （proc.stdout 为空），此时不得用空 stdout 覆写——否则 agent 崩溃现场
            # 被收集器自己抹成 0 字节；proc.stderr 另落 agent_stderr.log。
            run_dir = Path(spec.get("run_dir") or ".")
            try:
                _persist_agent_logs(run_dir, proc.stdout, proc.stderr)
            except OSError as exc:
                logger.warning("[agent-runtime] task=%s agent 日志落盘失败: %s",
                               task_id[:8], type(exc).__name__)
            _warn_if_not_ndjson(task_id, proc.stdout)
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
        except AgentConfigError as exc:
            # Issue#419：运行时 LLM 配置无法按声明生效（如 wrapper 无 patch 通道）——
            # 显式失败，不静默用错模型；消息已可读，直接落账。
            ms = int((time.perf_counter() - started) * 1000)
            self._fail(record, exc.code, str(exc), stage=stage, ms=ms)
        except subprocess.TimeoutExpired as exc:
            # Issue#395 O1 修订：超时路径也落 agent_stdout.log——TimeoutExpired.stdout
            # 携带部分输出，O1 的目标场景（长时/超时 run）最需要时间线。
            # Issue#415：exc.stdout 为空（wrapper 自写日志）时保留现场，不覆写。
            run_dir = Path(spec.get("run_dir") or ".")
            try:
                _persist_agent_logs(run_dir, exc.stdout, exc.stderr)
            except OSError as log_exc:
                logger.warning("[agent-runtime] task=%s 超时路径 agent 日志落盘失败: %s",
                               task_id[:8], type(log_exc).__name__)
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


def _persist_agent_logs(run_dir: Path, stdout: bytes | None, stderr: bytes | None) -> None:
    """Issue#415：agent 日志落盘（成功/失败/超时三路共用）。

    - ``stdout`` 非空 → 覆写 ``agent_stdout.log``（既有 #395 行为）；
    - ``stdout`` 为空且文件不存在 → 建空文件（#395 口径：无输出=空文件，不伪造）；
    - ``stdout`` 为空但文件**已存在** → 保留原内容：生产 wrapper 在 shell 内把
      agent 输出重定向进同名日志，调度器拿到的 stdout 必然为空，覆写=把 agent
      崩溃现场（dsh 真实报错）抹成 0 字节（``_run_task`` 开跑前已清上一次残留，
      此处文件存在即本次 attempt 所写）；
    - ``stderr`` 非空 → 落 ``agent_stderr.log``（wrapper 自身错误，不再静默丢弃）。
    两个日志与同目录原文/账本同敏感级别，继承 run 目录生命周期。
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "agent_stdout.log"
    if stdout:
        log_path.write_bytes(_cap_stdout(stdout))
    elif not log_path.exists():
        log_path.write_bytes(b"")
    if stderr:
        (run_dir / "agent_stderr.log").write_bytes(_cap_stdout(stderr))


def _cap_stdout(stdout: bytes | None) -> bytes:
    """Issue#395 O1 修订（冷评审）：stdout 体积上限——超限时按**行边界**截断
    （保留 cap 内最后一条完整行，不把 JSON 行拦腰截断），尾部追加一行 JSON
    截断标记（保持 NDJSON 可解析性：标记本身是合法 JSON 行）。
    无输出=空 bytes（不伪造内容）。"""
    if not stdout:
        return b""
    if len(stdout) <= _AGENT_STDOUT_MAX_BYTES:
        return stdout
    head = stdout[:_AGENT_STDOUT_MAX_BYTES]
    cut = head.rfind(b"\n")
    kept = head[:cut + 1] if cut >= 0 else b""
    marker = json.dumps({
        "type": "status", "phase": "stdout_truncated",
        "original_bytes": len(stdout), "kept_bytes": len(kept),
    }, ensure_ascii=False).encode("utf-8") + b"\n"
    return kept + marker


def _warn_if_not_ndjson(task_id: str, stdout: bytes | None) -> None:
    """Issue#395 O1 修订（冷评审）：逐行检查**全部**非空行——任一行非 JSON 即告警
    （首行合法、后续混入文本也能抓出）；wrapper 先打 banner 再出 NDJSON 时
    首行 banner 会告警一次，属预期（banner 确实不是事件流的一部分）。
    只告警不阻断：判据是 agent 是否产出合法账本，日志形态不影响判定。"""
    if not stdout:
        return
    bad = 0
    for ln in stdout.splitlines():
        if not ln.strip():
            continue
        try:
            json.loads(ln)
        except (ValueError, UnicodeDecodeError):
            bad += 1
    if bad:
        logger.warning(
            "[agent-runtime] task=%s agent_stdout.log 含 %d 行非 JSON——wrapper 可能未带 "
            "`dsh headless --json`（Issue#395 O1），下游按 NDJSON 解析会失败",
            task_id[:8], bad,
        )
