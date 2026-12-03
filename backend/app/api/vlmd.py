"""还原工具 API(Issue#70/#50 T7):POST /api/v1/vlmd/restore。

出入参均为真实姓名级敏感数据,挂 require_auth(评审 A9,与既有敏感路由一致)。

Issue#375 §3:映射表 v2（带 ``engine`` 键）走严格 schema 校验（坏文档显式 422，
不再静默空映射）；无 engine 键的旧格式（local 引擎/历史 v1/扁平反查）沿用宽松
归一，兼容不破坏。响应新增 ``engine`` 数据位（前端按引擎给不同承诺，文案另落）。
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.auth import require_auth
from app.services.restore_service import (
    VALID_POLICIES,
    Mapping,
    MappingError,
    _load_mapping,
    normalize_mapping,
    restore,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class RestoreBody(BaseModel):
    text: str = Field(..., description="含占位符/化名的脱敏文本(Agent 结论等任意文本)")
    mapping: dict = Field(..., description="映射表 JSON(#66 产物,兼容新旧/退化格式;v2 严格校验)")
    policy: str = Field(default="safe", description="一对多策略:safe(默认,保留+候选)/first(取首条)")


class AmbiguousItem(BaseModel):
    key: str
    candidates: list[str]
    reason: str | None = None


class RestoreResponse(BaseModel):
    restored_text: str
    restored_count: int
    ambiguous: list[AmbiguousItem]
    unknown: list[str]
    hits: dict
    parse_warnings: list[str]
    # Issue#375 engine 数据位：v2 映射表带引擎名（如 "skill"），旧格式=None。
    # 前端按引擎给不同承诺（skill=全可逆；local=仅化名可逆），文案在前端子任务落。
    engine: str | None = None
    # Issue#402：span 回放处数与回退原因（None/0 = 未声明 provenance 或历史映射表）。
    # 与一键还原（agent-md）/restore_md.py 报告同一机读披露契约——回退在此通道可见，
    # 不静默（验收方案 ①5 硬约束）。
    spans_used: int | None = None
    fallback_reason: str | None = None


@router.post("/vlmd/restore", response_model=RestoreResponse)
async def restore_text(body: RestoreBody, owner_id: str = Depends(require_auth)):
    parse_warnings: list[str]
    engine: str | None
    if "engine" in body.mapping:
        # v2 文档：严格 schema 校验（坏 JSON 不会到这——pydantic 已拒非对象；
        # 缺 items/条目缺 original_text 等违例在这里显式 422）
        try:
            mapping_doc, meta = _load_mapping(body.mapping)
        except MappingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        mapping: Mapping = mapping_doc
        parse_warnings = mapping.parse_warnings
        engine = str(meta.get("engine") or "")
    else:
        mapping = normalize_mapping(body.mapping)
        parse_warnings = mapping.parse_warnings
        engine = None
    if body.policy not in VALID_POLICIES:
        raise HTTPException(status_code=400, detail=f"policy 必须是 {VALID_POLICIES} 之一")
    result = restore(body.text, mapping, policy=body.policy)
    return RestoreResponse(
        restored_text=result.restored_text,
        restored_count=result.restored_count,
        ambiguous=[AmbiguousItem(**a) for a in result.ambiguous],
        unknown=result.unknown,
        hits=result.hits,
        parse_warnings=parse_warnings,
        engine=engine,
        spans_used=result.spans_used,
        fallback_reason=result.fallback_reason,
    )
