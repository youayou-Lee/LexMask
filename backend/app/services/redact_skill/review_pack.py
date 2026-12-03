"""redaction-execute 三件套之验收复核包（第⑤步）—— md 三件套 → patrol 式逐页对照包。

Issue#375 子任务 1：由私有仓 ``scripts/redact-skill/package_review.py`` vendor 进主仓并库化。
判定口径（脚本不判 PII、不判该不该打，判定全交 AI）与降级行为逐条保留。

搬运工层（同 redaction-patrol 纪律）：
  对每页产 raw.png（PyMuPDF 渲原卷）+ original.txt（middle.json 块文本）+
  redacted.txt（同页文本按账本应用替换）+ meta.json（逐页变化率导航）。
  AI 复核 = 逐页看图找敏感值 → 在 redacted.txt 里核该值是否按规范处理。
  判定口径沿用 redaction-patrol（漏打/误打/搁置四象限）。

middle.json 支持三种形状（MinerU 3.x/4.x）：
  docvortex.middle 4.x：dict(schema=docvortex.middle) 或 docs 列表 → pages(page_idx) → blocks
  v2 content_list：页嵌套列表（外层 list = 页序）
  v1 content_list：扁平块列表，块带 page_idx
无 middle.json / 形状不可识别 → 降级：只渲染页图 + 拷贝全文两份 md，meta 显式标注
（AI 用 grep 对照复核，不是静默假绿）。

注：redacted.txt 是「块文本级」替换投影，供核值用；成品逐字节以 <stem>-脱敏.md 为准。

库化用法（不 print、不 sys.exit；失败抛 ``ReviewPackError``）：
  from app.services.redact_skill.review_pack import build_review_pack
  meta = build_review_pack(pdf_path, run_dir, dpi=110)

CLI 用法（保留原 ``__main__`` 行为）：
  python3 -m app.services.redact_skill.review_pack --pdf <原卷pdf> --run-dir <源目录>/<卷名> [--dpi 110]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import fitz  # PyMuPDF

from app.services.redact_skill.ledger import LedgerError, apply_replacements, load_ledger, validate_ledger

_IMAGE_TYPES = {"image"}


class ReviewPackError(Exception):
    """fail-closed 失败；``exit_code`` 保留原 CLI 的退出码语义（均为 2）。"""

    def __init__(self, message: str, exit_code: int = 2):
        super().__init__(message)
        self.exit_code = exit_code


def _parts_text(content) -> tuple[list[str], str | None, dict[str, list[str]]]:
    """4.x 块 content 归一：(text 段, table_body, extras)。与后端 adapter 同口径的简化版。"""
    texts: list[str] = []
    table_body: str | None = None
    extras: dict[str, list[str]] = {}
    if isinstance(content, str):
        if content.strip():
            texts.append(content)
        return texts, table_body, extras
    if not isinstance(content, list):
        return texts, table_body, extras
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        pval = part.get("content")
        if ptype == "text":
            if isinstance(pval, str) and pval.strip():
                texts.append(pval)
        elif ptype == "table_body":
            if isinstance(pval, str) and pval.strip():
                table_body = pval
        elif ptype in ("table_caption", "table_footnote", "image_footnote"):
            if isinstance(pval, str) and pval.strip():
                extras.setdefault(str(ptype), []).append(pval.strip())
            elif isinstance(pval, list):
                joined = " ".join(
                    x.get("content", "") for x in pval if isinstance(x, dict)
                ).strip()
                if joined:
                    extras.setdefault(str(ptype), []).append(joined)
    return texts, table_body, extras


def _block_text(block: dict) -> str:
    """单块 → 评审用文本（text 段/表格正文/表名脚注/图片占位）。"""
    btype = str(block.get("type") or "unknown")
    if btype in _IMAGE_TYPES:
        return "[图片]"
    content = block.get("content")
    if isinstance(content, (str, list)) or content is None:
        texts, table_body, extras = _parts_text(content)
    else:
        texts, table_body, extras = [], None, {}
    # 3.x/v1 形态：text / table_body 直接在块上
    if not texts and isinstance(block.get("text"), str) and block["text"].strip():
        texts.append(block["text"])
    if table_body is None and isinstance(block.get("table_body"), str) and block["table_body"].strip():
        table_body = block["table_body"]
    for key in ("table_caption", "table_footnote", "image_footnote"):
        val = block.get(key)
        if isinstance(val, str) and val.strip():
            extras.setdefault(key, []).append(val.strip())
    parts: list[str] = []
    if extras.get("table_caption"):
        parts.append(" | ".join(extras["table_caption"]))
    if table_body:
        parts.append(table_body)
    if extras.get("table_footnote"):
        parts.append(" | ".join(extras["table_footnote"]))
    parts.extend(texts)
    if extras.get("image_footnote"):
        parts.append(" | ".join(extras["image_footnote"]))
    return "\n".join(p for p in parts if p)


def load_page_texts(middle_path: Path) -> tuple[dict[int, list[str]], str] | None:
    """middle.json → {页号(1-based): [块文本]}。形状不可识别返回 None（降级路径）。"""
    try:
        raw = json.loads(Path(middle_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    pages: dict[int, list[str]] = {}

    def add_page(page_idx, blocks):
        try:
            pno = int(page_idx) + 1
        except (TypeError, ValueError):
            pno = 1
        for b in blocks if isinstance(blocks, list) else []:
            if isinstance(b, dict):
                t = _block_text(b)
                if t.strip():
                    pages.setdefault(pno, []).append(t)

    def walk_doc(doc):
        if not isinstance(doc, dict):
            return
        for page in doc.get("pages") or []:
            if isinstance(page, dict):
                add_page(page.get("page_idx"), page.get("blocks"))

    if isinstance(raw, dict) and raw.get("schema") == "docvortex.middle":
        # 单 doc（pages 直挂）或 docs 列表两种落法都接
        if raw.get("pages"):
            walk_doc(raw)
        for doc in raw.get("docs") or []:
            walk_doc(doc)
        return (pages, "docvortex4") if pages else None
    if isinstance(raw, list) and raw and isinstance(raw[0], dict) and raw[0].get("schema") == "docvortex.middle":
        for doc in raw:
            walk_doc(doc)
        return (pages, "docvortex4") if pages else None
    # v2：外层 list = 页嵌套（每元素为该页块列表或 {blocks:...}）
    if isinstance(raw, list) and raw and isinstance(raw[0], (list, dict)):
        first = raw[0]
        if isinstance(first, dict) and ("page_idx" in first or "text" in first or "type" in first):
            # 可能是 v1 扁平块（带 page_idx）而非页嵌套
            if "page_idx" in first:
                for b in raw:
                    if isinstance(b, dict):
                        t = _block_text(b)
                        if t.strip():
                            pages.setdefault(int(b.get("page_idx") or 0) + 1, []).append(t)
                return (pages, "content_list_v1") if pages else None
        for idx, page in enumerate(raw):
            blocks = page.get("blocks") if isinstance(page, dict) else page
            add_page(idx, blocks)
        return (pages, "content_list_v2") if pages else None
    return None


def _ratio_changed(orig: str, red: str) -> float:
    """逐页变化率（0=未动；导航信号，同 patrol page_diff 的文本版）。"""
    import difflib

    if orig == red:
        return 0.0
    sm = difflib.SequenceMatcher(a=orig, b=red, autojunk=False)
    return round(1.0 - sm.ratio(), 4)


def _split_product_pages(text: str) -> dict[int, str] | None:
    """产物 md 按页标记切分 → {页号: 该页产物文本}；无页标记返回 None（降级）。"""
    import re

    marks = list(re.finditer(r"<!--\s*page (\d+) of \d+\s*-->", text))
    if not marks:
        return None
    pages: dict[int, str] = {}
    for i, m in enumerate(marks):
        pno = int(m.group(1))
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        pages[pno] = text[m.end():end].strip()
    return pages


def build_review_pack(pdf_path: Path, run_dir: Path, dpi: int = 110) -> dict:
    """库化入口：md 三件套 + 原卷 → 逐页复核包，返回 ``meta.json`` 的内容 dict。

    失败（原卷缺失 / 无 -脱敏.md / 无 ledger.json / 账本校验不过）一律抛
    ``ReviewPackError``，绝不产出半成品 meta。
    """
    run_dir = Path(run_dir)
    pdf_path = Path(pdf_path)
    if not pdf_path.is_file():
        raise ReviewPackError(f"原卷不存在: {pdf_path}")

    mds = sorted(p for p in run_dir.glob("*-脱敏.md") if not p.name.endswith("原文.md"))
    if not mds:
        raise ReviewPackError(
            f"[fail-closed] run 目录无 <stem>-脱敏.md（先跑 apply_ledger.py）: {run_dir}"
        )
    redacted_md = mds[0]
    stem = redacted_md.name[: -len("-脱敏.md")]
    orig_md = run_dir / "原文.md"
    ledger_path = run_dir / "ledger.json"
    if not ledger_path.is_file():
        raise ReviewPackError(
            f"[fail-closed] 无 ledger.json（账本是改文与复核的共同凭据）: {ledger_path}"
        )

    try:
        ledger = load_ledger(ledger_path)
        errors, _warnings, _ = validate_ledger(ledger)
    except LedgerError as exc:
        raise ReviewPackError(f"[fail-closed] {exc}") from exc
    if errors:
        raise ReviewPackError(f"[fail-closed] 账本校验不过（先修账本）: {errors}")

    review_dir = run_dir / "review"
    review_dir.mkdir(exist_ok=True)

    page_texts = None
    kind = "unavailable"
    middle = run_dir / "middle.json"
    if middle.is_file():
        loaded = load_page_texts(middle)
        if loaded:
            page_texts, kind = loaded

    redacted_full = redacted_md.read_text(encoding="utf-8")
    product_pages = _split_product_pages(redacted_full)

    doc = fitz.open(pdf_path)
    meta_pages: list[dict] = []
    for pno in range(1, doc.page_count + 1):
        pdir = review_dir / f"p{pno:03d}"
        pdir.mkdir(exist_ok=True)
        pix = doc[pno - 1].get_pixmap(dpi=dpi)
        pix.save(pdir / "raw.png")
        # Issue#401 原件锚：raw.png（原件页图）× product_page.txt（产物该页文本）并列，
        # 复核判官/用户逐页对照（「原件有而产物无」的人工判读素材）
        if product_pages is not None:
            (pdir / "product_page.txt").write_text(
                product_pages.get(pno, ""), encoding="utf-8"
            )
        if page_texts:
            orig_text = "\n".join(page_texts.get(pno, []))
            red_text, _ = apply_replacements(orig_text, ledger["entries"])
            (pdir / "original.txt").write_text(orig_text, encoding="utf-8")
            (pdir / "redacted.txt").write_text(red_text, encoding="utf-8")
            meta_pages.append({
                "page": pno,
                "changed_ratio": _ratio_changed(orig_text, red_text),
                "ledger_entries": [
                    e.get("id") for e in ledger["entries"] if e.get("page") == pno
                ],
            })
        else:
            meta_pages.append({"page": pno, "changed_ratio": None, "ledger_entries": []})
    doc.close()

    # Issue#401「原件有而产物无」页级机器判据：原件页有实质文本而产物页为空/缺失。
    # （块级/图内内容的判读属 AI 判官与人工复核——机读面给页清单，披露走理由枚举。）
    missing_pages: list[int] = []
    if page_texts and product_pages is not None:
        missing_pages = sorted(
            p for p, blocks in page_texts.items()
            if any(b.strip() for b in blocks) and not product_pages.get(p, "").strip()
        )

    if page_texts:
        (review_dir / "原文-blocktext.md").write_text(
            "\n\n".join(
                f"<!-- 第 {p} 页 -->\n" + "\n".join(page_texts.get(p, []))
                for p in range(1, (max(page_texts) if page_texts else 0) + 1)
                if page_texts.get(p)
            ),
            encoding="utf-8",
        )
    else:
        # 降级：无页映射 → 拷全文两份，AI 用 grep 对照（显式降级，不是静默）
        if orig_md.is_file():
            (review_dir / "原文-full.md").write_text(orig_md.read_text(encoding="utf-8"), encoding="utf-8")
        (review_dir / "脱敏-full.md").write_text(redacted_md.read_text(encoding="utf-8"), encoding="utf-8")

    report_path = run_dir / f"{stem}-apply-report.json"
    apply_report = None
    if report_path.is_file():
        try:
            apply_report = json.loads(report_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass

    meta = {
        "source_pdf": pdf_path.name,
        "page_count": len(meta_pages),
        "middle_json_kind": kind,
        "page_text_available": bool(page_texts),
        "ledger_entries": len(ledger["entries"]),
        # Issue#401 验收锚：主判据=原件 vs 产物（raw.png × product_page.txt 逐页对照）；
        # OCR 前后对照（original.txt × redacted.txt）保留为第二判据。
        "source_anchor": "original",
        "product_page_source": "aligned" if stem != "原文" else "ocr",
        "product_page_available": product_pages is not None,
        "missing_pages": missing_pages,
        "apply_report": apply_report,
        "degraded": not bool(page_texts),
        "degrade_note": (
            "无页映射：逐页文本缺失，请逐页看 raw.png 后在 脱敏-full.md 里 grep 值核对"
            if not page_texts else ""
        ),
        "pages": meta_pages,
        "note": "redacted.txt 是块文本级替换投影（核值用）；成品逐字节以 -脱敏.md 为准",
    }
    (review_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="md 三件套 → 逐页复核包（第⑤步）")
    ap.add_argument("--pdf", required=True, help="原卷 PDF（渲染页图用）")
    ap.add_argument("--run-dir", required=True, help="run 目录（含 原文.md/脱敏md/ledger.json/middle.json）")
    ap.add_argument("--dpi", type=int, default=110)
    args = ap.parse_args(argv)

    try:
        meta = build_review_pack(Path(args.pdf), Path(args.run_dir), dpi=args.dpi)
    except ReviewPackError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code

    n_changed = sum(1 for p in meta["pages"] if p["changed_ratio"])
    review_dir = Path(args.run_dir) / "review"
    print(f"OK 复核包: {review_dir}（{meta['page_count']} 页；middle={meta['middle_json_kind']}；"
          f"有替换的页 {n_changed}；账本 {meta['ledger_entries']} 条）")
    if meta["degraded"]:
        print(f"  ⚠ 降级模式：{meta['degrade_note']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
