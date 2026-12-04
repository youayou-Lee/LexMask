// Copyright 2026 LexMask Contributors
//
// Issue#414：供料模式多文件（一案）审阅步骤——案级映射表 + 文件列表 + 一键确认。
//
// 门⑥五审修复（2026-12-04）：
//   C1 settled 门控：存在非终态 item 时禁止确认（否则跨文件归一静默失效）；
//   C2 案级面板随 settled 刷新（refreshToken；进入时账本尚未落盘，不能只加载一次）；
//   I2 can_bulk_confirm 门控；I3 终态停轮询/performance=false/连续失败显式报错/cancelled 态；
//   I4 确认后 confirming 态直到 awaiting 清零 + result.failed 可见 + 失败行 error_message；
//   I5 导出用 triggerDownload（延迟 revoke）+ skipped 披露。

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useT } from '@/i18n';
import { commitAllReviews, getJob, type JobDetail } from '@/services/jobsApi';
import { fileApi } from '@/services/api';
import { triggerDownload } from '@/features/batch/hooks/use-batch-wizard-utils';
import { useAuth } from '@/features/auth/auth-context';
import { Button } from '@/components/ui/button';
import { CaseMappingPanel } from '@/features/batch/components/case-mapping-panel';

const POLL_MS = 3000;
/** 非终态集合（settled = 全部 item 不在其中）。 */
const BUSY_ITEM_STATUSES = new Set([
  'pending',
  'queued',
  'processing',
  'parsing',
  'ner',
  'vision',
  'redacting',
  'review_approved',
]);

export const CASE_JOB_KEY = 'agent-md.active-case-job';

export type CaseReviewPhase = 'processing' | 'awaiting_review' | 'completed' | 'partial' | 'failed';

interface StepCaseReviewProps {
  jobId: string;
  onNewUpload: () => void;
}

export function StepCaseReview({ jobId, onNewUpload }: StepCaseReviewProps) {
  const t = useT();
  const { status: authStatus } = useAuth();
  const canBulkConfirm = authStatus?.can_bulk_confirm === true;
  const [job, setJob] = useState<JobDetail | null>(null);
  const [phase, setPhase] = useState<CaseReviewPhase>('processing');
  const [settled, setSettled] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pollError, setPollError] = useState<string | null>(null);
  const [msg, setMsg] = useState<{ text: string; tone: 'ok' | 'err' | 'warn' } | null>(null);
  const [mappingRev, setMappingRev] = useState(0);
  const mountedRef = useRef(true);
  const failuresRef = useRef(0);
  const settledRef = useRef(false);
  const confirmingRef = useRef(false);

  useEffect(() => {
    localStorage.setItem(CASE_JOB_KEY, jobId);
    return () => {
      localStorage.removeItem(CASE_JOB_KEY);
    };
  }, [jobId]);

  const applyDetail = useCallback(
    (detail: JobDetail) => {
      const items = detail.items ?? [];
      const anyFailed = items.some((it) => it.status === 'failed');
      const anyAwaiting = items.some((it) => it.status === 'awaiting_review');
      const completedCount = items.filter((it) => it.status === 'completed').length;
      const allCompleted = items.length > 0 && completedCount === items.length;
      const allSettled = items.length > 0 && items.every((it) => !BUSY_ITEM_STATUSES.has(it.status));
      setJob(detail);
      setSettled(allSettled);
      if (!settledRef.current && allSettled) {
        // C2：账本落盘（settled）后刷新案级面板（进入时面板加载过早，账本尚未就绪）
        setMappingRev((v) => v + 1);
      }
      settledRef.current = allSettled;

      let next: CaseReviewPhase = 'processing';
      if (allCompleted) next = 'completed';
      else if (anyAwaiting) next = 'awaiting_review';
      else if (allSettled) {
        // 无 busy 且无 awaiting（含 failed/cancelled 混合）→ 收口，不再永久「识别中」
        next = completedCount > 0 ? 'partial' : 'failed';
      }
      setPhase(next);

      // I4（六审 Important-1）：确认中状态复位——
      //   a) awaiting 清零且全终态 → 完成；
      //   b) 全部 awaiting item 均带 error_message（后台渲染失败但状态保持 awaiting）
      //      → 复位 confirming + 警示（否则按钮永久「确认中…」不可重试）。
      const awaitingItems = items.filter((it) => it.status === 'awaiting_review');
      if (confirmingRef.current && allSettled && !anyAwaiting) {
        confirmingRef.current = false;
        setConfirming(false);
        setMsg(
          anyFailed
            ? {
                text: t('agentMd.caseConfirmDoneWithFailed').replace(
                  '{n}', String(items.filter((it) => it.status === 'failed').length)),
                tone: 'warn',
              }
            : { text: t('agentMd.caseConfirmDone'), tone: 'ok' },
        );
      } else if (
        confirmingRef.current
        && awaitingItems.length > 0
        && awaitingItems.every((it) => Boolean(it.error_message))
      ) {
        confirmingRef.current = false;
        setConfirming(false);
        setMsg({
          text: t('agentMd.caseConfirmStuck').replace('{n}', String(awaitingItems.length)),
          tone: 'err',
        });
      }
    },
    [t],
  );

  const load = useCallback(async () => {
    try {
      const detail = await getJob(jobId, { performance: false }); // I3：轻量轮询
      if (!mountedRef.current) return;
      failuresRef.current = 0;
      setPollError(null);
      applyDetail(detail);
    } catch (exc) {
      if (!mountedRef.current) return;
      failuresRef.current += 1;
      if (failuresRef.current >= 3) {
        // I3：连续失败显式报错并停轮询（不留死黑盒）
        setPollError(exc instanceof Error ? exc.message : String(exc));
      }
    }
  }, [jobId, applyDetail]);

  // I3：终态（completed/partial/failed）停轮询；轮询错误 3 连后也停
  const stopped = pollError !== null || phase === 'completed' || phase === 'partial' || phase === 'failed';
  useEffect(() => {
    mountedRef.current = true;
    void load();
    if (stopped) return () => undefined as void;
    const timer = window.setInterval(() => {
      void load();
    }, POLL_MS);
    return () => {
      mountedRef.current = false;
      window.clearInterval(timer);
    };
  }, [load, stopped]);

  const items = job?.items ?? [];
  const awaitingCount = items.filter((it) => it.status === 'awaiting_review').length;
  const completedCount = items.filter((it) => it.status === 'completed').length;
  const failedItems = items.filter((it) => it.status === 'failed');
  const cancelledItems = items.filter((it) => it.status === 'cancelled');

  const statusLabel = useMemo(() => {
    if (phase === 'completed') {
      return t('agentMd.caseStatusCompleted')
        .replace('{done}', String(completedCount))
        .replace('{total}', String(items.length));
    }
    if (phase === 'failed' || phase === 'partial') {
      return t('agentMd.caseStatusFailed').replace('{n}', String(failedItems.length));
    }
    if (phase === 'awaiting_review') {
      const base = t('agentMd.caseStatusAwaiting').replace('{n}', String(awaitingCount));
      return settled ? base : `${base}${t('agentMd.caseStatusStillProcessing')}`;
    }
    return t('agentMd.caseStatusProcessing')
      .replace('{done}', String(completedCount))
      .replace('{total}', String(items.length));
  }, [phase, awaitingCount, completedCount, failedItems.length, items.length, settled, t]);

  const onConfirmAll = useCallback(async () => {
    if (confirming || !settled || awaitingCount === 0 || !canBulkConfirm) return;
    setBusy(true);
    setMsg(null);
    confirmingRef.current = true;
    setConfirming(true);
    try {
      // 六审 Important-1：/review/commit-all 为后台 ack（failed 字段恒空），结果一律由
      // 轮询呈现（失败行 error_message + 卡死复位提示）。
      await commitAllReviews(jobId);
      await load();
    } catch (exc) {
      confirmingRef.current = false;
      setConfirming(false);
      setMsg({ text: exc instanceof Error ? exc.message : String(exc), tone: 'err' });
    } finally {
      setBusy(false);
    }
  }, [confirming, settled, awaitingCount, canBulkConfirm, jobId, load, t]);

  const onExport = useCallback(async () => {
    const completedItems = items.filter((it) => it.status === 'completed');
    if (!completedItems.length) return;
    setBusy(true);
    setMsg(null);
    try {
      const blob = await fileApi.batchDownloadZip(
        completedItems.map((it) => it.file_id),
        true,
        jobId,
      );
      // I5：延迟 revoke（复用既有 triggerDownload 约定，同步 revoke 会取消部分浏览器下载）
      triggerDownload(blob, 'case_redacted.zip');
      const manifest = (blob as Blob & {
        batchManifest?: { skipped_count?: number; included_count?: number };
      }).batchManifest;
      if (manifest && (manifest.skipped_count ?? 0) > 0) {
        setMsg({
          text: t('agentMd.caseExportPartial')
            .replace('{included}', String(manifest.included_count ?? completedItems.length))
            .replace('{skipped}', String(manifest.skipped_count ?? 0)),
          tone: 'warn',
        });
      } else {
        setMsg({ text: t('agentMd.caseExportStarted'), tone: 'ok' });
      }
    } catch (exc) {
      setMsg({ text: exc instanceof Error ? exc.message : String(exc), tone: 'err' });
    } finally {
      setBusy(false);
    }
  }, [items, jobId, t]);

  const itemStatusLabel = useCallback(
    (status: string) => {
      const key = `agentMd.caseItemStatus.${status}`;
      const label = t(key);
      return label === key ? status : label;
    },
    [t],
  );

  return (
    <section className="flex flex-col gap-3" data-testid="agent-md-step-case-review">
      <p className="rounded-lg border border-border bg-muted/40 px-3 py-2 text-sm" data-testid="case-status">
        {statusLabel}
      </p>
      {pollError && (
        <p
          className="rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive"
          data-testid="case-poll-error"
        >
          {t('agentMd.casePollError')}
          {pollError}{' '}
          <button type="button" className="underline" onClick={() => { setPollError(null); void load(); }}>
            {t('agentMd.caseRetry')}
          </button>
        </p>
      )}
      {msg && (
        <p
          className={
            msg.tone === 'err'
              ? 'rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive'
              : msg.tone === 'warn'
                ? 'rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800'
                : 'rounded-lg border border-border bg-muted/30 px-3 py-2 text-sm text-foreground'
          }
          data-testid="case-msg"
        >
          {msg.text}
        </p>
      )}

      {/* C2：refreshToken 随 settled/确认推进刷新案级面板 */}
      <CaseMappingPanel jobId={jobId} refreshToken={mappingRev} />

      <div className="rounded-xl border border-border bg-card">
        <div className="border-b px-3 py-2 text-sm font-medium">{t('agentMd.caseFilesTitle')}</div>
        <ul className="divide-y">
          {items.map((it) => (
            <li key={it.id} className="flex items-center justify-between gap-3 px-3 py-2 text-sm">
              <span className="min-w-0 flex-1 truncate" title={it.filename}>
                {it.filename ?? it.file_id}
              </span>
              {it.error_message && (
                <span className="max-w-[40%] truncate text-xs text-red-600" title={it.error_message}>
                  {it.error_message}
                </span>
              )}
              <span
                className={
                  it.status === 'completed'
                    ? 'text-emerald-700'
                    : it.status === 'failed'
                      ? 'text-red-600'
                      : 'text-slate-500'
                }
                data-testid={`case-file-status-${it.id}`}
              >
                {itemStatusLabel(it.status)}
              </span>
            </li>
          ))}
        </ul>
        {failedItems.length > 0 && (
          <p className="border-t px-3 py-2 text-xs text-red-600" data-testid="case-failed-note">
            {t('agentMd.caseFailedNote').replace('{n}', String(failedItems.length))}
          </p>
        )}
        {cancelledItems.length > 0 && (
          <p className="border-t px-3 py-2 text-xs text-amber-700" data-testid="case-cancelled-note">
            {t('agentMd.caseCancelledNote').replace('{n}', String(cancelledItems.length))}
          </p>
        )}
      </div>

      {!canBulkConfirm && (
        <p className="text-xs text-muted-foreground" data-testid="case-no-permission">
          {t('agentMd.caseNoBulkPermission')}
        </p>
      )}

      <div className="flex flex-wrap items-center gap-2">
        {phase !== 'completed' && (
          <Button
            onClick={() => void onConfirmAll()}
            disabled={busy || confirming || !settled || awaitingCount === 0 || !canBulkConfirm}
            data-testid="case-confirm-all"
            title={!settled ? t('agentMd.caseNotSettledHint') : undefined}
          >
            {confirming ? t('agentMd.caseConfirming') : t('agentMd.caseConfirmAll')}
          </Button>
        )}
        <Button variant="outline" onClick={() => void onExport()} disabled={busy || confirming || completedCount === 0}
                data-testid="case-export">
          {completedCount === items.length ? t('agentMd.caseExport') : t('agentMd.caseExportPartialBtn')}
        </Button>
        <Button variant="ghost" onClick={onNewUpload} data-testid="case-new-upload">
          {t('agentMd.newUpload')}
        </Button>
      </div>
    </section>
  );
}
