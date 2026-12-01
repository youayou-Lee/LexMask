"""Issue#375 子任务 4：skill 离线逆操作（redact_skill.restore）——脱敏 md → 原文 md。

对应 Issue 正文 §3「skill 离线还原 = 逆操作脚本（replacement→quote）」与
「实施拆解建议」第 4 条。覆盖：

  * 库化 ``restore_redacted()``：映射表 v2 / 账本两种输入形状 → 逆替换；
    round-trip（apply_ledger 脱敏 → 逆操作 → 逐字节回到原文）钉死；
  * 坏 JSON / 形状非法 / 条目缺 original(quote) **显式报错**（fail-closed，与
    apply 方向同一纪律；多候选撞替换值显式 ambiguous，绝不猜）；
  * ``__main__`` CLI：与库化入口一致性 + 退出码语义（0/2，对齐包内兄弟模块）；
  * 全部零命中 = 映射表与文档不配 → 显式失败（不产出）。

全部合成 PII、无网络、无真实案卷、无固定 /tmp 路径（一律 ``tmp_path``）。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.redact_skill import restore as restore_mod
from app.services.redact_skill.ledger import LEDGER_VERSION, apply_ledger
from app.services.redact_skill.restore import RestoreError, load_pairs, restore_redacted

MODULE_PATH = Path(restore_mod.__file__)

SPEC_VERSION = "2.1"

MD_TEXT = (
    "# 执行情况报告\n\n"
    "申请人张三，身份证号330102198804125512，由中国工商银行北京分行受理。\n"
    "\n"
    "第二页：张三名下账户6222020200112345678已冻结，经办人李某复核。\n"
)

ENTRIES = [
    {"id": "E001", "quote": "330102198804125512", "page": 1, "location": "第1页正文",
     "type": "身份证", "action": "mask", "replacement": "330102********5512", "note": "出生日期中段"},
    {"id": "E002", "quote": "张三", "page": 1, "location": "第1页/第2页各一处",
     "type": "人名", "action": "pseudonym", "replacement": "张某1", "note": "主名"},
    {"id": "E003", "quote": "6222020200112345678", "page": 2, "location": "第2页正文",
     "type": "账号", "action": "mask", "replacement": "622202*********5678", "note": "账号中段"},
    {"id": "E004", "quote": "李某", "page": 2, "location": "第2页正文",
     "type": "人名", "action": "pseudonym", "replacement": "李某1", "note": "经办人"},
    {"id": "E005", "quote": "中国工商银行北京分行", "page": 1, "location": "第1页正文",
     "type": "机构", "action": "keep", "replacement": None, "note": "机构按口径全保留"},
]


def _ledger() -> dict:
    return {
        "ledger_version": LEDGER_VERSION,
        "spec_version": SPEC_VERSION,
        "source_file": "测试卷.pdf",
        "entries": json.loads(json.dumps(ENTRIES, ensure_ascii=False)),
    }


def _mapping_v2() -> dict:
    from app.services.agent_runtime.skill_engine import mapping_v2

    return mapping_v2(_ledger())


def _redacted_md(tmp_path: Path, ledger: dict | None = None) -> Path:
    md = tmp_path / "原文.md"
    md.write_text(MD_TEXT, encoding="utf-8")
    led = tmp_path / "ledger.json"
    led.write_text(json.dumps(ledger or _ledger(), ensure_ascii=False), encoding="utf-8")
    apply_ledger(md, led, tmp_path)
    return tmp_path / "原文-脱敏.md"


# ---------------------------------------------------------------------------
# 1) load_pairs：v2 / 账本两种形状；坏文档显式报错
# ---------------------------------------------------------------------------


def test_load_pairs_from_mapping_v2():
    pairs, meta = load_pairs(json.dumps(_mapping_v2(), ensure_ascii=False))
    by_rep = {p["replacement"]: p for p in pairs}
    assert by_rep["张某1"]["original"] == "张三"
    assert by_rep["330102********5512"]["action"] == "mask"
    assert meta["engine"] == "skill" and meta["spec_version"] == SPEC_VERSION
    assert all(p["replacement"] != p["original"] for p in pairs)


def test_load_pairs_from_ledger():
    pairs, meta = load_pairs(json.dumps(_ledger(), ensure_ascii=False))
    by_id = {p["id"]: p for p in pairs}
    assert set(by_id) == {"E001", "E002", "E003", "E004"}  # keep 不成对
    assert by_id["E002"]["original"] == "张三" and by_id["E002"]["replacement"] == "张某1"
    assert meta["engine"] == "skill"


def test_load_pairs_bad_json_is_explicit():
    with pytest.raises(RestoreError) as exc:
        load_pairs('{"entries": [')
    assert "JSON" in str(exc.value)


def test_load_pairs_unknown_shape_is_explicit():
    with pytest.raises(RestoreError):
        load_pairs(json.dumps({"foo": 1}))
    with pytest.raises(RestoreError):
        load_pairs(json.dumps(["bare", "list"]))


def test_load_pairs_missing_original_is_explicit():
    """run-1 fail-open 的镜像面：逆操作输入缺原文也必须显式报错。"""
    v2 = _mapping_v2()
    del v2["items"][0]["original_text"]
    with pytest.raises(RestoreError) as exc:
        load_pairs(json.dumps(v2, ensure_ascii=False))
    assert "E001" in str(exc.value)
    led = _ledger()
    del led["entries"][1]["quote"]
    with pytest.raises(RestoreError):
        load_pairs(json.dumps(led, ensure_ascii=False))


def test_load_pairs_live_missing_replacement_is_explicit():
    v2 = _mapping_v2()
    v2["items"][1]["replacement"] = ""
    with pytest.raises(RestoreError):
        load_pairs(json.dumps(v2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 2) restore_redacted：round-trip 钉死 + 歧义显式
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("doc_name", ["mapping_v2", "ledger"])
def test_round_trip_byte_exact(tmp_path, doc_name):
    """apply_ledger 脱敏 → 逆操作 → 逐字节回到原文 md（skill 离线还原的验收判据）。"""
    redacted = _redacted_md(tmp_path)
    doc = _mapping_v2() if doc_name == "mapping_v2" else _ledger()
    out = restore_redacted(redacted.read_text(encoding="utf-8"), doc)
    assert out["restored_md"] == MD_TEXT
    assert out["restored_count"] == 5  # 身份证+张三×2+账号+李某
    assert out["ambiguous"] == []
    assert out["zero_hit_ids"] == []  # 全部替换值在脱敏 md 中命中


def test_restore_redacted_all_zero_hit_is_explicit_failure():
    """映射表与文档不配（0 处命中）= 拿错文件 → 显式失败，不产出「原样返回」。"""
    with pytest.raises(RestoreError) as exc:
        restore_redacted("完全无关的文本。", _mapping_v2())
    assert "不匹配" in str(exc.value) or "0 处" in str(exc.value)


def test_restore_redacted_collision_is_ambiguous_not_silent():
    """两条不同原文撞同一替换值：显式 ambiguous 保留原样，绝不猜一个原文写回。"""
    doc = _mapping_v2()
    doc["items"].append({
        "id": "E009", "original_text": "330102199901015533", "entity_type": "身份证",
        "action": "mask", "replacement": "330102********5512", "page": 3,
        "note": "另一人撞同星值", "excluded": False,
    })
    text = "证件号330102********5512已核验。"
    out = restore_redacted(text, doc)
    assert out["restored_md"] == text  # 未猜，原样保留
    assert out["ambiguous"] == ["330102********5512"]


def test_restore_redacted_reports_mask_literal_count(tmp_path):
    """冷评审探针 C（披露面）：原生印刷的同形态星号串被字面一并还原——信息论上
    不可区分，行为显式保留，报告必须给 mask_restored_count 供人工核对警示。"""
    redacted = _redacted_md(tmp_path)
    assert redacted.read_text(encoding="utf-8").count("330102********5512") == 1
    native = redacted.read_text(encoding="utf-8") + "\n附注：原卷此处本就印有打码串330102********5512。\n"
    out = restore_redacted(native, _mapping_v2())
    assert out["restored_md"].count("330102198804125512") == 2  # 1 真替换 + 1 原生同形态
    # 卷里两个星号 mask 值（身份证 2 处含原生 1 处 + 账号 1 处）全部字面还原 → 3
    assert out["mask_restored_count"] == 3
    # 无星号化名卷不误报：纯化名/无 mask 文档 mask_restored_count == 0
    text_only_pseudonym = "张某1与李某1一同到庭。"
    doc_pn = {"engine": "skill", "spec_version": SPEC_VERSION, "items": [
        {"id": "E002", "original_text": "张三", "entity_type": "人名",
         "action": "pseudonym", "replacement": "张某1", "page": 1,
         "note": "主名", "excluded": False},
    ]}
    out_pn = restore_redacted(text_only_pseudonym, doc_pn)
    assert out_pn["restored_md"] == "张三与李某1一同到庭。"
    assert out_pn["mask_restored_count"] == 0


def test_restore_redacted_partial_zero_hit_is_reported():
    """个别替换值零命中 → 警告清单点名，其余照常还原（不整卷否决）。"""
    from app.services.redact_skill.ledger import apply_replacements

    doc = _mapping_v2()
    doc["items"].append({
        "id": "E010", "original_text": "浙A12345", "entity_type": "其他证件号",
        "action": "mask", "replacement": "浙A*****45", "page": 9,
        "note": "文档里没有的车牌", "excluded": False,
    })
    redacted_text, _applied = apply_replacements(MD_TEXT, _ledger()["entries"])
    out = restore_redacted(redacted_text, doc)
    assert out["restored_md"] == MD_TEXT
    assert out["zero_hit_ids"] == ["E010"]


# ---------------------------------------------------------------------------
# 3) CLI：__main__ 与库化入口一致 + 退出码语义
# ---------------------------------------------------------------------------


def test_cli_round_trip(tmp_path):
    redacted = _redacted_md(tmp_path)
    led = tmp_path / "ledger.json"
    out_md = tmp_path / "还原.md"
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH),
         "--md", str(redacted), "--mapping", str(led), "--out", str(out_md)],
        capture_output=True, text=True, check=True, cwd=str(tmp_path),
    )
    assert out_md.read_text(encoding="utf-8") == MD_TEXT
    assert "还原" in proc.stdout and "5" in proc.stdout
    # 冷评审阻断 2：星号 mask 同形态误还原面必须在 CLI 输出中明示（人工核对提示）
    assert "人工核对" in proc.stderr
    assert "2 处" in proc.stderr


def test_cli_bad_mapping_exit_2(tmp_path):
    redacted = _redacted_md(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), "--md", str(redacted), "--mapping", str(bad)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 2
    assert "JSON" in proc.stderr


def test_cli_partial_zero_hit_reports_and_exits_0(tmp_path):
    """部分条目零命中（拿错半张映射）→ stderr 点名零命中条目，退出 0 不整卷否决。"""
    redacted = _redacted_md(tmp_path)
    other_led = tmp_path / "other.json"
    other = _ledger()
    other["entries"] = [other["entries"][0]]
    other_led.write_text(json.dumps(other, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), "--md", str(redacted), "--mapping", str(other_led)],
        capture_output=True, text=True, cwd=str(tmp_path),
    )
    # 只有身份证一条的账本对 5 处替换值的脱敏 md：E001 命中 → 退出 0；
    # 其余条目不在这张账本里（零命中名单为空）——stderr 只报撞值/零命中，不报误配
    assert proc.returncode == 0, proc.stderr
    assert "330102198804125512" in proc.stdout


def test_cli_stdout_default(tmp_path):
    redacted = _redacted_md(tmp_path)
    led = tmp_path / "ledger.json"
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), "--md", str(redacted), "--mapping", str(led)],
        capture_output=True, text=True, check=True, cwd=str(tmp_path),
    )
    assert proc.stdout == MD_TEXT


def test_cli_out_unwritable_exit_2(tmp_path):
    """--out 不可写（父目录不存在）→ rc=2 人话 stderr，不裸 traceback。"""
    redacted = _redacted_md(tmp_path)
    led = tmp_path / "ledger.json"
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), "--md", str(redacted), "--mapping", str(led),
         "--out", str(tmp_path / "no_such_dir" / "out.md")],
        capture_output=True, text=True, cwd=str(tmp_path),
    )
    assert proc.returncode == 2
    assert "不可写" in proc.stderr and "Traceback" not in proc.stderr


def test_cli_report_without_out_writes_report(tmp_path):
    """--report 单给（无 --out，stdout 模式）→ 报告同样落盘（M4 缺口修复钉）。"""
    redacted = _redacted_md(tmp_path)
    led = tmp_path / "ledger.json"
    report = tmp_path / "report.json"
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), "--md", str(redacted), "--mapping", str(led),
         "--report", str(report)],
        capture_output=True, text=True, check=True, cwd=str(tmp_path),
    )
    assert proc.stdout == MD_TEXT
    rep = json.loads(report.read_text(encoding="utf-8"))
    assert rep["restored_count"] == 5
    # 本卷（无原生串）星号替换 = 身份证 1 处 + 账号 1 处 = 2
    assert rep["mask_restored_count"] == 2


def test_offline_and_product_restore_agree_on_standard_flow(tmp_path):
    """同一脱敏产物：离线逆操作与产品 restore_service 输出一致（防两套引擎漂移）。"""
    from app.services.restore_service import _load_mapping, restore

    redacted = _redacted_md(tmp_path)
    offline = restore_redacted(redacted.read_text(encoding="utf-8"), _mapping_v2())
    mapping, _meta = _load_mapping(_mapping_v2())
    product = restore(redacted.read_text(encoding="utf-8"), mapping)
    assert offline["restored_md"] == product.restored_text == MD_TEXT
