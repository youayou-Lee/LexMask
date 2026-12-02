// Copyright 2026 LexMask Contributors

// Issue#375 run4 验收 A2：就绪闸解耦——供料（agent）模式只依赖 MinerU，
// 不再被 HaS/OCR/视觉离线锁死提交按钮；smart/text/image 分支口径不变。
import { describe, expect, it } from 'vitest';

import type { ServiceInfo, ServicesHealth } from '@/hooks/use-service-health';
import { normalizeHealthPayload } from '@/hooks/use-service-health';

import { getBatchModeReadiness } from './batch-mode-readiness';

const online: ServiceInfo = { name: 'x', status: 'online' };
const offline: ServiceInfo = { name: 'x', status: 'offline' };

function health(overrides: {
  mineru?: ServiceInfo;
  hasNer?: ServiceInfo;
  ocr?: ServiceInfo;
  visual?: ServiceInfo;
}): ServicesHealth {
  return {
    all_online: false,
    services: {
      paddle_ocr: overrides.ocr ?? offline,
      has_ner: overrides.hasNer ?? offline,
      visual_features: overrides.visual ?? offline,
      mineru: overrides.mineru ?? offline,
    },
  };
}

describe('getBatchModeReadiness agent 分支（Issue#375 只查 MinerU）', () => {
  it('MinerU 在线、HaS/OCR/视觉全离线 → 就绪（P0-1 修复面：供料提交不再被锁死）', () => {
    const r = getBatchModeReadiness('agent', health({ mineru: online }));
    expect(r.ready).toBe(true);
    expect(r.reason).toBeNull();
  });

  it('MinerU 离线、HaS/OCR/视觉全离线 → 不就绪，reason=mineru', () => {
    const r = getBatchModeReadiness('agent', health({}));
    expect(r.ready).toBe(false);
    expect(r.reason).toBe('mineru');
  });

  it('MinerU 离线但 HaS 在线 → 仍不就绪（agent 与 text 服务解耦，不许互借）', () => {
    const r = getBatchModeReadiness('agent', health({ mineru: offline, hasNer: online }));
    expect(r.ready).toBe(false);
    expect(r.reason).toBe('mineru');
  });

  it('MinerU 离线但视觉在线 → 仍不就绪', () => {
    const r = getBatchModeReadiness('agent', health({ mineru: offline, visual: online }));
    expect(r.ready).toBe(false);
  });

  it('MinerU busy/degraded 视为可用（与既有 usable 判据同口径）', () => {
    expect(getBatchModeReadiness('agent', health({ mineru: { name: 'm', status: 'busy' } })).ready).toBe(true);
    expect(getBatchModeReadiness('agent', health({ mineru: { name: 'm', status: 'degraded' } })).ready).toBe(true);
  });

  it('checking / 无 health 维持既有语义', () => {
    expect(getBatchModeReadiness('agent', health({}), true)).toEqual({ ready: false, reason: 'checking' });
    expect(getBatchModeReadiness('agent', null)).toEqual({ ready: false, reason: 'backend' });
  });
});

describe('smart / text / image 分支口径不变（回归钉）', () => {
  it('smart：text 或 vision 任一在线即就绪；全离线不就绪（reason=text_model）', () => {
    expect(getBatchModeReadiness('smart', health({})).ready).toBe(false);
    expect(getBatchModeReadiness('smart', health({})).reason).toBe('text_model');
    expect(getBatchModeReadiness('smart', health({ hasNer: online })).ready).toBe(true);
    expect(getBatchModeReadiness('smart', health({ visual: online })).ready).toBe(true);
    // MinerU 在线不替 smart 解锁（agent 专属判据不外溢）
    expect(getBatchModeReadiness('smart', health({ mineru: online })).ready).toBe(false);
  });

  it('text / image：各查各的模型服务，MinerU 不参与', () => {
    expect(getBatchModeReadiness('text', health({ hasNer: online })).ready).toBe(true);
    expect(getBatchModeReadiness('text', health({ mineru: online })).ready).toBe(false);
    expect(getBatchModeReadiness('image', health({ ocr: online })).ready).toBe(true);
    expect(getBatchModeReadiness('image', health({ mineru: online })).ready).toBe(false);
  });
});

describe('normalizeHealthPayload 透出 mineru（后端 /health/services 自 #217 已带该键）', () => {
  it('payload 带 mineru → 原样归一', () => {
    const h = normalizeHealthPayload({
      services: {
        paddle_ocr: { name: 'ocr', status: 'offline' },
        has_ner: { name: 'ner', status: 'offline' },
        visual_features: { name: 'vl', status: 'offline' },
        mineru: { name: 'MinerU sidecar', status: 'online' },
      },
    });
    expect(h.services.mineru?.status).toBe('online');
    // all_online 语义不变：仍只由三模型服务决定（mineru 不翻全局横幅）
    expect(h.all_online).toBe(false);
  });

  it('payload 缺 mineru（旧后端）→ 显式 offline 兜底（agent 闸据此拦截，不猜在线）', () => {
    const h = normalizeHealthPayload({
      services: {
        paddle_ocr: { name: 'ocr', status: 'online' },
        has_ner: { name: 'ner', status: 'online' },
        visual_features: { name: 'vl', status: 'online' },
      },
    });
    expect(h.services.mineru?.status).toBe('offline');
    expect(h.all_online).toBe(true);
  });
});
