// Copyright 2026 LexMask Contributors
//
// Issue#414：供料模式多文件（一案）审阅步骤——案级映射表 + 文件列表 + 一键确认。
//
// 复用批量链引擎（agent_batch job + #403 案级归一），但界面留在供料动线内：
//   顶部 CaseMappingPanel（实体聚合/冲突/同值组/别名建议制）
//   → 文件列表逐件状态（识别中/待审/完成/失败）
//   → 一键确认整案（案级闸：pending 建议 → 409 用户可见）
//   → 全完成 → 导出整案（redacted zip）

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useT } from '@/i18n';
import { commitAllReviews, getJob, type JobDetail } from '@/services/jobsApi';
import { fileApi } from '@/services/api';
import { Button } from '@/components/ui/button';
import { CaseMappingPanel } from '@/features/batch/components/case-mapping-panel';

const POLL_MS = 3000;

export type CaseReviewPhase = 'processing' | 'awaiting_review' | 'completed' | 'failed';

interface StepCaseReviewProps {
  jobId: string;
  onNewUpload: () => void;
}

export function StepCaseReview({ jobId, onNewUpload }: StepCaseReviewProps) {
  const t = useT();
  const [job, setJob] = useState<JobDetail | null>(null);
  const [phase, setPhase] = useState<CaseReviewPhase>('processing');
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ text: string; tone: 'ok' | 'err' | 'warn' } | null>(null);
  const mountedRef = useRef(true);

  const load = useCallback(async () => {
    try {
      const detail = await getJob(jobId);
      if (!mountedRef.current) return;
      setJob(detail);
      const items = detail.items ?? [];
      const allCompleted = items.length > 0 && items.every((it) => it.status === 'completed');
      const anyFailed = items.some((it) => it.status === 'failed');
      const anyAwaiting = items.some((it) => it.status === 'awaiting_review');
      if (allCompleted) setPhase('completed');
      else if (anyAwaiting) setPhase('awaiting_review');
      else if (anyFailed && !items.some((it) => ['pending', 'processing', 'queued'].includes(it.status))) {
        setPhase('failed');
      } else setPhase('processing');
    } catch {
      /* 轮询容错：下一轮再试 */
    }
  }, [jobId]);

  useEffect(() => {
    mountedRef.current = true;
    void load();
    const timer = window.setInterval(() => {
      void load();
    }, POLL_MS);
    return () => {
      mountedRef.current = false;
      window.clearInterval(timer);
    };
  }, [load]);

  const items = job?.items ?? [];
  const awaitingCount = items.filter((it) => it.status === 'awaiting_review').length;
  const completedCount = items.filter((it) => it.status === 'completed').length;
  const failedItems = items.filter((it) => it.status === 'failed');

  const onConfirmAll = useCallback(async () => {
    setBusy(true);
    setMsg(null);
    try {
      await commitAllReviews(jobId);
      setMsg({ text: t('agentMd.caseConfirming'), tone: 'ok' });
      await load();
    } catch (exc) {
      setMsg({
        text: exc instanceof Error ? exc.message : String(exc),
        tone: 'err',
      });
    } finally {
      setBusy(false);
    }
  }, [jobId, load, t]);

  const onExport = useCallback(async () => {
    const fileIds = items.filter((it) => it.status === 'completed').map((it) => it.file_id);
    if (!fileIds.length) return;
    setBusy(true);
    setMsg(null);
    try {
      const blob = await fileApi.batchDownloadZip(fileIds, true, jobId);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'case_redacted.zip';
      a.click();
      URL.revokeObjectURL(url);
      setMsg({ text: t('agentMd.caseExportStarted'), tone: 'ok' });
    } catch (exc) {
      setMsg({ text: exc instanceof Error ? exc.message : String(exc), tone: 'err' });
    } finally {
      setBusy(false);
    }
  }, [items, jobId, t]);

  const statusLabel = useMemo(() => {
    if (phase === 'completed') {
      return t('agentMd.caseStatusCompleted')
        .replace('{done}', String(completedCount))
        .replace('{total}', String(items.length));
    }
    if (phase === 'failed') return t('agentMd.caseStatusFailed');
    if (phase === 'awaiting_review') {
      return t('agentMd.caseStatusAwaiting').replace('{n}', String(awaitingCount));
    }
    return t('agentMd.caseStatusProcessing')
      .replace('{done}', String(completedCount))
      .replace('{total}', String(items.length));
  }, [phase, awaitingCount, completedCount, items.length, t]);

  return (
    <section className="flex flex-col gap-3" data-testid="agent-md-step-case-review">
      <p className="rounded-lg border border-border bg-muted/40 px-3 py-2 text-sm" data-testid="case-status">
        {statusLabel}
      </p>
      {msg && (
        <p
          className={
            msg.tone === 'err'
              ? 'rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive'
              : 'rounded-lg border border-border bg-muted/30 px-3 py-2 text-sm text-foreground'
          }
          data-testid="case-msg"
        >
          {msg.text}
        </p>
      )}

      <CaseMappingPanel jobId={jobId} />

      <div className="rounded-xl border border-border bg-card">
        <div className="border-b px-3 py-2 text-sm font-medium">{t('agentMd.caseFilesTitle')}</div>
        <ul className="divide-y">
          {items.map((it) => (
            <li key={it.id} className="flex items-center justify-between px-3 py-2 text-sm">
              <span className="min-w-0 flex-1 truncate" title={it.filename}>
                {it.filename ?? it.file_id}
              </span>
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
                {it.status}
              </span>
            </li>
          ))}
        </ul>
        {failedItems.length > 0 && (
          <p className="border-t px-3 py-2 text-xs text-red-600" data-testid="case-failed-note">
            {t('agentMd.caseFailedNote').replace('{n}', String(failedItems.length))}
          </p>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        {phase !== 'completed' && (
          <Button
            onClick={() => void onConfirmAll()}
            disabled={busy || awaitingCount === 0}
            data-testid="case-confirm-all"
          >
            {busy ? t('agentMd.caseConfirming') : t('agentMd.caseConfirmAll')}
          </Button>
        )}
        <Button variant="outline" onClick={() => void onExport()} disabled={busy || completedCount === 0}
                data-testid="case-export">
          {t('agentMd.caseExport')}
        </Button>
        <Button variant="ghost" onClick={onNewUpload} data-testid="case-new-upload">
          {t('agentMd.newUpload')}
        </Button>
      </div>
    </section>
  );
}
