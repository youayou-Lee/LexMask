// Copyright 2026 LexMask Contributors

import { useEffect, useState } from 'react';
import { useT } from '@/i18n';
import { Button } from '@/components/ui/button';
import type { AgentMdStatus } from '../api';
import {
  engineLabelKey,
  failureTitleKey,
  fourStageView,
  type RunChip,
} from '../lib/run-view';

const POLL_INTERVAL_MS = 2000;
/** MinerU 解析实测基线（秒/页）：用于补偿性「预计还需」估算。 */
const PARSE_SECONDS_PER_PAGE = 4.6;

function formatElapsed(t: (key: string) => string, seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return `${minutes}${t('agentMd.minutes')} ${rest}${t('agentMd.seconds')}`;
}

interface StepProcessingProps {
  status: AgentMdStatus | null;
  /** 页面注入的单次轮询（内部已把就绪→评审等步骤切换好）。 */
  pollOnce: () => Promise<AgentMdStatus | null>;
  onError: (message: string) => void;
  /** state=failed 或轮询挂掉时回到上传步。 */
  onFail: () => void;
}

/** 段状态的徽记文案；na = 该链没有这一步（不冒充「完成」）。 */
function chipStateText(t: (key: string) => string, chip: RunChip): string {
  switch (chip.state) {
    case 'done':
      return t('agentMd.stageDone');
    case 'active':
      return t('agentMd.stageActive');
    case 'na':
      return t('agentMd.stageNa');
    default:
      return t('agentMd.stagePending');
  }
}

const CHIP_STATE_CLS: Record<RunChip['state'], string> = {
  done: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400',
  active: 'border-primary/50 bg-primary/10 text-primary',
  na: 'border-border bg-muted/40 text-muted-foreground',
  pending: 'border-border bg-card text-muted-foreground',
};

/** 机读失败码：后端 message 的「CODE: …」前缀（与 confirm 端点同一提取口径，大小写归一）。 */
function failCodeOf(status: AgentMdStatus | null): string {
  const raw = String(status?.message ?? '');
  const prefix = (raw.split(':', 1)[0] ?? '').trim().toUpperCase();
  return /^[A-Z0-9_]+$/.test(prefix) ? prefix : '';
}

/**
 * 四步动线第二步：每 2s 轮询 /status。
 * Issue#375 §6.1 四段式过程模型（解析/判读/自检/出产物，不是五步等分）：
 *  * 判读段无真实分度 → 只给「已用 X 分 Y 秒」（不许插值伪造），并配静默期子状态
 *    （明示没有中间计数属正常——§6.1「每个动态数字必须配套子状态」）；
 *  * 解析段沿用真实页级计数 + 4.6s/页估算先例（用户验收背书）；
 *  * 引擎分支：skill=AI 判读/自检段在位；local=识别（自检段「不适用」），
 *    引擎标识据此渲染（skill=全可逆 vs local=仅化名可逆）；
 *  * 失败 = 三段式卡（§4）：发生了什么·机读码→人话 / 你可以做什么·整卷重跑 /
 *    为什么不自动降级——**不设 local 切换入口**（§7-1 已裁定）。
 */
export function StepProcessing({ status, pollOnce, onError, onFail }: StepProcessingProps) {
  const t = useT();
  const [elapsed, setElapsed] = useState(0);
  const [pollIssue, setPollIssue] = useState<string | null>(null);

  // 已用时计时器
  useEffect(() => {
    const startedAt = Date.now();
    const timer = window.setInterval(() => {
      setElapsed(Math.floor((Date.now() - startedAt) / 1000));
    }, 1000);
    return () => window.clearInterval(timer);
  }, []);

  // 状态轮询：出错即停（避免错误刷屏）；state=failed 为终态，同样停表直到重传（评审 R1）
  const failed = pollIssue !== null || status?.state === 'failed';
  useEffect(() => {
    if (failed) return;
    const poll = window.setInterval(() => {
      void pollOnce().catch((err: unknown) => {
        const message =
          err instanceof Error && err.message ? err.message : t('agentMd.statusFailed');
        setPollIssue(message);
        onError(message);
      });
    }, POLL_INTERVAL_MS);
    return () => window.clearInterval(poll);
  }, [failed, pollOnce, onError, t]);

  const view = fourStageView(status ?? {});
  const pagesTotal = view.chips[0].pagesTotal ?? 0;
  const pagesDone = view.chips[0].pagesDone ?? 0;
  const droppedEmptyTable = status?.dropped_blocks?.empty_table ?? 0;
  const warnings = status?.warnings ?? [];
  const warningsShown = Math.min(warnings.length, 3);
  const warningsTotal = status?.warnings_total ?? 0;
  const remainingMinutes =
    pagesTotal > 0
      ? Math.max(
          0,
          Math.ceil((pagesTotal * PARSE_SECONDS_PER_PAGE) / 60) - Math.floor(elapsed / 60),
        )
      : 0;

  return (
    <section
      className="flex flex-col items-center gap-4 rounded-2xl border border-border bg-card p-10"
      data-testid="agent-md-step-processing"
    >
      {failed ? (
        <FailureCard status={status} pollIssue={pollIssue} onFail={onFail} />
      ) : (
        <div className="flex w-full flex-col items-center gap-3 text-center">
          {/* 引擎标识（§4）：skill=全可逆 vs local=仅化名可逆——分支文案的数据源是
              status.engine（本线真实引擎，后端 status 端点透出）。
              P3a（复验 §1 Minor）：首轮轮询前 engine 未定 → 渲染加载态，绝不先闪
              local 默认文案（旧引擎标签 ~2s 后才被真实状态覆盖=首帧闪烁）。 */}
          {view.engineKnown ? (
            <p
              className="self-center rounded-full border border-border bg-muted/40 px-2.5 py-0.5 text-xs text-muted-foreground"
              data-testid="agent-md-engine-label"
            >
              {t(engineLabelKey(view.engine))}
            </p>
          ) : (
            <p
              className="self-center text-xs text-muted-foreground"
              data-testid="agent-md-engine-loading"
            >
              {t('agentMd.statusLoading')}
            </p>
          )}
          <div className="h-7 w-7 animate-spin rounded-full border-2 border-border border-t-foreground" />

          {/* 四段 chip 行（§6.1）；判读段激活时 chip 内只给已用时长（无分度不伪造）。
              engine 未定时不渲染（标签分支未定=加载态，定稿后一次性渲染）。 */}
          {view.engineKnown && (
            <div className="flex w-full max-w-lg flex-wrap items-stretch justify-center gap-2">
              {view.chips.map((chip) => (
                <div
                  key={chip.key}
                  className={`flex min-w-28 flex-1 flex-col items-center gap-0.5 rounded-xl border px-3 py-2 text-center ${CHIP_STATE_CLS[chip.state]}`}
                  data-testid={`agent-md-chip-${chip.key}`}
                >
                  <span className="text-sm font-medium">{t(chip.labelKey)}</span>
                  <span className="text-xs opacity-90">{chipStateText(t, chip)}</span>
                  {chip.key === 'ledger' && view.ledgerActive && (
                    <span
                      className="text-xs font-semibold tabular-nums"
                      data-testid="agent-md-ledger-elapsed"
                    >
                      {`${t('agentMd.elapsed')} ${formatElapsed(t, elapsed)}`}
                    </span>
                  )}
                </div>
              ))}
            </div>
          )}

          {/* 活动段的子状态（真实分度才给计数） */}
          {view.chips[0].state === 'active' ? (
            pagesTotal > 0 ? (
              <p className="text-sm text-muted-foreground" data-testid="agent-md-pages-progress">
                {t('agentMd.pagesProgress')
                  .replace('{done}', String(pagesDone))
                  .replace('{total}', String(pagesTotal))}
                {` · ${t('agentMd.parseEstimate')} ${remainingMinutes} ${t('agentMd.minutes')}`}
              </p>
            ) : (
              <p className="text-sm text-muted-foreground" data-testid="agent-md-reading-doc">
                {t('agentMd.readingDoc')}
              </p>
            )
          ) : null}
          {view.ledgerActive && (
            <>
              <p className="text-base font-semibold" data-testid="agent-md-ner">
                {`${t(view.chips[1].labelKey)} · ${t('agentMd.elapsed')} ${formatElapsed(t, elapsed)}`}
              </p>
              {/* 静默期子状态（§6.1）：判读段没有真实分度——冻结的计数比没有更糟，
                  所以只给「静默属正常」的解释性子状态，绝不插值伪造 N/M */}
              <p className="text-sm text-muted-foreground" data-testid="agent-md-ledger-silent">
                {t('agentMd.ledgerSilentHint')}
              </p>
            </>
          )}

          {/* 不定态进度条：无页级进度时兜底，避免界面看起来冻结 */}
          <div className="h-2 w-full max-w-md overflow-hidden rounded-full bg-muted" aria-hidden="true">
            <div className="h-full w-1/3 animate-pulse rounded-full bg-primary" />
          </div>

          {/* §6.3：长卷可以先离开（P0） */}
          <p className="text-xs text-muted-foreground" data-testid="agent-md-leave-ok">
            {t('agentMd.leaveOkHint')}
          </p>
        </div>
      )}

      {/* Issue#212：解析阶段的丢弃/告警必须可见，不能再"静默 0 识别" */}
      {!failed && (droppedEmptyTable > 0 || warningsTotal > 0) && (
        <div
          className="mt-2 w-full max-w-xl rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-left text-xs text-amber-700 dark:text-amber-400"
          data-testid="agent-md-parse-warnings"
        >
          <p className="font-medium">{t('agentMd.parseWarningsTitle')}</p>
          {droppedEmptyTable > 0 && (
            <p data-testid="agent-md-dropped-empty-table">
              {`${t('agentMd.droppedEmptyTable')}: ${droppedEmptyTable}`}
            </p>
          )}
          {warningsTotal > warningsShown && (
            <p className="text-muted-foreground">
              {`${t('agentMd.parseWarningsMore')} ${warningsTotal - warningsShown}`}
            </p>
          )}
          {warningsShown > 0 && (
            <ul className="mt-1 list-disc pl-4 text-muted-foreground">
              {warnings.slice(0, warningsShown).map((w, i) => (
                <li key={`${i}-${w}`}>{w}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

/** §4 失败三段式卡：发生了什么（机读码→人话）/ 你可以做什么（整卷重跑·不重判）/
 *  为什么不自动降级。**不设 local 切换入口**（§7-1）；诊断码照显（运维可查）。 */
function FailureCard({
  status,
  pollIssue,
  onFail,
}: {
  status: AgentMdStatus | null;
  pollIssue: string | null;
  onFail: () => void;
}) {
  const t = useT();
  const code = failCodeOf(status);
  const detail = pollIssue ?? status?.message ?? '';
  return (
    <div
      className="flex w-full max-w-xl flex-col gap-3 rounded-xl border border-destructive/30 bg-destructive/5 p-4 text-left"
      data-testid="agent-md-fail-card"
    >
      <p className="text-base font-semibold text-destructive" data-testid="agent-md-failed">
        {t('agentMd.fail.title')}
      </p>

      {/* ① 发生了什么：机读码 → 人话（§4）；未知码落通用人话 */}
      <div data-testid="agent-md-fail-what">
        <p className="text-sm font-medium">{t('agentMd.fail.whatTitle')}</p>
        <p className="mt-0.5 text-sm text-muted-foreground">{t(failureTitleKey(code))}</p>
        {code && (
          <p className="mt-1 text-xs text-muted-foreground">
            {`${t('agentMd.fail.diag')}：`}
            <code className="rounded bg-muted px-1 py-0.5">{code}</code>
          </p>
        )}
      </div>

      {/* ② 你可以做什么：整卷重跑（playground 线 = 重新上传整卷；账本已在的续跑
          语义由批量线时间线卡承载） */}
      <div data-testid="agent-md-fail-action">
        <p className="text-sm font-medium">{t('agentMd.fail.actionTitle')}</p>
        <p className="mt-0.5 text-sm text-muted-foreground">{t('agentMd.fail.actionLeave')}</p>
        {detail && (
          <p className="mt-1 max-w-lg break-words text-xs text-muted-foreground">{detail}</p>
        )}
        <Button variant="outline" size="sm" className="mt-2" onClick={onFail} data-testid="agent-md-reupload">
          {t('agentMd.fail.actionRedo')}
        </Button>
      </div>

      {/* ③ 为什么不自动降级：一句话（§4）；没有「切换到快速模式」入口 */}
      <div data-testid="agent-md-fail-why">
        <p className="text-sm font-medium">{t('agentMd.fail.whyTitle')}</p>
        <p className="mt-0.5 text-sm text-muted-foreground">{t('agentMd.fail.whyBody')}</p>
      </div>
    </div>
  );
}
