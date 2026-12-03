"""产品内一键还原（Issue#375 §3 还原双入口之一）：file_store 成品记录 → 原文 md。

双入口格局：
  * **产品内一键**（本模块）：任务结果页直取 file_store 成品记录的
    ``output_path``（脱敏 md）+ ``vl_md_meta.mapping_path``（映射表），服务端
    完成还原，免上传；
  * **上传式**（restore 页 / ``POST /vlmd/restore``）：skill 离线产物/外部映射用，
    契约不变保留。

引擎分流（按映射表文档形状，登记辅助裁决）：
  * 文档带 ``engine`` 键 → 映射表 v2，走 :func:`restore_service._load_mapping`
    严格 schema 校验（坏 JSON/缺 items/条目缺 original_text → MappingError 显式
    报错，绝不静默空还原）；
  * 文档无 ``engine`` 键 → local 引擎/历史 v1 形状，走 :func:`restore_service.
    normalize_mapping` 宽松路径，engine 记 ``"local"``（旧产物兼容不破坏）；
  * 记录声明 ``vl_md_meta.engine="skill"``（skill commit 登记，子任务 3）但映射
    表缺 ``engine`` 键 = 产物对不上/损坏 → 显式 MappingError（缺 engine 报错面）。

安全面（§3）：还原把原文带回用户面 → 调用方（API 层）必须审计；本模块只做
纯读取与计算，不落盘、不改 file_store、不写日志原文。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.services.restore_service import (
    Mapping,
    MappingError,
    _load_mapping,
    normalize_mapping,
    restore,
)


class RestoreArtifactMissing(Exception):
    """成品记录缺还原要件（未出稿 / 映射表或成品 md 文件缺失）——显式 404 面。"""


def restore_file_record(info: dict[str, Any]) -> dict[str, Any]:
    """file_store 成品记录 → 一键还原结果（不落盘；原文只在响应体中）。

    返回 ``{file_id, engine, spec_version, restored_md, restored_count,
    ambiguous, unknown, hits, parse_warnings}``。

    判定失败显式抛错（不静默）：
      * :class:`RestoreArtifactMissing` —— 记录缺 ``output_path``/``mapping_path``，
        或文件在磁盘上已缺失（未出稿/产物被清）；
      * :class:`~app.services.restore_service.MappingError` —— 映射表坏 JSON 或
        v2 schema 违例（人话错误 + 下一步动作，§4 错误表「还原坏映射表」行）。
    """
    if not isinstance(info, dict):
        raise RestoreArtifactMissing("成品记录缺失，无法还原")
    output_path = str(info.get("output_path") or "").strip()
    meta = info.get("vl_md_meta") if isinstance(info.get("vl_md_meta"), dict) else {}
    mapping_path = str((meta or {}).get("mapping_path") or "").strip()
    if not output_path or not mapping_path:
        raise RestoreArtifactMissing(
            "该文件没有供料产物（缺脱敏 md 或映射表），无法还原——请先完成脱敏出稿"
        )
    md_file = Path(output_path)
    map_file = Path(mapping_path)
    if not md_file.is_file() or not map_file.is_file():
        raise RestoreArtifactMissing(
            "还原产物文件缺失（成品 md 或映射表已不存在）——请重新出稿后再还原"
        )

    claimed_engine = str((meta or {}).get("engine") or "").strip()
    try:
        mapping_text = map_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise MappingError(f"映射表不可读：{exc}") from exc
    try:
        raw_doc = json.loads(mapping_text)
    except json.JSONDecodeError as exc:
        raise MappingError(
            f"映射表不是合法 JSON（{exc.msg}，第 {exc.lineno} 行）——"
            "请重新下载映射表，或重新出稿获取一份"
        ) from exc

    if isinstance(raw_doc, dict) and "engine" in raw_doc:
        mapping, v2meta = _load_mapping(raw_doc)
        engine = str(v2meta.get("engine") or "skill")
        spec_version = str(v2meta.get("spec_version") or "")
    elif claimed_engine == "skill":
        # skill 登记的映射表必须是 v2：缺 engine = 产物损坏/被换，绝不静默按旧格式硬还原
        raise MappingError(
            "成品登记为 skill 引擎，但映射表缺 engine 字段（不是 v2 映射表）——"
            "请重新下载映射表，或重新出稿"
        )
    else:
        mapping = normalize_mapping(raw_doc)
        engine, spec_version = "local", ""

    try:
        redacted_md = md_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise RestoreArtifactMissing(f"成品 md 不可读：{exc}") from exc

    result = restore(redacted_md, mapping)
    return {
        "file_id": str(info.get("file_id") or ""),
        "engine": engine,
        "spec_version": spec_version,
        "restored_md": result.restored_text,
        "restored_count": result.restored_count,
        "ambiguous": result.ambiguous,
        "unknown": result.unknown,
        "hits": result.hits,
        # Issue#402：span 回放处数与回退原因（0/None = 未声明 provenance 或历史映射表）
        "spans_used": result.spans_used,
        "fallback_reason": result.fallback_reason,
        "parse_warnings": mapping.parse_warnings,
        # 冷评审披露面：星号 mask 替换值是通用形态——若脱敏**前**文档中本就印刷
        # 同形态打码串（如引用打码文书的卷），字面还原会把原生串一并改写。仅凭
        # 脱敏 md + 映射表这点输入信息论上不可区分（forward 逐条计数不在还原契约
        # 输入里）。此计数 = 星号替换值被字面还原的总处数，前端/报告据此提示
        # **人工核对**，不得默认「逐字节=原文」。
        "mask_restored_count": _mask_literal_restored_count(
            redacted_md, result.restored_text, mapping
        ),
    }


def _mask_literal_restored_count(redacted: str, restored: str, mapping: Mapping) -> int:
    """星号替换值被字面还原的处数 = 还原前命中 − 还原后残留（残留=边界跳过未还原的）。"""
    total = 0
    for key in mapping.entries:
        if "*" not in key:
            continue
        before = redacted.count(key)
        after = restored.count(key)
        if before > after:
            total += before - after
    return total
