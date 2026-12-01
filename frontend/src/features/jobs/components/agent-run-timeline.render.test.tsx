// Copyright 2026 LexMask Contributors

// Issue#375 §6.2：任务详情 run 时间线组件（回放=审计两用）+ 固定摘要区
// （账本 N 条 · 自检 N 轮 · 复核包已生成——§6.5 不可复现话术的固定摘要）。
// 数据源 = GET /jobs/{id}/items/{id}/agent-md/run-events（只读白名单事件）。
//
// @vitest-environment jsdom

import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AgentRunTimeline } from './agent-run-timeline';
import type { AgentRunEventsResponse } from '@/services/jobsApi';

const getAgentMdRunEvents = vi.fn<(jobId: string, itemId: string) => Promise<AgentRunEventsResponse>>();

vi.mock('@/services/jobsApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/jobsApi')>();
  return {
    ...actual,
    getAgentMdRunEvents: (...args: [string, string]) => getAgentMdRunEvents(...args),
  };
});

function resp(overrides: Partial<AgentRunEventsResponse>): AgentRunEventsResponse {
  return {
    task_id: 'job1-item1',
    engine: 'skill',
    dropped: 0,
    events: [],
    summary: {
      pages: null, entries: null, replacements: null, rounds: null,
      review_pack: false, failed_code: null,
    },
    ...overrides,
  };
}

const FULL_RUN: AgentRunEventsResponse = resp({
  events: [
    { ts: '2026-12-01T08:00:01.000+00:00', event: 'run_started', stage: 'parse' },
    { ts: '2026-12-01T08:00:05.000+00:00', event: 'stage_done', stage: 'parse', pages: 34, ms: 4200 },
    { ts: '2026-12-01T08:00:06.000+00:00', event: 'stage_started', stage: 'ledger', pages: 34 },
    { ts: '2026-12-01T08:04:10.000+00:00', event: 'stage_done', stage: 'ledger', entries: 42, ms: 244000 },
    { ts: '2026-12-01T08:04:11.000+00:00', event: 'stage_done', stage: 'apply', entries: 42, replacements: 97, round: 2, ms: 90 },
    { ts: '2026-12-01T08:04:11.500+00:00', event: 'run_done', stage: 'apply', entries: 42, round: 2, ms: 250000 },
  ],
  summary: {
    pages: 34, entries: 42, replacements: 97, rounds: 2,
    review_pack: true, failed_code: null,
  },
});

beforeEach(() => {
  getAgentMdRunEvents.mockReset();
  getAgentMdRunEvents.mockResolvedValue(FULL_RUN);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('AgentRunTimeline 固定摘要区（§6.5）', () => {
  it('账本 42 条 · 自检 2 轮 · 复核包已生成 三段齐备 + 引擎标识', async () => {
    render(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    await screen.findByTestId('job-run-summary');
    const line = screen.getByTestId('job-run-summary').textContent ?? '';
    expect(line).toContain('本卷账本 42 条');
    expect(line).toContain('自检 2 轮');
    expect(line).toContain('复核包已生成');
    expect(screen.getByTestId('job-run-engine').textContent).toContain('全可逆');
  });

  it('摘要缺段不编造：无轮次/无复核包 → 只有账本段', async () => {
    getAgentMdRunEvents.mockResolvedValue(resp({
      summary: { pages: 34, entries: 3, replacements: 3, rounds: null, review_pack: false, failed_code: null },
    }));
    render(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    await screen.findByTestId('job-run-summary');
    const line = screen.getByTestId('job-run-summary').textContent ?? '';
    expect(line).toContain('账本 3 条');
    expect(line).not.toContain('自检');
    expect(line).not.toContain('复核包已生成');
  });
});

describe('AgentRunTimeline 时间线回放', () => {
  it('事件按序成行：段标签+计数+耗时，行数=事件数', async () => {
    render(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    const rows = await screen.findAllByTestId('job-run-timeline-row');
    expect(rows).toHaveLength(6);
    const all = rows.map((r) => r.textContent ?? '').join('\n');
    expect(all).toContain('解析');
    expect(all).toContain('34 页');
    expect(all).toContain('账本 42 条');
    expect(all).toContain('97 处');
    expect(all).toContain('第 2 轮');
    expect(all).toContain('本次判读完成');
  });

  it('空流 = 暂无过程事件（轮询常态，非错误）', async () => {
    getAgentMdRunEvents.mockResolvedValue(resp({}));
    render(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    expect(await screen.findByTestId('job-run-timeline-empty').then((el) => el.textContent)).toContain('暂无');
  });

  it('active=true：挂载拉一次，2s 后再拉（既有详情轮询节奏）', async () => {
    vi.useFakeTimers();
    render(<AgentRunTimeline jobId="job1" itemId="item1" active={true} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(getAgentMdRunEvents).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(2100); });
    expect(getAgentMdRunEvents.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it('active 由 true→false：收尾再拉一次定帧（终态回放）', async () => {
    const { rerender } = render(<AgentRunTimeline jobId="job1" itemId="item1" active={true} />);
    await act(async () => { await Promise.resolve(); });
    rerender(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    await act(async () => { await Promise.resolve(); });
    expect(getAgentMdRunEvents.mock.calls.length).toBeGreaterThanOrEqual(2);
  });
});

describe('AgentRunTimeline 失败三段式卡（§4）', () => {
  it('failed_code → 三段卡：人话 + 诊断码 + 从已完成判读继续重跑 + 不自动降级，无 local 切换入口', async () => {
    getAgentMdRunEvents.mockResolvedValue(resp({
      summary: { pages: 34, entries: null, replacements: null, rounds: null, review_pack: false, failed_code: 'AGENT_TIMEOUT' },
      events: [
        { ts: 't', event: 'run_started', stage: 'parse' },
        { ts: 't', event: 'stage_failed', stage: 'ledger', code: 'AGENT_TIMEOUT', ms: 1000 },
        { ts: 't', event: 'run_failed', stage: 'ledger', code: 'AGENT_TIMEOUT', ms: 1000 },
      ],
    }));
    render(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    await screen.findByTestId('job-run-fail-card');
    expect(screen.getByTestId('job-run-fail-what').textContent).toContain('超时');
    expect(screen.getByTestId('job-run-fail-what').textContent).toContain('AGENT_TIMEOUT');
    expect(screen.getByTestId('job-run-fail-action').textContent).toContain('不重判');
    expect(screen.getByTestId('job-run-fail-why').textContent).toContain('自动降级');
    expect(screen.queryByTestId('job-run-fail-switch-local')).toBeNull();
  });
});

describe('AgentRunTimeline 读侧拦截计数', () => {
  it('dropped>0 → 显式提示（条数可见，内容不展示）', async () => {
    getAgentMdRunEvents.mockResolvedValue(resp({ dropped: 3, events: [{ ts: 't', event: 'run_started', stage: 'parse' }] }));
    render(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    expect((await screen.findByTestId('job-run-dropped')).textContent).toContain('3');
  });
});
