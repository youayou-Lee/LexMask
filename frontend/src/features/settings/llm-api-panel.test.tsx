// Copyright 2026 LexMask Contributors

// @vitest-environment jsdom

// Issue#419：供料引擎 LLM API 配置面板——渲染/掩码/测试三态/设默认/删除回落/
// 表单校验；settings-hub 页签 super_admin 门控（普通用户不见 + URL 直带 ?tab=llm
// 回落 types）。
import { afterEach, describe, expect, it, vi, beforeEach } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { SettingsHub } from './settings-hub';
import { LlmApiPanel, probeResultText } from './llm-api-panel';
import { useI18n } from '@/i18n';

const apiMock = vi.hoisted(() => ({
  fetchLlmProfiles: vi.fn(),
  fetchLlmEffective: vi.fn(),
  createLlmProfile: vi.fn(),
  updateLlmProfile: vi.fn(),
  deleteLlmProfile: vi.fn(),
  setDefaultLlmProfile: vi.fn(),
  testLlmDraft: vi.fn(),
  testLlmProfile: vi.fn(),
  clearLlmRuntime: vi.fn(),
}));

vi.mock('@/services/agentLlmApi', () => apiMock);

// auth-context 是 React Context（非 zustand）——mock useAuth 供 hub 门控读取
const authStub = { value: { status: null as { is_super_admin?: boolean } | null } };
vi.mock('@/features/auth/auth-context', () => ({
  useAuth: () => authStub.value,
}));

const PROFILE_A = {
  id: 'pa',
  name: '千帆主档',
  base_url: 'https://llm.example.com/anthropic',
  model: '',
  max_tokens: null,
  reasoning_effort: null,
  last_test: null,
  updated_at: '2026-12-05T00:00:00+00:00',
  api_key_masked: '****1234',
  has_key: true,
};
const PROFILE_B = {
  ...PROFILE_A,
  id: 'pb',
  name: '备用档',
  api_key_masked: '****zzzz',
  has_key: false,
};

function listResponse(profiles = [PROFILE_A, PROFILE_B], defaultId: string | null = null) {
  return { profiles, default_profile_id: defaultId, updated_at: '2026-12-05T00:00:00+00:00' };
}

function effectiveResponse(source: 'runtime' | 'env' = 'env') {
  return {
    source,
    profile: source === 'runtime' ? PROFILE_A : null,
    base_url: 'https://llm.example.com/anthropic',
    model: 'deepseek-v4.1-flash',
    model_source: 'patch_default' as const,
    max_tokens: 65536,
    max_tokens_source: 'patch_default' as const,
    reasoning_effort: 'default',
    patch_defaults: { model: 'deepseek-v4.1-flash', max_tokens: 65536 },
  };
}

function okProbe() {
  return { ok: true, latency_ms: 123, model_echo: 'deepseek-v4.1-flash', error_code: null, message: '连通正常' };
}

function renderPanel() {
  return render(
    <MemoryRouter>
      <LlmApiPanel />
    </MemoryRouter>,
  );
}

function renderHub(isSuperAdmin: boolean, initialEntry = '/settings') {
  authStub.value = { status: { is_super_admin: isSuperAdmin } };
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <SettingsHub />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  useI18n.setState({ locale: 'zh' });
  apiMock.fetchLlmProfiles.mockResolvedValue(listResponse());
  apiMock.fetchLlmEffective.mockResolvedValue(effectiveResponse());
  apiMock.createLlmProfile.mockResolvedValue(PROFILE_A);
  apiMock.updateLlmProfile.mockResolvedValue(PROFILE_A);
  apiMock.deleteLlmProfile.mockResolvedValue({ ok: true, fell_back_to_env: false, message: '已删除' });
  apiMock.setDefaultLlmProfile.mockResolvedValue({ ok: true, message: '已设为默认' });
  apiMock.testLlmProfile.mockResolvedValue(okProbe());
  apiMock.testLlmDraft.mockResolvedValue(okProbe());
  apiMock.clearLlmRuntime.mockResolvedValue({ ok: true, source: 'env', message: '已清除' });
});

afterEach(() => {
  cleanup();
  Object.values(apiMock).forEach((m) => m.mockReset());
});

describe('Issue#419：LLM API 面板', () => {
  it('渲染列表：掩码 key、默认徽标、生效来源横幅（env 态）', async () => {
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-api-panel')).toBeTruthy());
    expect(screen.getByTestId('llm-profile-key-pa').textContent).toBe('****1234');
    expect(screen.queryByTestId('llm-profile-default-badge-pa')).toBeNull();
    expect(screen.getByTestId('llm-effective-source').textContent).toContain('部署环境变量');
    // 生效值与来源显示（①.5 分歧④）：模型名空 = 显示现役值与来源
    expect(screen.getByTestId('llm-effective').textContent).toContain('deepseek-v4.1-flash');
    expect(screen.getByTestId('llm-effective').textContent).toContain('引擎现役值');
  });

  it('runtime 态生效横幅显示配置档名与「来自配置档」', async () => {
    apiMock.fetchLlmEffective.mockResolvedValue({
      ...effectiveResponse('runtime'),
      model: 'my-model-x',
      model_source: 'profile',
      max_tokens: 8192,
      max_tokens_source: 'profile',
    });
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-effective-source').textContent).toContain('千帆主档'));
    expect(screen.getByTestId('llm-effective').textContent).toContain('my-model-x');
    expect(screen.getByTestId('llm-effective').textContent).toContain('来自配置档');
  });

  it('设默认：点按钮 → PUT default → 重新加载且徽标出现', async () => {
    apiMock.fetchLlmProfiles.mockResolvedValueOnce(listResponse()).mockResolvedValueOnce(
      listResponse([PROFILE_A, PROFILE_B], 'pb'),
    );
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-profile-setdefault-pb')).toBeTruthy());
    fireEvent.click(screen.getByTestId('llm-profile-setdefault-pb'));
    await waitFor(() => expect(apiMock.setDefaultLlmProfile).toHaveBeenCalledWith('pb'));
    await waitFor(() => {
      expect(screen.queryByTestId('llm-profile-setdefault-pb')).toBeNull();
      expect(screen.getByTestId('llm-profile-default-badge-pb')).toBeTruthy();
    });
  });

  it('测试连通：成功态显示延迟+模型回声；失败态按机读码映射人话', async () => {
    apiMock.testLlmProfile.mockResolvedValueOnce(okProbe());
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-profile-test-pa')).toBeTruthy());
    fireEvent.click(screen.getByTestId('llm-profile-test-pa'));
    await waitFor(() => expect(apiMock.testLlmProfile).toHaveBeenCalledWith('pa'));
    await waitFor(() => {
      expect(screen.getByTestId('llm-profile-lasttest-pa').textContent).toContain('123ms');
      expect(screen.getByTestId('llm-profile-lasttest-pa').textContent).toContain('deepseek-v4.1-flash');
    });

    apiMock.testLlmProfile.mockResolvedValueOnce({
      ok: false, latency_ms: 45, model_echo: null, error_code: 'KEY_INVALID', message: 'key 无效',
    });
    fireEvent.click(screen.getByTestId('llm-profile-test-pa'));
    await waitFor(() => {
      expect(screen.getByTestId('llm-profile-lasttest-pa').textContent).toContain('key 无效或无权限');
    });
  });

  it('删除默认配置档：确认文案含回落环境变量语义（fail-closed 不静默）', async () => {
    apiMock.fetchLlmProfiles.mockResolvedValue(listResponse([PROFILE_A], 'pa'));
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-profile-delete-pa')).toBeTruthy());
    fireEvent.click(screen.getByTestId('llm-profile-delete-pa'));
    await waitFor(() => expect(screen.getByText('该配置档正在默认生效。删除后供料引擎将回落到部署环境变量里的连接信息，确定删除？')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: '确认' }));
    await waitFor(() => expect(apiMock.deleteLlmProfile).toHaveBeenCalledWith('pa'));
  });

  it('新建表单校验：缺名称/端点禁存提示；非 http(s) 端点提示', async () => {
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-new-profile')).toBeTruthy());
    fireEvent.click(screen.getByTestId('llm-new-profile'));
    fireEvent.click(screen.getByTestId('llm-form-save'));
    await waitFor(() => expect(screen.getByTestId('llm-form-error').textContent).toContain('必填'));
    fireEvent.change(screen.getByTestId('llm-form-name'), { target: { value: '档A' } });
    fireEvent.change(screen.getByTestId('llm-form-url'), { target: { value: 'ftp://x' } });
    fireEvent.click(screen.getByTestId('llm-form-save'));
    await waitFor(() => expect(screen.getByTestId('llm-form-error').textContent).toContain('http(s)'));
    // 新建缺 key
    fireEvent.change(screen.getByTestId('llm-form-url'), { target: { value: 'https://x.example.com' } });
    fireEvent.click(screen.getByTestId('llm-form-save'));
    await waitFor(() => expect(screen.getByTestId('llm-form-error').textContent).toContain('API Key'));
    expect(apiMock.createLlmProfile).not.toHaveBeenCalled();
  });

  it('草稿测试：编辑态 key 留空走存盘 profile 测试（key 不回传前端）', async () => {
    apiMock.fetchLlmProfiles.mockResolvedValue(listResponse([PROFILE_A], null));
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-profile-edit-pa')).toBeTruthy());
    fireEvent.click(screen.getByTestId('llm-profile-edit-pa'));
    await waitFor(() => expect(screen.getByTestId('llm-draft-test')).toBeTruthy());
    fireEvent.click(screen.getByTestId('llm-draft-test'));
    await waitFor(() =>
      expect(apiMock.testLlmProfile).toHaveBeenCalledWith('pa', {
        base_url: 'https://llm.example.com/anthropic',
        model: '',
      }),
    ); // 门⑥ I-2：草稿 base_url/model 随测
    expect(apiMock.testLlmDraft).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByTestId('llm-draft-test-result').textContent).toContain('连通正常'));
  });

  it('恢复环境变量配置：确认后 DELETE 清空', async () => {
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-clear')).toBeTruthy());
    fireEvent.click(screen.getByTestId('llm-clear'));
    await waitFor(() => expect(screen.getByText('将删除全部配置档并回落到部署环境变量里的连接信息，确定？')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: '确认' }));
    await waitFor(() => expect(apiMock.clearLlmRuntime).toHaveBeenCalled());
  });

  it('机读码→人话映射全表（probeResultText 纯函数）', () => {
    const t = (k: string) => k;
    const cases: Array<[string, string]> = [
      ['KEY_INVALID', 'settings.llm.testErrKey'],
      ['MODEL_NOT_FOUND', 'settings.llm.testErrModel'],
      ['TIMEOUT', 'settings.llm.testErrTimeout'],
      ['NETWORK_ERROR', 'settings.llm.testErrNetwork'],
      ['RATE_LIMITED', 'settings.llm.testErrRate'],
      ['PROVIDER_ERROR', 'settings.llm.testErrProvider'],
    ];
    for (const [code, key] of cases) {
      expect(probeResultText(t, { ok: false, latency_ms: 0, error_code: code })).toBe(key);
    }
    expect(probeResultText(t, { ok: true, latency_ms: 1 })).toBe('settings.llm.testOk');
    expect(probeResultText(t, { ok: true, latency_ms: 1, model_echo: 'm1' })).toBe('settings.llm.testOkEcho');
  });

  it('加载失败：Alert + 重试重发', async () => {
    apiMock.fetchLlmProfiles.mockRejectedValueOnce(new Error('boom'));
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('llm-load-error')).toBeTruthy());
    fireEvent.click(screen.getByTestId('llm-load-error-retry'));
    await waitFor(() => expect(screen.queryByTestId('llm-load-error')).toBeNull());
  });
});

describe('Issue#419：settings-hub 页签门控', () => {
  it('super_admin：可见「供料 LLM」页签并可进入', async () => {
    renderHub(true);
    await waitFor(() => expect(screen.getByTestId('settings-tab-llm')).toBeTruthy());
    // Radix Tabs.Trigger 在 onMouseDown（button=0）激活（advanced-hub.test 同款手法）
    fireEvent.mouseDown(screen.getByTestId('settings-tab-llm'), { button: 0 });
    await waitFor(() => expect(screen.getByTestId('llm-api-panel')).toBeTruthy());
  });

  it('普通用户：无页签；URL 直带 ?tab=llm 回落 types（路由级守卫，①.5 E4）', async () => {
    renderHub(false, '/settings?tab=llm');
    expect(screen.queryByTestId('settings-tab-llm')).toBeNull();
    // 直带 URL 也看不到受限面板
    await waitFor(() => expect(screen.queryByTestId('llm-api-panel')).toBeNull());
    expect(screen.getByTestId('settings-tab-types')).toBeTruthy();
  });
});
