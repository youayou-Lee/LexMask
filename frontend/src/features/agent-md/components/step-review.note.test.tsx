// Copyright 2026 LexMask Contributors

// Issue#375 run5 残留②（复验 §3 FAIL）：单文件供料审阅表的映射项 note（判定理由，
// 如「图证…/档案 keep…」）必须以一行小字可见——数据后端早就有（MappingItemDto.note），
// batch 线（batch-step4-agent-review）已渲染，本线同口径接线。
// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { StepReview } from './step-review';
import type { MappingItemDto } from '../lib/agent-md-flow';

afterEach(() => cleanup());

const ITEMS: MappingItemDto[] = [
  {
    id: 'e1',
    original_text: '市市场监督管理局',
    entity_type: 'ORG',
    replacement: '市市场监督管理局',
    excluded: true,
    note: '公开机构名，规范 2.3 档案 keep',
  },
  {
    id: 'e2',
    original_text: '张某某',
    entity_type: 'PERSON',
    replacement: '张某1',
    excluded: false,
    // 无 note（local 链旧草稿/纯 NER 项）——不渲染小字节点
  },
];

describe('StepReview 映射表 note 小字（Issue#375 run5 残留②）', () => {
  it('有 note 的行在原文下方渲染一行小字，理由全文进 title（折叠不丢内容）', () => {
    render(<StepReview items={ITEMS} onConfirm={vi.fn().mockResolvedValue(undefined)} />);

    const note = screen.getByTestId('agent-md-note-e1');
    expect(note.textContent).toContain('公开机构名');
    expect(note.textContent).toContain('keep');
    expect(note.getAttribute('title')).toBe('公开机构名，规范 2.3 档案 keep');
  });

  it('无 note 的行不渲染小字节点（不出空占位）', () => {
    render(<StepReview items={ITEMS} onConfirm={vi.fn().mockResolvedValue(undefined)} />);
    expect(screen.queryByTestId('agent-md-note-e2')).toBeNull();
  });

  it('note 不影响既有四列结构与行编辑（替换值/保留勾选照常在位）', () => {
    render(<StepReview items={ITEMS} onConfirm={vi.fn().mockResolvedValue(undefined)} />);
    expect(screen.getByTestId('agent-md-row-0')).toBeTruthy();
    expect(screen.getByTestId('agent-md-row-1')).toBeTruthy();
    // excluded 行替换值输入框禁用（既有锁定语义不回归）
    const locked = screen.getByTestId('agent-md-replacement-0') as HTMLInputElement;
    expect(locked.disabled).toBe(true);
    const editable = screen.getByTestId('agent-md-replacement-1') as HTMLInputElement;
    expect(editable.disabled).toBe(false);
  });
});
