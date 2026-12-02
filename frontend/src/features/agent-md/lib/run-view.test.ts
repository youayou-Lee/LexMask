// Copyright 2026 LexMask Contributors

// Issue#375 子任务 5：过程可视化纯函数层（四段 chip / 失败码人话 / 固定摘要 /
// 时间线行派生）。判据钉在「不许插值伪造」与「零原文」两条 Issue 红线上：
// 判读段无真实分度只给已用时长；时间线行只允许白名单位，注入字段（quote/note/
// location/自由文本/夹带 PII 的机读码）必须活不过派生函数。

import { describe, expect, it } from 'vitest';

import {
  failureCategory,
  fourStageView,
  reversibilityKey,
  runSummarySegments,
  timelineRows,
} from './run-view';

describe('resolveEngine / 引擎分支', () => {
  it('skill → skill；local/缺省/垃圾值 → local（不猜）', () => {
    expect(fourStageView({ engine: 'skill' }).engine).toBe('skill');
    expect(fourStageView({ engine: 'local' }).engine).toBe('local');
    expect(fourStageView({}).engine).toBe('local');
    expect(fourStageView({ engine: 'bogus' }).engine).toBe('local');
  });

  it('还原文案按引擎分支：skill=全可逆 vs local=仅化名可逆', () => {
    expect(reversibilityKey('skill')).toBe('agentMd.restoreReversibleSkill');
    expect(reversibilityKey('local')).toBe('agentMd.restoreReversibleLocal');
  });

  // P3a（复验 §1 Minor 首帧闪烁）：engine 只有真实来自后端返回才算「已定」；
  // 未定（null/垃圾值）时组件不渲染 local 默认文案。
  it('engineKnown：skill/local 真实返回=true；缺省/垃圾值=false（加载态）', () => {
    expect(fourStageView({ engine: 'skill' }).engineKnown).toBe(true);
    expect(fourStageView({ engine: 'local' }).engineKnown).toBe(true);
    expect(fourStageView({}).engineKnown).toBe(false);
    expect(fourStageView({ engine: 'bogus' }).engineKnown).toBe(false);
  });
});

describe('fourStageView 四段式过程模型（§6.1）', () => {
  it('parsing：解析 active（真实页级计数透传），判读及以后 pending', () => {
    const v = fourStageView({ state: 'parsing', pages_done: 12, pages_total: 34 });
    const parse = v.chips.find((c) => c.key === 'parse')!;
    expect(parse.state).toBe('active');
    expect(parse.pagesDone).toBe(12);
    expect(parse.pagesTotal).toBe(34);
    expect(v.chips.find((c) => c.key === 'ledger')!.state).toBe('pending');
  });

  it('parsing 无页数：解析 active 但不给任何编造计数', () => {
    const v = fourStageView({ state: 'parsing' });
    const parse = v.chips.find((c) => c.key === 'parse')!;
    expect(parse.state).toBe('active');
    expect(parse.pagesDone).toBeUndefined();
    expect(parse.pagesTotal).toBeUndefined();
  });

  it('ner_running：解析 done，判读 active（elapsedOnly，无分度不伪造）', () => {
    const v = fourStageView({ state: 'ner_running', stage: 'ner', pages_done: 34, pages_total: 34 });
    expect(v.chips.find((c) => c.key === 'parse')!.state).toBe('done');
    const ledger = v.chips.find((c) => c.key === 'ledger')!;
    expect(ledger.state).toBe('active');
    expect(ledger.elapsedOnly).toBe(true);
    expect(v.ledgerActive).toBe(true);
    expect(v.chips.find((c) => c.key === 'package')!.state).toBe('pending');
  });

  // Issue#375 run5 残留①：skill 线 state 恒 parsing、stage 由 on_progress 逐步推进
  // （parse→ledger→apply→package）——四段必须按 stage 激活，不能整段卡在「解析进行中」。
  it('parsing+stage=ledger（skill 判读中）：解析 done，判读 active 且 elapsedOnly', () => {
    const v = fourStageView({ state: 'parsing', stage: 'ledger', engine: 'skill' });
    expect(v.chips.find((c) => c.key === 'parse')!.state).toBe('done');
    const ledger = v.chips.find((c) => c.key === 'ledger')!;
    expect(ledger.state).toBe('active');
    expect(ledger.elapsedOnly).toBe(true);
    expect(v.ledgerActive).toBe(true);
    expect(v.chips.find((c) => c.key === 'apply')!.state).toBe('pending');
    expect(v.chips.find((c) => c.key === 'package')!.state).toBe('pending');
  });

  it('parsing+stage=apply（skill 自检中）：解析/判读 done，自检 active', () => {
    const v = fourStageView({ state: 'parsing', stage: 'apply', engine: 'skill' });
    expect(v.chips.find((c) => c.key === 'parse')!.state).toBe('done');
    expect(v.chips.find((c) => c.key === 'ledger')!.state).toBe('done');
    expect(v.chips.find((c) => c.key === 'apply')!.state).toBe('active');
    expect(v.ledgerActive).toBe(false);
    expect(v.chips.find((c) => c.key === 'package')!.state).toBe('pending');
  });

  it('parsing+stage=package（skill 出产物中）：前三段 done，出产物 active', () => {
    const v = fourStageView({ state: 'parsing', stage: 'package', engine: 'skill' });
    expect(v.chips.find((c) => c.key === 'parse')!.state).toBe('done');
    expect(v.chips.find((c) => c.key === 'ledger')!.state).toBe('done');
    expect(v.chips.find((c) => c.key === 'apply')!.state).toBe('done');
    expect(v.chips.find((c) => c.key === 'package')!.state).toBe('active');
    expect(v.ledgerActive).toBe(false);
  });

  it('parsing+stage=parse / 未知 stage（mineru）：解析 active（local 线语义不变）', () => {
    for (const stage of ['parse', 'mineru', '']) {
      const v = fourStageView({ state: 'parsing', stage });
      expect(v.chips.find((c) => c.key === 'parse')!.state).toBe('active');
      expect(v.ledgerActive).toBe(false);
    }
  });

  it('failed：冻结在失败段（skill 线 stage=ledger 失败 → 判读 active，不回卷解析）', () => {
    const v = fourStageView({ state: 'failed', stage: 'ledger', engine: 'skill' });
    expect(v.chips.find((c) => c.key === 'parse')!.state).toBe('done');
    expect(v.chips.find((c) => c.key === 'ledger')!.state).toBe('active');
  });

  it('apply 段：skill=pending（等真实轮次事件），local=na（该链无自检步，不冒充）', () => {
    const skill = fourStageView({ state: 'ner_running', engine: 'skill' });
    expect(skill.chips.find((c) => c.key === 'apply')!.state).toBe('pending');
    const local = fourStageView({ state: 'ner_running', engine: 'local' });
    expect(local.chips.find((c) => c.key === 'apply')!.state).toBe('na');
  });

  it('mapping_ready/completed：四段全终态（local 的 apply 恒 na，不把没做过说成做完）', () => {
    const done = fourStageView({ state: 'completed', engine: 'skill' });
    expect(done.chips.every((c) => c.state === 'done')).toBe(true);
    const localDone = fourStageView({ state: 'mapping_ready', engine: 'local' });
    expect(localDone.chips.find((c) => c.key === 'apply')!.state).toBe('na');
    expect(localDone.chips.find((c) => c.key === 'package')!.state).toBe('done');
  });

  it('failed：终态之前的状态冻结展示，不前进不回卷', () => {
    const v = fourStageView({ state: 'failed', stage: 'ner', pages_done: 3, pages_total: 10 });
    expect(v.chips.find((c) => c.key === 'parse')!.state).toBe('done');
    expect(v.chips.find((c) => c.key === 'ledger')!.state).toBe('active');
  });
});

describe('failureCategory 机读码 → 人话分类（§4 失败三段式）', () => {
  it('解析能力边界（exit 3）单列', () => {
    expect(failureCategory('PARSE_EXIT_3')).toBe('parse_boundary');
    expect(failureCategory('parse_no_text')).toBe('parse_boundary');
  });
  it('其余解析失败 / 自检不过 / 超时 / 进程退出各归各类', () => {
    expect(failureCategory('PARSE_EXIT_2')).toBe('parse_failed');
    expect(failureCategory('PARSE_FAILED')).toBe('parse_failed');
    expect(failureCategory('APPLY_LEDGER_REJECTED')).toBe('apply_rejected');
    expect(failureCategory('AGENT_TIMEOUT')).toBe('ledger_timeout');
    expect(failureCategory('AGENT_EXIT_9')).toBe('ledger_exit');
    expect(failureCategory('AGENT_NO_LEDGER')).toBe('ledger_no_ledger');
    expect(failureCategory('AGENT_SPAWN_ERROR')).toBe('ledger_spawn');
    expect(failureCategory('LEDGER_UNREADABLE')).toBe('ledger_unreadable');
    expect(failureCategory('AGENT_NOT_CONFIGURED')).toBe('ledger_not_configured');
    expect(failureCategory('AGENT_RUNTIME_ERROR')).toBe('generic');
    expect(failureCategory(undefined)).toBe('generic');
    expect(failureCategory('SOMETHING_NEW')).toBe('generic');
  });
});

describe('runSummarySegments 固定摘要（账本 N 条 · 自检 N 轮 · 复核包已生成）', () => {
  it('全量摘要', () => {
    expect(runSummarySegments({ entries: 42, rounds: 2, review_pack: true })).toEqual([
      { key: 'ledger', n: 42 },
      { key: 'rounds', n: 2 },
      { key: 'pack' },
    ]);
  });
  it('缺数据不给占位（review_pack=false 不许说「已生成」）', () => {
    expect(runSummarySegments({ entries: 42, rounds: null, review_pack: false })).toEqual([
      { key: 'ledger', n: 42 },
    ]);
    expect(runSummarySegments(null)).toEqual([]);
  });
});

describe('timelineRows 时间线行派生（白名单位 + 零原文）', () => {
  it('只取白名单字段；注入 quote/note/location/自由文本活不过派生', () => {
    const rows = timelineRows([
      {
        ts: '2026-12-01T00:00:01.000+00:00', event: 'stage_done', stage: 'apply',
        entries: 42, replacements: 97, round: 2, ms: 1234,
        quote: '330102198804125512', note: '手机号 13800138000', location: 'P1',
      },
    ]);
    expect(rows).toHaveLength(1);
    const dumped = JSON.stringify(rows);
    expect(dumped).not.toContain('330102198804125512');
    expect(dumped).not.toContain('13800138000');
    expect(dumped).not.toContain('P1');
  });

  it('机读码客户端再消毒：只留 [A-Z0-9_]；消毒后仍命中 PII 探针 → 整个码不渲染', () => {
    const rows = timelineRows([
      { ts: 't', event: 'run_failed', stage: 'ledger', code: 'AGENT_EXIT_9' },
      { ts: 't', event: 'run_failed', stage: 'ledger', code: 'BAD 小写 13800138000' },
    ]);
    expect(rows[0].code).toBe('AGENT_EXIT_9');
    expect(rows[1].code == null || rows[1].code === '').toBe(true);
    expect(JSON.stringify(rows)).not.toContain('13800138000');
  });

  it('非白名单事件 / 缺合法 stage / 垃圾行整条跳过；计数非法不透传', () => {
    const rows = timelineRows([
      'junk-string',
      null,
      { ts: 't', event: 'free_text_dump', text: '1112223334445' },
      { ts: 't', event: 'stage_done', stage: 'nope', entries: 3 },
      { ts: 't', event: 'stage_done', stage: 'parse', pages: '34' },
      { ts: 't', event: 'stage_done', stage: 'parse', pages: 34 },
    ]);
    expect(rows).toHaveLength(2);
    expect(rows[0].pages).toBeUndefined(); // '34' 字符串页数不透传
    expect(rows[1].pages).toBe(34);
  });

  it('合法全谱：六种事件都出行并带分类标题', () => {
    const events = ['run_started', 'stage_started', 'stage_done', 'stage_failed', 'run_done', 'run_failed']
      .map((event, i) => ({ ts: `t${i}`, event, stage: 'parse', pages: 1 }));
    const rows = timelineRows(events);
    expect(rows).toHaveLength(6);
    expect(rows.every((r) => r.titleKey.startsWith('agentMd.runEvt.'))).toBe(true);
    expect(rows.filter((r) => r.failed)).toHaveLength(2); // stage_failed + run_failed
  });
});
