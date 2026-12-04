"""案级归一（Issue#403）：跨文件统一化名 + 案级编号 + 撞号拆分 + 别名建议（建议制）。

背景：供料批量逐文件独立出稿，化名由各文件账本官现场起名 ⇒ 同实体跨文件异名/
未归一/撞号。本模块在「全部 item 账本草稿齐」与「确认出稿」之间插案级阶段：

* **规则层（确定性、同步、毫秒级）**：``rule_unify`` 纯函数——
  1. 跨文件同 quote 统一判定：按 **D7 tie-break=(实体首现页, 文件序)** 排序取首值，
     异值记冲突（门⑥ I5：与验收方案口径一致，可复现）；
  2. 化名案级重编号：人名 ``姓某N`` / 机构 ``某类别N`` 按案内首现顺序连续编号；
  3. **撞号拆分（门⑥ C6）**：不同 quote 共享同一化名字面时——人名**姓不同**=确定性
     撞号（不同人同号）→ 后到者分配新编号；人名同姓 / 机构名互为子串=同实体多写法
     （判官按「同相化名」约定给同值）→ 共用编号并登记提示；机构名无嵌套关系=不可
     判定 → 保守共用 + 提示（交建议层/人工，不擅自拆散同相设计）；
  4. 产出逐条目 ``revisions``（只在目标值 ≠ 当前值时列，最小改动面）。
  mask 不动（星号=值函数天然一致）；keep 不动；describe 允许跨文件不同文本（非冲突）。
* **辅助层（一案一次 agent 调用，建议制）**：``validate_suggestions`` + 编排层——
  只出带证据的建议；用户逐条 accept/reject 后才折成 revisions。
* **存储**：案级状态落 ``jobs.config_json["case_unify"]``（派生视图 + 建议清单，
  非第二真源）；逐 item revisions 走 ``review_draft['agent_md_ledger_revisions']``
  （既有改判重跑通道，确认出稿零模型调用）。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# 化名形态（脱敏规范约定）：人名「姓某N」；机构「某类别N」。N 为 0~3 位数字。
_PERSON_PSEUDONYM_RE = re.compile(r"^(?P<head>[\u4e00-\u9fff])某(?P<num>\d{0,3})$")
_ORG_PSEUDONYM_RE = re.compile(r"^(?P<head>某[\u4e00-\u9fff]{1,6})(?P<num>\d{0,3})$")

CASE_KEY = "case_unify"  # jobs.config_json 下的案级状态键
MAX_SUGGESTIONS = 200  # 防御上限（建议清单体量）
SUGGESTION_TIMEOUT_PER_ITEM_SEC = 60.0

# 案级修订的 note 前缀（门⑥ I3/I10：重建时按前缀识别并清理本通道旧条目）
CASE_REVISION_NOTE_PREFIX = "案级归一"


@dataclass
class CaseLedger:
    """单个 item 的账本快照（规则层输入，冻结拷贝）。"""

    item_id: str
    sort_order: int
    filename: str
    ledger: dict[str, Any]


@dataclass
class RuleUnifyResult:
    revisions_by_item: dict[str, list[dict]] = field(default_factory=dict)
    conflicts: list[dict] = field(default_factory=list)
    same_value_groups: list[dict] = field(default_factory=list)  # 同值多写法提示（待建议层/人工）
    requoted: int = 0  # 因归一/编号被改写的条目数
    summary: dict[str, Any] = field(default_factory=dict)


def _live_entries(ledger: dict[str, Any]) -> list[dict]:
    entries = ledger.get("entries") if isinstance(ledger, dict) else None
    return [
        e for e in (entries or [])
        if isinstance(e, dict) and e.get("action") in ("mask", "pseudonym", "describe")
    ]


def _pseudonym_family(replacement: str) -> tuple[str, str] | None:
    """化名 → (family 前缀, 类别 tag)；非约定化名形态返回 None（不参与重编号）。"""
    m = _PERSON_PSEUDONYM_RE.match(replacement)
    if m and m.group("head") != "某":
        return m.group("head"), "person"
    m = _ORG_PSEUDONYM_RE.match(replacement)
    if m:
        return m.group("head"), "org"
    return None


def _rebuild_pseudonym(head: str, tag: str, n: int) -> str:
    """family 前缀 + 连续编号（人名保「某」占位：张某1→张某2；机构 head 已含「某」）。"""
    return f"{head}某{n}" if tag == "person" else f"{head}{n}"


def _surname(quote: str) -> str:
    return quote[0] if quote else ""


def rule_unify(ledgers: list[CaseLedger]) -> RuleUnifyResult:
    """规则层确定性归一（纯函数；顺序稳定 = tie-break 可复现）。"""
    result = RuleUnifyResult()
    ordered = sorted(ledgers, key=lambda c: (c.sort_order, c.item_id))

    # ① canonical：同 quote 按 D7 tie-break=(实体首现页, 文件序) 排序取首值
    quote_groups: dict[str, list[tuple[int, int, CaseLedger, dict]]] = {}
    for case in ordered:
        for e in _live_entries(case.ledger):
            q = str(e.get("quote") or "")
            if not q:
                continue
            page = e.get("page") if isinstance(e.get("page"), int) else 10**9
            quote_groups.setdefault(q, []).append((page, case.sort_order, case, e))
    canonical: dict[str, tuple[str, str | None]] = {}
    for q, lst in quote_groups.items():
        lst.sort(key=lambda t: (t[0], t[1]))
        _first_case = lst[0][2]
        first = lst[0][3]
        first_action = str(first.get("action") or "")
        first_rep = first.get("replacement")
        first_rep_s = first_rep if isinstance(first_rep, str) else None
        canonical[q] = (first_action, first_rep_s)
        for _page, _order, case2, e2 in lst[1:]:
            a2 = str(e2.get("action") or "")
            r2 = e2.get("replacement")
            r2s = r2 if isinstance(r2, str) else None
            if (a2, r2s) == (first_action, first_rep_s):
                continue
            if a2 == "describe" or first_action == "describe":
                continue  # describe=图块说明，各文件内容本就不同
            result.conflicts.append({
                "quote": q,
                "kept": {"action": first_action, "replacement": first_rep_s},
                "dropped": {"action": a2, "replacement": r2s},
                "item_id": case2.item_id,
                "entry_id": e2.get("id"),
                "reason": "same_quote_diff_value",
            })

    # ② 化名案级编号 + 撞号拆分（C6）
    entity_target: dict[str, str] = {}  # quote → 最终 replacement
    rep_owner: dict[str, str] = {}  # 最终 replacement 字面 → 占有 quote（同实体多写法共用）
    family_counter: dict[tuple[str, str], int] = {}
    pending: list[tuple[CaseLedger, dict]] = []
    for case in ordered:
        for e in _live_entries(case.ledger):
            if str(e.get("action") or "") == "pseudonym":
                pending.append((case, e))

    for case, e in pending:
        q = str(e.get("quote") or "")
        if not q or q in entity_target:
            continue  # 同 quote 同实体：已分配
        raw_rep = e.get("replacement")
        if not isinstance(raw_rep, str):
            continue
        canon = canonical.get(q)
        eff = canon[1] if (canon and canon[0] == "pseudonym" and canon[1]) else raw_rep
        fam = _pseudonym_family(eff)
        if fam is None:
            entity_target[q] = eff
            continue
        head, tag = fam

        def _alloc(fam_head: str = head, fam_tag: str = tag) -> str:
            n = family_counter.get((fam_head, fam_tag), 0) + 1
            family_counter[(fam_head, fam_tag)] = n
            new_rep = _rebuild_pseudonym(fam_head, fam_tag, n)
            while new_rep in rep_owner:  # 同 family 字面唯一（防追溯撞）
                n += 1
                family_counter[(fam_head, fam_tag)] = n
                new_rep = _rebuild_pseudonym(fam_head, fam_tag, n)
            return new_rep

        if eff in rep_owner:
            owner = rep_owner[eff]
            collision = tag == "person" and _surname(q) != _surname(owner)
            if collision:
                # 确定性撞号：不同姓同号 → 后到者新编号
                new_rep = _alloc()
                entity_target[q] = new_rep
                rep_owner[new_rep] = q
                result.conflicts.append({
                    "quote": q,
                    "kept": {"action": "pseudonym", "replacement": new_rep},
                    "dropped": {"action": "pseudonym", "replacement": eff},
                    "item_id": case.item_id,
                    "entry_id": e.get("id"),
                    "reason": "collision_split",
                    "other_quote": owner,
                })
                continue
            # 同实体多写法（人名同姓 / 机构子串 / 机构不可判定）：共用编号并登记提示
            entity_target[q] = entity_target.get(owner, eff)
            result.same_value_groups.append({
                "replacement": eff,
                "quotes": [owner, q],
                "auto_merged": tag == "person" or (q in owner or owner in q),
            })
            continue
        new_rep = _alloc()
        entity_target[q] = new_rep
        rep_owner[new_rep] = q

    # ③ 产出最小改动 revisions
    for case in ordered:
        revs: list[dict] = []
        for e in _live_entries(case.ledger):
            if str(e.get("action") or "") == "describe":
                continue  # 图块说明不参与案级归一（各文件内容独立）
            eid = str(e.get("id") or "")
            if not eid:
                continue
            quote = str(e.get("quote") or "")
            action = str(e.get("action") or "")
            rep = e.get("replacement")
            rep_s = rep if isinstance(rep, str) else None
            want_action, want_rep = (action, rep_s)
            if canon := canonical.get(quote):
                if canon[0] != "describe":
                    want_action, want_rep = canon
            if want_action == "pseudonym" and quote in entity_target:
                want_rep = entity_target[quote]
            if want_action != action:
                revs.append({"id": eid, "action": want_action, "replacement": want_rep,
                             "note": f"{CASE_REVISION_NOTE_PREFIX}：跨文件同原文统一判定"})
                result.requoted += 1
                continue
            if want_rep is not None and want_rep != rep_s:
                revs.append({"id": eid, "action": action, "replacement": want_rep,
                             "note": f"{CASE_REVISION_NOTE_PREFIX}：同实体化名统一/编号重排"})
                result.requoted += 1
        if revs:
            result.revisions_by_item[case.item_id] = revs

    result.summary = {
        "items": len(ledgers),
        "entries": sum(len(_live_entries(c.ledger)) for c in ledgers),
        "conflicts": len(result.conflicts),
        "revised_entries": result.requoted,
        "families": {f"{head}/{tag}": n for (head, tag), n in family_counter.items()},
        "same_value_groups": len(result.same_value_groups),
    }
    return result


# ---------------------------------------------------------------------------
# 辅助层：建议（schema fail-closed）
# ---------------------------------------------------------------------------

SUGGEST_SYSTEM_TASK = """你是供料线的案级归一建议官。输入是一批案件材料各自脱敏账本里的实体清单
（含原文 quote——这些值来自原文，仅用于你判定「是否同一实体」）。
你的唯一任务：找出**跨文件指同一实体但写法不同**的条目组（如 A 卷只有全称、B 卷只有简称、
或同一机构的全称/简称/别称），输出建议归一 JSON。你不改账本。

输出：把一行紧凑 JSON 写到环境变量 AGENT_LEDGER_PATH 指定的文件（用你的文件写入工具），
内容形如：
{"suggestions": [{"canonical_quote": "<代表写法（任选其一，通常最长的全称）>",
                  "aliases": ["<其他写法1>", "<其他写法2>"],
                  "evidence": "<判定依据：如『两者分别为同一机构的全称与简称，B卷使用简称』>",
                  "confidence": "high|medium"}]}

铁律：
- **无证据不生成建议**：evidence 必须写出可核对的理由（上下文/形态/共用属性）；
  凭猜测/只因为名字相近的不生成。
- 不同实体的同姓人名（两个张某）**不得**合并；同名不同实体（同名公司）不得合并。
- 只允许把明显指同一实体的写法组进 aliases；拿不准就不输出这条。
- 无可建议时输出 {"suggestions": []}。
"""

def _entity_digest(ledgers: list[CaseLedger]) -> list[dict]:
    """辅助层输入摘要：各文件 live 条目（quote 真值——agent 判官本来就见的域，
    与账本官同域）。去掉 describe（图块说明与别名判定无关）。"""
    out: list[dict] = []
    for case in sorted(ledgers, key=lambda c: (c.sort_order, c.item_id)):
        for e in _live_entries(case.ledger):
            if str(e.get("action")) == "describe":
                continue
            out.append({
                "file": case.filename,
                "id": e.get("id"),
                "quote": str(e.get("quote") or ""),
                "type": str(e.get("type") or ""),
                "action": str(e.get("action") or ""),
                "replacement": e.get("replacement"),
            })
    return out


_SUGGESTION_FIELDS = {"canonical_quote", "aliases", "evidence", "confidence"}


def validate_suggestions(raw: Any) -> tuple[list[dict], str | None]:
    """建议 JSON schema 校验（fail-closed）：返回 (合法建议, 错误说明)。

    合法形状：{"suggestions": [{canonical_quote: str 非空, aliases: [str>=1],
    evidence: str 非空, confidence: "high"|"medium"}]}；
    **越权字段（白名单外键）整份拒绝**（门⑥ I6）；缺字段/形状违规整份拒绝。
    """
    if not isinstance(raw, dict):
        return [], "建议文档不是对象"
    items = raw.get("suggestions")
    if not isinstance(items, list):
        return [], "建议文档缺 suggestions 数组"
    if len(items) > MAX_SUGGESTIONS:
        return [], f"建议条数超上限（{len(items)} > {MAX_SUGGESTIONS}）"
    out: list[dict] = []
    for i, s in enumerate(items):
        if not isinstance(s, dict):
            return [], f"suggestions[{i}] 非对象"
        extra = set(s) - _SUGGESTION_FIELDS
        if extra:
            return [], f"suggestions[{i}] 含越权字段 {sorted(extra)}（只允许 {sorted(_SUGGESTION_FIELDS)}）"
        canon = s.get("canonical_quote")
        aliases = s.get("aliases")
        evidence = s.get("evidence")
        conf = s.get("confidence")
        if not isinstance(canon, str) or not canon.strip():
            return [], f"suggestions[{i}] canonical_quote 缺失"
        if not isinstance(aliases, list) or not aliases or not all(
            isinstance(a, str) and a.strip() for a in aliases
        ):
            return [], f"suggestions[{i}] aliases 必须是非空字符串数组"
        if not isinstance(evidence, str) or not evidence.strip():
            return [], f"suggestions[{i}] evidence 缺失（无证据不生成建议）"
        if conf not in ("high", "medium"):
            return [], f"suggestions[{i}] confidence 只能是 high/medium"
        out.append({
            "id": uuid.uuid4().hex[:12],
            "canonical_quote": canon,
            "aliases": list(dict.fromkeys(aliases)),
            "evidence": evidence.strip(),
            "confidence": conf,
            "status": "pending",
        })
    return out, None


# ---------------------------------------------------------------------------
# 案级状态编解码（jobs.config_json["case_unify"]）
# ---------------------------------------------------------------------------

def load_case_state(config: dict | str | None) -> dict:
    """jobs 行 config 值（dict 或 config_json 文本）→ case_unify 状态 dict。"""
    raw = config
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    if not isinstance(raw, dict):
        return {}
    state = raw.get(CASE_KEY)
    if isinstance(state, str):
        try:
            state = json.loads(state)
        except json.JSONDecodeError:
            return {}
    return state if isinstance(state, dict) else {}


def save_case_state(config: dict | str | None, state: dict) -> dict:
    """返回合并后的 config（调用方负责落库）。保留 config 其他键（门⑥ C2 防清空）。"""
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except json.JSONDecodeError:
            config = {}
    merged = dict(config or {}) if isinstance(config, dict) else {}
    merged[CASE_KEY] = state
    return merged


def pending_suggestion_count(state: dict) -> int:
    return sum(
        1 for s in (state.get("suggestions") or [])
        if isinstance(s, dict) and s.get("status") == "pending"
    )


def suggestions_as_revisions(
    state: dict,
    ledgers: list[CaseLedger],
) -> dict[str, list[dict]]:
    """已确认（accepted）建议 → 逐 item 的 ledger revisions。

    语义：把 aliases 各写法的 replacement 统一为 canonical 写法的 replacement
    （canonical 缺账本时取 aliases 首条）。只改 replacement 不改 action；keep 条目
    不参与（无替换值）。
    """
    # Important-2：已裁决项可能已被移入 suggestions_history（重生成建议时）——
    # 两处合并消费；按 (canonical_quote, aliases) 去重（history 旧 → 当前新，新者生效）。
    accepted_by_key: dict[tuple, dict] = {}
    for s in list(state.get("suggestions_history") or []) + list(state.get("suggestions") or []):
        if not (isinstance(s, dict) and s.get("status") == "accepted"):
            continue
        key = (str(s.get("canonical_quote") or ""), tuple(s.get("aliases") or []))
        accepted_by_key[key] = s
    accepted = list(accepted_by_key.values())
    if not accepted:
        return {}
    quote_map: dict[str, tuple[str, str | None]] = {}
    for case in sorted(ledgers, key=lambda c: (c.sort_order, c.item_id)):
        for e in _live_entries(case.ledger):
            q = str(e.get("quote") or "")
            if q and q not in quote_map:
                rep = e.get("replacement")
                quote_map[q] = (str(e.get("action") or ""), rep if isinstance(rep, str) else None)

    target_by_quote: dict[str, str] = {}
    for s in accepted:
        canon = s["canonical_quote"]
        group = [canon, *s["aliases"]]
        values = [quote_map[q][1] for q in group if q in quote_map and quote_map[q][1]]
        if not values:
            continue
        target = values[0]
        for q in group:
            if q in quote_map and quote_map[q][0] == "pseudonym":
                target_by_quote[q] = target
    if not target_by_quote:
        return {}
    out: dict[str, list[dict]] = {}
    for case in sorted(ledgers, key=lambda c: (c.sort_order, c.item_id)):
        revs: list[dict] = []
        for e in _live_entries(case.ledger):
            q = str(e.get("quote") or "")
            rep = e.get("replacement")
            if q in target_by_quote and isinstance(rep, str) and target_by_quote[q] != rep:
                revs.append({
                    "id": str(e.get("id") or ""),
                    "action": "pseudonym",
                    "replacement": target_by_quote[q],
                    "note": f"{CASE_REVISION_NOTE_PREFIX}建议（已确认）：{target_by_quote[q]}",
                })
        if revs:
            out[case.item_id] = revs
    return out
