"""redact_skill 三件套（Issue#375 子任务 1：vendor 进主仓 + 库化）回归。

覆盖三个库化模块 + 各自 ``__main__`` CLI 行为：
  * ``app.services.redact_skill.ledger``      —— 账本 → 三件套（fail-closed 12 项校验）
  * ``app.services.redact_skill.parse``       —— MinerU 解析（库化 ``parse_file()``）
  * ``app.services.redact_skill.review_pack`` —— 逐页复核包（库化 ``build_review_pack()``）

全部合成 PII、无网络（MinerU 端点用假 client 注入）、无真实案卷、无固定 /tmp 路径
（一律 ``tmp_path``）。

fail-closed 12 项校验与钉住它的用例（与《账本格式契约》§「程序强制的 fail-closed 校验」对应）：
  1  引文逐字命中            test_fail_quote_zero_hit_with_hint / test_fail_quote_zero_hit_no_hint
  2  mask 等长                test_fail_mask_not_equal_length
  3  mask 含星号              test_fail_mask_without_star
  4  mask ≠ 原文              test_fail_replacement_equals_quote
  5  pseudonym 非空且 ≠ 原文  test_fail_replacement_equals_quote / test_fail_pseudonym_empty_replacement
  6  同 quote 同替换值        test_fail_same_quote_two_values
  7  keep 的 replacement=null test_fail_keep_with_replacement
  8  id 唯一                  test_fail_duplicate_id
  9  type 白名单/兜底格式     test_fail_bad_type
  10 action 白名单            test_fail_bad_action
  11 note 必填                test_fail_missing_note
  12 引文互为子串拒绝         test_fail_nested_quotes
  + 契约级形状（顶层对象/必填字段/枚举/entries 数组）与「替换值撞引文」：
    test_load_ledger_shape_errors / test_fail_ledger_bad_json / test_fail_ledger_missing_top_field /
    test_fail_ledger_version_mismatch / test_fail_entries_not_list / test_fail_replacement_hits_another_quote /
    test_fail_page_not_1based / test_fail_location_missing / test_fail_pages_not_int_array
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from app.services.redact_skill import ledger as ledger_mod
from app.services.redact_skill import parse as parse_mod
from app.services.redact_skill import review_pack as review_mod
from app.services.redact_skill.ledger import (
    LedgerError,
    apply_replacements,
    load_ledger,
    validate_ledger,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]

MD = """# 执行情况报告

申请人张三，身份证号330102198804125512，于2023年5月1日转入￥50,000.00。
担保人李四四，联系电话13800001234，银行卡号6222020200112345677。
经查，被执行人中国工商银行北京分行账户存在088-2291-KK内部标识。
"""


def _base_entries(**over):
    e = [
        {"id": "E001", "quote": "330102198804125512", "page": 1, "location": "正文",
         "type": "身份证", "action": "mask", "replacement": "330102********5512", "note": "出生日期中段"},
        {"id": "E002", "quote": "张三", "page": 1, "location": "正文",
         "type": "人名", "action": "pseudonym", "replacement": "张某1", "note": "主名"},
        {"id": "E003", "quote": "李四四", "page": 1, "location": "正文",
         "type": "人名", "action": "pseudonym", "replacement": "李某2", "note": "担保人"},
        {"id": "E004", "quote": "6222020200112345677", "page": 1, "location": "正文",
         "type": "银行卡", "action": "mask", "replacement": "6222***********5677", "note": "保BIN+尾4"},
        {"id": "E005", "quote": "13800001234", "page": 1, "location": "正文",
         "type": "联系方式", "action": "mask", "replacement": "138****1234", "note": "保尾4"},
        {"id": "E006", "quote": "中国工商银行北京分行", "page": 1, "location": "正文",
         "type": "机构", "action": "pseudonym", "replacement": "某银行1", "note": "类别保留"},
        {"id": "E007", "quote": "088-2291-KK", "page": 1, "location": "正文",
         "type": "[类型1]", "action": "mask", "replacement": "***********", "note": "疑似内部编号"},
        {"id": "E008", "quote": "￥50,000.00", "page": 1, "location": "正文",
         "type": "其他证件号", "action": "keep", "replacement": None, "note": "金额零接触"},
    ]
    for x in e:
        x.update(over)
    return e


def _ledger(entries, **over):
    data = {"ledger_version": "1.0", "spec_version": "1.0",
            "source_file": "测试卷.pdf", "entries": entries}
    data.update(over)
    return data


def _write_ledger(tmp_path, ledger, name="ledger.json") -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
    return p


def _run_module(module: str, *args: str) -> subprocess.CompletedProcess:
    """按真实 CLI 入口跑（``python -m app.services.redact_skill.<module>``）。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(BACKEND_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return subprocess.run(
        [sys.executable, "-m", f"app.services.redact_skill.{module}", *args],
        cwd=str(BACKEND_DIR), capture_output=True, text=True, env=env,
    )


# ---------------- 绿路径 ----------------

def test_green_ledger_validates():
    data = _ledger(_base_entries())
    errors, warnings, counts = validate_ledger(data, MD)
    assert errors == []
    assert counts["E001"] == 1 and counts["E004"] == 1
    # 金额 keep 不参与命中计数
    assert "E008" not in counts


def test_green_apply_three_products_cli(tmp_path):
    md = tmp_path / "测试卷.md"
    md.write_text(MD, encoding="utf-8")
    led = _write_ledger(tmp_path, _ledger(_base_entries()))
    rc = _run_module("ledger", "--md", str(md), "--ledger", str(led))
    assert rc.returncode == 0, rc.stdout + rc.stderr
    red = (tmp_path / "测试卷-脱敏.md").read_text(encoding="utf-8")
    # mask/pseudonym 值全部替换
    for gone in ("330102198804125512", "张三", "李四四", "6222020200112345677",
                 "13800001234", "中国工商银行北京分行", "088-2291-KK"):
        assert gone not in red, gone
    # 零接触事实一个字符不动
    assert "2023年5月1日" in red and "￥50,000.00" in red and "转入" in red
    # 星号等长（身份证 18 位）
    assert "330102********5512" in red
    assert "6222***********5677" in red
    # 映射表含原文与替换值、带 PII 警示
    mapping = (tmp_path / "测试卷-映射表.md").read_text(encoding="utf-8")
    assert "`330102198804125512`" in mapping and "仅限本地" in mapping
    # 保留清单含 keep 条目与口径声明
    keep = (tmp_path / "测试卷-保留清单.md").read_text(encoding="utf-8")
    assert "￥50,000.00" in keep and "零接触" in keep
    report = json.loads((tmp_path / "测试卷-apply-report.json").read_text(encoding="utf-8"))
    assert report["zero_missed_quotes"] is True


def test_green_apply_ledger_function(tmp_path):
    """库化入口：apply_ledger() 直接返回报告，不 print、不 sys.exit。"""
    md = tmp_path / "卷.md"
    md.write_text(MD, encoding="utf-8")
    led = _write_ledger(tmp_path, _ledger(_base_entries()))
    report = ledger_mod.apply_ledger(md, led)
    assert report["entries_total"] == 8
    assert report["zero_missed_quotes"] is True
    assert Path(report["outputs"]["md"]).is_file()
    assert Path(report["outputs"]["mapping"]).is_file()
    assert Path(report["outputs"]["retention"]).is_file()
    assert Path(report["outputs"]["report"]).is_file()
    assert "330102198804125512" not in Path(report["outputs"]["md"]).read_text(encoding="utf-8")


def test_green_empty_entries(tmp_path):
    md = tmp_path / "卷.md"
    md.write_text("无敏感内容\n", encoding="utf-8")
    led = _write_ledger(tmp_path, _ledger([]))
    rc = _run_module("ledger", "--md", str(md), "--ledger", str(led))
    assert rc.returncode == 0
    assert (tmp_path / "卷-脱敏.md").read_text(encoding="utf-8") == "无敏感内容\n"


# ---------------- fail-closed 红路径（exit 2 + 零文件产出） ----------------

def _expect_fail(tmp_path, ledger, needle, capsys):
    md = tmp_path / "卷.md"
    md.write_text(MD, encoding="utf-8")
    led = _write_ledger(tmp_path, ledger)
    rc = ledger_mod.main(["--md", str(md), "--ledger", str(led)])
    err = capsys.readouterr().err
    assert rc == 2, f"期望 exit 2，得 {rc}: {err}"
    assert needle in err, err
    assert not list(tmp_path.glob("*-脱敏.md")), "fail-closed 不许产出任何文件"


def test_fail_mask_not_equal_length(tmp_path, capsys):
    entries = _base_entries()
    entries[0]["replacement"] = "3301**5512"  # 10 位 ≠ 18 位
    _expect_fail(tmp_path, _ledger(entries), "等长", capsys)


def test_fail_mask_without_star(tmp_path, capsys):
    entries = _base_entries()
    entries[4]["replacement"] = "1380000123X"
    _expect_fail(tmp_path, _ledger(entries), "星号", capsys)


def test_fail_replacement_equals_quote(tmp_path, capsys):
    entries = _base_entries()
    entries[1]["replacement"] = "张三"  # pseudonym 等于原文 = 等于没改
    _expect_fail(tmp_path, _ledger(entries), "等于原文", capsys)


def test_fail_pseudonym_empty_replacement(tmp_path, capsys):
    entries = _base_entries()
    entries[1]["replacement"] = ""
    _expect_fail(tmp_path, _ledger(entries), "replacement 必填", capsys)


def test_fail_quote_zero_hit_with_hint(tmp_path, capsys):
    entries = _base_entries()
    entries[1]["quote"] = "张 三"  # md 里是「张三」，空白差异
    _expect_fail(tmp_path, _ledger(entries), "零命中", capsys)


def test_fail_quote_zero_hit_no_hint(tmp_path, capsys):
    entries = _base_entries()
    entries[1]["quote"] = "王五"
    _expect_fail(tmp_path, _ledger(entries), "逐字零命中", capsys)


def test_fail_nested_quotes(tmp_path, capsys):
    entries = _base_entries()
    entries.append({"id": "E009", "quote": "工商银行", "page": 1, "location": "正文",
                    "type": "机构", "action": "pseudonym", "replacement": "某银行2", "note": "嵌套引文实验"})
    _expect_fail(tmp_path, _ledger(entries), "互为子串", capsys)


def test_fail_keep_with_replacement(tmp_path, capsys):
    entries = _base_entries()
    entries[7]["replacement"] = "X"
    _expect_fail(tmp_path, _ledger(entries), "必须为 null", capsys)


def test_fail_replacement_hits_another_quote(tmp_path, capsys):
    entries = _base_entries()
    entries[1]["replacement"] = "张某"
    entries.append({"id": "E009", "quote": "张某", "page": 1, "location": "正文",
                    "type": "人名", "action": "pseudonym", "replacement": "某甲1", "note": "撞值实验"})
    _expect_fail(tmp_path, _ledger(entries), "包含另一条引文", capsys)


def test_fail_same_quote_two_values(tmp_path, capsys):
    entries = _base_entries()
    entries.append({"id": "E009", "quote": "张三", "page": 2, "location": "第二页",
                    "type": "人名", "action": "pseudonym", "replacement": "张某9", "note": "同值实验"})
    _expect_fail(tmp_path, _ledger(entries), "替换值不同", capsys)


def test_fail_duplicate_id(tmp_path, capsys):
    entries = _base_entries()
    entries[2]["id"] = "E001"
    _expect_fail(tmp_path, _ledger(entries), "id 重复", capsys)


def test_fail_missing_note(tmp_path, capsys):
    entries = _base_entries()
    entries[0]["note"] = ""
    _expect_fail(tmp_path, _ledger(entries), "note 必填", capsys)


def test_fail_bad_type(tmp_path, capsys):
    entries = _base_entries()
    entries[0]["type"] = "神秘东西"
    _expect_fail(tmp_path, _ledger(entries), "类型表", capsys)


def test_fail_bad_action(tmp_path, capsys):
    entries = _base_entries()
    entries[0]["action"] = "delete"
    _expect_fail(tmp_path, _ledger(entries), "action", capsys)


def test_fail_page_not_1based(tmp_path, capsys):
    entries = _base_entries()
    entries[0]["page"] = 0
    _expect_fail(tmp_path, _ledger(entries), "page 必须是 1-based", capsys)


def test_fail_location_missing(tmp_path, capsys):
    entries = _base_entries()
    entries[0]["location"] = "  "
    _expect_fail(tmp_path, _ledger(entries), "location 必填", capsys)


def test_fail_pages_not_int_array(tmp_path, capsys):
    entries = _base_entries()
    entries[0]["pages"] = [1, "2"]
    _expect_fail(tmp_path, _ledger(entries), "pages 必须是", capsys)


def test_fail_ledger_bad_json(tmp_path, capsys):
    md = tmp_path / "卷.md"
    md.write_text(MD, encoding="utf-8")
    led = tmp_path / "ledger.json"
    led.write_text("{not json", encoding="utf-8")
    rc = ledger_mod.main(["--md", str(md), "--ledger", str(led)])
    assert rc == 2
    assert "不是合法 JSON" in capsys.readouterr().err


def test_fail_ledger_missing_top_field(tmp_path, capsys):
    md = tmp_path / "卷.md"
    md.write_text(MD, encoding="utf-8")
    led = _write_ledger(tmp_path, {"ledger_version": "1.0", "spec_version": "1.0",
                                   "source_file": "x.pdf"})
    rc = ledger_mod.main(["--md", str(md), "--ledger", str(led)])
    assert rc == 2
    assert "缺必填顶层字段" in capsys.readouterr().err


def test_fail_ledger_version_mismatch(tmp_path, capsys):
    md = tmp_path / "卷.md"
    md.write_text(MD, encoding="utf-8")
    led = _write_ledger(tmp_path, _ledger(_base_entries(), ledger_version="9.9"))
    rc = ledger_mod.main(["--md", str(md), "--ledger", str(led)])
    assert rc == 2
    assert "ledger_version" in capsys.readouterr().err


def test_fail_entries_not_list(tmp_path, capsys):
    md = tmp_path / "卷.md"
    md.write_text(MD, encoding="utf-8")
    led = _write_ledger(tmp_path, _ledger({"a": 1}))
    rc = ledger_mod.main(["--md", str(md), "--ledger", str(led)])
    assert rc == 2
    assert "entries 必须是数组" in capsys.readouterr().err


def test_fail_md_missing(tmp_path, capsys):
    led = _write_ledger(tmp_path, _ledger(_base_entries()))
    rc = ledger_mod.main(["--md", str(tmp_path / "无.md"), "--ledger", str(led)])
    assert rc == 2
    assert "md 不存在" in capsys.readouterr().err


def test_warn_pseudonym_style_nonblocking():
    entries = _base_entries()
    entries[1]["replacement"] = "王小虎"  # 非「某X」形态 → 警告不阻断
    errors, warnings, _ = validate_ledger(_ledger(entries), MD)
    assert errors == []
    assert any("约定形态" in w for w in warnings)


def test_apply_longest_first_order():
    text = "AAA BBB"
    entries = [
        {"id": "E1", "quote": "AAA", "page": 1, "location": "正文", "note": "实验",
         "type": "[类型1]", "action": "mask", "replacement": "***"},
        {"id": "E2", "quote": "BBB", "page": 1, "location": "正文", "note": "实验",
         "type": "[类型1]", "action": "mask", "replacement": "***"},
    ]
    errors, _, _ = validate_ledger(_ledger(entries), text)
    assert errors == []
    out, applied = apply_replacements(text, entries)
    assert out == "*** ***" and len(applied) == 2


def test_load_ledger_shape_errors(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(LedgerError):
        load_ledger(bad)
    bad.write_text('{"ledger_version":"9.9"}', encoding="utf-8")
    with pytest.raises(LedgerError):
        load_ledger(bad)


def test_load_ledger_unreadable(tmp_path):
    with pytest.raises(LedgerError):
        load_ledger(tmp_path / "不存在.json")


# ---------------- parse（库化 parse_file + CLI） ----------------

class _FakeResponse:
    def __init__(self, status_code=200, payload=None, content=b""):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = content
        self.text = json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


def _zip_bytes(mds: dict[str, str], jsons: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in mds.items():
            zf.writestr(name, text)
        for name, text in jsons.items():
            zf.writestr(name, text)
    return buf.getvalue()


class _FakeClient:
    """按 URL 后缀派发的假 MinerU 端点（无网络）。"""

    def __init__(self, *, task_id="t1", status="completed", result=b"",
                 post_status=202, post_payload=None, post_exc=None,
                 status_sequence=None):
        self.task_id = task_id
        self.status = status
        self.result = result
        self.post_status = post_status
        self.post_payload = post_payload
        self.post_exc = post_exc
        self.status_sequence = list(status_sequence or [])
        self.calls: list[tuple[str, str]] = []

    def post(self, url, data=None, files=None):
        self.calls.append(("POST", url))
        if self.post_exc is not None:
            raise self.post_exc
        payload = self.post_payload if self.post_payload is not None else {"task_id": self.task_id}
        return _FakeResponse(self.post_status, payload)

    def get(self, url):
        self.calls.append(("GET", url))
        if url.endswith("/result"):
            return _FakeResponse(200, content=self.result)
        if self.status_sequence:
            return _FakeResponse(200, {"status": self.status_sequence.pop(0)})
        return _FakeResponse(200, {"status": self.status})


def _parse_kwargs(tmp_path, **over):
    kw = {"name": "合成卷", "base_url": "http://mineru.test", "out_root": tmp_path,
          "timeout": 30, "poll_interval": 0}
    kw.update(over)
    return kw


def test_resolve_base_url_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("REDSKILL_MINERU_BASE_URL", raising=False)
    # 默认（无 config 文件时）
    assert parse_mod.resolve_base_url(None, config_path=tmp_path / "无.json") == parse_mod.DEFAULT_BASE_URL
    # config 文件
    cfg = tmp_path / "redact_config.json"
    cfg.write_text(json.dumps({"mineru_base_url": "http://cfg.test/"}), encoding="utf-8")
    assert parse_mod.resolve_base_url(None, config_path=cfg) == "http://cfg.test"
    # env 覆盖 config
    monkeypatch.setenv("REDSKILL_MINERU_BASE_URL", "http://env.test")
    assert parse_mod.resolve_base_url(None, config_path=cfg) == "http://env.test"
    # CLI 覆盖 env
    assert parse_mod.resolve_base_url("http://cli.test/", config_path=cfg) == "http://cli.test"


def test_parse_file_green(tmp_path):
    src = tmp_path / "合成卷.pdf"
    src.write_bytes(b"%PDF-1.4 fake")
    payload = _zip_bytes(
        {"合成卷/pipeline/合成卷.md": MD},
        {"合成卷/pipeline/mineru4_合成卷.json": json.dumps({"schema": "docvortex.middle"})},
    )
    client = _FakeClient(result=payload)
    summary = parse_mod.parse_file(src, client=client, **_parse_kwargs(tmp_path))
    run_dir = tmp_path / "合成卷"
    assert summary["middle_json_kind"] == "docvortex4"
    assert summary["md_chars"] == len(MD)
    assert (run_dir / "原文.md").read_text(encoding="utf-8") == MD
    assert (run_dir / "middle.json").is_file()
    assert (run_dir / "parse_result.zip").read_bytes() == payload
    assert json.loads((run_dir / "parse-summary.json").read_text(encoding="utf-8"))["md_chars"] == len(MD)
    assert ("POST", "http://mineru.test/tasks") in client.calls


def test_parse_file_zero_chars_exit_3(tmp_path):
    src = tmp_path / "合成卷.pdf"
    src.write_bytes(b"%PDF-1.4 fake")
    payload = _zip_bytes({"合成卷/pipeline/合成卷.md": "   \n"},
                         {"合成卷/pipeline/mineru4_合成卷.json": "{}"})
    with pytest.raises(parse_mod.ParseError) as ei:
        parse_mod.parse_file(src, client=_FakeClient(result=payload), **_parse_kwargs(tmp_path))
    assert ei.value.exit_code == 3


def test_parse_file_unreachable_exit_2(tmp_path):
    import httpx

    src = tmp_path / "合成卷.pdf"
    src.write_bytes(b"%PDF-1.4 fake")
    client = _FakeClient(post_exc=httpx.ConnectError("boom"))
    with pytest.raises(parse_mod.ParseError) as ei:
        parse_mod.parse_file(src, client=client, **_parse_kwargs(tmp_path))
    assert ei.value.exit_code == 2
    assert "不可达" in str(ei.value)


def test_parse_file_missing_file_exit_2(tmp_path):
    with pytest.raises(parse_mod.ParseError) as ei:
        parse_mod.parse_file(tmp_path / "无.pdf", client=_FakeClient(), **_parse_kwargs(tmp_path))
    assert ei.value.exit_code == 2


def test_parse_file_failed_status_exit_2(tmp_path):
    src = tmp_path / "合成卷.pdf"
    src.write_bytes(b"%PDF-1.4 fake")
    with pytest.raises(parse_mod.ParseError) as ei:
        parse_mod.parse_file(src, client=_FakeClient(status="failed"), **_parse_kwargs(tmp_path))
    assert ei.value.exit_code == 2
    assert "解析任务失败" in str(ei.value)


def test_parse_file_no_md_exit_2(tmp_path):
    src = tmp_path / "合成卷.pdf"
    src.write_bytes(b"%PDF-1.4 fake")
    payload = _zip_bytes({}, {"合成卷/pipeline/mineru4_合成卷.json": "{}"})
    with pytest.raises(parse_mod.ParseError) as ei:
        parse_mod.parse_file(src, client=_FakeClient(result=payload), **_parse_kwargs(tmp_path))
    assert ei.value.exit_code == 2
    assert "无 md 产物" in str(ei.value)


def test_parse_file_multiple_md_exit_2(tmp_path):
    src = tmp_path / "合成卷.pdf"
    src.write_bytes(b"%PDF-1.4 fake")
    payload = _zip_bytes({"合成卷/pipeline/合成卷.md": MD,
                          "合成卷/pipeline/合成卷-2.md": MD},
                         {"合成卷/pipeline/mineru4_合成卷.json": "{}"})
    with pytest.raises(parse_mod.ParseError) as ei:
        parse_mod.parse_file(src, client=_FakeClient(result=payload), **_parse_kwargs(tmp_path))
    assert ei.value.exit_code == 2
    assert "多份 md" in str(ei.value)


def test_pick_middle_json_prefers_docvortex4(tmp_path):
    extract = tmp_path / "x"
    (extract / "a").mkdir(parents=True)
    (extract / "a" / "卷_content_list.json").write_text("[]", encoding="utf-8")
    (extract / "a" / "mineru4_卷.json").write_text("{}", encoding="utf-8")
    path, kind = parse_mod.pick_middle_json(extract, "卷")
    assert kind == "docvortex4" and path.name == "mineru4_卷.json"


def test_pick_middle_json_multi_docvortex_exit_1(tmp_path):
    extract = tmp_path / "x"
    extract.mkdir()
    (extract / "mineru4_卷.json").write_text("{}", encoding="utf-8")
    (extract / "mineru4_卷-2.json").write_text("{}", encoding="utf-8")
    with pytest.raises(parse_mod.ParseError) as ei:
        parse_mod.pick_middle_json(extract, "卷")
    # SystemExit(str) 的语义 = exit 1（保留原 CLI 行为）
    assert ei.value.exit_code == 1


def test_pick_middle_json_none_exit_1(tmp_path):
    extract = tmp_path / "x"
    extract.mkdir()
    with pytest.raises(parse_mod.ParseError) as ei:
        parse_mod.pick_middle_json(extract, "卷")
    assert ei.value.exit_code == 1


def test_parse_cli_missing_file_exit_2(tmp_path):
    rc = _run_module("parse", "--file", str(tmp_path / "无.pdf"))
    assert rc.returncode == 2
    assert "文件不存在" in rc.stderr


def test_parse_cli_failure_exit_2_on_stderr(tmp_path, capsys, monkeypatch):
    src = tmp_path / "卷.pdf"
    src.write_bytes(b"%PDF-1.4 fake")

    def _boom(*_a, **_kw):
        raise parse_mod.ParseError("[fail-closed] 解析任务失败 status=failed")

    monkeypatch.setattr(parse_mod, "parse_file", _boom)
    rc = parse_mod.main(["--file", str(src)])
    out, err = capsys.readouterr()
    assert rc == 2 and "解析任务失败" in err
    assert "端点:" in out and "解析任务失败" not in out


def test_parse_cli_zero_chars_exit_3_on_stdout(tmp_path, capsys, monkeypatch):
    """md 零字符：exit 3，告警走 stdout（保留原 CLI 行为）。"""
    src = tmp_path / "卷.pdf"
    src.write_bytes(b"%PDF-1.4 fake")

    def _boom(*_a, **_kw):
        raise parse_mod.ParseError("[警告] md 零字符", exit_code=3, stream="stdout")

    monkeypatch.setattr(parse_mod, "parse_file", _boom)
    rc = parse_mod.main(["--file", str(src)])
    out, err = capsys.readouterr()
    assert rc == 3 and "零字符" in out and err == ""


# ---------------- review_pack ----------------

def _docvortex(pages_blocks):
    return {"schema": "docvortex.middle", "docs": [{"pages": [
        {"page_idx": idx, "blocks": blocks} for idx, blocks in enumerate(pages_blocks)
    ]}]}


def test_load_page_texts_docvortex(tmp_path):
    middle = tmp_path / "middle.json"
    middle.write_text(json.dumps(_docvortex([
        [{"type": "text", "content": [{"type": "text", "content": "申请人张三"}]},
         {"type": "table", "content": [{"type": "table_body", "content": "6222020200112345677 | 50000"},
                                       {"type": "table_caption", "content": "账户明细"}]}],
        [{"type": "image", "content": []}],
    ]), ensure_ascii=False), encoding="utf-8")
    pages, kind = review_mod.load_page_texts(middle)
    assert kind == "docvortex4"
    assert "张三" in "\n".join(pages[1])
    assert "6222020200112345677" in "\n".join(pages[1])
    assert "账户明细" in "\n".join(pages[1])
    assert pages[2] == ["[图片]"]


def test_load_page_texts_content_list_shapes(tmp_path):
    v2 = tmp_path / "v2.json"
    v2.write_text(json.dumps([[{"type": "text", "text": "第一页内容"}],
                              [{"type": "text", "text": "第二页内容"}]], ensure_ascii=False), encoding="utf-8")
    pages, kind = review_mod.load_page_texts(v2)
    assert kind == "content_list_v2" and "第一页内容" in "\n".join(pages[1])
    v1 = tmp_path / "v1.json"
    v1.write_text(json.dumps([{"type": "text", "text": "块A", "page_idx": 0},
                              {"type": "text", "text": "块B", "page_idx": 1}], ensure_ascii=False), encoding="utf-8")
    pages, kind = review_mod.load_page_texts(v1)
    assert kind == "content_list_v1" and "块A" in "\n".join(pages[1]) and "块B" in "\n".join(pages[2])


def _make_pdf(path: Path, pages: int) -> None:
    import fitz

    doc = fitz.open()
    for _ in range(pages):
        doc.new_page(width=595, height=842)
    doc.save(str(path))
    doc.close()


def _prepare_run(tmp_path, *, with_ledger=True, with_middle=True):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "原文.md").write_text(MD, encoding="utf-8")
    (run_dir / "测试卷-脱敏.md").write_text(MD.replace("张三", "张某1"), encoding="utf-8")
    if with_middle:
        (run_dir / "middle.json").write_text(json.dumps(_docvortex([
            [{"type": "text", "content": [{"type": "text", "content": MD}]}],
            [{"type": "text", "content": [{"type": "text", "content": "第二页 无敏感值"}]}],
        ]), ensure_ascii=False), encoding="utf-8")
    if with_ledger:
        (run_dir / "ledger.json").write_text(json.dumps(_ledger(_base_entries()), ensure_ascii=False),
                                             encoding="utf-8")
    return run_dir


def test_review_pack_end_to_end_function(tmp_path):
    pdf = tmp_path / "合成卷.pdf"
    _make_pdf(pdf, 2)
    run_dir = _prepare_run(tmp_path)
    meta = review_mod.build_review_pack(pdf, run_dir)
    review = run_dir / "review"
    assert meta["page_count"] == 2 and meta["page_text_available"] is True
    assert not meta["degraded"]
    p1 = review / "p001"
    assert (p1 / "raw.png").is_file()
    orig = (p1 / "original.txt").read_text(encoding="utf-8")
    red = (p1 / "redacted.txt").read_text(encoding="utf-8")
    assert "张三" in orig and "张某1" in red and "330102198804125512" not in red
    assert "￥50,000.00" in red  # keep 不动
    assert meta["pages"][0]["changed_ratio"] > 0
    assert meta["pages"][1]["changed_ratio"] == 0.0
    assert review_mod._ratio_changed("同文本", "同文本") == 0.0


def test_review_pack_cli_end_to_end(tmp_path):
    pdf = tmp_path / "合成卷.pdf"
    _make_pdf(pdf, 2)
    run_dir = _prepare_run(tmp_path)
    rc = _run_module("review_pack", "--pdf", str(pdf), "--run-dir", str(run_dir))
    assert rc.returncode == 0, rc.stdout + rc.stderr
    meta = json.loads((run_dir / "review" / "meta.json").read_text(encoding="utf-8"))
    assert meta["page_count"] == 2 and meta["page_text_available"] is True


def test_review_pack_degrades_without_page_map(tmp_path):
    pdf = tmp_path / "卷.pdf"
    _make_pdf(pdf, 1)
    run_dir = _prepare_run(tmp_path, with_middle=False)
    meta = review_mod.build_review_pack(pdf, run_dir)
    assert meta["degraded"] is True and "grep" in meta["degrade_note"]
    assert (run_dir / "review" / "脱敏-full.md").is_file()


def test_review_pack_requires_ledger(tmp_path, capsys):
    pdf = tmp_path / "卷.pdf"
    _make_pdf(pdf, 1)
    run_dir = _prepare_run(tmp_path, with_ledger=False)
    rc = review_mod.main(["--pdf", str(pdf), "--run-dir", str(run_dir)])
    assert rc == 2 and "ledger.json" in capsys.readouterr().err


def test_review_pack_missing_pdf_exit_2(tmp_path):
    run_dir = _prepare_run(tmp_path)
    with pytest.raises(review_mod.ReviewPackError) as ei:
        review_mod.build_review_pack(tmp_path / "无.pdf", run_dir)
    assert ei.value.exit_code == 2


def test_review_pack_without_redacted_md_exit_2(tmp_path):
    pdf = tmp_path / "卷.pdf"
    _make_pdf(pdf, 1)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(review_mod.ReviewPackError) as ei:
        review_mod.build_review_pack(pdf, run_dir)
    assert ei.value.exit_code == 2
    assert "脱敏.md" in str(ei.value)
