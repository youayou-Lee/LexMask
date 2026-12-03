"""redaction-execute 三件套之改文程序（账本 + 结构化 md → 三件套，fail-closed）。

Issue#375 子任务 1：由私有仓 ``scripts/redact-skill/apply_ledger.py`` vendor 进主仓并库化。
判定逻辑与 fail-closed 行为逐条保留（12 项校验见《账本格式契约》，测试逐条钉住）。

设计（Issue #360 MVP 方案）：模型不直接改文。AI 的自主性约束在「先列账本」上；
本程序按账本对 md 执行确定性替换，机器强制《脱敏规范》的可程序化判据：
  - 引文必须逐字命中（找不到 = 账本与文本不符，中止并列清单）
  - mask 等长 + 含星号（保长度保对齐，表格不塌）
  - 实体一致（同 quote 同替换值；替换值撞其他引文 = 拒绝）
  - 引文互为子串 = 拒绝（替换顺序歧义）
任何违反 → LedgerError（CLI 下 exit 2）并逐条点名，绝不静默放行。

产物（落在 md 同目录）：
  <stem>-脱敏.md          替换后的结构化 md（产品一）
  <stem>-映射表.md        原文→替换值对照（产品二；含 PII 仅限本地，绝不出门）
  <stem>-保留清单.md      keep 条目 + 零接触口径声明（产品三）
  <stem>-apply-report.json  机读运行报告（条数/命中数/警告/provenance，供审计与回填）；
                            provenance = 脱敏 md 坐标系逐出现 span 表 + 成品 sha256
                            （Issue#402，映射表 v2 内嵌 → 还原按位回放，一对多精确还原）

库化用法（供 agent_runtime / restore 等复用，不 print、不 sys.exit）：
  from app.services.redact_skill.ledger import apply_ledger
  report = apply_ledger(md_path, ledger_path, out_dir=None)   # 失败抛 LedgerError

CLI 用法（保留原 ``__main__`` 行为与 exit code）：
  python3 -m app.services.redact_skill.ledger --md <dir/x.md> --ledger <dir/ledger.json> [--out-dir DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

LEDGER_VERSION = "1.0"
ALLOWED_ACTIONS = ("mask", "pseudonym", "describe", "keep")
# 参与替换/校验/一致性/provenance 的动作面（Issue#401：describe=图块文字说明条目）
LIVE_ACTIONS = ("mask", "pseudonym", "describe")
# 图块占位符形态（describe 条目的 quote 必须是它——产物 md 原位文字说明）
IMAGE_PLACEHOLDER_RE = re.compile(r"^!\[[^\]]*\]\((?:doc:|images/|data:)[^)]*\)$")
# 《脱敏规范》类型表（与规范「类型条文」一一对应；兜底 [类型N] 单独校验）
SPEC_TYPES = {
    "身份证", "银行卡", "账号", "人名", "机构", "案号", "统一社会信用代码",
    "住址", "联系方式", "其他证件号",
}
FALLBACK_TYPE_RE = re.compile(r"^\[类型\d+\]$")
# pseudonym 的约定俗成形态：人名=姓+某+序号（张某1），机构=某+类别+序号（某银行1）。
# 不匹配 = 警告（非阻断）
PSEUDONYM_STYLE_RE = re.compile(r"^([\u4e00-\u9fff]某\d*|某[\u4e00-\u9fff]+\d*)$")

MASK_HINT = "引文必须从 md 逐字复制（不带 markdown 标记、全角半角照抄），凭记忆/改写都是错"


class LedgerError(Exception):
    """fail-closed 校验失败（信息已逐条点名）。"""


def load_ledger(path: Path) -> dict:
    """读账本 + 契约级基本校验（顶层形状/必填字段/枚举值）。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LedgerError(f"账本不可读 {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LedgerError(f"账本不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LedgerError("账本顶层必须是对象（不可是裸数组），见《账本格式契约》")
    for key in ("ledger_version", "spec_version", "source_file", "entries"):
        if key not in data:
            raise LedgerError(f"账本缺必填顶层字段: {key}")
    if data.get("ledger_version") != LEDGER_VERSION:
        raise LedgerError(
            f"ledger_version={data.get('ledger_version')!r} 与本程序支持的 {LEDGER_VERSION} 不符"
        )
    if not isinstance(data["entries"], list):
        raise LedgerError("entries 必须是数组（空数组=全卷无敏感值，合法）")
    return data


def _entry_errors(entries: list[dict]) -> list[str]:
    """逐条契约校验，返回错误列表（空=过）。"""
    errors: list[str] = []
    ids: set[str] = set()
    for i, e in enumerate(entries):
        tag = f"entries[{i}]"
        if not isinstance(e, dict):
            errors.append(f"{tag}: 必须是对象")
            continue
        eid = e.get("id")
        if not isinstance(eid, str) or not eid:
            errors.append(f"{tag}: 缺 id")
        elif eid in ids:
            errors.append(f"{tag}: id 重复 {eid!r}")
        else:
            ids.add(eid)
        quote = e.get("quote")
        if not isinstance(quote, str) or not quote.strip():
            errors.append(f"{eid or tag}: quote 必须是非空原文引用")
        page = e.get("page")
        if not isinstance(page, int) or isinstance(page, bool) or page < 1:
            errors.append(f"{eid or tag}: page 必须是 1-based 整数")
        pages = e.get("pages")
        if pages is not None and (
            not isinstance(pages, list)
            or any(not isinstance(p, int) or isinstance(p, bool) or p < 1 for p in pages)
        ):
            errors.append(f"{eid or tag}: pages 必须是 1-based 整数数组")
        if not isinstance(e.get("location"), str) or not e["location"].strip():
            errors.append(f"{eid or tag}: location 必填（审计定位提示）")
        if not isinstance(e.get("note"), str) or not e["note"].strip():
            errors.append(f"{eid or tag}: note 必填（判定理由是审计凭据本体）")
        etype = e.get("type")
        if not isinstance(etype, str) or not (
            etype in SPEC_TYPES or FALLBACK_TYPE_RE.match(etype)
        ):
            errors.append(
                f"{eid or tag}: type={etype!r} 不在《脱敏规范》类型表内且不符合 [类型N] 兜底格式"
            )
        action = e.get("action")
        if action not in ALLOWED_ACTIONS:
            errors.append(f"{eid or tag}: action={action!r} 只允许 {ALLOWED_ACTIONS}")
            continue
        rep = e.get("replacement")
        if action == "keep":
            if rep is not None:
                errors.append(f"{eid or tag}: action=keep 时 replacement 必须为 null（得到 {rep!r}）")
            continue
        if not isinstance(rep, str) or not rep:
            errors.append(f"{eid or tag}: action={action} 时 replacement 必填")
            continue
        if rep == quote:
            errors.append(f"{eid or tag}: replacement 等于原文（等于没改）")
        if action == "describe":
            if not (isinstance(quote, str) and IMAGE_PLACEHOLDER_RE.fullmatch(quote)):
                errors.append(
                    f"{eid or tag}: describe 条目的 quote 必须是图块占位符形态"
                    "（![](doc:…/images:/data:…) 原样整行）——正文脱敏请用 mask/pseudonym"
                )
        if action == "mask":
            if quote and rep and len(rep) != len(quote):
                errors.append(
                    f"{eid or tag}: mask 必须等长（quote {len(quote)} 字符 vs replacement {len(rep)} 字符），"
                    "规范总则 3：星号填充不变字符数"
                )
            if "*" not in rep:
                errors.append(f"{eid or tag}: mask 的 replacement 必含星号（星号填充）")
    return errors


def _consistency_errors(entries: list[dict]) -> tuple[list[str], list[str]]:
    """跨条目一致性：引文重叠 / 同引文不同值 / 替换值撞引文 / pseudonym 风格警告。"""
    errors: list[str] = []
    warnings: list[str] = []
    live = [e for e in entries if isinstance(e, dict) and e.get("action") in LIVE_ACTIONS]
    quotes: dict[str, dict] = {}
    for e in live:
        q = e.get("quote")
        if not isinstance(q, str) or not q:
            continue
        key = (e["action"], e.get("replacement"))
        prev = quotes.get(q)
        if prev is None:
            quotes[q] = e
        else:
            if (prev.get("replacement"), prev.get("action")) != (key[1], key[0]):
                errors.append(
                    f"同一 quote {q[:20]!r}… 出现在 {prev.get('id')} 与 {e.get('id')} 但替换值不同"
                    "（实体一致，规范总则 4）——同一值只允许一个处理"
                )
    # 引文互为子串（两个方向都查）→ 替换顺序歧义，直接拒绝
    qlist = sorted(quotes, key=len, reverse=True)
    for i, a in enumerate(qlist):
        for b in qlist[i + 1:]:
            if a == b:
                continue
            if b in a or a in b:
                lo, hi = (b, a) if len(b) <= len(a) else (a, b)
                errors.append(
                    f"引文互为子串：{lo[:20]!r}（{quotes[lo].get('id')}）⊂ {hi[:20]!r}"
                    f"（{quotes[hi].get('id')}）——替换顺序歧义。只留最长引文，或改短引文使其"
                    "带上上下文（如带前后各 2 字）不再嵌套"
                )
    # 替换值撞其他引文：先替换长的会把短引文写进成品再被改坏
    for e in live:
        rep = e.get("replacement")
        if not isinstance(rep, str):
            continue
        for q, other in quotes.items():
            if other.get("id") != e.get("id") and q and q in rep:
                errors.append(
                    f"{e.get('id')} 的替换值 {rep!r} 包含另一条引文 {q!r}（{other.get('id')}）"
                    "——替换后会被再次改写。换一个替换值"
                )
    # 同一原文值出现在两条不同 quote（如全角/半角、带不带空格）给了不同替换值 → 警告
    for e in live:
        if e.get("action") == "pseudonym" and isinstance(e.get("replacement"), str):
            if not PSEUDONYM_STYLE_RE.match(e["replacement"]):
                warnings.append(
                    f"{e.get('id')} pseudonym 值 {e['replacement']!r} 非「某X/某Xn」约定形态"
                    "——编造值出局（规范总则 2），如确有理由请在 note 说明"
                )
    return errors, warnings


def _find_near_misses(quote: str, text: str) -> list[str]:
    """quote 未逐字命中时，给空白差异的疑似命中提示（帮助修账本，仍 fail-closed）。"""
    if not quote or not text:
        return []
    pattern = r"\s*".join(re.escape(ch) for ch in quote if not ch.isspace())
    if not pattern:
        return []
    hits = re.findall(pattern, text)
    return list(dict.fromkeys(hits))[:3]


def validate_ledger(data: dict, md_text: str | None = None) -> tuple[list[str], list[str], dict[str, int]]:
    """全量校验。返回 (errors, warnings, 每条引文的命中次数)。

    md_text 传入时额外做逐字命中检查（找不到 = fail-closed，附空白差异疑似命中提示）。
    """
    entries = data["entries"]
    errors = _entry_errors(entries)
    warnings: list[str] = []
    counts: dict[str, int] = {}
    if not errors:
        cons_errors, warnings = _consistency_errors(entries)
        errors.extend(cons_errors)
    if md_text is not None and not errors:
        # Issue#401 图块覆盖闸（spec>=2.2 起生效）：md 里每条图块占位符整行都必须
        # 被某个 describe 条目逐字引用——图块必看图、必有原位文字说明（AC1 承重判据）。
        # spec<2.2 的历史账本不追溯（改判重跑零回归）。
        try:
            _spec_ver = float(str(data.get("spec_version") or "0"))
        except ValueError:
            _spec_ver = 0.0
        if _spec_ver >= 2.2:
            covered = {
                str(e.get("quote") or "").strip() for e in entries
                if isinstance(e, dict) and e.get("action") == "describe"
            }
            seen_lines: set[str] = set()
            for line in md_text.splitlines():
                line = line.strip()
                if line in seen_lines or not IMAGE_PLACEHOLDER_RE.fullmatch(line):
                    continue
                seen_lines.add(line)
                if line not in covered:
                    errors.append(
                        f"图块占位符未被账本覆盖（缺 describe 条目）：{line[:60]!r}…——"
                        "图块必看图（Issue#401），原位写内容说明；确属范围外的在 note 说明并另行处理"
                    )
        for e in entries:
            if not isinstance(e, dict) or e.get("action") not in LIVE_ACTIONS:
                continue
            q = e.get("quote")
            if not isinstance(q, str) or not q:
                continue
            n = md_text.count(q)
            counts[e.get("id") or q] = n
            if n == 0:
                hint = _find_near_misses(q, md_text)
                msg = f"{e.get('id')} 引文 {q[:30]!r} 在 md 中逐字零命中——{MASK_HINT}"
                if hint:
                    msg += f"；疑似（空白差异）存在：{hint!r}"
                errors.append(msg)
    return errors, warnings, counts


def apply_replacements(text: str, entries: list[dict]) -> tuple[str, list[dict]]:
    """按账本对 text 做确定性替换。调用前必须先 validate_ledger 通过。

    返回 (新文本, [{id, quote, replacement, action, occurrences}])。keep 条目不改动。
    最长引文先替换（校验已排除互为子串的引文，顺序无歧义）。
    """
    live = sorted(
        (e for e in entries if isinstance(e, dict) and e.get("action") in LIVE_ACTIONS),
        key=lambda e: len(e.get("quote") or ""),
        reverse=True,
    )
    out = text
    applied: list[dict] = []
    for e in live:
        q = e["quote"]
        rep = e["replacement"]
        n = out.count(q)
        if n:
            out = out.replace(q, rep)
        applied.append({
            "id": e.get("id"),
            "quote": q,
            "replacement": rep,
            "action": e["action"],
            "occurrences": n,
        })
    return out, applied


def _live_sorted(entries: list[dict]) -> list[dict]:
    """与 apply_replacements 同一过滤与排序（最长引文优先）。"""
    return sorted(
        (e for e in entries if isinstance(e, dict) and e.get("action") in LIVE_ACTIONS),
        key=lambda e: len(e.get("quote") or ""),
        reverse=True,
    )


def _resolve_replacement_spans(text: str, entries: list[dict]) -> list[tuple[int, int, list[str], str]]:
    """原文坐标系的替换 span 收集（贪心最左最长，重叠时先占位者胜）。

    返回 [(start, end, entry_ids, replacement)]。同一 quote 被多条目声明（校验只
    允许同替换值的重复声明）时归属**全部**声明条目——与 str.replace 逐条顺序语义
    一致（先到条目完成替换，后到条目 occurrences=0），provenance 对两者都给同一
    span 集，保证映射表 v2 每个非保留条目都有 occurrences（还原侧完整性校验不误判）。
    """
    quotes: dict[str, tuple[list[str], str]] = {}
    for e in _live_sorted(entries):
        q = e.get("quote")
        if isinstance(q, str) and q:
            eid = str(e.get("id") or "")
            rep = str(e.get("replacement") or "")
            if q in quotes:
                quotes[q][0].append(eid)
            else:
                quotes[q] = ([eid], rep)
    raw: list[tuple[int, int, list[str], str]] = []
    for q, (eids, rep) in quotes.items():
        start = 0
        while True:
            i = text.find(q, start)
            if i == -1:
                break
            raw.append((i, i + len(q), eids, rep))
            start = i + len(q)
    raw.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    resolved: list[tuple[int, int, list[str], str]] = []
    last_end = -1
    for s, e, eids, rep in raw:
        if s < last_end:
            continue  # 与已接受 span 重叠：先占位者胜（病态重叠由对账门兜底判 None）
        resolved.append((s, e, eids, rep))
        last_end = e
    return resolved


def compute_provenance(text: str, entries: list[dict], redacted: str) -> dict | None:
    """替换 provenance（Issue#402）：脱敏 md 坐标系的逐出现 span 表 + 成品 sha256。

    对账门：按 span 表模拟出的成品必须与实际替换产物**逐字节一致**才返回
    provenance（不一致 = 病态引文重叠等模拟外的边角，返回 None——映射表退化为
    无 provenance，还原侧走既有值级 safe 路径，绝不带上错位的 span 表）。

    返回 ``{"md_sha256": ..., "items": {entry_id: {"occurrences": [[start, end], ...]}}}``
    或 None。坐标为 **脱敏 md 坐标系**（还原输入即脱敏 md，逐 span 内容校验用）。
    """
    spans = _resolve_replacement_spans(text, entries)
    out: list[str] = []
    prov: dict[str, list[list[int]]] = {}
    prev = 0
    shift = 0
    for s, e, eids, rep in spans:
        out.append(text[prev:s])
        out.append(rep)
        prev = e
        rs = s + shift
        for eid in eids:
            prov.setdefault(eid, []).append([rs, rs + len(rep)])
        shift += len(rep) - (e - s)
    out.append(text[prev:])
    if "".join(out) != redacted:
        return None
    return {
        "md_sha256": hashlib.sha256(redacted.encode("utf-8")).hexdigest(),
        "items": {eid: {"occurrences": occs} for eid, occs in prov.items()},
    }


def _render_mapping_md(data: dict, applied: list[dict]) -> str:
    """映射表（产品二）：原文→替换值对照。含 PII，仅限本地。"""
    occ = {a["id"]: a["occurrences"] for a in applied}
    rows = []
    for e in data["entries"]:
        if e.get("action") == "keep":
            continue
        rows.append(
            f"| {e.get('id')} | {e.get('page')} | {e.get('type')} | `{e.get('quote')}` "
            f"| `{e.get('replacement')}` | {e.get('action')} | {occ.get(e.get('id'), 0)} "
            f"| {e.get('note', '')} |"
        )
    head = (
        f"# 映射表 — {data.get('source_file', '')}\n\n"
        f"> ⚠️ 本表含原文（PII）。**仅限本地私有体系，绝不外发、绝不入公开仓。**\n"
        f"> 规范版本：{data.get('spec_version')} · 账本版本：{data.get('ledger_version')}\n\n"
        "| id | 页 | 类型 | 原文 | 替换值 | 动作 | 出现次数 | 备注 |\n"
        "|---|---|---|---|---|---|---|---|\n"
    )
    if not rows:
        return head.replace("| id | 页 | 类型 | 原文 | 替换值 | 动作 | 出现次数 | 备注 |\n"
                            "|---|---|---|---|---|---|---|---|\n", "") + "\n（无替换项）\n"
    return head + "\n".join(rows) + "\n"


def _render_retention_md(data: dict) -> str:
    """保留清单（产品三）：keep 条目 + 零接触口径声明。"""
    keeps = [e for e in data["entries"] if e.get("action") == "keep"]
    lines = [
        f"# 保留清单 — {data.get('source_file', '')}",
        "",
        "## 口径声明",
        "",
        "按《脱敏规范》总则 5（只脱「是谁」，不脱「发生了什么」）：以下类别全卷零接触，",
        "未逐条列出——金额、日期、行为、层级词（转入/支出/借/还）、案由、诉讼请求等事实层信息。",
        "",
        "## 显式保留项（账本记录，含判定理由）",
        "",
        "| id | 页 | 类型 | 原文 | 理由 |",
        "|---|---|---|---|---|",
    ]
    for e in keeps:
        lines.append(f"| {e.get('id')} | {e.get('page')} | {e.get('type')} | `{e.get('quote')}` | {e.get('note', '')} |")
    if not keeps:
        lines.append("| — | — | — | — | （无显式保留项） |")
    return "\n".join(lines) + "\n"


def apply_ledger(md_path: Path, ledger_path: Path, out_dir: Path | None = None) -> dict:
    """库化入口：账本 + md → 三件套 + 运行报告。

    校验不过（含账本不可读/形状非法/逐字零命中）一律抛 ``LedgerError``，绝不产出任何文件。
    成功返回运行报告 dict（含 ``outputs`` 四个产物路径），不 print、不 ``sys.exit``。
    """
    md_path = Path(md_path)
    ledger_path = Path(ledger_path)
    if not md_path.is_file():
        raise LedgerError(f"md 不存在: {md_path}")
    out_dir = Path(out_dir) if out_dir else md_path.parent

    text = md_path.read_text(encoding="utf-8")
    data = load_ledger(ledger_path)
    errors, warnings, _counts = validate_ledger(data, text)
    if errors:
        raise LedgerError(
            f"账本校验 {len(errors)} 项不过，中止（未产出任何文件）：\n"
            + "\n".join(f"  - {msg}" for msg in errors)
        )

    redacted, applied = apply_replacements(text, data["entries"])
    provenance = compute_provenance(text, data["entries"], redacted)
    if provenance is None:
        warnings.append(
            "provenance 不可用（替换模拟与产物不一致，病态引文重叠）——映射表退化为值级还原"
        )
    stem = md_path.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    out_md = out_dir / f"{stem}-脱敏.md"
    out_map = out_dir / f"{stem}-映射表.md"
    out_keep = out_dir / f"{stem}-保留清单.md"
    out_report = out_dir / f"{stem}-apply-report.json"
    out_md.write_text(redacted, encoding="utf-8")
    out_map.write_text(_render_mapping_md(data, applied), encoding="utf-8")
    out_keep.write_text(_render_retention_md(data), encoding="utf-8")

    report = {
        "ledger_version": data["ledger_version"],
        "spec_version": data["spec_version"],
        "source_file": data["source_file"],
        "md_chars_in": len(text),
        "md_chars_out": len(redacted),
        "entries_total": len(data["entries"]),
        "replacements": applied,
        "keep_entries": sum(1 for e in data["entries"] if e.get("action") == "keep"),
        "warnings": warnings,
        "zero_missed_quotes": all(a["occurrences"] > 0 for a in applied) if applied else True,
        # Issue#402 逐出现 provenance（脱敏 md 坐标系 span 表 + 成品 sha256）；
        # None = 病态重叠等对账门未过，映射表不带 spans（还原走值级 safe 路径）
        "provenance": provenance,
        "outputs": {
            "md": str(out_md),
            "mapping": str(out_map),
            "retention": str(out_keep),
            "report": str(out_report),
        },
    }
    out_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if not report["zero_missed_quotes"]:
        raise LedgerError("存在零命中引文（不应到达此处）")
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="账本 + md → 三件套（fail-closed）")
    ap.add_argument("--md", required=True, help="结构化 md（MinerU 产物）")
    ap.add_argument("--ledger", required=True, help="ledger.json（账本格式契约）")
    ap.add_argument("--out-dir", help="产物目录（默认与 md 同目录）")
    args = ap.parse_args(argv)

    md_path = Path(args.md)
    if not md_path.is_file():
        print(f"md 不存在: {md_path}", file=sys.stderr)
        return 2

    try:
        report = apply_ledger(md_path, Path(args.ledger),
                              Path(args.out_dir) if args.out_dir else None)
    except LedgerError as exc:
        print(f"[fail-closed] {exc}", file=sys.stderr)
        return 2

    out = report["outputs"]
    n_rep = sum(a["occurrences"] for a in report["replacements"])
    print(f"OK 脱敏 md: {out['md']}")
    print(f"OK 映射表 : {out['mapping']}（{len(report['replacements'])} 条替换值 / {n_rep} 处替换）")
    print(f"OK 保留清单: {out['retention']}（{report['keep_entries']} 条显式保留）")
    for w in report["warnings"]:
        print(f"  ⚠ {w}")
    print(f"OK 运行报告: {out['report']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
