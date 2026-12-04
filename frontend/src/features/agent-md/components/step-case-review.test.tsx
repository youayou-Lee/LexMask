// Copyright 2026 LexMask Contributors
// @vitest-environment jsdom
//
// Issue#414：案级审阅步骤——状态轮询/一键确认（409 可见）/失败挂账/导出入口。
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const getJob = vi.fn();
const commitAllReviews = vi.fn();
const batchDownloadZip = vi.fn();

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
});
