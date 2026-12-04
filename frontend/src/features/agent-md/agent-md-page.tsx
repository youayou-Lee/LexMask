// Copyright 2026 LexMask Contributors

import { useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useT } from '@/i18n';
import { agentMdApi, type AgentMdStatus } from './api';
import { authFetch } from '@/services/api-client';
import {
  buildDecisions,
  nextStepFromStatus,
  type FlowStep,
  type ItemEdits,
  type MappingItemDto,
} from './lib/agent-md-flow';
import { StepUpload } from './components/step-upload';
import { StepProcessing } from './components/step-processing';
import { StepReview } from './components/step-review';
import { StepResult } from './components/step-result';
import { CASE_JOB_KEY, StepCaseReview } from './components/step-case-review';
import { createJob, deleteJob, submitJob } from '@/services/jobsApi';
import { fileApi } from '@/services/api';

/** 活跃任务 localStorage 键：跨页面跳转后恢复动线（用户反馈「切页面状态全丢」）。 */
export const ACTIVE_TASK_KEY = 'agent-md.active-task';
/** 可恢复的状态：终态 failed 不恢复（404/failed 由调用处清键）。completed 仅产物可读时一次性恢复。 */
const RESUMABLE_STATES = new Set(['parsing', 'ner_running', 'mapping_ready', 'completed']);

/** Issue#75 喂 Agent：/agent-md 四步动线（上传→解析→复核映射→出稿）。 */
export function AgentMd() {
  const t = useT();
  const [searchParams, setSearchParams] = useSearchParams();
  const [step, setStep] = useState<FlowStep>('upload');
  const [taskId, setTaskId] = useState<string | null>(null);
  const [status, setStatus] = useState<AgentMdStatus | null>(null);
  const [items, setItems] = useState<MappingItemDto[]>([]);
  const [error, setError] = useState<string | null>(null);
  // Issue#414：多文件（一案）动线——job 级案级审阅
  const [caseJobId, setCaseJobId] = useState<string | null>(null);
  const [caseBusy, setCaseBusy] = useState(false);
  // 挂载恢复只跑一次：fileId 分流参数 / localStorage 活跃任务
  const bootstrapped = useRef(false);

  // Issue#414：案级 job 刷新恢复（CASE_JOB_KEY）——有活跃案级任务时直接进案级审阅
  useEffect(() => {
    if (bootstrapped.current) return;
    const savedCase = localStorage.getItem(CASE_JOB_KEY);
    if (savedCase && !searchParams.get('taskId')) {
      setCaseJobId(savedCase);
      setStep('case-review');
    }
  }, [searchParams]);

  // 错误横幅只承载「当前步骤不可见」的瞬时错误，步骤推进即清（评审 R1：防陈旧横幅跟随全流程）
  const onUploaded = useCallback((id: string) => {
    setError(null);
    setTaskId(id);
    setStep('processing');
  }, []);

  const startTask = useCallback(
    (id: string) => {
      localStorage.setItem(ACTIVE_TASK_KEY, id);
      onUploaded(id);
    },
    [onUploaded],
  );

  const resetToUpload = useCallback(() => {
    localStorage.removeItem(ACTIVE_TASK_KEY);
    // 清掉上一任务的终态与横幅，避免重传后首轮轮询前闪现旧 failed 面板/错误
    setStatus(null);
    setError(null);
    setTaskId(null);
    setCaseJobId(null);
    setCaseBusy(false);
    setStep('upload');
  }, []);

  // Issue#414：多文件 = 一案 → 建 agent_batch job（逐文件登记同一 job）→ submit →
  // 进入案级审阅（批量的引擎、供料的界面；案级归一 #403 全量生效）。
  const startCase = useCallback(
    async (files: File[]) => {
      if (caseBusy) return;
      setCaseBusy(true);
      setError(null);
      try {
        const job = await createJob({
          job_type: 'agent_batch',
          title: `${t('agentMd.caseTitle')} ${new Date().toLocaleString()}`,
        });
        for (const f of files) {
          try {
            await fileApi.upload(f, null, job.id, 'batch');
          } catch (exc) {
            // 逐文件失败：点名文件 + 清理已建的空壳 job（不留孤儿草案任务）
            const code = (exc as { errorCode?: string }).errorCode;
            const message = exc instanceof Error ? exc.message : String(exc);
            const hint =
              code === 'PDF_ENCRYPTED_NEEDS_PASSWORD' || code === 'PDF_WRONG_PASSWORD'
                ? t('agentMd.caseEncryptedFileHint')
                : message;
            const cleanupNote = await deleteJob(job.id)
              .then(() => t('agentMd.caseCleanupOk'))
              .catch(() => t('agentMd.caseCleanupFailed'));
            throw new Error(
              t('agentMd.caseFileUploadFailed')
                .replace('{file}', f.name)
                .replace('{msg}', hint)
                .replace('{cleanup}', cleanupNote),
            );
          }
        }
        try {
          await submitJob(job.id);
        } catch (exc) {
          await deleteJob(job.id).catch(() => undefined);
          throw exc;
        }
        setCaseJobId(job.id);
        setStep('case-review');
      } catch (exc) {
        // startCase 抛错已是完整人话（含文件名/清理结果），不重复加前缀
        const message = exc instanceof Error && exc.message ? exc.message : t('agentMd.uploadFailed');
        setError(message);
      } finally {
        setCaseBusy(false);
      }
    },
    [caseBusy, t],
  );

  // 挂载恢复：?fileId= 分流（playground 入口，免重传）→ 直接建任务；
  // 否则读 localStorage 活跃任务，状态可续（解析/NER/评审/出稿）则恢复到对应步骤。
  useEffect(() => {
    if (bootstrapped.current) return;
    bootstrapped.current = true;
    void (async () => {
      const taskIdParam = searchParams.get('taskId');
      if (taskIdParam) {
        setSearchParams({}, { replace: true });
        try {
          const st = await agentMdApi.status(taskIdParam);
          if (st.state === 'completed') {
            let artifactsOk = false;
            try {
              const mdRes = await authFetch(agentMdApi.artifactUrl(taskIdParam, 'md'));
              artifactsOk = mdRes.ok;
            } catch {
              artifactsOk = false;
            }
            if (!artifactsOk) {
              setError(t('agentMd.taskExpired'));
              return;
            }
            onUploaded(taskIdParam);
            setStatus(st);
            setStep('result');
            return;
          }
          if (st.state === 'mapping_ready') {
            const m = await agentMdApi.mapping(taskIdParam);
            onUploaded(taskIdParam);
            setStatus(st);
            setItems(m.items);
            setStep('review');
            localStorage.setItem(ACTIVE_TASK_KEY, taskIdParam);
            return;
          }
          onUploaded(taskIdParam);
          setStatus(st);
          if (RESUMABLE_STATES.has(st.state)) localStorage.setItem(ACTIVE_TASK_KEY, taskIdParam);
        } catch {
          setError(t('agentMd.taskExpired'));
        }
        return;
      }
      const fileId = searchParams.get('fileId');
      const filename = searchParams.get('filename');
      if (fileId) {
        // 先清参数再恢复，防止返回/刷新时重复建任务
        setSearchParams({}, { replace: true });
        try {
          const { task_id } = await agentMdApi.startFromFileId(fileId, filename ?? undefined);
          startTask(task_id);
        } catch (err) {
          setError(err instanceof Error && err.message ? err.message : t('agentMd.uploadFailed'));
        }
        return;
      }
      const stored = localStorage.getItem(ACTIVE_TASK_KEY);
      if (!stored) return;
      try {
        const st = await agentMdApi.status(stored);
        if (!RESUMABLE_STATES.has(st.state)) {
          localStorage.removeItem(ACTIVE_TASK_KEY);
          return;
        }
        if (st.state === 'completed') {
          // completed 产物可能已被清理（用户验收反馈：恢复后「产物读取失败」且无出口）。
          // 先验产物可读；不可读则清键回上传步并提示；可读则一次性恢复（读完即清键，下次访问全新上传）。
          let artifactsOk = false;
          try {
            const mdRes = await authFetch(agentMdApi.artifactUrl(stored, 'md'));
            artifactsOk = mdRes.ok;
          } catch {
            artifactsOk = false;
          }
          if (!artifactsOk) {
            localStorage.removeItem(ACTIVE_TASK_KEY);
            setError(t('agentMd.taskExpired'));
            return;
          }
          localStorage.removeItem(ACTIVE_TASK_KEY); // one-shot：completed 只恢复这一次
          onUploaded(stored);
          setStatus(st);
          setStep('result');
          return;
        }
        onUploaded(stored);
        setStatus(st); // StepProcessing 首轮 pollOnce 会按状态切到 review/result
      } catch {
        // 404/网络失败/任何恢复意外：任务不可续，清键回上传步，绝不留死路页面（用户验收反馈）
        localStorage.removeItem(ACTIVE_TASK_KEY);
        setError(t('agentMd.taskExpired'));
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 失败态（state=failed）由 nextStepFromStatus 留在 processing，由 StepProcessing 展示 + onFail 回上传
  const pollOnce = useCallback(async (): Promise<AgentMdStatus | null> => {
    if (!taskId) return null;
    const st = await agentMdApi.status(taskId);
    setStatus(st);
    const next = nextStepFromStatus(st.state);
    if (next === 'review') {
      const m = await agentMdApi.mapping(taskId);
      setItems(m.items);
    }
    if (next !== 'processing') setError(null); // 轮询成功推进（评审/出稿）即清横幅
    setStep(next);
    return st;
  }, [taskId]);

  return (
    // Layout 的 main 是固定高 + overflow-hidden（playground 等自管滚动），本页需自带滚动容器，
    // 否则长页面（评审 197 行映射表）被裁切且无法滑动（用户验收反馈）。
    <div
      className="mx-auto flex w-full max-w-4xl min-h-0 flex-1 flex-col gap-6 overflow-y-auto p-6"
      data-testid="agent-md-page"
    >
      <h1 className="text-xl font-semibold tracking-tight">{t('agentMd.title')}</h1>
      {error && (
        <div className="rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm font-medium text-destructive">
          {error}
        </div>
      )}
      {step === 'upload' && <StepUpload onUploaded={startTask} onCaseFiles={startCase} />}
      {step === 'case-review' && caseJobId && (
        <StepCaseReview jobId={caseJobId} onNewUpload={resetToUpload} />
      )}
      {step === 'processing' && (
        <StepProcessing
          status={status}
          pollOnce={pollOnce}
          onError={setError}
          onFail={resetToUpload}
        />
      )}
      {step === 'review' && taskId && (
        <StepReview
          items={items}
          onConfirm={async (edits: ItemEdits, options) => {
            const decisions = buildDecisions(items, edits);
            await agentMdApi.confirm(taskId, decisions, options);
            setStep('result');
          }}
        />
      )}
      {step === 'result' && taskId && (
        <StepResult taskId={taskId} onNewUpload={resetToUpload} engine={status?.engine} />
      )}
    </div>
  );
}

export default AgentMd;
