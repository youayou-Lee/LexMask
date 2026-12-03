"""Issue#375 子任务 3：映射表 v2 派生 + 审阅改判=修订账本重跑 apply_ledger + run_summary 透出。

对应 Issue 正文 §2/§3 与「实施拆解建议」第 3 条：
  * 映射表 v2：顶层 ``{engine, spec_version, items[]}``；items 每条
    ``{id, original_text, entity_type, action, replacement, page, note, excluded}``；
    账本 entries 派生（mask/pseudonym 带 original_text；keep 条目 excluded=true）。
    落盘产物 ``_映射表_*.json`` 用 v2。
  * 审阅改判 = 修订账本 → 重跑库化 ``apply_ledger``（秒级、**绝不调模型/agent**——
    零模型调用钉住）；校验不过 = 显式失败不产出（零产物 + item 留在待复核）。
  * run_summary 进草稿并随 ``get_agent_md_mapping`` 透出。
  * 接线修复：``get_agent_md_mapping`` 5 键投影放行 action/page/note（「为什么没打」
    审阅可见性），旧字段不破坏；旧草稿（local 引擎 5 键 / run-1 skill 草稿）兼容。

全部合成 PII、无网络、无真实案卷、无固定 /tmp 路径（一律 ``tmp_path``）。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.core.config import settings
from app.services import file_management_service as fms
from app.services import job_management_service as jms
from app.services.agent_md_batch import AGENT_MD_DRAFT_KEY
from app.services.file_store_db import FileStoreDB
from app.services.job_models import JobItemStatus
from app.services.job_store import JobStore
from app.services.redact_skill.ledger import LEDGER_VERSION

# ---------------------------------------------------------------------------
# 夹具：合成账本卷（结构对齐 tests/test_redact_skill.py，全合成值）
# ---------------------------------------------------------------------------

SPEC_VERSION = "2.1"

MD_TEXT = (
    "# 执行情况报告\n\n"
    "申请人张三，身份证号330102198804125512，由中国工商银行北京分行受理。\n"
    "\n"
    "第二页：中国工商银行北京分行留存备案。\n"
)

ENTRIES = [
    {"id": "E001", "quote": "330102198804125512", "page": 1, "location": "第1页正文",
     "type": "身份证", "action": "mask", "replacement": "330102********5512", "note": "出生日期中段"},
    {"id": "E002", "quote": "张三", "page": 1, "location": "第1页正文",
     "type": "人名", "action": "pseudonym", "replacement": "张某1", "note": "主名"},
    {"id": "E003", "quote": "中国工商银行北京分行", "page": 1, "location": "第1页/第2页各一处",
     "type": "机构", "action": "keep", "replacement": None, "note": "机构按口径全保留"},
]


def _ledger() -> dict:
    return {
        "ledger_version": LEDGER_VERSION,
        "spec_version": SPEC_VERSION,
        "source_file": "测试卷.pdf",
        "entries": json.loads(json.dumps(ENTRIES, ensure_ascii=False)),
    }


def _run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "agent_runs" / "job375-item375"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "原文.md").write_text(MD_TEXT, encoding="utf-8")
    (run_dir / "ledger.json").write_text(
        json.dumps(_ledger(), ensure_ascii=False, indent=2), encoding="utf-8")
    return run_dir


def _run_summary(run_dir: Path) -> dict:
    return {
        "engine": "skill",
        "spec_version": SPEC_VERSION,
        "task_id": "abc123",
        "event_key": "j375i37",
        "run_dir": str(run_dir),
        "pages": 2,
        "entries": len(ENTRIES),
        "replacements": 2,
        "keep_entries": 1,
        "rounds": 1,
        "parse_ms": 12,
        "agent_ms": 3400,
        "apply_ms": 3,
        "total_ms": 3500,
        "warnings": [],
        "outputs": {},
    }


def _skill_draft(run_dir: Path, *, with_run_dir: bool = True) -> dict:
    """run_skill_engine 产物形状的草稿（mapping = run-1 账本派生 8 键条目）。"""
    from app.services.agent_runtime.skill_engine import ledger_to_mapping

    ledger = _ledger()
    summary = _run_summary(run_dir)
    if not with_run_dir:
        summary.pop("run_dir")
    return {
        "carrier": "mineru",
        "created_at": "2026-12-01T00:00:00+00:00",
        "structured_md": MD_TEXT,
        "segs": [],
        "entities": [],
        "mapping": ledger_to_mapping(ledger),
        "ledger": ledger,
        "run_summary": summary,
    }


def _store(tmp_path: Path) -> JobStore:
    return JobStore(str(tmp_path / "jobs.sqlite3"))


def _fake_file_store(tmp_path: Path, monkeypatch) -> FileStoreDB:
    fs = FileStoreDB(str(tmp_path / "file_store.sqlite3"))
    monkeypatch.setattr(fms, "file_store", fs)
    return fs


def _make_agent_job(store: JobStore) -> tuple[str, str]:
    jid = jms.create_job(
        store=store, job_type_str="agent_batch", title="供料批",
        config={"entity_type_ids": ["PERSON", "ID_CARD"]},
        skip_item_review=False, priority=0,
    )["id"]
    item_id = store.add_item(jid, "file-0")
    store.update_item_status(item_id, JobItemStatus.AWAITING_REVIEW)
    return jid, item_id


def _register_skill_file(fs: FileStoreDB, tmp_path: Path, draft: dict) -> Path:
    src = tmp_path / "测试卷.pdf"
    src.write_bytes(b"%PDF-1.4 synthetic")
    info = {
        "file_id": "file-0",
        "filename": src.name,
        "original_filename": src.name,
        "file_path": str(src),
        "file_type": "pdf",
        "owner_id": "u1",
        AGENT_MD_DRAFT_KEY: draft,
    }
    fs.set("file-0", info)
    return src


@pytest.fixture()
def skill_env(tmp_path, monkeypatch):
    """agent_batch 任务 + skill 草稿 + run 目录 + OUTPUT_DIR 沙箱；返回常用句柄。"""
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    store = _store(tmp_path)
    fs = _fake_file_store(tmp_path, monkeypatch)
    jid, item_id = _make_agent_job(store)
    run_dir = _run_dir(tmp_path)
    _register_skill_file(fs, tmp_path, _skill_draft(run_dir))
    return {"store": store, "fs": fs, "job_id": jid, "item_id": item_id,
            "run_dir": run_dir, "output_dir": tmp_path / "outputs", "monkeypatch": monkeypatch}


def _pin_no_model_call(monkeypatch) -> None:
    """改判重跑零模型钉：agent 进程通道（scheduler.subprocess.run / AgentRuntime.submit）
    任何调用 = 测试红。commit 只许走库化 apply_ledger。"""
    import subprocess as _subprocess

    from app.services.agent_runtime.scheduler import AgentRuntime

    def _no_subprocess(*a, **k):  # pragma: no cover - 触发即红
        raise AssertionError("commit 改判重跑不得调用 agent 子进程（必须库化 apply_ledger）")

    def _no_submit(*a, **k):  # pragma: no cover - 触发即红
        raise AssertionError("commit 改判重跑不得经过 AgentRuntime.submit（零模型调用）")

    monkeypatch.setattr(_subprocess, "run", _no_subprocess)
    monkeypatch.setattr(AgentRuntime, "submit", _no_submit)


def _products(output_dir: Path, stem: str = "测试卷") -> dict[str, list[Path]]:
    return {
        "md": sorted(output_dir.glob(f"{stem}_脱敏MD_*.md")),
        "mapping": sorted(output_dir.glob(f"{stem}_映射表_*.json")),
        "retained": sorted(output_dir.glob(f"{stem}_保留清单_*.json")),
    }


# ---------------------------------------------------------------------------
# 1) 映射表 v2 派生（纯函数）
# ---------------------------------------------------------------------------

def test_mapping_v2_top_level_shape():
    from app.services.agent_runtime.skill_engine import mapping_v2

    v2 = mapping_v2(_ledger())
    assert set(v2) == {"engine", "spec_version", "items"}
    assert v2["engine"] == "skill"
    assert v2["spec_version"] == SPEC_VERSION
    assert [i["id"] for i in v2["items"]] == ["E001", "E002", "E003"]


def test_mapping_v2_item_shape_mask_pseudonym_keep():
    from app.services.agent_runtime.skill_engine import mapping_v2

    items = mapping_v2(_ledger())["items"]
    for item in items:
        assert set(item) == {
            "id", "original_text", "entity_type", "action",
            "replacement", "page", "note", "excluded",
        }
    by_id = {i["id"]: i for i in items}
    # mask：带 original_text（星号值可逆的前提），excluded=False
    assert by_id["E001"]["original_text"] == "330102198804125512"
    assert by_id["E001"]["entity_type"] == "身份证"
    assert by_id["E001"]["action"] == "mask"
    assert by_id["E001"]["replacement"] == "330102********5512"
    assert by_id["E001"]["page"] == 1
    assert by_id["E001"]["excluded"] is False
    # pseudonym：化名值同形
    assert by_id["E002"]["action"] == "pseudonym"
    assert by_id["E002"]["replacement"] == "张某1"
    assert by_id["E002"]["excluded"] is False
    # keep：excluded=True，replacement=null（账本契约）
    assert by_id["E003"]["action"] == "keep"
    assert by_id["E003"]["excluded"] is True
    assert by_id["E003"]["replacement"] is None
    assert by_id["E003"]["note"] == "机构按口径全保留"


def test_mapping_v2_copes_with_junk_ledger():
    from app.services.agent_runtime.skill_engine import mapping_v2

    assert mapping_v2({}) == {"engine": "skill", "spec_version": "", "items": []}
    v2 = mapping_v2({"spec_version": "9.9", "entries": ["junk", {"id": "E1", "action": "keep"}]})
    assert v2["spec_version"] == "9.9"
    assert [i["id"] for i in v2["items"]] == ["E1"]


# ---------------------------------------------------------------------------
# 2) commit 落盘产物：_映射表_*.json 用 v2 + 三产物契约
# ---------------------------------------------------------------------------

def test_commit_skill_item_mapping_json_is_v2(skill_env):
    asyncio.run(jms.commit_review(
        store=skill_env["store"], job_id=skill_env["job_id"], item_id=skill_env["item_id"],
        entities=[], bounding_boxes=[], payload={},
    ))
    products = _products(skill_env["output_dir"])
    assert len(products["mapping"]) == 1
    v2 = json.loads(products["mapping"][0].read_text(encoding="utf-8"))
    # Issue#402 起 commit 路径内嵌 provenance（逐出现 span 表 + 成品 sha256）
    assert set(v2) == {"engine", "spec_version", "items", "md_sha256"}
    assert v2["engine"] == "skill"
    assert v2["spec_version"] == SPEC_VERSION
    assert v2["md_sha256"]
    by_id = {i["id"]: i for i in v2["items"]}
    assert set(by_id) == {"E001", "E002", "E003"}
    assert by_id["E001"]["replacement"] == "330102********5512"
    assert by_id["E001"]["original_text"] == "330102198804125512"
    assert by_id["E003"]["excluded"] is True and by_id["E003"]["replacement"] is None
    base_keys = {
        "id", "original_text", "entity_type", "action",
        "replacement", "page", "note", "excluded",
    }
    for item in v2["items"]:
        if item["excluded"]:
            assert set(item) == base_keys  # keep 条目未替换，无 span
        else:
            assert set(item) == base_keys | {"occurrences"}
            assert item["occurrences"]
            for s, e in item["occurrences"]:
                assert isinstance(s, int) and isinstance(e, int) and s < e


def test_commit_skill_item_products_contract(skill_env):
    store, item_id = skill_env["store"], skill_env["item_id"]
    asyncio.run(jms.commit_review(
        store=store, job_id=skill_env["job_id"], item_id=item_id,
        entities=[], bounding_boxes=[], payload={},
    ))
    assert store.get_item(item_id)["status"] == "completed"
    info = skill_env["fs"].get("file-0")
    products = _products(skill_env["output_dir"])
    assert len(products["md"]) == 1 and len(products["retained"]) == 1
    # 脱敏 md = 库化 apply_ledger 确定性改文
    md = products["md"][0].read_text(encoding="utf-8")
    assert "330102********5512" in md and "330102198804125512" not in md
    assert "张某1" in md and "张三" not in md
    # keep 条目零接触
    assert md.count("中国工商银行北京分行") == 2
    # file_store 登记契约（导出/下载/孤儿清理只认 output_path + vl_md_meta）
    assert Path(info["output_path"]).is_file()
    meta = info["vl_md_meta"]
    assert Path(meta["mapping_path"]).is_file() and Path(meta["retained_path"]).is_file()
    assert meta["carrier"] == "mineru"
    retained = json.loads(products["retained"][0].read_text(encoding="utf-8"))
    assert retained["retained_fields"] == [
        {"text": "中国工商银行北京分行", "type": "机构", "page": 1},
    ]
    # run 目录留审计三件套（库化 apply_ledger 产物落在 run_dir）
    assert (skill_env["run_dir"] / "原文-脱敏.md").is_file()
    assert (skill_env["run_dir"] / "ledger.confirmed.json").is_file()


# ---------------------------------------------------------------------------
# 3) 审阅改判 = 修订账本 → 重跑 apply_ledger（秒级 · 零模型调用）
# ---------------------------------------------------------------------------

def test_commit_rerun_with_decisions_exclude_is_model_free(skill_env):
    """改判（exclude=保留原文）→ 确认后备账本重跑 apply_ledger；agent 通道零调用。"""
    _pin_no_model_call(skill_env["monkeypatch"])
    store, item_id = skill_env["store"], skill_env["item_id"]
    asyncio.run(jms.commit_review(
        store=store, job_id=skill_env["job_id"], item_id=item_id,
        entities=[], bounding_boxes=[],
        payload={"agent_md_decisions": [{"id": "E002", "action": "exclude"}]},
    ))
    products = _products(skill_env["output_dir"])
    md = products["md"][0].read_text(encoding="utf-8")
    assert "张三" in md and "张某1" not in md  # 改判保留生效
    assert "330102********5512" in md  # 未改判条目照常替换
    v2 = json.loads(products["mapping"][0].read_text(encoding="utf-8"))
    by_id = {i["id"]: i for i in v2["items"]}
    assert by_id["E002"]["action"] == "keep"
    assert by_id["E002"]["excluded"] is True and by_id["E002"]["replacement"] is None
    # 改判留痕：确认后备账本落 run 目录
    confirmed = json.loads(
        (skill_env["run_dir"] / "ledger.confirmed.json").read_text(encoding="utf-8"))
    conf_by_id = {e["id"]: e for e in confirmed["entries"]}
    assert conf_by_id["E002"]["action"] == "keep" and conf_by_id["E002"]["replacement"] is None
    assert conf_by_id["E001"]["action"] == "mask"  # 基准账本未被污染
    assert store.get_item(item_id)["status"] == "completed"


def test_commit_rerun_with_ledger_revisions(skill_env):
    """账本修订通道：改替换值 / 改判 keep→替换（指定 action+replacement）。"""
    _pin_no_model_call(skill_env["monkeypatch"])
    revisions = [
        {"id": "E001", "action": "mask", "replacement": "330102********0000",
         "note": "复核改判：尾段全星"},
        {"id": "E003", "action": "pseudonym", "replacement": "某银行1", "note": "复核改判：机构化名"},
    ]
    asyncio.run(jms.commit_review(
        store=skill_env["store"], job_id=skill_env["job_id"], item_id=skill_env["item_id"],
        entities=[], bounding_boxes=[],
        payload={"agent_md_ledger_revisions": revisions},
    ))
    products = _products(skill_env["output_dir"])
    md = products["md"][0].read_text(encoding="utf-8")
    assert "330102********0000" in md and "330102********5512" not in md
    assert "某银行1" in md and "中国工商银行北京分行" not in md
    v2 = json.loads(products["mapping"][0].read_text(encoding="utf-8"))
    by_id = {i["id"]: i for i in v2["items"]}
    assert by_id["E001"]["replacement"] == "330102********0000"
    assert by_id["E001"]["note"] == "复核改判：尾段全星"
    assert by_id["E003"]["action"] == "pseudonym"
    assert by_id["E003"]["excluded"] is False and by_id["E003"]["replacement"] == "某银行1"


def test_commit_invalid_revision_fails_explicit_and_produces_nothing(skill_env):
    """校验不过 = 显式失败不产出：零产物、item 留待复核、错误信息可读。"""
    store, item_id = skill_env["store"], skill_env["item_id"]
    from app.models.errors import ValidationError

    revisions = [{"id": "E001", "action": "mask", "replacement": "短"}]  # mask 不等长
    with pytest.raises(ValidationError) as exc:
        asyncio.run(jms.commit_review(
            store=store, job_id=skill_env["job_id"], item_id=item_id,
            entities=[], bounding_boxes=[],
            payload={"agent_md_ledger_revisions": revisions},
        ))
    assert "E001" in str(exc.value)
    products = _products(skill_env["output_dir"])
    assert not products["md"] and not products["mapping"] and not products["retained"]
    item = store.get_item(item_id)
    assert item["status"] == "awaiting_review"
    assert "E001" in (item.get("error_message") or "")
    # run 目录零半成品：apply_ledger 三件套不出（库化 fail-closed 契约）；
    # 确认后备账本（失败尝试的改判留痕）在，供失败卡对账
    assert not (skill_env["run_dir"] / "原文-脱敏.md").exists()
    assert not (skill_env["run_dir"] / "原文-映射表.md").exists()
    confirmed = json.loads(
        (skill_env["run_dir"] / "ledger.confirmed.json").read_text(encoding="utf-8"))
    assert {e["id"]: e for e in confirmed["entries"]}["E001"]["replacement"] == "短"


def test_commit_unknown_revision_id_fails_explicit(skill_env):
    from app.models.errors import ValidationError

    with pytest.raises(ValidationError) as exc:
        asyncio.run(jms.commit_review(
            store=skill_env["store"], job_id=skill_env["job_id"], item_id=skill_env["item_id"],
            entities=[], bounding_boxes=[],
            payload={"agent_md_ledger_revisions": [{"id": "E999", "action": "keep"}]},
        ))
    assert "E999" in str(exc.value)
    assert not _products(skill_env["output_dir"])["mapping"]


def test_commit_decision_on_base_keep_entry_fails_explicit(skill_env):
    """decisions 通道对基准账本 keep 条目无替换值可恢复 → 显式失败（改判请走账本修订）。"""
    from app.models.errors import ValidationError

    with pytest.raises(ValidationError):
        asyncio.run(jms.commit_review(
            store=skill_env["store"], job_id=skill_env["job_id"], item_id=skill_env["item_id"],
            entities=[], bounding_boxes=[],
            payload={"agent_md_decisions": [{"id": "E003", "action": "keep"}]},
        ))
    assert not _products(skill_env["output_dir"])["mapping"]


def test_commit_decision_custom_on_base_keep_entry_fails_explicit(skill_env):
    from app.models.errors import ValidationError

    with pytest.raises(ValidationError):
        asyncio.run(jms.commit_review(
            store=skill_env["store"], job_id=skill_env["job_id"], item_id=skill_env["item_id"],
            entities=[], bounding_boxes=[],
            payload={"agent_md_decisions": [
                {"id": "E003", "action": "custom", "replacement": "甲银行"}]},
        ))
    assert not _products(skill_env["output_dir"])["mapping"]


def test_commit_all_applies_decisions_and_revisions(skill_env):
    """一键确认同样走「确认后备账本重跑」，decisions 与 revisions 同通道生效。"""
    _pin_no_model_call(skill_env["monkeypatch"])
    store = skill_env["store"]
    store.save_item_review_draft(skill_env["item_id"], {
        "entities": [], "bounding_boxes": [],
        "agent_md_decisions": [{"id": "E002", "action": "exclude"}],
        "agent_md_ledger_revisions": [
            {"id": "E001", "action": "mask", "replacement": "330102********0000"}],
    })
    out = asyncio.run(jms.commit_all_reviews(store, skill_env["job_id"]))
    assert out["confirmed"] == 1 and out["failed"] == []
    products = _products(skill_env["output_dir"])
    md = products["md"][0].read_text(encoding="utf-8")
    assert "330102********0000" in md and "张三" in md
    v2 = json.loads(products["mapping"][0].read_text(encoding="utf-8"))
    by_id = {i["id"]: i for i in v2["items"]}
    assert by_id["E002"]["excluded"] is True
    assert by_id["E001"]["replacement"] == "330102********0000"


# ---------------------------------------------------------------------------
# 4) get_agent_md_mapping：5 键投影放行 action/page/note + run_summary 透出
# ---------------------------------------------------------------------------

def test_mapping_endpoint_passes_action_page_note_and_run_summary(skill_env):
    out = jms.get_agent_md_mapping(skill_env["store"], skill_env["job_id"], skill_env["item_id"])
    by_id = {m["id"]: m for m in out["items"]}
    # 「为什么没打」审阅可见性：keep 条目 note/action 可见
    assert by_id["E003"]["action"] == "keep"
    assert by_id["E003"]["excluded"] is True
    assert by_id["E003"]["note"] == "机构按口径全保留"
    assert by_id["E001"]["action"] == "mask" and by_id["E001"]["page"] == 1
    # 旧字段不破坏
    assert by_id["E001"]["original_text"] == "330102198804125512"
    assert by_id["E001"]["entity_type"] == "身份证"
    assert by_id["E001"]["replacement"] == "330102********5512"
    assert by_id["E001"]["excluded"] is False
    # run_summary 透出（各步耗时/自检轮次/条目数/spec_version）
    rs = out["run_summary"]
    assert rs["engine"] == "skill" and rs["spec_version"] == SPEC_VERSION
    assert rs["entries"] == 3 and rs["rounds"] == 1
    assert {"parse_ms", "agent_ms", "apply_ms", "total_ms"} <= set(rs)


def test_mapping_endpoint_applies_saved_decisions_and_revisions(skill_env):
    store, item_id = skill_env["store"], skill_env["item_id"]
    store.save_item_review_draft(item_id, {
        "entities": [], "bounding_boxes": [],
        "agent_md_decisions": [{"id": "E002", "action": "exclude"}],
        "agent_md_ledger_revisions": [
            {"id": "E001", "action": "mask", "replacement": "330102********0000",
             "note": "复核改判"}],
    })
    out = jms.get_agent_md_mapping(store, skill_env["job_id"], item_id)
    by_id = {m["id"]: m for m in out["items"]}
    assert by_id["E002"]["excluded"] is True and by_id["E002"]["action"] == "keep"
    assert by_id["E001"]["replacement"] == "330102********0000"
    assert by_id["E001"]["note"] == "复核改判"


def test_save_review_draft_stores_ledger_revisions(skill_env):
    store, item_id = skill_env["store"], skill_env["item_id"]
    revisions = [{"id": "E002", "action": "pseudonym", "replacement": "张某9"}]
    jms.save_review_draft(store, skill_env["job_id"], item_id, {
        "entities": [], "bounding_boxes": [],
        "agent_md_ledger_revisions": revisions,
    })
    saved = store.get_item_review_draft(item_id) or {}
    assert saved.get("agent_md_ledger_revisions") == revisions


# ---------------------------------------------------------------------------
# 5) 旧草稿兼容（local 引擎 5 键草稿 / 无 run_dir 的 skill 草稿）
# ---------------------------------------------------------------------------

def test_mapping_endpoint_local_draft_compat(tmp_path, monkeypatch):
    """local 引擎旧草稿（mapping 只有 5 键、无 ledger/run_summary）→ 旧字段原样，
    新键给缺省值（action=""/page=None/note=""），run_summary=None，不崩。"""
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    store = _store(tmp_path)
    fs = _fake_file_store(tmp_path, monkeypatch)
    jid, item_id = _make_agent_job(store)
    doc = tmp_path / "旧卷.txt"
    doc.write_text("张三的身份证号330102198804125512", encoding="utf-8")
    info = {
        "file_id": "file-0", "filename": doc.name, "original_filename": doc.name,
        "file_path": str(doc), "file_type": "txt", "owner_id": "u1",
        AGENT_MD_DRAFT_KEY: {
            "carrier": "text",
            "created_at": "2026-11-01T00:00:00",
            "structured_md": None,
            "segs": [{"text": "张三的身份证号330102198804125512", "page_idx": 0, "source": "text",
                      "img_path": ""}],
            "entities": [],
            "mapping": [{
                "id": "m0", "original_text": "张三", "entity_type": "人名",
                "replacement": "人名1", "excluded": False,
            }],
        },
    }
    fs.set("file-0", info)
    out = jms.get_agent_md_mapping(store, jid, item_id)
    assert out["run_summary"] is None
    m = out["items"][0]
    assert m["id"] == "m0" and m["original_text"] == "张三"
    assert m["entity_type"] == "人名" and m["replacement"] == "人名1"
    assert m["excluded"] is False
    assert m["action"] == "" and m["page"] is None and m["note"] == ""


def test_commit_skill_draft_without_run_dir_still_works(tmp_path, monkeypatch):
    """run_summary 缺 run_dir（异常/迁移草稿）→ 回落临时工作区，commit 仍成功出全产物。"""
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    _pin_no_model_call(monkeypatch)
    store = _store(tmp_path)
    fs = _fake_file_store(tmp_path, monkeypatch)
    jid, item_id = _make_agent_job(store)
    _register_skill_file(fs, tmp_path, _skill_draft(tmp_path, with_run_dir=False))
    asyncio.run(jms.commit_review(
        store=store, job_id=jid, item_id=item_id, entities=[], bounding_boxes=[], payload={},
    ))
    products = _products(tmp_path / "outputs")
    assert len(products["md"]) == 1 and len(products["mapping"]) == 1
    v2 = json.loads(products["mapping"][0].read_text(encoding="utf-8"))
    assert v2["engine"] == "skill"
    assert store.get_item(item_id)["status"] == "completed"


def test_commit_local_draft_still_renders_legacy_mapping_shape(tmp_path, monkeypatch):
    """local 引擎旧草稿 commit → 旧渲染路径不动：_映射表_*.json 仍是 {items:[5键]}，无 engine 键。"""
    from app.services.agent_md_batch import commit_agent_md_item

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    fs = _fake_file_store(tmp_path, monkeypatch)
    doc = tmp_path / "旧卷.txt"
    doc.write_text("张三在此", encoding="utf-8")
    info = {
        "file_id": "file-0", "filename": doc.name, "original_filename": doc.name,
        "file_path": str(doc), "file_type": "txt", "owner_id": "u1",
        AGENT_MD_DRAFT_KEY: {
            "carrier": "text",
            "created_at": "2026-11-01T00:00:00",
            "structured_md": None,
            "segs": [{"text": "张三在此", "page_idx": 0, "source": "text", "img_path": ""}],
            "entities": [{"id": "e0", "text": "张三", "type": "人名", "start": 0, "end": 2,
                          "page": 1}],
            "mapping": [{
                "id": "m0", "original_text": "张三", "entity_type": "人名",
                "replacement": "人名1", "excluded": False,
            }],
        },
    }
    fs.set("file-0", info)
    patch = commit_agent_md_item(fs.get("file-0"), [])
    mapping = json.loads(Path(patch["vl_md_meta"]["mapping_path"]).read_text(encoding="utf-8"))
    assert set(mapping) == {"items"}
    assert mapping["items"][0]["id"] == "m0"
    assert set(mapping["items"][0]) == {
        "id", "original_text", "entity_type", "replacement", "excluded"}


# ---------------------------------------------------------------------------
# 6) 审阅草稿 schema：ReviewDraftBody 收账本修订（API 层可进）
# ---------------------------------------------------------------------------

def test_review_draft_body_accepts_ledger_revisions():
    from app.models.job_schemas import ReviewCommitBody

    body = ReviewCommitBody(
        entities=[], bounding_boxes=[],
        agent_md_decisions=[{"id": "E002", "action": "exclude"}],
        agent_md_ledger_revisions=[{"id": "E001", "action": "mask",
                                    "replacement": "330102********0000"}],
    )
    payload = body.model_dump(mode="json")
    assert payload["agent_md_ledger_revisions"] == [
        {"id": "E001", "action": "mask", "replacement": "330102********0000"}]


def test_apply_review_to_ledger_is_pure_on_base_ledger():
    """改派生函数不得污染基准账本（重复 commit 从同一基准出发，幂等）。"""
    from app.services.agent_runtime.skill_engine import apply_review_to_ledger

    base = _ledger()
    confirmed = apply_review_to_ledger(base, [{"id": "E002", "action": "exclude"}])
    conf_by_id = {e["id"]: e for e in confirmed["entries"]}
    assert conf_by_id["E002"]["action"] == "keep"
    base_by_id = {e["id"]: e for e in base["entries"]}
    assert base_by_id["E002"]["action"] == "pseudonym"  # 基准未动
    again = apply_review_to_ledger(base, [{"id": "E002", "action": "exclude"}])
    assert {e["id"]: e for e in again["entries"]}["E002"]["action"] == "keep"


def test_apply_review_to_ledger_validates_revision_shape():
    from app.services.agent_runtime.skill_engine import apply_review_to_ledger

    with pytest.raises(ValueError):
        apply_review_to_ledger(_ledger(), [], [{"id": "E001", "action": "bogus"}])
    with pytest.raises(ValueError):
        apply_review_to_ledger(_ledger(), [], [{"id": "E001", "action": "mask"}])  # 缺 replacement
    with pytest.raises(ValueError):
        apply_review_to_ledger(_ledger(), [], [{"id": "E001", "action": "keep",
                                                "replacement": "不该有"}])
    with pytest.raises(ValueError):
        apply_review_to_ledger(_ledger(), [], [{"id": "E002", "action": "pseudonym",
                                                "replacement": "张三"}])  # 等于原文


def test_commit_meta_counts_ledger_revisions(skill_env):
    """Issue#375 验收条件 C：commit 审计摘要含 ledger_revisions 条数（与 decisions 同口径）。"""
    _pin_no_model_call(skill_env["monkeypatch"])
    revisions = [
        {"id": "E001", "action": "mask", "replacement": "330102********0000", "note": "复核改判"},
    ]
    asyncio.run(jms.commit_review(
        store=skill_env["store"], job_id=skill_env["job_id"], item_id=skill_env["item_id"],
        entities=[], bounding_boxes=[],
        payload={"agent_md_ledger_revisions": revisions},
    ))
    from app.services.file_management_service import file_store
    info = file_store.get("file-0")
    meta = info["agent_md_commit_meta"]
    assert meta["ledger_revisions"] == 1
    assert meta["decisions_count"] == 0
