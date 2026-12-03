"""还原工具(Issue#70/#50 T7):脱敏文本 + 映射表 → 还原原文。

闭环最后一环:送出去脱敏(占位符/化名/泛化),Agent 结论带回来按映射表还原。
语义(设计定稿,独立评审 REVISE 后):
- 占位符精确查表;texts 多条=一对多,默认 safe(保留+ambiguous 附候选),first 显式取首条;
- 化名词(带序号)反查直还原,最长优先;
- 泛化词(不带序号)直还原但带后界断言:后界为日期/区划续接字符时视为子串碰撞,
  跳过进 ambiguous——宁可不还原,不可损坏文本;
- 映射表没有的占位符/化名进 unknown(幻觉/缺失显式暴露,不假装还原);
- 还原插入的原文不再参与后续匹配(单遍、按位置切片,天然防级联);
- 括号免疫(Issue#87):产物 [X] 被 Agent 剥成裸 X 后还原契约不失效——映射 key 的
  裸形态同样命中;裸形态后接可延长字符(中文数字/数字)进 ambiguous(boundary) 不猜;
  形似替换词但映射表没有的裸形态进 unknown(安全信号不失守)。
"""

import json
import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

PLACEHOLDER_RE = re.compile(r"\[[A-Za-z][A-Za-z0-9_]*_\d+\]")
# 化名词:替换引擎生成的合成词形态(某+名词+可选序号)
PSEUDONYM_RE = re.compile(r"某[\u4e00-\u9fff]{1,6}\d{0,3}")
# 括号化名词(Issue#75 用户定稿口径 2026-10-08):[袁某]/[袁某一]/[袁某十二] 等
BRACKETED_PSEUDONYM_RE = re.compile(r"\[[\u4e00-\u9fff]某[一二三四五六七八九十]{0,2}\]")
# 括号包裹的映射 key(Issue#87):用于派生裸形态(剥括号后仍可还原)
BRACKETED_KEY_RE = re.compile(r"^\[([^\[\]]+)\]$")
# 裸化名形态(Issue#87 unknown 扫描):仅带汉字序号的姓某一/姓某十二。
# 无序号的裸「姓某」与原生文本(X某公司/于某/王某式原生匿名)不可区分——剥括号后
# 该信息已丢失,还原靠映射表不受影响,unknown 上报收窄到序号形态保零误报;
# X≠某(防「某某」链);(?<!\[) 括号内 token 不算裸;(?![甲乙丙丁人些]) 防「某甲/某人」
_BARE_PSEUDONYM_RE = re.compile(
    r"(?<![A-Za-z0-9_\[])[\u4e00-\u9fff]某[一二三四五六七八九十]{1,2}(?![甲乙丙丁人些一二三四五六七八九十])"
)
# 裸占位符形态(Issue#87 unknown 扫描):机构_1/银行卡_12/PERSON_3 等无空白 token
_BARE_PLACEHOLDER_RE = re.compile(r"(?<![A-Za-z0-9_\[])[A-Za-z\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]*_\d+")
# 映射值反查识别用:无序号裸化名也算产物形态(映射值上下文可信,不受自由文本噪声约束)
_PSEUDONYM_VALUE_RE = re.compile(r"[^\W某]某[一二三四五六七八九十]{0,2}")
# 泛化词后界续接字符(日期/区划):命中即视为子串碰撞
# 后界续接字符:日期(月日年时分秒号代初末底中旬)+ 区划(区县市省旗镇乡村路街巷道屯清新)。
# 注意:「起/以来/前后/起诉」是合法还原续接,不得加入(「2023年起诉」还原后语义正确)。
_BOUNDARY_CONT_RE = re.compile(r"[0-9〇一二三四五六七八九十月日年时分秒号代初末底中旬区县市省旗镇乡村路街巷道屯清新]")

VALID_POLICIES = ("safe", "first")


class MappingError(ValueError):
    """映射表文档非法（坏 JSON / 缺 v2 必填字段 / 条目缺 original_text 等）。

    Issue#375 fail-closed（§4「还原坏映射表 → 显式报错」）：此前还原侧对非法文档
    静默按空映射处理（坏 JSON 静默空映射 = 一处都不还原还不报错），修复为一律
    显式报错。信息只点名字段/条目 id，不带原文值。
    """


@dataclass
class MappingEntry:
    texts: list[str]
    type: str | None = None


@dataclass
class Mapping:
    entries: dict[str, MappingEntry] = field(default_factory=dict)
    parse_warnings: list[str] = field(default_factory=list)
    # Issue#402 逐出现 provenance：脱敏 md 坐标系 span 表（(start, end, original, replacement)）。
    # provenance_expected=文档声明了 provenance（md_sha256 或任一 occurrences）；
    # provenance_valid=完整性/形状/无重叠校验全过。声明了但校验不过 → 还原走值级
    # safe 路径并披露 fallback_reason="provenance_invalid"（绝不半信半疑部分回放）。
    spans: list = field(default_factory=list)
    provenance_expected: bool = False
    provenance_valid: bool = False
    md_sha256: str = ""


@dataclass
class RestoreResult:
    restored_text: str
    restored_count: int = 0
    ambiguous: list = field(default_factory=list)  # [{key, candidates, reason?}]
    unknown: list[str] = field(default_factory=list)
    hits: dict = field(default_factory=dict)  # {placeholder, pseudonym, generalized, skipped_boundary, spans}
    used_first: list[str] = field(default_factory=list)  # policy=first 时取首条还原的 key(评审 I3)
    spans_used: int = 0  # Issue#402：span 回放处数（0=未走 span 路径）
    fallback_reason: str | None = None  # span/provenance 失败回退值级路径时的机读原因


def normalize_mapping(raw: object) -> Mapping:
    """三种输入格式归一为新结构;非法条目跳过并计入 parse_warnings。"""
    mapping = Mapping()
    if not isinstance(raw, dict):
        mapping.parse_warnings.append("mapping 必须是对象,已按空映射处理")
        return mapping
    for key, value in raw.items():
        key = str(key).strip()
        # agent-md 映射表格式:{"items": [...]}(list 值仅此键合法)
        if key == "items" and isinstance(value, list):
            _ingest_items_list(mapping, value)
            continue
        if not key:
            continue
        # 扁平反查:{原文: 替换词};若键本身是占位符形态则按旧格式 {text} 语义
        if isinstance(value, str):
            v = value.strip()
            if not v:
                mapping.parse_warnings.append(f"条目 {key!r} 原文为空,已跳过")
            elif (
                PLACEHOLDER_RE.fullmatch(v)
                or PSEUDONYM_RE.fullmatch(v)
                or BRACKETED_KEY_RE.match(v)
                or _PSEUDONYM_VALUE_RE.fullmatch(v)
                or _BARE_PLACEHOLDER_RE.fullmatch(v)
            ):
                # 反查方向 {原文: 替换词}(如 build_preview_entity_map 的 entity_map)
                mapping.entries[v] = MappingEntry(texts=[key])
            else:
                # T1 退化格式 {替换词: 原文}
                mapping.entries[key] = MappingEntry(texts=[v])
            continue
        if isinstance(value, dict):
            texts: list[str] | None = None
            if isinstance(value.get("texts"), list) and value["texts"]:
                texts = [str(t) for t in value["texts"] if str(t).strip()]
            elif isinstance(value.get("text"), str) and value["text"].strip():
                texts = [value["text"].strip()]
            if not texts:
                mapping.parse_warnings.append(f"条目 {key!r} 无有效原文,已跳过")
                continue
            mapping.entries[key] = MappingEntry(
                texts=texts,
                type=str(value["type"]) if value.get("type") else None,
            )
            continue
        mapping.parse_warnings.append(f"条目 {key!r} 值类型不支持({type(value).__name__}),已跳过")
    return mapping


def _ingest_items_list(mapping: Mapping, items: list) -> None:
    """agent-md 映射表格式（Issue#75）:{"items": [{id, original_text, entity_type,
    replacement, excluded}, ...]}。替换词 → 原文（还原方向）；excluded 项未被替换,
    无需还原,跳过并计一条提示。"""
    for entry in items:
        if not isinstance(entry, dict):
            mapping.parse_warnings.append(f"items 中非对象条目已跳过: {entry!r}")
            continue
        original = str(entry.get("original_text") or "").strip()
        replacement = str(entry.get("replacement") or "").strip()
        if not original or not replacement:
            mapping.parse_warnings.append(f"items 条目 {entry.get('id')!r} 原文或替换词为空,已跳过")
            continue
        if entry.get("excluded"):
            mapping.parse_warnings.append(f"items 条目 {entry.get('id')!r} 为保留项(excluded),未替换无需还原")
            continue
        # Issue#392：同替换词多条目（同实体多形态）→ 合并 texts，一对多保留；
        # safe 策略下进 ambiguous 原位保留（宁可不猜），不得覆盖塌成一对一。
        etype = str(entry["entity_type"]) if entry.get("entity_type") else None
        existing = mapping.entries.get(replacement)
        if existing is not None:
            if original not in existing.texts:
                existing.texts.append(original)
            if existing.type is None and etype is not None:
                existing.type = etype
            continue
        mapping.entries[replacement] = MappingEntry(texts=[original], type=etype)


def _load_mapping(source: "str | object") -> "tuple[Mapping, dict]":
    """映射表 v2 严格加载（Issue#375 §3）：JSON 文本或已解析对象 → (Mapping, 元数据)。

    schema 校验 fail-closed（run-1 遗留「坏 JSON 静默空映射」的修复主体）：
      * 坏 JSON / 顶层非对象 → :class:`MappingError`；
      * 缺 ``engine`` / ``engine`` 非非空字符串 → MappingError；
      * 缺 ``items`` / ``items`` 非数组 → MappingError；
      * 条目非对象 / 缺 ``original_text`` / 非保留条目缺 ``replacement`` → MappingError
        （逐条点名 id/序号，不带原文值）。

    keep 条目（``excluded=true``，replacement=null）是 v2 契约的合法形状：未替换
    无需还原，静默跳过不算违例。多条不同原文撞同一替换值 → 合并为一对多候选
    （还原时按 policy 处理），**绝不覆盖丢原文**。

    无 ``engine`` 键的文档（local 引擎 ``{"items":[5键]}``、历史 v1/扁平格式）不经
    此函数——调用方按形状分流到 :func:`normalize_mapping` 宽松路径（兼容不破坏）。
    """
    if isinstance(source, str):
        try:
            raw = json.loads(source)
        except json.JSONDecodeError as exc:
            raise MappingError(
                f"映射表不是合法 JSON（{exc.msg}，第 {exc.lineno} 行）——"
                "请重新下载映射表，或用出稿任务重出一份"
            ) from exc
    else:
        raw = source
    if not isinstance(raw, dict):
        raise MappingError(
            f"映射表顶层必须是对象（得到 {type(raw).__name__}）——请确认上传的是映射表 JSON"
        )
    engine = raw.get("engine")
    if not isinstance(engine, str) or not engine.strip():
        raise MappingError("映射表缺 engine 字段（不是映射表 v2 文档）——请重新出稿获取 v2 映射表")
    items = raw.get("items")
    if not isinstance(items, list):
        raise MappingError("映射表 v2 缺 items 数组——请重新出稿获取 v2 映射表")

    mapping = Mapping()
    live: list[tuple[str, str, str, object]] = []  # (eid, original, replacement, occurrences 原始值)
    for idx, item in enumerate(items):
        eid = str(item.get("id") or f"items[{idx}]") if isinstance(item, dict) else f"items[{idx}]"
        if not isinstance(item, dict):
            raise MappingError(f"映射表条目 {eid} 必须是对象")
        original = item.get("original_text")
        if not isinstance(original, str) or not original.strip():
            raise MappingError(
                f"映射表条目 {eid} 缺 original_text（无原文可还原）——该映射表已损坏，请重新出稿"
            )
        excluded = bool(item.get("excluded"))
        if excluded:
            continue  # keep 条目：未替换，无需还原
        replacement = item.get("replacement")
        if not isinstance(replacement, str) or not replacement.strip():
            raise MappingError(
                f"映射表条目 {eid} 缺非空 replacement（非保留条目必须带替换值）——请重新出稿"
            )
        live.append((eid, original, replacement, item.get("occurrences")))
        entry = mapping.entries.get(replacement)
        if entry is None:
            mapping.entries[replacement] = MappingEntry(
                texts=[original],
                type=str(item["entity_type"]) if item.get("entity_type") else None,
            )
        elif original not in entry.texts:
            entry.texts.append(original)  # 撞替换值：合并候选，绝不覆盖丢原文

    # Issue#402 provenance 解析（可选字段，历史映射表零影响）：
    # 声明面 = 顶层 md_sha256 或任一非保留条目带 occurrences；声明了就必须**全量
    # 合法**（sha 在场 + 每个非保留条目带非空合法 occurrences + 全局无重叠），
    # 否则 provenance_valid=False——还原整卷回退值级 safe 并披露，绝不部分回放。
    raw_sha = raw.get("md_sha256")
    sha_ok = isinstance(raw_sha, str) and raw_sha.strip() != ""
    declared = sha_ok or any(occ is not None for _, _, _, occ in live)
    if declared:
        mapping.provenance_expected = True
        if not sha_ok:
            mapping.parse_warnings.append("provenance 不完整（缺 md_sha256）——回退值级还原")
        else:
            flat: list[tuple[int, int, str, str]] = []
            shape_ok = True
            for _eid, original, replacement, occ in live:
                if not isinstance(occ, list) or not occ:
                    shape_ok = False
                    break
                for pair in occ:
                    if (
                        not isinstance(pair, (list, tuple))
                        or len(pair) != 2
                        or any(isinstance(v, bool) or not isinstance(v, int) for v in pair)
                        or pair[0] < 0
                        or pair[0] >= pair[1]
                    ):
                        shape_ok = False
                        break
                    flat.append((int(pair[0]), int(pair[1]), original, replacement))
                if not shape_ok:
                    break
            if not shape_ok:
                mapping.parse_warnings.append("provenance 形状非法（occurrences 缺失/越界）——回退值级还原")
            else:
                flat.sort(key=lambda x: (x[0], x[1]))
                deduped: list[tuple[int, int, str, str]] = []
                for s, e, o, r in flat:
                    prev = deduped[-1] if deduped else None
                    if prev is not None and (s, e) == (prev[0], prev[1]):
                        # 同 quote 多条目声明（同值）：同一 span 去重；但原文/替换值
                        # 不一致 = 表内矛盾（门⑥ Important#3）——声明面自身打架，
                        # 属「不猜」铁律覆盖面，整表回退绝不静默仲裁
                        if (o, r) != (prev[2], prev[3]):
                            shape_ok = False
                            break
                        continue
                    if prev is not None and s < prev[1]:
                        shape_ok = False
                        break  # span 重叠 = 表内矛盾，绝不部分回放
                    deduped.append((s, e, o, r))
                if shape_ok:
                    mapping.spans = deduped
                    mapping.provenance_valid = True
                    mapping.md_sha256 = raw_sha.strip()
                else:
                    mapping.parse_warnings.append("provenance span 重叠/矛盾——回退值级还原")
                # 注：本四道裁决与 redact_skill/restore.load_pairs（离线 CLI）同构双实现
                # （stdlib 独立约束），修订裁决时两处必须同步改（两侧各有测试双钉）。
    spec_version = raw.get("spec_version")
    meta = {
        "engine": engine.strip(),
        "spec_version": spec_version.strip() if isinstance(spec_version, str) else "",
    }
    return mapping, meta


def _pseudonym_like(key: str) -> bool:
    if PLACEHOLDER_RE.fullmatch(key):
        return False
    return bool(PSEUDONYM_RE.fullmatch(key) or BRACKETED_PSEUDONYM_RE.fullmatch(key))


def _generalized_like(key: str) -> bool:
    """泛化词:非占位符、非带序号化名的非原文残留 key(某大学/广东省/1987年/2023年等)。"""
    if PLACEHOLDER_RE.fullmatch(key):
        return False
    if PSEUDONYM_RE.fullmatch(key) and key[-1].isdigit():
        return False
    if BRACKETED_PSEUDONYM_RE.fullmatch(key):
        return False  # 括号化名按化名处理,不吃泛化词后界断言
    return True


def _replace_spans(text: str, spans: list[tuple[int, int, str]]) -> str:
    """单遍拼接替换(升序扫描);span 互不重叠,插入文本不参与后续匹配。
    (Issue#87:裸形态使 span 数可达数万,原降序逐个切片整串拷贝为 O(n²))"""
    if not spans:
        return text
    out: list[str] = []
    prev = 0
    for start, end, repl in sorted(spans, key=lambda x: x[0]):
        out.append(text[prev:start])
        out.append(repl)
        prev = end
    out.append(text[prev:])
    return "".join(out)


def restore(text: str, mapping: Mapping, policy: str = "safe") -> RestoreResult:
    if policy not in VALID_POLICIES:
        raise ValueError(f"policy 必须是 {VALID_POLICIES} 之一,当前: {policy!r}")
    result = RestoreResult(restored_text=text)
    if not text or not mapping.entries:
        # 空文本原样;空映射时把可见占位符报为 unknown(安全信号)
        if text and not mapping.entries:
            result.unknown = sorted(set(PLACEHOLDER_RE.findall(text)))
        if mapping.provenance_expected and not mapping.provenance_valid:
            result.fallback_reason = "provenance_invalid"
        return result

    # ⓪ Issue#402 span 回放优先路径：映射表带完整 provenance 时，逐 span 内容校验
    # （text[start:end] == 该条目 replacement）全过才按位回放——一对多（同化名不同
    # 原文）在 span 粒度消失（每 span 唯一条目），零猜测精确还原。任一失配 → 整卷
    # 回退下方值级 safe 路径并披露（sha 仅快门参考：失配但 span 全命中仍回放）。
    if mapping.provenance_expected:
        if not mapping.provenance_valid:
            result.fallback_reason = "provenance_invalid"
        elif mapping.spans:
            mismatched = sum(1 for s, e, _o, r in mapping.spans if text[s:e] != r)
            if mismatched == 0:
                out: list[str] = []
                prev = 0
                for s, e, original, _r in mapping.spans:
                    out.append(text[prev:s])
                    out.append(original)
                    prev = e
                out.append(text[prev:])
                result.restored_text = "".join(out)
                result.restored_count = len(mapping.spans)
                result.spans_used = len(mapping.spans)
                result.hits = {"spans": len(mapping.spans)}
                return result
            result.fallback_reason = "span_mismatch"

    spans: list[tuple[int, int, str]] = []
    hits = {"placeholder": 0, "pseudonym": 0, "generalized": 0, "skipped_boundary": 0}
    # 已消费区间的覆盖位置集(Issue#87: span 总长 ≤ 文本长,查询 O(span 长度);
    # 原线性 any() 扫描在大文本下 O(n²))
    _covered: set[int] = set()

    def overlapped(s: int, e: int) -> bool:
        return not _covered.isdisjoint(range(s, e))

    def consume(s: int, e: int) -> None:
        _covered.update(range(s, e))

    def _in_consumed(pos: int) -> bool:
        return pos in _covered

    def resolve(entry: MappingEntry, key: str) -> str | None:
        if len(entry.texts) == 1:
            return entry.texts[0]
        if policy == "first":
            result.used_first.append(key)
            return entry.texts[0]
        return None  # safe:一对多不猜

    # ① 占位符精确扫描
    for m in PLACEHOLDER_RE.finditer(text):
        key = m.group(0)
        entry = mapping.entries.get(key)
        if entry is None:
            result.unknown.append(key)
            continue
        repl = resolve(entry, key)
        if repl is None:
            result.ambiguous.append({"key": key, "candidates": list(entry.texts)})
            continue
        spans.append((m.start(), m.end(), repl))
        consume(m.start(), m.end())
        hits["placeholder"] += 1

    # ② 化名词/泛化词/括号形态:按形态长度降序做字面扫描(含序号完整命中)。
    # Issue#87 括号免疫:每个括号包裹 key 额外派生裸形态(剥括号后仍命中);
    # 裸形态命中且续接可延长字符(中文数字/数字)= 边界歧义,不猜进 ambiguous。
    forms: list[tuple[str, str, bool]] = []  # (匹配形态, 映射 key, 是否裸形态)
    for k in mapping.entries:
        if not PLACEHOLDER_RE.fullmatch(k):  # ASCII 括号占位符归 pass①,不重扫
            forms.append((k, k, False))
        bare = BRACKETED_KEY_RE.match(k)
        if bare and bare.group(1) not in mapping.entries:
            forms.append((bare.group(1), k, True))
    forms.sort(key=lambda f: len(f[0]), reverse=True)
    for form, key, bare_form in forms:
        entry = mapping.entries[key]
        generalized = _generalized_like(key)
        digit_ended = form[-1].isdigit()
        start = 0
        while True:
            i = text.find(form, start)
            if i == -1:
                break
            j = i + len(form)
            if overlapped(i, j) or (bare_form and i > 0 and text[i - 1] == "["):
                start = j
                continue
            if bare_form and j < len(text) and _BOUNDARY_CONT_RE.match(text[j]):
                # 裸形态后接可延长字符(袁某一二=袁某一+二? 机构_12=机构_1+2?):
                # 括号已失,边界不可判,跳过进 ambiguous——宁可不还原,不可损坏文本
                result.ambiguous.append({"key": key, "candidates": list(entry.texts), "reason": "boundary"})
                hits["skipped_boundary"] += 1
                start = j
                continue
            if not bare_form and (generalized or digit_ended) and j < len(text) and _BOUNDARY_CONT_RE.match(text[j]):
                # 带序号 key 后接数字(某公司12 中的 某公司1)= 部分吞吃,跳过;
                # 该次出现按 unknown 暴露(存在更长的映射外形态)
                # 子串碰撞(如「2023年3月7日」中的「2023年」):跳过进 ambiguous
                if digit_ended:
                    if key not in result.unknown:
                        result.unknown.append(key)
                else:
                    result.ambiguous.append({"key": key, "candidates": list(entry.texts), "reason": "boundary"})
                hits["skipped_boundary"] += 1
                start = j
                continue
            repl = resolve(entry, key)
            if repl is None:
                result.ambiguous.append({"key": key, "candidates": list(entry.texts)})
                start = j
                continue
            spans.append((i, j, repl))
            consume(i, j)
            hits["pseudonym" if not generalized else "generalized"] += 1
            start = j

    # unknown 化名词:只认带数字后缀的合成形态(某公司99);原生「某甲」「某些」非产物,不报
    for m in re.finditer(r"某[\u4e00-\u9fff]{1,6}\d{1,3}", text):
        w = m.group(0)
        if w in mapping.entries:
            continue
        if any(w == k or w in k or k in w for k in mapping.entries):
            continue  # 与某 key 完全相等/互为子串(如「某公司1」是「某公司12」前缀态)不报;
            # 纯前缀重叠(「某公司」⊂「某公司1」且前者非 key)由 I1 数字后界断言负责
        if _in_consumed(text.find(w)):
            continue  # 位于将被替换的区间内(原文形态),非幻觉
        if w not in result.unknown:
            result.unknown.append(w)

    # unknown 括号化名:映射表没有的 [李某] 形态 → 显式暴露(幻觉/缺失,不假装还原)
    for m in BRACKETED_PSEUDONYM_RE.finditer(text):
        w = m.group(0)
        if w in mapping.entries:
            continue
        if _in_consumed(m.start()):
            continue  # 位于将被替换的区间内(原文形态),非幻觉
        if w not in result.unknown:
            result.unknown.append(w)

    # unknown 裸形态(Issue#87):剥括号后形似替换词但映射表没有(裸姓某/裸 X_N token)
    # → 显式暴露。与任一 key(含其裸形态)相等/互为子串的不报(前缀态/部分吞吃由上负责)
    known_forms = {k for k in mapping.entries}
    known_forms |= {b.group(1) for k in mapping.entries if (b := BRACKETED_KEY_RE.match(k))}

    def _unrelated(w: str) -> bool:
        return not any(w == f or w in f or f in w for f in known_forms)

    for m in _BARE_PSEUDONYM_RE.finditer(text):
        w = m.group(0)
        if w in known_forms or not _unrelated(w):
            continue
        if _in_consumed(m.start()):
            continue  # 位于将被替换的区间内(原文形态),非幻觉
        if w not in result.unknown:
            result.unknown.append(w)
    for m in _BARE_PLACEHOLDER_RE.finditer(text):
        w = m.group(0)
        if w in known_forms or not _unrelated(w):
            continue
        if _in_consumed(m.start()):
            continue
        if w not in result.unknown:
            result.unknown.append(w)

    result.restored_text = _replace_spans(text, spans)
    result.restored_count = len(spans)
    result.unknown = sorted(set(result.unknown))
    # ambiguous 按 key 去重,occurrences 计数(评审 M2)
    deduped: list = []
    for a in result.ambiguous:
        for d in deduped:
            if d["key"] == a["key"]:
                d["occurrences"] = d.get("occurrences", 1) + 1
                break
        else:
            deduped.append({**a, "occurrences": 1})
    result.ambiguous = deduped
    result.hits = hits
    return result
