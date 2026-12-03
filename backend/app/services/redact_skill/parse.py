"""redaction-execute 三件套之解析客户端（第①步）—— 调 MinerU sidecar，产物落 run 目录。

Issue#375 子任务 1：由私有仓 ``scripts/redact-skill/mineru_parse.py`` vendor 进主仓并库化。
端点三级可配、fail-closed 行为、CLI exit code（0 成功 / 2 失败 / 3 md 零字符）逐条保留。

契约与后端 mineru_parse_client.py 同源（Task 0 实测口径）：
  POST /tasks (multipart, backend=pipeline, response_format_zip=true,
               return_md/return_content_list/return_images=true) → 202 {"task_id"}
  GET  /tasks/{id} → status ∈ {pending, processing, completed, failed}（终态只看字面值）
  GET  /tasks/{id}/result → zip（<stem>/<parse_method>/<stem>.md + mineru4_*.json 或
                             *_content_list*.json + images/）
任务结果保留 24h；failed 取件 409；未知 id 404。

端点可配置（Issue #360：本地 standard / 云实例 / remote parse 三选）：
  1. base_url 参数 / --base-url（最高优先）
  2. 环境变量 REDSKILL_MINERU_BASE_URL
  3. 同目录 redact_config.json 的 mineru_base_url（默认 http://127.0.0.1:16581）
  云实例地址/隧道：用前读私有仓 docs/deploy/SSH-云实例信息.md，不写死在任何文件里。
  mineru.net 官方 remote parse：走 mineru CLI --remote 或官方 API（token 同样只从私有
  deploy 文档取），产物放 run 目录后流程完全相同——本模块暂只封装 HTTP 端点。

run 目录布局（全流程约定；默认与源文件同级，产物跟着源卷走）：
  <源文件所在目录>/<卷名>/
    parse_result.zip   原始 zip（溯源）
    原文.md            MinerU 结构化 md（第①步产物，账本引用的唯一文本源）
    middle.json        页映射 json（4.x docvortex.middle 或 3.x content_list）
    ledger.json        第②步 AI 账本
    <stem>-脱敏.md 等  第③步三件套 + 运行报告
    review/            第⑤步复核包（review_pack.py 产）

库化用法（不 print、不 sys.exit；失败抛 ``ParseError``，``exit_code`` 即原 CLI 语义）：
  from app.services.redact_skill.parse import parse_file
  summary = parse_file(src, name="卷名", base_url=None, out_root=None)

CLI 用法（保留原 ``__main__`` 行为）：
  python3 -m app.services.redact_skill.parse --file <pdf> [--name 卷名] [--base-url URL] [--timeout 1800]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:16581"
DONE = {"completed"}
FAILED = {"failed"}
_CONFIG_NAME = "redact_config.json"


class ParseError(Exception):
    """fail-closed 失败；``exit_code`` 保留原 CLI 的退出码语义（2 失败 / 3 md 零字符 / 1 形状不可用）。

    ``stream`` 保留原 CLI 的输出流（md 零字符的告警走 stdout，其余失败走 stderr）。
    """

    def __init__(self, message: str, exit_code: int = 2, stream: str = "stderr"):
        super().__init__(message)
        self.exit_code = exit_code
        self.stream = stream


def resolve_base_url(cli_value: str | None, config_path: Path | None = None) -> str:
    """端点三级解析：CLI 参数 > 环境变量 > 同目录 redact_config.json > 默认本地 standard。"""
    if cli_value:
        return cli_value.rstrip("/")
    env = os.environ.get("REDSKILL_MINERU_BASE_URL")
    if env:
        return env.rstrip("/")
    cfg = Path(config_path) if config_path else Path(__file__).resolve().parent / _CONFIG_NAME
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if data.get("mineru_base_url"):
                return str(data["mineru_base_url"]).rstrip("/")
        except (json.JSONDecodeError, OSError):
            pass
    return DEFAULT_BASE_URL


def resolve_run_dir(src: Path, name: str | None = None, out_root: Path | None = None) -> Path:
    """run 目录 = <out_root 或源文件所在目录>/<name 或文件 stem>。"""
    src = Path(src)
    root = Path(out_root) if out_root else src.parent
    return root / (name or src.stem)


def pick_middle_json(extract_dir: Path, stem: str) -> tuple[Path, str]:
    """从解包目录挑页映射 json：4.x mineru4_* 优先，其次 content_list。

    形状不可用（多份/零份）一律 ``ParseError``；``exit_code=1`` 保留原 ``SystemExit(str)`` 语义。
    """
    candidates: list[tuple[str, Path]] = []
    for p in Path(extract_dir).rglob("*.json"):
        name = p.name.lower()
        if name.endswith(f"{stem.lower()}.json") or "_content_list" in name or "mineru4" in name:
            kind = "docvortex4" if "mineru4" in name else ("content_list" if "_content_list" in name else "other")
            candidates.append((kind, p))
    if not candidates:
        raise ParseError(
            "[fail-closed] zip 内未找到任何页映射 json（mineru4_* / *_content_list*）", exit_code=1
        )
    docv = [p for k, p in candidates if k == "docvortex4"]
    if docv:
        if len(docv) > 1:
            raise ParseError(
                f"[fail-closed] zip 内有 {len(docv)} 份 mineru4 json（多窗口产物）。"
                "小样本（≤10 页）应只有一份——请确认解析档位/页数；多窗口合并是后端 #231 的事，"
                "MVP skill 不擅自合并",
                exit_code=1,
            )
        return docv[0], "docvortex4"
    cl = [p for k, p in candidates if k == "content_list"]
    if cl:
        if len(cl) > 1:
            names = [p.name for p in cl]
            raise ParseError(
                f"[fail-closed] 多份 content_list（{names}）——MVP 不擅自挑选，请人工确认", exit_code=1
            )
        return cl[0], "content_list"
    raise ParseError(
        "[fail-closed] 页映射 json 形状不可识别：" + str([p.name for _, p in candidates]), exit_code=1
    )


def _extract_and_write(src: Path, base: str, run_dir: Path, content: bytes) -> dict:
    """解包 zip → 原文.md + middle.json + parse-summary.json，返回 summary。"""
    zip_path = run_dir / "parse_result.zip"
    zip_path.write_bytes(content)
    extract_dir = run_dir / "zip_extracted"
    extract_dir.mkdir(exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(extract_dir)

    mds = sorted(extract_dir.rglob("*.md"))
    if not mds:
        raise ParseError("[fail-closed] zip 内无 md 产物")
    if len(mds) > 1:
        raise ParseError(
            f"[fail-closed] 多份 md（{[str(m) for m in mds]}）——MVP 取最长者前请人工确认"
        )
    stem = mds[0].stem
    (run_dir / "原文.md").write_bytes(mds[0].read_bytes())
    middle, kind = pick_middle_json(extract_dir, stem)
    (run_dir / "middle.json").write_bytes(middle.read_bytes())

    md_text = (run_dir / "原文.md").read_text(encoding="utf-8")
    # parse-summary.json 逐键保持原状（只这 5 键）；库化调用方额外拿到的路径信息只在返回值里给。
    summary = {
        "source_file": src.name,
        "mineru_base_url": base,
        "middle_json_kind": kind,
        "md_chars": len(md_text),
        "md_nonws_chars": sum(1 for ch in md_text if not ch.isspace()),
    }
    (run_dir / "parse-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        **summary,
        "middle_source_name": middle.name,
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        "middle_path": str(run_dir / "middle.json"),
        "zip_path": str(zip_path),
    }


def render_page_images(src: Path, run_dir: Path, dpi: int = 150) -> dict:
    """源卷逐页渲染 page_images/pNNN.png（Issue#401 原件对齐输入，VLM 逐页看图用）。

    * PDF：逐页渲染；**源卷缺失或任一页渲染失败 → ParseError 显式失败**
      （Issue#401 设计 D6：禁静默回落纯 OCR 流）。
    * 非 PDF（doc/docx 等，fitz 不适用）：返回 ``{"rendered": False, "reason":
      "non_pdf"}``——调用方必须把降级**显式落事件**（禁静默），账本官按纯 OCR 口径
      跑（格式支持是 #196 既有契约，不因原件对齐倒退）。
    """
    import fitz  # 延迟导入：非渲染路径不背 PyMuPDF 依赖

    src = Path(src)
    if src.suffix.lower() != ".pdf":
        return {"rendered": False, "reason": "non_pdf", "page_images": []}
    if not src.is_file():
        raise ParseError(f"[fail-closed] 源卷缺失，无法渲染页图（原件对齐输入）：{src}")
    out_dir = Path(run_dir) / "page_images"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ParseError(f"[fail-closed] 页图目录不可建：{exc!r}") from exc
    try:
        doc = fitz.open(src)
    except Exception as exc:
        raise ParseError(f"[fail-closed] 源卷打不开（渲染页图失败）：{exc!r}") from exc
    names: list[str] = []
    try:
        for i, page in enumerate(doc, start=1):
            out = out_dir / f"p{i:03d}.png"
            try:
                page.get_pixmap(dpi=dpi).save(str(out))
            except Exception as exc:
                raise ParseError(f"[fail-closed] 第 {i} 页渲染页图失败：{exc!r}") from exc
            names.append(str(out))
    finally:
        doc.close()
    return {"rendered": True, "reason": None, "page_images": names}


def _run_http(src: Path, base: str, run_dir: Path, timeout: float, poll_interval: float,
              client, sleep, on_task_id=None) -> dict:
    """提交 → 轮询 → 取件 → 落盘（client 由调用方注入，便于测试且不打真网络）。"""
    data = {
        "backend": "pipeline",
        "response_format_zip": "true",
        "return_md": "true",
        "return_content_list": "true",
        "return_images": "true",
    }
    try:
        r = client.post(f"{base}/tasks", data=data,
                        files={"files": (src.name, src.read_bytes(), "application/pdf")})
    except httpx.HTTPError as exc:
        raise ParseError(f"[fail-closed] MinerU 端点不可达 {base}: {exc!r}") from exc
    if r.status_code not in (200, 202):
        raise ParseError(f"[fail-closed] 提交失败 HTTP {r.status_code}: {r.text[:200]}")
    task_id = r.json().get("task_id")
    if not task_id:
        raise ParseError(f"[fail-closed] 响应无 task_id: {r.text[:200]}")
    if on_task_id is not None:
        on_task_id(task_id)

    deadline = time.monotonic() + timeout
    status = None
    while time.monotonic() < deadline:
        s = client.get(f"{base}/tasks/{task_id}")
        if s.status_code != 200:
            raise ParseError(f"[fail-closed] 轮询异常 HTTP {s.status_code}: {s.text[:150]}")
        status = s.json().get("status")
        if status in DONE or status in FAILED:
            break
        sleep(poll_interval)
    if status is None:
        raise ParseError("[fail-closed] 超时未得到终态")
    if status in FAILED:
        raise ParseError(f"[fail-closed] 解析任务失败 status={status}")

    zr = client.get(f"{base}/tasks/{task_id}/result")
    if zr.status_code != 200 or not zr.content:
        raise ParseError(f"[fail-closed] 取结果失败 HTTP {zr.status_code}")

    summary = _extract_and_write(src, base, run_dir, zr.content)
    if summary["md_nonws_chars"] == 0:
        err = ParseError(
            "[警告] md 零字符——MinerU 能力边界（如图片型 PDF 零转写），fail-closed 口径："
            "不进第②步，先向用户说明",
            exit_code=3,
            stream="stdout",
        )
        err.summary = summary  # CLI 侧据此补打 OK 行，保持旧版 stdout 逐字节一致
        raise err
    return summary


def parse_file(src: Path, *, name: str | None = None, base_url: str | None = None,
               out_root: Path | None = None, run_dir: Path | None = None,
               timeout: float = 1800, poll_interval: float = 3.0,
               client=None, sleep=None, on_task_id=None) -> dict:
    """库化入口：解析一个文件，产物落 run 目录，返回 summary dict。

    ``client`` 可注入（需实现 ``post(url, data=, files=)`` / ``get(url)``），默认建
    ``httpx.Client``；``sleep`` 可注入；``on_task_id`` 为拿到 task_id 时的回调（CLI 用它保留
    ``task_id:`` 输出行）。失败抛 ``ParseError``（``exit_code`` 即原 CLI 退出码）。
    """
    src = Path(src)
    if not src.is_file():
        raise ParseError(f"文件不存在: {src}")
    base = resolve_base_url(base_url)
    run_dir = Path(run_dir) if run_dir else resolve_run_dir(src, name, out_root)
    run_dir.mkdir(parents=True, exist_ok=True)
    sleep = sleep or time.sleep
    if client is not None:
        return _run_http(src, base, run_dir, timeout, poll_interval, client, sleep, on_task_id)
    with httpx.Client(timeout=120.0, trust_env=False) as c:
        return _run_http(src, base, run_dir, timeout, poll_interval, c, sleep, on_task_id)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MinerU 解析（第①步）")
    ap.add_argument("--file", required=True, help="待解析文件（pdf/doc 等）")
    ap.add_argument("--name", help="卷名（run 目录名，默认文件 stem）")
    ap.add_argument("--base-url", help="MinerU 端点（默认 env/config/127.0.0.1:16581）")
    ap.add_argument("--out-root", help="run 目录根（默认源文件所在目录，即产物与源卷同级）")
    ap.add_argument("--timeout", type=int, default=1800, help="整体超时秒")
    ap.add_argument("--poll-interval", type=float, default=3.0)
    args = ap.parse_args(argv)

    src = Path(args.file)
    if not src.is_file():
        print(f"文件不存在: {src}", file=sys.stderr)
        return 2
    base = resolve_base_url(args.base_url)
    out_root = Path(args.out_root) if args.out_root else src.parent
    run_dir = resolve_run_dir(src, args.name, out_root)
    print(f"端点: {base}  run 目录: {run_dir}")

    try:
        summary = parse_file(src, name=args.name, base_url=base, out_root=out_root,
                             run_dir=run_dir, timeout=args.timeout, poll_interval=args.poll_interval,
                             on_task_id=lambda tid: print(f"task_id: {tid}"))
    except ParseError as exc:
        summary = getattr(exc, "summary", None)
        if summary is not None:  # 零字符路径：旧版先打 OK 行再告警，保持 stdout 逐字节一致
            print(f"OK 原文.md: {summary['md_path']}（{summary['md_chars']} 字符，非空白 {summary['md_nonws_chars']}）")
            print(f"OK middle.json: {summary['middle_json_kind']} ← {summary['middle_source_name']}")
        print(str(exc), file=sys.stderr if exc.stream == "stderr" else sys.stdout)
        return exc.exit_code

    print(f"OK 原文.md: {summary['md_path']}（{summary['md_chars']} 字符，非空白 {summary['md_nonws_chars']}）")
    print(f"OK middle.json: {summary['middle_json_kind']} ← {summary['middle_source_name']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
