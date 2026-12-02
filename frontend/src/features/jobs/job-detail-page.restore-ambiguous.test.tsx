// Copyright 2026 LexMask Contributors

// Issue#375 run4 验收 C1（还原一对多提示·jobs 入口）：restore 响应 ambiguous
// 非空时，任务详情文件明细行明示「N 处一对多未还原（同实体多形态，宁可不猜）」；
// agent-md 与 jobs 两个还原入口共用同一 i18n 键 = 同口径。ambiguous 空 → 不出提示。
// @vitest-environment jsdom

import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const restoreMock = vi.fn();
const getJobMock = vi.fn();

vi.mock('@/services/jobsApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/jobsApi')>();
  return {
    ...actual,
    getJob: (...args: Parameters<typeof actual.getJob>) => getJobMock(...args),
    restoreJobItem: (...args: Parameters<typeof actual.restoreJobItem>) => restoreMock(...args),
  };
});

vi.mock('./components/agent-run-timeline', () => ({
  AgentRunTimeline: () => <div data-testid="agent-run-timeline-mock" />,
}));

import { JobDetailPage } from './job-detail-page';
import type { JobDetail } from '@/services/jobsApi';

const CREATED = '2026-01-01T00:00:00Z';

const ZERO_PROGRESS = {
  total_items: 1,
  pending: 0,
  processing: 0,
  queued: 0,
  parsing: 0,
  ner: 0,
  vision: 0,
  awaiting_review: 0,
  review_approved: 0,
  redacting: 0,
  completed: 1,
  failed: 0,
};

function makeJobDetail(): JobDetail {
  return {
    id: 'job-1',
    job_type: 'agent_batch',
    title: '供料任务',
    status: 'completed',
    skip_item_review: false,
    config: {},
    error_message: null,
    created_at: CREATED,
    updated_at: CREATED,
    progress: ZERO_PROGRESS,
    items: [
      {
        id: 'item-1',
        job_id: 'job-1',
        file_id: 'file-1',
        sort_order: 0,
        status: 'completed',
        filename: '卷.pdf',
        file_type: 'pdf',
        has_output: true,
        entity_count: 41,
        created_at: CREATED,
        updated_at: CREATED,
      },
    ],
  };
}

function renderDetail() {
  return render(
    <MemoryRouter initialEntries={['/jobs/job-1']}>
      <Routes>
        <Route path="/jobs/:jobId" element={<JobDetailPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  getJobMock.mockResolvedValue(makeJobDetail());
});

afterEach(() => {
  cleanup();
  restoreMock.mockReset();
  getJobMock.mockReset();
});

describe('job-detail 一键还原 一对多提示（Issue#375 run4）', () => {
  it('ambiguous 非空 → 明细行出现「N 处一对多未还原（同实体多形态，宁可不猜）」，与 agent-md 入口同口径', async () => {
    restoreMock.mockResolvedValue({
      restored_md: '# 原文',
      restored_count: 127,
      engine: 'skill',
      ambiguous: [
        { key: '周某4', candidates: ['周阿四', '周四私'], occurrences: 8 },
      ],
      unknown: [],
    });
    renderDetail();

    const btn = await screen.findByTestId('job-item-restore-item-1');
    btn.click();
    await waitFor(() =>
      expect(screen.getByTestId('job-item-restore-ambiguous')).toBeTruthy(),
    );
    const hint = screen.getByTestId('job-item-restore-ambiguous').textContent ?? '';
    expect(hint).toContain('1');
    expect(hint).toContain('一对多未还原');
    expect(hint).toContain('同实体多形态');
    expect(hint).toContain('宁可不猜');
    // P3b（复验 §5）：计数口径写明 + 合计出现处数（occurrences=8）
    expect(hint).toContain('按不同原文计');
    expect(hint).toContain('8');
  });

  it('ambiguous 为空 → 不出提示（不出「0 处」占位）', async () => {
    restoreMock.mockResolvedValue({
      restored_md: '# 原文',
      restored_count: 135,
      engine: 'skill',
      ambiguous: [],
      unknown: [],
    });
    renderDetail();
    const btn = await screen.findByTestId('job-item-restore-item-1');
    btn.click();
    await waitFor(() => expect(restoreMock).toHaveBeenCalled());
    // 下载完成且无歧义 → 不渲染提示节点
    await waitFor(() => {
      expect(screen.queryByTestId('job-item-restore-ambiguous')).toBeNull();
    });
  });

  it('还原失败仍走既有错误通道（不吞错误不出歧义提示）', async () => {
    restoreMock.mockRejectedValue(new Error('映射表不是合法 JSON'));
    renderDetail();
    const btn = await screen.findByTestId('job-item-restore-item-1');
    btn.click();
    await waitFor(() =>
      expect(screen.getByTestId('job-item-restore-error')).toBeTruthy(),
    );
    expect(screen.getByTestId('job-item-restore-error').textContent).toContain('映射表');
    expect(screen.queryByTestId('job-item-restore-ambiguous')).toBeNull();
  });
});
