// Copyright 2026 LexMask Contributors

// Issue#375 §6.1/§6.4：单文件供料页四段 chip（解析/判读/自检/出产物）+ 静默期子状态
// + 失败三段式卡（发生了什么·机读码→人话 / 你可以做什么·整卷重跑+诊断码 /
// 为什么不自动降级——不设 local 切换入口）。
// 引擎分支：skill=全可逆 vs local=仅化名可逆；local 的「自检」段恒不适用，
// 不把没做过标成做完（不许伪造）。
//
// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { StepProcessing } from './step-processing';
import type { AgentMdStatus } from '../api';

afterEach(() => cleanup());

const BASE: AgentMdStatus = {
  task_id: 'tk-1',
  state: 'parsing',
  stage: 'mineru',
  pages_done: 0,
  pages_total: 80,
  message: '',
  warnings_count: 0,
};

// P3a：engine 未定（首帧 null / 首轮轮询前）→ 不渲染 local 默认文案，加载态替代。
describe('StepProcessing 首帧引擎未定（P3a 复验 §1 Minor）', () => {
  it('status=null：无引擎标签、无四段 chip，出加载态行（不闪旧 local 文案）', () => {
    render(
      <StepProcessing
        status={null}
        pollOnce={() => new Promise<AgentMdStatus | null>(() => {})}
        onError={vi.fn()}
        onFail={vi.fn()}
      />,
    );
    expect(screen.queryByTestId('agent-md-engine-label')).toBeNull();
    for (const key of ['parse', 'ledger', 'apply', 'package']) {
      expect(screen.queryByTestId(`agent-md-chip-${key}`)).toBeNull();
    }
    expect(screen.getByTestId('agent-md-engine-loading')).toBeTruthy();
    // 引擎无关的出口提示保留
    expect(screen.getByTestId('agent-md-leave-ok')).toBeTruthy();
  });

  it('engine 未定（缺 engine 键）同样不渲染引擎标签与 chip', () => {
    renderWith({ ...BASE, state: 'parsing', pages_done: 3, pages_total: 8 });
    expect(screen.queryByTestId('agent-md-engine-label')).toBeNull();
    expect(screen.queryByTestId('agent-md-chip-parse')).toBeNull();
    expect(screen.getByTestId('agent-md-engine-loading')).toBeTruthy();
  });
});

function renderWith(status: AgentMdStatus) {
  render(
    <StepProcessing
      status={status}
      pollOnce={() => new Promise<AgentMdStatus | null>(() => {})}
      onError={vi.fn()}
      onFail={vi.fn()}
    />,
  );
}

describe('StepProcessing 四段 chip（Issue#375 §6.1）', () => {
  it('四段 chip 齐备：解析 active 带「已解析 12/34 页」，其余 pending', () => {
    renderWith({ ...BASE, state: 'parsing', pages_done: 12, pages_total: 34, engine: 'local' });
    for (const key of ['parse', 'ledger', 'apply', 'package']) {
      expect(screen.getByTestId(`agent-md-chip-${key}`)).toBeTruthy();
    }
    expect(screen.getByTestId('agent-md-chip-parse').textContent).toContain('解析');
    expect(screen.getByTestId('agent-md-pages-progress').textContent).toContain('12/34');
    expect(screen.getByTestId('agent-md-chip-ledger').textContent).toContain('等待');
  });

  it('判读 active：解析已 done、判读段只给已用时长（无分度不伪造）+ 静默期子状态', () => {
    renderWith({
      ...BASE,
      state: 'ner_running',
      stage: 'ner',
      pages_done: 34,
      pages_total: 34,
      engine: 'local',
    });
    expect(screen.getByTestId('agent-md-chip-parse').textContent).toContain('完成');
    const ledger = screen.getByTestId('agent-md-chip-ledger');
    expect(ledger.textContent).toContain('识别');
    expect(ledger.textContent).toMatch(/已用.*秒/);
    // 静默期子状态：明示「没有中间计数属正常」——不定态条之外的解释性子状态
    expect(screen.getByTestId('agent-md-ledger-silent').textContent).toContain('静默');
    expect(screen.queryByTestId('agent-md-pages-progress')).toBeNull();
  });

  // Issue#375 run5 残留①（复验 §2 FAIL）：skill 线 state=parsing + stage=ledger
  // 必须激活判读段并显示已用时长——不能整段卡在「解析进行中 / 正在读取文档」。
  it('skill 判读中（state=parsing, stage=ledger）：解析 chip=完成，判读 chip=进行中+已用时长', () => {
    renderWith({ ...BASE, state: 'parsing', stage: 'ledger', engine: 'skill' });
    expect(screen.getByTestId('agent-md-chip-parse').textContent).toContain('完成');
    const ledger = screen.getByTestId('agent-md-chip-ledger');
    expect(ledger.textContent).toContain('判读');
    expect(ledger.textContent).toContain('进行中');
    expect(ledger.textContent).toMatch(/已用.*秒/);
    expect(screen.getByTestId('agent-md-ledger-elapsed')).toBeTruthy();
    // 判读激活的主子状态 + 静默期子状态在位；解析的页级子状态退场
    expect(screen.getByTestId('agent-md-ledger-silent').textContent).toContain('静默');
    expect(screen.queryByTestId('agent-md-pages-progress')).toBeNull();
    expect(screen.queryByTestId('agent-md-reading-doc')).toBeNull();
    // 后面的段不许抢跑
    expect(screen.getByTestId('agent-md-chip-apply').textContent).toContain('等待');
    expect(screen.getByTestId('agent-md-chip-package').textContent).toContain('等待');
  });

  it('engine=local：自检段显示「不适用」（该链无此步，不冒充做过），引擎标签=仅化名可逆', () => {
    renderWith({ ...BASE, state: 'ner_running', stage: 'ner', engine: 'local' });
    expect(screen.getByTestId('agent-md-chip-apply').textContent).toContain('不适用');
    expect(screen.getByTestId('agent-md-engine-label').textContent).toContain('仅化名可逆');
  });

  it('engine=skill：自检段 pending（等真实轮次），引擎标签=全可逆', () => {
    renderWith({ ...BASE, state: 'ner_running', stage: 'ner', engine: 'skill' });
    expect(screen.getByTestId('agent-md-chip-apply').textContent).toContain('等待');
    expect(screen.getByTestId('agent-md-engine-label').textContent).toContain('全可逆');
  });

  it('mapping_ready 前的最后轮询帧（completed）：四段终态，local 自检仍不适用', () => {
    renderWith({ ...BASE, state: 'completed', engine: 'local' });
    expect(screen.getByTestId('agent-md-chip-parse').textContent).toContain('完成');
    expect(screen.getByTestId('agent-md-chip-package').textContent).toContain('完成');
    expect(screen.getByTestId('agent-md-chip-apply').textContent).toContain('不适用');
  });

  it('长卷「可以先离开」提示在位（§6.3 P0）', () => {
    renderWith(BASE);
    expect(screen.getByTestId('agent-md-leave-ok').textContent).toContain('任务中心');
  });
});

describe('StepProcessing 失败三段式卡（Issue#375 §4/§6.4）', () => {
  it('三段齐备：发生了什么（机读码→人话）/ 你可以做什么（整卷重跑）/ 为什么不自动降级', () => {
    renderWith({
      ...BASE,
      state: 'failed',
      message: 'parse_no_text: MinerU 未解析出任何正文（v1/v2 两路均 0 字符）',
    });
    expect(screen.getByTestId('agent-md-fail-card')).toBeTruthy();
    expect(screen.getByTestId('agent-md-fail-what').textContent).toContain('解析能力边界');
    expect(screen.getByTestId('agent-md-fail-what').textContent).toContain('诊断码');
    expect(screen.getByTestId('agent-md-fail-what').textContent).toContain('PARSE_NO_TEXT');
    expect(screen.getByTestId('agent-md-fail-action').textContent).toContain('整卷重跑');
    expect(screen.getByTestId('agent-md-fail-why').textContent).toContain('自动降级');
    // 不设 local 切换入口：失败卡没有任何「切换模式」按钮
    expect(screen.queryByTestId('agent-md-fail-switch-local')).toBeNull();
    // 整卷重跑出口保留既有 testid（页面动线不破坏）
    expect(screen.getByTestId('agent-md-reupload')).toBeTruthy();
  });

  it('未知原因码落通用人话，不裸露后端消息以外的自由文本', () => {
    renderWith({ ...BASE, state: 'failed', message: 'WEIRD_NEW_CODE: 内部细节……' });
    expect(screen.getByTestId('agent-md-fail-what').textContent).toContain('出现异常');
    expect(screen.getByTestId('agent-md-fail-what').textContent).toContain('WEIRD_NEW_CODE');
  });
});
