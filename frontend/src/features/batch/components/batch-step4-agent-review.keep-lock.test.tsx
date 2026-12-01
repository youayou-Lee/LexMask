// Copyright 2026 LexMask Contributors

// Issue#375 验收条件 A：基准 keep 行「恢复自动」入口锁死判据（渲染接线由 tsc 覆盖）。
import { describe, expect, it } from 'vitest';

import { isBaselineKeep } from './batch-step4-agent-review';
import type { MappingItemDto } from '@/features/agent-md/lib/agent-md-flow';

function item(partial: Partial<MappingItemDto>): MappingItemDto {
  return {
    id: 'E001',
    original_text: '某值',
    entity_type: '身份证',
    replacement: '330102********0000',
    excluded: false,
    ...partial,
  };
}

describe('isBaselineKeep（Issue#375 验收条件 A）', () => {
  it('基准 keep 条目（excluded 且 replacement=null）锁死', () => {
    expect(isBaselineKeep(item({ excluded: true, replacement: '' }))).toBe(true);
  });

  it('mask/pseudonym 条目不锁', () => {
    expect(isBaselineKeep(item({ excluded: false }))).toBe(false);
  });

  it('排除条目（excluded 但有 replacement）不锁——排除可翻回', () => {
    expect(isBaselineKeep(item({ excluded: true, replacement: '张某1' }))).toBe(false);
  });
});