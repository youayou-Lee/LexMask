// Copyright 2026 LexMask Contributors
//
// Issue#403 案级归一：批量审阅页的案级区块（案级映射表聚合视图 + 别名建议裁决）。
//
// 产品口径（用户拍板）：
//   * 规则层自动（同原文跨文件统一 + 案级编号）——只读展示 + 冲突警示；
//   * 别名归一建议制——逐条 accept/reject；pending 未清零时确认出稿被后端 409
//     （CASE_SUGGESTIONS_PENDING），本组件把「先去处置建议」提示出来。

import { useCallback, useEffect, useRef, useState } from 'react';

import {
  decideCaseSuggestion,
  generateCaseSuggestions,
  getCaseMapping,
  type CaseMapping,
  type CaseSuggestion,
} from '@/services/jobsApi';
import { useT } from '@/i18n';

type LoadState = 'idle' | 'loading' | 'ready' | 'error';

export function CaseMappingPanel({ jobId, refreshToken = 0 }: { jobId: string | null; refreshToken?: number }) {
  const t = useT();
  const [state, setState] = useState<LoadState>('idle');
  const [data, setData] = useState<CaseMapping | null>(null);
  const [suggestions, setSuggestions] = useState<CaseSuggestion[]>([]);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mountedRef = useRef(true);
  const pollingRef = useRef<string | null>(null);  // 正在轮询的 jobId（代际隔离）
  const jobIdRef = useRef<string | null>(jobId);

  const load = useCallback(async (opts?: { keepNonEmptySuggestions?: boolean }) => {
    if (!jobId) {
      setState('idle');
      return null;
    }
    setState((prev) => (prev === 'ready' ? prev : 'loading'));
    setError(null);
    try {
      const mapping = await getCaseMapping(jobId);
      setData(mapping);
      // I8：建议全量以服务端为权威（刷新/重进页面后仍可处置，驳回持久可观察）；
      // 轮询期（keepNonEmptySuggestions）服务端暂时为空时不擦掉本地已呈现的结果
      const serverSug = Array.isArray(mapping.suggestions) ? mapping.suggestions : [];
      setSuggestions((prev) => {
        if (opts?.keepNonEmptySuggestions && serverSug.length === 0 && prev.length > 0) {
          return prev;
        }
        return serverSug;
      });
      setState('ready');
      return mapping;
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
      setState('error');
      return null;
    }
  }, [jobId]);

  const pollUntilDone = useCallback(async (targetJobId: string) => {
    // 单例（按 jobId 代际隔离：切 job 后旧轮询自弃、新 job 不被旧 ref 挡住）；
    // 卸载即停；上限 1800s（覆盖 180+60n 服务端超时）
    if (pollingRef.current === targetJobId) return;
    pollingRef.current = targetJobId;
    try {
      for (let i = 0; i < 1800; i += 1) {
        const mapping = await load({ keepNonEmptySuggestions: true });
        if (
          !mountedRef.current
          || jobIdRef.current !== targetJobId
          || !mapping
          || mapping.suggestions_status !== 'running'
        ) {
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 1000));
      }
    } finally {
      if (pollingRef.current === targetJobId) {
        pollingRef.current = null;
      }
    }
  }, [load]);

  useEffect(() => {
    mountedRef.current = true;
    jobIdRef.current = jobId;
    setSuggestions([]);
    setData(null);
    void load().then((mapping) => {
      // Minor-5：重挂载时服务端仍在 running → 自动恢复轮询（否则按钮被禁用只能刷新整页）
      if (mapping?.suggestions_status === 'running' && jobId) {
        void pollUntilDone(jobId);
      }
    });
    return () => {
      mountedRef.current = false;
    };
  }, [jobId, load, pollUntilDone]);


  // 外部刷新信号（Issue#414 C2）：案级数据在识别完成/确认推进后变化，重载。
  useEffect(() => {
    if (!jobId || refreshToken <= 0) return;
    void load();
  }, [jobId, refreshToken, load]);

  const onGenerate = useCallback(async () => {
    if (!jobId) return;
    setBusy(true);
    setError(null);
    try {
      await generateCaseSuggestions(jobId);
      await pollUntilDone(jobId);
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy(false);
    }
  }, [jobId, pollUntilDone]);

  const onDecide = useCallback(
    async (sid: string, decide: 'accept' | 'reject') => {
      if (!jobId) return;
      setBusy(true);
      setError(null);
      try {
        await decideCaseSuggestion(jobId, sid, decide);
        setSuggestions((prev) =>
          prev.map((s) => (s.id === sid ? { ...s, status: decide === 'accept' ? 'accepted' : 'rejected' } : s)),
        );
        await load();
      } catch (exc) {
        setError(exc instanceof Error ? exc.message : String(exc));
      } finally {
        setBusy(false);
      }
    },
    [jobId, load],
  );

  if (!jobId) return null;
  const pending = data?.pending_suggestions ?? 0;
  const conflicts = data?.conflicts?.length ?? 0;
  const rows = data?.rows ?? [];

  return (
    <section
      className="mb-4 rounded-xl border border-slate-200 bg-white"
      data-testid="case-mapping-panel"
    >
      <button
        type="button"
        className="flex w-full items-center justify-between gap-3 px-4 py-3 text-left"
        onClick={() => setOpen((v) => !v)}
        data-testid="case-mapping-toggle"
      >
        <span className="text-sm font-medium text-slate-800">
          {t('batch.caseMapping.title')}
          {state === 'ready' && (
            <span className="ml-2 text-xs font-normal text-slate-500">
              {t('batch.caseMapping.summary')
                .replace('{entities}', String(rows.length))
                .replace('{conflicts}', String(conflicts))}
            </span>
          )}
        </span>
        <span className="flex items-center gap-2">
          {pending > 0 && (
            <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs text-amber-800">
              {t('batch.caseMapping.pendingBadge').replace('{n}', String(pending))}
            </span>
          )}
          <span className="text-xs text-slate-400">{open ? '▲' : '▼'}</span>
        </span>
      </button>

      {open && (
        <div className="border-t border-slate-100 px-4 py-3">
          {state === 'loading' && (
            <p className="text-sm text-slate-500">{t('batch.caseMapping.loading')}</p>
          )}
          {state === 'error' && (
            <p className="text-sm text-red-600" data-testid="case-mapping-error">
              {t('batch.caseMapping.loadError')}{error ?? ''}
            </p>
          )}
          {state === 'ready' && (
            <>
              {data?.suggestions_status === 'running' && (
                <p className="mb-2 text-xs text-slate-500" data-testid="case-suggestions-running">
                  {t('batch.caseMapping.suggestionsRunning')}
                </p>
              )}
              {(data?.same_value_groups?.length ?? 0) > 0 && (
                <p
                  className="mb-2 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-800"
                  data-testid="case-mapping-same-value-groups"
                >
                  {t('batch.caseMapping.sameValueNote').replace(
                    '{n}',
                    String(data?.same_value_groups?.length ?? 0),
                  )}
                </p>
              )}
              {(data?.failed_items?.length ?? 0) > 0 && (
                <p
                  className="mb-2 rounded-md bg-red-50 px-3 py-2 text-xs text-red-700"
                  data-testid="case-mapping-failed-items"
                >
                  {t('batch.caseMapping.failedItemsNote').replace(
                    '{n}',
                    String(data?.failed_items?.length ?? 0),
                  )}
                  {' '}
                  {(data?.failed_items ?? []).map((f) => f.filename).join('、')}
                </p>
              )}
              {conflicts > 0 && (
                <p
                  className="mb-2 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-800"
                  data-testid="case-mapping-conflicts"
                >
                  {t('batch.caseMapping.conflictNote').replace('{n}', String(conflicts))}
                </p>
              )}
              {rows.length === 0 ? (
                <p className="text-sm text-slate-500">{t('batch.caseMapping.empty')}</p>
              ) : (
                <div className="max-h-72 overflow-auto">
                  <table className="w-full text-xs">
                    <thead className="text-slate-500">
                      <tr>
                        <th className="py-1 pr-2 text-left">{t('batch.caseMapping.colType')}</th>
                        <th className="py-1 pr-2 text-left">{t('batch.caseMapping.colOriginal')}</th>
                        <th className="py-1 pr-2 text-left">{t('batch.caseMapping.colReplacement')}</th>
                        <th className="py-1 text-left">{t('batch.caseMapping.colFiles')}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {rows.map((row, i) => (
                        <tr key={`${row.entity_type}-${i}`} className="border-t border-slate-100">
                          <td className="py-1 pr-2 text-slate-600">{row.entity_type}</td>
                          <td className="py-1 pr-2 text-slate-800">{row.original_text}</td>
                          <td className="py-1 pr-2 font-mono text-slate-800">{row.replacement ?? '—'}</td>
                          <td className="py-1 text-slate-500">
                            {row.files.map((f) => `${f.filename}${f.pages.length ? ` p${f.pages.join('/')}` : ''}`).join('、')}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              <div className="mt-3 border-t border-slate-100 pt-3">
                <div className="mb-2 flex items-center justify-between">
                  <span className="text-sm font-medium text-slate-800">
                    {t('batch.caseMapping.suggestionsTitle')}
                  </span>
                  <button
                    type="button"
                    className="rounded-md border border-slate-300 px-2 py-1 text-xs text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    onClick={onGenerate}
                    disabled={busy || data?.suggestions_status === 'running'}
                    data-testid="case-suggestions-generate"
                  >
                    {busy ? t('batch.caseMapping.generating') : t('batch.caseMapping.generate')}
                  </button>
                </div>
                {data?.suggestions_status === 'failed' && (
                  <p className="mb-2 text-xs text-amber-700" data-testid="case-suggestions-error">
                    {t('batch.caseMapping.suggestionsFailed')}{data.suggestions_error ?? ''}
                  </p>
                )}
                {suggestions.length === 0
                  && data?.suggestions_status !== 'failed'
                  && data?.suggestions_status !== 'running' && (
                  <p className="text-xs text-slate-500">{t('batch.caseMapping.suggestionsEmpty')}</p>
                )}
                {suggestions.map((s) => (
                  <div
                    key={s.id}
                    className="mb-2 rounded-md border border-slate-100 bg-slate-50 px-3 py-2"
                    data-testid={`case-suggestion-${s.id}`}
                  >
                    <p className="text-xs text-slate-800">
                      {t('batch.caseMapping.canonical')}<span className="font-medium">{s.canonical_quote}</span>
                      {' ← '}
                      {s.aliases.join('、')}
                    </p>
                    <p className="mt-0.5 text-xs text-slate-500">{s.evidence}</p>
                    <div className="mt-1 flex items-center gap-2">
                      <span className="text-[11px] uppercase text-slate-400">{s.confidence}</span>
                      {s.status === 'pending' ? (
                        <>
                          <button
                            type="button"
                            className="rounded bg-emerald-600 px-2 py-0.5 text-xs text-white hover:bg-emerald-700 disabled:opacity-50"
                            onClick={() => void onDecide(s.id, 'accept')}
                            disabled={busy}
                            data-testid={`case-suggestion-accept-${s.id}`}
                          >
                            {t('batch.caseMapping.accept')}
                          </button>
                          <button
                            type="button"
                            className="rounded border border-slate-300 px-2 py-0.5 text-xs text-slate-700 hover:bg-slate-100 disabled:opacity-50"
                            onClick={() => void onDecide(s.id, 'reject')}
                            disabled={busy}
                            data-testid={`case-suggestion-reject-${s.id}`}
                          >
                            {t('batch.caseMapping.reject')}
                          </button>
                        </>
                      ) : (
                        <span className="text-xs text-slate-500">
                          {s.status === 'accepted'
                            ? t('batch.caseMapping.accepted')
                            : t('batch.caseMapping.rejected')}
                        </span>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      )}
    </section>
  );
}