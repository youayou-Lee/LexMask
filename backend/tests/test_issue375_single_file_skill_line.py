"""Issue#375 run 4 补接线：/agent-md 单文件供料线接 skill 引擎（验收 A1）。

覆盖（本 run 任务①）：
  * flag=skill（默认）→ 复用 ``run_skill_engine``（与批量线 ``_run_agent_md``
    同引擎同契约）：假 agent 全链 parse→账本→apply_ledger→草稿
    {structured_md, mapping(账本派生), ledger, run_summary, segs:[]}；
  * ``AGENT_MD_ENGINE=local`` → 回落旧 NER 链（原链结果形态不变、skill 路径
    一步不碰）；agent 未配置 → 显式失败不回落 local（fail-closed）；
  * 引擎标识数据源 = 该线真实引擎（``line_engine(task)``，不再是常量）；
  * 确认（confirm）skill 草稿走 ``commit_skill_ledger_item``（改判=账本重跑
    apply_ledger，映射表 v2 落盘，file_store 登记 vl_md_meta.engine="skill"），
    还原 round-trip / 一对多 ambiguous 响应（验收 C1 数据路径）；
  * 0 条目 skill 任务出稿仍需知情确认（0 实体闸对 skill 生效）。

全部合成 PII、无网络、无真实案卷、无固定 /tmp 路径（一律 ``tmp_path``）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services import agent_md_pipeline_service as pipeline_mod
from app.services.agent_md_pipeline_service import AgentMdPipelineService, line_engine
from app.services.agent_md_types import AgentMdTask, TaskState

client = TestClient(app)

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

MD_TEXT = "# 执行情况报告\n\n申请人张三，身份证号330102198804125512，于2023年5月1日转入。\n"


def _write_real_pdf(path: Path) -> Path:
    """fitz 生成单页迷你 PDF（页图渲染 fail-closed 需要真实可解析源卷）。"""
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "hello")
    doc.save(str(path))
    doc.close()
    return path


def _write_fake_agent(tmp_path: Path) -> Path:
    p = tmp_path / "fake_agent.py"
    p.write_text(FAKE_AGENT, encoding="utf-8")
    return p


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
            "pages": 1,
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


# ---------------------------------------------------------------------------
# flag=skill：单文件线全链（假 agent）
# ---------------------------------------------------------------------------


def _skill_env(monkeypatch, tmp_path: Path, *, engine: str = "skill") -> None:
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", engine)
    monkeypatch.setattr(settings, "AGENT_MD_ENGINE", engine, raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD", "", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_RUN_DIR", "", raising=False)


def _service(tmp_path: Path) -> AgentMdPipelineService:
    class _BoomMineru:
        async def submit(self, *a, **k):
            raise AssertionError("skill 分支不得触碰旧链 MinerU client")

        async def wait_result(self, *a, **k):  # pragma: no cover
            raise AssertionError("skill 分支不得触碰旧链 MinerU client")

    svc = AgentMdPipelineService(
        mineru_client=_BoomMineru(), ocr=None, ner=None,
        output_dir=str(tmp_path / "out"),
    )
    return svc


@pytest.fixture
def skill_service(monkeypatch, tmp_path):
    """flag=skill + 假解析 + 假 agent：单文件线 Stage1 全链。"""
    _skill_env(monkeypatch, tmp_path, engine="skill")
    from app.services.redact_skill import parse as parse_mod

    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse(tmp_path))
    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps([sys.executable, str(_write_fake_agent(tmp_path))]), raising=False,
    )
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    return _service(tmp_path)


def test_skill_branch_full_chain_fake_agent(monkeypatch, tmp_path, skill_service):
    """flag=skill：假 agent 全链 → 任务态带同批量线草稿契约（形态逐键钉住）。"""
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)

    task = skill_service.create_task_nowait(str(src), "卷.pdf")
    assert task.state == TaskState.MAPPING_READY
    assert task.engine == "skill"
    # 草稿契约：与批量线 run_skill_engine 产物同形
    assert task.segs == []
    assert task.entities == []
    assert isinstance(task.structured_md, str) and "张三" in task.structured_md
    # mapping = 账本派生
    assert [m.id for m in task.mapping] == ["E001", "E002"]
    by_id = {m.id: m for m in task.mapping}
    assert by_id["E001"].original_text == "张三"
    assert by_id["E001"].replacement == "张某1"
    assert by_id["E001"].excluded is False
    assert by_id["E001"].entity_type == "人名"
    # ledger 审计区 + run_summary
    assert task.ledger is not None
    assert task.ledger["entries"][0]["note"] == "主名"
    summary = task.run_summary
    assert summary["engine"] == "skill"
    assert summary["entries"] == 2
    assert summary["replacements"] == 2
    assert summary["pages"] >= 1
    # 页数透出（解析完成后已知真实页数）
    assert task.pages_total >= 1 and task.pages_done == task.pages_total


def test_skill_branch_mapping_carries_audit_fields(skill_service, tmp_path):
    """映射项带审计三件套（action/page/note）——「为什么没打」数据在位。"""
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    task = skill_service.create_task_nowait(str(src), "卷.pdf")
    by_id = {m.id: m for m in task.mapping}
    assert by_id["E001"].action == "pseudonym"
    assert by_id["E001"].note == "主名"
    assert by_id["E001"].page == 1
    assert by_id["E002"].action == "mask"


def test_local_flag_runs_old_ner_chain(monkeypatch, tmp_path):
    """flag=local：旧 NER 链照常出稿；skill 路径一步不碰；引擎标识=local。"""
    _skill_env(monkeypatch, tmp_path, engine="local")

    from app.models.schemas import Entity
    from app.services.agent_runtime import skill_engine as skill_engine_mod
    from app.services.mineru_parse_client import MineruResult

    # skill 路径哨兵：被触碰即红（local 分支字节级不动的行为面判据）
    monkeypatch.setattr(
        skill_engine_mod, "run_skill_engine",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("local 不得走 skill 路径")),
    )

    class _FakeMineru:
        async def submit(self, file_bytes, filename):
            return "job-1"

        async def wait_result(self, task_id, on_progress=None):
            if on_progress:
                on_progress(1, 1)
            return MineruResult(md=MD_TEXT, content_list_v2=[
                [{"type": "paragraph", "content": {"paragraph_content": [
                    {"type": "text", "content": MD_TEXT.strip()}]}},
                ]], images={})

    class _FakeNer:
        async def extract(self, text, entity_types):
            idx = text.find("张三")
            return [Entity(id="张三", text="张三", type="PERSON", start=idx, end=idx + 2)] if idx >= 0 else []

    svc = AgentMdPipelineService(
        mineru_client=_FakeMineru(),
        ocr=type("_O", (), {"extract_text_boxes": lambda self, b: []})(),
        ner=_FakeNer(),
        entity_types=[], output_dir=str(tmp_path / "out"),
    )
    src = tmp_path / "旧链卷.pdf"
    import fitz

    doc = fitz.open()
    doc.new_page()
    doc.save(str(src))
    doc.close()
    task = svc.create_task_nowait(str(src), "旧链卷.pdf")
    assert task.state == TaskState.MAPPING_READY
    assert task.engine == "local"
    assert task.ledger is None
    assert task.run_summary == {}
    replacements = [m.replacement for m in task.mapping]
    assert "张某" in replacements  # NER 主链（正则补层可另添数字类条目）
    assert task.segs  # 旧链有真实 segs


def test_skill_agent_unconfigured_fails_closed(monkeypatch, tmp_path):
    """skill 分支 + agent 未配置 → 任务显式 FAILED（机读码前缀），不回落 local。"""
    _skill_env(monkeypatch, tmp_path, engine="skill")
    from app.services.redact_skill import parse as parse_mod

    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse(tmp_path))
    svc = _service(tmp_path)
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    task = svc.create_task_nowait(str(src), "卷.pdf")
    assert task.state == TaskState.FAILED
    assert task.message.startswith("AGENT_NOT_CONFIGURED")
    assert not task.mapping


def test_skill_payload_roundtrip_persists_ledger_and_engine(skill_service, tmp_path):
    """重启恢复：payload 序列化/反序列化保真 ledger/run_summary/engine/mapping 审计字段。"""
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    task = skill_service.create_task_nowait(str(src), "卷.pdf")

    payload = AgentMdPipelineService._serialize_payload(task)
    row = {"payload_json": json.dumps(payload)}
    restored = skill_service._load_payload(row)
    assert restored is not None
    assert restored["ledger"] == task.ledger
    assert restored["run_summary"] == task.run_summary
    assert restored["engine"] == "skill"
    by_id = {m.id: m for m in restored["mapping"]}
    assert by_id["E001"].note == "主名" and by_id["E001"].action == "pseudonym"
    # 走 _restore_task 全链 → line_engine 以恢复出的任务为准仍报 skill
    store_row = {
        "task_id": task.task_id, "state": "mapping_ready", "stage": "",
        "pages_done": 1, "pages_total": 1, "message": "", "file_path": str(src),
        "filename": "卷.pdf", "owner_id": "local_user", "payload_json": json.dumps(payload),
    }
    task2 = skill_service._restore_task(store_row)
    assert task2 is not None and line_engine(task2) == "skill"


def test_line_engine_defaults_are_truthful():
    """引擎标识判据：skill 草稿形状优先；缺记任务（旧数据）→ local（历史事实）。"""
    legacy = AgentMdTask(task_id="t", state=TaskState.MAPPING_READY)  # engine 未记、无 ledger
    assert line_engine(legacy) == "local"
    skillish = AgentMdTask(task_id="t2", state=TaskState.MAPPING_READY, ledger={"entries": []})
    assert line_engine(skillish) == "skill"
    assert line_engine(AgentMdTask(task_id="t3", state=TaskState.PARSING, engine="skill")) == "skill"


# ---------------------------------------------------------------------------
# confirm：skill 草稿走账本重跑（同批量线契约）
# ---------------------------------------------------------------------------


def test_skill_confirm_writes_v2_artifacts_and_roundtrips(monkeypatch, tmp_path, skill_service):
    """confirm（skill 草稿）→ 改判=账本重跑 apply_ledger；映射表 v2 落盘 + 还原 round-trip。"""
    from app.services import file_management_service as fms
    from app.services.restore_entry import restore_file_record

    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    task = skill_service.create_task_nowait(str(src), "卷.pdf")

    done = skill_service.confirm_nowait(task.task_id, [{"id": "E001", "action": "exclude"}])
    assert done.state == TaskState.COMPLETED, f"{done.message} | {done.output_file_id}"

    record = fs[done.output_file_id]
    assert record["upload_source"] == "agent_md"
    assert record["vl_md_meta"]["engine"] == "skill"
    mapping_doc = json.loads(Path(record["vl_md_meta"]["mapping_path"]).read_text(encoding="utf-8"))
    assert mapping_doc["engine"] == "skill"
    assert mapping_doc["spec_version"] == "2.2"
    by_id = {i["id"]: i for i in mapping_doc["items"]}
    assert by_id["E001"]["excluded"] is True and by_id["E001"]["replacement"] is None
    assert by_id["E002"]["replacement"] == "330102********5512"
    retained = json.loads(Path(record["vl_md_meta"]["retained_path"]).read_text(encoding="utf-8"))
    assert [r["text"] for r in retained["retained_fields"]] == ["张三"]

    # 还原 round-trip：E001 保留（原文本就在）、E002 星号值回填 → 逐字节等于原文
    result = restore_file_record(record)
    assert result["engine"] == "skill"
    assert result["restored_md"] == MD_TEXT


def test_skill_confirm_default_replaces_all(monkeypatch, tmp_path, skill_service):
    """不带决策 = 全按基准账本替换（skill 语义：空 decisions 不再走占位符链）。"""
    from app.services import file_management_service as fms

    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    task = skill_service.create_task_nowait(str(src), "卷.pdf")
    done = skill_service.confirm_nowait(task.task_id, [])
    md = Path(fs[done.output_file_id]["output_path"]).read_text(encoding="utf-8")
    assert "张三" not in md and "张某1" in md
    assert "330102198804125512" not in md and "330102********5512" in md


def test_skill_confirm_ledger_violation_fails_closed(monkeypatch, tmp_path, skill_service):
    """改判撞账本契约（替换值=引文）→ 任务 FAILED，产物目录零字节。"""
    from app.services import file_management_service as fms

    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    task = skill_service.create_task_nowait(str(src), "卷.pdf")
    out_dir = tmp_path / "out"
    done = skill_service.confirm_nowait(
        task.task_id, [{"id": "E001", "action": "custom", "replacement": "张三"}])
    assert done.state == TaskState.FAILED, done.message
    assert done.message  # 人话/机读原因在场
    assert not list(out_dir.rglob("*脱敏MD*"))


def test_skill_confirm_one_to_many_restore_reports_ambiguous(monkeypatch, tmp_path):
    """同一化名复用（同实体多形态）→ restore 响应契约。

    行为演进：#392 起 safe 策略进 ambiguous（宁可不猜）；Issue#402 起 commit 映射表
    内嵌逐出现 provenance，还原走 span 按位回放 → **一对多精确还原**（全称位还原
    全称、简称位还原简称，逐字节=原文）。ambiguous 语义保留给无 provenance 的
    历史映射表（由 test_issue402_restore_provenance.py 的回退用例钉住）。
    """
    _skill_env(monkeypatch, tmp_path, engine="skill")
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    ambiguous_md = "# 报告\n\n周阿四与周四私系同一人。\n"
    ambiguous_ledger = {
        "ledger_version": "1.0", "spec_version": "2.2", "source_file": "卷.pdf",
        "entries": [
            {"id": "E001", "quote": "周阿四", "page": 1, "location": "正文",
             "type": "人名", "action": "pseudonym", "replacement": "周某4", "note": "写法一"},
            {"id": "E002", "quote": "周四私", "page": 1, "location": "正文",
             "type": "人名", "action": "pseudonym", "replacement": "周某4", "note": "写法二"},
        ],
    }

    def _parse(src, *, run_dir=None, **kwargs):
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "原文.md").write_text(ambiguous_md, encoding="utf-8")
        (run_dir / "middle.json").write_text("{}", encoding="utf-8")
        return {"source_file": "卷.pdf", "md_chars": len(ambiguous_md),
                "md_nonws_chars": len(ambiguous_md), "run_dir": str(run_dir),
                "md_path": str(run_dir / "原文.md"), "middle_path": str(run_dir / "middle.json")}

    agent = tmp_path / "pair_agent.py"
    agent.write_text(
        "import json, os, shutil\n"
        "ap = os.environ.get('AGENT_ALIGNED_MD_PATH') or ''\n"
        "if ap:\n"
        "    shutil.copyfile(os.environ['AGENT_MD_PATH'], ap)\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as f1:\n"
        f"    json.dump({json.dumps(ambiguous_ledger, ensure_ascii=False)}, f1, ensure_ascii=False)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(parse_mod, "parse_file", _parse)
    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD", json.dumps([sys.executable, str(agent)]), raising=False)
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)

    svc = _service(tmp_path)
    src = tmp_path / "卷.pdf"
    _write_real_pdf(src)
    task = svc.create_task_nowait(str(src), "卷.pdf")
    done = svc.confirm_nowait(task.task_id, [])
    assert done.state == TaskState.COMPLETED, done.message

    from app.services.restore_entry import restore_file_record

    result = restore_file_record(fs[done.output_file_id])
    # Issue#402 span 按位回放：一对多精确还原（两个写法各自归位，逐字节=原文）
    assert result["restored_count"] == 2
    assert result["spans_used"] == 2
    assert result["fallback_reason"] is None
    assert result["ambiguous"] == []
    assert result["restored_md"] == ambiguous_md


# ---------------------------------------------------------------------------
# API 层：引擎标识数据源 + 0 条目 skill 任务知情确认闸
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _api_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "outputs"))


class _FakePipeline:
    def __init__(self, task: AgentMdTask):
        self.t = task

    def get_task(self, task_id):
        return self.t if task_id == "tk-1" else None

    async def confirm(self, task_id, decisions):
        return self.t


def _owned(monkeypatch, task: AgentMdTask) -> None:
    monkeypatch.setattr(pipeline_mod, "get_agent_md_pipeline", lambda: _FakePipeline(task))


def test_status_engine_reports_line_real_engine(monkeypatch):
    """status.engine = 该线真实引擎（任务记为准），不再是硬编码常量。"""
    task = AgentMdTask(task_id="tk-1", state=TaskState.MAPPING_READY,
                       filename="a.pdf", file_path="x", owner_id="anonymous", engine="skill")
    _owned(monkeypatch, task)
    assert client.get("/api/v1/agent-md/tk-1/status").json()["engine"] == "skill"

    task.engine = "local"
    assert client.get("/api/v1/agent-md/tk-1/status").json()["engine"] == "local"

    # 旧任务（engine 未记、无 ledger）→ 历史事实 local
    task.engine = ""
    assert client.get("/api/v1/agent-md/tk-1/status").json()["engine"] == "local"


def test_zero_entries_skill_task_requires_ack(monkeypatch):
    """skill 任务 0 条目：不勾知情 → 409（0 实体闸对 skill 生效，不因类型清单为空而豁免）。"""
    task = AgentMdTask(task_id="tk-1", state=TaskState.MAPPING_READY,
                       filename="a.pdf", file_path="x", owner_id="anonymous",
                       engine="skill", ledger={"entries": []})
    _owned(monkeypatch, task)
    r = client.post("/api/v1/agent-md/tk-1/confirm", json={"decisions": []})
    assert r.status_code == 409
    assert r.json()["error_code"] == "ZERO_ENTITIES_NOT_ACKNOWLEDGED"
    # 勾选知情 → 放行到管线（fake 管线返回原任务，不再断言产物）
    task.state = TaskState.MAPPING_READY
    r2 = client.post(
        "/api/v1/agent-md/tk-1/confirm",
        json={"decisions": [], "acknowledge_zero_entities": True},
    )
    assert r2.status_code != 409
