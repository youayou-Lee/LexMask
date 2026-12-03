"""Issue#375 子任务 5（过程可视化 run 1 遗留两条）：

* run_events 读取 API（任务详情用）——按 job 归属鉴权（非 owner/跨 job item 一律
  404，与既有 ``assert_job_owner`` 语义对齐）；**只读白名单事件**（读侧对每条记录
  重跑 ``validate_event``，被篡改/越权字段的记录整条剥掉并计数——与写入器同一
  契约的纵深防御）；严格只读（GET 之外 405、响应后文件字节不变）。
* skill_engine parse/apply 异常路径补发 ``stage_failed``/``run_failed`` 事件
  （run 1 遗留：失败只有调度器的 ledger 段事件，解析段/自检段失败不留用户面痕迹，
  §4 失败三段式卡与 §5 判据②「失败 ≤5s 出现人话错误」没有事实来源）。
* 过程面判据③「过程事件零 PII」在读侧同样成立（身份证/手机号/长数字命中即红）。
* 供料单文件动线（/agent-md playground 线）status 透出**该线真实引擎**标识，
  前端引擎分支文案（skill=全可逆 vs local=仅化名可逆）有数据来源。

全部夹具合成数据、无网络、无固定路径。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import auth
from app.core.config import settings
from app.main import app
from app.services import agent_md_pipeline_service as pipeline_mod
from app.services import file_management_service as fms
from app.services.agent_runtime.events import (
    RunEventStore,
    probe_hits,
)
from app.services.agent_runtime.events import (
    reset_stats as _reset_event_stats,
)
from app.services.agent_runtime.skill_engine import event_task_id
from app.services.job_models import JobItemStatus, JobType
from app.services.job_store import JobStore, _singleton_store
from app.services.redact_skill.ledger import LedgerError
from app.services.redact_skill.parse import ParseError

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------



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



def _event_stats_isolation():
    _reset_event_stats()
    yield
    _reset_event_stats()


def _user() -> tuple[str, dict[str, str]]:
    """建一个普通用户，返回 (username, Bearer headers)。owner 坐标与请求身份同源。"""
    username = f"u375v_{uuid.uuid4().hex[:8]}"
    auth.create_user(username, "Passw0rd!", role="user")
    return username, {"Authorization": f"Bearer {auth.create_token(username)}"}


@pytest.fixture()
def api_env(tmp_path: Path, monkeypatch):
    """auth 开（独立 auth 文件）+ 独立 jobs 库 + agent_runs 根在 tmp。"""
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth, "_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "JOB_DB_PATH", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "outputs"))
    _singleton_store.cache_clear()
    yield {"tmp": tmp_path, "monkeypatch": monkeypatch}
    _singleton_store.cache_clear()


def _make_agent_job(owner: str) -> tuple[JobStore, str, str]:
    store = JobStore(settings.JOB_DB_PATH)
    job_id = store.create_job(job_type=JobType.AGENT_BATCH, title="供料批", owner_id=owner)
    item_id = store.add_item(job_id, "file-0")
    store.update_item_status(item_id, JobItemStatus.AWAITING_REVIEW)
    return store, job_id, item_id


def _events_root() -> RunEventStore:
    return RunEventStore(root=str(Path(settings.DATA_DIR) / "agent_runs"))


def _seed_events(job_id: str, item_id: str) -> None:
    rs = _events_root()
    key = event_task_id(job_id, item_id)
    rs.append(key, "run_started", stage="parse")
    rs.append(key, "stage_done", stage="parse", pages=34, ms=1200)
    rs.append(key, "stage_started", stage="ledger", pages=34)


# ---------------------------------------------------------------------------
# run_events 读取 API
# ---------------------------------------------------------------------------

def test_run_events_read_api_returns_whitelisted_events_for_owner(api_env):
    username, headers = _user()
    client = TestClient(app)
    _, job_id, item_id = _make_agent_job(username)
    _seed_events(job_id, item_id)

    resp = client.get(
        f"/api/v1/jobs/{job_id}/items/{item_id}/agent-md/run-events", headers=headers
    )
    assert resp.status_code == 200, resp.text[:300]
    body = resp.json()
    assert body["task_id"] == event_task_id(job_id, item_id)
    assert body["dropped"] == 0
    assert body["engine"] is None  # 无草稿 → 引擎未知，不猜
    events = body["events"]
    assert [e["event"] for e in events] == ["run_started", "stage_done", "stage_started"]
    assert events[1]["pages"] == 34 and events[1]["ms"] == 1200
    # 白名单字段位之外零字段（ts/task_id/event 是写入器附着元数据）
    allowed_meta = {"ts", "task_id", "event"}
    allowed_fields = {"stage", "pages", "entries", "replacements", "suspects", "round", "ms", "code"}
    for e in events:
        assert set(e) <= (allowed_meta | allowed_fields)


def test_run_events_read_api_rejects_non_owner_unknown_job_unauth(api_env):
    client = TestClient(app)
    _, headers = _user()  # 另一个用户
    _, job_id, item_id = _make_agent_job("someone-else")
    _seed_events(job_id, item_id)
    url = f"/api/v1/jobs/{job_id}/items/{item_id}/agent-md/run-events"
    assert client.get(url, headers=headers).status_code == 404  # 非 owner 与不存在同语义
    assert client.get(
        f"/api/v1/jobs/does-not-exist/items/{item_id}/agent-md/run-events", headers=headers
    ).status_code == 404
    assert client.get(url).status_code == 401  # auth 开 + 无凭据


def test_run_events_read_api_rejects_item_from_other_job(api_env):
    client = TestClient(app)
    username, headers = _user()
    _, job_id, _ = _make_agent_job(username)
    _, _, other_item = _make_agent_job(username)
    _seed_events("other-job", other_item)  # 事件挂在 item 自己的坐标下
    # item 属 other_job——用 job1 的坐标取 item2 → 404（跨 job 挂靠不给读）
    resp = client.get(
        f"/api/v1/jobs/{job_id}/items/{other_item}/agent-md/run-events", headers=headers
    )
    assert resp.status_code == 404


def test_run_events_read_api_is_strictly_read_only(api_env):
    client = TestClient(app)
    username, headers = _user()
    _, job_id, item_id = _make_agent_job(username)
    _seed_events(job_id, item_id)
    url = f"/api/v1/jobs/{job_id}/items/{item_id}/agent-md/run-events"
    path = _events_root().task_dir(event_task_id(job_id, item_id)) / "events.jsonl"
    before = path.read_bytes()
    assert client.get(url, headers=headers).status_code == 200
    assert path.read_bytes() == before  # 读后字节不变
    # 只有 GET：写方法一律 405
    assert client.post(url, headers=headers, json={}).status_code == 405
    assert client.put(url, headers=headers, json={}).status_code == 405
    assert client.delete(url, headers=headers).status_code == 405


def test_run_events_read_api_filters_tampered_records_zero_pii(api_env):
    """读侧白名单纵深防御：存储文件被篡改（夹带 quote/PII/未知事件/坏码）→ 整条剥掉。"""
    client = TestClient(app)
    username, headers = _user()
    _, job_id, item_id = _make_agent_job(username)
    _seed_events(job_id, item_id)
    events_path = _events_root().task_dir(event_task_id(job_id, item_id)) / "events.jsonl"
    tampered = [
        {"ts": "2026-12-01T00:00:04.000+00:00", "task_id": event_task_id(job_id, item_id),
         "event": "stage_done", "stage": "ledger", "quote": "330102198804125512",
         "note": "手机号13800138000"},
        {"ts": "2026-12-01T00:00:05.000+00:00", "task_id": event_task_id(job_id, item_id),
         "event": "free_text_dump", "text": "1112223334445"},
        {"ts": "2026-12-01T00:00:06.000+00:00", "task_id": event_task_id(job_id, item_id),
         "event": "stage_failed", "stage": "apply", "code": "bad-code"},
        {"ts": "2026-12-01T00:00:07.000+00:00", "task_id": event_task_id(job_id, item_id),
         "event": "stage_done", "stage": "apply", "pages": "many"},
    ]
    with open(events_path, "a", encoding="utf-8") as f:
        for rec in tampered:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    resp = client.get(
        f"/api/v1/jobs/{job_id}/items/{item_id}/agent-md/run-events", headers=headers
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["dropped"] == len(tampered)
    assert len(body["events"]) == 3  # 只有合法三段
    # 响应整体零 PII（§5 过程面判据③在读侧成立：身份证/手机号/长数字命中即红）
    assert probe_hits(json.dumps(body, ensure_ascii=False)) == []


def test_run_events_read_api_empty_run_is_200(api_env):
    client = TestClient(app)
    username, headers = _user()
    _, job_id, item_id = _make_agent_job(username)
    resp = client.get(
        f"/api/v1/jobs/{job_id}/items/{item_id}/agent-md/run-events", headers=headers
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "task_id": event_task_id(job_id, item_id),
        "engine": None,
        "dropped": 0,
        "events": [],
        "summary": {"pages": None, "entries": None, "replacements": None,
                    "rounds": None, "review_pack": False, "failed_code": None},
    }


def test_run_events_read_api_summary_derived_from_events(api_env):
    client = TestClient(app)
    username, headers = _user()
    _, job_id, item_id = _make_agent_job(username)
    rs = _events_root()
    key = event_task_id(job_id, item_id)
    rs.append(key, "run_started", stage="parse")
    rs.append(key, "stage_done", stage="parse", pages=34, ms=100)
    rs.append(key, "stage_started", stage="ledger", pages=34)
    rs.append(key, "stage_done", stage="ledger", entries=42, ms=500)
    rs.append(key, "stage_started", stage="apply", round=1)
    rs.append(key, "stage_done", stage="apply", entries=42, replacements=97, round=2, ms=80)
    rs.append(key, "run_done", stage="apply", entries=42, replacements=97, round=2, ms=700)
    resp = client.get(
        f"/api/v1/jobs/{job_id}/items/{item_id}/agent-md/run-events", headers=headers
    )
    assert resp.status_code == 200
    summary = resp.json()["summary"]
    assert summary["pages"] == 34
    assert summary["entries"] == 42
    assert summary["replacements"] == 97
    assert summary["rounds"] == 2
    assert summary["review_pack"] is False
    assert summary["failed_code"] is None


def test_run_events_read_api_summary_carries_failed_code(api_env):
    client = TestClient(app)
    username, headers = _user()
    _, job_id, item_id = _make_agent_job(username)
    rs = _events_root()
    key = event_task_id(job_id, item_id)
    rs.append(key, "run_started", stage="parse")
    rs.append(key, "stage_failed", stage="ledger", code="AGENT_TIMEOUT", ms=1000)
    rs.append(key, "run_failed", stage="ledger", code="AGENT_TIMEOUT", ms=1000)
    resp = client.get(
        f"/api/v1/jobs/{job_id}/items/{item_id}/agent-md/run-events", headers=headers
    )
    assert resp.status_code == 200
    assert resp.json()["summary"]["failed_code"] == "AGENT_TIMEOUT"


def test_run_events_read_api_engine_from_skill_draft(api_env):
    client = TestClient(app)
    username, headers = _user()
    _, job_id, item_id = _make_agent_job(username)
    fs = fms.FileStoreDB(str(api_env["tmp"] / "file_store.sqlite3"))
    api_env["monkeypatch"].setattr(fms, "file_store", fs)
    src = api_env["tmp"] / "卷.pdf"
    _write_real_pdf(src)
    fs.set("file-0", {
        "file_id": "file-0", "file_path": str(src), "file_type": "pdf",
        "owner_id": username, "original_filename": src.name,
        "agent_md_draft": {
            "carrier": "mineru", "structured_md": "# t\n", "segs": [], "entities": [],
            "mapping": [], "ledger": {"entries": []},
            "run_summary": {"engine": "skill", "entries": 3, "rounds": 1},
        },
    })
    resp = client.get(
        f"/api/v1/jobs/{job_id}/items/{item_id}/agent-md/run-events", headers=headers
    )
    assert resp.status_code == 200
    assert resp.json()["engine"] == "skill"


# ---------------------------------------------------------------------------
# skill_engine：parse/apply 异常路径补发 stage_failed/run_failed
# ---------------------------------------------------------------------------

def _fake_parse_ok(tmp_path: Path):
    def _parse(src, *, run_dir=None, **kwargs):
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "原文.md").write_text("# 报告\n\n正文一段。\n", encoding="utf-8")
        (run_dir / "middle.json").write_text("{}", encoding="utf-8")
        return {"source_file": "x", "md_chars": 10, "md_nonws_chars": 8,
                "run_dir": str(run_dir), "pages": 2}
    return _parse


class _FakeRuntime:
    """假调度器：submit 成功（落 ledger.json 仿真 agent 产物）、wait 返回注入快照。"""

    def __init__(self, result: dict, ledger: dict | None = None):
        self._result = result
        self._ledger = ledger

    def submit(self, run_dir, spec):
        if self._ledger is not None:
            Path(spec["ledger_path"]).write_text(
                json.dumps(self._ledger, ensure_ascii=False), encoding="utf-8")
            # Issue#401 I3：PDF 卷 agent 必须落对齐底稿（否则引擎 ALIGNED_MISSING 显式失败）
            md_src = Path(spec.get("md_path") or "")
            aligned = Path(spec.get("aligned_md_path") or "")
            if aligned and md_src.is_file():
                aligned.write_text(md_src.read_text(encoding="utf-8"), encoding="utf-8")
        return "task-xyz"

    def wait(self, task_id, timeout=None):
        return self._result


_LEDGER = {"ledger_version": "1.0", "spec_version": "2.2", "source_file": "卷.pdf",
           "entries": [{"id": "E001", "quote": "正文一段", "page": 1, "location": "正文",
                        "type": "人名", "action": "keep", "replacement": None,
                        "note": "合成保留条目"}]}


def _ok_result() -> dict:
    return {"task_id": "task-xyz", "event_key": "k", "status": "succeeded",
            "stage": "ledger", "ledger": _LEDGER, "outputs": {}, "events": [], "error": None}


def _run_engine(tmp_path: Path, monkeypatch, *, parse_fn, runtime, apply_ok=True):
    from app.services.agent_runtime import skill_engine

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "AGENT_MD_RUN_DIR", "", raising=False)
    events = RunEventStore(root=str(tmp_path / "agent_runs"))
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    file_info = {"file_id": "f", "file_path": str(src), "file_type": "pdf"}

    if not apply_ok:
        def _boom(md, ledger_path, out_dir):
            raise LedgerError("账本校验 1 项不过：mask 不等长")
        monkeypatch.setattr("app.services.redact_skill.ledger.apply_ledger", _boom)
    elif runtime is None or not isinstance(runtime, _FakeRuntime) or runtime._ledger is None:
        # 成功路径用真 apply_ledger：假 runtime 需要落 ledger.json（仿真 agent 产物）
        if runtime is None:
            runtime = _FakeRuntime(_ok_result(), ledger=_LEDGER)
        elif runtime._ledger is None:
            runtime = _FakeRuntime(runtime._result, ledger=_LEDGER)

    kwargs: dict = {"job_id": "job-a", "item_id": "item-b", "events": events,
                    "parse_fn": parse_fn}
    if runtime is not None:
        kwargs["runtime"] = runtime
    return events, skill_engine.run_skill_engine(file_info, **kwargs)


def test_skill_engine_parse_failure_emits_stage_failed_and_run_failed(tmp_path, monkeypatch):
    def _parse_boom(src, *, run_dir=None, **kwargs):
        raise ParseError("[fail-closed] MinerU 未解析出任何正文", exit_code=3)

    events, coro = _run_engine(tmp_path, monkeypatch, parse_fn=_parse_boom, runtime=None)
    with pytest.raises(ParseError):
        asyncio.run(coro)
    rows = events.read(event_task_id("job-a", "item-b"))
    kinds = [(e["event"], e.get("stage"), e.get("code")) for e in rows]
    assert ("stage_failed", "parse", "PARSE_EXIT_3") in kinds
    assert ("run_failed", "parse", "PARSE_EXIT_3") in kinds
    # stage_failed 先于 run_failed（同一异常补两笔，失败卡读机读码）
    assert kinds.index(("stage_failed", "parse", "PARSE_EXIT_3")) < kinds.index(
        ("run_failed", "parse", "PARSE_EXIT_3"))


def test_skill_engine_parse_generic_exception_maps_to_parse_failed(tmp_path, monkeypatch):
    def _boom(src, *, run_dir=None, **kwargs):
        raise ValueError("网络中断（夹手机号13800138000也不许进事件流）")
    events, coro = _run_engine(tmp_path, monkeypatch, parse_fn=_boom, runtime=None)
    with pytest.raises(ValueError):
        asyncio.run(coro)
    rows = events.read(event_task_id("job-a", "item-b"))
    codes = [e.get("code") for e in rows if e["event"] in ("stage_failed", "run_failed")]
    assert codes.count("PARSE_FAILED") == 2
    # 全流零 PII
    assert all(probe_hits(json.dumps(e, ensure_ascii=False)) == [] for e in rows)


def test_skill_engine_apply_failure_emits_stage_failed_and_run_failed(tmp_path, monkeypatch):
    events, coro = _run_engine(
        tmp_path, monkeypatch, parse_fn=_fake_parse_ok(tmp_path),
        runtime=_FakeRuntime(_ok_result(), ledger=_LEDGER), apply_ok=False,
    )
    with pytest.raises(LedgerError):
        asyncio.run(coro)
    rows = events.read(event_task_id("job-a", "item-b"))
    kinds = [(e["event"], e.get("stage"), e.get("code")) for e in rows]
    assert ("stage_failed", "apply", "APPLY_LEDGER_REJECTED") in kinds
    assert ("run_failed", "apply", "APPLY_LEDGER_REJECTED") in kinds


def test_skill_engine_wait_timeout_running_emits_run_failed(tmp_path, monkeypatch):
    running = {"task_id": "task-xyz", "event_key": "k", "status": "running",
               "stage": "ledger", "ledger": None, "outputs": {}, "events": [], "error": None}
    events, coro = _run_engine(
        tmp_path, monkeypatch, parse_fn=_fake_parse_ok(tmp_path),
        runtime=_FakeRuntime(running),
    )
    with pytest.raises(Exception) as exc:  # noqa: PT011 - 断言在事件流与机读码上
        asyncio.run(coro)
    assert str(getattr(exc.value, "code", "")).startswith("AGENT")
    rows = events.read(event_task_id("job-a", "item-b"))
    assert any(e["event"] == "run_failed" and e.get("stage") == "ledger" for e in rows)


def test_skill_engine_success_keeps_zero_failed_events(tmp_path, monkeypatch):
    """守真：成功路径不得补发任何失败事件（防「顺手全打失败标记」的假实现）。"""
    events, coro = _run_engine(
        tmp_path, monkeypatch, parse_fn=_fake_parse_ok(tmp_path),
        runtime=_FakeRuntime(_ok_result()),
    )
    draft = asyncio.run(coro)
    rows = events.read(event_task_id("job-a", "item-b"))
    assert not [e for e in rows if e["event"] in ("stage_failed", "run_failed")]
    assert draft["run_summary"]["engine"] == "skill"


# ---------------------------------------------------------------------------
# 单文件动线 status：透出该线真实引擎标识
# ---------------------------------------------------------------------------

class _FakePipeline:
    def __init__(self, **task_kwargs):
        from app.services.agent_md_types import AgentMdTask, TaskState
        defaults = dict(
            task_id="tk-1", state=TaskState.PARSING, pages_total=3, pages_done=1,
            filename="a.pdf", file_path="x", owner_id="anonymous",
        )
        defaults.update(task_kwargs)
        self.t = AgentMdTask(**defaults)

    def get_task(self, task_id):
        return self.t if task_id == "tk-1" else None


def test_agent_md_status_exposes_line_engine(api_env, monkeypatch):
    """/agent-md playground 线今天是旧 NER 链——status 必须报 local（真实引擎），
    不许把 flag=skill 报成该线引擎（会把「全可逆」说给仅化名可逆的线）。"""
    from app.services.agent_md_types import TaskState

    monkeypatch.setattr(settings, "AUTH_ENABLED", False)  # 该端点只测引擎字段
    monkeypatch.setenv("AGENT_MD_ENGINE", "skill")  # flag 即使是 skill 也不改该线事实
    monkeypatch.setattr(pipeline_mod, "get_agent_md_pipeline",
                        lambda: _FakePipeline(state=TaskState.PARSING))
    client = TestClient(app)
    resp = client.get("/api/v1/agent-md/tk-1/status")
    assert resp.status_code == 200
    assert resp.json()["engine"] == "local"
