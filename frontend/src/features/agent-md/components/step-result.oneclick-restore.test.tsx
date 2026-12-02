// Copyright 2026 LexMask Contributors

// Issue#375 子任务 4：产品内一键还原（结果页直取 file_store 映射，免上传）。
// 上传式还原入口（agent-md-go-restore → /restore）保留不变。
// @vitest-environment jsdom

import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

const restoreMock = vi.fn();

vi.mock('../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api')>();
  return {
    ...actual,
    agentMdApi: {
      ...actual.agentMdApi,
      restore: (...args: Parameters<typeof actual.agentMdApi.restore>) => restoreMock(...args),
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

import { StepResult } from './step-result';

const restoredBody = {
  file_id: 'out-1',
  engine: 'skill',
  spec_version: '2.1',
  restored_md: '# 执行情况报告\n\n申请人张三，身份证号330102198804125512。',
  restored_count: 4,
  ambiguous: [],
  unknown: [],
  hits: { placeholder: 0, pseudonym: 2, generalized: 2, skipped_boundary: 0 },
  parse_warnings: [],
};

function renderStep() {
  return render(
    <MemoryRouter>
      <StepResult taskId="t-1" onNewUpload={() => {}} />
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  restoreMock.mockReset();
});

describe('step-result 一键还原（Issue#375）', () => {
  it('点击一键还原 → 调 /restore → 展示原文 md + engine 数据位 + 原文警示条', async () => {
    restoreMock.mockResolvedValue(restoredBody);
    renderStep();

    const btn = await waitFor(() => screen.getByTestId('agent-md-onclick-restore'));
    btn.click();
    await waitFor(() => expect(screen.getByTestId('agent-md-restore-result')).toBeTruthy());
    expect(restoreMock).toHaveBeenCalledWith('t-1');
    // engine 数据位：按引擎给承诺的挂点（文案分支在前端子任务落）
    expect(screen.getByTestId('agent-md-restore-engine').textContent).toContain('skill');
    expect(screen.getByTestId('agent-md-restored-text').textContent).toContain('张三');
    // 安全面（§3）：还原结果含原文 → 固定警示条在场
    expect(screen.getByTestId('agent-md-restore-pii-warning')).toBeTruthy();
    // 已还原计数
    expect(screen.getByTestId('agent-md-restore-meta').textContent).toContain('4');
  });

  it('还原失败（映射表损坏等）→ 显式错误文案，不弹静默空结果', async () => {
    restoreMock.mockRejectedValue(new Error('映射表不是合法 JSON'));
    renderStep();

    const btn = await waitFor(() => screen.getByTestId('agent-md-onclick-restore'));
    btn.click();
    await waitFor(() => expect(screen.getByTestId('agent-md-restore-error')).toBeTruthy());
    expect(screen.getByTestId('agent-md-restore-error').textContent).toContain('映射表不是合法 JSON');
    expect(screen.queryByTestId('agent-md-restore-result')).toBeNull();
  });

  it('歧义/未知清单在场时给计数提示', async () => {
    restoreMock.mockResolvedValue({
      ...restoredBody,
      ambiguous: [{ key: '330102********5512', candidates: ['a', 'b'] }],
      unknown: ['[PERSON_9]'],
    });
    renderStep();

    const btn = await waitFor(() => screen.getByTestId('agent-md-onclick-restore'));
    btn.click();
    await waitFor(() => expect(screen.getByTestId('agent-md-restore-ambiguous')).toBeTruthy());
    expect(screen.getByTestId('agent-md-restore-unknown')).toBeTruthy();
    // Issue#375 run4（验收 C1）用户裁定口径；jobs 入口（job-detail）复用同一 i18n 键 = 同口径
    const hint = screen.getByTestId('agent-md-restore-ambiguous').textContent ?? '';
    expect(hint).toContain('1');
    expect(hint).toContain('一对多未还原');
    expect(hint).toContain('同实体多形态');
    expect(hint).toContain('宁可不猜');
  });

  // P3b（复验 §5）：「N 处」实为按 key 计数——occurrences 在位时文案必须写明
  // 「按类计数」口径并同时给出合计出现处数（旧载荷缺 occurrences 不编造合计）。
  it('ambiguous 计数口径：occurrences 在位 → 按类计数 + 合计出现处数', async () => {
    // 工厂构造（直写 `key: '<字面量>'` 会撞公开树凭据扫描的 credential_literal 形状）
    const amb = (k: string, occurrences: number) => ({ key: k, candidates: [], occurrences });
    restoreMock.mockResolvedValue({
      ...restoredBody,
      ambiguous: [amb('周某1', 8), amb('某经贸公司1', 111)],
      unknown: [],
    });
    renderStep();
    const btn = await waitFor(() => screen.getByTestId('agent-md-onclick-restore'));
    btn.click();
    await waitFor(() => expect(screen.getByTestId('agent-md-restore-ambiguous')).toBeTruthy());
    const hint = screen.getByTestId('agent-md-restore-ambiguous').textContent ?? '';
    expect(hint).toContain('2'); // 类数（按 key）
    expect(hint).toContain('119'); // 合计出现处数
    expect(hint).toContain('按不同原文计');
    expect(hint).toContain('宁可不猜');
  });

  it('mask_restored_count>0 → 星号同形态误还原人工核对警示条在场；缺省/0 时不在场', async () => {
    // 冷评审阻断 2：星号 mask 值是通用形态，原生同形打码串会被一并还原——必须披露
    restoreMock.mockResolvedValue({ ...restoredBody, mask_restored_count: 2 });
    renderStep();
    const btn = await waitFor(() => screen.getByTestId('agent-md-onclick-restore'));
    btn.click();
    await waitFor(() => expect(screen.getByTestId('agent-md-restore-mask-warning')).toBeTruthy());
    expect(screen.getByTestId('agent-md-restore-mask-warning').textContent).toContain('2');

    cleanup();
    restoreMock.mockResolvedValue(restoredBody); // 缺省（旧后端）→ 不出警示条
    renderStep();
    const btn2 = await waitFor(() => screen.getByTestId('agent-md-onclick-restore'));
    btn2.click();
    await waitFor(() => expect(screen.getByTestId('agent-md-restore-result')).toBeTruthy());
    expect(screen.queryByTestId('agent-md-restore-mask-warning')).toBeNull();
  });

  it('上传式还原入口保留（去还原 → /restore）', async () => {
    restoreMock.mockResolvedValue(restoredBody);
    renderStep();
    await waitFor(() => expect(screen.getByTestId('agent-md-go-restore')).toBeTruthy());
  });
});
