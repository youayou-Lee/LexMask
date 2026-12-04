// Copyright 2026 LexMask Contributors
// @vitest-environment jsdom
//
// Issue#414：多文件分流——>1 走 onCaseFiles（一案），=1 走原单卷上传，零交叉。
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { StepUpload } from './step-upload';

const uploadWithProgress = vi.fn();

vi.mock('../api', () => ({
  uploadWithProgress: (...args: unknown[]) => uploadWithProgress(...args),
  UploadError: class UploadError extends Error {},
}));

afterEach(() => {
  cleanup();
  uploadWithProgress.mockReset();
});

function makeFile(name: string): File {
  return new File([new Uint8Array([1, 2, 3])], name, { type: 'application/pdf' });
}

function picker(container: HTMLElement): HTMLInputElement {
  return container.querySelector('input[type="file"]') as HTMLInputElement;
}

describe('StepUpload 多文件分流（#414）', () => {
  it('单文件 → 走原 uploadWithProgress（单卷动线不变）', async () => {
    uploadWithProgress.mockReturnValue(new Promise(() => undefined));
    const onUploaded = vi.fn();
    const onCaseFiles = vi.fn();
    const { container } = render(
      <StepUpload onUploaded={onUploaded} onCaseFiles={onCaseFiles} />,
    );
    fireEvent.change(picker(container), { target: { files: [makeFile('a.pdf')] } });
    await waitFor(() => expect(uploadWithProgress).toHaveBeenCalledTimes(1));
    expect(onCaseFiles).not.toHaveBeenCalled();
  });

  it('多文件 → 走 onCaseFiles（建案），不发单卷上传', async () => {
    const onUploaded = vi.fn();
    const onCaseFiles = vi.fn().mockResolvedValue(undefined);
    const { container } = render(
      <StepUpload onUploaded={onUploaded} onCaseFiles={onCaseFiles} />,
    );
    fireEvent.change(picker(container), {
      target: { files: [makeFile('起诉状.pdf'), makeFile('举证材料.pdf')] },
    });
    await waitFor(() => expect(onCaseFiles).toHaveBeenCalledTimes(1));
    expect((onCaseFiles.mock.calls[0][0] as File[]).length).toBe(2);
    expect(uploadWithProgress).not.toHaveBeenCalled();
  });

  it('多文件上传中 dropzone 置灰（busy 覆盖整段）', async () => {
    let resolveCase: () => void = () => undefined;
    const onCaseFiles = vi.fn(
      () => new Promise<void>((resolve) => { resolveCase = resolve; }),
    );
    const { container } = render(<StepUpload onUploaded={vi.fn()} onCaseFiles={onCaseFiles} />);
    fireEvent.change(picker(container), {
      target: { files: [makeFile('a.pdf'), makeFile('b.pdf')] },
    });
    await waitFor(() => expect(onCaseFiles).toHaveBeenCalledTimes(1));
    const zone = screen.getByTestId('agent-md-dropzone');
    expect(zone.getAttribute('aria-disabled')).toBe('true');
    resolveCase();
    await waitFor(() => expect(zone.getAttribute('aria-disabled')).toBe('false'));
  });
});
