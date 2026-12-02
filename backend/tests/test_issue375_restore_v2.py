"""Issue#375 子任务 4：restore v2 全可逆 + 修 fail-open + 产品内一键还原 + engine 数据位。

对应 Issue 正文 §3 与「实施拆解建议」第 4 条：
  * ``restore_service._load_mapping``：映射表 v2 严格 schema 校验——坏 JSON / 缺
    engine / 缺 items / 条目缺 original_text 一律 **显式报错**（MappingError），
    修 run-1 遗留的「坏 JSON 静默空映射 = fail-open」。
  * restore 吃 v2：replacement 精确查表 → original_text，mask（星号值）与化名
    两桶全可逆，输出 = 原文 md（与 apply_ledger round-trip 逐字节一致）。
  * 产品内一键还原（双入口之一）：任务结果页直取 file_store 成品记录
    （output_path + vl_md_meta.mapping_path），免上传；上传式 /vlmd/restore 保留。
  * engine 数据位：v2 的 engine 字段随还原响应透出（前端按引擎给不同承诺，文案
    在前端子任务落）；local/旧格式回落宽松路径 engine="local"，兼容不破坏。

全部合成 PII、无网络、无真实案卷、无固定 /tmp 路径（一律 ``tmp_path``）。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services import file_management_service as fms
from app.services import job_management_service as jms
from app.services.agent_md_batch import AGENT_MD_DRAFT_KEY
from app.services.file_store_db import FileStoreDB
from app.services.job_models import JobItemStatus
from app.services.job_store import JobStore
from app.services.redact_skill.ledger import LEDGER_VERSION, apply_ledger

client = TestClient(app)

# ---------------------------------------------------------------------------
# 夹具：合成卷（与 tests/test_issue375_mapping_v2_review.py 同源形状，全合成值）
# ---------------------------------------------------------------------------

SPEC_VERSION = "2.1"

MD_TEXT = (
    "# 执行情况报告\n\n"
    "申请人张三，身份证号330102198804125512，住址杭州市西湖区文三路1号。\n"
    "\n"
    "第二页：张三名下账户6222020200112345678已冻结。\n"
)

ENTRIES = [
    {"id": "E001", "quote": "330102198804125512", "page": 1, "location": "第1页正文",
     "type": "身份证", "action": "mask", "replacement": "330102********5512", "note": "出生日期中段"},
    {"id": "E002", "quote": "张三", "page": 1, "location": "第1页/第2页各一处",
     "type": "人名", "action": "pseudonym", "replacement": "张某1", "note": "主名"},
    {"id": "E003", "quote": "6222020200112345678", "page": 2, "location": "第2页正文",
     "type": "账号", "action": "mask", "replacement": "622202*********5678", "note": "账号中段"},
    {"id": "E004", "quote": "杭州市西湖区文三路1号", "page": 1, "location": "第1页正文",
     "type": "住址", "action": "keep", "replacement": None, "note": "住址按口径保留"},
]


def _ledger() -> dict:
    return {
        "ledger_version": LEDGER_VERSION,
        "spec_version": SPEC_VERSION,
        "source_file": "测试卷.pdf",
        "entries": json.loads(json.dumps(ENTRIES, ensure_ascii=False)),
    }


def _mapping_v2(ledger: dict | None = None) -> dict:
    from app.services.agent_runtime.skill_engine import mapping_v2

    return mapping_v2(ledger or _ledger())


def _redact(tmp_path: Path, ledger: dict | None = None, md_text: str | None = None) -> str:
    """走真 apply_ledger 出脱敏 md 文本（还原侧的输入与产品/离线同源）。tmp_path 必参。"""
    work = tmp_path / "redact"
    work.mkdir(parents=True, exist_ok=True)
    md = work / "原文.md"
    md.write_text(md_text or MD_TEXT, encoding="utf-8")
    led = work / "ledger.json"
    led.write_text(json.dumps(ledger or _ledger(), ensure_ascii=False), encoding="utf-8")
    apply_ledger(md, led, work)
    return (work / "原文-脱敏.md").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))


# ---------------------------------------------------------------------------
# 1) _load_mapping：v2 严格 schema 校验（fail-open 修复的主体）
# ---------------------------------------------------------------------------


def test_load_mapping_bad_json_is_explicit():
    from app.services.restore_service import MappingError, _load_mapping

    with pytest.raises(MappingError) as exc:
        _load_mapping('{"engine": "skill", "items": [')
    assert "JSON" in str(exc.value)


def test_load_mapping_non_object_is_explicit():
    from app.services.restore_service import MappingError, _load_mapping

    for text in ("[]", '"abc"', "42"):
        with pytest.raises(MappingError):
            _load_mapping(text)


def test_load_mapping_missing_engine_is_explicit():
    from app.services.restore_service import MappingError, _load_mapping

    v2 = _mapping_v2()
    del v2["engine"]
    with pytest.raises(MappingError) as exc:
        _load_mapping(v2)
    assert "engine" in str(exc.value)


def test_load_mapping_missing_items_is_explicit():
    from app.services.restore_service import MappingError, _load_mapping

    with pytest.raises(MappingError) as exc:
        _load_mapping({"engine": "skill", "spec_version": SPEC_VERSION})
    assert "items" in str(exc.value)


def test_load_mapping_items_not_list_is_explicit():
    from app.services.restore_service import MappingError, _load_mapping

    with pytest.raises(MappingError):
        _load_mapping({"engine": "skill", "items": {"E001": {}}})


def test_load_mapping_item_missing_original_text_is_explicit():
    """run-1 fail-open 的核心场景：条目缺 original_text 必须显式报错，不许静默跳过。"""
    from app.services.restore_service import MappingError, _load_mapping

    v2 = _mapping_v2()
    del v2["items"][0]["original_text"]
    with pytest.raises(MappingError) as exc:
        _load_mapping(v2)
    assert "E001" in str(exc.value)
    assert "original_text" in str(exc.value)


def test_load_mapping_live_item_missing_replacement_is_explicit():
    from app.services.restore_service import MappingError, _load_mapping

    v2 = _mapping_v2()
    v2["items"][1]["replacement"] = ""
    with pytest.raises(MappingError) as exc:
        _load_mapping(v2)
    assert "E002" in str(exc.value)


def test_load_mapping_keep_item_without_replacement_is_legal():
    """keep 条目 replacement=null 是 v2 契约（账本契约），不是 schema 违例。"""
    from app.services.restore_service import _load_mapping

    mapping, meta = _load_mapping(_mapping_v2())
    assert all(
        rep not in mapping.entries for rep in (None, "")
    ), "keep 条目不得生成还原条目"
    assert "622202*********5678" in mapping.entries  # mask 条目在
    assert meta["engine"] == "skill"
    assert meta["spec_version"] == SPEC_VERSION


def test_load_mapping_valid_v2_entries_direction():
    """方向钉死：entries[replacement] → original_text（还原方向）。"""
    from app.services.restore_service import _load_mapping

    mapping, meta = _load_mapping(_mapping_v2())
    assert mapping.entries["330102********5512"].texts == ["330102198804125512"]
    assert mapping.entries["张某1"].texts == ["张三"]
    assert mapping.parse_warnings == []


def test_load_mapping_duplicate_replacement_merges_candidates():
    """两条不同原文撞同一替换值：合并候选（一对多），绝不覆盖丢原文（静默不可逆）。"""
    from app.services.restore_service import _load_mapping

    v2 = _mapping_v2()
    v2["items"].append({
        "id": "E005", "original_text": "330102199901015533", "entity_type": "身份证",
        "action": "mask", "replacement": "330102********5512", "page": 3,
        "note": "另一人撞同星值", "excluded": False,
    })
    mapping, _meta = _load_mapping(v2)
    assert sorted(mapping.entries["330102********5512"].texts) == [
        "330102198804125512", "330102199901015533",
    ]


def test_load_mapping_accepts_json_text():
    from app.services.restore_service import _load_mapping

    mapping, meta = _load_mapping(json.dumps(_mapping_v2(), ensure_ascii=False))
    assert meta["engine"] == "skill"
    assert "张某1" in mapping.entries


def test_load_mapping_error_messages_carry_no_original_values():
    """错误信息点名条目 id/字段，不带原文值（错误路径也会进日志/响应）。"""
    from app.services.restore_service import MappingError, _load_mapping

    v2 = _mapping_v2()
    del v2["items"][0]["original_text"]
    with pytest.raises(MappingError) as exc:
        _load_mapping(v2)
    msg = str(exc.value)
    assert "330102198804125512" not in msg


# ---------------------------------------------------------------------------
# 2) restore 吃 v2：mask/化名两桶全可逆（round-trip）
# ---------------------------------------------------------------------------


def test_restore_v2_round_trip_mask_and_pseudonym(tmp_path):
    """apply_ledger 脱敏 → v2 映射 → restore：逐字节回到原文 md（两桶全可逆）。"""
    from app.services.restore_service import _load_mapping, restore

    redacted = _redact(tmp_path)
    assert "330102********5512" in redacted and "张某1" in redacted

    mapping, meta = _load_mapping(_mapping_v2())
    result = restore(redacted, mapping)
    assert result.restored_text == MD_TEXT  # 输出 = 原文 md（逐字节）
    assert result.unknown == []
    assert result.ambiguous == []
    assert result.restored_count == 4  # 身份证×1 + 张三×2 + 账号×1
    assert meta["engine"] == "skill"


def test_restore_v2_mask_only_bucket_reversible(tmp_path):
    from app.services.restore_service import _load_mapping, restore

    redacted = _redact(tmp_path)
    mapping, _ = _load_mapping(_mapping_v2())
    assert "6222020200112345678" in restore(redacted, mapping).restored_text
    assert "622202*********5678" not in restore(redacted, mapping).restored_text


def test_restore_v2_collision_reports_ambiguous_not_silent():
    """撞替换值：safe 档不猜（保留+候选清单），first 档显式取首条——均不静默损坏。"""
    from app.services.restore_service import Mapping, MappingEntry, restore

    entries = {
        "330102********5512": MappingEntry(texts=["330102198804125512", "330102199901015533"]),
    }
    r = restore("证件号330102********5512已核验。", Mapping(entries=entries))
    assert "330102********5512" in r.restored_text  # 未猜，原文样保留
    assert r.ambiguous and sorted(r.ambiguous[0]["candidates"]) == [
        "330102198804125512", "330102199901015533",
    ]
    r_first = restore("证件号330102********5512已核验。", Mapping(entries=entries), policy="first")
    assert "330102198804125512" in r_first.restored_text
    assert r_first.used_first == ["330102********5512"]


# ---------------------------------------------------------------------------
# 3) 上传式还原 API：v2 严格 + engine 数据位（旧格式兼容不破坏）
# ---------------------------------------------------------------------------


def test_upload_api_v2_mapping_restores_and_exposes_engine(tmp_path):
    v2 = json.dumps(_mapping_v2(), ensure_ascii=False)
    resp = client.post("/api/v1/vlmd/restore", json={
        "text": _redact(tmp_path),
        "mapping": json.loads(v2),
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["engine"] == "skill"
    assert body["restored_text"] == MD_TEXT


def test_upload_api_v2_bad_schema_is_422_not_silent(tmp_path):
    """上传式入口同样 fail-closed：v2 条目缺 original_text → 422 人话错误。"""
    v2 = _mapping_v2()
    del v2["items"][0]["original_text"]
    resp = client.post("/api/v1/vlmd/restore", json={
        "text": _redact(tmp_path), "mapping": v2,
    })
    assert resp.status_code == 422
    assert "original_text" in json.dumps(resp.json(), ensure_ascii=False)


def test_upload_api_legacy_mapping_unchanged_engine_null():
    """旧格式（无 engine 键）走宽松路径，既有语义与响应形状不变（engine=None）。"""
    legacy = {
        "[PERSON_1]": {"type": "PERSON", "texts": ["张三"]},
        "某公司1": {"texts": ["某科技有限公司"]},
    }
    resp = client.post("/api/v1/vlmd/restore", json={
        "text": "[PERSON_1]任职于某公司1。", "mapping": legacy,
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["restored_text"] == "张三任职于某科技有限公司。"
    assert body["engine"] is None


def test_restore_v2_native_star_text_false_restore_is_known_behavior(tmp_path):
    """冷评审探针 C（披露性钉子）：脱敏文档中**原生印刷**的同形态星号串会被字面
    还原一起改写——仅凭脱敏 md + 映射表这一点信息论上不可区分（forward 计数不在
    还原契约输入里）。行为在此显式钉住：这是已披露的已知误还原面，消费方必须
    依赖 mask_restored_count 信号提示人工核对，而非默认「逐字节=原文」。"""
    from app.services.restore_service import _load_mapping, restore

    redacted = _redact(tmp_path)
    assert redacted.count("330102********5512") == 1  # 替换产物 1 处
    redacted_native = redacted + "\n附注：原卷此处本就印有打码串330102********5512。\n"
    mapping, _meta = _load_mapping(_mapping_v2())
    result = restore(redacted_native, mapping)
    # 原生串同样被还原（已知行为，非 bug 修复目标——无法从还原侧输入区分）
    assert result.restored_text.count("330102198804125512") == 2
    assert result.restored_count == 5  # 4 处真替换 + 1 处原生同形态


# ---------------------------------------------------------------------------
# 4) 产品内一键还原：file_store 成品记录直取（免上传）
# ---------------------------------------------------------------------------


def _write_products(
    tmp_path: Path, *, engine_meta: str | None = "skill", md_text: str | None = None
) -> dict:
    """在 OUTPUT_DIR 造一份 skill 成品（脱敏 md + v2 映射表），返回 file_store 记录。"""
    out_dir = Path(settings.OUTPUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    redacted = _redact(tmp_path, md_text=md_text)
    md_path = out_dir / "测试卷_脱敏MD_20261201_0000_ab12.md"
    map_path = out_dir / "测试卷_映射表_20261201_0000_ab12.json"
    md_path.write_text(redacted, encoding="utf-8")
    map_path.write_text(json.dumps(_mapping_v2(), ensure_ascii=False, indent=2), encoding="utf-8")
    meta: dict = {"mapping_path": str(map_path), "retained_path": str(map_path)}
    if engine_meta:
        meta["engine"] = engine_meta
    return {
        "file_id": "out-1",
        "filename": md_path.name,
        "original_filename": md_path.name,
        "output_path": str(md_path),
        "vl_md_meta": meta,
    }


def test_restore_file_record_skill_full_reversibility(tmp_path):
    from app.services.restore_entry import restore_file_record

    record = _write_products(tmp_path)
    fms.file_store["out-1"] = record
    out = restore_file_record(fms.file_store.get("out-1"))
    assert out["engine"] == "skill"
    assert out["spec_version"] == SPEC_VERSION
    assert out["restored_md"] == MD_TEXT
    assert out["restored_count"] == 4
    assert out["unknown"] == [] and out["ambiguous"] == []


def test_restore_file_record_local_legacy_mapping(tmp_path):
    """local 引擎成品（无 engine 键的 items 映射）→ 宽松路径，engine="local"。"""
    out_dir = Path(settings.OUTPUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "旧卷_脱敏MD_20261201_0000_cd34.md"
    map_path = out_dir / "旧卷_映射表_20261201_0000_cd34.json"
    md_path.write_text("人名1任职于某公司1。", encoding="utf-8")
    map_path.write_text(json.dumps({
        "items": [
            {"id": "m0", "original_text": "张三", "entity_type": "人名",
             "replacement": "人名1", "excluded": False},
            {"id": "m1", "original_text": "某科技有限公司", "entity_type": "机构",
             "replacement": "某公司1", "excluded": False},
        ]
    }, ensure_ascii=False), encoding="utf-8")
    from app.services.restore_entry import restore_file_record

    out = restore_file_record({
        "file_id": "out-2",
        "output_path": str(md_path),
        "vl_md_meta": {"mapping_path": str(map_path)},
    })
    assert out["engine"] == "local"
    assert out["restored_md"] == "张三任职于某科技有限公司。"


def test_restore_file_record_skill_record_but_mapping_missing_engine(tmp_path):
    """skill 登记（vl_md_meta.engine="skill"）× 映射表缺 engine = 产物损坏 → 显式报错。"""
    from app.services.restore_entry import restore_file_record
    from app.services.restore_service import MappingError

    record = _write_products(tmp_path)
    map_path = Path(record["vl_md_meta"]["mapping_path"])
    v2 = json.loads(map_path.read_text(encoding="utf-8"))
    del v2["engine"]
    map_path.write_text(json.dumps(v2, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(MappingError) as exc:
        restore_file_record(record)
    assert "engine" in str(exc.value)


def test_restore_file_record_corrupt_mapping_json_is_explicit(tmp_path):
    from app.services.restore_entry import restore_file_record
    from app.services.restore_service import MappingError

    record = _write_products(tmp_path)
    Path(record["vl_md_meta"]["mapping_path"]).write_text("{oops", encoding="utf-8")
    with pytest.raises(MappingError):
        restore_file_record(record)


def test_restore_file_record_missing_artifacts_is_explicit(tmp_path):
    from app.services.restore_entry import RestoreArtifactMissing, restore_file_record

    with pytest.raises(RestoreArtifactMissing):
        restore_file_record({"file_id": "out-9", "vl_md_meta": {}})
    record = _write_products(tmp_path)
    Path(record["vl_md_meta"]["mapping_path"]).unlink()
    with pytest.raises(RestoreArtifactMissing):
        restore_file_record(record)


def test_restore_file_record_discloses_mask_literal_restorations(tmp_path):
    """冷评审探针 C（披露面）：原生印刷的同形态星号串被一并还原时，响应必须带
    mask_restored_count 信号供前端警示/人工核对（不可静默承诺逐字节=原文）。
    卷里两个星号 mask 值（身份证 2 处含原生 1 处 + 账号 1 处）全部字面还原 → 3。"""
    from app.services.restore_entry import restore_file_record

    native_star = "\n附注：原卷此处本就印有打码串330102********5512。\n"
    record = _write_products(tmp_path, md_text=MD_TEXT + native_star)
    out = restore_file_record(record)
    assert out["restored_md"].count("330102198804125512") == 2  # 1 真替换 + 1 原生同形态
    assert out["mask_restored_count"] == 3  # 身份证 2 处 + 账号 1 处（星号值全按字面还原）


# ---- agent-md 任务端点（单文件结果页还原入口）----


@pytest.fixture()
def completed_task(monkeypatch):
    """COMPLETED 管线任务 + file_store 成品记录（skill 形状）。"""
    from app.services import agent_md_pipeline_service as pipeline_mod
    from app.services.agent_md_types import AgentMdTask, TaskState

    record = _write_products(Path(settings.OUTPUT_DIR).parent)
    fms.file_store["out-1"] = record
    task = AgentMdTask(
        task_id="tk-r", state=TaskState.COMPLETED, pages_total=2, pages_done=2,
        filename="测试卷.pdf", file_path="x", owner_id="anonymous",
        output_file_id="out-1",
    )

    class _FP:
        def get_task(self, tid):
            return task if tid == "tk-r" else None

    monkeypatch.setattr(pipeline_mod, "get_agent_md_pipeline", lambda: _FP())
    return task, record


def test_agent_md_task_restore_endpoint(completed_task):
    task, record = completed_task
    resp = client.get("/api/v1/agent-md/tk-r/restore")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["engine"] == "skill"
    assert body["restored_md"] == MD_TEXT
    assert body["restored_count"] == 4


def test_agent_md_task_restore_not_completed_is_409(completed_task):
    from app.services.agent_md_types import TaskState

    task, _record = completed_task
    task.state = TaskState.MAPPING_READY
    assert client.get("/api/v1/agent-md/tk-r/restore").status_code == 409


def test_agent_md_task_restore_owner_isolation(completed_task):
    task, _record = completed_task
    task.owner_id = "someone-else"
    assert client.get("/api/v1/agent-md/tk-r/restore").status_code == 404


def test_agent_md_task_restore_bad_mapping_is_422(completed_task):
    """坏映射表 → 422 人话错误（不是 500，更不是静默空还原）。§4 错误表行 5。"""
    _task, record = completed_task
    Path(record["vl_md_meta"]["mapping_path"]).write_text("{oops", encoding="utf-8")
    bad = client.get("/api/v1/agent-md/tk-r/restore")
    assert bad.status_code == 422
    assert "JSON" in json.dumps(bad.json(), ensure_ascii=False)


def test_agent_md_task_restore_missing_artifacts_is_404(completed_task):
    _task, record = completed_task
    Path(record["vl_md_meta"]["mapping_path"]).unlink()
    assert client.get("/api/v1/agent-md/tk-r/restore").status_code == 404


def test_restore_is_audited(completed_task, monkeypatch):
    """还原把原文带回用户面（§3 安全面）——必须落审计（不含任何原文字段）。"""
    calls: list[dict] = []
    import app.api.agent_md as agent_md_api

    monkeypatch.setattr(
        agent_md_api, "audit_log",
        lambda action, rtype, rid, **kw: calls.append(
            {"action": action, "rtype": rtype, "rid": rid, **kw}),
    )
    assert client.get("/api/v1/agent-md/tk-r/restore").status_code == 200
    assert len(calls) == 1
    assert calls[0]["action"] == "restore"
    assert calls[0]["rid"] == "tk-r"
    flat = json.dumps(calls[0], ensure_ascii=False)
    assert "330102198804125512" not in flat and "张三" not in flat


def test_agent_md_task_restore_requires_auth(monkeypatch):
    from app.services import agent_md_pipeline_service as pipeline_mod
    from app.services.agent_md_types import AgentMdTask, TaskState

    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    task = AgentMdTask(
        task_id="tk-auth", state=TaskState.COMPLETED, pages_total=1, pages_done=1,
        filename="a.pdf", file_path="x", owner_id="anonymous", output_file_id="out-1",
    )

    class _FP:
        def get_task(self, task_id):
            return task if task_id == "tk-auth" else None

    monkeypatch.setattr(pipeline_mod, "get_agent_md_pipeline", lambda: _FP())
    resp = client.get("/api/v1/agent-md/tk-auth/restore")
    assert resp.status_code in (401, 403), resp.status_code


# ---- jobs 供料 item 端点（agent_batch 结果页；全链 commit → restore round-trip）----

def _store(tmp_path: Path) -> JobStore:
    return JobStore(str(tmp_path / "jobs.sqlite3"))


def _fake_file_store(tmp_path: Path, monkeypatch) -> FileStoreDB:
    fs = FileStoreDB(str(tmp_path / "file_store.sqlite3"))
    monkeypatch.setattr(fms, "file_store", fs)
    return fs


def test_job_item_restore_round_trip_after_commit(tmp_path, monkeypatch):
    """供料 item：commit（真 apply_ledger 渲染）→ 一键还原端点 → 原文 md 回来。"""
    fs = _fake_file_store(tmp_path, monkeypatch)
    store = _store(tmp_path)
    jid = jms.create_job(
        store=store, job_type_str="agent_batch", title="供料批",
        config={"entity_type_ids": ["PERSON", "ID_CARD"]},
        skip_item_review=False, priority=0,
    )["id"]
    item_id = store.add_item(jid, "file-0")
    store.update_item_status(item_id, JobItemStatus.AWAITING_REVIEW)
    src = tmp_path / "测试卷.pdf"
    src.write_bytes(b"%PDF-1.4 synthetic")
    from app.services.agent_runtime.skill_engine import ledger_to_mapping

    run_dir = tmp_path / "agent_runs" / "job-r" / "item-r"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "原文.md").write_text(MD_TEXT, encoding="utf-8")
    (run_dir / "ledger.json").write_text(
        json.dumps(_ledger(), ensure_ascii=False, indent=2), encoding="utf-8")
    fs.set("file-0", {
        "file_id": "file-0", "filename": src.name, "original_filename": src.name,
        "file_path": str(src), "file_type": "pdf", "owner_id": "u1",
        AGENT_MD_DRAFT_KEY: {
            "carrier": "mineru",
            "created_at": "2026-12-01T00:00:00+00:00",
            "structured_md": MD_TEXT,
            "segs": [], "entities": [],
            "mapping": ledger_to_mapping(_ledger()),
            "ledger": _ledger(),
            "run_summary": {
                "engine": "skill", "spec_version": SPEC_VERSION, "task_id": "abc",
                "event_key": "job-r-item-r", "run_dir": str(run_dir), "pages": 2,
                "entries": 4, "replacements": 4, "keep_entries": 1, "rounds": 1,
                "parse_ms": 1, "agent_ms": 1, "apply_ms": 1, "total_ms": 4,
                "warnings": [], "outputs": {},
            },
        },
    })
    # 出稿（确认默认判定）
    asyncio.run(jms.commit_review(
        store=store, job_id=jid, item_id=item_id,
        entities=[], bounding_boxes=[], payload={},
    ))
    # 一键还原：owner 校验走 job 归属（owner_id="u1"）；store 走依赖覆盖（API 用单例）
    from app.services.job_store import get_job_store

    monkeypatch.setattr(jms, "assert_job_owner", lambda job, owner: None)
    app.dependency_overrides[get_job_store] = lambda: store
    try:
        resp = client.get(f"/api/v1/jobs/{jid}/items/{item_id}/restore")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["engine"] == "skill"
        assert body["restored_md"] == MD_TEXT  # commit 产物 → 还原 = 原文（全可逆）
        assert body["restored_count"] == 4

        # 未出稿 item → 409 显式
        jid2 = jms.create_job(
            store=store, job_type_str="agent_batch", title="供料批2",
            config={"entity_type_ids": ["PERSON"]}, skip_item_review=False, priority=0,
        )["id"]
        item2 = store.add_item(jid2, "file-1")
        fs.set("file-1", {"file_id": "file-1", "file_path": str(src), "owner_id": "u1"})
        store.update_item_status(item2, JobItemStatus.AWAITING_REVIEW)
        assert client.get(f"/api/v1/jobs/{jid2}/items/{item2}/restore").status_code == 409
        # 不存在的 job/item → 404
        assert client.get("/api/v1/jobs/nope/items/x/restore").status_code == 404
    finally:
        app.dependency_overrides.pop(get_job_store, None)


def _job_env(tmp_path: Path, monkeypatch, *, job_owner: str):
    """供料 job/item/file_store 最小环境（真实 assert_job_owner 路径用）。"""
    fs = _fake_file_store(tmp_path, monkeypatch)
    store = _store(tmp_path)
    jid = jms.create_job(
        store=store, job_type_str="agent_batch", title="供料批",
        config={"entity_type_ids": ["PERSON", "ID_CARD"]},
        skip_item_review=False, priority=0, owner_id=job_owner,
    )["id"]
    item_id = store.add_item(jid, "file-0")
    store.update_item_status(item_id, JobItemStatus.AWAITING_REVIEW)
    store.update_item_status(item_id, JobItemStatus.COMPLETED)
    return fs, store, jid, item_id


def test_job_item_restore_missing_artifacts_is_404(tmp_path, monkeypatch):
    """冷评审阻断 1 钉子：jobs 端点**产物缺失**必须 404（与 agent-md 端点一致；
    「未出稿 409 / 产物缺失 404 / 映射表损坏 422」双端点同契约）。"""
    from app.services.job_store import get_job_store

    fs, store, jid, item_id = _job_env(tmp_path, monkeypatch, job_owner="anonymous")
    record = _write_products(tmp_path)
    Path(record["vl_md_meta"]["mapping_path"]).unlink()  # 产物文件缺失
    fs.set("file-0", dict(record, file_id="file-0", owner_id="anonymous"))
    app.dependency_overrides[get_job_store] = lambda: store
    try:
        resp = client.get(f"/api/v1/jobs/{jid}/items/{item_id}/restore")
        assert resp.status_code == 404, resp.text
        assert "缺失" in json.dumps(resp.json(), ensure_ascii=False)
    finally:
        app.dependency_overrides.pop(get_job_store, None)


def test_job_item_restore_owner_isolation_real_path(tmp_path, monkeypatch):
    """M5 补钉：jobs 端点 owner 隔离走**真实** assert_job_owner 路径（不 patch）——
    非 owner 的 job → 404；owner 一致（AUTH 关闭 = anonymous）→ 200。"""
    from app.services.job_store import get_job_store

    fs, store, jid, item_id = _job_env(tmp_path, monkeypatch, job_owner="someone-else")
    record = _write_products(tmp_path)
    fs.set("file-0", dict(record, file_id="file-0", owner_id="someone-else"))
    app.dependency_overrides[get_job_store] = lambda: store
    try:
        assert client.get(f"/api/v1/jobs/{jid}/items/{item_id}/restore").status_code == 404
        # 正面对照：owner=anonymous（AUTH 关闭的请求身份）→ 真路径 200。
        # 顺序注意：item 迁移经过 AWAITING_REVIEW 会触发既有「清旧产物信号」语义
        # （clear_file_output 签掉 output_path），故**先迁移完再登记成品记录**——
        # 与真实时序一致（产物在 commit 时才落 file_store）。
        jid2 = jms.create_job(
            store=store, job_type_str="agent_batch", title="供料批2",
            config={"entity_type_ids": ["PERSON"]}, skip_item_review=False, priority=0,
            owner_id="anonymous",
        )["id"]
        item2 = store.add_item(jid2, "file-2")
        store.update_item_status(item2, JobItemStatus.AWAITING_REVIEW)
        store.update_item_status(item2, JobItemStatus.COMPLETED)
        fs.set("file-2", dict(record, file_id="file-2", owner_id="anonymous"))
        resp = client.get(f"/api/v1/jobs/{jid2}/items/{item2}/restore")
        assert resp.status_code == 200, resp.text
        assert resp.json()["engine"] == "skill"
    finally:
        app.dependency_overrides.pop(get_job_store, None)


def test_ingest_same_replacement_merges_to_ambiguous():
    """Issue#392：同替换词多条目（同实体多形态）→ 合并 texts，safe 进 ambiguous。"""
    from app.services.restore_service import normalize_mapping, restore

    raw = {"items": [
        {"id": "E012", "original_text": "周志平", "entity_type": "人名",
         "replacement": "周某4", "excluded": False},
        {"id": "E013", "original_text": "周磊平", "entity_type": "人名",
         "replacement": "周某4", "excluded": False},
    ]}
    mapping = normalize_mapping(raw)
    assert mapping.entries["周某4"].texts == ["周志平", "周磊平"]

    result = restore("见周某4与周某4。", mapping, policy="safe")
    assert result.restored_count == 0
    assert "周某4" in result.unknown or any(
        a.get("key") == "周某4" for a in result.ambiguous
    ), "一对多必须进 ambiguous（原位保留），不得 unknown/误还原"
    # 原文中 周某4 保留原位（宁可不猜）
    assert "周某4" in result.restored_text
