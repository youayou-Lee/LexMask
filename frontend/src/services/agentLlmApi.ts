// Copyright 2026 LexMask Contributors

// Issue#419：供料引擎 LLM API 运行时配置管理面服务层。
// key 是 write-only：任何响应只回 api_key_masked（****尾4）+ has_key，明文不出后端。
import { get, post, put, del } from './api-client';

export type ReasoningEffort = 'default' | 'off';

export interface LlmProfile {
  id: string;
  name: string;
  base_url: string;
  model: string; // 空 = 用 vendored patch 现役值
  max_tokens: number | null; // null = 用现役 65536
  reasoning_effort: ReasoningEffort | null;
  last_test: {
    ok: boolean;
    latency_ms: number;
    model_echo?: string | null;
    error_code?: string | null;
    message?: string;
    tested_at?: string;
  } | null;
  updated_at: string;
  api_key_masked: string;
  has_key: boolean;
}

export interface LlmProfileListResponse {
  profiles: LlmProfile[];
  default_profile_id: string | null;
  updated_at: string;
}

export interface LlmEffectiveResponse {
  source: 'runtime' | 'env';
  profile: LlmProfile | null;
  base_url: string;
  model: string;
  model_source: 'profile' | 'patch_default';
  max_tokens: number;
  max_tokens_source: 'profile' | 'patch_default';
  reasoning_effort: string;
  patch_defaults: { model: string; max_tokens: number };
}

export interface LlmProbeResponse {
  ok: boolean;
  latency_ms: number;
  model_echo?: string | null;
  error_code?: string | null;
  message?: string;
}

export interface LlmProfileInput {
  name: string;
  base_url: string;
  api_key?: string | null; // 缺省/undefined = 保留原值（仅更新语义）；新建必传
  model?: string;
  max_tokens?: number | null;
  reasoning_effort?: ReasoningEffort | null;
}

export interface LlmDeleteResponse {
  ok: boolean;
  fell_back_to_env: boolean;
  message: string;
}

export async function fetchLlmProfiles(): Promise<LlmProfileListResponse> {
  return get<LlmProfileListResponse>('/agent-md-llm');
}

export async function fetchLlmEffective(): Promise<LlmEffectiveResponse> {
  return get<LlmEffectiveResponse>('/agent-md-llm/effective');
}

export async function createLlmProfile(body: LlmProfileInput): Promise<LlmProfile> {
  return post<LlmProfile>('/agent-md-llm/profiles', body);
}

export async function updateLlmProfile(id: string, body: LlmProfileInput): Promise<LlmProfile> {
  return put<LlmProfile>(`/agent-md-llm/profiles/${encodeURIComponent(id)}`, body);
}

export async function deleteLlmProfile(id: string): Promise<LlmDeleteResponse> {
  return del<LlmDeleteResponse>(`/agent-md-llm/profiles/${encodeURIComponent(id)}`);
}

export async function setDefaultLlmProfile(id: string): Promise<{ ok: boolean; message: string }> {
  return put<{ ok: boolean; message: string }>(`/agent-md-llm/profiles/${encodeURIComponent(id)}/default`, {});
}

export async function testLlmDraft(body: {
  base_url: string;
  api_key: string;
  model?: string;
}): Promise<LlmProbeResponse> {
  return post<LlmProbeResponse>('/agent-md-llm/test', body);
}

/** 门⑥ I-2：overrides 可带编辑中的草稿 base_url/model（key 永远用存盘值）。 */
export async function testLlmProfile(
  id: string,
  overrides?: { base_url?: string; model?: string },
): Promise<LlmProbeResponse> {
  return post<LlmProbeResponse>(`/agent-md-llm/profiles/${encodeURIComponent(id)}/test`, overrides ?? {});
}

export async function clearLlmRuntime(): Promise<{ ok: boolean; source: string; message: string }> {
  return del<{ ok: boolean; source: string; message: string }>('/agent-md-llm');
}
