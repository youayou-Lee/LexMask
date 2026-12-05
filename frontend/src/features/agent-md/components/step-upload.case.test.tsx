// Copyright 2026 LexMask Contributors
// @vitest-environment jsdom
//
// Issue#417：多文件先入待传清单（可追加/移除/去重/上限），点「开始识别」才建案；
// =1 且清单为空走原单卷上传，零交叉。Issue#414 的 onCaseFiles 契约不变。
// 注意：react-dropzone 经 Promise.resolve(...).then 异步调 onDrop（act 外），
// 断言一律走 waitFor 等 flush；连续 drop 间不 await 时组件用 ref 镜像防丢。
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { MAX_CASE_FILES, StepUpload } from './step-upload';

const uploadWithProgress = vi.fn();

vi.mock('../api', () => ({
  uploadWithProgress: (...args: unknown[]) => uploadWithProgress(...args),
  UploadError: class UploadError extends Error {},
}));

afterEach(() => {
  cleanup();
  uploadWithProgress.mockReset();
});

// Issue#417 门⑥ I-1：lastModified 必须钉死——jsdom File 默认取构造时刻 Date.now()，
// 重 drop 同名文件键必不同，「真重复」永远构造不出来（假绿根源）
function makeFile(name: string, lastModified = 1700000000000): File {
  return new File([new Uint8Array([1, 2, 3])], name, { type: 'application/pdf', lastModified });
}

function picker(container: HTMLElement): HTMLInputElement {
  return container.querySelector('input[type="file"]') as HTMLInputElement;
}

function dropFiles(container: HTMLElement, files: File[]) {
  fireEvent.change(picker(container), { target: { files } });
}

function stagedCount(): string {
  return screen.getByTestId('agent-md-case-staged-count').textContent ?? '';
}

describe('StepUpload 多文件待传清单（#417）', () => {
  it('单文件且清单为空 → 走原 uploadWithProgress（单卷动线不变）', async () => {
    uploadWithProgress.mockReturnValue(new Promise(() => undefined));
    const onUploaded = vi.fn();
    const onCaseFiles = vi.fn();
    const { container } = render(
      <StepUpload onUploaded={onUploaded} onCaseFiles={onCaseFiles} />,
    );
    dropFiles(container, [makeFile('a.pdf')]);
    await waitFor(() => expect(uploadWithProgress).toHaveBeenCalledTimes(1));
    expect(onCaseFiles).not.toHaveBeenCalled();
    expect(screen.queryByTestId('agent-md-case-staged')).toBeNull();
  });

  it('多文件 → 先入清单不建案：onCaseFiles 不调用、计数与「开始识别」出现', async () => {
    const onCaseFiles = vi.fn();
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={onCaseFiles} />);
    dropFiles(container, [makeFile('起诉状.pdf'), makeFile('举证材料.pdf')]);
    await waitFor(() => expect(stagedCount()).toContain('2'));
    expect(onCaseFiles).not.toHaveBeenCalled();
    expect(uploadWithProgress).not.toHaveBeenCalled();
    expect(screen.getByTestId('agent-md-case-start')).toBeTruthy();
    expect(screen.getAllByTestId('agent-md-case-staged-item').length).toBe(2);
  });

  it('点「开始识别」→ onCaseFiles 收到全部清单文件', async () => {
    const onCaseFiles = vi.fn().mockResolvedValue(undefined);
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={onCaseFiles} />);
    dropFiles(container, [makeFile('a.pdf'), makeFile('b.pdf')]);
    await waitFor(() => expect(stagedCount()).toContain('2'));
    fireEvent.click(screen.getByTestId('agent-md-case-start'));
    await waitFor(() => expect(onCaseFiles).toHaveBeenCalledTimes(1));
    const files = onCaseFiles.mock.calls[0][0] as File[];
    expect(files.map((f) => f.name)).toEqual(['a.pdf', 'b.pdf']);
    expect(uploadWithProgress).not.toHaveBeenCalled();
  });

  it('开始期间整段 busy（dropzone 置灰），结束恢复', async () => {
    let resolveCase: () => void = () => undefined;
    const onCaseFiles = vi.fn(
      () => new Promise<void>((resolve) => { resolveCase = resolve; }),
    );
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={onCaseFiles} />);
    dropFiles(container, [makeFile('a.pdf'), makeFile('b.pdf')]);
    await waitFor(() => expect(stagedCount()).toContain('2'));
    fireEvent.click(screen.getByTestId('agent-md-case-start'));
    await waitFor(() => expect(onCaseFiles).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId('agent-md-dropzone').getAttribute('aria-disabled')).toBe('true');
    resolveCase();
    await waitFor(() => expect(screen.getByTestId('agent-md-dropzone').getAttribute('aria-disabled')).toBe('false'));
  });

  it('追加与去重：混批（重复+新增）drop 后计数 5；载荷 a.pdf 只一份且键全唯一', async () => {
    // 门⑥ I-1：去重的可观察终点是「开始识别」的载荷——计数 waitFor 用**新增文件**
    // 落地作批次终点（重复不改变计数，等它=不可观察），载荷断言去重真伪
    const onCaseFiles = vi.fn().mockResolvedValue(undefined);
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={onCaseFiles} />);
    dropFiles(container, [makeFile('a.pdf'), makeFile('b.pdf')]);
    dropFiles(container, [makeFile('c.pdf'), makeFile('d.pdf')]);
    await waitFor(() => expect(stagedCount()).toContain('4'));
    dropFiles(container, [makeFile('a.pdf'), makeFile('e.pdf')]); // 重复 + 新增混批
    await waitFor(() => expect(stagedCount()).toContain('5')); // e.pdf 落地=本批已被处理
    fireEvent.click(screen.getByTestId('agent-md-case-start'));
    await waitFor(() => expect(onCaseFiles).toHaveBeenCalledTimes(1));
    const files = onCaseFiles.mock.calls[0][0] as File[];
    expect(files.length).toBe(5);
    expect(files.filter((f) => f.name === 'a.pdf').length).toBe(1); // 去重生效
    const keys = files.map((f) => `${f.name}:${f.size}:${f.lastModified}`);
    expect(new Set(keys).size).toBe(5); // 键全唯一
  });

  it('清单已有内容时 drop 1 份 → 追加进清单而非单卷动线', async () => {
    uploadWithProgress.mockReturnValue(new Promise(() => undefined));
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={vi.fn()} />);
    dropFiles(container, [makeFile('a.pdf'), makeFile('b.pdf')]);
    dropFiles(container, [makeFile('c.pdf')]);
    await waitFor(() => expect(stagedCount()).toContain('3'));
    expect(uploadWithProgress).not.toHaveBeenCalled();
  });

  it('移除：逐个移除 → 计数递减；清空后清单区消失', async () => {
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={vi.fn()} />);
    dropFiles(container, [makeFile('a.pdf'), makeFile('b.pdf')]);
    await waitFor(() => expect(stagedCount()).toContain('2'));
    fireEvent.click(screen.getAllByTestId('agent-md-case-staged-remove')[0]);
    await waitFor(() => expect(stagedCount()).toContain('1'));
    fireEvent.click(screen.getAllByTestId('agent-md-case-staged-remove')[0]);
    await waitFor(() => expect(screen.queryByTestId('agent-md-case-staged')).toBeNull());
    expect(screen.queryByTestId('agent-md-case-start')).toBeNull();
  });

  it('超上限：一次 drop 上限+1 份 → 只收 50 并显式提示（不静默吞）', async () => {
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={vi.fn()} />);
    const files = Array.from({ length: MAX_CASE_FILES + 1 }, (_, i) => makeFile(`f${i}.pdf`));
    dropFiles(container, files);
    await waitFor(() => expect(stagedCount()).toContain(String(MAX_CASE_FILES)));
    expect(screen.getAllByTestId('agent-md-case-staged-item').length).toBe(MAX_CASE_FILES);
    expect(screen.getByTestId('agent-md-upload-issue').textContent).toContain('50');
  });

  it('开始失败 → issue 提示且清单保留可重试', async () => {
    const onCaseFiles = vi.fn().mockRejectedValue(new Error('boom'));
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={onCaseFiles} />);
    dropFiles(container, [makeFile('a.pdf'), makeFile('b.pdf')]);
    await waitFor(() => expect(stagedCount()).toContain('2'));
    fireEvent.click(screen.getByTestId('agent-md-case-start'));
    await waitFor(() => expect(screen.getByTestId('agent-md-upload-issue')).toBeTruthy());
    expect(stagedCount()).toContain('2');
    expect(screen.getByTestId('agent-md-case-start')).toBeTruthy();
  });
});
