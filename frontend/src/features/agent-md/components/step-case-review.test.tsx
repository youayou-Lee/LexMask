// Copyright 2026 LexMask Contributors
// @vitest-environment jsdom
//
// Issue#414：案级审阅步骤——状态轮询/一键确认（409 可见）/失败挂账/导出入口。
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const getJob = vi.fn();
const commitAllReviews = vi.fn();
const batchDownloadZip = vi.fn();
const triggerDownload = vi.fn();

vi.mock('@/services/jobsApi', () => ({
  getJob: (...args: unknown[]) => getJob(...args),
  commitAllReviews: (...args: unknown[]) => commitAllReviews(...args),
  getCaseMapping: async () => ({
    job_id: 'j1', status: 'done', rule_summary: {}, conflicts: [], same_value_groups: [],
    failed_items: [], suggestions_status: 'not_generated', suggestions_error: null,
    pending_suggestions: 0, suggestions: [], suggestions_history: [], rows: [],
  }),
  generateCaseSuggestions: async () => ({ job_id: 'j1', started: true }),
  decideCaseSuggestion: async () => ({ job_id: 'j1', suggestion_id: 's', status: 'accepted' }),
}));
vi.mock('@/services/api', () => ({
  fileApi: { batchDownloadZip: (...args: unknown[]) => batchDownloadZip(...args) },
}));
vi.mock('@/features/auth/auth-context', () => ({
  useAuth: () => ({ status: { can_bulk_confirm: true } }),
}));
vi.mock('@/features/batch/hooks/use-batch-wizard-utils', () => ({
  triggerDownload: (...args: unknown[]) => triggerDownload(...args),
}));

import { StepCaseReview } from './step-case-review';

const AWAITING = {
  id: 'j1', title: '一案', status: 'awaiting_review',
  items: [
    { id: 'i1', job_id: 'j1', file_id: 'f1', sort_order: 0, status: 'awaiting_review', filename: '起诉状.pdf' },
    { id: 'i2', job_id: 'j1', file_id: 'f2', sort_order: 1, status: 'awaiting_review', filename: '举证材料.pdf' },
  ],
};

beforeEach(() => {
  vi.clearAllMocks();
  getJob.mockResolvedValue(AWAITING);
});

describe('StepCaseReview', () => {
  it('待审态渲染文件列表并允许一键确认', async () => {
    render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByText('起诉状.pdf')).toBeTruthy());
    expect(screen.getByTestId('case-file-status-i1')).toBeTruthy();
    expect(screen.getByTestId('case-confirm-all')).toBeTruthy();
  });

  it('确认被 409 拦截时错误可见（案级闸）', async () => {
    commitAllReviews.mockRejectedValue(new Error('存在 2 条未处置的案级别名建议，请先逐条确认或驳回'));
    render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-confirm-all')).toBeTruthy());
    fireEvent.click(screen.getByTestId('case-confirm-all'));
    await waitFor(() => expect(screen.getByTestId('case-msg')).toBeTruthy());
    expect(screen.getByTestId('case-msg').textContent).toContain('未处置');
  });

  it('失败文件显式挂账（不静默缺席）', async () => {
    getJob.mockResolvedValue({
      ...AWAITING,
      items: [
        AWAITING.items[0],
        { ...AWAITING.items[1], status: 'failed', error_message: 'parse' },
      ],
    });
    render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-failed-note')).toBeTruthy());
    expect(screen.getByTestId('case-failed-note').textContent).toContain('1');
  });

  it('全完成态显示导出按钮并可导出', async () => {
    getJob.mockResolvedValue({
      ...AWAITING,
      status: 'completed',
      items: AWAITING.items.map((it) => ({ ...it, status: 'completed', has_output: true })),
    });
    batchDownloadZip.mockResolvedValue(new Blob(['zip']));
    render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-export')).toBeTruthy());
    fireEvent.click(screen.getByTestId('case-export'));
    await waitFor(() => expect(batchDownloadZip).toHaveBeenCalled());
  });

  it('文件仍在处理时确认按钮禁用（C1 settled 门控）', async () => {
    getJob.mockResolvedValue({
      ...AWAITING,
      items: [
        AWAITING.items[0], // awaiting
        { ...AWAITING.items[1], status: 'processing' }, // 仍在识别
      ],
    });
    render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-confirm-all')).toBeTruthy());
    expect(screen.getByTestId('case-confirm-all').hasAttribute('disabled')).toBe(true);
    expect(screen.getByTestId('case-status').textContent).toContain('仍在识别');
  });

  it('全部就绪（settled）后确认按钮可用', async () => {
    render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-confirm-all')).toBeTruthy());
    expect(screen.getByTestId('case-confirm-all').hasAttribute('disabled')).toBe(false);
  });

  it('完成态停止轮询（I3）', async () => {
    getJob.mockResolvedValue({
      ...AWAITING,
      status: 'completed',
      items: AWAITING.items.map((it) => ({ ...it, status: 'completed', has_output: true })),
    });
    render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-status').textContent).toContain('整案已出稿'));
    const callsAtDone = getJob.mock.calls.length;
    await new Promise((r) => setTimeout(r, 3500));
    expect(getJob.mock.calls.length).toBe(callsAtDone); // 不再轮询
  });

  it('导出调用参数正确并延迟 revoke（I5）', async () => {
    getJob.mockResolvedValue({
      ...AWAITING,
      status: 'completed',
      items: AWAITING.items.map((it) => ({ ...it, status: 'completed', has_output: true })),
    });
    batchDownloadZip.mockResolvedValue(new Blob(['zip']));
    render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-export')).toBeTruthy());
    fireEvent.click(screen.getByTestId('case-export'));
    await waitFor(() => expect(triggerDownload).toHaveBeenCalled());
    const [ids, redacted, jobId] = batchDownloadZip.mock.calls[0] as [string[], boolean, string];
    expect(ids).toEqual(['f1', 'f2']);
    expect(redacted).toBe(true);
    expect(jobId).toBe('j1');
  });

  it('后台确认失败（awaiting 均带 error_message）→ confirming 复位并警示（六审 Important-1）', async () => {
    commitAllReviews.mockResolvedValue({ job_id: 'j1', total_awaiting: 1, confirmed: 0, failed: [], started: true });
    const { rerender } = render(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-confirm-all')).toBeTruthy());
    fireEvent.click(screen.getByTestId('case-confirm-all'));
    await waitFor(() => expect(commitAllReviews).toHaveBeenCalled());
    // 模拟后台渲染失败：item 留在 awaiting_review 且带 error_message
    getJob.mockResolvedValue({
      ...AWAITING,
      items: AWAITING.items.map((it) => ({ ...it, status: 'awaiting_review', error_message: 'render failed' })),
    });
    rerender(<StepCaseReview jobId="j1" onNewUpload={() => {}} />);
    await waitFor(() => expect(screen.getByTestId('case-msg').textContent).toContain('渲染失败'), { timeout: 5000 });
    const btn = screen.getByTestId('case-confirm-all');
    expect(btn.hasAttribute('disabled')).toBe(false); // confirming 已复位，可重试
  });
});
