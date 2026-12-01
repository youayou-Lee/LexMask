// Copyright 2026 LexMask Contributors

// Issue#375 §5 过程面判据③ + §6.1 落地三件之二：**过程事件零 PII 的前端 CI 门**
// ——时间线渲染层对「存储被篡改/上游漏拦」的事件记录做最后防线：
// 注入 quote/note/location/自由文本/夹带身份证·手机号·长数字的记录，
// 渲染产物（DOM 文本）一个都不许出现，命中即红。
// （后端同判据在 backend/tests/test_issue375_run_visibility.py 读侧 + 写侧已钉。）
//
// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { AgentRunTimeline } from './agent-run-timeline';
import type { AgentRunEventsResponse } from '@/services/jobsApi';

// 合成 PII（与后端探针同形；非真实证件号）
const FAKE_ID = '330102198804125512';
const FAKE_MOBILE = '13800138000';
const FAKE_LONG = '6222020200112233456';

// PII 正则判据（与后端 events.py PII_PROBE_RES 同族；命中即红）
const PII_RES: RegExp[] = [
  /(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)/,
  /(?<!\d)1[3-9]\d{9}(?!\d)/,
  /(?<!\d)\d{13,19}(?!\d)/,
];

const getAgentMdRunEvents = vi.fn<(jobId: string, itemId: string) => Promise<AgentRunEventsResponse>>();
vi.mock('@/services/jobsApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/jobsApi')>();
  return {
    ...actual,
    getAgentMdRunEvents: (...args: unknown[]) =>
      (getAgentMdRunEvents as unknown as (...a: unknown[]) => Promise<AgentRunEventsResponse>)(...args),
  };
});

afterEach(() => cleanup());

describe('过程事件零 PII 的前端 CI 门（§5 判据③）', () => {
  it('事件行注入 quote/note/location/自由文本 → 渲染 DOM 一个都不出现（命中即红）', async () => {
    getAgentMdRunEvents.mockResolvedValue({
      task_id: 'job1-item1',
      engine: 'skill',
      dropped: 0, // 假设读侧被绕过（纵深防御场景）：注入行直接到达前端
      events: [
        { ts: 't1', event: 'stage_done', stage: 'ledger', entries: 2,
          quote: FAKE_ID, note: `手机号 ${FAKE_MOBILE}`, location: 'P3' } as never,
        { ts: 't2', event: 'run_done', stage: 'apply', entries: 2,
          text: `银行卡 ${FAKE_LONG}` } as never,
      ],
      summary: { pages: 1, entries: 2, replacements: 2, rounds: 1, review_pack: false, failed_code: null },
    });
    const { container } = render(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    await screen.findByTestId('job-run-timeline');
    const text = container.textContent ?? '';
    for (const pii of [FAKE_ID, FAKE_MOBILE, FAKE_LONG]) {
      expect(text).not.toContain(pii);
    }
    for (const re of PII_RES) {
      expect(re.test(text)).toBe(false);
    }
  });

  it('机读码夹手机号/长数字 → 消毒后不渲染（诊断码位不出 PII）', async () => {
    getAgentMdRunEvents.mockResolvedValue({
      task_id: 'job1-item1',
      engine: null,
      dropped: 0,
      events: [
        { ts: 't1', event: 'run_failed', stage: 'ledger', code: `AGENT_${FAKE_MOBILE}` } as never,
        { ts: 't2', event: 'run_failed', stage: 'parse', code: `EXIT_${FAKE_LONG}` } as never,
      ],
      summary: { pages: null, entries: null, replacements: null, rounds: null, review_pack: false, failed_code: null },
    });
    const { container } = render(<AgentRunTimeline jobId="job1" itemId="item1" active={false} />);
    await screen.findByTestId('job-run-timeline');
    const text = container.textContent ?? '';
    expect(text).not.toContain(FAKE_MOBILE);
    expect(text).not.toContain(FAKE_LONG);
    for (const re of PII_RES) {
      expect(re.test(text)).toBe(false);
    }
  });
});
