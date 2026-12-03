"""skill 离线逆操作（Issue#375 §3）：脱敏 md + 映射表/账本 → 原文 md。

还原双入口之「skill 离线」：skill 在产品外跑出的脱敏 md + ledger.json（或映射表
v2 ``_映射表_*.json``），用本脚本逆回原文 md——replacement→quote 精确逆替换。

纪律与 apply 方向（``ledger.py``）同源：
  * **fail-closed**：坏 JSON / 形状非法 / 条目缺 original(quote) 一律
    :class:`RestoreError` 显式报错（run-1「坏映射静默空还原」的镜像面在这里也不许有）；
  * **不猜**：多条不同原文撞同一替换值 → 显式 ambiguous、该处原样保留并计数，
    绝不替用户选一个原文写回（宁可不还原，不可损坏文本）；
  * **确定性**：全部替换值零命中 = 映射表与文档不配 → 显式失败不产出；个别零命中
    → 报告点名（zero_hit_ids），其余照常还原。
  * **披露面（冷评审阻断 2）**：星号 mask 替换值是通用形态——若脱敏**前**文档中
    本就印刷同形态打码串，字面还原会把原生串一并改写（仅凭脱敏 md+账本这一点
    输入信息论上不可区分）。报告带 ``mask_restored_count``，CLI 对该情形输出
    stderr 人工核对警示；不得以「逐字节=原文」作无条件承诺。

本模块与包内兄弟模块同约定：**只依赖标准库**，可独立于产品后端运行：

    python3 restore.py --md 原文-脱敏.md --mapping ledger.json --out 原文.md
    python3 restore.py --md 原文-脱敏.md --mapping 映射表.json --report report.json

退出码：0 成功；2 输入不可用（文件缺失/坏 JSON/形状非法/映射表与文档完全不配）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

__all__ = ["RestoreError", "load_pairs", "restore_redacted", "main"]


class RestoreError(Exception):
    """离线还原输入不可用（信息已逐条点名，不带原文值）。"""


def _parse_occurrences(occ: object) -> list[tuple[int, int]] | None:
    """occurrences 字段 → [(start, end)]；形状非法返回 None（调用方判 provenance 失效）。"""
    if not isinstance(occ, list) or not occ:
        return None
    spans: list[tuple[int, int]] = []
    for pair in occ:
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or any(isinstance(v, bool) or not isinstance(v, int) for v in pair)
            or pair[0] < 0
            or pair[0] >= pair[1]
        ):
            return None
        spans.append((int(pair[0]), int(pair[1])))
    return spans


def load_pairs(source_text: str) -> tuple[list[dict], dict]:
    """映射表/账本 JSON 文本 → 逆替换对列表 + 元数据。

    两种输入形状（按顶层键判别）：
      * 映射表 v2 ``{engine, spec_version, items:[{id, original_text, replacement,
        action, excluded, occurrences?}]}``（产品 commit 产物 ``_映射表_*.json``；
        Issue#402 起非保留条目可带 ``occurrences``、顶层带 ``md_sha256``）；
      * 账本 ``{ledger_version, spec_version, entries:[{id, quote, replacement,
        action}]}``（skill 离线跑的 ``ledger.json`` / ``ledger.confirmed.json``）。

    keep 条目（excluded / action=keep）未替换，无需还原，跳过；非保留条目缺
    original/replacement 是 schema 违例 → :class:`RestoreError` 显式报错。

    Issue#402 provenance：声明面 = 顶层 ``md_sha256`` 或任一非保留条目带
    ``occurrences``；声明了就必须全量合法（sha 在场 + 每个非保留条目带合法
    occurrences + 全局无重叠），否则 ``provenance_valid=False``——还原整卷回退
    值级 safe 并披露，绝不半信半疑部分回放。meta 携带
    ``{md_sha256, provenance_expected, provenance_valid, spans}``。
    """
    try:
        raw = json.loads(source_text)
    except json.JSONDecodeError as exc:
        raise RestoreError(
            f"映射表/账本不是合法 JSON（{exc.msg}，第 {exc.lineno} 行）——请重新导出"
        ) from exc
    if not isinstance(raw, dict):
        raise RestoreError(
            f"映射表/账本顶层必须是对象（得到 {type(raw).__name__}）"
        )
    spec_version = raw.get("spec_version")
    raw_sha = raw.get("md_sha256")
    sha_ok = isinstance(raw_sha, str) and raw_sha.strip() != ""
    meta = {
        "engine": str(raw.get("engine") or "skill"),
        "spec_version": spec_version.strip() if isinstance(spec_version, str) else "",
        "md_sha256": raw_sha.strip() if sha_ok else "",
        "provenance_expected": False,
        "provenance_valid": False,
        "spans": [],
    }
    if isinstance(raw.get("items"), list):
        items, original_key = raw["items"], "original_text"
    elif isinstance(raw.get("entries"), list):
        items, original_key = raw["entries"], "quote"
    else:
        raise RestoreError(
            "无法识别的映射表/账本形状（既无 items 数组也无 entries 数组）——"
            "请确认文件来自同一次脱敏的产物"
        )

    pairs: list[dict] = []
    for idx, item in enumerate(items):
        eid = str(item.get("id") or f"条目[{idx}]") if isinstance(item, dict) else f"条目[{idx}]"
        if not isinstance(item, dict):
            raise RestoreError(f"{eid} 必须是对象")
        action = str(item.get("action") or "")
        excluded = bool(item.get("excluded"))
        if excluded or action == "keep":
            continue  # 保留条目：原文仍在文档里，无需还原
        original = item.get(original_key)
        if not isinstance(original, str) or not original.strip():
            raise RestoreError(
                f"{eid} 缺 {original_key}（无原文可还原）——该映射表/账本已损坏，请重新导出"
            )
        replacement = item.get("replacement")
        if not isinstance(replacement, str) or not replacement.strip():
            raise RestoreError(f"{eid} 缺非空 replacement（非保留条目必须带替换值）")
        pairs.append({
            "id": eid,
            "original": original,
            "replacement": replacement,
            "action": action,
            "occurrences": _parse_occurrences(item.get("occurrences")),
        })

    # Issue#402 provenance 完整性裁决（声明了就必须全量合法）
    declared = sha_ok or any(p["occurrences"] is not None for p in pairs)
    if declared:
        meta["provenance_expected"] = True
        if not sha_ok:
            return pairs, meta  # 缺 sha：声明了但无效，回退值级
        flat: list[tuple[int, int, str, str]] = []
        for p in pairs:
            occ = p["occurrences"]
            if occ is None:
                return pairs, meta  # 部分条目缺 occurrences：无效，回退值级
            for s, e in occ:
                flat.append((s, e, p["original"], p["replacement"]))
        flat.sort(key=lambda x: (x[0], x[1]))
        deduped: list[tuple[int, int, str, str]] = []
        ok = True
        for s, e, o, r in flat:
            prev = deduped[-1] if deduped else None
            if prev is not None and (s, e) == (prev[0], prev[1]):
                # 同 quote 多条目声明去重；原文/替换值不一致 = 表内矛盾（门⑥ Important#3）
                if (o, r) != (prev[2], prev[3]):
                    ok = False
                    break
                continue
            if prev is not None and s < prev[1]:
                ok = False
                break  # span 重叠 = 表内矛盾，绝不部分回放
            deduped.append((s, e, o, r))
        # 注：与 restore_service._load_mapping 的四道裁决同构双实现，修订须同步改两处
        if ok:
            meta["provenance_valid"] = True
            meta["spans"] = deduped
    return pairs, meta


def restore_redacted(redacted_text: str, doc: object) -> dict:
    """脱敏文本 + 映射表/账本文档（dict 或 JSON 文本）→ 逆替换结果。

    单遍区间替换（先收集全部命中 span、最长优先、占用区间互斥），插入的原文不
    参与后续匹配——与 apply 方向的确定性一一对应。返回::

        {"restored_md", "restored_count", "ambiguous", "zero_hit_ids", "unknown_ids"}

    全部替换值零命中（映射表与文档不配）→ :class:`RestoreError`；个别零命中 →
    ``zero_hit_ids`` 点名继续。
    """
    if isinstance(doc, str):
        pairs, meta = load_pairs(doc)
    elif isinstance(doc, dict):
        pairs, meta = load_pairs(json.dumps(doc, ensure_ascii=False))
    else:
        raise RestoreError("映射表/账本文档必须是 dict 或 JSON 文本")

    # ⓪ Issue#402 span 回放优先路径：provenance 完整时逐 span 内容校验（该处文本
    # == 该条目 replacement）全过才按位回放——一对多在 span 粒度消失（每 span 唯一
    # 条目），零猜测精确还原；任一失配/声明无效 → 整卷回退下方值级 safe 并披露。
    fallback_reason: str | None = None
    if meta.get("provenance_expected"):
        if not meta.get("provenance_valid"):
            fallback_reason = "provenance_invalid"
        else:
            spans = meta["spans"]
            if spans and all(redacted_text[s:e] == r for s, e, _o, r in spans):
                out: list[str] = []
                prev = 0
                mask_hits = sum(1 for s, e, _o, r in spans if "*" in r)
                for s, e, original, _r in spans:
                    out.append(redacted_text[prev:s])
                    out.append(original)
                    prev = e
                out.append(redacted_text[prev:])
                return {
                    "restored_md": "".join(out),
                    "restored_count": len(spans),
                    "ambiguous": [],
                    "zero_hit_ids": [],
                    "mask_restored_count": mask_hits,
                    "spans_used": len(spans),
                    "fallback_reason": None,
                }
            fallback_reason = "span_mismatch"

    live = [p for p in pairs if p["replacement"] != p["original"]]
    # 撞替换值检测：同 replacement 不同 original → 歧义，整组放弃（不猜）
    by_rep: dict[str, set[str]] = {}
    for p in live:
        by_rep.setdefault(p["replacement"], set()).add(p["original"])
    ambiguous = sorted(rep for rep, originals in by_rep.items() if len(originals) > 1)
    usable = [p for p in live if p["replacement"] not in set(ambiguous)]
    # 同 replacement 同 original 去重（同值两账本条目合一对）
    seen: set[str] = set()
    deduped: list[dict] = []
    for p in sorted(usable, key=lambda x: len(x["replacement"]), reverse=True):
        if p["replacement"] in seen:
            continue
        seen.add(p["replacement"])
        deduped.append(p)

    if redacted_text:
        occupied: set[int] = set()
        spans: list[tuple[int, int, str]] = []
        zero_hit: list[str] = []
        mask_hits = 0
        for p in deduped:
            rep, original = p["replacement"], p["original"]
            star_mask = "*" in rep
            start = 0
            hit = 0
            while True:
                i = redacted_text.find(rep, start)
                if i == -1:
                    break
                j = i + len(rep)
                if any(pos in occupied for pos in range(i, j)):
                    start = i + 1
                    continue
                spans.append((i, j, original))
                for pos in range(i, j):
                    occupied.add(pos)
                start = j
                hit += 1
            if hit == 0:
                zero_hit.append(p["id"])
            elif star_mask:
                mask_hits += hit
        out: list[str] = []
        prev = 0
        for start, end, repl in sorted(spans, key=lambda x: x[0]):
            out.append(redacted_text[prev:start])
            out.append(repl)
            prev = end
        out.append(redacted_text[prev:])
        restored = "".join(out)
        count = len(spans)
    else:
        restored, count, zero_hit, mask_hits = redacted_text, 0, [p["id"] for p in deduped], 0

    # 0 处还原且文档里也没有任何撞值替换值在 ⇒ 映射表与文档不配（拿错文件）；
    # 撞值替换值在文档中出现则说明配得上（只是该处无法唯一归位），不否决整卷。
    contested_present = any(rep in redacted_text for rep in ambiguous)
    if live and count == 0 and not contested_present:
        raise RestoreError(
            "映射表/账本与该文档不匹配（替换值 0 处命中）——请确认 md 与映射表"
            "来自同一次脱敏"
        )
    return {
        "restored_md": restored,
        "restored_count": count,
        "ambiguous": ambiguous,
        "zero_hit_ids": zero_hit,
        # 冷评审披露面：星号 mask 替换值是通用形态——若脱敏**前**文档中本就印刷
        # 同形态打码串，字面还原会把原生串一并改写（仅凭脱敏 md+账本不可区分）。
        # 该计数供 CLI/报告提示人工核对，不得默认「逐字节=原文」。
        "mask_restored_count": mask_hits,
        # Issue#402：span 路径未走成时的机读回退原因（值级路径结果仍完整返回）
        "spans_used": 0,
        "fallback_reason": fallback_reason,
    }


def restore_file(md_path: Path, mapping_path: Path, out_path: Path | None = None) -> dict:
    """CLI 核心：文件 → 文件（out 缺省不落盘，文本随报告返回）。"""
    md_path = Path(md_path)
    mapping_path = Path(mapping_path)
    if not md_path.is_file():
        raise RestoreError(f"md 不存在: {md_path}")
    if not mapping_path.is_file():
        raise RestoreError(f"映射表/账本不存在: {mapping_path}")
    redacted = md_path.read_text(encoding="utf-8")
    report = restore_redacted(redacted, mapping_path.read_text(encoding="utf-8"))
    if out_path is not None:
        try:
            Path(out_path).write_text(report["restored_md"], encoding="utf-8")
        except OSError as exc:
            raise RestoreError(f"还原输出不可写 {out_path}: {exc}") from exc
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="脱敏 md 逆还原（replacement→原文，fail-closed）")
    ap.add_argument("--md", required=True, help="脱敏 md（apply_ledger / commit 产物）")
    ap.add_argument("--mapping", required=True, help="映射表 v2 JSON 或 ledger.json（账本）")
    ap.add_argument("--out", help="还原原文输出路径（缺省写 stdout）")
    ap.add_argument("--report", help="还原报告输出路径（JSON，含 ambiguous/zero_hit 审计清单）；缺省不写")
    args = ap.parse_args(argv)

    try:
        report = restore_file(Path(args.md), Path(args.mapping),
                              Path(args.out) if args.out else None)
    except RestoreError as exc:
        print(f"[fail-closed] {exc}", file=sys.stderr)
        return 2

    if args.out:
        n_zero = len(report["zero_hit_ids"])
        print(
            f"OK 原文 md: {args.out}（{report['restored_count']} 处替换已逆还原"
            f"{'，' + str(n_zero) + ' 条零命中：' + '、'.join(report['zero_hit_ids']) if n_zero else ''}）"
        )
        for rep in report["ambiguous"]:
            print(f"  ⚠ 替换值 {rep!r} 对应多条不同原文，无法唯一归位——该处保留原样，请人工核对")
        if report.get("fallback_reason"):
            print(
                f"  ⚠ provenance 回退（{report['fallback_reason']}）——已按值级 safe 策略还原，"
                "一对多处保留原样（计入 ambiguous）",
                file=sys.stderr,
            )
        if report.get("mask_restored_count"):
            print(
                f"  ⚠ 星号打码值已按字面还原 {report['mask_restored_count']} 处：若脱敏前的文档中"
                "本就印有同形态打码串（如引用打码文书的卷），会被一并还原——请人工核对还原结果",
                file=sys.stderr,
            )
    else:
        sys.stdout.write(report["restored_md"])
        if report.get("mask_restored_count"):
            print(
                f"[mask] 星号打码值已按字面还原 {report['mask_restored_count']} 处；"
                "若脱敏前的文档中本就印有同形态打码串，会被一并还原——请人工核对",
                file=sys.stderr,
            )
    if args.report:
        try:
            Path(args.report).write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"[fail-closed] 还原报告不可写 {args.report}: {exc}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
