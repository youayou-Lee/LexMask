"""Issue#403 案级归一：规则层 + 撞号拆分 + 建议制 + 确认闸 + 端点 + 队列动线。

门⑥（2026-12-04）修复后重写：每条核心逻辑都有「删了必红」的判据（I9），
端点与队列动线用真 JobStore/TestClient 走（C1/C2/C7/C8 接线钉）。
全部合成值、tmp_path、无网络（假 runtime / 假 file_store）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.errors import AppError
from app.main import app
from app.services import case_unify_orchestrator as cu
from app.services.case_unify_service import (
    CaseLedger,
    load_case_state,
    rule_unify,
    save_case_state,
    suggestions_as_revisions,
    validate_suggestions,
)
from app.services.job_models import JobItemStatus
from app.services.job_store import JobStore, JobType

client = TestClient(app)


def _ledger(entries: list[dict], spec: str = "2.2") -> dict:
    return {"ledger_version": "1.0", "spec_version": spec, "source_file": "卷.pdf", "entries": entries}


def _entry(eid, quote, rep, *, action="pseudonym", page=1, etype="机构") -> dict:
    return {"id": eid, "quote": quote, "page": page, "location": "正文", "type": etype,
            "action": action, "replacement": rep, "note": "合成测试条目"}


def _case(item_id: str, order: int, entries: list[dict], filename: str = "") -> CaseLedger:
    return CaseLedger(item_id=item_id, sort_order=order,
                      filename=filename or f"{item_id}.pdf", ledger=_ledger(entries))


# ---------------------------------------------------------------------------
# 1) 规则层
# ---------------------------------------------------------------------------

def test_rule_unify_same_quote_cross_file_unified():
    """同原文跨文件异值 → 首现值胜 + 冲突入清单；两文件最终值一致。"""
    a = _case("item-a", 0, [_entry("E001", "甲公司全称", "某甲1")], filename="A.pdf")
    b = _case("item-b", 1, [_entry("E001", "甲公司全称", "某甲2")], filename="B.pdf")
    result = rule_unify([a, b])
    assert len(result.conflicts) == 1 and result.conflicts[0]["quote"] == "甲公司全称"
    merged = {(iid, r["id"]): r["replacement"]
              for iid, revs in result.revisions_by_item.items() for r in revs}
    assert merged[("item-b", "E001")] == "某甲1"


def test_rule_unify_tie_break_by_first_page_then_file_order():
    """D7 tie-break=(实体首现页, 文件序)：A 卷 page5 / B 卷 page1 同 quote 异值 → B 值胜。"""
    a = _case("item-a", 0, [_entry("E001", "甲公司", "某甲5", page=5)], filename="A.pdf")
    b = _case("item-b", 1, [_entry("E001", "甲公司", "某甲1", page=1)], filename="B.pdf")
    result = rule_unify([a, b])
    merged = {(iid, r["id"]): r["replacement"]
              for iid, revs in result.revisions_by_item.items() for r in revs}
    # 首现页更早的 B 卷值胜 → A 卷被改成某甲1
    assert merged.get(("item-a", "E001")) == "某甲1"
    assert result.conflicts[0]["kept"]["replacement"] == "某甲1"


def test_rule_unify_collision_split_different_surname():
    """C6 撞号拆分：不同姓同号（张三/李四 都→张某1？不，李四同字面=撞号）→ 拆新号。"""
    a = _case("item-a", 0, [_entry("E001", "张三", "张某1", etype="人名")], filename="A.pdf")
    b = _case("item-b", 1, [_entry("E001", "李四", "张某1", etype="人名")], filename="B.pdf")
    result = rule_unify([a, b])
    merged = {(iid, r["id"]): r["replacement"]
              for iid, revs in result.revisions_by_item.items() for r in revs}
    # 李四与张三不同姓但同号 → 撞号：后到者（B 卷）按族计数分配下一个号（确定=张某2）
    assert merged[("item-b", "E001")] == "张某2"
    a_final = merged.get(("item-a", "E001"), "张某1")  # A 卷首现值保持
    assert a_final != merged[("item-b", "E001")]  # 编号案内唯一
    assert any(c.get("reason") == "collision_split" for c in result.conflicts)


def test_rule_unify_same_surname_same_value_merged():
    """同姓同值=同实体多写法（判官同相约定）→ 共用编号（不拆）。"""
    a = _case("item-a", 0, [_entry("E001", "张三", "张某1", etype="人名")], filename="A.pdf")
    b = _case("item-b", 1, [_entry("E001", "张三丰", "张某1", etype="人名")], filename="B.pdf")
    result = rule_unify([a, b])
    merged = {(iid, r["id"]): r["replacement"]
              for iid, revs in result.revisions_by_item.items() for r in revs}
    assert merged.get(("item-b", "E001"), "张某1") == "张某1"
    assert result.same_value_groups and result.same_value_groups[0]["quotes"] == ["张三", "张三丰"]


def test_rule_unify_org_substring_merged():
    """机构名互为子串同值 → 同实体（全称/简称）→ 共用编号。"""
    a = _case("item-a", 0, [_entry("E001", "甲市乙公司全称", "某乙公司1")], filename="A.pdf")
    b = _case("item-b", 1, [_entry("E001", "乙公司", "某乙公司1")], filename="B.pdf")
    result = rule_unify([a, b])
    merged = {(iid, r["id"]): r["replacement"]
              for iid, revs in result.revisions_by_item.items() for r in revs}
    assert merged.get(("item-b", "E001"), "某乙公司1") == "某乙公司1"


def test_rule_unify_mask_untouched_describe_not_conflict():
    a = _case("a", 0, [
        _entry("E001", "999900001111222233", "999900********2233", action="mask", etype="账号"),
        _entry("E002", "图A", "说明A", action="describe", etype="[类型1]"),
    ])
    b = _case("b", 1, [_entry("E002", "图B", "说明B", action="describe", etype="[类型1]")])
    result = rule_unify([a, b])
    assert result.conflicts == []
    assert ("a", "E001") not in {(iid, r["id"])
                                 for iid, revs in result.revisions_by_item.items() for r in revs}


def test_rule_unify_no_revision_when_identical():
    entries = [_entry("E001", "甲公司", "某甲1")]
    result = rule_unify([_case("a", 0, entries), _case("b", 1, entries)])
    assert result.revisions_by_item == {} and result.requoted == 0


def test_rule_unify_deterministic():
    a = _case("item-a", 0, [_entry("E001", "甲公司", "某甲3")])
    b = _case("item-b", 1, [_entry("E001", "甲公司", "某甲1")])
    assert (json.dumps(rule_unify([a, b]).revisions_by_item, sort_keys=True)
            == json.dumps(rule_unify([a, b]).revisions_by_item, sort_keys=True))


# ---------------------------------------------------------------------------
# 2) 建议 schema（I6 越权字段）
# ---------------------------------------------------------------------------

def test_validate_suggestions_ok():
    out, err = validate_suggestions({"suggestions": [{
        "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
        "evidence": "B 卷使用简称", "confidence": "high"}]})
    assert err is None and out and out[0]["status"] == "pending"


def test_validate_suggestions_missing_evidence_rejected():
    _o, err = validate_suggestions({"suggestions": [
        {"canonical_quote": "甲", "aliases": ["乙"], "confidence": "high"}]})
    assert err and "evidence" in err


def test_validate_suggestions_extra_field_rejected():
    """I6：越权字段（action/replacement 等）整份拒绝。"""
    _o, err = validate_suggestions({"suggestions": [{
        "canonical_quote": "甲", "aliases": ["乙"], "evidence": "x",
        "confidence": "high", "action": "keep"}]})
    assert err and "越权字段" in err


# ---------------------------------------------------------------------------
# 3) suggestions_as_revisions（accept/reject）
# ---------------------------------------------------------------------------

def test_suggestions_as_revisions_unify_alias():
    a = _case("item-a", 0, [
        _entry("E001", "甲公司全称", "某甲1"),
        _entry("E002", "甲公司", "某甲2"),
    ])
    state = {"suggestions": [{
        "id": "s1", "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
        "evidence": "同一机构全称/简称", "confidence": "high", "status": "accepted"}]}
    revs = suggestions_as_revisions(state, [a])
    by_id = {r["id"]: r for r in revs["item-a"]}
    assert by_id["E002"]["replacement"] == "某甲1"


def test_suggestions_as_revisions_rejected_ignored():
    a = _case("item-a", 0, [_entry("E001", "甲公司全称", "某甲1"), _entry("E002", "甲公司", "某甲2")])
    state = {"suggestions": [{
        "id": "s1", "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
        "evidence": "x", "confidence": "high", "status": "rejected"}]}
    assert suggestions_as_revisions(state, [a]) == {}


# ---------------------------------------------------------------------------
# 4) 编排层端到端（真 JobStore + 假 file_store）
# ---------------------------------------------------------------------------

class _FakeFileStore(dict):
    def get(self, key):
        return dict.__getitem__(self, key) if dict.__contains__(self, key) else None


@pytest.fixture
def case_env(tmp_path, monkeypatch):
    store = JobStore(str(tmp_path / "jobs.sqlite3"))
    fs = _FakeFileStore()
    import app.services.file_management_service as fms

    monkeypatch.setattr(fms, "file_store", fs)
    return store, fs


def _add_item(store, fs, job_id, file_id, entries, order=0, filename="", status=None):
    item_id = store.add_item(job_id, file_id, sort_order=order)
    fs[file_id] = {
        "file_id": file_id,
        "original_filename": filename or f"{file_id}.pdf",
        "filename": filename or f"{file_id}.pdf",
        "agent_md_draft": {"ledger": _ledger(entries), "carrier": "mineru"},
    }
    if status:
        store.update_item_status(item_id, status)
    return item_id


def _two_item_job(store, fs, entries_a, entries_b, *, status=JobItemStatus.AWAITING_REVIEW):
    job_id = store.create_job(job_type=JobType.AGENT_BATCH, title="案")
    ia = _add_item(store, fs, job_id, "f-a", entries_a, order=0, filename="A卷.pdf", status=status)
    ib = _add_item(store, fs, job_id, "f-b", entries_b, order=1, filename="B卷.pdf", status=status)
    return job_id, ia, ib


def test_rule_stage_writes_revisions_only_for_awaiting_review(case_env):
    """I10：只写 AWAITING_REVIEW item；PENDING/COMPLETED 不复活草稿。"""
    store, fs = case_env
    job_id, ia, ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司全称", "某甲2")],
        status=None,  # PENDING
    )
    out = cu.run_rule_stage(store, job_id)
    assert out["status"] == "done"
    assert store.get_item_review_draft(ia) is None and store.get_item_review_draft(ib) is None

    # 置为 AWAITING_REVIEW 后重跑 → 写入
    store.update_item_status(ia, JobItemStatus.AWAITING_REVIEW)
    store.update_item_status(ib, JobItemStatus.AWAITING_REVIEW)
    cu.run_rule_stage(store, job_id)
    draft_b = store.get_item_review_draft(ib)
    assert draft_b["agent_md_ledger_revisions"][0]["replacement"] == "某甲1"


def test_rule_stage_fingerprint_content_aware(case_env):
    """I3：内容变化（条数不变）→ 重跑并重建修订。"""
    store, fs = case_env
    job_id, ia, ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司全称", "某甲2")])
    cu.run_rule_stage(store, job_id)
    assert store.get_item_review_draft(ib)["agent_md_ledger_revisions"][0]["replacement"] == "某甲1"

    # 账本内容替换（条目数不变）
    fs["f-a"]["agent_md_draft"]["ledger"] = _ledger([_entry("E001", "乙公司全称", "某乙1")])
    fs["f-b"]["agent_md_draft"]["ledger"] = _ledger([_entry("E001", "乙公司全称", "某乙2")])
    out = cu.run_rule_stage(store, job_id)
    assert out["status"] == "done"
    draft_b = store.get_item_review_draft(ib)
    assert draft_b["agent_md_ledger_revisions"][0]["replacement"] == "某乙1"  # 旧 某甲1 已被重建


def test_generate_suggestions_single_file_skipped(case_env):
    store, fs = case_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH)
    _add_item(store, fs, job_id, "f-a", [_entry("E001", "甲公司", "某甲1")])
    out = cu.generate_suggestions(store, job_id)  # 同步函数
    assert out["status"] == "skipped"


def test_generate_suggestions_reads_ledger_contract(case_env, monkeypatch):
    """C3：输出走 ledger_path→result["ledger"]（账本官同构）；假 runtime 真写 ledger 文件。"""
    store, fs = case_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司", "某甲2")])[0]
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD",
                        json.dumps(["bash", "-c", "cat 账本官任务书.md", "_"]), raising=False)

    class _Runtime:
        def submit(self, run_dir, spec):
            assert Path(spec["ledger_path"]).name == "suggestions.json"
            Path(spec["ledger_path"]).write_text(json.dumps({"suggestions": [{
                "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
                "evidence": "全称与简称", "confidence": "high"}]}, ensure_ascii=False),
                encoding="utf-8")
            return "t1"

        def wait(self, task_id, timeout=None):
            ledger = json.loads(Path(self._ledger_path).read_text(encoding="utf-8"))
            return {"status": "succeeded", "ledger": ledger, "outputs": {}, "events": []}

    rt = _Runtime()
    orig_submit = rt.submit

    def _submit(run_dir, spec):
        rt._ledger_path = spec["ledger_path"]
        return orig_submit(run_dir, spec)

    rt.submit = _submit  # type: ignore[method-assign]
    out = cu.generate_suggestions(store, job_id, runtime=rt)
    assert out["status"] == "done" and out["suggestions"], out
    state = load_case_state(cu._job_config(store.get_job(job_id)))
    assert state["suggestions_status"] == "done"


def test_generate_suggestions_missing_evidence_fails_explicitly(case_env, monkeypatch):
    store, fs = case_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司", "某甲2")])[0]
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD",
                        json.dumps(["bash", "-c", "cat 账本官任务书.md", "_"]), raising=False)

    class _Runtime:
        def submit(self, run_dir, spec):
            Path(spec["ledger_path"]).write_text(json.dumps({"suggestions": [{
                "canonical_quote": "甲公司全称", "aliases": ["甲公司"], "confidence": "high"}]},
                ensure_ascii=False), encoding="utf-8")
            return "t1"

        def wait(self, task_id, timeout=None):
            return {"status": "succeeded", "ledger": {"suggestions": [{
                "canonical_quote": "甲公司全称", "aliases": ["甲公司"], "confidence": "high"}]}}

    out = cu.generate_suggestions(store, job_id, runtime=_Runtime())
    assert out["status"] == "failed" and "evidence" in (out["error"] or "")


def test_generate_suggestions_history_preserved(case_env, monkeypatch):
    """I8：已裁决建议进 history，重生成不清审计。"""
    store, fs = case_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司", "某甲2")])[0]
    job = store.get_job(job_id)
    state = {"suggestions": [{"id": "old", "canonical_quote": "甲", "aliases": ["乙"],
                              "evidence": "x", "confidence": "high", "status": "rejected"}],
             "suggestions_status": "done"}
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD",
                        json.dumps(["bash", "-c", "cat 账本官任务书.md", "_"]), raising=False)

    class _Runtime:
        def submit(self, run_dir, spec):
            Path(spec["ledger_path"]).write_text(json.dumps({"suggestions": []}), encoding="utf-8")
            return "t1"

        def wait(self, task_id, timeout=None):
            return {"status": "succeeded", "ledger": {"suggestions": []}}

    cu.generate_suggestions(store, job_id, runtime=_Runtime())
    st = load_case_state(cu._job_config(store.get_job(job_id)))
    assert any(h.get("id") == "old" for h in st.get("suggestions_history") or [])


# ---------------------------------------------------------------------------
# 5) 确认闸（D8/C1 兜底/C8）
# ---------------------------------------------------------------------------

def test_gate_pending_suggestions_409(case_env):
    from app.services.job_management_service import _assert_case_unify_ready

    store, fs = case_env
    job_id = _two_item_job(store, fs, [_entry("E001", "甲公司", "某甲1")], [_entry("E001", "甲公司", "某甲1")])[0]
    cu.run_rule_stage(store, job_id)
    job = store.get_job(job_id)
    state = load_case_state(cu._job_config(job))
    state["suggestions"] = [{"id": "s1", "status": "pending", "canonical_quote": "甲",
                             "aliases": ["乙"], "evidence": "x", "confidence": "high"}]
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))
    with pytest.raises(AppError) as exc:
        _assert_case_unify_ready(store, store.get_job(job_id))
    assert exc.value.error_code == "CASE_SUGGESTIONS_PENDING"


def test_gate_rule_failed_409(case_env):
    from app.services.job_management_service import _assert_case_unify_ready

    store, fs = case_env
    job_id = _two_item_job(store, fs, [_entry("E001", "甲公司", "某甲1")], [_entry("E001", "甲公司", "某甲1")])[0]
    job = store.get_job(job_id)
    store.update_job_config(job_id, save_case_state(cu._job_config(job),
                                                    {"status": "failed", "error": "boom"}))
    with pytest.raises(AppError) as exc:
        _assert_case_unify_ready(store, store.get_job(job_id))
    assert exc.value.error_code == "CASE_UNIFY_FAILED"


def test_gate_single_file_not_blocked(case_env):
    from app.services.job_management_service import _assert_case_unify_ready

    store, fs = case_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH)
    _add_item(store, fs, job_id, "f-a", [_entry("E001", "甲公司", "某甲1")],
              status=JobItemStatus.AWAITING_REVIEW)  # settled（五审 C1 闸放行终态）
    _assert_case_unify_ready(store, store.get_job(job_id))  # 不抛


def test_gate_not_settled_409(case_env):
    """五审 C1：存在非终态 item → 409 CASE_NOT_SETTLED（禁止提前整案确认）。"""
    from app.services.job_management_service import _assert_case_unify_ready

    store, fs = case_env
    # 两 item 建为 PENDING（status=None 默认）；A 升 awaiting_review，B 仍在排队
    job_id, ia, _ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司", "某甲1")], [_entry("E001", "甲公司", "某甲1")],
        status=None)
    store.update_item_status(ia, JobItemStatus.AWAITING_REVIEW)
    with pytest.raises(AppError) as exc:
        _assert_case_unify_ready(store, store.get_job(job_id))
    assert exc.value.error_code == "CASE_NOT_SETTLED"


def test_gate_backfill_rule_stage_when_missing(case_env):
    """C1 兜底：state 缺失且 ≥2 账本 → 闸前自动补跑规则层。"""
    from app.services.job_management_service import _assert_case_unify_ready

    store, fs = case_env
    job_id, _ia, _ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司全称", "某甲2")])
    _assert_case_unify_ready(store, store.get_job(job_id))
    state = load_case_state(cu._job_config(store.get_job(job_id)))
    assert state.get("status") == "done"  # 补跑发生


def test_queue_refresh_triggers_rule_stage(case_env, monkeypatch):
    """C1 接线：识别工人动线（SimpleTaskQueue._refresh_job_status）触发规则层。"""
    from app.services.task_queue import SimpleTaskQueue

    store, fs = case_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司全称", "某甲2")])[0]

    called = {}

    def _fake_run(store_, job_id_):
        called["hit"] = True
        return {"status": "done"}

    monkeypatch.setattr("app.services.case_unify_orchestrator.run_rule_stage", _fake_run)
    q = SimpleTaskQueue.__new__(SimpleTaskQueue)  # 轻量实例（不启动 worker）
    q._refresh_job_status(store, job_id)
    assert called.get("hit") is True


def test_approve_endpoint_rejects_agent_batch(api_env):
    """C8：/review/approve 对供料批量 409 机读码（不裸审批出码）。"""
    store, fs = api_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH)
    item_id = _add_item(store, fs, job_id, "f-a", [_entry("E001", "甲", "某甲1")],
                        status=JobItemStatus.AWAITING_REVIEW)
    resp = client.post(f"/api/v1/jobs/{job_id}/items/{item_id}/review/approve")
    assert resp.status_code == 409, resp.text
    assert resp.json().get("error_code") == "AGENT_BATCH_REQUIRES_CASE_CONFIRM"


# ---------------------------------------------------------------------------
# 6) C5：autosave 不擦案级 revisions；I7：用户 decisions 优先
# ---------------------------------------------------------------------------

def test_save_review_draft_preserves_case_revisions(case_env):
    from app.services.job_management_service import save_review_draft

    store, fs = case_env
    job_id, _ia, ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司全称", "某甲2")])
    cu.run_rule_stage(store, job_id)
    assert store.get_item_review_draft(ib)["agent_md_ledger_revisions"]

    # UI autosave 只带 decisions（无 revisions）→ 不能被擦
    save_review_draft(store, job_id, ib, {"agent_md_decisions": [{"id": "E001", "action": "keep"}]})
    draft = store.get_item_review_draft(ib)
    assert draft["agent_md_ledger_revisions"], "autosave 擦掉了案级 revisions（C5 回归）"
    assert draft["agent_md_decisions"][0]["id"] == "E001"


def test_decided_revisions_dropped_for_user_priority():
    """I7：用户显式改判的条目不再被案级修订覆盖。"""
    from app.services.job_management_service import _drop_decided_revisions

    revs = [{"id": "E001", "action": "pseudonym", "replacement": "某甲1"},
            {"id": "E002", "action": "pseudonym", "replacement": "某甲2"}]
    kept = _drop_decided_revisions(revs, [{"id": "E001", "action": "exclude"}])
    assert [r["id"] for r in kept] == ["E002"]


# ---------------------------------------------------------------------------
# 7) 端点（C2 config 键 / C7 owner / I4 投影）
# ---------------------------------------------------------------------------

@pytest.fixture
def api_env(tmp_path, monkeypatch):
    from app.api.jobs import get_job_store as jobs_get_store
    from app.core.auth import require_auth as jobs_require_auth

    store = JobStore(str(tmp_path / "jobs.sqlite3"))
    fs = _FakeFileStore()
    import app.services.file_management_service as fms

    monkeypatch.setattr(fms, "file_store", fs)
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    app.dependency_overrides[jobs_get_store] = lambda: store
    app.dependency_overrides[jobs_require_auth] = lambda: "local_user"
    yield store, fs
    app.dependency_overrides.pop(jobs_get_store, None)
    app.dependency_overrides.pop(jobs_require_auth, None)


def test_case_mapping_endpoint_reads_config(api_env):
    """C2：端点读 config_json（status/conflicts 真实透出，而非永远 not_run）。"""
    store, fs = api_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司全称", "某甲2")])[0]
    cu.run_rule_stage(store, job_id)
    resp = client.get(f"/api/v1/jobs/{job_id}/case-mapping")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "done"
    assert data["conflicts"], "conflicts 未透出（C2 回归）"
    # I4：聚合行套 revisions 后同实体一行
    row = next(r for r in data["rows"] if "甲公司全称" in r["original_text"])
    assert row["replacement"] == "某甲1"
    assert len(row["files"]) == 2


def test_case_mapping_owner_isolation(api_env):
    """C7 相邻：非 owner 访问 → 404。"""
    store, fs = api_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH, owner_id="other-user")
    _add_item(store, fs, job_id, "f-a", [_entry("E001", "甲", "某甲1")])
    resp = client.get(f"/api/v1/jobs/{job_id}/case-mapping")
    assert resp.status_code in (404, 403), resp.text


def test_decide_endpoint_roundtrip(api_env, monkeypatch):
    """C2/I8：decide 端点可找到建议并持久化状态。"""
    store, fs = api_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")], [_entry("E001", "甲公司", "某甲2")])[0]
    job = store.get_job(job_id)
    state = {"suggestions": [{"id": "s1", "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
                              "evidence": "x", "confidence": "high", "status": "pending"}],
             "suggestions_status": "done"}
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))
    resp = client.post(f"/api/v1/jobs/{job_id}/case-suggestions/s1/decide",
                       json={"decide": "reject"})
    assert resp.status_code == 200, resp.text
    st = load_case_state(cu._job_config(store.get_job(job_id)))
    assert st["suggestions"][0]["status"] == "rejected"

def test_commit_all_path_gate_wired(case_env):
    """I9 接线钉：批量确认真路径（commit_all_reviews→commit_all_agent_md_reviews）被闸拦。"""
    import asyncio

    from app.services.job_management_service import commit_all_reviews

    store, fs = case_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "甲公司", "某甲1")], [_entry("E001", "甲公司", "某甲1")])[0]
    cu.run_rule_stage(store, job_id)
    job = store.get_job(job_id)
    state = load_case_state(cu._job_config(job))
    state["suggestions"] = [{"id": "s1", "status": "pending", "canonical_quote": "甲",
                             "aliases": ["乙"], "evidence": "x", "confidence": "high"}]
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))
    with pytest.raises(AppError) as exc:
        asyncio.run(commit_all_reviews(store, job_id))
    assert exc.value.error_code == "CASE_SUGGESTIONS_PENDING"


def test_single_commit_path_gate_wired(case_env):
    """I9 接线钉：单条确认真路径（commit_agent_md_review）被闸拦。"""
    import asyncio

    from app.services.job_management_service import commit_agent_md_review

    store, fs = case_env
    job_id, ia, _ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司", "某甲1")], [_entry("E001", "甲公司", "某甲1")])
    cu.run_rule_stage(store, job_id)
    job = store.get_job(job_id)
    state = load_case_state(cu._job_config(job))
    state["suggestions"] = [{"id": "s1", "status": "pending", "canonical_quote": "甲",
                             "aliases": ["乙"], "evidence": "x", "confidence": "high"}]
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))
    item = store.get_item(ia)
    with pytest.raises(AppError) as exc:
        asyncio.run(commit_agent_md_review(store, store.get_job(job_id), item, []))
    assert exc.value.error_code == "CASE_SUGGESTIONS_PENDING"

# ---------------------------------------------------------------------------
# 8) 增量评审（2026-12-04）：New-1/New-2/Important-2/3 + Minor-2
# ---------------------------------------------------------------------------

def test_suggest_cmd_replaces_full_wrapper_path(monkeypatch, tmp_path):
    """New-1：生产 wrapper 形状（cat 全路径账本官任务书）替换后任务书路径正确。"""
    from app.services.case_unify_orchestrator import _resolve_suggest_cmd

    # .env:10 的真实形状（全路径 cat）
    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps(["bash", "-c",
                    'cp -f "$AGENT_SOURCE_PATH" 源卷.pdf 2>/dev/null; dsh headless --patch '
                    '/app/app/services/redact_skill/agent-profile-patch.yml --json '
                    '"$(cat /app/app/services/redact_skill/docs/账本官任务书.md)" '
                    '> agent_stdout.log 2>&1', "_"]),
        raising=False,
    )
    import shlex

    # tmp_path = 运行时绝对路径（源码无 /tmp 字面量 → G4 安全）；断言 cat 操作数逐字正确
    task = tmp_path / "case_unify_task.md"
    cmd = _resolve_suggest_cmd(task)
    flat = " ".join(cmd)
    assert "账本官任务书" not in flat, f"任务书 token 未替换干净：{flat[-120:]}"
    assert f"cat {shlex.quote(str(task))}" in flat, f"cat 操作数不正确：{flat[-160:]}"
    # 旧实现（只换文件名）会残留 `/docs/` 前缀拼废路径——绝对路径下此断言可红
    assert "/docs/" not in flat


def test_suggest_cmd_missing_taskbook_token_fails():
    """New-1 负例：wrapper 无任务书形状 → 显式失败（不静默用错任务书）。"""
    import app.core.config as cfg
    from app.services.case_unify_orchestrator import _resolve_suggest_cmd

    saved = cfg.settings.AGENT_MD_AGENT_CMD
    try:
        cfg.settings.AGENT_MD_AGENT_CMD = json.dumps(["bash", "-c", "echo hi", "_"])
        with pytest.raises(cu.CaseUnifyError):
            _resolve_suggest_cmd(Path("t.md"))
    finally:
        cfg.settings.AGENT_MD_AGENT_CMD = saved


def test_accept_suggestion_keeps_rule_revisions(case_env):
    """New-2：接受一条**命中不同条目**的建议，不得抹掉同 item 的规则层修订。

    构造：B 卷 E001（甲公司全称，跨文件异值 → 规则层修订）+ E007/E008（丁公司组，
    accept 建议会改 E008）。断言 E001 的 rule 修订在、E008 的 suggestion 修订也在。
    """
    from app.services.case_unify_service import save_case_state, suggestions_as_revisions

    store, fs = case_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH, title="案")
    _add_item(store, fs, job_id, "f-a", [
        _entry("E001", "甲公司全称", "某甲1"),
    ], order=0, filename="A卷.pdf", status=JobItemStatus.AWAITING_REVIEW)
    ib = _add_item(store, fs, job_id, "f-b", [
        _entry("E001", "甲公司全称", "某甲2"),   # 异值 → 规则修订
        _entry("E007", "丁公司全称", "某丁1", etype="机构"),
        _entry("E008", "丁公司", "某丁2", etype="机构"),  # accept 建议后 → 某丁1
    ], order=1, filename="B卷.pdf", status=JobItemStatus.AWAITING_REVIEW)
    cu.run_rule_stage(store, job_id)
    draft_b = store.get_item_review_draft(ib)
    rule_ids = {str(r.get("id")) for r in draft_b["agent_md_ledger_revisions"]}
    assert "E001" in rule_ids, f"规则修订未落：{rule_ids}"

    job = store.get_job(job_id)
    state = load_case_state(cu._job_config(job))
    state["suggestions"] = [{
        "id": "s9", "canonical_quote": "丁公司全称", "aliases": ["丁公司"],
        "evidence": "全称/简称", "confidence": "high", "status": "accepted"}]
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))

    revs = suggestions_as_revisions(state, cu.collect_case_ledgers(store, job_id))
    assert revs.get(ib), "建议未命中任何条目（测试构造无效）"
    cu._write_item_revisions(store, revs, source="suggestion")

    draft_b = store.get_item_review_draft(ib)
    by_id = {str(r.get("id")): r for r in draft_b["agent_md_ledger_revisions"]}
    assert "E001" in by_id, "接受建议后规则层修订被抹掉（New-2 回归）"
    assert by_id.get("E008", {}).get("replacement") == "某丁1", "建议修订未落"


def test_suggestions_history_accepted_consumed(case_env):
    """Important-2：accepted 被移入 history 后仍参与 revisions 重放。"""
    a = _case("item-a", 0, [
        _entry("E001", "甲公司全称", "某甲1"),
        _entry("E002", "甲公司", "某甲2"),
    ])
    state = {
        "suggestions": [],
        "suggestions_history": [{
            "id": "h1", "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
            "evidence": "x", "confidence": "high", "status": "accepted"}],
    }
    revs = suggestions_as_revisions(state, [a])
    assert revs["item-a"][0]["replacement"] == "某甲1"


def test_case_mapping_uses_rule_snapshot_when_draft_cleared(api_env):
    """Important-3：完成态 review_draft 被清空后，案级表仍用规则快照（不回落 base）。"""
    store, fs = api_env
    job_id, ia, ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")],
        [_entry("E001", "甲公司全称", "某甲2")])
    cu.run_rule_stage(store, job_id)
    # 模拟 complete_item_review 清空草稿
    store.clear_item_review_draft(ib)
    resp = client.get(f"/api/v1/jobs/{job_id}/case-mapping")
    assert resp.status_code == 200
    rows = [r for r in resp.json()["rows"] if "甲公司全称" in r["original_text"]]
    assert len(rows) == 1 and rows[0]["replacement"] == "某甲1", "完成态回落基础值（Important-3 回归）"


def test_fingerprint_page_change_triggers_rerun(case_env):
    """Minor-2：page（D7 tie-break 输入）变化必换指纹。"""
    store, fs = case_env
    job_id, _ia, _ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司", "某甲5", page=5)],
        [_entry("E001", "甲公司", "某甲1", page=1)])
    first = cu.run_rule_stage(store, job_id)
    assert first["status"] == "done"
    # 仅翻页（四元组不变）
    fs["f-a"]["agent_md_draft"]["ledger"] = _ledger([_entry("E001", "甲公司", "某甲5", page=0)])
    fs["f-b"]["agent_md_draft"]["ledger"] = _ledger([_entry("E001", "甲公司", "某甲1", page=9)])
    again = cu.run_rule_stage(store, job_id)
    assert again["status"] == "done", "page 变化未触发重跑（指纹漏 page）"

def test_suggest_cmd_double_quoted_path_shape(monkeypatch, tmp_path):
    """Minor-3：wrapper 用 `cat "<path>"` 双引号形状也能整段替换（不残留右引号）。"""
    import shlex

    from app.services.case_unify_orchestrator import _resolve_suggest_cmd

    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps(["bash", "-c", 'dsh headless --json "$(cat \"/app/x/账本官任务书.md\")"', "_"]),
        raising=False,
    )
    task = tmp_path / "t.md"
    cmd = _resolve_suggest_cmd(task)
    flat = " ".join(cmd)
    assert "账本官任务书" not in flat
    assert f"cat {shlex.quote(str(task))}" in flat


def test_accept_endpoint_writes_suggestion_revisions(api_env):
    """三审 C1：accept 端点走真路径（会产 revisions 场景）→ 200 + 修订落草稿。"""
    store, fs = api_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH)
    _add_item(store, fs, job_id, "f-a", [_entry("E001", "甲公司全称", "某甲1")],
              order=0, filename="A卷.pdf", status=JobItemStatus.AWAITING_REVIEW)
    ib = _add_item(store, fs, job_id, "f-b", [
        _entry("E001", "甲公司全称", "某甲1"),
        _entry("E002", "甲公司", "某甲2"),
    ], order=1, filename="B卷.pdf", status=JobItemStatus.AWAITING_REVIEW)
    job = store.get_job(job_id)
    state = {"suggestions": [{"id": "s1", "canonical_quote": "甲公司全称",
                              "aliases": ["甲公司"], "evidence": "简称", "confidence": "high",
                              "status": "pending"}], "suggestions_status": "done"}
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))
    resp = client.post(f"/api/v1/jobs/{job_id}/case-suggestions/s1/decide",
                       json={"decide": "accept"})
    assert resp.status_code == 200, resp.text
    assert resp.json().get("revisions_written", 0) >= 1
    draft = store.get_item_review_draft(ib) or {}
    revs = {str(r.get("id")): r for r in draft.get("agent_md_ledger_revisions") or []}
    assert revs.get("E002", {}).get("replacement") == "某甲1"


def test_approve_non_owner_404(api_env):
    """I-7 反向：非 owner 访问 agent_batch approve → 404（先 owner 后类型）。"""
    store, fs = api_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH, owner_id="other-user")
    item_id = _add_item(store, fs, job_id, "f-a", [_entry("E001", "甲", "某甲1")],
                        status=JobItemStatus.AWAITING_REVIEW)
    resp = client.post(f"/api/v1/jobs/{job_id}/items/{item_id}/review/approve")
    assert resp.status_code == 404


def test_case_mapping_exposes_same_value_groups(api_env):
    """I-1 反向：同值多写法组透出（前端警示数据面）。"""
    store, fs = api_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "张三丰", "张某1", etype="人名")],
        [_entry("E001", "张三", "张某1", etype="人名")])[0]
    cu.run_rule_stage(store, job_id)
    resp = client.get(f"/api/v1/jobs/{job_id}/case-mapping")
    assert resp.json().get("same_value_groups"), "same_value_groups 未透出"


def test_gate_ensure_stage_error_409(api_env, monkeypatch):
    """I-6 反向：ensure_rule_stage 抛 CaseUnifyError → AppError(409)。"""
    store, fs = api_env
    job_id = _two_item_job(
        store, fs, [_entry("E001", "甲公司", "某甲1")], [_entry("E001", "甲公司", "某甲1")])[0]

    def _boom(store_, job_id_):
        raise cu.CaseUnifyError("rule exploded")

    monkeypatch.setattr("app.services.case_unify_orchestrator.run_rule_stage", _boom)
    from app.services.job_management_service import _assert_case_unify_ready

    with pytest.raises(AppError) as exc:
        _assert_case_unify_ready(store, store.get_job(job_id))
    assert exc.value.error_code == "CASE_UNIFY_FAILED"

def test_accept_endpoint_failure_keeps_pending_and_retry_succeeds(api_env, monkeypatch):
    """四审 C1 判据：写修订失败 → 500、建议仍 pending（无半状态）；恢复后重试 200。"""
    store, fs = api_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH)
    _add_item(store, fs, job_id, "f-a", [_entry("E001", "甲公司全称", "某甲1")],
              order=0, filename="A卷.pdf", status=JobItemStatus.AWAITING_REVIEW)
    _add_item(store, fs, job_id, "f-b", [
        _entry("E001", "甲公司全称", "某甲1"),
        _entry("E002", "甲公司", "某甲2"),
    ], order=1, filename="B卷.pdf", status=JobItemStatus.AWAITING_REVIEW)
    job = store.get_job(job_id)
    state = {"suggestions": [{"id": "s1", "canonical_quote": "甲公司全称",
                              "aliases": ["甲公司"], "evidence": "简称", "confidence": "high",
                              "status": "pending"}], "suggestions_status": "done"}
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))

    # 第一次：写修订抛错 → 500，状态仍 pending
    def _boom(*args, **kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr("app.services.case_unify_orchestrator._write_item_revisions", _boom)
    # TestClient 默认 raise 未处理异常（500 无 AppError handler 路径）
    with pytest.raises(RuntimeError):
        client.post(f"/api/v1/jobs/{job_id}/case-suggestions/s1/decide",
                    json={"decide": "accept"})
    st = load_case_state(cu._job_config(store.get_job(job_id)))
    assert st["suggestions"][0]["status"] == "pending", "失败后落了半状态（应仍 pending）"

    # 恢复后重试 → 200 accepted（undo 会撤掉 api_env 的 AUTH_ENABLED patch → 重设）
    monkeypatch.undo()
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    resp2 = client.post(f"/api/v1/jobs/{job_id}/case-suggestions/s1/decide",
                        json={"decide": "accept"})
    assert resp2.status_code == 200, resp2.text
    st2 = load_case_state(cu._job_config(store.get_job(job_id)))
    assert st2["suggestions"][0]["status"] == "accepted"


def test_case_mapping_suggestion_channel_on_completed(api_env):
    """四审 I-2 判据：完成态（清草稿）案级表对 suggestion 通道显示确认值（含 history 形态）。"""
    store, fs = api_env
    job_id, _ia, ib = _two_item_job(
        store, fs, [_entry("E001", "甲公司全称", "某甲1")],
        [_entry("E001", "甲公司全称", "某甲1"), _entry("E002", "甲公司", "某甲2")])
    cu.run_rule_stage(store, job_id)
    job = store.get_job(job_id)
    state = load_case_state(cu._job_config(job))
    # accepted 在 history（重生成后的形态）
    state["suggestions"] = []
    state["suggestions_history"] = [{
        "id": "h1", "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
        "evidence": "简称", "confidence": "high", "status": "accepted"}]
    store.update_job_config(job_id, save_case_state(cu._job_config(job), state))
    # 模拟完成态清草稿
    store.clear_item_review_draft(ib)
    resp = client.get(f"/api/v1/jobs/{job_id}/case-mapping")
    rows = [r for r in resp.json()["rows"] if r["original_text"] == "甲公司"]
    assert rows and rows[0]["replacement"] == "某甲1", "suggestion 通道完成态未投影（四审 I-2）"


def test_suggest_cmd_double_quoted_quote_balance(monkeypatch, tmp_path):
    r"""四审-3：双引号形状替换后引号配平（旧 \S* 正则残引号必红）。"""
    import shlex

    from app.services.case_unify_orchestrator import _resolve_suggest_cmd

    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps(["bash", "-c", 'dsh --json "$(cat \"/app/x/账本官任务书.md\")"', "_"]),
        raising=False,
    )
    task = tmp_path / "t.md"
    cmd = _resolve_suggest_cmd(task)
    flat = " ".join(cmd)
    # 精确形态：$(cat '<path>') —— 操作数后必须紧跟右括号（残引号则失败）
    assert f"$(cat {shlex.quote(str(task))})" in flat, flat


def test_suggest_cmd_residual_token_guard(monkeypatch, tmp_path):
    """四审-3b：残留校验分支——形状不可识别时显式失败。"""
    from app.services.case_unify_orchestrator import _resolve_suggest_cmd

    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps(["bash", "-c", "echo 账本官任务书", "_"]), raising=False,
    )
    with pytest.raises(cu.CaseUnifyError):
        _resolve_suggest_cmd(tmp_path / "t.md")


def test_failed_items_filename_from_file_store(api_env):
    """四审-4a（Minor-1）：失败项文件名取 file_store.original_filename（非 UUID）。"""
    store, fs = api_env
    job_id = store.create_job(job_type=JobType.AGENT_BATCH)
    item_id = _add_item(store, fs, job_id, "f-c", [_entry("E001", "甲", "某甲1")],
                        filename="C卷.pdf")
    store.update_item_status(item_id, JobItemStatus.PROCESSING)
    store.update_item_status(item_id, JobItemStatus.FAILED)
    resp = client.get(f"/api/v1/jobs/{job_id}/case-mapping")
    failed = resp.json()["failed_items"]
    assert failed and failed[0]["filename"] == "C卷.pdf"


def test_collision_conflict_has_item_id(case_env):
    """四审-4b（Minor-2）：collision_split 冲突带 item_id。"""
    a = _case("item-a", 0, [_entry("E001", "张三", "张某1", etype="人名")], filename="A.pdf")
    b = _case("item-b", 1, [_entry("E001", "李四", "张某1", etype="人名")], filename="B.pdf")
    result = rule_unify([a, b])
    collision = next(c for c in result.conflicts if c.get("reason") == "collision_split")
    assert collision.get("item_id") == "item-b"


def test_legacy_note_channel_split(case_env):
    """四审-4c（Minor-7）：无 source 历史条目按 note 细分通道（建议不被 rule prune 清掉）。"""
    from app.services.case_unify_orchestrator import merge_revisions

    existing = [
        {"id": "E001", "action": "pseudonym", "replacement": "某甲1",
         "note": "案级归一：同实体化名统一/编号重排"},                       # rule
        {"id": "E002", "action": "pseudonym", "replacement": "某甲1",
         "note": "案级归一建议（已确认）：某甲1"},                            # suggestion
    ]
    # rule 通道重建：规则条目被替换，建议条目保留
    out = merge_revisions(existing, [{"id": "E009", "action": "pseudonym",
                                      "replacement": "某丁1"}], source="rule")
    ids = {str(r.get("id")) for r in out}
    assert "E002" in ids, "建议通道条目被 rule prune 清掉（Minor-7）"
    assert "E009" in ids

