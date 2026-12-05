// Copyright 2026 LexMask Contributors
// @vitest-environment jsdom
//
// Issue#414：多文件一案动线——建 job → 逐文件登记同 job → submit → 案级审阅；
// 中途失败点名 + 清理孤儿 job（门⑥五审 I1/I7）。
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const createJob = vi.fn();
const submitJob = vi.fn();
const deleteJob = vi.fn();
const upload = vi.fn();
const getJob = vi.fn();
const uploadWithProgress = vi.fn();

vi.mock('@/services/jobsApi', () => ({
  createJob: (...a: unknown[]) => createJob(...a),
  submitJob: (...a: unknown[]) => submitJob(...a),
  deleteJob: (...a: unknown[]) => deleteJob(...a),
  getJob: (...a: unknown[]) => getJob(...a),
  commitAllReviews: vi.fn(),
  getCaseMapping: async () => ({
    job_id: 'j1', status: 'done', rule_summary: {}, conflicts: [], same_value_groups: [],
    failed_items: [], suggestions_status: 'not_generated', suggestions_error: null,
    pending_suggestions: 0, suggestions: [], suggestions_history: [], rows: [],
  }),
  generateCaseSuggestions: async () => ({ job_id: 'j1', started: true }),
  decideCaseSuggestion: async () => ({}),
}));
vi.mock('@/services/api', () => ({
  fileApi: { upload: (...a: unknown[]) => upload(...a), batchDownloadZip: vi.fn() },
}));
vi.mock('./api', () => ({
  agentMdApi: {},
  uploadWithProgress: (...a: unknown[]) => uploadWithProgress(...a),
  UploadError: class UploadError extends Error {
    code: string;
    errorCode?: string;
    constructor(message: string, code = 'UPLOAD_FAILED') {
      super(message);
      this.code = code;
      this.errorCode = code;
    }
  },
}));
vi.mock('@/features/auth/auth-context', () => ({
  useAuth: () => ({ status: { can_bulk_confirm: true } }),
}));
vi.mock('@/features/batch/hooks/use-batch-wizard-utils', () => ({ triggerDownload: vi.fn() }));

import AgentMd from './agent-md-page';

function makeFile(name: string): File {
  return new File([new Uint8Array([1])], name, { type: 'application/pdf' });
}

function renderPage() {
  const utils = render(
    <MemoryRouter>
      <AgentMd />
    </MemoryRouter>,
  );
  const input = utils.container.querySelector('input[type="file"]') as HTMLInputElement;
  return { ...utils, input };
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  getJob.mockResolvedValue({
    id: 'job-case-1', title: '一案', status: 'awaiting_review',
    items: [
      { id: 'i1', job_id: 'job-case-1', file_id: 'f1', sort_order: 0, status: 'awaiting_review', filename: 'A.pdf' },
    ],
  });
});

afterEach(() => cleanup());

describe('AgentMd 多文件一案动线（#414）', () => {
  it('多文件 → 建 job、逐文件登记同一 job、submit、进入案级审阅', async () => {
    createJob.mockResolvedValue({ id: 'job-case-1' });
    upload.mockResolvedValue({});
    submitJob.mockResolvedValue({ id: 'job-case-1' });

    const { input } = renderPage();
    fireEvent.change(input, { target: { files: [makeFile('起诉状.pdf'), makeFile('举证材料.pdf')] } });
    // Issue#417：先入待传清单，点「开始识别」才建案
    await waitFor(() => expect(screen.getByTestId('agent-md-case-start')).toBeTruthy());
    fireEvent.click(screen.getByTestId('agent-md-case-start'));

    await waitFor(() => expect(createJob).toHaveBeenCalledTimes(1));
    expect(createJob.mock.calls[0][0]).toMatchObject({ job_type: 'agent_batch' });
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(2));
    expect(upload.mock.calls[0][2]).toBe('job-case-1');
    expect(upload.mock.calls[1][2]).toBe('job-case-1');
    await waitFor(() => expect(submitJob).toHaveBeenCalledWith('job-case-1'));
    await waitFor(() =>
      expect(screen.getByTestId('agent-md-step-case-review')).toBeTruthy(),
    );
  });

  it('第 2 件上传失败 → 点名文件并清理 job（不留孤儿）', async () => {
    createJob.mockResolvedValue({ id: 'job-case-1' });
    upload
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { errorCode: 'X' }));
    deleteJob.mockResolvedValue({});

    const { input } = renderPage();
    fireEvent.change(input, { target: { files: [makeFile('A.pdf'), makeFile('B.pdf')] } });
    // Issue#417：先入待传清单，点「开始识别」才建案
    await waitFor(() => expect(screen.getByTestId('agent-md-case-start')).toBeTruthy());
    fireEvent.click(screen.getByTestId('agent-md-case-start'));

    await waitFor(() => expect(deleteJob).toHaveBeenCalledWith('job-case-1'));
    // #417：失败后待传清单保留（B.pdf 同时在清单与页面横幅）——用横幅唯一短语定位
    const banner = await screen.findByText(/已清理本次上传/);
    expect(banner.textContent).toContain('B.pdf');
    expect(submitJob).not.toHaveBeenCalled();
  });

  it('submit 失败同样清理 job', async () => {
    createJob.mockResolvedValue({ id: 'job-case-1' });
    upload.mockResolvedValue({});
    submitJob.mockRejectedValue(new Error('submit boom'));
    deleteJob.mockResolvedValue({});

    const { input } = renderPage();
    fireEvent.change(input, { target: { files: [makeFile('A.pdf'), makeFile('B.pdf')] } });
    // Issue#417：先入待传清单，点「开始识别」才建案
    await waitFor(() => expect(screen.getByTestId('agent-md-case-start')).toBeTruthy());
    fireEvent.click(screen.getByTestId('agent-md-case-start'));

    await waitFor(() => expect(deleteJob).toHaveBeenCalledWith('job-case-1'));
    expect(screen.queryByTestId('agent-md-step-case-review')).toBeNull();
  });
});
