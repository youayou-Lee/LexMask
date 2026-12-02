"""Issue#375 run5 残留③（复验 §6 FAIL）：单文件供料线的 run 时间线读取 API。

``GET /agent-md/{task_id}/run-events`` ——与批量线
``GET /jobs/{job}/items/{item}/agent-md/run-events`` 同一契约（同一白名单事件、
同一读侧重校验、同一摘要派生），差异只在：
  * 归属校验走 agent-md 任务 owner（``_get_owned``，非 owner 与不存在同语义 404）；
  * 事件句柄 = ``event_task_id(task_id, task_id)``（单文件线 skill 引擎以
    ``job_id=item_id=task_id`` 写事件，见 ``_run_stage1_skill``）；
  * ``engine`` 数据源 = ``line_engine(task)``（与 /status 同源，不猜）。

结果页时间线（AgentRunTimeline 单文件挂载）据此渲染；未产生事件 = 200 空流
（轮询常态，非错误）。全部合成数据、无网络、无固定路径。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import auth
from app.core.config import settings
from app.main import app
from app.services import agent_md_pipeline_service as pipeline_mod
from app.services.agent_md_types import AgentMdTask, TaskState
from app.services.agent_runtime.events import RunEventStore
from app.services.agent_runtime.events import (
    reset_stats as _reset_event_stats,
)
from app.services.agent_runtime.skill_engine import event_task_id
from app.services.job_store import _singleton_store

TASK_ID = "tk375re-1"


@pytest.fixture(autouse=True)
def _event_stats_isolation():
    _reset_event_stats()
    yield
    _reset_event_stats()


@pytest.fixture()
def api_env(tmp_path: Path, monkeypatch):
    """auth 开（独立 auth 文件）+ DATA_DIR 在 tmp（agent_runs 根随 DATA_DIR）。"""
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth, "_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "outputs"))
    _singleton_store.cache_clear()
    yield {"tmp": tmp_path}
    _singleton_store.cache_clear()


def _user() -> tuple[str, dict[str, str]]:
    username = f"u375re_{uuid.uuid4().hex[:8]}"
    auth.create_user(username, "Passw0rd!", role="user")
    return username, {"Authorization": f"Bearer {auth.create_token(username)}"}


class _FakePipeline:
    def __init__(self, task: AgentMdTask):
        self.t = task

    def get_task(self, task_id: str):
        return self.t if task_id == TASK_ID else None


def _skill_task(owner: str) -> AgentMdTask:
    return AgentMdTask(
        task_id=TASK_ID, state=TaskState.MAPPING_READY,
        filename="卷.pdf", file_path="x", owner_id=owner, engine="skill",
    )


def _owned(monkeypatch, task: AgentMdTask) -> None:
    monkeypatch.setattr(pipeline_mod, "get_agent_md_pipeline", lambda: _FakePipeline(task))


def _events_root() -> RunEventStore:
    return RunEventStore(root=str(Path(settings.DATA_DIR) / "agent_runs"))


def _seed_good_events() -> str:
    key = event_task_id(TASK_ID, TASK_ID)  # 单文件线：job_id=item_id=task_id
    rs = _events_root()
    rs.append(key, "run_started", stage="parse")
    rs.append(key, "stage_done", stage="parse", pages=8, ms=41_000)
    rs.append(key, "stage_started", stage="ledger", pages=8)
    rs.append(key, "stage_done", stage="ledger", round=1, ms=95_000)
    rs.append(key, "stage_done", stage="apply", entries=40, replacements=137, round=1, ms=800)
    return key


ALLOWED_META = {"ts", "task_id", "event"}
ALLOWED_FIELDS = {"stage", "pages", "entries", "replacements", "suspects", "round", "ms", "code"}


def test_run_events_endpoint_full_whitelist_for_owner(api_env, monkeypatch):
    """owner 读取：白名单事件全谱 + engine=line_engine(task) + 句柄=task_id 双写坐标。"""
    username, headers = _user()
    task = _skill_task(username)
    _owned(monkeypatch, task)
    key = _seed_good_events()

    resp = TestClient(app).get(
        f"/api/v1/agent-md/{TASK_ID}/run-events", headers=headers
    )
    assert resp.status_code == 200, resp.text[:300]
    body = resp.json()
    assert body["task_id"] == key
    assert body["engine"] == "skill"  # 与 /status 同源（line_engine）
    assert body["dropped"] == 0
    events = body["events"]
    assert [e["event"] for e in events] == [
        "run_started", "stage_done", "stage_started", "stage_done", "stage_done",
    ]
    assert events[1]["pages"] == 8
    # 自检段计数透传（固定摘要数据源）
    assert events[-1]["entries"] == 40 and events[-1]["replacements"] == 137
    for e in events:
        assert set(e) <= (ALLOWED_META | ALLOWED_FIELDS)
    # 摘要派生（§6.5 固定摘要）
    assert body["summary"]["entries"] == 40
    assert body["summary"]["replacements"] == 137
    assert body["summary"]["failed_code"] is None


def test_run_events_endpoint_rejects_non_owner(api_env, monkeypatch):
    """非 owner 与不存在同语义 404（与 /status 等 agent-md 端点同一隔离面）。"""
    _user()  # 请求者
    task = _skill_task("someone-else")
    _owned(monkeypatch, task)
    _seed_good_events()
    _, stranger = _user()
    resp = TestClient(app).get(f"/api/v1/agent-md/{TASK_ID}/run-events", headers=stranger)
    assert resp.status_code == 404


def test_run_events_endpoint_filters_tampered_records_zero_pii(api_env, monkeypatch):
    """读侧重校验：被篡改/越权字段的记录整条剥掉并计 dropped；响应零 PII。"""
    username, headers = _user()
    _owned(monkeypatch, _skill_task(username))
    key = _seed_good_events()
    events_file = _events_root().task_dir(key) / "events.jsonl"
    lines = events_file.read_text(encoding="utf-8").splitlines()
    # 篡改两行：一行注入白名单外字段（quote 携带身份证形态合成号），一行事件类型未知
    lines.append('{"ts":"t","task_id":"x","event":"stage_done","stage":"apply","quote":"330102198804125512"}')
    lines.append('{"ts":"t","task_id":"x","event":"free_text_dump","stage":"parse","note":"1380013800"}')
    events_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    resp = TestClient(app).get(f"/api/v1/agent-md/{TASK_ID}/run-events", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["dropped"] == 2
    dumped = json.dumps(body, ensure_ascii=False)
    assert "330102198804125512" not in dumped
    assert "1380013800" not in dumped
    assert all(set(e) <= (ALLOWED_META | ALLOWED_FIELDS) for e in body["events"])


def test_run_events_endpoint_empty_run_is_200(api_env, monkeypatch):
    """未产生事件 = 200 空流（轮询常态），engine 数据位仍在。"""
    username, headers = _user()
    _owned(monkeypatch, _skill_task(username))
    resp = TestClient(app).get(f"/api/v1/agent-md/{TASK_ID}/run-events", headers=headers)
    assert resp.status_code == 200, resp.text[:300]
    body = resp.json()
    assert body["events"] == []
    assert body["dropped"] == 0
    assert body["engine"] == "skill"
    assert body["summary"]["failed_code"] is None


def test_run_events_endpoint_failed_code_surfaces(api_env, monkeypatch):
    """run_failed 的机读码进 summary.failed_code（失败三段式卡数据源）。"""
    username, headers = _user()
    _owned(monkeypatch, _skill_task(username))
    key = event_task_id(TASK_ID, TASK_ID)
    rs = _events_root()
    rs.append(key, "run_started", stage="parse")
    rs.append(key, "run_failed", stage="ledger", code="AGENT_TIMEOUT", ms=200_000)

    body = TestClient(app).get(
        f"/api/v1/agent-md/{TASK_ID}/run-events", headers=headers
    ).json()
    assert body["summary"]["failed_code"] == "AGENT_TIMEOUT"

