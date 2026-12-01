"""
HaS (Hide And Seek) 本地匿名化模型服务
基于 xuanwulab/HaS_Text_0209_0.6B_Q4（GGUF：HaS_Text_0209_0.6B_Q4_K_M.gguf）
通过 llama.cpp OpenAI 兼容接口调用

功能：
1. NER 敏感实体识别
2. 结构化语义标签匿名化
3. 指代消解（同一实体用相同ID）
4. 支持信息还原
"""

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

from app.core.gpu_inference_gate import shared_gpu_inference_slot
from app.models.schemas import Entity
from app.models.type_mapping import canonical_type_id
from app.services.has_client import HaSClient, _record_ner_metrics

# 类型别名，兼容 EntityTypeConfig 和 CustomEntityType
EntityTypeConfig = Any

# 估算类型批次 token 成本：约每 2 个字符折算 1 个 token
_NER_CHARS_PER_TOKEN = 2
# 每个中文类型名在请求中的固定 token 开销
_NER_TOKENS_PER_TYPE = 8
# 单批次目标 token 预算的最小下限（防呆：env 误配过小也不低于千级——
# Owner 裁定：128 太小，预算按 8k 级跑）
_NER_MIN_TARGET_TOKENS = 1024

# Issue #23 轴A：类型语义分组映射（canonical type id -> 组标签）。
# G1 人员/组织、G2 标识号码（数字保真一票否决区）、G3 时空描述。
# 设计依据 docs/issue-23-ner-batch-inference.md §2.1：语义聚类保留组内
# 消歧上下文 + 输出 token 均衡（整页 9 类 200~300 token -> 每组 60~100）。
# 未命中的类型（自定义/扩展勾选）一律落入兜底批，不与固定组混合。
_NER_SEMANTIC_TYPE_GROUPS: dict[str, str] = {
    "PERSON": "g1", "INSTITUTION_NAME": "g1",
    "ID_CARD": "g2", "PASSPORT": "g2", "PHONE": "g2", "BANK_CARD": "g2", "EMAIL": "g2",
    "ADDRESS": "g3", "DATE": "g3",
}
_NER_SEMANTIC_GROUP_ORDER = ("g1", "g2", "g3")


class HaSService:
    """HaS NER 服务 - 用于混合 NER 架构"""

    BUILTIN_TYPE_GUIDANCE: dict[str, dict[str, Any]] = {
        "ADDRESS": {
            "description": "具体地点、住所地、道路、路口、交汇处、事故地点、办公地点。",
            "examples": ["南山区深南大道与科苑路交汇处", "广东省深圳市南山区科技园", "某某路88号"],
        },
        "BIRTH_DATE": {
            "description": "自然人的出生日期或生日；带“出生/生日/出生日期”的年月日属于此类，不属于年龄。",
            "examples": ["1985年7月15日出生", "出生日期：1992-10-05", "生日1992/10/05"],
        },
        "AGE": {
            "description": (
                "自然人的年龄属性（多少岁、多少周岁，与特定自然人绑定）。"
                "法律条件短语不是年龄实体，不要识别：未满/已满/年满X周岁、X岁以上/以下；"
                "也不要识别出生日期。"
            ),
            "examples": ["35岁", "41周岁", "52岁"],
        },
    }

    def __init__(self, base_url: str | None = None):
        self.client = HaSClient(base_url=base_url)

    def is_available(self) -> bool:
        """检查 HaS 服务是否可用"""
        return self.client.is_available()

    def _convert_entity_types_to_chinese(
        self,
        entity_types: list[EntityTypeConfig]
    ) -> list[str]:
        """将实体类型配置转换为 HaS 需要的中文类型列表"""
        # 勾选什么查什么: the item's user-facing name IS the model query —
        # no registry translation (the enumerated id→label mapping silently
        # diverged from the checklist and can never be complete).
        chinese_types = []
        seen = set()
        for et in entity_types:
            chinese_type = str(getattr(et, "name", "") or "").strip() or str(getattr(et, "id", "") or "")
            if chinese_type and chinese_type not in seen:
                seen.add(chinese_type)
                chinese_types.append(chinese_type)
        return chinese_types

    @staticmethod
    def _call_client_ner_checked(
        client: Any,
        text: str,
        chinese_types: list[str],
        guidance: list[dict[str, Any]],
    ) -> tuple[dict[str, list[str]], bool]:
        """调 client 的 NER，并拿到「本次解析是否成功」的显式标志（Issue#108 ⑥）。

        `has_client.ner()` 把 HTTP 错/超时/不可解析全吞成 `{}`，与「模型合法地答
        没有实体」同形，写侧不能拿它当成功判据（评审 C1/C2）。优先走
        `ner_checked()`；测试替身/旧 client 没有该口时退回 `ner()` 并**保守报
        ok=False**（宁可不写全类型键，也不把未确认结果固化成 TTL 命中）。
        """
        checked = getattr(client, "ner_checked", None)
        if callable(checked):
            return checked(text, chinese_types, type_guidance=guidance)
        return client.ner(text, chinese_types, type_guidance=guidance), False

    def _convert_entity_types_to_guidance(
        self,
        entity_types: list[EntityTypeConfig],
    ) -> list[dict[str, Any]]:
        from app.core.config import settings

        guidance: list[dict[str, Any]] = []
        for entity_type in entity_types:
            raw_type_id = str(getattr(entity_type, "id", "") or "").strip()
            type_id = canonical_type_id(raw_type_id)
            is_custom = self._is_custom_type_id(raw_type_id) or self._is_custom_type_id(type_id)
            builtin_guidance = self.BUILTIN_TYPE_GUIDANCE.get(type_id)
            if not is_custom and not builtin_guidance and not settings.HAS_NER_BUILTIN_GUIDANCE_ENABLED:
                continue
            chinese_types = self._convert_entity_types_to_chinese([entity_type])
            if not chinese_types:
                continue
            description = str(
                (builtin_guidance or {}).get("description")
                or getattr(entity_type, "description", "")
                or ""
            ).strip()
            examples = list((builtin_guidance or {}).get("examples") or getattr(entity_type, "examples", []) or [])
            if not description and not examples:
                continue
            for chinese_type in self._expand_query_type_names(type_id, chinese_types):
                guidance.append({
                    "type": chinese_type,
                    "description": description,
                    "examples": examples,
                })
        return guidance

    def _semantic_type_batches(
        self,
        ordered_types: list[EntityTypeConfig],
    ) -> list[list[EntityTypeConfig]] | None:
        """Issue #23 轴A：按语义组聚类拆批（G1/G2/G3），未映射类型入兜底批。

        返回 None 表示勾选类型无一命中映射（分组不适用），调用方回退现状分批；
        组内类型数超过 HAS_NER_MAX_TYPES_PER_REQUEST 时组内退化为自适应分桶
        （用户勾选大量扩展类型时的防呆），兜底批沿用 builtin/custom 分别打包的现状逻辑。
        """
        from app.core.config import settings

        grouped: dict[str, list[EntityTypeConfig]] = {}
        leftover_builtin: list[EntityTypeConfig] = []
        leftover_custom: list[EntityTypeConfig] = []
        for entity_type in ordered_types:
            raw_type_id = str(getattr(entity_type, "id", "") or "").strip()
            group = _NER_SEMANTIC_TYPE_GROUPS.get(canonical_type_id(raw_type_id))
            if group:
                grouped.setdefault(group, []).append(entity_type)
            elif self._is_custom_type_id(raw_type_id) or self._is_custom_type_id(canonical_type_id(raw_type_id)):
                leftover_custom.append(entity_type)
            else:
                leftover_builtin.append(entity_type)

        if not grouped:
            return None

        max_types = max(1, int(settings.HAS_NER_MAX_TYPES_PER_REQUEST))
        target_tokens = int(settings.HAS_NER_TYPE_BATCH_TARGET_TOKENS)
        batches: list[list[EntityTypeConfig]] = []
        for group in _NER_SEMANTIC_GROUP_ORDER:
            members = grouped.get(group)
            if not members:
                continue
            if len(members) <= max_types:
                batches.append(members)
            else:
                batches.extend(self._pack_ner_type_batches(
                    members, max_types=max_types, target_tokens=target_tokens,
                ))
        batches.extend(self._pack_ner_type_batches(
            leftover_builtin, max_types=max_types, target_tokens=target_tokens,
        ))
        batches.extend(self._pack_ner_type_batches(
            leftover_custom,
            max_types=max(1, int(settings.HAS_NER_CUSTOM_MAX_TYPES_PER_REQUEST)),
            target_tokens=target_tokens,
        ))
        return batches

    def _iter_ner_type_batches(
        self,
        entity_types: list[EntityTypeConfig],
    ) -> list[list[EntityTypeConfig]]:
        from app.core.config import settings

        seen_chinese_types: set[str] = set()
        ordered_types: list[EntityTypeConfig] = []
        builtin_types: list[EntityTypeConfig] = []
        custom_types: list[EntityTypeConfig] = []

        for entity_type in entity_types:
            chinese_types = self._convert_entity_types_to_chinese([entity_type])
            if not chinese_types:
                continue
            chinese_type = chinese_types[0]
            if chinese_type in seen_chinese_types:
                continue
            seen_chinese_types.add(chinese_type)
            ordered_types.append(entity_type)

            raw_type_id = str(getattr(entity_type, "id", "") or "").strip()
            type_id = canonical_type_id(raw_type_id)
            if self._is_custom_type_id(raw_type_id) or self._is_custom_type_id(type_id):
                custom_types.append(entity_type)
            else:
                builtin_types.append(entity_type)

        if not ordered_types:
            return []

        if str(settings.HAS_NER_TYPE_GROUPING).strip().lower() == "semantic":
            semantic_batches = self._semantic_type_batches(ordered_types)
            if semantic_batches is not None:
                logger.info(
                    "HaS NER semantic grouping: %d types -> %d batches",
                    len(ordered_types),
                    len(semantic_batches),
                )
                return semantic_batches

        if self._ner_type_batch_cost(ordered_types) <= int(settings.HAS_NER_TYPE_BATCH_TARGET_TOKENS) and len(ordered_types) <= settings.HAS_NER_SINGLE_PASS_MAX_TYPES:
            return [ordered_types]

        batches: list[list[EntityTypeConfig]] = []
        batches.extend(self._pack_ner_type_batches(
            builtin_types,
            max_types=int(settings.HAS_NER_MAX_TYPES_PER_REQUEST),
            target_tokens=int(settings.HAS_NER_TYPE_BATCH_TARGET_TOKENS),
        ))
        batches.extend(self._pack_ner_type_batches(
            custom_types,
            max_types=int(settings.HAS_NER_CUSTOM_MAX_TYPES_PER_REQUEST),
            target_tokens=int(settings.HAS_NER_TYPE_BATCH_TARGET_TOKENS),
        ))
        logger.info(
            "HaS NER packed %d requested types into %d adaptive batches",
            len(ordered_types),
            len(batches),
        )
        return batches

    def _pack_ner_type_batches(
        self,
        items: list[EntityTypeConfig],
        max_types: int,
        target_tokens: int,
    ) -> list[list[EntityTypeConfig]]:
        batches: list[list[EntityTypeConfig]] = []
        current: list[EntityTypeConfig] = []
        current_cost = 0
        max_types = max(1, max_types)
        target_tokens = max(_NER_MIN_TARGET_TOKENS, target_tokens)

        for item in items:
            item_cost = self._ner_type_batch_cost([item])
            should_flush = bool(current) and (
                len(current) >= max_types
                or current_cost + item_cost > target_tokens
            )
            if should_flush:
                batches.append(current)
                current = []
                current_cost = 0
            current.append(item)
            current_cost += item_cost

        if current:
            batches.append(current)
        return batches

    def _ner_type_batch_cost(self, entity_types: list[EntityTypeConfig]) -> int:
        guidance = self._convert_entity_types_to_guidance(entity_types)
        chinese_types = self._convert_entity_types_to_chinese(entity_types)
        text = "".join(chinese_types)
        for item in guidance:
            text += str(item.get("type") or "")
            text += str(item.get("description") or "")
            text += "".join(str(example) for example in item.get("examples") or [])
        return max(1, len(text) // _NER_CHARS_PER_TOKEN + len(chinese_types) * _NER_TOKENS_PER_TYPE)

    def _expand_query_type_names(self, type_id: str, chinese_types: list[str]) -> list[str]:
        """Add prompt-only aliases for a selected L3 type.

        This keeps the user-facing entity schema atomic: aliases only broaden
        the model query, and result buckets are mapped back to the same L3 id.
        """
        names: list[str] = []
        for name in chinese_types:
            name_text = str(name or "").strip()
            if name_text and name_text not in names:
                names.append(name_text)

        # No hidden alias expansion: the checklist owns the query vocabulary.
        return names

    @staticmethod
    def _is_custom_type_id(type_id: str | None) -> bool:
        return str(type_id or "").strip().lower().startswith("custom_")

    def _build_requested_type_lookup(
        self,
        entity_types: list[EntityTypeConfig],
    ) -> tuple[set[str], dict[str, str], list[tuple[str, str]]]:
        requested_type_ids: set[str] = set()
        requested_type_by_name: dict[str, str] = {}
        custom_requested_types: list[tuple[str, str]] = []

        for entity_type in entity_types:
            raw_type_id = str(getattr(entity_type, "id", "") or "").strip()
            if not raw_type_id:
                continue
            type_id = canonical_type_id(raw_type_id)
            requested_type_ids.add(type_id)

            target_type_id = raw_type_id if self._is_custom_type_id(raw_type_id) else type_id
            exact_names = {
                raw_type_id,
                type_id,
                str(getattr(entity_type, "name", "") or "").strip(),
                *self._convert_entity_types_to_chinese([entity_type]),
                *self._expand_query_type_names(type_id, self._convert_entity_types_to_chinese([entity_type])),
            }
            for type_name in exact_names:
                if type_name:
                    requested_type_by_name[type_name] = target_type_id

            if self._is_custom_type_id(raw_type_id) or self._is_custom_type_id(type_id):
                custom_requested_types.append((raw_type_id, str(getattr(entity_type, "name", "") or "").strip()))

        return requested_type_ids, requested_type_by_name, custom_requested_types

    def _resolve_result_type_id(
        self,
        result_type_name: str,
        requested_type_by_name: dict[str, str],
        custom_requested_types: list[tuple[str, str]],
        requested_type_ids: set[str] | None = None,
    ) -> str | None:
        result_type_name = str(result_type_name or "").strip()
        if not result_type_name:
            return None
        direct = requested_type_by_name.get(result_type_name)
        if direct:
            return direct
        # Open vocabulary: keep the model's raw label as the type (识别出来是啥就是啥).
        return result_type_name

    def _preplan_completion_batches(
        self,
        batches: list[list[EntityTypeConfig]],
        content: str,
    ) -> list[list[EntityTypeConfig]]:
        """Issue#103：按完成帽容量把类型批预切细，供本层并发派发。

        背景：`HaSClient.ner` 是**同步**方法，其帽驱动分批是一个普通 `for`
        串行循环；而调用它的 `run_batch` 只取**一次**
        `shared_gpu_inference_slot`，所以闸位内那几次串行子调用不受闸门放宽
        影响。例：19 型 / 1600 字页 → `capacity=(2048-1577//2)//160=7`
        → 7+7+5 共 3 次**串行**子调用（生产日志里该页的 `types=7` 是拆批结果，
        不是请求的类型总数）。

        这里用与客户端**同一个** `plan_completion_batches` 先把类型表切好，
        交给既有的 `asyncio.gather` + `Semaphore` 并发跑，每个子批各取闸位。

        切分安全边界：`_convert_entity_types_to_chinese` 已按名字去重，
        `_expand_query_type_names` 无隐藏别名扩展（源码注明 "No hidden alias
        expansion"），故"批内中文名数"≤"类型项数"；按子批容量切**类型项**只会让
        子批的中文名数更少，绝不会超出容量 ⇒ `has_client.ner` 内部幂等不再切；
        且各子批并集恒等于原批，无类型丢失。
        切不动（单类型 / 超长页豁免 / 帽=0 关闭）时原样返回。
        """
        expanded: list[list[EntityTypeConfig]] = []
        split_sub_batches = 0
        for batch in batches:
            if len(batch) <= 1:
                expanded.append(batch)
                continue
            chinese_types = self._convert_entity_types_to_chinese(batch)
            plan = self.client.plan_completion_batches(chinese_types, content)
            if len(plan) <= 1:
                expanded.append(batch)
                continue
            split_sub_batches += len(plan)
            size = max(1, len(plan[0]))
            for start in range(0, len(batch), size):
                expanded.append(batch[start : start + size])
        if split_sub_batches:
            # Issue#103：预切之后 has_client.ner 内部不再命中分批分支，
            # Issue#41 S1 的 `has_text_ner_rebatch_batches` 观测键若不由这一层补记
            # 就会静默消失（评审 M2）。口径与改前一致：只累加**真正发生切分**的
            # 那些调用的子批数（未切分的外层批不计入）。
            _record_ner_metrics(rebatch_batches=split_sub_batches)
        return expanded

    async def extract_entities(
        self,
        content: str,
        entity_types: list[EntityTypeConfig]
    ) -> list[Entity]:
        """
        使用 HaS 模型进行 NER 识别

        Args:
            content: 待识别文本
            entity_types: 要识别的实体类型配置

        Returns:
            识别到的实体列表
        """
        if not content.strip():
            return []

        (
            requested_type_ids,
            requested_type_by_name,
            custom_requested_types,
        ) = self._build_requested_type_lookup(entity_types)

        try:
            # 调用 HaS NER。全选默认清单时类型很多，小模型容易把大量空
            # bucket 也输出出来并触发 JSON 截断；按类型分组能让每次响应
            # 保持短而完整，同时仍然完全依赖 HaS 语义识别。
            from app.core.config import settings

            ner_result: dict[str, list[str]] = {}
            batches = self._iter_ner_type_batches(entity_types)
            # Issue#103：把 Issue#41 的帽容量分批从 has_client.ner（**同步**方法、
            # 普通 for 串行、且整串跑在调用方已占住的那一个 GPU 闸位里）上移到
            # 这一层——这里已经是 Semaphore + asyncio.gather，预切后的子批各自
            # 去取闸位，闸门调大才真正吃得到收益。预切后 has_client.ner 内部用
            # 同一个 plan_completion_batches，切分幂等（批长 ≤ capacity 不再切），
            # 因此直接调 client.ner 的旧调用方（视觉线）行为零变化。
            batches = self._preplan_completion_batches(batches, content)
            max_parallel = max(1, int(settings.HAS_NER_MAX_PARALLEL_REQUESTS))
            semaphore = asyncio.Semaphore(max_parallel)

            # Issue#108：预切之后 has_client.ner 只看到**子批**类型表，只写子批缓存键，
            # 以完整类型表探测缓存的调用方（视觉线 has_text_analysis → get_cached_ner）
            # 于是复用不到同一份文本的结果——同一段文字白推两遍。这里在合并后按完整
            # 类型表补写一条，两个下脚料都记：真正派发的类型名 + 未确认批计数。
            #
            # ⑥ 评审 C1/C2：判据必须是「**解析成功**」而不是「没抛异常」——
            # has_client.ner() 把 HTTP 错/超时/输出不可解析全吞成 `{}`，异常根本传
            # 不到 gather(return_exceptions=True)，`isinstance(...)` 分支在生产形态
            # 下永不进入。被吞掉的批若合并进全类型键，读侧 `cached is not None` 就判
            # 命中，把「一次失败」放大成整个 TTL 的永久漏检（两处均已复现）。
            # 所以改调 `ner_checked()`（返回 `(结果, ok)`）：ok=False 计入
            # unconfirmed_batches，禁止写全类型键。
            used_chinese_types: list[str] = []
            unconfirmed_batches = 0

            async def run_batch(batch: list[EntityTypeConfig]) -> tuple[dict[str, list[str]], bool]:
                batch_chinese_types = self._convert_entity_types_to_chinese(batch)
                for item in batch:
                    batch_chinese_types = self._expand_query_type_names(
                        canonical_type_id(getattr(item, "id", "")),
                        batch_chinese_types,
                    )
                if not batch_chinese_types:
                    # 这批没请求任何类型：既无结论也无失败可言，不阻断写回。
                    return {}, True
                used_chinese_types.extend(batch_chinese_types)
                async with semaphore:
                    async with shared_gpu_inference_slot("HaS Text NER batch"):
                        return await asyncio.to_thread(
                            self._call_client_ner_checked,
                            self.client,
                            content,
                            batch_chinese_types,
                            self._convert_entity_types_to_guidance(batch),
                        )

            batch_results = await asyncio.gather(
                *(run_batch(batch) for batch in batches),
                return_exceptions=True,
            )
            for batch, batch_result in zip(batches, batch_results, strict=False):
                if isinstance(batch_result, Exception):
                    # Issue #23：容忍语义与现状一致（跳过失败批，靠 retry/熔断/正则兜底），
                    # 但必须列出该批丢失的类型清单——G2 数字组丢失无人知晓就是漏脱敏。
                    lost_types = self._convert_entity_types_to_chinese(batch)
                    logger.warning(
                        "HaS NER batch failed (lost types: %s): %s",
                        lost_types, batch_result,
                    )
                    unconfirmed_batches += 1
                    continue
                batch_entities, batch_confirmed = batch_result
                if not batch_confirmed:
                    # C1/C2：这批的结果可能是空的或偏少的（失败被 client 吞成了
                    # `{}`）。仍按尽力而为合并进本次结果，但不得据此写全类型键。
                    logger.warning(
                        "HaS NER batch result unconfirmed (not parsed); lost types: %s",
                        self._convert_entity_types_to_chinese(batch),
                    )
                    unconfirmed_batches += 1
                for result_type, values in batch_entities.items():
                    if not isinstance(values, list):
                        continue
                    bucket = ner_result.setdefault(result_type, [])
                    for value in values:
                        if value and value not in bucket:
                            bucket.append(value)

            # Issue#108：只有**全部**子批都确认解析成功才按完整类型表写回。
            # 未确认批若照样写回，这个键在 TTL 内会一直返回偏少的结果 = 永久漏检且
            # 无日志（Issue#23 让失败至少留了 warning，但缓存会把「一次失败」放大成
            # 「一段时间内一直失败」）。
            # ⚠️ 这里刻意**不传 type_guidance**：读侧 `has_client.get_cached_ner`
            # （视觉线 has_text_analysis 的探测口）签名为 (text, entity_types)，
            # 键里的 guidance 摘要恒为空串；若写侧带上 guidance，键就对不上，
            # 等于没写（Issue#108 正文明确要求「用与读侧相同的键」）。
            #
            # ⚠️ 收益边界（⑥ 二审 Important-3 / 一审 I3）：即便文本逐字相同，两条链的
            # **标签表来源仍是两套实现**——写侧取 `et.name`（见
            # `_convert_entity_types_to_chinese`，`_expand_query_type_names` 现为直通），
            # 读侧取 `vision/has_text_payload._item_query_labels`（有 `query_labels` 时
            # **只**返回 query_labels，且跳过 VISUAL_ONLY 类型）。默认清单实测读侧 38 个
            # 标签 / 写侧 36 个（差 `大写金额`、`诊断`）⇒ 键对不上，跨链复用收益在默认
            # 配置下 ≈ 0。本改动保证的是「两侧一致时必定复用」的机制本身，以及不再把
            # 未确认的残缺结论写进这个键；标签来源收敛成单点是后续 Issue。
            if used_chinese_types and not unconfirmed_batches:
                try:
                    self.client.set_cached_ner(
                        content,
                        used_chinese_types,
                        dict(ner_result),
                    )
                except Exception as exc:  # 缓存写回失败绝不能影响识别结果本身
                    logger.warning("HaS NER 全类型缓存写回失败(不影响识别): %s", exc)

            if not ner_result:
                return []

            # 转换为 Entity 对象
            entities = []
            entity_id = 0
            coref_map: dict[str, str] = {}  # text:type -> coref_id

            for chinese_type, entity_list in ner_result.items():
                # 映射中文类型到英文ID
                raw_entity_type_id = self._resolve_result_type_id(
                    chinese_type,
                    requested_type_by_name,
                    custom_requested_types,
                    requested_type_ids,
                )

                for entity_text in entity_list:
                    if not entity_text:
                        continue

                    entity_type_id = self._coerce_result_type(
                        raw_entity_type_id,
                        requested_type_ids,
                        entity_text,
                    )
                    if entity_type_id is None:
                        continue

                    # 在原文中查找所有出现位置
                    start = 0
                    while True:
                        pos = content.find(entity_text, start)
                        if pos < 0:
                            break

                        # 指代消解：相同文本+类型使用相同 coref_id
                        coref_key = f"{entity_text}:{entity_type_id}"
                        if coref_key not in coref_map:
                            coref_map[coref_key] = f"coref_{len(coref_map)}"

                        entities.append(Entity(
                            id=f"has_{entity_id}",
                            text=entity_text,
                            type=entity_type_id,
                            start=pos,
                            end=pos + len(entity_text),
                            page=1,
                            # No score: HaS returns values, not probabilities, and
                            # its token logprobs measure character predictability
                            # rather than whether the span is PII (probed: the
                            # correct 李建国/周明 scored 0.75/0.87 while an empty
                            # answer scored 0.99).
                            source="has",
                            coref_id=coref_map[coref_key],
                        ))

                        entity_id += 1
                        start = pos + len(entity_text)

            # 按位置排序
            entities.sort(key=lambda e: e.start)

            return entities

        except Exception as e:
            logger.exception("HaS NER 失败: %s", e)
            return []

    def _coerce_result_type(
        self,
        entity_type_id: str,
        requested_type_ids: set[str | None],
        entity_text: str,
    ) -> str | None:
        """Keep HaS output aligned with the caller-selected recognition list."""
        raw_entity_type_id = str(entity_type_id or "").strip()
        if not raw_entity_type_id:
            return None
        # Open vocabulary: keep whatever the model returned (识别出来是啥就是啥);
        # don't drop a label just because it isn't in the requested list.
        if self._is_custom_type_id(raw_entity_type_id):
            return raw_entity_type_id
        return canonical_type_id(entity_type_id)


# 全局服务实例
has_service = HaSService()
