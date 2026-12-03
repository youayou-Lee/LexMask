"""案级归一编排（Issue#403）：从 job 收集账本 → 规则层 → 落修订 → 建议层（可选）。

与 :mod:`app.services.case_unify_service`（纯函数）分工：本模块做 IO 接线
（JobStore / file_store / agent runtime），服务层可单测、编排层可集成测。

门⑥ 修复要点（2026-12-04）：
* **C1**：规则层钩子同时挂 ``jms.refresh_job_status`` 与队列
  ``SimpleTaskQueue._refresh_job_status``（识别工人真实动线）；确认入口另有
  fail-closed 兜底（见 ``ensure_rule_stage``）。
* **C3**：建议层输出契约与账本官同构——agent 把 JSON 写到 ``AGENT_LEDGER_PATH``，
  编排层从 ``result["ledger"]`` 读取（``AgentRuntime._run_task`` 解析 ledger_path）；
  任务书经真实通道下发（run 目录写任务书文件 + 把命令模板里的账本官任务书路径
  替换为本任务书路径；替换不中 → 显式失败，不静默）。
* **C4**：``generate_suggestions`` 为**同步**阻塞函数（内部 runtime.wait）；HTTP 层
  用 ``asyncio.to_thread`` + 后台任务调用，事件循环不冻结；开始即写
  ``suggestions_status="running"``（并发护栏真实生效）。
* **I3**：幂等指纹 = 账本内容哈希（item+entry 的四元组），内容变化必重跑；
  重跑**重建**本通道 revisions（先删 note 前缀旧条目）。
* **I8**：建议历史保留（重生成只替换 pending，已裁决项进 history），
  ``GET case-mapping`` 返回建议全量。
* **I10**：revisions 只写 AWAITING_REVIEW 的 item（不对已 COMPLETED 复活草稿）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.services.case_unify_service import (
    CASE_KEY,
    CASE_REVISION_NOTE_PREFIX,
    SUGGEST_SYSTEM_TASK,
    SUGGESTION_TIMEOUT_PER_ITEM_SEC,
    CaseLedger,
    _entity_digest,
    load_case_state,
    rule_unify,
    save_case_state,
    suggestions_as_revisions,
    validate_suggestions,
)

logger = logging.getLogger(__name__)

MAX_HISTORY = 200


class CaseUnifyError(Exception):
    """案级归一显式失败（规则层异常/前置不满足）——确认入口据此 fail-closed。"""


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
            # Minor-1：job_items 无文件名列——从 file_store 取（UUID 对用户不可读）
            filename=str((info or {}).get("original_filename")
                         or (info or {}).get("filename")
                         or it.get("file_id") or ""),
            ledger=ledger,
        ))
    return out


def collect_failed_items(store, job_id: str) -> list[dict]:
    """失败 item（I2 显式挂账载体：case-mapping 响应与前端警示的数据面）。"""
    from app.services.file_management_service import file_store
    from app.services.job_models import JobItemStatus

    failed: list[dict] = []
    for it in store.list_items(job_id):
        if it.get("status") != JobItemStatus.FAILED.value:
            continue
        info = file_store.get(str(it.get("file_id"))) or {}
        failed.append({
            "item_id": str(it.get("id") or ""),
            "filename": str(info.get("original_filename")
                            or info.get("filename")
                            or it.get("file_id") or ""),
            "status": "failed",
            "error": str(it.get("error_message") or ""),
        })
    return failed


def ledger_fingerprint(ledgers: list[CaseLedger]) -> str:
    """账本内容哈希（I3：item+条目(id,quote,action,replacement)），内容变化必换指纹。"""
    h = hashlib.sha256()
    for case in sorted(ledgers, key=lambda c: (c.sort_order, c.item_id)):
        h.update(case.item_id.encode("utf-8"))
        for e in case.ledger.get("entries") or []:
            if not isinstance(e, dict):
                continue
            h.update(json.dumps(
                [str(e.get("id") or ""), str(e.get("quote") or ""),
                 str(e.get("action") or ""), str(e.get("replacement") or ""),
                 str(e.get("page") if isinstance(e.get("page"), int) else "")],
                ensure_ascii=False,
            ).encode("utf-8"))
    return h.hexdigest()


def merge_revisions(existing: list | None, new: list[dict], *, source: str) -> list[dict]:
    """逐条目 revisions 合并（同 id 新值覆盖，保序）。

    **通道隔离（门⑥ New-2）**：只替换 source 匹配的旧条目（显式 ``source`` 字段，
    兼容历史按 note 前缀识别的旧条目），**绝不**清除另一通道的修订——此前按 note
    前缀一刀切会把规则层修订在「接受建议」时整批抹掉。
    """

    def _is_source(r: dict) -> bool:
        explicit = str(r.get("source") or "")
        if explicit:
            return explicit == source
        # 兼容无 source 的历史条目：按 note 内容细分通道（「案级归一建议」=suggestion）
        note = str(r.get("note") or "")
        if note.startswith(f"{CASE_REVISION_NOTE_PREFIX}建议"):
            return source == "suggestion"
        return source == "rule" and note.startswith(CASE_REVISION_NOTE_PREFIX)

    kept = [r for r in (existing or []) if isinstance(r, dict) and not _is_source(r)]
    tagged = []
    for r in new:
        if isinstance(r, dict):
            tagged.append({**r, "source": source})
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for r in kept + tagged:
        rid = str(r.get("id") or "")
        if not rid:
            continue
        if rid not in by_id:
            order.append(rid)
        by_id[rid] = r
    return [by_id[rid] for rid in order]


def _write_item_revisions(store, revisions_by_item: dict[str, list[dict]], *, source: str) -> int:
    """把案级 revisions 合并进各 item 的 review_draft（重建语义，I3/I10）。

    * 只对 AWAITING_REVIEW 的 item 写（不复活已 COMPLETED 草稿）；
    * 先删本通道旧条目（note 前缀），再写入新集合——避免陈旧 revision。
    """
    from app.services.job_models import JobItemStatus

    written = 0
    for item_id, revs in revisions_by_item.items():
        try:
            item = store.get_item(item_id)
        except KeyError:
            continue
        if not item or str(item.get("status")) != JobItemStatus.AWAITING_REVIEW.value:
            continue
        try:
            draft = store.get_item_review_draft(item_id)
        except KeyError:
            continue
        draft = dict(draft or {})
        draft["agent_md_ledger_revisions"] = merge_revisions(
            draft.get("agent_md_ledger_revisions"), revs, source=source
        )
        store.save_item_review_draft(item_id, draft)
        written += 1
    return written


def _prune_stale_revisions(store, job_id: str, *, source: str = "rule") -> None:
    """清理所有 item 中指定通道的旧 revisions（重跑规则层前先清，I3/New-2）。"""
    from app.services.job_models import JobItemStatus

    for it in store.list_items(job_id):
        if str(it.get("status")) != JobItemStatus.AWAITING_REVIEW.value:
            continue
        item_id = str(it.get("id") or "")
        try:
            draft = store.get_item_review_draft(item_id)
        except KeyError:
            continue
        if not draft:
            continue
        existing = draft.get("agent_md_ledger_revisions")
        if not isinstance(existing, list) or not existing:
            continue
        cleaned = merge_revisions(existing, [], source=source)
        if cleaned != existing:
            draft = dict(draft)
            if cleaned:
                draft["agent_md_ledger_revisions"] = cleaned
            else:
                draft.pop("agent_md_ledger_revisions", None)
            store.save_item_review_draft(item_id, draft)


def run_rule_stage(store, job_id: str, *, force: bool = False) -> dict[str, Any]:
    """规则层：收集 → 归一 → 重建修订 → 落案级状态。同步毫秒级。

    幂等：内容哈希指纹一致跳过（``force=True`` 强跑）。
    """
    job = store.get_job(job_id)
    if not job:
        raise CaseUnifyError("job 不存在")
    ledgers = collect_case_ledgers(store, job_id)
    if not ledgers:
        return {"status": "empty", "items": 0}

    state = load_case_state(_job_config(job))
    fingerprint = ledger_fingerprint(ledgers)
    rule_prev = state.get("rule") or {}
    if (
        not force
        and rule_prev.get("fingerprint") == fingerprint
        and state.get("status") == "done"
        and int(rule_prev.get("written_items") or 0) > 0
    ):
        # 幂等跳过要求「上次确有写入」：首次跑时 item 可能尚未到 AWAITING_REVIEW
        # （写入 0），待其可审阅后同指纹重跑必须补写（C1 补跑语义）。
        return {"status": "up-to-date", **rule_prev}

    try:
        result = rule_unify(ledgers)
    except Exception as exc:  # noqa: BLE001 - 规则层异常必须显式上抛（确认入口 fail-closed）
        state = {**state, "status": "failed", "error": f"rule_unify 异常：{exc!r}"}
        store.update_job_config(job_id, save_case_state(_job_config(job), state))
        raise CaseUnifyError(f"规则层失败：{exc!r}") from exc

    # 重建语义：先清本通道旧 revisions，再写新集合（I3）
    _prune_stale_revisions(store, job_id, source="rule")
    written = _write_item_revisions(store, result.revisions_by_item, source="rule")
    accepted_revs = suggestions_as_revisions(state, ledgers)
    if accepted_revs:
        written += _write_item_revisions(store, accepted_revs, source="suggestion")

    state = {
        **state,
        "status": "done",
        "error": None,
        "rule": {
            "fingerprint": fingerprint,
            "summary": result.summary,
            "conflicts": result.conflicts,
            "same_value_groups": result.same_value_groups,
            "revisions_by_item": result.revisions_by_item,
            "written_items": written,
        },
    }
    store.update_job_config(job_id, save_case_state(_job_config(job), state))
    logger.info(
        "[case-unify] job=%s items=%d conflicts=%d revised=%d written=%d",
        job_id[:8], len(ledgers), len(result.conflicts), result.requoted, written,
    )
    return {"status": "done", **state["rule"]}


def ensure_rule_stage(store, job) -> None:
    """确认入口兜底（C1）：state 缺失且账本齐（≥2 文件）→ 先同步跑规则层再判闸。"""
    job_id = str(job.get("id") or "")
    if not job_id:
        return
    state = load_case_state(_job_config(job))
    if state.get("status") in ("done", "failed"):
        return
    ledgers = collect_case_ledgers(store, job_id)
    if len(ledgers) < 2:
        return  # 单文件案无需案级归一
    run_rule_stage(store, job_id)


def _resolve_suggest_cmd(task_path: Path) -> list[str]:
    """构造建议层命令：复用生产 wrapper，把账本官任务书路径替换为建议任务书（C3）。

    wrapper 形态（AGENT_MD_AGENT_CMD）约定把任务书文件 cat 成 dsh 的任务文本；
    模板里找不到「账本官任务书」字样 → 显式失败（不静默用错任务书）。
    """
    import shlex

    from app.core.config import settings

    raw = str(getattr(settings, "AGENT_MD_AGENT_CMD", "") or "").strip()
    cmd = None
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list) and parsed:
            cmd = [str(x) for x in parsed]
    if cmd is None:
        cmd = shlex.split(raw) if raw else []
    if not cmd:
        raise CaseUnifyError("AGENT_MD_AGENT_CMD 未配置，无法生成建议")
    import re

    out: list[str] = []
    replaced = False
    task_str = str(task_path)
    # 生产 wrapper 形状：`... "$(cat /app/app/services/.../账本官任务书.md)"`——
    # 必须替换**整段 cat 参数**（含全路径），只换文件名会把路径拼成
    # `/docs//tmp/...`（门⑥ New-1）。正则匹配 `cat <...>账本官任务书.md` 整段。
    pattern = re.compile(r"cat\s+\"?[^\s\"]*账本官任务书\.md\"?")
    for part in cmd:
        if isinstance(part, str) and "账本官任务书" in part:
            new_part, n = pattern.subn(f"cat {shlex.quote(task_str)}", part)
            if n == 0 or "账本官任务书" in new_part:
                raise CaseUnifyError(
                    f"命令模板含任务书字样但形状不可识别（未完整替换 cat 任务书参数）：{part[:80]!r}"
                )
            out.append(new_part)
            replaced = True
        else:
            out.append(part)
    if not replaced:
        raise CaseUnifyError(
            "命令模板未含账本官任务书路径，无法下发建议任务书（不静默改用错任务书）"
        )
    return out


def generate_suggestions(store, job_id: str, runtime=None) -> dict[str, Any]:
    """辅助层（**同步阻塞**，C4）：一案一次 agent 调用产别名建议。

    失败 = 跳过建议 + 显式记录（``suggestions_status="failed"``），不阻断规则层结果。
    ``runtime`` 可注入（测试）；默认进程内 AgentRuntime。调用方负责放到线程里跑。
    """
    from app.services.agent_runtime import AgentRuntime, AgentRuntimeError

    job = store.get_job(job_id)
    if not job:
        raise CaseUnifyError("job 不存在")
    ledgers = collect_case_ledgers(store, job_id)
    if len(ledgers) < 2:
        state = {
            **load_case_state(_job_config(job)),
            "suggestions_status": "skipped",
            "suggestions_error": "单文件案无需别名建议",
            "suggestions": [],
        }
        store.update_job_config(job_id, save_case_state(_job_config(job), state))
        return {"status": "skipped", "suggestions": []}

    # 先落 running（真实并发护栏，I8）
    state = load_case_state(_job_config(job))
    state = {**state, "suggestions_status": "running", "suggestions_error": None}
    store.update_job_config(job_id, save_case_state(_job_config(job), state))

    digest = _entity_digest(ledgers)
    task_text = SUGGEST_SYSTEM_TASK + "\n输入实体清单（JSON）：\n" + json.dumps(digest, ensure_ascii=False)
    timeout = 180.0 + SUGGESTION_TIMEOUT_PER_ITEM_SEC * len(ledgers)

    suggestions: list[dict] = []
    error: str | None = None
    try:
        runtime = runtime or AgentRuntime()
        with tempfile.TemporaryDirectory(prefix="case-unify-") as tmp:
            run_dir = Path(tmp)
            task_path = run_dir / "case_unify_task.md"
            task_path.write_text(task_text, encoding="utf-8")
            spec = {
                "run_dir": str(run_dir),
                "md_path": str(run_dir / "digest.json"),
                "ledger_path": str(run_dir / "suggestions.json"),
                "spec_version": "1.0",
                "pages": 0,
                "timeout_sec": timeout,
                "event_key": f"case-unify-{job_id}",
                "agent_cmd": _resolve_suggest_cmd(task_path),
            }
            (run_dir / "digest.json").write_text(json.dumps(digest, ensure_ascii=False), encoding="utf-8")
            task_id = runtime.submit(run_dir, spec)
            result = runtime.wait(task_id, timeout + 60.0)
            if result.get("status") == "succeeded":
                # C3：与账本官同构——输出经 ledger_path 解析（result["ledger"]）
                raw_doc = result.get("ledger")
                suggestions, error = validate_suggestions(raw_doc)
            else:
                err = result.get("error") or {}
                error = f"agent 状态 {result.get('status')}（{err.get('code') or 'UNKNOWN'}）"
    except (CaseUnifyError, AgentRuntimeError) as exc:
        error = f"建议生成失败（跳过建议）：{exc}"
    except Exception as exc:  # noqa: BLE001 - 辅助层任何异常都只影响建议，不影响规则层
        logger.exception("[case-unify] suggestions crashed job=%s", job_id[:8])
        error = f"建议生成异常（跳过建议）：{exc!r}"

    # 历史保留（I8）：已裁决项进 history，新 pending 替换当前
    try:
        prev = load_case_state(_job_config(store.get_job(job_id)))
    except Exception:  # noqa: BLE001 - 读失败不能把状态永久停在 running
        prev = {}
    history = list(prev.get("suggestions_history") or [])
    for s in prev.get("suggestions") or []:
        if isinstance(s, dict) and s.get("status") in ("accepted", "rejected"):
            history.append(s)
    state = {
        **prev,
        "suggestions": suggestions,
        "suggestions_history": history[-MAX_HISTORY:],
        "suggestions_error": error,
        "suggestions_status": "done" if error is None else "failed",
        "suggestions_generated_at": datetime.now(UTC).isoformat(),
    }
    try:
        store.update_job_config(job_id, save_case_state(_job_config(store.get_job(job_id)), state))
    except Exception:  # noqa: BLE001 - 落库失败也要尽量把状态改回 failed（不永久 running）
        logger.exception("[case-unify] suggestions state persist failed job=%s", job_id[:8])
        try:
            store.merge_job_config(job_id, {CASE_KEY: {**state, "suggestions_status": "failed",
                                                       "suggestions_error": error or "状态落库失败"}})
        except Exception:  # noqa: BLE001
            logger.exception("[case-unify] suggestions state fallback persist failed")
    logger.info(
        "[case-unify] suggestions job=%s count=%d error=%s",
        job_id[:8], len(suggestions), (error or "")[:80],
    )
    return {"status": state["suggestions_status"], "suggestions": suggestions, "error": error}
