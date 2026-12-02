// Copyright 2026 LexMask Contributors

// Issue#375 run5 残留③（复验 §6 FAIL）：单文件供料结果页挂 run 时间线——
// 盯进度+回放两用的单文件入口。数据通道 = 新增 GET /agent-md/{id}/run-events
// （与批量线 /jobs/{j}/items/{i}/agent-md/run-events 同一响应契约）。
// AgentRunTimeline 按 props 分流：taskId=单文件线；jobId+itemId=批量任务详情。
// @vitest-environment jsdom

import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

const runEventsMock = vi.fn();
const batchRunEventsMock = vi.fn();

vi.mock('@/services/jobsApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/jobsApi')>();
  return {
    ...actual,
    getAgentMdTaskRunEvents: (...args: Parameters<typeof actual.getAgentMdTaskRunEvents>) =>
      runEventsMock(...args),
    getAgentMdRunEvents: (...args: Parameters<typeof actual.getAgentMdRunEvents>) =>
      batchRunEventsMock(...args),
  };
});

vi.mock('../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api')>();
  return {
    ...actual,
    agentMdApi: {
      ...actual.agentMdApi,
      restore: vi.fn(),
    },
  };
});

vi.mock('@/services/api-client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/api-client')>();
  return {
    ...actual,
    authFetch: vi.fn(async () => ({
      ok: true,
      text: async () => '# 脱敏稿',
      json: async () => ({ retained_fields: [] }),
    })),
  };
});

import { AgentRunTimeline } from '@/features/jobs/components/agent-run-timeline';
import { StepResult } from './step-result';

const EVENTS_BODY = {
  task_id: 't-1-t-1',
  engine: 'skill',
  dropped: 0,
  events: [
    { ts: '2026-12-01T00:00:01.000+00:00', task_id: 't-1-t-1', event: 'run_started', stage: 'parse' },
    {
      ts: '2026-12-01T00:00:42.000+00:00', task_id: 't-1-t-1', event: 'stage_done',
      stage: 'parse', pages: 8, ms: 41000,
    },
    {
      ts: '2026-12-01T00:02:17.000+00:00', task_id: 't-1-t-1', event: 'stage_done',
      stage: 'apply', entries: 40, replacements: 137, round: 1, ms: 800,
    },
  ],
  summary: { pages: 8, entries: 40, replacements: 137, rounds: 1, review_pack: false, failed_code: null },
};

function renderResult() {
  return render(
    <MemoryRouter>
      <StepResult taskId="t-1" onNewUpload={() => {}} engine="skill" />
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  runEventsMock.mockReset();
  batchRunEventsMock.mockReset();
});

describe('step-result 单文件 run 时间线（Issue#375 run5 残留③）', () => {
  it('结果页挂载时间线：按 taskId 读 /agent-md/{id}/run-events，事件行与固定摘要在场', async () => {
    runEventsMock.mockResolvedValue(EVENTS_BODY);
    renderResult();

    await waitFor(() => expect(screen.getByTestId('job-run-timeline')).toBeTruthy());
    expect(runEventsMock).toHaveBeenCalledWith('t-1');
    expect(batchRunEventsMock).not.toHaveBeenCalled();
    // 回放定帧（结果页=终态）：只拉一次，不开 2s 轮询
    await new Promise((r) => setTimeout(r, 2200));
    expect(runEventsMock).toHaveBeenCalledTimes(1);
    // 事件行：解析完成 + 自检完成（计数）
    const rows = screen.getAllByTestId('job-run-timeline-row');
    expect(rows.length).toBe(3);
    expect(rows[2].textContent).toContain('137');
    // 固定摘要（§6.5）：本卷账本 40 条 · 自检 1 轮
    expect(screen.getByTestId('job-run-summary').textContent).toContain('40');
    // 引擎徽记
    expect(screen.getByTestId('job-run-engine').textContent).toContain('AI 判读');
  });

  it('事件流读取失败不打断结果页主内容（时间线空态）', async () => {
    runEventsMock.mockRejectedValue(new Error('network down'));
    renderResult();
    await waitFor(() => expect(screen.getByTestId('job-run-timeline')).toBeTruthy());
    expect(screen.getByTestId('job-run-timeline-empty').textContent).toContain('暂');
    // MD 预览主内容不受牵连
    await waitFor(() => expect(screen.getByTestId('agent-md-md-preview')).toBeTruthy());
  });
});

describe('AgentRunTimeline 双数据通道路由（run5 残留③）', () => {
  it('taskId prop → 单文件读取 API；不给 taskId 走批量 job/item 读取（既有行为不回归）', async () => {
    runEventsMock.mockResolvedValue(EVENTS_BODY);
    render(
      <MemoryRouter>
        <AgentRunTimeline taskId="tk-9" itemId={undefined} jobId={undefined} active={false} />
      </MemoryRouter>,
    );
    await waitFor(() => expect(runEventsMock).toHaveBeenCalledWith('tk-9'));
    expect(batchRunEventsMock).not.toHaveBeenCalled();

    cleanup();
    runEventsMock.mockClear();
    batchRunEventsMock.mockResolvedValue({ ...EVENTS_BODY, task_id: 'j-i' });
    render(
      <MemoryRouter>
        <AgentRunTimeline jobId="j-1" itemId="i-1" active={false} />
      </MemoryRouter>,
    );
    await waitFor(() => expect(batchRunEventsMock).toHaveBeenCalledWith('j-1', 'i-1'));
    expect(runEventsMock).not.toHaveBeenCalled();
  });
});
