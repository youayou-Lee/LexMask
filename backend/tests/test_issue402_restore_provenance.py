"""Issue#402：逐出现 provenance 位置回放——一对多精确还原 + 失配整卷回退。

验收方案（#402 修订版 v2）对应的单测面：
  * apply 侧：compute_provenance 对账门（模拟 == 产物才出 provenance）、apply 报告
    内嵌、同 quote 多条目声明共享 span；
  * 映射表 v2：items[].occurrences + 顶层 md_sha256 内嵌（keep 条目除外）；
  * _load_mapping：provenance 声明/完整性/形状/无重叠四道裁决（残缺 → 整表回退，
    绝不部分回放）；
  * restore：span 回放优先路径（一对多精确还原、sha 失配但 span 全命中仍回放）、
    span 篡改/provenance 残缺 → 整卷回退值级 safe + fallback_reason 机读披露；
  * 双 CLI（restore_md.py / redact_skill.restore.py）与一键还原（restore_entry）
    同一契约。

全部合成 PII、无网络、无真实案卷、无固定 /tmp 路径（一律 ``tmp_path``）。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.config import settings
from app.main import app  # noqa: F401  (restore_file_record 走 file_store，不需 client 但保持同构)
from app.services.redact_skill.ledger import (
    LEDGER_VERSION,
    apply_ledger,
    compute_provenance,
)

SPEC_VERSION = "2.1"

# 一对多构造：全称与两条不同写法（全称/简称）共用同一化名值——正是复现卷 101 处
# 机构化名零还原的形态（同替换值不同原文）。
MD_TEXT = (
    "# 执行异议书\n\n"
    "异议人：甲乙丙丁戊运输有限责任公司，统一社会信用代码91990000MA0000000X。\n"
    "\n"
    "下文简称甲戊公司。\n"
    "\n"
    "甲戊公司与甲乙丙丁戊运输有限责任公司均提出异议。\n"
)

ENTRIES = [
    {"id": "E001", "quote": "甲乙丙丁戊运输有限责任公司", "page": 1,
     "location": "第1页正文两处", "type": "机构", "action": "pseudonym",
     "replacement": "某运输公司1", "note": "全称，与简称同值（同相化名）"},
    {"id": "E002", "quote": "甲戊公司", "page": 1,
     "location": "第1页两处", "type": "机构", "action": "pseudonym",
     "replacement": "某运输公司1", "note": "简称，=E001 同一机构（同相化名）"},
    {"id": "E003", "quote": "91990000MA0000000X", "page": 1,
     "location": "第1页正文", "type": "统一社会信用代码", "action": "mask",
     "replacement": "919900********000X", "note": "等长星号遮蔽"},
]


def _ledger() -> dict:
    return {
        "ledger_version": LEDGER_VERSION,
        "spec_version": SPEC_VERSION,
        "source_file": "测试卷.pdf",
        "entries": json.loads(json.dumps(ENTRIES, ensure_ascii=False)),
    }


def _run_apply(tmp_path: Path, ledger: dict | None = None, md_text: str | None = None):
    """真 apply_ledger → (原文文本, 脱敏文本, 报告)。"""
    work = tmp_path / "redact"
    work.mkdir(parents=True, exist_ok=True)
    md = work / "原文.md"
    md.write_text(md_text or MD_TEXT, encoding="utf-8")
    led = work / "ledger.json"
    led.write_text(json.dumps(ledger or _ledger(), ensure_ascii=False), encoding="utf-8")
    report = apply_ledger(md, led, work)
    original = (md).read_text(encoding="utf-8")
    redacted = (work / "原文-脱敏.md").read_text(encoding="utf-8")
    return original, redacted, report


def _mapping_v2_doc(ledger: dict, report: dict) -> dict:
    """与 commit_skill_ledger_item 同一生产链：confirmed 账本 + apply 报告 → 映射表 v2。"""
    from app.services.agent_runtime.skill_engine import mapping_v2

    return mapping_v2(ledger, provenance=report.get("provenance"))


def _load(raw_doc: dict):
    from app.services.restore_service import _load_mapping

    return _load_mapping(raw_doc)


def _restore(text: str, raw_doc: dict, policy: str = "safe"):
    from app.services.restore_service import _load_mapping, restore

    mapping, _meta = _load_mapping(raw_doc)
    return restore(text, mapping, policy=policy)


# ---------------------------------------------------------------------------
# 1) apply 侧：compute_provenance 对账门 + 报告内嵌
# ---------------------------------------------------------------------------

def test_apply_report_has_provenance_and_sha(tmp_path):
    _original, redacted, report = _run_apply(tmp_path)
    prov = report["provenance"]
    assert prov is not None
    assert prov["md_sha256"] == hashlib.sha256(redacted.encode("utf-8")).hexdigest()
    # 3 条非保留条目全部有 occurrences（E001 两处 + E002 两处 + E003 一处 = 5 span）
    assert set(prov["items"]) == {"E001", "E002", "E003"}
    total = sum(len(v["occurrences"]) for v in prov["items"].values())
    assert total == 5
    assert not any("provenance" in w for w in report["warnings"])


def test_compute_provenance_simulation_matches_redacted(tmp_path):
    """对账门正向：span 表坐标在脱敏 md 上的内容 == 对应 replacement（还原校验同式）。"""
    original, redacted, report = _run_apply(tmp_path)
    prov = report["provenance"]
    rep_by_id = {e["id"]: e["replacement"] for e in _ledger()["entries"]}
    checked = 0
    for eid, payload in prov["items"].items():
        for s, e in payload["occurrences"]:
            assert redacted[s:e] == rep_by_id[eid]
            checked += 1
    assert checked == 5
    assert original != redacted  # 前提自检：确实发生了替换


def test_compute_provenance_duplicate_quote_shared():
    """同 quote 多条目声明（同替换值）：两条目共享同一 span 集（完整性不被误判）。

    注：apply_ledger 末尾零命中防御使重复声明活不过 apply（后到条目 occurrences=0），
    此处直测纯函数本身的共享归属语义（防直接调用方误判 provenance 不完整）。
    """
    text = "异议人张三与张三的代理人到场。"
    entries = [
        {"id": "E001", "quote": "张三", "action": "pseudonym", "replacement": "张某1"},
        {"id": "E002", "quote": "张三", "action": "pseudonym", "replacement": "张某1"},
    ]
    redacted = text.replace("张三", "张某1")
    prov = compute_provenance(text, entries, redacted)
    assert prov is not None
    assert prov["items"]["E001"]["occurrences"] == prov["items"]["E002"]["occurrences"]
    assert len(prov["items"]["E001"]["occurrences"]) == 2


def test_compute_provenance_mismatch_returns_none(tmp_path):
    """对账门负向：模拟产物与实际产物不一致 → None（不带错位 span 表出仓）。"""
    _original, _redacted, _report = _run_apply(tmp_path)
    assert compute_provenance(MD_TEXT, _ledger()["entries"], "被污染的产物") is None


# ---------------------------------------------------------------------------
# 2) 映射表 v2 内嵌
# ---------------------------------------------------------------------------

def test_mapping_v2_embeds_provenance(tmp_path):
    _original, _redacted, report = _run_apply(tmp_path)
    doc = _mapping_v2_doc(_ledger(), report)
    assert doc["md_sha256"]
    by_id = {it["id"]: it for it in doc["items"]}
    assert by_id["E001"]["occurrences"] and by_id["E002"]["occurrences"]
    assert by_id["E003"]["occurrences"]
    keep = [it for it in doc["items"] if it["excluded"]]
    for it in keep:
        assert "occurrences" not in it


def test_mapping_v2_without_provenance_unchanged_shape(tmp_path):
    """provenance 缺省（None/未传）：文档形状与历史逐键一致（旧产物零回归锚）。"""
    from app.services.agent_runtime.skill_engine import mapping_v2

    doc = mapping_v2(_ledger())
    assert "md_sha256" not in doc
    assert all("occurrences" not in it for it in doc["items"])
    doc2 = mapping_v2(_ledger(), provenance=None)
    assert doc2 == doc


# ---------------------------------------------------------------------------
# 3) _load_mapping：provenance 四道裁决
# ---------------------------------------------------------------------------

def _valid_v2_doc(tmp_path: Path) -> dict:
    _original, _redacted, report = _run_apply(tmp_path)
    return _mapping_v2_doc(_ledger(), report)


def test_load_mapping_full_provenance_valid(tmp_path):
    mapping, _meta = _load(_valid_v2_doc(tmp_path))
    assert mapping.provenance_expected and mapping.provenance_valid
    assert mapping.md_sha256
    assert mapping.spans, "span 表应为非空"


def test_load_mapping_missing_sha_invalid(tmp_path):
    doc = _valid_v2_doc(tmp_path)
    doc.pop("md_sha256")
    mapping, _meta = _load(doc)
    assert mapping.provenance_expected and not mapping.provenance_valid


def test_load_mapping_partial_occurrences_invalid(tmp_path):
    doc = _valid_v2_doc(tmp_path)
    del next(it for it in doc["items"] if it["id"] == "E002")["occurrences"]
    mapping, _meta = _load(doc)
    assert mapping.provenance_expected and not mapping.provenance_valid


def test_load_mapping_malformed_occurrences_invalid(tmp_path):
    doc = _valid_v2_doc(tmp_path)
    it = next(it for it in doc["items"] if it["id"] == "E001")
    it["occurrences"] = [["abc", 10]]
    mapping, _meta = _load(doc)
    assert mapping.provenance_expected and not mapping.provenance_valid


def test_load_mapping_overlapping_spans_invalid(tmp_path):
    doc = _valid_v2_doc(tmp_path)
    it = next(it for it in doc["items"] if it["id"] == "E001")
    it["occurrences"] = [[0, 100], [50, 120]]  # 人为构造重叠
    mapping, _meta = _load(doc)
    assert mapping.provenance_expected and not mapping.provenance_valid


def test_load_mapping_legacy_untouched():
    """历史映射表（无 occurrences/md_sha256）：不声明 provenance，零影响。"""
    doc = {
        "engine": "skill", "spec_version": SPEC_VERSION,
        "items": [
            {"id": "E001", "original_text": "张三", "entity_type": "人名",
             "action": "pseudonym", "replacement": "张某1", "excluded": False},
        ],
    }
    mapping, _meta = _load(doc)
    assert not mapping.provenance_expected and not mapping.provenance_valid
    assert mapping.spans == []


# ---------------------------------------------------------------------------
# 4) restore：span 回放优先路径 + 失配整卷回退
# ---------------------------------------------------------------------------

def test_restore_span_path_one_to_many_restores_exactly(tmp_path):
    """承重判据（复现卷形态缩样）：同化名不同原文按位回放，还原=原文逐字节一致。"""
    original, redacted, report = _run_apply(tmp_path)
    doc = _mapping_v2_doc(_ledger(), report)
    result = _restore(redacted, doc)
    assert result.fallback_reason is None
    assert result.spans_used == 5
    assert result.restored_text == original  # 全称位还原全称、简称位还原简称
    assert result.ambiguous == [] and result.unknown == []


def test_restore_span_sha_mismatch_still_replays(tmp_path):
    """sha 快门仅参考：成品被外部改动（尾部追加）但 span 全命中 → 仍按位回放。"""
    original, redacted, report = _run_apply(tmp_path)
    doc = _mapping_v2_doc(_ledger(), report)
    tail = "\n外部追加内容\n"
    tampered_text = redacted + tail
    result = _restore(tampered_text, doc)
    assert result.fallback_reason is None
    assert result.spans_used == 5
    assert result.restored_text == original + tail  # 回放区逐字节可逆，尾部原样保留


def test_restore_span_tamper_fallback_to_safe(tmp_path):
    """span 篡改（逐 span 校验防死代码）：整卷回退值级 safe + 机读披露。

    值级 safe 行为：一对多化名不猜（原样保留 + ambiguous），一对一 mask 仍照常还原。
    """
    _original, redacted, report = _run_apply(tmp_path)
    doc = _mapping_v2_doc(_ledger(), report)
    it = next(it for it in doc["items"] if it["id"] == "E003")
    s, e = it["occurrences"][0]
    it["occurrences"][0] = [s + 1, e + 1]  # 单 span 偏移（不与他 span 相邻）
    result = _restore(redacted, doc)
    assert result.fallback_reason == "span_mismatch"
    assert result.spans_used == 0
    assert "某运输公司1" in result.restored_text  # 一对多不猜：原样保留
    assert "91990000MA0000000X" in result.restored_text  # 一对一 mask 照常还原
    assert any(a["key"] == "某运输公司1" for a in result.ambiguous)


def test_restore_provenance_invalid_fallback(tmp_path):
    doc = _valid_v2_doc(tmp_path)
    doc.pop("md_sha256")
    _original, redacted, _report = _run_apply(tmp_path)
    result = _restore(redacted, doc)
    assert result.fallback_reason == "provenance_invalid"
    assert result.spans_used == 0
    assert "某运输公司1" in result.restored_text
    assert "91990000MA0000000X" in result.restored_text


def test_restore_legacy_no_fallback_reason():
    result = _restore("张某1任职于某公司1。", {
        "engine": "skill", "spec_version": SPEC_VERSION,
        "items": [
            {"id": "E001", "original_text": "张三", "entity_type": "人名",
             "action": "pseudonym", "replacement": "张某1", "excluded": False},
        ],
    })
    assert result.fallback_reason is None
    assert result.spans_used == 0
    assert result.restored_text == "张三任职于某公司1。"


# ---------------------------------------------------------------------------
# 5) 一键还原（restore_entry）：透传 + 端到端缩样
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))


def test_restore_file_record_span_roundtrip(tmp_path):
    """端到端缩样（AC1）：真 apply → v2 映射（带 provenance）→ 一键还原=原文逐字节。"""
    from app.services.restore_entry import restore_file_record

    original, redacted, report = _run_apply(tmp_path)
    out_dir = Path(settings.OUTPUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "测试卷_脱敏MD_20261203_0000_beef.md"
    map_path = out_dir / "测试卷_映射表_20261203_0000_beef.json"
    md_path.write_text(redacted, encoding="utf-8")
    map_path.write_text(json.dumps(_mapping_v2_doc(_ledger(), report), ensure_ascii=False), encoding="utf-8")
    out = restore_file_record({
        "file_id": "out-402",
        "output_path": str(md_path),
        "vl_md_meta": {"mapping_path": str(map_path), "engine": "skill"},
    })
    assert out["engine"] == "skill"
    assert out["restored_md"] == original  # 逐字节可逆
    assert out["spans_used"] == 5
    assert out["fallback_reason"] is None
    assert out["ambiguous"] == []


def test_restore_file_record_fallback_disclosure(tmp_path):
    """回退披露面：span 篡改 → 一键还原响应带 fallback_reason（机读可见）。"""
    from app.services.restore_entry import restore_file_record

    _original, redacted, report = _run_apply(tmp_path)
    doc = _mapping_v2_doc(_ledger(), report)
    it = next(it for it in doc["items"] if it["id"] == "E001")
    it["occurrences"][0] = [it["occurrences"][0][0] + 2, it["occurrences"][0][1] + 2]
    out_dir = Path(settings.OUTPUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "测试卷_脱敏MD_20261203_0000_dead.md"
    map_path = out_dir / "测试卷_映射表_20261203_0000_dead.json"
    md_path.write_text(redacted, encoding="utf-8")
    map_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    out = restore_file_record({
        "file_id": "out-402b",
        "output_path": str(md_path),
        "vl_md_meta": {"mapping_path": str(map_path), "engine": "skill"},
    })
    assert out["fallback_reason"] in ("span_mismatch", "provenance_invalid")
    assert out["spans_used"] == 0


# ---------------------------------------------------------------------------
# 6) 上传式 CLI（restore_md.py）：v2 路由 + span 回放
# ---------------------------------------------------------------------------

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "restore_md.py"


def _run_cli(md_file: Path, map_file: Path, report_file: Path):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(md_file), "--mapping", str(map_file),
         "--report", str(report_file)],
        capture_output=True, text=True, timeout=60,
    )


def test_restore_md_cli_v2_span_roundtrip(tmp_path):
    _original, redacted, report = _run_apply(tmp_path)
    md_file = tmp_path / "脱敏.md"
    map_file = tmp_path / "映射表.json"
    report_file = tmp_path / "还原报告.json"
    md_file.write_text(redacted, encoding="utf-8")
    map_file.write_text(json.dumps(_mapping_v2_doc(_ledger(), report), ensure_ascii=False), encoding="utf-8")
    proc = _run_cli(md_file, map_file, report_file)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == _original
    cli_report = json.loads(report_file.read_text(encoding="utf-8"))
    assert cli_report["spans_used"] == 5
    assert cli_report["fallback_reason"] is None
    assert cli_report["ambiguous"] == []


def test_restore_md_cli_legacy_mapping_still_works(tmp_path):
    md_file = tmp_path / "脱敏.md"
    map_file = tmp_path / "旧映射.json"
    report_file = tmp_path / "旧报告.json"
    md_file.write_text("人名1任职于某公司1。", encoding="utf-8")
    map_file.write_text(json.dumps({
        "items": [
            {"id": "m0", "original_text": "张三", "entity_type": "人名",
             "replacement": "人名1", "excluded": False},
        ]
    }, ensure_ascii=False), encoding="utf-8")
    proc = _run_cli(md_file, map_file, report_file)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "张三任职于某公司1。"
    cli_report = json.loads(report_file.read_text(encoding="utf-8"))
    assert cli_report["spans_used"] == 0
    assert cli_report["fallback_reason"] is None


# ---------------------------------------------------------------------------
# 7) 离线逆操作 CLI（redact_skill/restore.py）：同契约
# ---------------------------------------------------------------------------

def test_offline_restore_span_path(tmp_path):
    from app.services.redact_skill.restore import restore_redacted

    original, redacted, report = _run_apply(tmp_path)
    doc = _mapping_v2_doc(_ledger(), report)
    out = restore_redacted(redacted, doc)
    assert out["restored_md"] == original
    assert out["spans_used"] == 5
    assert out["fallback_reason"] is None
    assert out["mask_restored_count"] == 1  # E003 星号 mask 字面还原 1 处


def test_offline_restore_span_mismatch_fallback(tmp_path):
    from app.services.redact_skill.restore import restore_redacted

    _original, redacted, report = _run_apply(tmp_path)
    doc = _mapping_v2_doc(_ledger(), report)
    it = next(it for it in doc["items"] if it["id"] == "E002")
    it["occurrences"][0] = [it["occurrences"][0][0] + 1, it["occurrences"][0][1] + 1]
    out = restore_redacted(redacted, doc)
    assert out["fallback_reason"] == "span_mismatch"
    assert out["spans_used"] == 0
    assert "某运输公司1" in out["ambiguous"]


def test_offline_restore_ledger_entries_shape_legacy(tmp_path):
    """账本（entries 形状，无 occurrences）：走值级路径，行为与修前一致。"""
    from app.services.redact_skill.restore import restore_redacted

    _original, redacted, _report = _run_apply(tmp_path)
    out = restore_redacted(redacted, _ledger())
    assert out["fallback_reason"] is None
    assert out["spans_used"] == 0
    assert "91990000MA0000000X" in out["restored_md"]  # 一对一 mask 还原
    assert "某运输公司1" in out["restored_md"]  # 一对多 ambiguous 保留
    assert "某运输公司1" in out["ambiguous"]


# ---------------------------------------------------------------------------
# 8) spans 边界构造（①7）：首尾边界 / 空账本 / 替换值互为子串邻接 / 管道符邻接
# ---------------------------------------------------------------------------

def test_restore_span_boundaries_head_tail(tmp_path):
    """span 位于 md 首与尾：回放不错位。"""
    text = "张三尾部张三"
    entries = [
        {"id": "E001", "quote": "张三", "action": "pseudonym", "replacement": "张某1"},
    ]
    ledger = {"ledger_version": LEDGER_VERSION, "spec_version": SPEC_VERSION,
              "source_file": "卷.pdf", "entries": [
                  dict(e, page=1, location="l", type="人名", note="n") for e in entries]}
    work = tmp_path / "edge"
    work.mkdir()
    (work / "原文.md").write_text(text, encoding="utf-8")
    (work / "ledger.json").write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
    report = apply_ledger(work / "原文.md", work / "ledger.json", work)
    doc = _mapping_v2_doc(ledger, report)
    redacted = (work / "原文-脱敏.md").read_text(encoding="utf-8")
    result = _restore(redacted, doc)
    assert result.fallback_reason is None
    assert result.restored_text == text  # 首/尾两个 span 全部精确归位


def test_restore_span_empty_ledger_noop(tmp_path):
    """零替换空账本：provenance 仅 sha（无 items），还原 no-op 不回退不报错。"""
    ledger = {"ledger_version": LEDGER_VERSION, "spec_version": SPEC_VERSION,
              "source_file": "卷.pdf", "entries": []}
    work = tmp_path / "empty"
    work.mkdir()
    (work / "原文.md").write_text("无敏感值正文。", encoding="utf-8")
    (work / "ledger.json").write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
    report = apply_ledger(work / "原文.md", work / "ledger.json", work)
    doc = _mapping_v2_doc(ledger, report)
    redacted = (work / "原文-脱敏.md").read_text(encoding="utf-8")
    result = _restore(redacted, doc)
    assert result.restored_text == "无敏感值正文。"
    assert result.fallback_reason is None
    assert result.spans_used == 0


def test_restore_span_replacement_substring_adjacency(tmp_path):
    """替换值互为子串邻接（某公司1 ⊂ 某公司12 形态）：span 按位回放不受值级吞吃影响。"""
    text = "前缀甲乙丙丁公司后缀，另有戊己公司单独出现。"
    entries = [
        {"id": "E001", "quote": "甲乙丙丁公司", "action": "pseudonym", "replacement": "某公司12"},
        {"id": "E002", "quote": "戊己公司", "action": "pseudonym", "replacement": "某公司1"},
    ]
    ledger = {"ledger_version": LEDGER_VERSION, "spec_version": SPEC_VERSION,
              "source_file": "卷.pdf", "entries": [
                  dict(e, page=1, location="l", type="机构", note="n") for e in entries]}
    work = tmp_path / "sub"
    work.mkdir()
    (work / "原文.md").write_text(text, encoding="utf-8")
    (work / "ledger.json").write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
    report = apply_ledger(work / "原文.md", work / "ledger.json", work)
    doc = _mapping_v2_doc(ledger, report)
    redacted = (work / "原文-脱敏.md").read_text(encoding="utf-8")
    assert "某公司12" in redacted and "某公司1" in redacted
    result = _restore(redacted, doc)
    assert result.fallback_reason is None
    assert result.restored_text == text  # 值级扫描会吞吃，span 按位不吞吃


def test_restore_span_pipe_table_adjacency(tmp_path):
    """表格管道符邻接：span 紧贴 | 字符不错位。"""
    text = "| 张三 | 330102198804125512 |\n| 张三 | 其他 |"
    entries = [
        {"id": "E001", "quote": "张三", "action": "pseudonym", "replacement": "张某1"},
        {"id": "E002", "quote": "330102198804125512", "action": "mask",
         "replacement": "330102********5512"},
    ]
    ledger = {"ledger_version": LEDGER_VERSION, "spec_version": SPEC_VERSION,
              "source_file": "卷.pdf", "entries": [
                  dict(e, page=1, location="l",
                       type=("人名" if e["action"] == "pseudonym" else "身份证"), note="n")
                  for e in entries]}
    work = tmp_path / "pipe"
    work.mkdir()
    (work / "原文.md").write_text(text, encoding="utf-8")
    (work / "ledger.json").write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
    report = apply_ledger(work / "原文.md", work / "ledger.json", work)
    doc = _mapping_v2_doc(ledger, report)
    redacted = (work / "原文-脱敏.md").read_text(encoding="utf-8")
    result = _restore(redacted, doc)
    assert result.fallback_reason is None
    assert result.restored_text == text


def test_restore_load_mapping_contradictory_same_span_invalid(tmp_path):
    """门⑥ Important#3：同 span 同替换值但不同原文 = 表内矛盾 → 整表回退，不静默仲裁。"""
    doc = _valid_v2_doc(tmp_path)
    it1 = next(it for it in doc["items"] if it["id"] == "E001")
    it2 = next(it for it in doc["items"] if it["id"] == "E002")
    # 人为把两条目的 occurrences 改成同一 span（原文不同：全称 vs 简称）
    shared = list(it1["occurrences"][0])
    it1["occurrences"] = [shared]
    it2["occurrences"] = [shared]
    mapping, _meta = _load(doc)
    assert mapping.provenance_expected and not mapping.provenance_valid
    _original, redacted, _report = _run_apply(tmp_path)
    result = _restore(redacted, doc)
    assert result.fallback_reason == "provenance_invalid"
    assert result.spans_used == 0


def test_offline_restore_contradictory_same_span_invalid(tmp_path):
    """离线 CLI 同契约：同 span 矛盾声明 → provenance 无效回退值级。"""
    from app.services.redact_skill.restore import load_pairs, restore_redacted

    doc = _valid_v2_doc(tmp_path)
    it1 = next(it for it in doc["items"] if it["id"] == "E001")
    it2 = next(it for it in doc["items"] if it["id"] == "E002")
    shared = list(it1["occurrences"][0])
    it1["occurrences"] = [shared]
    it2["occurrences"] = [shared]
    _pairs, meta = load_pairs(json.dumps(doc, ensure_ascii=False))
    assert meta["provenance_expected"] and not meta["provenance_valid"]
    _original, redacted, _report = _run_apply(tmp_path)
    out = restore_redacted(redacted, doc)
    assert out["fallback_reason"] == "provenance_invalid"
