// Copyright 2026 LexMask Contributors

import { useCallback, useEffect, useRef, useState } from 'react';
import { useT } from '@/i18n';
import { Card, CardContent, CardHeader } from '@/components/ui/card';
import {
  getAgentMdRunEvents,
  getAgentMdTaskRunEvents,
  type AgentRunEvent,
  type AgentRunEventsResponse,
} from '@/services/jobsApi';
import {
  engineLabelKey,
  failureTitleKey,
  resolveEngine,
  runSummarySegments,
  timelineRows,
  type RunEventRow,
} from '@/features/agent-md/lib/run-view';

const POLL_INTERVAL_MS = 2000;

interface AgentRunTimelineProps {
  /** 批量任务详情：job/item 双 id 读 /jobs/.../run-events（既有通道）。 */
  jobId?: string;
  itemId?: string;
  /** 单文件供料线（Issue#375 run5）：按 agent-md 任务 id 读 /agent-md/{id}/run-events
   *  （单文件任务不在 jobs 表，任务详情路由不可达——结果页直接挂本组件）。 */
  taskId?: string;
  /** 任务非终态 = true：2s 轮询事件流；翻 false（终态）收尾再拉一次定帧（回放/审计）。 */
  active: boolean;
}

function stageLabel(t: (key: string) => string, stage: RunEventRow['stage']): string {
  if (!stage) return '';
  return t(`jobDetail.runTimeline.stage.${stage}`);
}

function countText(t: (key: string) => string, e: RunEventRow): string[] {
  const out: string[] = [];
  if (typeof e.pages === 'number') out.push(t('jobDetail.runTimeline.pages').replace('{n}', String(e.pages)));
  if (typeof e.entries === 'number') out.push(t('jobDetail.runTimeline.entries').replace('{n}', String(e.entries)));
  if (typeof e.replacements === 'number') {
    out.push(t('jobDetail.runTimeline.replacements').replace('{n}', String(e.replacements)));
  }
  if (typeof e.round === 'number') out.push(t('jobDetail.runTimeline.round').replace('{n}', String(e.round)));
  if (typeof e.ms === 'number' && e.ms >= 0) {
    out.push(t('jobDetail.runTimeline.ms').replace('{n}', String(Math.round(e.ms / 1000))));
  }
  return out;
}

function eventTime(ts: string): string {
  // ISO → 本地 HH:MM:SS；解析失败原样（空串行不渲染时间列）
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return ts;
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

/**
 * 任务详情 run 时间线（Issue#375 §6.2：盯着看 + 回放复盘/合规审计两用）。
 * 数据通道 = agent_runtime 过程事件接口（只读白名单事件）+ 既有 2s 轮询，无长连接。
 * 头部固定摘要区（§6.5）：本卷账本 N 条 · 自检 N 轮 · 复核包已生成——「结果不可复现，
 * 口径可复现」话术的落点；缺数据的段不出现（不编造）。
 * run_failed → 内嵌失败三段式卡（§4）：发生了什么·机读码→人话 / 你可以做什么·
 * 整卷重跑（从已完成判读继续，不重判）/ 为什么不自动降级——**不设 local 切换入口**。
 */
export function AgentRunTimeline({ jobId, itemId, taskId, active }: AgentRunTimelineProps) {
  const t = useT();
  const [data, setData] = useState<AgentRunEventsResponse | null>(null);
  const seqRef = useRef(0);

  const load = useCallback(async () => {
    const seq = ++seqRef.current;
    try {
      const next = taskId
        ? await getAgentMdTaskRunEvents(taskId)
        : await getAgentMdRunEvents(jobId ?? '', itemId ?? '');
      if (seq === seqRef.current) setData(next);
    } catch {
      // 事件流读取失败不打断详情页主内容；保留已有数据（若从未拿到则展示空态）
    }
  }, [jobId, itemId, taskId]);

  // 挂载/换 item → 拉一次（回放首帧）
  useEffect(() => {
    void load();
  }, [load]);

  // active 翻转：true→false（任务终态）收尾再拉一次定帧
  const prevActiveRef = useRef(active);
  useEffect(() => {
    if (prevActiveRef.current === active) return;
    prevActiveRef.current = active;
    if (!active) void load();
  }, [active, load]);

  // 活跃期 2s 轮询（§6.2：复用既有详情轮询节奏，不新增长连接）
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void load();
    }, POLL_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [active, load]);

  const rows = timelineRows(data?.events);
  const segments = runSummarySegments(
    data?.summary
      ? {
          entries: data.summary.entries,
          rounds: data.summary.rounds,
          review_pack: data.summary.review_pack,
        }
      : null,
  );
  const failedCode = data?.summary.failed_code ?? null;
  const engine = data?.engine ? resolveEngine(data.engine) : null;

  return (
    <Card data-testid="job-run-timeline">
      <CardHeader className="pb-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h3 className="text-sm font-semibold">{t('jobDetail.runTimeline.title')}</h3>
          {engine && (
            <span
              className="shrink-0 rounded-full border border-border bg-muted/40 px-2 py-0.5 text-2xs text-muted-foreground"
              data-testid="job-run-engine"
            >
              {t(engineLabelKey(engine))}
            </span>
          )}
          {/* 固定摘要（§6.5）：缺数据的段不出现 */}
          <span className="min-w-0 truncate text-xs text-muted-foreground" data-testid="job-run-summary">
            {segments
              .map((s) =>
                s.key === 'pack'
                  ? t('jobDetail.runSummary.pack')
                  : s.key === 'ledger'
                    ? t('jobDetail.runSummary.ledger').replace('{n}', String(s.n))
                    : t('jobDetail.runSummary.rounds').replace('{n}', String(s.n)),
              )
              .join(' · ')}
          </span>
        </div>
      </CardHeader>
      <CardContent className="space-y-1">
        {failedCode && (
          <RunFailureCard code={failedCode} />
        )}
        {rows.length === 0 && !failedCode ? (
          <p className="py-2 text-xs text-muted-foreground" data-testid="job-run-timeline-empty">
            {t('jobDetail.runTimeline.empty')}
          </p>
        ) : (
          <ol className="space-y-1">
            {rows.map((e, i) => (
              <li
                key={`${e.ts}-${i}-${e.event}`}
                className={`flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 rounded-lg border px-2.5 py-1.5 text-xs ${
                  e.failed
                    ? 'border-destructive/30 bg-destructive/5 text-destructive'
                    : 'border-border/70 bg-muted/25'
                }`}
                data-testid="job-run-timeline-row"
              >
                {e.ts && <span className="shrink-0 tabular-nums text-muted-foreground">{eventTime(e.ts)}</span>}
                <span className="shrink-0 font-medium">{t(e.titleKey)}</span>
                {e.stage && <span className="shrink-0 text-muted-foreground">{stageLabel(t, e.stage)}</span>}
                {countText(t, e).map((c, j) => (
                  <span key={j} className="shrink-0 text-muted-foreground">
                    {c}
                  </span>
                ))}
                {e.code && (
                  <span className="shrink-0 text-muted-foreground">
                    {t('agentMd.fail.diag')}：<code className="rounded bg-muted px-1">{e.code}</code>
                  </span>
                )}
              </li>
            ))}
          </ol>
        )}
        {(data?.dropped ?? 0) > 0 && (
          <p className="text-2xs text-muted-foreground" data-testid="job-run-dropped">
            {t('jobDetail.runTimeline.dropped').replace('{n}', String(data?.dropped ?? 0))}
          </p>
        )}
      </CardContent>
    </Card>
  );
}

/** §4 失败三段式卡（详情页紧凑版）：发生了什么 / 你可以做什么 / 为什么不自动降级。 */
function RunFailureCard({ code }: { code: string }) {
  const t = useT();
  return (
    <div
      className="rounded-xl border border-destructive/30 bg-destructive/5 p-3"
      data-testid="job-run-fail-card"
    >
      <div data-testid="job-run-fail-what">
        <p className="text-sm font-medium text-destructive">{t('agentMd.fail.whatTitle')}</p>
        <p className="mt-0.5 text-sm text-muted-foreground">{t(failureTitleKey(code))}</p>
        <p className="mt-1 text-xs text-muted-foreground">
          {`${t('agentMd.fail.diag')}：`}
          <code className="rounded bg-muted px-1">{code}</code>
        </p>
      </div>
      <div className="mt-2" data-testid="job-run-fail-action">
        <p className="text-sm font-medium">{t('agentMd.fail.actionTitle')}</p>
        <p className="mt-0.5 text-sm text-muted-foreground">{t('agentMd.fail.actionRedoQueue')}</p>
      </div>
      <div className="mt-2" data-testid="job-run-fail-why">
        <p className="text-sm font-medium">{t('agentMd.fail.whyTitle')}</p>
        <p className="mt-0.5 text-sm text-muted-foreground">{t('agentMd.fail.whyBody')}</p>
      </div>
    </div>
  );
}

export type { AgentRunEvent };
