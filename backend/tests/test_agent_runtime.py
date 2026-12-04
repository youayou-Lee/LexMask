"""Issue#375 子任务 2：agent_runtime 调度器 + 过程事件契约 + AGENT_MD_ENGINE flag 双分支。

覆盖：
  * 调度器生命周期（submit → wait → get_result 形状 / 未知 task_id 显式失败）
  * 过程事件白名单（未声明字段拒写：quote/note/location 注入必须被拒）
  * 过程事件零原文（机读码里夹身份证/手机号/长数字 → 拒写）
  * run_events 用户面存储与 page_event_log 诊断面解耦（不同根、不同文件）
  * flag 解析（默认 skill / env local / 运行时 json 覆盖）
  * ``_run_agent_md`` 双分支（skill 走新路径；local 原链字节级不动）
  * 假 agent 全链（parse → agent 进程 → apply_ledger → 草稿形态）
  * agent 未配置 → 显式失败 fail-closed（不回落 local）

全部合成 PII、无网络、无真实案卷、无固定 /tmp 路径（一律 ``tmp_path``）。
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

import pytest

from app.core.config import settings
from app.services.agent_runtime import (
    AgentNotConfiguredError,
    AgentRuntime,
    AgentRuntimeError,
    RunEventStore,
    UnknownTaskError,
)
from app.services.agent_runtime.events import (
    EVENT_SCHEMAS,
    STAGES,
    probe_hits,
    validate_event,
)
from app.services.agent_runtime.events import reset_stats as _reset_event_stats
from app.services.task_queue import SimpleTaskQueue, TaskItem


def _write_real_pdf(path):
    """fitz 生成单页迷你 PDF（#401 页图渲染 fail-closed 需要真实可解析源卷）。"""
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "hello")
    doc.save(str(path))
    doc.close()
    return path


@pytest.fixture(autouse=True)



def _isolate_event_stats():
    """写入器计数是模块级全局——每例前后归零，避免跨例污染。"""
    _reset_event_stats()
    yield
    _reset_event_stats()

FAKE_AGENT = '''\
import json, os, sys
ledger = {
    "ledger_version": "1.0",
    "spec_version": "2.2",
    "source_file": "卷.pdf",
    "entries": [
        {"id": "E001", "quote": "张三", "page": 1, "location": "正文",
         "type": "人名", "action": "pseudonym", "replacement": "张某1", "note": "主名"},
        {"id": "E002", "quote": "330102198804125512", "page": 1, "location": "正文",
         "type": "身份证", "action": "mask", "replacement": "330102********5512",
         "note": "出生日期中段"},
    ],
}
aligned_path = os.environ.get("AGENT_ALIGNED_MD_PATH") or ""
if aligned_path:
    open(aligned_path, "w", encoding="utf-8").write(open(os.environ["AGENT_MD_PATH"], encoding="utf-8").read())
path = os.environ["AGENT_LEDGER_PATH"]
with open(path, "w", encoding="utf-8") as f:
    json.dump(ledger, f, ensure_ascii=False)
print("fake agent done")
'''

MD_TEXT = "# 执行情况报告\n\n申请人张三，身份证号330102198804125512，于2023年5月1日转入￥50,000.00。\n"


def _write_fake_agent(tmp_path: Path) -> Path:
    p = tmp_path / "fake_agent.py"
    p.write_text(FAKE_AGENT, encoding="utf-8")
    return p


def _spec(run_dir: Path, agent_cmd, *, pages: int = 2, timeout_sec: float = 60.0) -> dict:
    return {
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        "ledger_path": str(run_dir / "ledger.json"),
        "spec_version": "2.2",
        "pages": pages,
        "timeout_sec": timeout_sec,
        "agent_cmd": list(agent_cmd),
    }


def _fake_parse(tmp_path: Path):
    """假 MinerU 解析：写 原文.md + middle.json，返回 parse_file 的 summary 形状。"""

    def _parse(src, *, run_dir=None, **kwargs):
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "原文.md").write_text(MD_TEXT, encoding="utf-8")
        (run_dir / "middle.json").write_text("{}", encoding="utf-8")
        return {
            "source_file": Path(src).name,
            "md_chars": len(MD_TEXT),
            "md_nonws_chars": len(MD_TEXT),
            "run_dir": str(run_dir),
            "md_path": str(run_dir / "原文.md"),
            "middle_path": str(run_dir / "middle.json"),
        }

    return _parse


class _FakeFileStore(dict):
    def get(self, key):
        return dict.__getitem__(self, key) if dict.__contains__(self, key) else None

    def set(self, key, value):
        dict.__setitem__(self, key, value)


class _MiniStore:
    """足以支撑 ``_run_agent_md`` 的最小 JobStore 替身。"""

    def __init__(self) -> None:
        self.progress: list[tuple] = []
        self.status: list[tuple] = []

    def get_job(self, job_id):
        return {"status": "processing", "config_json": "{}", "job_type": "agent_batch"}

    def get_item(self, item_id):
        return {"status": "pending"}

    def update_item_progress(self, item_id, **kwargs):
        self.progress.append((item_id, kwargs))

    def update_item_status(self, item_id, status, error_message=None):
        self.status.append((item_id, getattr(status, "value", str(status)), error_message))

    def update_item_performance(self, item_id, patch, **kwargs):
        pass

    def touch_job_updated(self, job_id):
        pass

    def get_item_performance(self, item_id):
        return {}


def _task(item_id: str = "item-1") -> TaskItem:
    return TaskItem(
        job_id="job-375", item_id=item_id, file_id=f"file-{item_id}",
        task_type="recognition", meta={},
    )


# ---------------------------------------------------------------------------
# 调度器生命周期
# ---------------------------------------------------------------------------

def test_submit_lifecycle_and_result_shape(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    rt = AgentRuntime(root=tmp_path / "agent_runs")
    spec = _spec(run_dir, [sys.executable, str(_write_fake_agent(tmp_path))])

    task_id = rt.submit(run_dir, spec)
    assert isinstance(task_id, str) and task_id

    result = rt.wait(task_id, timeout=60.0)
    assert result["status"] == "succeeded"
    assert set(result) >= {"status", "ledger", "outputs", "events"}
    assert result["ledger"]["entries"][0]["id"] == "E001"
    assert result["outputs"]["ledger"] == str(run_dir / "ledger.json")
    events = result["events"]
    # 调度器只跑 agent（判读）段：run_started 由调用方（skill 引擎）发
    assert [e["event"] for e in events][:2] == ["stage_started", "stage_done"]
    assert events[0]["stage"] == "ledger"
    assert any(e["event"] == "run_done" for e in events)


def test_get_result_unknown_task_raises(tmp_path: Path):
    rt = AgentRuntime(root=tmp_path / "agent_runs")
    with pytest.raises(UnknownTaskError):
        rt.get_result("no-such-task")


def test_agent_failure_is_explicit_and_fail_closed(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    failing = tmp_path / "failing_agent.py"
    failing.write_text("import sys\nsys.stderr.write('boom')\nsys.exit(7)\n", encoding="utf-8")
    rt = AgentRuntime(root=tmp_path / "agent_runs")
    spec = _spec(run_dir, [sys.executable, str(failing)])

    task_id = rt.submit(run_dir, spec)
    result = rt.wait(task_id, timeout=60.0)
    assert result["status"] == "failed"
    assert result["ledger"] is None
    assert result["error"]["code"] == "AGENT_EXIT_7"
    assert any(e["event"] == "run_failed" for e in result["events"])


def test_agent_timeout_is_explicit(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    slow = tmp_path / "slow_agent.py"
    slow.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    rt = AgentRuntime(root=tmp_path / "agent_runs")
    spec = _spec(run_dir, [sys.executable, str(slow)], timeout_sec=0.5)

    task_id = rt.submit(run_dir, spec)
    result = rt.wait(task_id, timeout=60.0)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "AGENT_TIMEOUT"


def test_unconfigured_agent_is_explicit_failure(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    rt = AgentRuntime(root=tmp_path / "agent_runs")
    spec = _spec(run_dir, [])
    with pytest.raises(AgentNotConfiguredError) as exc:
        rt.submit(run_dir, spec)
    assert exc.value.code == "AGENT_NOT_CONFIGURED"


# ---------------------------------------------------------------------------
# 过程事件契约（白名单 / 零原文）
# ---------------------------------------------------------------------------

def test_event_schema_whitelist_rejects_undeclared_fields(tmp_path: Path):
    store = RunEventStore(root=tmp_path / "runs")
    assert store.append("t1", "stage_done", stage="apply", entries=3) is True
    # 判定面字段（quote/note/location）不在白名单 → 整事件拒写
    assert store.append("t1", "stage_done", stage="apply", quote="张三") is False
    assert store.append("t1", "stage_done", stage="apply", note="主名") is False
    assert store.append("t1", "stage_done", stage="apply", location="正文") is False
    assert store.append("t1", "stage_done", stage="apply", suspect_png="a.png") is False
    assert store.append("t1", "stage_done", stage="apply", stdout="x") is False

    events = store.read("t1")
    assert len(events) == 1
    stats = store.stats()
    assert stats["written"] == 1
    assert stats["dropped_unknown_field"] == 5


def test_event_whitelist_rejects_unknown_event_and_bad_values(tmp_path: Path):
    store = RunEventStore(root=tmp_path / "runs")
    assert store.append("t1", "quote_stream", stage="ledger") is False
    assert store.append("t1", "stage_done", stage="judge") is False  # 非法 stage
    assert store.append("t1", "stage_done") is False  # 缺必填 stage
    assert store.append("t1", "stage_done", stage="apply", pages="3") is False  # 非 int
    assert store.append("t1", "stage_done", stage="apply", pages=True) is False  # bool 不算 int
    assert store.append("t1", "stage_done", stage="apply", code="lower_case") is False
    assert store.read("t1") == []
    stats = store.stats()
    assert stats["dropped_unknown_event"] == 1
    assert stats["dropped_unknown_field"] == 5


def test_event_zero_pii_in_machine_code(tmp_path: Path):
    store = RunEventStore(root=tmp_path / "runs")
    assert store.append("t1", "stage_failed", stage="ledger", code="ID_330102198804125512") is False
    assert store.append("t1", "stage_failed", stage="ledger", code="PHONE_13800001234") is False
    assert store.append("t1", "stage_failed", stage="ledger", code="CARD_6222020200112345677") is False
    assert store.append("t1", "stage_failed", stage="ledger", code="LEDGER_INVALID") is True
    assert store.read("t1")[0]["code"] == "LEDGER_INVALID"
    assert store.stats()["dropped_pii"] == 3


def test_probe_hits_covers_id_mobile_long_digits():
    assert "id_card" in probe_hits("330102198804125512")
    assert "mobile" in probe_hits("13800001234")
    assert "bank_card" in probe_hits("6222020200112345677")
    assert probe_hits("LEDGER_INVALID") == []


def test_event_schema_declares_five_stages_and_whitelisted_fields():
    assert STAGES == ("parse", "page_render", "ledger", "apply", "package")
    allowed = set()
    for schema in EVENT_SCHEMAS.values():
        allowed |= set(schema.required) | set(schema.optional)
    # 白名单只允许：stage/页数/计数/轮次/耗时/机读码
    assert allowed == {"stage", "pages", "entries", "replacements", "suspects", "round", "ms", "code"}


def test_validate_event_pure_function():
    assert validate_event("stage_done", {"stage": "apply", "entries": 1}) is None
    assert validate_event("stage_done", {"stage": "apply", "quote": "x"}) == "unknown_field"
    assert validate_event("nope", {}) == "unknown_event"


def test_run_events_store_is_decoupled_from_page_event_log(tmp_path: Path):
    """用户面 run_events 与诊断面 page_event_log 不同根、不同文件布局。"""
    from app.services import page_event_log

    page_root = tmp_path / "page_logs"
    page_event_log.set_log_root(str(page_root))
    page_event_log.reset_for_tests()
    try:
        page_event_log.set_event_context("job-1", "item-1", "file-1")
        page_event_log.log_event("ner_done", entities=3)

        store = RunEventStore(root=tmp_path / "agent_runs")
        store.append("task-1", "stage_done", stage="apply", entries=2)

        assert (page_root / "job-1" / "item-1.jsonl").is_file()
        assert (tmp_path / "agent_runs" / "task-1" / "events.jsonl").is_file()
        # 两个存储互不写入对方目录
        assert not (page_root / "task-1").exists()
        assert not (tmp_path / "agent_runs" / "job-1").exists()
    finally:
        page_event_log.set_log_root("")
        page_event_log.reset_for_tests()


def test_run_events_reject_path_escape(tmp_path: Path):
    store = RunEventStore(root=tmp_path / "agent_runs")
    assert store.append("../escape", "stage_done", stage="apply") is True
    assert (tmp_path / "agent_runs" / "_escape" / "events.jsonl").is_file()
    assert not (tmp_path / "escape").exists()


# ---------------------------------------------------------------------------
# flag：AGENT_MD_ENGINE
# ---------------------------------------------------------------------------

def test_engine_flag_default_is_skill(monkeypatch, tmp_path: Path):
    from app.core.agent_md_runtime import resolve_agent_md_engine

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_MD_ENGINE", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_ENGINE", "skill", raising=False)
    assert resolve_agent_md_engine() == "skill"


def test_engine_flag_env_local(monkeypatch, tmp_path: Path):
    from app.core.agent_md_runtime import resolve_agent_md_engine

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", "local")
    assert resolve_agent_md_engine() == "local"


def test_engine_flag_runtime_json_overrides_env(monkeypatch, tmp_path: Path):
    from app.core.agent_md_runtime import (
        AgentMdEngineRuntime,
        resolve_agent_md_engine,
        save_agent_md_runtime,
    )

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", "local")
    save_agent_md_runtime(AgentMdEngineRuntime(engine="skill"))
    assert resolve_agent_md_engine() == "skill"


def test_engine_flag_rejects_junk(monkeypatch, tmp_path: Path):
    from app.core.agent_md_runtime import resolve_agent_md_engine

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", "bogus")
    assert resolve_agent_md_engine() == "skill"  # 非法值回落默认（显式日志）


# ---------------------------------------------------------------------------
# _run_agent_md 双分支
# ---------------------------------------------------------------------------

def test_run_agent_md_local_branch_unchanged(monkeypatch, tmp_path: Path):
    """flag=local：原链（run_agent_md_stage1）被调用，新路径不被触碰。"""
    from app.services import agent_md_batch
    from app.services import file_management_service as fms

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", "local")
    monkeypatch.setattr(settings, "AGENT_MD_ENGINE", "local", raising=False)

    calls: list[str] = []

    async def _fake_stage1(fi, cfg, **kwargs):
        calls.append("stage1")
        return {"carrier": "text", "segs": [], "mapping": []}

    monkeypatch.setattr(agent_md_batch, "run_agent_md_stage1", _fake_stage1)

    store = _MiniStore()
    queue = SimpleTaskQueue(concurrency=1)
    queue._get_store = lambda: store
    monkeypatch.setattr(fms, "file_store", _FakeFileStore(
        {"file-item-1": {"file_id": "file-item-1", "file_type": "txt"}}))
    monkeypatch.setattr(fms, "_file_store_lock", asyncio.Lock())

    carrier = asyncio.run(queue._run_agent_md(_task(), {}))
    assert carrier == "text"
    assert calls == ["stage1"]


def test_run_agent_md_skill_branch_full_chain(monkeypatch, tmp_path: Path):
    """flag=skill（默认）：假 agent 全链 → 草稿形态钉住。"""
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", "skill")
    monkeypatch.setattr(settings, "AGENT_MD_ENGINE", "skill", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD", "", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_RUN_DIR", "", raising=False)
    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse(tmp_path))

    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)

    store = _MiniStore()
    queue = SimpleTaskQueue(concurrency=1)
    queue._get_store = lambda: store
    fs = _FakeFileStore({"file-item-1": {
        "file_id": "file-item-1", "file_path": str(src),
        "file_type": "pdf", "owner_id": "local_user",
    }})
    monkeypatch.setattr(fms, "file_store", fs)
    monkeypatch.setattr(fms, "_file_store_lock", asyncio.Lock())

    agent = _write_fake_agent(tmp_path)
    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps([sys.executable, str(agent)]), raising=False,
    )

    carrier = asyncio.run(queue._run_agent_md(_task(), {}))
    assert carrier == "mineru"

    draft = fs.get("file-item-1")["agent_md_draft"]
    assert draft["segs"] == []
    assert draft["carrier"] == "mineru"
    assert isinstance(draft["structured_md"], str) and "张三" in draft["structured_md"]
    # mapping = 账本派生
    by_id = {m["id"]: m for m in draft["mapping"]}
    assert by_id["E001"]["original_text"] == "张三"
    assert by_id["E001"]["replacement"] == "张某1"
    assert by_id["E001"]["excluded"] is False
    assert by_id["E001"]["entity_type"] == "人名"
    # ledger 审计区 + run_summary
    assert draft["ledger"]["entries"][0]["note"] == "主名"
    summary = draft["run_summary"]
    assert summary["spec_version"] == "2.2"
    assert summary["entries"] == 2
    assert summary["replacements"] == 2
    assert summary["engine"] == "skill"
    assert summary["parse_ms"] >= 0 and summary["apply_ms"] >= 0
    # 过程事件：四段中三段（package 属 commit 段）落在同一条用户面流里，零原文
    events = RunEventStore(root=tmp_path / "agent_runs").read(summary["event_key"])
    stages = [e["stage"] for e in events]
    assert stages[0] == "parse"
    assert {"parse", "page_render", "ledger", "apply"} <= set(stages)
    assert [e["event"] for e in events][0] == "run_started"
    assert events[-1]["event"] == "stage_done"
    for e in events:
        assert "quote" not in e and "note" not in e and "location" not in e
        for value in e.values():
            if isinstance(value, str):
                assert probe_hits(value) == []


def test_run_agent_md_skill_branch_unconfigured_agent_fails(monkeypatch, tmp_path: Path):
    """skill 分支 + agent 未配置 → 显式失败（fail-closed，不回落 local）。"""
    from app.services import agent_md_batch
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", "skill")
    monkeypatch.setattr(settings, "AGENT_MD_ENGINE", "skill", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD", "", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_RUN_DIR", "", raising=False)
    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse(tmp_path))

    async def _boom_stage1(*a, **k):
        raise AssertionError("local 链不得被调用（fail-closed：不自动降级）")

    monkeypatch.setattr(agent_md_batch, "run_agent_md_stage1", _boom_stage1)

    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    store = _MiniStore()
    queue = SimpleTaskQueue(concurrency=1)
    queue._get_store = lambda: store
    monkeypatch.setattr(fms, "file_store", _FakeFileStore({"file-item-1": {
        "file_id": "file-item-1", "file_path": str(src),
        "file_type": "pdf", "owner_id": "local_user",
    }}))
    monkeypatch.setattr(fms, "_file_store_lock", asyncio.Lock())

    with pytest.raises(AgentRuntimeError) as exc:
        asyncio.run(queue._run_agent_md(_task(), {}))
    assert exc.value.code == "AGENT_NOT_CONFIGURED"


def test_run_agent_md_skill_branch_agent_failure_is_explicit(monkeypatch, tmp_path: Path):
    """skill 分支 + agent 进程失败 → 机读码原样上抛（不回落 local、不静默成功）。"""
    from app.services import agent_md_batch
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", "skill")
    monkeypatch.setattr(settings, "AGENT_MD_ENGINE", "skill", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_RUN_DIR", "", raising=False)
    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse(tmp_path))

    async def _boom_stage1(*a, **k):
        raise AssertionError("local 链不得被调用")

    monkeypatch.setattr(agent_md_batch, "run_agent_md_stage1", _boom_stage1)

    failing = tmp_path / "failing_agent.py"
    failing.write_text("import sys\nsys.exit(9)\n", encoding="utf-8")
    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps([sys.executable, str(failing)]), raising=False,
    )

    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    store = _MiniStore()
    queue = SimpleTaskQueue(concurrency=1)
    queue._get_store = lambda: store
    fs = _FakeFileStore({"file-item-1": {
        "file_id": "file-item-1", "file_path": str(src),
        "file_type": "pdf", "owner_id": "local_user",
    }})
    monkeypatch.setattr(fms, "file_store", fs)
    monkeypatch.setattr(fms, "_file_store_lock", asyncio.Lock())

    with pytest.raises(AgentRuntimeError) as exc:
        asyncio.run(queue._run_agent_md(_task(), {}))
    assert exc.value.code == "AGENT_EXIT_9"
    # 失败不得留下半成品草稿
    assert "agent_md_draft" not in fs.get("file-item-1")


def test_skill_draft_is_loadable_by_existing_draft_contract(monkeypatch, tmp_path: Path):
    """草稿必须能被既有 ``load_draft`` 识别（segs 是 list）——下游审阅/commit 契约不破。"""
    from app.services.agent_md_batch import load_draft

    draft = {
        "carrier": "mineru", "structured_md": MD_TEXT, "segs": [], "entities": [],
        "mapping": [], "ledger": {}, "run_summary": {},
    }
    assert load_draft({"agent_md_draft": draft}) is not None
    assert load_draft({"agent_md_draft": {"carrier": "mineru"}}) is None


# ---------------------------------------------------------------------------
# 运行时配置 API（super_admin only；不设用户面切换入口）
# ---------------------------------------------------------------------------

def _engine_client(monkeypatch, tmp_path: Path):
    from fastapi.testclient import TestClient

    from app.core import auth
    from app.main import app

    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(auth, "_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.delenv("AGENT_MD_ENGINE", raising=False)
    return TestClient(app)


def _engine_headers(role: str) -> dict[str, str]:
    from app.core import auth

    username = f"u375_{role}_{uuid.uuid4().hex[:8]}"
    auth.create_user(username, "Passw0rd!", role=role)
    return {"Authorization": f"Bearer {auth.create_token(username)}"}


def test_engine_api_requires_super_admin(monkeypatch, tmp_path: Path):
    client = _engine_client(monkeypatch, tmp_path)
    for role in ("user", "operator", "reviewer", "viewer"):
        resp = client.put("/api/v1/agent-md-engine", headers=_engine_headers(role),
                          json={"engine": "local"})
        assert resp.status_code == 403, f"{role} PUT agent-md-engine: {resp.status_code}"
    resp = client.put("/api/v1/agent-md-engine", headers=_engine_headers("super_admin"),
                      json={"engine": "local"})
    assert resp.status_code == 200, resp.text[:200]
    assert resp.json()["engine"] == "local"
    # 运行时覆盖立即生效（无需重启）
    assert client.get("/api/v1/agent-md-engine",
                      headers=_engine_headers("super_admin")).json()["engine"] == "local"
    effective = client.get("/api/v1/agent-md-engine/effective",
                           headers=_engine_headers("super_admin")).json()
    assert effective == {"engine": "local", "source": "runtime", "valid": ["skill", "local"]}
    # DELETE 清覆盖 → 回落默认 skill
    resp = client.delete("/api/v1/agent-md-engine", headers=_engine_headers("super_admin"))
    assert resp.status_code == 200
    assert resp.json()["engine"] == "skill"


def test_engine_api_rejects_junk_value(monkeypatch, tmp_path: Path):
    client = _engine_client(monkeypatch, tmp_path)
    resp = client.put("/api/v1/agent-md-engine", headers=_engine_headers("super_admin"),
                      json={"engine": "bogus"})
    assert resp.status_code == 422


def test_agent_env_includes_source_path():
    """Issue#385：源卷路径注入 AGENT_SOURCE_PATH（疑值看图渲染源）。"""
    from app.services.agent_runtime.scheduler import _agent_env

    env = _agent_env({"ledger_path": "l.json", "source_path": "卷.pdf"})
    assert env["AGENT_SOURCE_PATH"] == "卷.pdf"
    # 缺省空 = wrapper 不拷贝，看图 fallback zip_extracted（不静默造假）
    assert _agent_env({"ledger_path": "l.json"})["AGENT_SOURCE_PATH"] == ""


# ---------------------------------------------------------------------------
# Issue#395 O1：agent stdout NDJSON 落 run 目录 agent_stdout.log
# ---------------------------------------------------------------------------

NDJSON_AGENT = '''\
import json, os, sys
ledger = {
    "ledger_version": "1.0",
    "spec_version": "2.2",
    "source_file": "卷.pdf",
    "entries": [],
}
aligned_path = os.environ.get("AGENT_ALIGNED_MD_PATH") or ""
if aligned_path:
    open(aligned_path, "w", encoding="utf-8").write(open(os.environ["AGENT_MD_PATH"], encoding="utf-8").read())
path = os.environ["AGENT_LEDGER_PATH"]
with open(path, "w", encoding="utf-8") as f:
    json.dump(ledger, f, ensure_ascii=False)
print(json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 1}))
print(json.dumps({"type": "status", "phase": "step_end", "turn": 1, "step": 1}))
'''


def test_agent_stdout_ndjson_written_to_run_dir(tmp_path: Path):
    """Issue#395 O1：agent stdout（--json NDJSON）落 run 目录 agent_stdout.log，逐行可解析。"""
    import json as _json

    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    agent = tmp_path / "ndjson_agent.py"
    agent.write_text(NDJSON_AGENT, encoding="utf-8")

    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": [sys.executable, str(agent)],
    })
    result = rt.wait(task_id, timeout=30.0)
    assert result["status"] == "succeeded", result.get("error")

    log = run_dir / "agent_stdout.log"
    assert log.is_file(), "agent_stdout.log 必须落 run 目录"
    lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2, f"两条 NDJSON 事件（got {len(lines)}）"
    events = [_json.loads(ln) for ln in lines]  # 逐行可解析 = NDJSON 契约
    phases = [e.get("phase") for e in events]
    assert "step_start" in phases and "step_end" in phases, phases


def test_agent_stdout_log_empty_when_no_output(tmp_path: Path):
    """无 stdout 输出的 agent：agent_stdout.log 为空文件（不伪造内容）。"""
    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    agent = tmp_path / "silent_agent.py"
    agent.write_text(
        "import json, os\n"
        "ledger = {'ledger_version': '1.0', 'spec_version': '2.2',"
        " 'source_file': 'x.pdf', 'entries': []}\n"
        "aligned_path = os.environ.get('AGENT_ALIGNED_MD_PATH') or ''\n"
        "if aligned_path:\n"
        "    open(aligned_path, 'w', encoding='utf-8').write(open(os.environ['AGENT_MD_PATH'], encoding='utf-8').read())\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as fh:\n"
        "    json.dump(ledger, fh, ensure_ascii=False)\n",
        encoding="utf-8",
    )

    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": [sys.executable, str(agent)],
    })
    result = rt.wait(task_id, timeout=30.0)
    assert result["status"] == "succeeded", result.get("error")

    log = run_dir / "agent_stdout.log"
    assert log.is_file()
    assert log.read_text(encoding="utf-8") == ""


def test_wrapper_own_stdout_log_preserved_on_failure(tmp_path: Path):
    """Issue#415：生产 wrapper 在 shell 内把 agent 输出重定向进 agent_stdout.log，
    调度器收到的 proc.stdout 为空——不得用空 stdout 覆写，崩溃现场必须保留
    （修复前该文件被 write_bytes(b"") 抹成 0 字节，dsh 真实报错丢失）。"""
    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    agent = tmp_path / "failing_agent.py"
    agent.write_text(
        "import sys\nsys.stderr.write('BOOM-415 agent crashed\\n')\nsys.exit(7)\n",
        encoding="utf-8",
    )
    # 与生产 wrapper 同构：stdout/stderr 在 shell 内重定向进 agent_stdout.log
    wrapper = [
        "bash", "-c",
        f'echo \'{{"type":"status","phase":"step_start"}}\' > agent_stdout.log; '
        f'"{sys.executable}" "{agent}" >> agent_stdout.log 2>&1',
    ]

    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": wrapper,
    })
    result = rt.wait(task_id, timeout=30.0)
    assert result["status"] == "failed"
    assert (result.get("error") or {}).get("code") == "AGENT_EXIT_7"

    log = run_dir / "agent_stdout.log"
    assert log.is_file()
    content = log.read_text(encoding="utf-8")
    assert "step_start" in content, "wrapper 写入的首行日志不得被调度器抹掉"
    assert "BOOM-415 agent crashed" in content, "agent 崩溃现场（dsh 真实报错）必须保留"


def test_agent_stderr_written_to_run_dir(tmp_path: Path):
    """Issue#415：proc.stderr（wrapper 自身错误，如命令拼接失败）落 agent_stderr.log，
    不再静默丢弃；原有 stdout 落盘行为不变。"""
    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    agent = tmp_path / "ndjson_agent_415.py"
    agent.write_text(NDJSON_AGENT, encoding="utf-8")
    wrapper = [
        "bash", "-c",
        f'echo "WRAPPER-WARN-415" >&2; "{sys.executable}" "{agent}"',
    ]

    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": wrapper,
    })
    result = rt.wait(task_id, timeout=30.0)
    assert result["status"] == "succeeded", result.get("error")

    err = run_dir / "agent_stderr.log"
    assert err.is_file(), "proc.stderr 非空时必须落 agent_stderr.log"
    assert "WRAPPER-WARN-415" in err.read_text(encoding="utf-8")
    # stdout 路径不受影响：NDJSON 仍逐行落 agent_stdout.log
    lines = [ln for ln in (run_dir / "agent_stdout.log").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2


def test_wrapper_stdout_log_preserved_on_timeout(tmp_path: Path):
    """Issue#415：超时路径同样不得覆写 wrapper 自写日志（exc.stdout 为空时保留原内容）。"""
    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    wrapper = [
        "bash", "-c",
        "echo 'TIMEOUT-CONTEXT-415' > agent_stdout.log; exec sleep 30",
    ]
    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": wrapper,
        "timeout_sec": 1.5,
    })
    result = rt.wait(task_id, timeout=20.0)
    assert result["status"] == "failed"
    assert (result.get("error") or {}).get("code") == "AGENT_TIMEOUT"
    content = (run_dir / "agent_stdout.log").read_text(encoding="utf-8")
    assert "TIMEOUT-CONTEXT-415" in content, "超时路径 wrapper 日志必须保留（现场=超时前最后输出）"


def test_retry_run_does_not_keep_stale_stdout_log(tmp_path: Path):
    """Issue#415：同一 run_dir 重跑（item 重试复用 run 目录）时，本次无输出不得
    残留上一次 attempt 的日志——日志必须反映**本次**现场（旧内容=误导性伪现场）。"""
    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    rt = AgentRuntime(root=tmp_path / "events")
    spec = {
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        "ledger_path": str(run_dir / "ledger.json"),
    }

    # 第一次 attempt：NDJSON agent + wrapper 写 stderr，stdout/stderr 日志都应有内容
    first = tmp_path / "first_agent.py"
    first.write_text(NDJSON_AGENT, encoding="utf-8")
    first_cmd = ["bash", "-c", f'echo "OLD-STDERR-415" >&2; "{sys.executable}" "{first}"']
    tid = rt.submit(run_dir, {**spec, "agent_cmd": first_cmd})
    assert rt.wait(tid, timeout=30.0)["status"] == "succeeded"
    log = run_dir / "agent_stdout.log"
    err_log = run_dir / "agent_stderr.log"
    assert log.read_text(encoding="utf-8").strip(), "第一次 attempt 应有 stdout 日志内容"
    assert "OLD-STDERR-415" in err_log.read_text(encoding="utf-8"), "第一次 attempt 应有 stderr 日志内容"

    # 第二次 attempt（同一 run_dir）：silent agent，无 stdout
    silent = tmp_path / "silent_agent_415.py"
    silent.write_text(
        "import json, os\n"
        "aligned = os.environ.get('AGENT_ALIGNED_MD_PATH') or ''\n"
        "if aligned:\n"
        "    open(aligned, 'w', encoding='utf-8').write(open(os.environ['AGENT_MD_PATH'], encoding='utf-8').read())\n"
        "ledger = {'ledger_version': '1.0', 'spec_version': '2.2',"
        " 'source_file': 'x.pdf', 'entries': []}\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as fh:\n"
        "    json.dump(ledger, fh, ensure_ascii=False)\n",
        encoding="utf-8",
    )
    tid = rt.submit(run_dir, {**spec, "agent_cmd": [sys.executable, str(silent)]})
    assert rt.wait(tid, timeout=30.0)["status"] == "succeeded"
    assert log.read_text(encoding="utf-8") == "", "第二次 attempt 无输出 → 日志必须清空，不得残留旧内容"
    assert not err_log.exists(), "第二次 attempt 无 stderr → 上一次的 agent_stderr.log 必须被清掉"


def test_wrapper_json_ndjson_flows_to_agent_stdout_log(tmp_path: Path):
    """Issue#395 O1（wrapper 形状）：AGENT_MD_AGENT_CMD = bash -c 'exec … --json …'，
    NDJSON 事件经 wrapper stdout 落 run 目录 agent_stdout.log，逐行可解析。"""
    import json as _json

    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    agent = tmp_path / "ndjson_agent.py"
    agent.write_text(NDJSON_AGENT, encoding="utf-8")
    # 与 e2e.py wrapper_cmd 同构：bash -c，末位 exec（--json 由被包装命令携带）
    wrapper = ["bash", "-c", f'exec "{sys.executable}" "{agent}" --json']

    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": wrapper,
    })
    result = rt.wait(task_id, timeout=30.0)
    assert result["status"] == "succeeded", result.get("error")

    log = run_dir / "agent_stdout.log"
    lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    events = [_json.loads(ln) for ln in lines]
    phases = [e.get("phase") for e in events]
    assert "step_start" in phases and "step_end" in phases, phases


def test_agent_profile_patch_declares_effective_reasoning_params():
    """Issue#395 O6 修订（2026-12-02 产品负责人裁定回默认档）：profile patch 只声明
    llm-deepseek.maxTokens 数值上限（connection.maxTokens → modelInfo.defaultMaxTokens
    → wire max_tokens）；reasoningEffort 不写（回默认档，质量优先）；采样温度本版本
    无配置通道，patch 不写（死配置）。"""
    from pathlib import Path as _Path

    patch = _Path(__file__).resolve().parents[1] / "app" / "services" / "redact_skill" / "agent-profile-patch.yml"
    text = patch.read_text(encoding="utf-8")
    model_block = text.split("id: agent-default-model", 1)[1].split("- id:", 1)[0]
    assert "reasoningEffort" not in model_block, "reasoningEffort 须回默认档（不声明 off）"
    provider_block = text.split("id: llm-deepseek", 1)[1]
    assert "maxTokens: 65536" in provider_block, "llm-deepseek 层须声明 maxTokens 数值上限"
    # 采样温度无配置通道：patch 的配置行（非注释）不得出现 temperature
    config_lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert not any("temperature" in ln for ln in config_lines), \
        "采样温度无配置通道，patch 配置行不写 temperature（死配置）"


def test_taskbook_has_no_self_check_step():
    """Issue#395 O3：任务书无自检步骤（钉住）——改文由程序校验，agent 写完直接结束。"""
    from pathlib import Path as _Path

    taskbook = (
        _Path(__file__).resolve().parents[1]
        / "app" / "services" / "redact_skill" / "docs" / "账本官任务书.md"
    )
    text = taskbook.read_text(encoding="utf-8")
    assert "grep -F -c" not in text, "任务书不得再含 grep -F -c 逐条自检"
    assert "收尾自检" not in text, "任务书不得再含收尾自检步骤"
    assert "写完后直接结束，改文由程序校验" in text
    assert "抽查不构成放行证据" not in text, "悬空措辞（无抽查/自检环节）须删"


def test_taskbook_declares_determinism_and_compact_output():
    """Issue#395 O6 修订：任务书声明判定确定性与紧凑输出（数值预算 65536 tokens）；
    不再谎称采样温度 0（本版本无配置通道）。"""
    from pathlib import Path as _Path

    taskbook = (
        _Path(__file__).resolve().parents[1]
        / "app" / "services" / "redact_skill" / "docs" / "账本官任务书.md"
    )
    text = taskbook.read_text(encoding="utf-8")
    assert "判定确定性" in text
    assert "紧凑" in text
    assert "65536" in text
    assert "温度 0" not in text, "采样温度无配置通道，任务书不得谎称温度 0 生效"


def test_stdout_cap_truncates_and_keeps_ndjson_parsable():
    """Issue#395 O1 修订（冷评审）：stdout 超体积上限时截断并追加合法 JSON 截断标记，
    日志整体仍可逐行 json.loads。"""
    import json as _json

    from app.services.agent_runtime.scheduler import _AGENT_STDOUT_MAX_BYTES, _cap_stdout

    big = b'{"type":"status","phase":"step_start","pad":"' + b"x" * _AGENT_STDOUT_MAX_BYTES + b'"}\n'
    capped = _cap_stdout(big)
    assert len(capped) <= _AGENT_STDOUT_MAX_BYTES + 200, "截断后体积受控"
    lines = [ln for ln in capped.splitlines() if ln.strip()]
    for ln in lines:  # 每行仍可解析（截断标记是合法 JSON 行）
        _json.loads(ln)
    assert any(_json.loads(ln).get("phase") == "stdout_truncated" for ln in lines)
    # 小输出原样透传（不伪造）
    assert _cap_stdout(b'{"a":1}\n') == b'{"a":1}\n'
    assert _cap_stdout(None) == b"" and _cap_stdout(b"") == b""


def test_non_ndjson_warning_checks_all_lines(tmp_path: Path, caplog):
    """Issue#395 O1 修订（冷评审）：非 NDJSON 告警检查全部非空行——
    首行合法 JSON、后续混入非 JSON 文本也必须告警。"""
    import logging

    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    agent = tmp_path / "mixed_agent.py"
    agent.write_text(
        "import json, os\n"
        "ledger = {'ledger_version': '1.0', 'spec_version': '2.2',"
        " 'source_file': 'x.pdf', 'entries': []}\n"
        "aligned_path = os.environ.get('AGENT_ALIGNED_MD_PATH') or ''\n"
        "if aligned_path:\n"
        "    open(aligned_path, 'w', encoding='utf-8').write(open(os.environ['AGENT_MD_PATH'], encoding='utf-8').read())\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as fh:\n"
        "    json.dump(ledger, fh, ensure_ascii=False)\n"
        "print(json.dumps({'type': 'status', 'phase': 'step_start'}))\n"
        "print('dsh: reasoning: trailing plain text')\n",
        encoding="utf-8",
    )

    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": [sys.executable, str(agent)],
    })
    with caplog.at_level(logging.WARNING, logger="app.services.agent_runtime.scheduler"):
        result = rt.wait(task_id, timeout=30.0)
    assert result["status"] == "succeeded", result.get("error")
    assert any("含 1 行非 JSON" in r.message for r in caplog.records), \
        f"后续混入非 JSON 行必须告警（got {[r.message for r in caplog.records]}）"


def test_timeout_path_writes_partial_stdout(tmp_path: Path):
    """Issue#395 O1 修订：超时路径也落 agent_stdout.log（TimeoutExpired.stdout 部分输出）。"""
    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    agent = tmp_path / "slow_agent.py"
    agent.write_text(
        "import json, os, sys, time\n"
        "print(json.dumps({'type': 'status', 'phase': 'step_start', 'turn': 1, 'step': 1}), flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": [sys.executable, str(agent)],
        "timeout_sec": 2.0,
    })
    result = rt.wait(task_id, timeout=30.0)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "AGENT_TIMEOUT"

    log = run_dir / "agent_stdout.log"
    assert log.is_file(), "超时路径也必须落 agent_stdout.log"
    lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(json.loads(ln).get("phase") == "step_start" for ln in lines), lines


def test_non_ndjson_stdout_logs_warning(tmp_path: Path, caplog):
    """Issue#395 O1 修订：stdout 非 NDJSON（wrapper 未带 --json）时显式告警，
    不静默——下游按事件流解析会失败。"""
    import logging

    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    agent = tmp_path / "text_agent.py"
    agent.write_text(
        "import json, os\n"
        "ledger = {'ledger_version': '1.0', 'spec_version': '2.2',"
        " 'source_file': 'x.pdf', 'entries': []}\n"
        "aligned_path = os.environ.get('AGENT_ALIGNED_MD_PATH') or ''\n"
        "if aligned_path:\n"
        "    open(aligned_path, 'w', encoding='utf-8').write(open(os.environ['AGENT_MD_PATH'], encoding='utf-8').read())\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as fh:\n"
        "    json.dump(ledger, fh, ensure_ascii=False)\n"
        "print('dsh: reasoning: plain text output')\n",
        encoding="utf-8",
    )

    rt = AgentRuntime(root=tmp_path / "events")
    task_id = rt.submit(run_dir, {
        "run_dir": str(run_dir),
        "ledger_path": str(run_dir / "ledger.json"),
        "agent_cmd": [sys.executable, str(agent)],
    })
    with caplog.at_level(logging.WARNING, logger="app.services.agent_runtime.scheduler"):
        result = rt.wait(task_id, timeout=30.0)
    assert result["status"] == "succeeded", result.get("error")

    log = run_dir / "agent_stdout.log"
    assert "plain text output" in log.read_text(encoding="utf-8"), "日志原样落盘（不篡改）"
    assert any("含 1 行非 JSON" in r.message for r in caplog.records), \
        f"非 NDJSON 必须告警（got {[r.message for r in caplog.records]}）"
