// Copyright 2026 LexMask Contributors

import { useCallback, useEffect, useRef, useState } from 'react';
import { useDropzone, type FileRejection } from 'react-dropzone';
import { useT } from '@/i18n';
import { UploadError, uploadWithProgress } from '../api';
import { Button } from '@/components/ui/button';

/** Issue#414：供料模式一次上传的多文件档数上限（一案）。 */
export const MAX_CASE_FILES = 50;
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';

/** 清单条目键（去重/移除共用同一格式，双写必漂移——门⑥ M-4 单一来源）。 */
const fileKey = (f: File) => `${f.name}:${f.size}:${f.lastModified}`;

interface StepUploadProps {
  onUploaded: (taskId: string) => void;
  /** Issue#414：多文件上传（一案）——由页面层建 job 并进入案级审阅。 */
  onCaseFiles?: (files: File[]) => void | Promise<void>;
}

/**
 * 四步动线第一步：PDF 投递 + 加密 PDF 条件密码分支（Issue#75）。
 * 上传走 XHR（uploadWithProgress）拿真实上传进度——196MB 大文件 fetch 全程黑盒（用户验收反馈）。
 * 上传失败/拒收只走本步内的 issue 框展示（不喂页面横幅，评审 R1 去重——横幅留给后续步骤的错误）。
 */
export function StepUpload({ onUploaded, onCaseFiles }: StepUploadProps) {
  const t = useT();
  // file 留在组件态以便带密码重传；密码只存这里，不打日志、不进任何全局状态
  const [file, setFile] = useState<File | null>(null);
  // Issue#417：多文件待传清单——先收集（可追加/移除），点「开始识别」才建案；
  // 用户可能一次没传完，拖入即开跑没有余地（#414 的「拖入即开跑」用户反馈推翻）
  const [staged, setStaged] = useState<File[]>([]);
  // Issue#417：react-dropzone 的 onDrop 是异步回调——连续两次 drop 会读到同一个
  // 过期 state 闭包（第二次 setStaged 覆盖第一次，静默丢文件）。ref 镜像保证
  // 「读-改-写」原子；UI 渲染仍以 state 为准。
  const stagedRef = useRef<File[]>([]);
  const setStagedBoth = useCallback((next: File[]) => {
    stagedRef.current = next;
    setStaged(next);
  }, []);
  const [needPassword, setNeedPassword] = useState(false);
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [issue, setIssue] = useState<string | null>(null);
  const [progress, setProgress] = useState<{ percent: number; loadedBytes: number; totalBytes: number } | null>(
    null,
  );
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const formatMb = (bytes: number) => `${Math.round(bytes / (1024 * 1024))}MB`;

  const upload = useCallback(
    async (target: File, pwd?: string) => {
      if (busy) return; // Issue#375 F5：提交中防重复提交——第二次投递不发请求
      setBusy(true);
      setIssue(null);
      setProgress({ percent: 0, loadedBytes: 0, totalBytes: target.size });
      try {
        const data = await uploadWithProgress(target, pwd, (p) => setProgress(p));
        setPassword('');
        setNeedPassword(false);
        onUploaded(data.task_id);
      } catch (err) {
        if (err instanceof UploadError) {
          if (err.code === 'PDF_ENCRYPTED_NEEDS_PASSWORD') {
            setNeedPassword(true);
            setIssue(t('agentMd.needPassword'));
            return;
          }
          if (err.code === 'PDF_WRONG_PASSWORD') {
            setNeedPassword(true);
            setIssue(t('agentMd.wrongPassword'));
            return;
          }
          setIssue(`${t('agentMd.uploadFailed')}：${err.message}`);
          return;
        }
        // XHR 网络层失败等：同样给一句话反馈，绝不留死黑盒
        const message = err instanceof Error && err.message ? err.message : t('agentMd.uploadFailed');
        setIssue(`${t('agentMd.uploadFailed')}：${message}`);
      } finally {
        setBusy(false);
        setProgress(null);
      }
    },
    [busy, onUploaded, t],
  );

  const startCase = useCallback(() => {
    // Issue#417：显式开始——job 创建/上传/submit 全在页面层（onCaseFiles 契约不变），
    // 这里只管「点了才开始」；失败保留清单供重试（清了就得重新选文件，反人类）
    if (busy || !onCaseFiles || staged.length === 0) return;
    setBusy(true);
    setIssue(null);
    Promise.resolve(onCaseFiles(staged))
      .catch((exc) => {
        if (mountedRef.current) {
          setIssue(exc instanceof Error && exc.message ? exc.message : t('agentMd.uploadFailed'));
        }
      })
      .finally(() => {
        if (mountedRef.current) setBusy(false);
      });
  }, [busy, onCaseFiles, staged, t]);

  const removeStaged = useCallback((key: string) => {
    setStagedBoth(stagedRef.current.filter((f) => fileKey(f) !== key));
  }, [setStagedBoth]);

  const onDrop = useCallback(
    (accepted: File[]) => {
      if (accepted.length === 0) return;
      if (busy) return; // 提交中拖拽位已置灰（dropzone disabled），回调侧再兜一道
      if (accepted.length === 1 && stagedRef.current.length === 0) {
        // 单文件且清单为空：原单卷动线不变（简单路径不多一步）；清单判读走 ref
        // （state 闭包在异步 onDrop 里可能过期，会把「该入清单」误判成「单卷直传」）
        const picked = accepted[0];
        setFile(picked);
        setNeedPassword(false);
        setPassword('');
        void upload(picked);
        return;
      }
      if (!onCaseFiles) {
        setIssue(t('agentMd.rejectMultiple'));
        return;
      }
      // Issue#417：入待传清单——去重（同名同大小同修改时间）、上限 50 显式提示；
      // 读 ref 镜像（异步 onDrop 的 state 闭包可能过期），写 state+ref 双份
      const current = stagedRef.current;
      const seen = new Set(current.map(fileKey));
      const next = [...current];
      let truncated = false;
      for (const f of accepted) {
        const k = fileKey(f);
        if (seen.has(k)) continue;
        if (next.length >= MAX_CASE_FILES) {
          // 门⑥ M-2：先去重再查帽——truncated 只在「新文件被帽挡下」时为真，
          // 满 50 时重拖纯重复不再误报「超出部分未加入」
          truncated = true;
          continue;
        }
        seen.add(k);
        next.push(f);
      }
      setStagedBoth(next);
      setIssue(truncated ? t('agentMd.caseCapReached') : null);
    },
    [busy, upload, onCaseFiles, setStagedBoth, t],
  );

  const onDropRejected = useCallback(
    (rejections: FileRejection[]) => {
      const firstCode = rejections[0]?.errors[0]?.code;
      if (firstCode === 'file-invalid-type') {
        setIssue(t('agentMd.rejectNotPdf'));
        return;
      }
      if (firstCode === 'too-many-files') {
        setIssue(t('agentMd.rejectMultiple'));
        return;
      }
      setIssue(t('agentMd.rejectNotPdf'));
    },
    [t],
  );

  const { getRootProps, getInputProps, isDragActive } = useDropzone({
    onDrop,
    onDropRejected,
    accept: { 'application/pdf': ['.pdf'] },
    // Issue#417：不设 dropzone maxFiles——超限会整批拒收（accepted=0），
    // 上限由清单逻辑自管（caseCapReached 显式提示，收满 50 收余退回）
    multiple: true,
    disabled: busy,
  });

  const submitPassword = () => {
    if (!file || !password || busy) return;
    void upload(file, password);
  };

  return (
    <section className="flex flex-col gap-4" data-testid="agent-md-step-upload">
      {/* Issue#375 §6.3 F5（P0·已裁定）：预期设定在提交时——方差预期一句话置顶 */}
      <p
        className="rounded-lg border border-border bg-muted/40 px-3 py-2 text-sm leading-6 text-foreground"
        data-testid="agent-md-expectation"
      >
        {t('agentMd.expectationLine')}
      </p>
      <p className="text-sm leading-6 text-muted-foreground">{t('agentMd.uploadHint')}</p>
      <p className="text-xs leading-5 text-muted-foreground/80" data-testid="agent-md-case-hint">
        {t('agentMd.caseUploadHint')}
      </p>

      <div
        {...getRootProps()}
        aria-label={t('agentMd.dropHere')}
        aria-disabled={busy}
        className={cn(
          'group relative flex min-h-56 w-full cursor-pointer flex-col items-center justify-center gap-2 rounded-2xl border-2 border-dashed p-8 text-center transition-all duration-300 ease-out',
          isDragActive
            ? 'border-primary bg-primary/[0.04] ring-4 ring-primary/10'
            : 'border-border hover:border-foreground/15 hover:shadow-lg',
          busy && 'cursor-not-allowed opacity-65',
        )}
        data-testid="agent-md-dropzone"
      >
        <input {...getInputProps({ 'aria-label': t('agentMd.dropHere'), disabled: busy })} />
        <div className="mx-auto flex size-12 items-center justify-center rounded-[18px] bg-foreground text-background transition-transform duration-300 group-hover:scale-110">
          <svg className="size-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={1.5}
              d="M7 16a4 4 0 01-.88-7.903A5 5 0 1115.9 6L16 6a5 5 0 011 9.9M15 13l-3-3m0 0l-3 3m3-3v12"
            />
          </svg>
        </div>
        <p className="text-base font-semibold tracking-[-0.02em]">{t('agentMd.dropHere')}</p>
        <p className="text-sm text-muted-foreground">{t('agentMd.pdfOnly')}</p>
      </div>

      {staged.length > 0 && (
        <div className="rounded-2xl border border-border bg-card p-4" data-testid="agent-md-case-staged">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-sm font-medium text-foreground" data-testid="agent-md-case-staged-count">
              {t('agentMd.caseStagedCount').replace('{n}', String(staged.length))}
            </p>
            <Button size="sm" onClick={startCase} disabled={busy} data-testid="agent-md-case-start">
              {t('agentMd.caseStart').replace('{n}', String(staged.length))}
            </Button>
          </div>
          <ul className="mt-3 flex flex-col gap-1">
            {staged.map((f) => {
              const k = fileKey(f);
              return (
                <li
                  key={k}
                  className="flex items-center justify-between gap-2 rounded-lg bg-muted/40 px-3 py-1.5 text-sm"
                  data-testid="agent-md-case-staged-item"
                >
                  <span className="truncate text-foreground" title={f.name}>{f.name}</span>
                  <span className="flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
                    <span>{formatMb(f.size)}</span>
                    <button
                      type="button"
                      className="rounded px-1.5 py-0.5 text-muted-foreground transition-colors hover:bg-destructive/10 hover:text-destructive disabled:cursor-not-allowed disabled:opacity-50"
                      aria-label={`${t('agentMd.caseRemove')}：${f.name}`}
                      disabled={busy}
                      data-testid="agent-md-case-staged-remove"
                      onClick={() => removeStaged(k)}
                    >
                      ×
                    </button>
                  </span>
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {busy && progress && (
        <div
          className="flex flex-col gap-2 rounded-2xl border border-border bg-card p-4"
          data-testid="agent-md-upload-progress"
        >
          <p className="text-sm font-medium" data-testid="agent-md-upload-progress-text">
            {`${t('agentMd.uploadProgress')} ${progress.percent}% · ${formatMb(progress.loadedBytes)}/${formatMb(progress.totalBytes)}`}
          </p>
          <div className="h-2 w-full overflow-hidden rounded-full bg-muted">
            <div
              className="h-full rounded-full bg-primary transition-all duration-200 ease-out"
              style={{ width: `${progress.percent}%` }}
              role="progressbar"
              aria-valuenow={progress.percent}
              aria-valuemin={0}
              aria-valuemax={100}
            />
          </div>
          {/* Issue#375 F5：提交中防重复提交的说明就挂在提交态本身上 */}
          <p className="text-xs text-muted-foreground" data-testid="agent-md-submitting">
            {t('agentMd.submittingHint')}
          </p>
        </div>
      )}

      {issue && (
        <div
          className="rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm font-medium text-destructive"
          role="alert"
          data-testid="agent-md-upload-issue"
        >
          {issue}
        </div>
      )}

      {needPassword && (
        <form
          className="flex flex-col gap-2 rounded-2xl border border-border bg-card p-4"
          onSubmit={(e) => {
            e.preventDefault();
            submitPassword();
          }}
          data-testid="agent-md-password-form"
        >
          <label htmlFor="agent-md-password" className="text-sm font-medium text-foreground">
            {issue ?? t('agentMd.needPassword')}
          </label>
          <div className="flex gap-2">
            <Input
              id="agent-md-password"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="••••••"
              autoComplete="off"
              disabled={busy}
              data-testid="agent-md-password"
            />
            <Button type="submit" disabled={busy || !password} data-testid="agent-md-password-submit">
              {busy ? '…' : t('agentMd.passwordSubmit')}
            </Button>
          </div>
        </form>
      )}
    </section>
  );
}
