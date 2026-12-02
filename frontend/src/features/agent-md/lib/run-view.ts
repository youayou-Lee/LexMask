// Copyright 2026 LexMask Contributors

/**
 * Issue#375 §6 过程可视化纯函数层（四段式过程模型 / 失败码人话 / 固定摘要 /
 * 时间线行派生）。两条 Issue 红线在这里落地：
 *
 * 1. **不许插值伪造**（§6.1）：判读段无真实分度 → 只给已用时长（elapsedOnly）；
 *    没有真实信号的段不标 done（local 链没有自检步 → `na`，不冒充「做完了」）；
 *    复核包没有真实事件 → 摘要不出现该段。
 * 2. **过程 ≠ 判定 / 零原文**（§6.1 边界）：`timelineRows` 只接受白名单位
 *    （ts/event/stage/pages/entries/replacements/suspects/round/ms/code），
 *    注入字段（quote/note/location/自由文本）活不过派生；机读码客户端再消毒，
 *    消毒后仍命中 PII 探针（身份证/手机号/长数字）→ 整个码不渲染。
 */

export type EngineKind = 'skill' | 'local';
export type RunStageKey = 'parse' | 'ledger' | 'apply' | 'package';
export type ChipState = 'done' | 'active' | 'pending' | 'na';

export interface RunChip {
  key: RunStageKey;
  /** i18n 标签键（引擎分支在 labelKey 里体现） */
  labelKey: string;
  state: ChipState;
  /** 解析段真实页级计数（无信号 = undefined，绝不编造） */
  pagesDone?: number;
  pagesTotal?: number;
  /** 判读段：无真实分度 → 只给已用时长（§6.1 用户面信号原文） */
  elapsedOnly?: boolean;
}

export interface FourStageView {
  engine: EngineKind;
  /** engine 是否真实来自后端返回（P3a：未定=加载态，不渲染 local 默认文案） */
  engineKnown: boolean;
  chips: RunChip[];
  /** 判读段激活（静默期子状态挂在processing页的这个窗口） */
  ledgerActive: boolean;
}

export interface RunStatusInput {
  state?: string;
  stage?: string;
  engine?: unknown;
  pages_done?: number;
  pages_total?: number;
}

const STAGE_LABEL_KEYS: Record<RunStageKey, { skill: string; local: string }> = {
  parse: { skill: 'agentMd.stageParse', local: 'agentMd.stageParse' },
  ledger: { skill: 'agentMd.stageLedger', local: 'agentMd.stageLedgerLocal' },
  apply: { skill: 'agentMd.stageApply', local: 'agentMd.stageApply' },
  package: { skill: 'agentMd.stagePackage', local: 'agentMd.stagePackage' },
};

export function resolveEngine(engine: unknown): EngineKind {
  return engine === 'skill' ? 'skill' : 'local';
}

export function engineLabelKey(engine: EngineKind): string {
  return engine === 'skill' ? 'agentMd.engineSkill' : 'agentMd.engineLocal';
}

/** 引擎分支还原文案（§3/ask-5）：skill=账本即映射全可逆；local=仅化名可逆。 */
export function reversibilityKey(engine: EngineKind): string {
  return engine === 'skill' ? 'agentMd.restoreReversibleSkill' : 'agentMd.restoreReversibleLocal';
}

function intOrNull(v: unknown): number | undefined {
  return typeof v === 'number' && Number.isFinite(v) ? v : undefined;
}

/** skill 线 stage 字面量 → 段状态（run5 残留①：state 恒 parsing，stage 由
 * on_progress 逐步推进 parse→ledger→apply→package——四段必须跟着 stage 走，
 * 不能整段卡在「解析进行中」）。失败（failed）同表冻结在失败段：不前进不回卷。 */
function skillStageStates(stage: string): Record<RunStageKey, ChipState> | null {
  switch (stage) {
    case 'ledger':
      return { parse: 'done', ledger: 'active', apply: 'pending', package: 'pending' };
    case 'apply':
      return { parse: 'done', ledger: 'done', apply: 'active', package: 'pending' };
    case 'package':
      return { parse: 'done', ledger: 'done', apply: 'done', package: 'active' };
    default:
      return null; // parse / mineru / 未知 → 落回解析 active
  }
}

/** 状态机字面量 → 每段状态。终态判据只用后端真实给出的 state/stage，不插值。 */
function stageStates(status: RunStatusInput): Record<RunStageKey, ChipState> {
  const state = String(status.state ?? '');
  if (state === 'mapping_ready' || state === 'completed') {
    return { parse: 'done', ledger: 'done', apply: 'done', package: 'done' };
  }
  if (state === 'ner_running' || String(status.stage ?? '') === 'ner') {
    return { parse: 'done', ledger: 'active', apply: 'pending', package: 'pending' };
  }
  if (state === 'parsing' || state === 'failed') {
    const byStage = skillStageStates(String(status.stage ?? ''));
    if (byStage) return byStage;
    if (state === 'parsing') {
      return { parse: 'active', ledger: 'pending', apply: 'pending', package: 'pending' };
    }
  }
  // failed / 未知：冻结在解析段进行中（失败卡另出），不前进不回卷
  return { parse: 'active', ledger: 'pending', apply: 'pending', package: 'pending' };
}

export function fourStageView(status: RunStatusInput): FourStageView {
  const engine = resolveEngine(status.engine);
  // P3a：只有后端真实返回 skill/local 才算引擎已定；未定=加载态（组件不渲染
  // local 默认文案，避免首轮轮询前闪现旧引擎标签）。
  const engineKnown = status.engine === 'skill' || status.engine === 'local';
  const s = stageStates(status);
  const chips: RunChip[] = [
    {
      key: 'parse',
      labelKey: STAGE_LABEL_KEYS.parse[engine],
      state: s.parse,
      pagesDone: intOrNull(status.pages_done),
      pagesTotal: intOrNull(status.pages_total),
    },
    {
      key: 'ledger',
      labelKey: STAGE_LABEL_KEYS.ledger[engine],
      state: s.ledger,
      elapsedOnly: s.ledger === 'active',
    },
    // local 链没有「自检」步——恒 na，终态也不把没做过标成做完（不许伪造）
    { key: 'apply', labelKey: STAGE_LABEL_KEYS.apply[engine], state: engine === 'local' ? 'na' : s.apply },
    { key: 'package', labelKey: STAGE_LABEL_KEYS.package[engine], state: s.package },
  ];
  return { engine, engineKnown, chips, ledgerActive: s.ledger === 'active' };
}

// ---------------------------------------------------------------------------
// 失败码 → 人话分类（§4 失败三段式卡第一段）
// ---------------------------------------------------------------------------

export type FailureCategory =
  | 'parse_boundary'
  | 'parse_failed'
  | 'apply_rejected'
  | 'ledger_timeout'
  | 'ledger_exit'
  | 'ledger_no_ledger'
  | 'ledger_spawn'
  | 'ledger_unreadable'
  | 'ledger_not_configured'
  | 'generic';

const FAILURE_I18N: Record<FailureCategory, string> = {
  parse_boundary: 'agentMd.failCode.parseBoundary',
  parse_failed: 'agentMd.failCode.parseFailed',
  apply_rejected: 'agentMd.failCode.applyRejected',
  ledger_timeout: 'agentMd.failCode.ledgerTimeout',
  ledger_exit: 'agentMd.failCode.ledgerExit',
  ledger_no_ledger: 'agentMd.failCode.ledgerNoLedger',
  ledger_spawn: 'agentMd.failCode.ledgerSpawn',
  ledger_unreadable: 'agentMd.failCode.ledgerUnreadable',
  ledger_not_configured: 'agentMd.failCode.ledgerNotConfigured',
  generic: 'agentMd.failCode.generic',
};

export function failureCategory(code: string | null | undefined): FailureCategory {
  const c = String(code ?? '').toUpperCase();
  if (c === 'PARSE_EXIT_3' || c === 'PARSE_NO_TEXT') return 'parse_boundary';
  if (c.startsWith('PARSE_EXIT') || c === 'PARSE_FAILED') return 'parse_failed';
  if (c === 'APPLY_LEDGER_REJECTED' || c === 'APPLY_FAILED') return 'apply_rejected';
  if (c === 'AGENT_TIMEOUT') return 'ledger_timeout';
  if (c.startsWith('AGENT_EXIT')) return 'ledger_exit';
  if (c === 'AGENT_NO_LEDGER') return 'ledger_no_ledger';
  if (c === 'AGENT_SPAWN_ERROR') return 'ledger_spawn';
  if (c === 'LEDGER_UNREADABLE') return 'ledger_unreadable';
  if (c === 'AGENT_NOT_CONFIGURED') return 'ledger_not_configured';
  return 'generic';
}

export function failureTitleKey(code: string | null | undefined): string {
  return FAILURE_I18N[failureCategory(code)];
}

// ---------------------------------------------------------------------------
// 固定摘要（§6.5「本卷账本 42 条 · 自检 1 轮 · 复核包已生成」）
// ---------------------------------------------------------------------------

export interface RunSummary {
  pages?: number | null;
  entries?: number | null;
  replacements?: number | null;
  rounds?: number | null;
  review_pack?: boolean;
  failed_code?: string | null;
}

export type SummarySegment = { key: 'ledger' | 'rounds' | 'pack'; n?: number };

/** 缺数据的段不出现（没有「复核包未生成」的占位谎话，也没有 N=0 的假计数）。 */
export function runSummarySegments(s: RunSummary | null | undefined): SummarySegment[] {
  if (!s) return [];
  const out: SummarySegment[] = [];
  if (typeof s.entries === 'number' && s.entries >= 0) out.push({ key: 'ledger', n: s.entries });
  if (typeof s.rounds === 'number' && s.rounds >= 1) out.push({ key: 'rounds', n: s.rounds });
  if (s.review_pack === true) out.push({ key: 'pack' });
  return out;
}

// ---------------------------------------------------------------------------
// 时间线行派生（任务详情 run 时间线；只接受白名单位）
// ---------------------------------------------------------------------------

const KNOWN_EVENTS = new Set([
  'run_started',
  'stage_started',
  'stage_done',
  'stage_failed',
  'run_done',
  'run_failed',
]);
const KNOWN_STAGES = new Set<RunStageKey>(['parse', 'ledger', 'apply', 'package']);
const EVENT_TITLE_KEYS: Record<string, string> = {
  run_started: 'agentMd.runEvt.runStarted',
  stage_started: 'agentMd.runEvt.stageStarted',
  stage_done: 'agentMd.runEvt.stageDone',
  stage_failed: 'agentMd.runEvt.stageFailed',
  run_done: 'agentMd.runEvt.runDone',
  run_failed: 'agentMd.runEvt.runFailed',
};

export interface RunEventRow {
  ts: string;
  event: string;
  stage: RunStageKey | null;
  titleKey: string;
  /** 白名单计数（非法形状直接丢弃该计数字段） */
  pages?: number;
  entries?: number;
  replacements?: number;
  round?: number;
  ms?: number;
  /** 消毒后机读码；消毒后仍命中 PII 探针 → null（不渲染） */
  code?: string | null;
  failed: boolean;
}

// 与后端 events.py PII_PROBE_RES 同族表的客户端副本（判据③零原文，双层独立钉）
const PII_CODE_RES: RegExp[] = [
  /(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)/,
  /(?<!\d)1[3-9]\d{9}(?!\d)/,
  /(?<!\d)\d{13,19}(?!\d)/,
];

function sanitizeCode(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const cleaned = raw.toUpperCase().replace(/[^A-Z0-9_]/g, '_');
  if (!cleaned) return null;
  for (const re of PII_CODE_RES) {
    if (re.test(cleaned)) return null; // 消毒后仍命中 → 整码不渲染
  }
  return cleaned;
}

function intField(v: unknown): number | undefined {
  return typeof v === 'number' && Number.isFinite(v) && Number.isInteger(v) ? v : undefined;
}

/** 事件记录数组 → 时间线行。非对象/未知事件/缺合法 stage（六种事件都声明 stage 必填）
 * 的记录整条跳过——与后端写侧/读侧同一契约的第三层防线。 */
export function timelineRows(events: unknown): RunEventRow[] {
  if (!Array.isArray(events)) return [];
  const rows: RunEventRow[] = [];
  for (const rec of events) {
    if (typeof rec !== 'object' || rec === null) continue;
    const r = rec as Record<string, unknown>;
    const event = typeof r.event === 'string' ? r.event : '';
    if (!KNOWN_EVENTS.has(event)) continue;
    if (typeof r.stage !== 'string' || !KNOWN_STAGES.has(r.stage as RunStageKey)) continue;
    const stage = r.stage as RunStageKey;
    rows.push({
      ts: typeof r.ts === 'string' ? r.ts : '',
      event,
      stage,
      titleKey: EVENT_TITLE_KEYS[event],
      pages: intField(r.pages),
      entries: intField(r.entries),
      replacements: intField(r.replacements),
      round: intField(r.round),
      ms: intField(r.ms),
      code: sanitizeCode(r.code),
      failed: event === 'stage_failed' || event === 'run_failed',
    });
  }
  return rows;
}
