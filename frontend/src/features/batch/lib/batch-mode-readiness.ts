// Copyright 2026 LexMask Contributors

import type { ServicesHealth } from '@/hooks/use-service-health';
import type { BatchWizardMode } from '@/services/batchPipeline';

type BatchModeReadinessReason =
  | 'checking'
  | 'backend'
  | 'text_model'
  | 'vision_model'
  | 'mineru'
  | null;

export type BatchModeReadiness = {
  ready: boolean;
  reason: BatchModeReadinessReason;
};

const usableStatuses = new Set(['online', 'busy', 'degraded']);

function isServiceUsable(status: ServicesHealth['services']['has_ner']['status']): boolean {
  return usableStatuses.has(status);
}

export function getBatchModeReadiness(
  mode: BatchWizardMode,
  health: ServicesHealth | null,
  checking = false,
): BatchModeReadiness {
  if (checking) return { ready: false, reason: 'checking' };
  if (!health) return { ready: false, reason: 'backend' };

  const textReady = isServiceUsable(health.services.has_ner.status);
  const visionReady =
    isServiceUsable(health.services.paddle_ocr.status) ||
    isServiceUsable(health.services.visual_features.status);

  if (mode === 'text') {
    return textReady ? { ready: true, reason: null } : { ready: false, reason: 'text_model' };
  }
  if (mode === 'image') {
    return visionReady ? { ready: true, reason: null } : { ready: false, reason: 'vision_model' };
  }
  // Issue#375 run4（验收 A2）：供料（agent）线 = MinerU 解析 + agent 判读引擎，
  // **不依赖** HaS/OCR/视觉——旧口径回落 smart 分支会把只配 agent 的部署锁死在
  // 「服务不可用」。mineru 缺键（旧后端/手工夹具）按离线处理，不猜在线。
  if (mode === 'agent') {
    const mineruStatus = health.services.mineru?.status;
    return mineruStatus && isServiceUsable(mineruStatus)
      ? { ready: true, reason: null }
      : { ready: false, reason: 'mineru' };
  }
  if (textReady || visionReady) return { ready: true, reason: null };
  return { ready: false, reason: 'text_model' };
}

export function hasAnyBatchModeReady(health: ServicesHealth | null, checking = false): boolean {
  return (
    getBatchModeReadiness('text', health, checking).ready ||
    getBatchModeReadiness('image', health, checking).ready ||
    getBatchModeReadiness('smart', health, checking).ready
  );
}
