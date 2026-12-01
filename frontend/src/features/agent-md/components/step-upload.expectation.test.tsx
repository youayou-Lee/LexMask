// Copyright 2026 LexMask Contributors

// Issue#375 §6.3 F5（P0·已裁定）：预期设定在提交时——提交页顶部方差预期一句话 +
// 提交中防重复提交（拖拽位置灰，「重复提交不会更快」）。
//
// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { StepUpload } from './step-upload';

const uploadWithProgress = vi.fn();

vi.mock('../api', () => ({
  // 上传挂起不 resolve：稳定停在「提交中」态
  uploadWithProgress: (...args: unknown[]) => uploadWithProgress(...args),
  UploadError: class UploadError extends Error {
    code: string;
    constructor(message: string, code = 'UPLOAD_FAILED') {
      super(message);
      this.code = code;
    }
  },
}));

afterEach(() => {
  cleanup();
  uploadWithProgress.mockReset();
});

function makeFile(name = '卷.pdf'): File {
  return new File([new Uint8Array([1, 2, 3])], name, { type: 'application/pdf' });
}

function renderUpload() {
  const onUploaded = vi.fn();
  const utils = render(<StepUpload onUploaded={onUploaded} />);
  const input = utils.container.querySelector('input[type="file"]') as HTMLInputElement;
  expect(input).toBeTruthy();
  return { onUploaded, input };
}

describe('StepUpload 提交时预期与防重复提交（Issue#375 F5）', () => {
  it('上传前：提交页顶部有方差预期一句话', () => {
    render(<StepUpload onUploaded={vi.fn()} />);
    expect(screen.getByTestId('agent-md-expectation').textContent).toContain('耗时随卷而变');
  });

  it('提交中：拖拽位置灰 + 「重复提交不会更快」，第二次投递不再发起上传', async () => {
    uploadWithProgress.mockImplementation(
      () => new Promise<{ task_id: string }>(() => {}), // 永挂起 = 提交中
    );
    const { input } = renderUpload();

    fireEvent.change(input, { target: { files: [makeFile()] } });
    await waitFor(() => expect(screen.getByTestId('agent-md-submitting')).toBeTruthy());
    expect(uploadWithProgress).toHaveBeenCalledTimes(1);

    // 提交中重复投递（模拟手抖再拖一次）→ 不发第二次请求
    fireEvent.change(input, { target: { files: [makeFile()] } });
    expect(uploadWithProgress).toHaveBeenCalledTimes(1);
    expect(input.disabled).toBe(true);
    expect(screen.getByTestId('agent-md-submitting').textContent).toContain('重复提交不会更快');
  });

  it('提交完成：hint 消失并回调 onUploaded', async () => {
    uploadWithProgress.mockResolvedValue({ task_id: 'tk-9' });
    const { onUploaded, input } = renderUpload();
    fireEvent.change(input, { target: { files: [makeFile()] } });
    await waitFor(() => expect(onUploaded).toHaveBeenCalledWith('tk-9'));
    expect(screen.queryByTestId('agent-md-submitting')).toBeNull();
  });
});
