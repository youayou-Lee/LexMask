import { describe, expect, it } from 'vitest';
import {
  ambiguousTotalOccurrences,
  buildDecisions,
  needsZeroEntityAck,
  nextStepFromStatus,
  restoreAmbiguousKey,
} from './agent-md-flow';
import type { MappingItemDto } from './agent-md-flow';

describe('nextStepFromStatus', () => {
  it('maps backend states to flow steps', () => {
    expect(nextStepFromStatus('parsing')).toBe('processing');
    expect(nextStepFromStatus('ner_running')).toBe('processing');
    expect(nextStepFromStatus('mapping_ready')).toBe('review');
    expect(nextStepFromStatus('completed')).toBe('result');
    expect(nextStepFromStatus('failed')).toBe('processing');
  });
});

describe('buildDecisions', () => {
  const items: MappingItemDto[] = [
    { id: 'e1', original_text: '张三', entity_type: 'PERSON', replacement: '[人名_1]', excluded: false },
    { id: 'e2', original_text: '李四', entity_type: 'PERSON', replacement: '[人名_2]', excluded: false },
  ];

  it('emits only changed items', () => {
    const decisions = buildDecisions(items, { e1: { action: 'exclude' } });
    expect(decisions).toEqual([{ id: 'e1', action: 'exclude' }]);
  });

  it('custom replacement carries value', () => {
    const decisions = buildDecisions(items, { e2: { action: 'custom', replacement: '[人名_9]' } });
    expect(decisions).toEqual([{ id: 'e2', action: 'custom', replacement: '[人名_9]' }]);
  });

  it('empty edits yield empty decisions', () => {
    expect(buildDecisions(items, {})).toEqual([]);
  });

  it('decisions follow item order regardless of edit insertion order', () => {
    const decisions = buildDecisions(items, {
      e2: { action: 'keep' },
      e1: { action: 'exclude' },
    });
    expect(decisions).toEqual([
      { id: 'e1', action: 'exclude' },
      { id: 'e2', action: 'keep' },
    ]);
  });

  it('drops stale edits whose id is no longer in items', () => {
    const decisions = buildDecisions(items, {
      e1: { action: 'exclude' },
      ghost: { action: 'keep' },
    });
    expect(decisions).toEqual([{ id: 'e1', action: 'exclude' }]);
  });
});


describe('needsZeroEntityAck（Issue#212）', () => {
  it('空映射 ⇒ 需要知情确认', () => {
    expect(needsZeroEntityAck([])).toBe(true);
  });

  it('有任一映射项 ⇒ 不需要', () => {
    expect(
      needsZeroEntityAck([
        { id: 'e1', original_text: '张三', entity_type: 'PERSON', replacement: '[人名_1]', excluded: false },
      ]),
    ).toBe(false);
  });
});

// P3b（复验 §5 P3）：ambiguous「N 处」实为按 key 计数（2 个 key 实际 119 处出现
// 未还原）——计数口径必须写进文案；occurrences 在位时同时给出合计出现次数。
describe('restoreAmbiguous 计数口径（P3b）', () => {
  it('ambiguousTotalOccurrences：occurrences 求和；缺省/非法按 0', () => {
    expect(
      ambiguousTotalOccurrences([{ key: 'a', candidates: [], occurrences: 8 }, { key: 'b', candidates: [], occurrences: 111 }]),
    ).toBe(119);
    expect(ambiguousTotalOccurrences([{ key: 'a', candidates: [] }])).toBe(0); // 旧载荷缺 occurrences
    expect(ambiguousTotalOccurrences([])).toBe(0);
    expect(ambiguousTotalOccurrences(null)).toBe(0);
    expect(ambiguousTotalOccurrences([{ key: 'a', candidates: [], occurrences: 2 }, { key: 'b', candidates: [] }])).toBe(2);
  });

  it('restoreAmbiguousKey：occurrences 在位 → 带合计键；否则回落基础键（旧载荷不编造合计）', () => {
    expect(
      restoreAmbiguousKey([{ key: 'a', candidates: [], occurrences: 8 }]),
    ).toBe('agentMd.restoreAmbiguousTotal');
    expect(restoreAmbiguousKey([{ key: 'a', candidates: [] }])).toBe('agentMd.restoreAmbiguous');
    expect(restoreAmbiguousKey([])).toBe('agentMd.restoreAmbiguous');
  });
});
