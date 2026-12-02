// Copyright 2026 LexMask Contributors

import { useEffect, useState } from 'react';
import { useT } from '@/i18n';
import { useNavigate } from 'react-router-dom';
import { agentMdApi, type RestoreResultDto } from '../api';
import { authFetch } from '@/services/api-client';
import { Button } from '@/components/ui/button';
import { triggerDownload } from '@/features/playground/utils';
import { ACTIVE_TASK_KEY } from '../agent-md-page';
import {
  ambiguousTotalOccurrences,
  restoreAmbiguousKey,
} from '../lib/agent-md-flow';
import { engineLabelKey, resolveEngine, reversibilityKey } from '../lib/run-view';
import { AgentRunTimeline } from '@/features/jobs/components/agent-run-timeline';

/** GET /agent-md/{id}/artifacts/retained 的字段条目（agent_md_replace.retained_json）。 */
interface RetainedField {
  text: string;
  type: string;
  page: number;
}

const COPIED_RESET_MS = 2000;

interface StepResultProps {
  taskId: string;
  /** 上传新文档：清 localStorage 活跃任务键并回上传步（产物读不到/想换文档都有出口，用户验收反馈）。 */
  onNewUpload: () => void;
  /** Issue#375：本线真实引擎（status.engine）——引擎标识/还原文案据此分支。 */
  engine?: string;
}

/** 四步动线第四步：MD 预览 + 一键复制 + 三件套下载 + 保留字段清单。 */
export function StepResult({ taskId, onNewUpload, engine }: StepResultProps) {
  const t = useT();
  const navigate = useNavigate();
  const [md, setMd] = useState<string | null>(null);
  const [retained, setRetained] = useState<RetainedField[] | null>(null);
  // retained 拉不到 ≠ 空清单：区分展示（评审 R1），失败不打断结果页主内容
  const [retainedError, setRetainedError] = useState(false);
  const [copied, setCopied] = useState(false);
  const [issue, setIssue] = useState<string | null>(null);
  // Issue#375 产品内一键还原：服务端直取 file_store 映射表还原（免上传）；
  // 上传式还原页保留（skill 离线产物/外部映射用）。
  const [restoring, setRestoring] = useState(false);
  const [restored, setRestored] = useState<RestoreResultDto | null>(null);
  const [restoreError, setRestoreError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const [mdRes, retainedRes] = await Promise.all([
          authFetch(agentMdApi.artifactUrl(taskId, 'md')),
          authFetch(agentMdApi.artifactUrl(taskId, 'retained')),
        ]);
        if (!alive) return;
        if (!mdRes.ok) throw new Error(t('agentMd.artifactFailed'));
        setMd(await mdRes.text());
        // retained 拉不到走失败提示（不与空清单混淆），仍不挡结果页主内容
        if (retainedRes.ok) {
          const data = (await retainedRes.json()) as { retained_fields?: RetainedField[] };
          setRetained(Array.isArray(data.retained_fields) ? data.retained_fields : []);
        } else {
          setRetainedError(true);
          setRetained([]);
        }
      } catch (err) {
        if (alive) {
          setIssue(err instanceof Error && err.message ? err.message : t('agentMd.artifactFailed'));
        }
      }
    };
    void load();
    return () => {
      alive = false;
    };
  }, [taskId, t]);

  const copyMd = async () => {
    if (md == null) return;
    try {
      await navigator.clipboard.writeText(md);
      setCopied(true);
      window.setTimeout(() => setCopied(false), COPIED_RESET_MS);
    } catch {
      setIssue(t('agentMd.copyFailed'));
    }
  };

  // Issue#375 一键还原：GET /agent-md/{id}/restore（服务端读 file_store 映射 + 成品 md）。
  const runRestore = async () => {
    if (restoring) return;
    setRestoring(true);
    setRestoreError(null);
    try {
      setRestored(await agentMdApi.restore(taskId));
    } catch (err) {
      setRestored(null);
      setRestoreError(err instanceof Error && err.message ? err.message : t('agentMd.restoreFailed'));
    } finally {
      setRestoring(false);
    }
  };

  const downloadRestored = () => {
    if (!restored) return;
    triggerDownload(
      new Blob([restored.restored_md], { type: 'text/markdown;charset=utf-8' }),
      'restored.md',
    );
  };

  return (
    <section className="flex flex-col gap-4" data-testid="agent-md-step-result">
      <h2 className="text-lg font-semibold tracking-tight">{t('agentMd.resultTitle')}</h2>

      {/* Issue#375 run5 残留③（复验 §6）：单文件线的 run 时间线入口——盯进度+回放
          两用（结果页=终态，回放定帧一次）。数据通道 = GET /agent-md/{id}/run-events
          （与批量任务详情时间线同一组件同一响应契约）。任务中心「已完成」行的
          「打开结果」深链落到本页，即过程回放入口。 */}
      <AgentRunTimeline taskId={taskId} active={false} />

      <div className="flex flex-wrap items-center gap-3">
        <Button onClick={() => void copyMd()} disabled={md == null} data-testid="agent-md-copy">
          {copied ? t('agentMd.copied') : t('agentMd.copyMd')}
        </Button>
        <Button
          variant="secondary"
          onClick={() => {
            localStorage.removeItem(ACTIVE_TASK_KEY);
            onNewUpload();
          }}
          data-testid="agent-md-new-upload"
        >
          {t('agentMd.newUpload')}
        </Button>
        <Button variant="outline" size="sm" asChild>
          <a href={agentMdApi.artifactUrl(taskId, 'md')} download data-testid="agent-md-download-md">
            {t('agentMd.downloadMd')}
          </a>
        </Button>
        <Button variant="outline" size="sm" asChild>
          <a
            href={agentMdApi.artifactUrl(taskId, 'mapping')}
            download
            data-testid="agent-md-download-mapping"
          >
            {t('agentMd.downloadMapping')}
          </a>
        </Button>
        <Button variant="outline" size="sm" asChild>
          <a
            href={agentMdApi.artifactUrl(taskId, 'retained')}
            download
            data-testid="agent-md-download-retained"
          >
            {t('agentMd.downloadRetained')}
          </a>
        </Button>
      </div>

      {issue && (
        <div
          className="rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm font-medium text-destructive"
          role="alert"
          data-testid="agent-md-result-issue"
        >
          {issue}
        </div>
      )}

      {md != null ? (
        <pre
          className="max-h-[28rem] overflow-auto whitespace-pre-wrap break-words rounded-2xl border border-border bg-muted/40 p-4 text-[13px] leading-6"
          data-testid="agent-md-md-preview"
        >
          {md}
        </pre>
      ) : (
        !issue && (
          <div className="h-7 w-7 animate-spin rounded-full self-center border-2 border-border border-t-foreground" />
        )
      )}

      <div className="rounded-2xl border border-border bg-card p-4" data-testid="agent-md-retained">
        <p className="text-sm font-medium text-foreground">{t('agentMd.retainedNote')}</p>
        {retainedError ? (
          <p className="mt-2 text-sm text-destructive" data-testid="agent-md-retained-error">
            {t('agentMd.artifactFailed')}
          </p>
        ) : retained == null ? null : retained.length === 0 ? (
          <p className="mt-2 text-sm text-muted-foreground">{t('agentMd.retainedEmpty')}</p>
        ) : (
          <ul className="mt-2 grid gap-1.5">
            {retained.map((field, index) => (
              <li
                key={`${field.page}-${field.text}-${index}`}
                className="flex flex-wrap items-baseline gap-x-2 text-sm"
              >
                <span className="font-medium text-foreground">{field.text}</span>
                <span className="text-xs text-muted-foreground">{field.type}</span>
                <span className="text-xs text-muted-foreground">P{field.page}</span>
              </li>
            ))}
          </ul>
        )}
      </div>

      <div className="rounded-2xl border border-border bg-card p-4" data-testid="agent-md-restore">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm font-medium text-foreground">{t('agentMd.restoreSectionTitle')}</p>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={() => void runRestore()}
              disabled={restoring}
              data-testid="agent-md-onclick-restore"
            >
              {restoring ? t('agentMd.restoreRunning') : t('agentMd.oneClickRestore')}
            </Button>
            <Button variant="outline" size="sm" onClick={() => navigate('/restore')} data-testid="agent-md-go-restore">
              {t('agentMd.goRestore')}
            </Button>
          </div>
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-2">
          {/* Issue#375：引擎标识 + 引擎分支还原文案（skill=全可逆 vs local=仅化名可逆）。
              数据源 = status.engine（本线真实引擎）；缺省落 local 分支（不猜 skill）。
              restore 完成后的 restored.engine 是映射表实际引擎（子任务 4 产物），两者互补。 */}
          <span
            className="rounded-full border border-border bg-muted/40 px-2 py-0.5 text-2xs text-muted-foreground"
            data-testid="agent-md-engine-label"
          >
            {t(engineLabelKey(resolveEngine(engine)))}
          </span>
          <p className="text-xs text-muted-foreground" data-testid="agent-md-restore-wording">
            {t(reversibilityKey(resolveEngine(engine)))}
          </p>
        </div>
        <p className="mt-1 text-xs text-muted-foreground">{t('agentMd.restoreHint')}</p>

        {restoreError && (
          <p
            className="mt-2 text-sm text-destructive"
            role="alert"
            data-testid="agent-md-restore-error"
          >
            {restoreError}
          </p>
        )}

        {restored && (
          <div className="mt-3 space-y-2" data-testid="agent-md-restore-result">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="text-xs text-muted-foreground" data-testid="agent-md-restore-meta">
                <span data-testid="agent-md-restore-engine">
                  {t('agentMd.restoreEngineLabel').replace('{engine}', restored.engine)}
                </span>
                {' · '}
                {t('agentMd.restoreCount').replace('{count}', String(restored.restored_count))}
              </p>
              <Button variant="outline" size="sm" onClick={downloadRestored} data-testid="agent-md-restore-download">
                {t('agentMd.restoreDownload')}
              </Button>
            </div>
            <p
              className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs font-medium text-foreground"
              data-testid="agent-md-restore-pii-warning"
            >
              {t('agentMd.restorePiiWarning')}
            </p>
            {(restored.mask_restored_count ?? 0) > 0 && (
              <p
                className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs font-medium text-foreground"
                data-testid="agent-md-restore-mask-warning"
              >
                {t('agentMd.restoreMaskWarning').replace(
                  '{count}',
                  String(restored.mask_restored_count),
                )}
              </p>
            )}
            <pre
              className="max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-xl border border-border bg-muted/40 p-3 text-[13px] leading-6"
              data-testid="agent-md-restored-text"
            >
              {restored.restored_md}
            </pre>
            {restored.ambiguous.length > 0 && (
              <p className="text-xs text-muted-foreground" data-testid="agent-md-restore-ambiguous">
                {/* P3b（复验 §5）：ambiguous 按 key 去重，length 是类数——文案写明口径，
                    occurrences 在位时同时给合计出现处数（键选择见 agent-md-flow）。 */}
                {t(restoreAmbiguousKey(restored.ambiguous))
                  .replace('{count}', String(restored.ambiguous.length))
                  .replace('{total}', String(ambiguousTotalOccurrences(restored.ambiguous)))}
              </p>
            )}
            {restored.unknown.length > 0 && (
              <p className="text-xs text-muted-foreground" data-testid="agent-md-restore-unknown">
                {t('agentMd.restoreUnknown').replace('{count}', String(restored.unknown.length))}
              </p>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
