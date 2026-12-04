// Copyright 2026 LexMask Contributors
// @vitest-environment jsdom
//
// Issue#403 案级面板：聚合视图渲染 / 建议处置调用 / 建议失败披露。
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const getCaseMapping = vi.fn();
const generateCaseSuggestions = vi.fn();
const decideCaseSuggestion = vi.fn();

vi.mock('@/services/jobsApi', () => ({
  getCaseMapping: (...args: unknown[]) => getCaseMapping(...args),
  generateCaseSuggestions: (...args: unknown[]) => generateCaseSuggestions(...args),
  decideCaseSuggestion: (...args: unknown[]) => decideCaseSuggestion(...args),
}));

import { CaseMappingPanel } from './case-mapping-panel';

const MAPPING = {
  job_id: 'j1',
  status: 'done',
  rule_summary: { items: 2, revised_entries: 3 },
  conflicts: [{ quote: '甲公司', kept: {}, dropped: {} }],
  suggestions_status: 'not_generated',
  suggestions_error: null,
  pending_suggestions: 0,
  same_value_groups: [],
  failed_items: [],
  suggestions: [],
  suggestions_history: [],
  rows: [
    {
      id: 'E001',
      action: 'pseudonym',
      original_text: '甲公司全称',
      replacement: '某甲1',
      entity_type: '机构',
      files: [{ item_id: 'i1', filename: 'A卷.pdf', pages: [1] }],
    },
  ],
};

beforeEach(() => {
  vi.clearAllMocks();
  getCaseMapping.mockResolvedValue(MAPPING);
});

describe('CaseMappingPanel', () => {
  it('展开后渲染聚合行与冲突警示', async () => {
    render(<CaseMappingPanel jobId="j1" />);
    fireEvent.click(await screen.findByTestId('case-mapping-toggle'));
    await waitFor(() => expect(screen.getByText('甲公司全称')).toBeTruthy());
    expect(screen.getByText('某甲1')).toBeTruthy();
    expect(screen.getByTestId('case-mapping-conflicts')).toBeTruthy();
  });

  it('生成建议后逐条 accept 调后端并刷新', async () => {
    const suggestion = {
      id: 's1',
      canonical_quote: '甲公司全称',
      aliases: ['甲公司'],
      evidence: '简称写法',
      confidence: 'high' as const,
      status: 'pending' as const,
    };
    // C4 后台契约：generate 立即返回 started；完成态经 case-mapping 轮询读取
    generateCaseSuggestions.mockImplementation(async () => {
      getCaseMapping.mockResolvedValue({
        ...MAPPING,
        suggestions_status: 'done',
        suggestions: [suggestion],
        pending_suggestions: 1,
      });
      return { job_id: 'j1', started: true };
    });
    decideCaseSuggestion.mockResolvedValue({ job_id: 'j1', suggestion_id: 's1', status: 'accepted' });

    render(<CaseMappingPanel jobId="j1" />);
    fireEvent.click(await screen.findByTestId('case-mapping-toggle'));
    fireEvent.click(screen.getByTestId('case-suggestions-generate'));
    await waitFor(() => expect(screen.getByTestId('case-suggestion-s1')).toBeTruthy());
    fireEvent.click(screen.getByTestId('case-suggestion-accept-s1'));
    await waitFor(() =>
      expect(decideCaseSuggestion).toHaveBeenCalledWith('j1', 's1', 'accept'),
    );
  });

  it('建议生成失败显式警示（不静默）', async () => {
    getCaseMapping.mockResolvedValue({
      ...MAPPING,
      suggestions_status: 'failed',
      suggestions_error: 'agent 运行时失败（跳过建议）',
    });
    render(<CaseMappingPanel jobId="j1" />);
    fireEvent.click(await screen.findByTestId('case-mapping-toggle'));
    await waitFor(() => expect(screen.getByTestId('case-suggestions-error')).toBeTruthy());
  });

  it('jobId 为空不渲染', () => {
    const { container } = render(<CaseMappingPanel jobId={null} />);
    expect(container.innerHTML).toBe('');
  });

  it('服务端已有建议时展开即可见（I8 读取面）', async () => {
    getCaseMapping.mockResolvedValue({
      ...MAPPING,
      suggestions_status: 'done',
      suggestions: [
        {
          id: 'srv1',
          canonical_quote: '甲公司全称',
          aliases: ['甲公司'],
          evidence: '简称写法',
          confidence: 'high',
          status: 'pending',
        },
      ],
      pending_suggestions: 1,
    });
    render(<CaseMappingPanel jobId="j1" />);
    fireEvent.click(await screen.findByTestId('case-mapping-toggle'));
    await waitFor(() => expect(screen.getByTestId('case-suggestion-srv1')).toBeTruthy());
    expect(screen.getByTestId('case-suggestion-accept-srv1')).toBeTruthy();
  });

  it('失败文件显式挂账警示（I2）', async () => {
    getCaseMapping.mockResolvedValue({
      ...MAPPING,
      failed_items: [{ item_id: 'i2', filename: 'C卷.pdf', status: 'failed', error: 'parse' }],
    });
    render(<CaseMappingPanel jobId="j1" />);
    fireEvent.click(await screen.findByTestId('case-mapping-toggle'));
    await waitFor(() => expect(screen.getByTestId('case-mapping-failed-items')).toBeTruthy());
  });

  it('挂载时服务端 running → 自动恢复轮询（Minor-5）', async () => {
    let calls = 0;
    getCaseMapping.mockImplementation(async () => {
      calls += 1;
      if (calls === 1) {
        return { ...MAPPING, suggestions_status: 'running' };
      }
      return { ...MAPPING, suggestions_status: 'done' };
    });
    render(<CaseMappingPanel jobId="j1" />);
    // 首轮 load=running → 挂载自动启动轮询 → 第二轮 done 停止
    await waitFor(() => expect(calls).toBeGreaterThanOrEqual(2), { timeout: 4000 });
  });

  it('refreshToken 变化会重新拉取（C2 案级面板刷新）', async () => {
    const { rerender } = render(<CaseMappingPanel jobId="j1" refreshToken={0} />);
    await waitFor(() => expect(getCaseMapping).toHaveBeenCalledTimes(1));
    rerender(<CaseMappingPanel jobId="j1" refreshToken={1} />);
    await waitFor(() => expect(getCaseMapping.mock.calls.length).toBeGreaterThanOrEqual(2));
  });
});
