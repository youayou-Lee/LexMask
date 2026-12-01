// Copyright 2026 LexMask Contributors

// Issue#375（ask-5）：结果页引擎分支还原文案——skill=全可逆（账本即映射，星号值/
// 化名都可还原）vs local=仅化名可逆；数据源 = status.engine（本线真实引擎）。
// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import { StepResult } from './step-result';

vi.mock('@/services/api-client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/api-client')>();
  return {
    ...actual,
    authFetch: vi.fn(async (url: string) => {
      if (url.endsWith('/md')) {
        return { ok: true, text: async () => '# 脱敏 md' } as unknown as Response;
      }
      return {
        ok: true,
        json: async () => ({ retained_fields: [] }),
      } as unknown as Response;
    }),
  };
});

vi.mock('../api', () => ({
  agentMdApi: {
    artifactUrl: (taskId: string, kind: string) => `/api/v1/agent-md/${taskId}/artifacts/${kind}`,
  },
}));

afterEach(() => cleanup());

function renderResult(engine?: string) {
  render(
    <MemoryRouter>
      <StepResult taskId="tk-1" onNewUpload={vi.fn()} engine={engine} />
    </MemoryRouter>,
  );
}

describe('StepResult 引擎分支还原文案（Issue#375）', () => {
  it('engine=skill → 「全可逆」+ 映射表含原文警示', async () => {
    renderResult('skill');
    const hint = await screen.findByTestId('agent-md-restore-wording');
    expect(hint.textContent).toContain('全可逆');
    expect(hint.textContent).toContain('请勿外发');
    expect(screen.getByTestId('agent-md-engine-label').textContent).toContain('全可逆');
  });

  it('engine=local → 「仅化名可还原」（不把仅化名可逆说成全可逆）', async () => {
    renderResult('local');
    const hint = await screen.findByTestId('agent-md-restore-wording');
    expect(hint.textContent).toContain('仅化名可还原');
    expect(hint.textContent).not.toContain('全可逆');
    expect(screen.getByTestId('agent-md-engine-label').textContent).toContain('仅化名可逆');
  });

  it('engine 缺省（旧后端）→ 落 local 分支（不猜 skill）', async () => {
    renderResult(undefined);
    const hint = await screen.findByTestId('agent-md-restore-wording');
    expect(hint.textContent).toContain('仅化名可还原');
    expect(hint.textContent).not.toContain('全可逆');
  });
});
