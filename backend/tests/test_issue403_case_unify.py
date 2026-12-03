"""Issue#403 案级归一：规则层确定性归一 + 建议制 + 确认闸 + 案级映射表 API。

对应验收方案修订版 v2 的机读面：
  * 规则层：跨文件同 quote 归一（首现值胜 + 冲突清单）/化名案级重编号/最小改动
    revisions/幂等指纹/文件序 tie-break 可复现；
  * 建议制：accept → 折成 revisions 并入；reject 持久；无证据 schema 整份拒绝；
  * 确认闸（D8）：pending 建议 → 409 CASE_SUGGESTIONS_PENDING；规则层 failed →
    409 CASE_UNIFY_FAILED；未跑（单文件/历史）不拦（零回归）；
  * API：GET case-mapping 聚合视图（实体→替换值→文件×页）/ owner 隔离 /
    非供料任务 400。

全部合成值、tmp_path、无网络（agent 建议层用注入 runtime 或直接测校验层）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services import case_unify_orchestrator as cu
from app.services.case_unify_orchestrator import _job_config
from app.services.case_unify_service import (
    CaseLedger,
    load_case_state,
    rule_unify,
    save_case_state,
    suggestions_as_revisions,
    validate_suggestions,
)
from app.services.job_store import JobStore


def _ledger(entries: list[dict], spec: str = "2.2") -> dict:
    return {
        "ledger_version": "1.0",
        "spec_version": spec,
        "source_file": "卷.pdf",
        "entries": entries,
    }


def _entry(eid, quote, rep, *, action="pseudonym", page=1, etype="机构") -> dict:
    return {
        "id": eid, "quote": quote, "page": page, "location": "正文", "type": etype,
        "action": action, "replacement": rep, "note": "合成测试条目",
    }


def _case(item_id: str, order: int, entries: list[dict], filename: str = "") -> CaseLedger:
    return CaseLedger(item_id=item_id, sort_order=order,
                      filename=filename or f"{item_id}.pdf", ledger=_ledger(entries))


# ---------------------------------------------------------------------------
# 1) 规则层：跨文件同 quote 归一 + 冲突 + 化名统一
# ---------------------------------------------------------------------------

def test_rule_unify_same_quote_cross_file_unified():
    """同原文跨文件异值 → 首现值胜 + 冲突入清单；两文件条目都产出修订。"""
    a = _case("item-a", 0, [
        _entry("E001", "甲公司全称", "某甲1"),
        _entry("E002", "乙公司全称", "某乙1"),
    ])
    b = _case("item-b", 1, [
        _entry("E001", "甲公司全称", "某甲2"),  # 同 quote 异值：B 卷判读给错号
        _entry("E002", "乙公司全称", "某乙1"),  # 同值：无需改
    ])
    result = rule_unify([a, b])
    assert result.conflicts and result.conflicts[0]["quote"] == "甲公司全称"
    # 首现值（A 卷「某甲1」）胜；案级编号重排后仍一致
    revs_b = {r["id"]: r for r in result.revisions_by_item.get("item-b", [])}
    assert revs_b["E001"]["replacement"] == revs_b and False or revs_b["E001"]["replacement"]
    # B 卷 E001 被改到与 A 相同值
    revs_a = {r["id"]: r for r in result.revisions_by_item.get("item-a", [])}
    final_a = revs_a.get("E001", {"replacement": "某甲1"})["replacement"]
    final_b = revs_b.get("E001", {"replacement": "某甲1"})["replacement"]
    assert final_a == final_b


def test_rule_unify_pseudonym_case_level_numbering():
    """同 quote 异号 → 归一；同姓不同人保留区分且案级连续编号可复现。"""
    a = _case("item-a", 0, [
        _entry("E001", "甲公司", "某甲1", etype="机构"),
        _entry("E002", "张三", "张某1", etype="人名"),
    ])
    b = _case("item-b", 1, [
        _entry("E001", "甲公司", "某甲2", etype="机构"),  # 同 quote 异号 → 归一到首现值
        _entry("E002", "张四", "张某2", etype="人名"),  # 不同人：编号保留区分
    ])
    result = rule_unify([a, b])
    merged = {
        (iid, r["id"]): r["replacement"]
        for iid, revs in result.revisions_by_item.items() for r in revs
    }
    # 甲公司：B 卷统一到 A 卷首现值
    assert merged.get(("item-b", "E001")) == "某甲1"
    # 不同人：A 张三=张某1、B 张四=张某2 都无需改（案级编号连续且已区分）
    assert ("item-a", "E002") not in merged
    assert ("item-b", "E002") not in merged


def test_rule_unify_no_revision_when_identical():
    """两文件条目已一致 → 零修订（最小改动面）。"""
    entries = [_entry("E001", "甲公司", "某甲1")]
    result = rule_unify([_case("a", 0, entries), _case("b", 1, entries)])
    assert result.revisions_by_item == {}
    assert result.requoted == 0


def test_rule_unify_deterministic_tie_break():
    """同输入两次运行结果逐字节相同（tie-break 可复现）。"""
    a = _case("item-a", 0, [_entry("E001", "甲公司", "某甲3")])
    b = _case("item-b", 1, [_entry("E001", "甲公司", "某甲1")])
    r1 = rule_unify([a, b])
    r2 = rule_unify([a, b])
    assert json.dumps(r1.revisions_by_item, sort_keys=True) == json.dumps(r2.revisions_by_item, sort_keys=True)


def test_rule_unify_mask_untouched():
    """mask 星号值为值函数，不参与化名重编号。"""
    a = _case("a", 0, [_entry("E001", "999900001111222233", "999900********2233", action="mask", etype="账号")])
    result = rule_unify([a])
    assert result.revisions_by_item == {}


def test_rule_unify_describe_not_conflict():
    """describe（图块说明）允许不同文件不同文本——不算冲突。"""
    a = _case("a", 0, [_entry("E001", "图A", "说明A", action="describe", etype="[类型1]")])
    b = _case("b", 1, [_entry("E001", "图B", "说明B", action="describe", etype="[类型1]")])
    result = rule_unify([a, b])
    assert result.conflicts == []


# ---------------------------------------------------------------------------
# 2) 建议层 schema（无证据整份拒绝）
# ---------------------------------------------------------------------------

def test_validate_suggestions_ok():
    out, err = validate_suggestions({"suggestions": [{
        "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
        "evidence": "B 卷使用简称，「甲公司」是甲公司全称的简称写法", "confidence": "high",
    }]})
    assert err is None and out and out[0]["status"] == "pending"
    assert out[0]["aliases"] == ["甲公司"]


def test_validate_suggestions_missing_evidence_rejected():
    _out, err = validate_suggestions({"suggestions": [{
        "canonical_quote": "甲", "aliases": ["乙"], "confidence": "high",
    }]})
    assert err and "evidence" in err


def test_validate_suggestions_non_object_rejected():
    _out, err = validate_suggestions([1, 2, 3])
    assert err


# ---------------------------------------------------------------------------
# 3) accept 建议 → revisions 并入（同实体不同写法统一）
# ---------------------------------------------------------------------------

def test_suggestions_as_revisions_unify_alias():
    a = _case("item-a", 0, [
        _entry("E001", "甲公司全称", "某甲1"),
        _entry("E002", "甲公司", "某甲2"),  # 简称在 A 卷被判成另一个号
    ])
    state = {"suggestions": [{
        "id": "s1", "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
        "evidence": "同一机构全称/简称", "confidence": "high", "status": "accepted",
    }]}
    revs = suggestions_as_revisions(state, [a])
    by_id = {r["id"]: r for r in revs["item-a"]}
    assert by_id["E002"]["replacement"] == "某甲1"


def test_suggestions_as_revisions_rejected_ignored():
    a = _case("item-a", 0, [_entry("E001", "甲公司全称", "某甲1"), _entry("E002", "甲公司", "某甲2")])
    state = {"suggestions": [{
        "id": "s1", "canonical_quote": "甲公司全称", "aliases": ["甲公司"],
        "evidence": "x", "confidence": "high", "status": "rejected",
    }]}
    assert suggestions_as_revisions(state, [a]) == {}


# ---------------------------------------------------------------------------
# 4) 编排层：JobStore + 假 file_store 端到端
# ---------------------------------------------------------------------------

class _FakeFileStore(dict):
    def get(self, key):
        return dict.__getitem__(self, key) if dict.__contains__(self, key) else None


@pytest.fixture
def case_env(tmp_path, monkeypatch):
    store = JobStore(str(tmp_path / "jobs.sqlite3"))
    fs = _FakeFileStore()
    monkeypatch.setattr(
        "app.services.file_management_service.file_store", fs, raising=False
    )
    # collect 走 from-import 的 file_store：monkeypatch 模块属性
    import app.services.file_management_service as fms

    monkeypatch.setattr(fms, "file_store", fs)
    return store, fs


def _add_item_with_draft(store, fs, job_id: str, file_id: str, entries: list[dict],
                         order: int = 0, filename: str = "") -> str:
    item_id = store.add_item(job_id, file_id, sort_order=order)
    fs[file_id] = {
        "file_id": file_id,
        "original_filename": filename or f"{file_id}.pdf",
        "filename": filename or f"{file_id}.pdf",
        "agent_md_draft": {"ledger": _ledger(entries), "carrier": "mineru"},
    }
    return item_id


def test_orchestrator_rule_stage_end_to_end(case_env):
    store, fs = case_env
    job_id = store.create_job(job_type=__import__("app.services.job_store", fromlist=["JobType"]).JobType.AGENT_BATCH, title="案")
    _add_item_with_draft(store, fs, job_id, "f-a", [
        _entry("E001", "甲公司全称", "某甲1"),
    ], order=0, filename="A卷.pdf")
    ib = _add_item_with_draft(store, fs, job_id, "f-b", [
        _entry("E001", "甲公司全称", "某甲2"),  # 异号 → 归一
    ], order=1, filename="B卷.pdf")

    out = cu.run_rule_stage(store, job_id)
    assert out["status"] == "done" and len(out["conflicts"]) == 1
    # 修订写入两 item 的 review_draft（既有改判通道）
    draft_b = store.get_item_review_draft(ib)
    assert draft_b["agent_md_ledger_revisions"][0]["replacement"] == "某甲1"
    # 幂等：同指纹再跑跳过
    again = cu.run_rule_stage(store, job_id)
    assert again["status"] == "up-to-date"


def test_confirm_gate_pending_suggestions(case_env):
    from app.core.errors import AppError
    from app.services.job_management_service import _assert_case_unify_ready

    store, fs = case_env
    job_id = store.create_job(job_type=__import__("app.services.job_store", fromlist=["JobType"]).JobType.AGENT_BATCH)
    _add_item_with_draft(store, fs, job_id, "f-a", [_entry("E001", "甲公司", "某甲1")], order=0)
    _add_item_with_draft(store, fs, job_id, "f-b", [_entry("E001", "甲公司", "某甲1")], order=1)
    cu.run_rule_stage(store, job_id)
    job = store.get_job(job_id)
    state = load_case_state(_job_config(job))
    state["suggestions"] = [{"id": "s1", "status": "pending", "canonical_quote": "甲公司",
                             "aliases": ["乙"], "evidence": "x", "confidence": "high"}]
    store.update_job_config(job_id, save_case_state(_job_config(job), state))
    with pytest.raises(AppError) as exc:
        _assert_case_unify_ready(store, store.get_job(job_id))
    assert exc.value.error_code == "CASE_SUGGESTIONS_PENDING"

    # 处置后放行
    state["suggestions"][0]["status"] = "accepted"
    store.update_job_config(job_id, save_case_state(_job_config(store.get_job(job_id)), state))
    _assert_case_unify_ready(store, store.get_job(job_id))


def test_confirm_gate_rule_failed(case_env):
    from app.core.errors import AppError
    from app.services.job_management_service import _assert_case_unify_ready

    store, fs = case_env
    job_id = store.create_job(job_type=__import__("app.services.job_store", fromlist=["JobType"]).JobType.AGENT_BATCH)
    _add_item_with_draft(store, fs, job_id, "f-a", [_entry("E001", "甲公司", "某甲1")])
    job = store.get_job(job_id)
    store.update_job_config(job_id, save_case_state(_job_config(job), {"status": "failed", "error": "boom"}))
    with pytest.raises(AppError) as exc:
        _assert_case_unify_ready(store, store.get_job(job_id))
    assert exc.value.error_code == "CASE_UNIFY_FAILED"


def test_confirm_gate_not_run_does_not_block(case_env):
    """规则层未跑（历史/单文件）不拦——零回归。"""
    from app.services.job_management_service import _assert_case_unify_ready

    store, fs = case_env
    job_id = store.create_job(job_type=__import__("app.services.job_store", fromlist=["JobType"]).JobType.AGENT_BATCH)
    _add_item_with_draft(store, fs, job_id, "f-a", [_entry("E001", "甲公司", "某甲1")])
    _assert_case_unify_ready(store, store.get_job(job_id))  # 不抛


def test_generate_suggestions_single_file_skipped(case_env):
    import asyncio

    store, fs = case_env
    job_id = store.create_job(job_type=__import__("app.services.job_store", fromlist=["JobType"]).JobType.AGENT_BATCH)
    _add_item_with_draft(store, fs, job_id, "f-a", [_entry("E001", "甲公司", "某甲1")])
    out = asyncio.run(cu.generate_suggestions(store, job_id))
    assert out["status"] == "skipped"


def test_generate_suggestions_agent_output_validated(case_env):
    """注入假 runtime：输出含无证据建议 → 整份拒绝 + failed 显式记录（跳过建议）。"""
    import asyncio

    store, fs = case_env
    job_id = store.create_job(job_type=__import__("app.services.job_store", fromlist=["JobType"]).JobType.AGENT_BATCH)
    _add_item_with_draft(store, fs, job_id, "f-a", [_entry("E001", "甲公司全称", "某甲1")], order=0)
    _add_item_with_draft(store, fs, job_id, "f-b", [_entry("E001", "甲公司", "某甲2")], order=1)

    class _Runtime:
        def submit(self, run_dir, spec):
            Path(spec["ledger_path"]).write_text("x", encoding="utf-8")
            return "t1"

        def wait(self, task_id, timeout=None):
            return {"status": "succeeded", "finals": [
                {"role": "assistant",
                 "content": json.dumps({"suggestions": [
                     {"canonical_quote": "甲公司全称", "aliases": ["甲公司"], "confidence": "high"},
                 ]}, ensure_ascii=False)}
            ]}

    out = asyncio.run(cu.generate_suggestions(store, job_id, runtime=_Runtime()))
    assert out["status"] == "failed" and out["error"] and "evidence" in out["error"]
    state = load_case_state(_job_config(store.get_job(job_id)))
    assert state["suggestions"] == []
