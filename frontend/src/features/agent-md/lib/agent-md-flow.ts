// Copyright 2026 LexMask Contributors

/** /agent-md 页面的流程步骤（Issue#75 喂 Agent 并行模式）。 */
export type FlowStep = 'upload' | 'processing' | 'review' | 'result' | 'case-review';

/** GET /agent-md/{id}/mapping 返回的单条映射项（后端 snake_case 原样）。 */
export interface MappingItemDto {
  id: string;
  original_text: string;
  entity_type: string;
  replacement: string;
  excluded: boolean;
  /** Issue#375 审计三件套（旧草稿缺键给中性缺省）。 */
  action?: string;
  page?: number | null;
  note?: string;
}

/** POST /agent-md/{id}/confirm 的单条决策。 */
export interface Decision {
  id: string;
  action: 'keep' | 'exclude' | 'custom';
  replacement?: string;
}

/** 页面本地维护的逐条编辑（只记用户改过的项）。 */
export type ItemEdits = Record<string, { action: Decision['action']; replacement?: string }>;

/** 后端状态机字面量 → 前端流程步骤：就绪进评审、完成进出稿、其余（含 failed）留在处理中展示失败。 */
export function nextStepFromStatus(state: string): FlowStep {
  switch (state) {
    case 'mapping_ready':
      return 'review';
    case 'completed':
      return 'result';
    default:
      return 'processing';
  }
}

/**
 * Issue#212：映射表为空 = 一个敏感实体都没识别到，出稿等于交付未脱敏原文。
 * 后端默认 409 拒绝，前端必须先让用户勾选知情框（0 实体闸的前端判据）。
 */
export function needsZeroEntityAck(items: MappingItemDto[]): boolean {
  return items.length === 0;
}

/**
 * 只为用户改过的项生成决策：按映射项顺序输出（而非 edits 插入序），
 * 并丢弃映射表里已不存在的陈旧编辑 id（映射刷新后的残留）。
 */
export function buildDecisions(items: MappingItemDto[], edits: ItemEdits): Decision[] {
  return items
    .filter((item) => edits[item.id] !== undefined)
    .map((item) => {
      const edit = edits[item.id];
      return {
        id: item.id,
        action: edit.action,
        ...(edit.replacement !== undefined ? { replacement: edit.replacement } : {}),
      };
    });
}

// ---------------------------------------------------------------------------
// P3b（复验 §5）：还原一对多提示的计数口径。ambiguous 列表按 key 去重
// （restore_service 评审 M2），`ambiguous.length` 是「类数」不是出现处数——
// occurrences 在位时文案同时给出合计出现处数；旧载荷缺 occurrences 不编造合计。
// ---------------------------------------------------------------------------

export interface AmbiguousEntry {
  key: string;
  candidates?: string[];
  occurrences?: number;
}

/** 合计出现处数（occurrences 非法/缺省按 0，不猜）。 */
export function ambiguousTotalOccurrences(ambiguous: AmbiguousEntry[] | null | undefined): number {
  if (!Array.isArray(ambiguous)) return 0;
  return ambiguous.reduce(
    (sum, a) => sum + (typeof a?.occurrences === 'number' && a.occurrences > 0 ? a.occurrences : 0),
    0,
  );
}

/** 文案键：occurrences 在位 → 带合计键；否则基础键（只写「按类计」口径）。 */
export function restoreAmbiguousKey(ambiguous: AmbiguousEntry[] | null | undefined): string {
  return ambiguousTotalOccurrences(ambiguous) > 0
    ? 'agentMd.restoreAmbiguousTotal'
    : 'agentMd.restoreAmbiguous';
}
