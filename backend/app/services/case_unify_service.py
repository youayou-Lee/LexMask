"""案级归一（Issue#403）：跨文件统一化名 + 案级编号 + 别名建议（建议制）。

背景：供料批量逐文件独立出稿，化名由各文件账本官现场起名 ⇒ 同实体跨文件异名/
未归一/撞号。本模块在「全部 item 账本草稿齐」与「确认出稿」之间插案级阶段：

* **规则层（确定性、同步、毫秒级）**：``rule_unify`` 纯函数——
  1. 跨文件同 quote（原文完全相同）统一到同一 action+replacement（首现值胜，
     异值记冲突并按 tie-break「文件序→条目序」统一）；
  2. 化名案级重编号：人名 ``姓某N`` / 机构 ``某类别N`` 按案内首现顺序连续编号，
     消除「不同实体同号」与「同实体异号」；
  3. 产出逐条目 ``revisions``（只在目标值 ≠ 当前值时才列，最小改动面）。
  mask 不动（星号=值函数天然一致）；keep 不动。
* **辅助层（一案一次 agent 调用，建议制）**：``suggest_aliases``——
  输入各文件实体清单，输出「建议归一」候选（同实体不同写法：全称/简称/变体），
  **必须带证据字段**（上下文/判定理由），无证据不生成；结果只进建议清单，
  用户逐条确认后才折成 revisions（D2/D6：规则层自动、别名走确认）。
* **存储**：案级状态落 ``jobs.config_json["case_unify"]``（派生视图 + 建议清单，
  非第二真源——账本仍是唯一真源）；逐 item revisions 合并进
  ``job_items.review_draft_json['agent_md_ledger_revisions']``（既有改判重跑通道，
  确认出稿零模型调用）。
* **失败语义**（方案 §失败语义）：辅助层失败 → 跳过建议（规则层结果保留）+ 显式
  记录；规则层绝不静默产出坏结果（冲突逐条入清单）。

PII：本模块只在服务端内存/本地存储内比对账本引文（真值）——与账本官同域，
不出门。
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
    requoted: int = 0  # 因冲突被统一改写的条目数
    summary: dict[str, Any] = field(default_factory=dict)


def _live_entries(ledger: dict[str, Any]) -> list[dict]:
    entries = ledger.get("entries") if isinstance(ledger, dict) else None
    return [
        e for e in (entries or [])
        if isinstance(e, dict) and e.get("action") in ("mask", "pseudonym", "describe")
    ]


def _pseudonym_family(replacement: str) -> tuple[str, str] | None:
    """化名 → (family 前缀, 类别 tag)；非约定化名形态返回 None（不参与重编号）。

    人名「张某1」→ ("张", "person")；机构「某运输公司1」→ ("某运输公司", "org")。
    """
    m = _PERSON_PSEUDONYM_RE.match(replacement)
    if m and m.group("head") != "某":
        return m.group("head"), "person"
    m = _ORG_PSEUDONYM_RE.match(replacement)
    if m:
        return m.group("head"), "org"
    return None


def rule_unify(ledgers: list[CaseLedger]) -> RuleUnifyResult:
    """规则层确定性归一（纯函数；顺序稳定 = tie-break 可复现）。

    遍历顺序 = (item.sort_order, 条目在账本中的顺序)——「案内首现」即此序，
    D7 tie-break 钉死为 (实体首现位置, 文件序) 的字典序，可复现。
    """
    result = RuleUnifyResult()
    ordered = sorted(ledgers, key=lambda c: (c.sort_order, c.item_id))

    # ① 跨文件同 quote → 统一 action+replacement（首现值胜）
    canonical: dict[str, tuple[str, str | None]] = {}
    for case in ordered:
        for e in _live_entries(case.ledger):
            quote = str(e.get("quote") or "")
            if not quote:
                continue
            action = str(e.get("action") or "")
            rep = e.get("replacement")
            rep_s = rep if isinstance(rep, str) else None
            if quote not in canonical:
                canonical[quote] = (action, rep_s)
                continue
            want_action, want_rep = canonical[quote]
            if (action, rep_s) != (want_action, want_rep):
                if want_action == "describe":
                    # describe 说明允许不同文件文本不同（各自图块内容不同）——
                    # 不是冲突，跳过（图块按文件独立）
                    continue
                result.conflicts.append({
                    "quote": quote,
                    "kept": {"action": want_action, "replacement": want_rep},
                    "dropped": {"action": action, "replacement": rep_s},
                    "item_id": case.item_id,
                    "entry_id": e.get("id"),
                })

    # ② 化名案级重编号：按 (family, 首现序) 连续编号
    family_next: dict[tuple[str, str], int] = {}
    target_rep: dict[tuple[str, str], str] = {}  # (item_id, entry_id) → 目标替换值
    seen_family_value: dict[str, str] = {}  # 原 replacement → 目标 replacement（同值同改）

    for case in ordered:
        for e in _live_entries(case.ledger):
            if str(e.get("action") or "") != "pseudonym":
                continue
            rep = e.get("replacement")
            if not isinstance(rep, str):
                continue
            # 先经 ① 统一：若该 quote 在 canonical 中被别的文件先定义，用 canonical 值
            quote = str(e.get("quote") or "")
            canon = canonical.get(quote)
            effective = canon[1] if (canon and canon[0] == "pseudonym" and canon[1]) else rep
            if effective in seen_family_value:
                target_rep[(case.item_id, str(e.get("id") or ""))] = seen_family_value[effective]
                continue
            fam = _pseudonym_family(effective)
            if fam is None:
                target_rep[(case.item_id, str(e.get("id") or ""))] = effective
                continue
            head, tag = fam
            n = family_next.get((head, tag), 0) + 1
            family_next[(head, tag)] = n
            # 人名「姓某N」保「某」占位（张某1→张某2）；机构 head 已含前缀「某」
            new_rep = f"{head}某{n}" if tag == "person" else f"{head}{n}"
            seen_family_value[effective] = new_rep
            target_rep[(case.item_id, str(e.get("id") or ""))] = new_rep

    # ③ 产出最小改动 revisions
    for case in ordered:
        revs: list[dict] = []
        for e in _live_entries(case.ledger):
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
            if action == "pseudonym":
                want_rep = target_rep.get((case.item_id, eid), want_rep)
            if want_action != action:
                revs.append({"id": eid, "action": want_action, "replacement": want_rep,
                             "note": "案级归一：跨文件同原文统一判定"})
                result.requoted += 1
                continue
            if want_rep is not None and want_rep != rep_s:
                revs.append({"id": eid, "action": action, "replacement": want_rep,
                             "note": "案级归一：同实体化名统一/编号重排"})
                result.requoted += 1
        if revs:
            result.revisions_by_item[case.item_id] = revs

    result.summary = {
        "items": len(ledgers),
        "entries": sum(len(_live_entries(c.ledger)) for c in ledgers),
        "conflicts": len(result.conflicts),
        "revised_entries": result.requoted,
        "families": {f"{head}/{tag}": n for (head, tag), n in family_next.items()},
    }
    return result


# ---------------------------------------------------------------------------
# 辅助层：别名建议（一案一次 agent 调用，建议制）
# ---------------------------------------------------------------------------

SUGGEST_SYSTEM_TASK = """你是供料线的案级归一建议官。输入是一批案件材料各自脱敏账本里的实体清单
（含原文 quote——这些值来自原文，仅用于你判定「是否同一实体」）。
你的唯一任务：找出**跨文件指同一实体但写法不同**的条目组（如 A 卷只有全称、B 卷只有简称、
或同一机构的全称/简称/别称），输出建议归一 JSON。你不改账本。

输出（一行紧凑 JSON，不写别的）：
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
    """辅助层输入摘要：各文件 live 条目（不含 mask 的星号值明文？——写 quote 真值，
    这是 agent 判官本来就见的域）。去掉 describe（图块说明与别名无关）。"""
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


def validate_suggestions(raw: Any) -> tuple[list[dict], str | None]:
    """建议 JSON schema 校验（fail-closed）：返回 (合法建议, 错误说明)。

    合法形状：{"suggestions": [{canonical_quote: str 非空, aliases: [str>=1],
    evidence: str 非空, confidence: "high"|"medium"}]}；越界/缺字段整份拒绝。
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

def load_case_state(config: dict | None) -> dict:
    raw = (config or {}).get(CASE_KEY)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def save_case_state(config: dict | None, state: dict) -> dict:
    """返回合并后的 config（调用方负责落库）。"""
    merged = dict(config or {})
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
    accepted = [
        s for s in (state.get("suggestions") or [])
        if isinstance(s, dict) and s.get("status") == "accepted"
    ]
    if not accepted:
        return {}
    # quote → replacement（含 action）索引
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
                    "note": f"案级建议归一（已确认）：{target_by_quote[q]}",
                })
        if revs:
            out[case.item_id] = revs
    return out
