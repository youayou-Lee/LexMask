"""案级归一编排（Issue#403）：从 job 收集账本 → 规则层 → 落修订 → 建议层（可选）。

与 :mod:`app.services.case_unify_service`（纯函数）分工：本模块做 IO 接线
（JobStore / file_store / agent runtime），服务层可单测、编排层可集成测。
"""
from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path
from typing import Any

from app.services.case_unify_service import (
    SUGGEST_SYSTEM_TASK,
    SUGGESTION_TIMEOUT_PER_ITEM_SEC,
    CaseLedger,
    RuleUnifyResult,
    _entity_digest,
    load_case_state,
    rule_unify,
    save_case_state,
    suggestions_as_revisions,
    validate_suggestions,
)

logger = logging.getLogger(__name__)


def _job_config(job: dict[str, Any]) -> dict:
    """jobs 行 → config dict（DB 原始键 config_json[TEXT]，或已解析的 config）。"""
    raw = (job or {}).get("config")
    if raw is None:
        raw = (job or {}).get("config_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


class CaseUnifyError(Exception):
    """案级归一显式失败（规则层异常/前置不满足）——确认入口据此 fail-closed。"""


def collect_case_ledgers(store, job_id: str) -> list[CaseLedger]:
    """job 内全部 skill 草稿账本快照（按 item 排序；无草稿的 item 跳过并披露）。"""
    from app.services.agent_md_batch import AGENT_MD_DRAFT_KEY
    from app.services.file_management_service import file_store

    out: list[CaseLedger] = []
    items = sorted(store.list_items(job_id), key=lambda it: (it.get("sort_order") or 0, it.get("id")))
    for it in items:
        info = file_store.get(str(it.get("file_id")))
        draft = (info or {}).get(AGENT_MD_DRAFT_KEY)
        ledger = draft.get("ledger") if isinstance(draft, dict) else None
        if not (isinstance(ledger, dict) and isinstance(ledger.get("entries"), list)):
            continue
        out.append(CaseLedger(
            item_id=str(it["id"]),
            sort_order=int(it.get("sort_order") or 0),
            filename=str(it.get("filename") or it.get("file_id") or ""),
            ledger=ledger,
        ))
    return out


def merge_revisions(existing: list | None, new: list[dict]) -> list[dict]:
    """逐条目 revisions 合并（同 id 新值覆盖，保序）。"""
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for r in (existing or []) + list(new):
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or "")
        if not rid:
            continue
        if rid not in by_id:
            order.append(rid)
        by_id[rid] = r
    return [by_id[rid] for rid in order]


def _write_item_revisions(store, revisions_by_item: dict[str, list[dict]]) -> int:
    """把规则层 revisions 合并进各 item 的 review_draft（agent_md_ledger_revisions）。

    与用户手工改判同通道（既有 commit 重跑通道消费）——案级修订来源标记在 note。
    返回写入的 item 数。
    """
    written = 0
    for item_id, revs in revisions_by_item.items():
        draft = store.get_item_review_draft(item_id)
        draft = dict(draft or {})
        draft["agent_md_ledger_revisions"] = merge_revisions(
            draft.get("agent_md_ledger_revisions"), revs
        )
        store.save_item_review_draft(item_id, draft)
        written += 1
    return written


def run_rule_stage(store, job_id: str) -> dict[str, Any]:
    """规则层：收集 → 归一 → 写修订 → 落案级状态。同步毫秒级，可在状态刷新处直接调。

    幂等：以「item 账本指纹」（item_id+条目数）为 ran 标记；相同指纹重复调用跳过。
    """
    job = store.get_job(job_id)
    if not job:
        raise CaseUnifyError("job 不存在")
    ledgers = collect_case_ledgers(store, job_id)
    if not ledgers:
        return {"status": "empty", "items": 0}

    state = load_case_state(_job_config(job))
    fingerprint = "|".join(
        f"{c.item_id}:{len(c.ledger.get('entries') or [])}" for c in ledgers
    )
    rule_prev = state.get("rule") or {}
    if rule_prev.get("fingerprint") == fingerprint and state.get("status") == "done":
        return {"status": "up-to-date", **rule_prev}

    try:
        result: RuleUnifyResult = rule_unify(ledgers)
    except Exception as exc:  # noqa: BLE001 - 规则层异常必须显式上抛（确认入口 fail-closed）
        state = {**state, "status": "failed", "error": f"rule_unify 异常：{exc!r}"}
        config = save_case_state(_job_config(job), state)
        store.update_job_config(job_id, config)
        raise CaseUnifyError(f"规则层失败：{exc!r}") from exc

    written = _write_item_revisions(store, result.revisions_by_item)
    # 已确认建议的修订同样并回（重跑规则后仍生效）
    accepted_revs = suggestions_as_revisions(state, ledgers)
    if accepted_revs:
        written += _write_item_revisions(store, accepted_revs)

    state = {
        **state,
        "status": "done",
        "error": None,
        "rule": {
            "fingerprint": fingerprint,
            "summary": result.summary,
            "conflicts": result.conflicts,
            "revisions_by_item": result.revisions_by_item,
            "written_items": written,
        },
    }
    config = save_case_state(_job_config(job), state)
    store.update_job_config(job_id, config)
    logger.info(
        "[case-unify] job=%s items=%d conflicts=%d revised=%d written=%d",
        job_id[:8], len(ledgers), len(result.conflicts), result.requoted, written,
    )
    return {"status": "done", **state["rule"]}


async def generate_suggestions(store, job_id: str, runtime=None) -> dict[str, Any]:
    """辅助层：一案一次 agent 调用产别名建议（建议制；失败=跳过+显式记录）。

    ``runtime`` 可注入（测试）；默认用进程内 AgentRuntime。输入摘要只含账本
    实体清单（agent 判官同域），输出 schema fail-closed（无证据整份拒绝）。
    """
    from app.services.agent_runtime import AgentRuntime, AgentRuntimeError

    job = store.get_job(job_id)
    if not job:
        raise CaseUnifyError("job 不存在")
    ledgers = collect_case_ledgers(store, job_id)
    if len(ledgers) < 2:
        state = {
            **load_case_state(_job_config(job)),
            "suggestions": [],
            "suggestions_error": "单文件案无需别名建议",
            "suggestions_status": "skipped",
        }
        store.update_job_config(job_id, save_case_state(_job_config(job), state))
        return {"status": "skipped", "suggestions": []}

    digest = _entity_digest(ledgers)
    task = SUGGEST_SYSTEM_TASK + "\n输入实体清单（JSON）：\n" + json.dumps(digest, ensure_ascii=False)
    timeout = 180.0 + SUGGESTION_TIMEOUT_PER_ITEM_SEC * len(ledgers)

    runtime = runtime or AgentRuntime()
    with tempfile.TemporaryDirectory(prefix="case-unify-") as tmp:
        run_dir = Path(tmp)
        spec = {
            "run_dir": str(run_dir),
            "md_path": str(run_dir / "digest.json"),
            "ledger_path": str(run_dir / "suggestions.json"),
            "spec_version": "1.0",
            "pages": 0,
            "timeout_sec": timeout,
            "event_key": f"case-unify-{job_id}",
            "task_text": task,
        }
        (run_dir / "digest.json").write_text(json.dumps(digest, ensure_ascii=False), encoding="utf-8")
        try:
            task_id = runtime.submit(run_dir, spec)
            result = runtime.wait(task_id, timeout + 60.0)
        except AgentRuntimeError as exc:
            state = {
                **load_case_state(_job_config(job)),
                "suggestions": [],
                "suggestions_error": f"agent 运行时失败（跳过建议）：{exc}",
                "suggestions_status": "failed",
            }
            store.update_job_config(job_id, save_case_state(_job_config(job), state))
            return {"status": "failed", "error": str(exc), "suggestions": []}

    suggestions: list[dict] = []
    error: str | None = None
    if result.get("status") == "succeeded":
        raw_text = ""
        finals = result.get("finals") or result.get("messages") or []
        for m in finals if isinstance(finals, list) else []:
            if isinstance(m, dict) and m.get("role") == "assistant":
                raw_text = str(m.get("content") or "")
        if not raw_text:
            raw_text = str(result.get("answer") or "")
        try:
            parsed = json.loads(_extract_json_object(raw_text))
        except (json.JSONDecodeError, ValueError) as exc:
            parsed, parse_err = None, f"建议输出不是合法 JSON：{exc!r}"
            suggestions, error = [], parse_err
        if parsed is not None:
            suggestions, error = validate_suggestions(parsed)
    else:
        error = f"agent 状态 {result.get('status')}"

    state = {
        **load_case_state(_job_config(job)),
        "suggestions": suggestions,
        "suggestions_error": error,
        "suggestions_status": "done" if error is None else "failed",
    }
    store.update_job_config(job_id, save_case_state(_job_config(job), state))
    logger.info(
        "[case-unify] suggestions job=%s count=%d error=%s",
        job_id[:8], len(suggestions), (error or "")[:80],
    )
    return {"status": state["suggestions_status"], "suggestions": suggestions, "error": error}


def _extract_json_object(text: str) -> str:
    """从可能含说明文字的输出里取第一个 JSON 对象（简单括号配平）。"""
    start = text.find("{")
    if start < 0:
        raise ValueError("输出中无 JSON 对象")
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise ValueError("JSON 对象未闭合")
