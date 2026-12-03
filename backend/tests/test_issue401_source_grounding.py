"""Issue#401：供料线「原件对齐」——页图渲染（D6 fail-closed）/ describe 图块条目 /
图块覆盖闸（spec 2.2）/ 对齐底稿守恒闸 / review_pack 原件锚。

对应 #401 修订版验收方案 v2 的单测面（①1 输入面 fail-closed / ①2 图块保真 /
①3 版式分块守恒 / ①9 契约负例）。全部合成值、无网络、无真实案卷、tmp_path。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.core.config import settings
from app.main import app  # noqa: F401
from app.services.agent_md_pipeline_service import AgentMdPipelineService
from app.services.agent_md_types import TaskState
from app.services.redact_skill.ledger import (
    LEDGER_VERSION,
    apply_ledger,
    validate_ledger,
)

PLACEHOLDER = "![Image block](doc:2c8de42/tier:flash/page:6/block:7)"

# OCR 原文（含页眉残形拼正文首行的糊串形态 + 一个图块占位符）
OCR_MD = (
    "<!-- page 1 of 1 -->\n\n"
    "港市中级人民法院2026年7月8日收讫印刷残串\n\n"
    "执行异议书\n\n"
    "申请人张三。\n\n"
    f"{PLACEHOLDER}\n\n"
    "附件：（2021）某民初某号《民事调解书》\n"
)
# 对齐底稿：糊串拆出、内容不变（页标记守恒）
ALIGNED_MD = (
    "<!-- page 1 of 1 -->\n\n"
    "港市中级人民法院\n\n"
    "2026年7月8日收讫印刷残串\n\n"
    "执行异议书\n\n"
    "申请人张三。\n\n"
    f"{PLACEHOLDER}\n\n"
    "附件：（2021）某民初某号《民事调解书》\n"
)


def _write_real_pdf(path: Path) -> Path:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "hello")
    doc.save(str(path))
    doc.close()
    return path


# ---------------------------------------------------------------------------
# 1) render_page_images：PDF 渲染 / 源卷缺失 fail-closed / 非 PDF 显式降级
# ---------------------------------------------------------------------------

def test_render_page_images_pdf(tmp_path):
    from app.services.redact_skill.parse import render_page_images

    src = _write_real_pdf(tmp_path / "卷.pdf")
    out = render_page_images(src, tmp_path)
    assert out["rendered"] is True and out["reason"] is None
    assert len(out["page_images"]) == 1
    assert Path(out["page_images"][0]).is_file()


def test_render_page_images_missing_source_fails_closed(tmp_path):
    """D6：源卷缺失 = 显式失败，禁静默回落纯 OCR。"""
    from app.services.redact_skill.parse import ParseError, render_page_images

    with pytest.raises(ParseError, match="源卷缺失"):
        render_page_images(tmp_path / "不存在.pdf", tmp_path)


def test_render_page_images_non_pdf_skips_disclosed(tmp_path):
    """非 PDF：显式降级（rendered=False + reason），不抛错（#196 格式契约不倒退）。"""
    from app.services.redact_skill.parse import render_page_images

    src = tmp_path / "卷.docx"
    src.write_bytes(b"PK fake docx")
    out = render_page_images(src, tmp_path)
    assert out["rendered"] is False and out["reason"] == "non_pdf"
    assert out["page_images"] == []


# ---------------------------------------------------------------------------
# 2) describe 条目校验：形状 / 撞引文（说明含原文 = 拒）
# ---------------------------------------------------------------------------

def _ledger(spec="2.2", entries=None):
    return {
        "ledger_version": LEDGER_VERSION,
        "spec_version": spec,
        "source_file": "卷.pdf",
        "entries": entries if entries is not None else [
            {"id": "E001", "quote": "张三", "page": 1, "location": "正文",
             "type": "人名", "action": "pseudonym", "replacement": "张某1", "note": "主名"},
            {"id": "E002", "quote": PLACEHOLDER, "page": 1, "location": "落款图块",
             "type": "[类型1]", "action": "describe",
             "replacement": "签名图块一处：申请人署名「张某1」，日期 2026 年 7 月 8 日",
             "note": "页图 p001.png：手写签名+日期，签名以化名书写"},
        ],
    }


def test_describe_valid_passes_validation():
    errors, _w, _c = validate_ledger(_ledger(), ALIGNED_MD)
    assert errors == []


def test_describe_quote_not_placeholder_rejected():
    bad = _ledger(entries=[
        {"id": "E001", "quote": "张三", "page": 1, "location": "正文",
         "type": "人名", "action": "pseudonym", "replacement": "张某1", "note": "主名"},
        {"id": "E002", "quote": "执行异议书", "page": 1, "location": "标题",
         "type": "[类型1]", "action": "describe", "replacement": "标题图块说明",
         "note": "这不是图块占位符"},
    ])
    errors, _w, _c = validate_ledger(bad, ALIGNED_MD)
    assert any("describe" in e and "图块占位符" in e for e in errors)


def test_describe_text_containing_original_rejected():
    """D3 fail-closed：说明文本含账本原文（撞引文）→ 拒。"""
    bad = _ledger(entries=[
        {"id": "E001", "quote": "张三", "page": 1, "location": "正文",
         "type": "人名", "action": "pseudonym", "replacement": "张某1", "note": "主名"},
        {"id": "E002", "quote": PLACEHOLDER, "page": 1, "location": "落款图块",
         "type": "[类型1]", "action": "describe",
         "replacement": "签名图块一处：申请人署名「张三」",  # 含原文 张三
         "note": "说明含原文"},
    ])
    errors, _w, _c = validate_ledger(bad, ALIGNED_MD)
    assert any("包含另一条引文" in e for e in errors)


# ---------------------------------------------------------------------------
# 3) 图块覆盖闸（spec 2.2 起生效；2.1 历史账本零回归）
# ---------------------------------------------------------------------------

def test_placeholder_coverage_required_at_spec_2_2():
    no_describe = [e for e in _ledger()["entries"] if e["action"] != "describe"]
    errors, _w, _c = validate_ledger(_ledger(entries=no_describe), ALIGNED_MD)
    assert any("图块占位符未被账本覆盖" in e for e in errors)


def test_placeholder_coverage_satisfied_with_describe():
    errors, _w, _c = validate_ledger(_ledger(), ALIGNED_MD)
    assert not any("图块占位符未被账本覆盖" in e for e in errors)


def test_placeholder_coverage_not_enforced_at_spec_2_1():
    """历史账本（spec 2.1，无 describe）改判重跑零回归。"""
    no_describe = [e for e in _ledger(spec="2.1")["entries"] if e["action"] != "describe"]
    errors, _w, _c = validate_ledger(_ledger(spec="2.1", entries=no_describe), ALIGNED_MD)
    assert not any("图块占位符未被账本覆盖" in e for e in errors)


# ---------------------------------------------------------------------------
# 4) apply 于对齐底稿：describe 替换 + provenance 含 describe span
# ---------------------------------------------------------------------------

def test_apply_on_aligned_writes_describe_span(tmp_path):
    work = tmp_path / "run"
    work.mkdir()
    (work / "原文-aligned.md").write_text(ALIGNED_MD, encoding="utf-8")
    (work / "ledger.json").write_text(json.dumps(_ledger(), ensure_ascii=False), encoding="utf-8")
    report = apply_ledger(work / "原文-aligned.md", work / "ledger.json", work)
    assert report["provenance"] is not None
    assert "E002" in report["provenance"]["items"]  # describe 条目有 span（还原可逆）
    redacted = (work / "原文-aligned-脱敏.md").read_text(encoding="utf-8")
    assert PLACEHOLDER not in redacted  # 占位符被原位文字说明替换（零死链）
    assert "签名图块一处" in redacted

    # 还原闭环（#402 spans 消费）：说明 → 占位符，逐字节=对齐底稿
    from app.services.agent_runtime.skill_engine import mapping_v2
    from app.services.restore_service import _load_mapping, restore

    doc = mapping_v2(json.loads((work / "ledger.json").read_text(encoding="utf-8")),
                     provenance=report["provenance"])
    mapping, _meta = _load_mapping(doc)
    result = restore(redacted, mapping)
    assert result.fallback_reason is None
    assert result.restored_text == ALIGNED_MD
    assert result.spans_used == 2  # 张三 + 图块


# ---------------------------------------------------------------------------
# 5) 单文件线全链：aligned 守恒闸（缺页 → ALIGNED_PAGES_MISMATCH；合法 → completed）
# ---------------------------------------------------------------------------

class _FakeFileStore(dict):
    def get(self, key):
        return dict.__getitem__(self, key) if dict.__contains__(self, key) else None

    def set(self, key, value):
        dict.__setitem__(self, key, value)


def _skill_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_MD_ENGINE", "skill")
    monkeypatch.setattr(settings, "AGENT_MD_ENGINE", "skill", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD", "", raising=False)
    monkeypatch.setattr(settings, "AGENT_MD_RUN_DIR", "", raising=False)


def _service(tmp_path: Path) -> AgentMdPipelineService:
    class _BoomMineru:
        async def submit(self, *a, **k):
            raise AssertionError("skill 分支不得触碰旧链 MinerU client")

        async def wait_result(self, *a, **k):  # pragma: no cover
            raise AssertionError("skill 分支不得触碰旧链 MinerU client")

    return AgentMdPipelineService(
        mineru_client=_BoomMineru(), ocr=None, ner=None,
        output_dir=str(tmp_path / "out"),
    )


def _fake_parse_with(md_text: str):
    def _parse(src, *, run_dir=None, **kwargs):
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "原文.md").write_text(md_text, encoding="utf-8")
        (run_dir / "middle.json").write_text("{}", encoding="utf-8")
        return {"source_file": "卷.pdf", "md_chars": len(md_text),
                "md_nonws_chars": len(md_text), "run_dir": str(run_dir),
                "md_path": str(run_dir / "原文.md"), "middle_path": str(run_dir / "middle.json")}
    return _parse


def _agent_script(tmp_path: Path, aligned_text: str, ledger: dict) -> Path:
    agent = tmp_path / "aligned_agent.py"
    agent.write_text(
        "import json, os\n"
        f"open(os.environ['AGENT_ALIGNED_MD_PATH'], 'w', encoding='utf-8').write({aligned_text!r})\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as fh:\n"
        f"    json.dump({json.dumps(ledger, ensure_ascii=False)}, fh, ensure_ascii=False)\n",
        encoding="utf-8",
    )
    return agent


def test_aligned_pages_mismatch_fails_closed(monkeypatch, tmp_path):
    """D6 守恒闸：对齐底稿页标记与原文不一致 → 显式失败。"""
    _skill_env(monkeypatch, tmp_path)
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    bad_aligned = ALIGNED_MD.replace("<!-- page 1 of 1 -->", "")  # 丢页标记
    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse_with(OCR_MD))
    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps([sys.executable, str(_agent_script(tmp_path, bad_aligned, _ledger()))]),
        raising=False,
    )
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)

    svc = _service(tmp_path)
    src = _write_real_pdf(tmp_path / "卷.pdf")
    task = svc.create_task_nowait(str(src), "卷.pdf")
    done = svc.confirm_nowait(task.task_id, [])
    assert done.state == TaskState.FAILED, done.message


def test_aligned_valid_full_chain(monkeypatch, tmp_path):
    """合法对齐底稿：全链完成，产物含 describe 说明，还原逐字节=对齐底稿。"""
    _skill_env(monkeypatch, tmp_path)
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse_with(OCR_MD))
    monkeypatch.setattr(
        settings, "AGENT_MD_AGENT_CMD",
        json.dumps([sys.executable, str(_agent_script(tmp_path, ALIGNED_MD, _ledger()))]),
        raising=False,
    )
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)

    svc = _service(tmp_path)
    src = _write_real_pdf(tmp_path / "卷.pdf")
    task = svc.create_task_nowait(str(src), "卷.pdf")
    done = svc.confirm_nowait(task.task_id, [])
    assert done.state == TaskState.COMPLETED, done.message

    record = fs[done.output_file_id]
    # ① 图块保真：成品零死链占位符、原位说明在位
    product = Path(record["output_path"]).read_text(encoding="utf-8")
    assert PLACEHOLDER not in product
    assert "签名图块一处" in product
    # ② 版式守恒：页标记仍在（守恒闸通过）；已知混串（页眉+日期+印章残串拼接形态）
    # 不得再以单行出现于产物——分块拆出（AC3 钉死混串页断言；真实卷以哈希留证同款）
    assert "<!-- page 1 of 1 -->" in product
    assert "港市中级人民法院2026年7月8日收讫印刷残串" not in product
    # ③ 映射表 v2：describe 条目在位（带 occurrences）
    mapping_doc = json.loads(Path(record["vl_md_meta"]["mapping_path"]).read_text(encoding="utf-8"))
    by_id = {it["id"]: it for it in mapping_doc["items"]}
    assert by_id["E002"]["action"] == "describe" and by_id["E002"]["occurrences"]

    # ④ 还原闭环：还原 = 对齐底稿逐字节一致
    from app.services.restore_entry import restore_file_record

    out = restore_file_record(record)
    assert out["fallback_reason"] is None
    assert out["restored_md"] == ALIGNED_MD


# ---------------------------------------------------------------------------
# 6) review_pack 原件锚
# ---------------------------------------------------------------------------

def test_review_pack_source_anchor(tmp_path):
    from app.services.redact_skill.review_pack import build_review_pack

    work = tmp_path / "run"
    work.mkdir()
    src = _write_real_pdf(tmp_path / "卷.pdf")
    (work / "原文.md").write_text(OCR_MD, encoding="utf-8")
    (work / "原文-aligned.md").write_text(ALIGNED_MD, encoding="utf-8")
    (work / "ledger.json").write_text(json.dumps(_ledger(), ensure_ascii=False), encoding="utf-8")
    apply_ledger(work / "原文-aligned.md", work / "ledger.json", work)
    # aligned 产物存在时 glob 应选中它（aligned 优先于 OCR 产物名）

    meta = build_review_pack(src, work)
    assert meta["source_anchor"] == "original"
    assert meta["product_page_source"] == "aligned"
    assert meta["product_page_available"] is True
    assert meta["missing_pages"] == []  # 唯一页有产物文本
    page_dir = work / "review" / "p001"
    assert (page_dir / "raw.png").is_file()
    assert "签名图块一处" in (page_dir / "product_page.txt").read_text(encoding="utf-8")

    # 负向正例：产物页文本被清空 → missing_pages 命中该页（「原件有而产物无」机读面）
    broken = work / "run2"
    broken.mkdir()
    # 构造「原件页有文本、产物页全空」：产物页标记仍在但内容置空
    product_only_markers = "<!-- page 1 of 1 -->\n\n"
    (broken / "原文.md").write_text(OCR_MD, encoding="utf-8")
    (broken / "middle.json").write_text(
        json.dumps([{"page_idx": 0, "text": "申请人张三。"}], ensure_ascii=False), encoding="utf-8")
    (broken / "ledger.json").write_text(json.dumps(_ledger(), ensure_ascii=False), encoding="utf-8")
    # 直接造一个产物 md（只有页标记无正文，绕 apply——review_pack 只 glob -脱敏.md）
    (broken / "原文-aligned-脱敏.md").write_text(product_only_markers, encoding="utf-8")
    meta2 = build_review_pack(src, broken)
    assert meta2["missing_pages"] == [1]
    assert meta2["source_anchor"] == "original"


# ---------------------------------------------------------------------------
# 7) scheduler env 注入
# ---------------------------------------------------------------------------

def test_agent_env_injects_alignment_paths():
    from app.services.agent_runtime.scheduler import _agent_env

    env = _agent_env({
        "ledger_path": "run/ledger.json", "md_path": "run/原文.md", "run_dir": "run",
        "page_images_dir": "run/page_images", "aligned_md_path": "run/原文-aligned.md",
    })
    assert env["AGENT_PAGE_IMAGES_DIR"] == "run/page_images"
    assert env["AGENT_ALIGNED_MD_PATH"] == "run/原文-aligned.md"


# ---------------------------------------------------------------------------
# 8) 门⑥增量 I-A：新增 fail-closed 闸负例（删闸必红）+ page_render 事件接线钉
# ---------------------------------------------------------------------------

def test_validate_event_accepts_page_render_stage_with_code():
    """C1 接线钉：stage 白名单收 page_render、stage_done 收 code——缺一即零红回退。"""
    from app.services.agent_runtime.events import validate_event

    assert validate_event("stage_done", {"stage": "page_render", "ms": 5}) is None
    assert validate_event("stage_done", {"stage": "page_render", "ms": 0,
                                         "code": "PAGE_RENDER_SKIPPED_NON_PDF"}) is None




def _run_failed_code(task):
    """失败任务 → run_failed 机读码（confirm 拒绝会覆盖 task.message，事件流才是权威源）。"""
    from app.services.agent_runtime.events import RunEventStore
    from app.services.agent_runtime.skill_engine import event_task_id

    rows = RunEventStore(root=Path(str(settings.DATA_DIR)) / "agent_runs").read(
        event_task_id(task.task_id, task.task_id))
    for e in reversed(rows):
        if e.get("event") == "run_failed":
            return e.get("code")
    return None


def test_aligned_missing_fails_closed(monkeypatch, tmp_path):
    """I3 闸负例：PDF 卷假 agent 不写对齐底稿 → ALIGNED_MISSING 显式失败。"""
    _skill_env(monkeypatch, tmp_path)
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse_with(OCR_MD))
    # 假 agent 只写账本（spec 2.2），不写 aligned
    ledger_only = tmp_path / "ledger_only_agent.py"
    ledger_only.write_text(
        "import json, os\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as fh:\n"
        f"    json.dump({json.dumps(_ledger(), ensure_ascii=False)}, fh, ensure_ascii=False)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD",
                        json.dumps([sys.executable, str(ledger_only)]), raising=False)
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)
    svc = _service(tmp_path)
    src = _write_real_pdf(tmp_path / "卷.pdf")
    task = svc.create_task_nowait(str(src), "卷.pdf")
    done = svc.confirm_nowait(task.task_id, [])
    assert done.state == TaskState.FAILED
    assert _run_failed_code(task) == "ALIGNED_MISSING"


def test_aligned_requires_spec_2_2_fails_closed(monkeypatch, tmp_path):
    """I1 闸负例：aligned 在位而账本 spec<2.2 → ALIGNED_REQUIRES_SPEC_2_2（逃闸封死）。"""
    _skill_env(monkeypatch, tmp_path)
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    old_ledger = _ledger(spec="2.1")
    agent = tmp_path / "old_spec_agent.py"
    agent.write_text(
        "import json, os, shutil\n"
        "shutil.copyfile(os.environ['AGENT_MD_PATH'], os.environ['AGENT_ALIGNED_MD_PATH'])\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as fh:\n"
        f"    json.dump({json.dumps(old_ledger, ensure_ascii=False)}, fh, ensure_ascii=False)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse_with(OCR_MD))
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD",
                        json.dumps([sys.executable, str(agent)]), raising=False)
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)
    svc = _service(tmp_path)
    src = _write_real_pdf(tmp_path / "卷.pdf")
    task = svc.create_task_nowait(str(src), "卷.pdf")
    done = svc.confirm_nowait(task.task_id, [])
    assert done.state == TaskState.FAILED
    assert _run_failed_code(task) == "ALIGNED_REQUIRES_SPEC_2_2"


def test_aligned_empty_fails_closed(monkeypatch, tmp_path):
    """I4 负例：aligned 空文件 → ALIGNED_EMPTY 显式失败。"""
    _skill_env(monkeypatch, tmp_path)
    from app.services import file_management_service as fms
    from app.services.redact_skill import parse as parse_mod

    empty_agent = tmp_path / "empty_aligned_agent.py"
    empty_agent.write_text(
        "import json, os\n"
        "open(os.environ['AGENT_ALIGNED_MD_PATH'], 'w').close()\n"
        "with open(os.environ['AGENT_LEDGER_PATH'], 'w', encoding='utf-8') as fh:\n"
        f"    json.dump({json.dumps(_ledger(), ensure_ascii=False)}, fh, ensure_ascii=False)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(parse_mod, "parse_file", _fake_parse_with(OCR_MD))
    monkeypatch.setattr(settings, "AGENT_MD_AGENT_CMD",
                        json.dumps([sys.executable, str(empty_agent)]), raising=False)
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    fs = _FakeFileStore()
    monkeypatch.setattr(fms, "file_store", fs)
    svc = _service(tmp_path)
    src = _write_real_pdf(tmp_path / "卷.pdf")
    task = svc.create_task_nowait(str(src), "卷.pdf")
    done = svc.confirm_nowait(task.task_id, [])
    assert done.state == TaskState.FAILED
    assert _run_failed_code(task) == "ALIGNED_EMPTY"
