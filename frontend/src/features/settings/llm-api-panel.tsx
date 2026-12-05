// Copyright 2026 LexMask Contributors

// Issue#419：供料引擎 LLM API 配置面板（settings-hub 页签，super_admin only——
// API 侧 require_super_admin 兜底，页签仅对超管渲染）。
// key write-only：列表/回显只出现 api_key_masked（****尾4）；编辑留空 = 保留原值。
import { useCallback, useEffect, useState } from 'react';
import { useT } from '@/i18n';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { localizeErrorMessage } from '@/utils/localizeError';
import {
  clearLlmRuntime,
  createLlmProfile,
  deleteLlmProfile,
  fetchLlmEffective,
  fetchLlmProfiles,
  setDefaultLlmProfile,
  testLlmDraft,
  testLlmProfile,
  updateLlmProfile,
  type LlmEffectiveResponse,
  type LlmProbeResponse,
  type LlmProfile,
  type ReasoningEffort,
} from '@/services/agentLlmApi';

interface ProfileFormState {
  id: string | null; // null = 新建
  name: string;
  base_url: string;
  api_key: string; // 编辑时空串 = 保留原值
  model: string;
  max_tokens: string; // 输入框字符串；空 = 用现役值
  reasoning_effort: ReasoningEffort;
}

const EMPTY_FORM: ProfileFormState = {
  id: null,
  name: '',
  base_url: '',
  api_key: '',
  model: '',
  max_tokens: '',
  reasoning_effort: 'default',
};

/** 机读码 → 面板人话（与后端 probe 的 message 双保险：后端 message 优先）。 */
export function probeResultText(t: (k: string) => string, r: LlmProbeResponse): string {
  if (r.ok) {
    return r.model_echo
      ? t('settings.llm.testOkEcho').replace('{model}', r.model_echo)
      : t('settings.llm.testOk');
  }
  switch (r.error_code) {
    case 'KEY_INVALID':
      return t('settings.llm.testErrKey');
    case 'MODEL_NOT_FOUND':
      return t('settings.llm.testErrModel');
    case 'TIMEOUT':
      return t('settings.llm.testErrTimeout');
    case 'NETWORK_ERROR':
      return t('settings.llm.testErrNetwork');
    case 'RATE_LIMITED':
      return t('settings.llm.testErrRate');
    case 'PROVIDER_ERROR':
      return t('settings.llm.testErrProvider');
    default:
      return r.message || t('settings.llm.testErrGeneric');
  }
}

export function LlmApiPanel() {
  const t = useT();
  const [profiles, setProfiles] = useState<LlmProfile[]>([]);
  const [defaultId, setDefaultId] = useState<string | null>(null);
  const [effective, setEffective] = useState<LlmEffectiveResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [testingId, setTestingId] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, LlmProbeResponse>>({});
  const [dialogOpen, setDialogOpen] = useState(false);
  const [form, setForm] = useState<ProfileFormState>(EMPTY_FORM);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [draftTest, setDraftTest] = useState<LlmProbeResponse | null>(null);
  const [draftTesting, setDraftTesting] = useState(false);
  const [confirmState, setConfirmState] = useState<{
    title: string;
    message: string;
    danger?: boolean;
    onConfirm: () => void | Promise<void>;
  } | null>(null);

  const reload = useCallback(async () => {
    try {
      const [list, eff] = await Promise.all([fetchLlmProfiles(), fetchLlmEffective()]);
      setProfiles(list.profiles);
      setDefaultId(list.default_profile_id);
      setEffective(eff);
      setLoadError(null);
    } catch (err) {
      setLoadError(localizeErrorMessage(err, 'settings.llm.loadError'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  const runLocked = async (action: () => Promise<void>) => {
    if (busy) return;
    setBusy(true);
    try {
      await action();
    } finally {
      setBusy(false);
    }
  };

  const openCreate = () => {
    setForm(EMPTY_FORM);
    setFormError(null);
    setDraftTest(null);
    setDialogOpen(true);
  };

  const openEdit = (p: LlmProfile) => {
    setForm({
      id: p.id,
      name: p.name,
      base_url: p.base_url,
      api_key: '', // 留空 = 保留原值
      model: p.model,
      max_tokens: p.max_tokens === null ? '' : String(p.max_tokens),
      reasoning_effort: p.reasoning_effort ?? 'default',
    });
    setFormError(null);
    setDraftTest(null);
    setDialogOpen(true);
  };

  const handleSave = () => {
    const name = form.name.trim();
    const base_url = form.base_url.trim();
    if (!name || !base_url) {
      setFormError(t('settings.llm.formRequired'));
      return;
    }
    if (!base_url.startsWith('http://') && !base_url.startsWith('https://')) {
      setFormError(t('settings.llm.formUrl'));
      return;
    }
    if (form.id === null && !form.api_key.trim()) {
      setFormError(t('settings.llm.formKeyRequired'));
      return;
    }
    const maxTokens = form.max_tokens.trim() === '' ? null : Number.parseInt(form.max_tokens, 10);
    if (maxTokens !== null && (!Number.isFinite(maxTokens) || maxTokens <= 0)) {
      setFormError(t('settings.llm.formMaxTokens'));
      return;
    }
    setSaving(true);
    setFormError(null);
    const body = {
      name,
      base_url,
      api_key: form.api_key.trim() ? form.api_key.trim() : undefined, // undefined = 保留原值
      model: form.model.trim(),
      max_tokens: maxTokens,
      reasoning_effort: form.reasoning_effort,
    };
    const action = form.id === null ? createLlmProfile(body) : updateLlmProfile(form.id, body);
    void action
      .then(() => {
        setDialogOpen(false);
        return reload();
      })
      .catch((err) => setFormError(localizeErrorMessage(err, 'settings.llm.saveError')))
      .finally(() => setSaving(false));
  };

  const handleDraftTest = () => {
    const base_url = form.base_url.trim();
    const api_key = form.api_key.trim();
    if (!base_url || (!api_key && form.id === null)) {
      setDraftTest({ ok: false, latency_ms: 0, error_code: 'BAD_REQUEST', message: t('settings.llm.formRequired') });
      return;
    }
    setDraftTesting(true);
    setDraftTest(null);
    // 门⑥ I-2：编辑态 key 留空 → 测存盘 key + **草稿 base_url/model 覆盖**
    //（否则改完端点先测试会测旧端点，误导保存坏配置）
    const action =
      form.id !== null && !api_key
        ? testLlmProfile(form.id, { base_url, model: form.model.trim() })
        : testLlmDraft({ base_url, api_key, model: form.model.trim() });
    void action
      .then(setDraftTest)
      .catch((err) =>
        setDraftTest({ ok: false, latency_ms: 0, error_code: 'NETWORK_ERROR', message: localizeErrorMessage(err, 'settings.llm.testErrNetwork') }),
      )
      .finally(() => setDraftTesting(false));
  };

  const handleTestProfile = (p: LlmProfile) => {
    setTestingId(p.id);
    void testLlmProfile(p.id)
      .then((r) => {
        setTestResults((prev) => ({ ...prev, [p.id]: r }));
        void reload(); // last_test 已随 profile 持久化
      })
      .catch((err) =>
        setTestResults((prev) => ({
          ...prev,
          [p.id]: { ok: false, latency_ms: 0, error_code: 'NETWORK_ERROR', message: localizeErrorMessage(err, 'settings.llm.testErrNetwork') },
        })),
      )
      .finally(() => setTestingId(null));
  };

  const handleSetDefault = (p: LlmProfile) =>
    runLocked(async () => {
      await setDefaultLlmProfile(p.id);
      await reload();
    });

  const handleDelete = (p: LlmProfile) => {
    const isDefault = defaultId === p.id;
    setConfirmState({
      title: t('common.delete'),
      message: isDefault ? t('settings.llm.confirmDeleteDefault') : t('settings.llm.confirmDelete'),
      danger: true,
      onConfirm: () => runLocked(async () => { await deleteLlmProfile(p.id); await reload(); }),
    });
  };

  const handleClear = () => {
    setConfirmState({
      title: t('settings.llm.clearTitle'),
      message: t('settings.llm.confirmClear'),
      danger: true,
      onConfirm: () => runLocked(async () => { await clearLlmRuntime(); await reload(); }),
    });
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-24">
        <div className="h-7 w-7 animate-spin rounded-full border-2 border-muted border-t-foreground" />
      </div>
    );
  }

  return (
    <div className="page-stack gap-3 overflow-hidden" data-testid="llm-api-panel">
      {loadError && (
        <Alert variant="destructive" data-testid="llm-load-error">
          <AlertDescription className="flex items-center justify-between gap-3">
            <span>{loadError}</span>
            <Button size="sm" variant="outline" className="h-7 shrink-0" data-testid="llm-load-error-retry" onClick={() => void reload()}>
              {t('common.retry')}
            </Button>
          </AlertDescription>
        </Alert>
      )}

      {/* 当前生效值与来源（Issue A：模型名空时显示 patch 现役值及其来源） */}
      {effective && (
        <Card className="border-border/70">
          <CardContent className="flex flex-wrap items-center gap-x-4 gap-y-1 p-3 text-sm" data-testid="llm-effective">
            <span className="font-medium">{t('settings.llm.effectiveTitle')}</span>
            <Badge variant={effective.source === 'runtime' ? 'default' : 'secondary'} data-testid="llm-effective-source">
              {effective.source === 'runtime'
                ? t('settings.llm.sourceRuntime').replace('{name}', effective.profile?.name ?? '')
                : t('settings.llm.sourceEnv')}
            </Badge>
            <span className="text-muted-foreground">
              {t('settings.llm.effectiveModel')}:{' '}
              <code className="text-foreground">{effective.model}</code>
              {' '}
              ({effective.model_source === 'profile' ? t('settings.llm.fromProfile') : t('settings.llm.fromPatchDefault')})
            </span>
            <span className="text-muted-foreground">
              maxTokens: <code className="text-foreground">{effective.max_tokens}</code>
              {' '}
              ({effective.max_tokens_source === 'profile' ? t('settings.llm.fromProfile') : t('settings.llm.fromPatchDefault')})
            </span>
            <span className="text-muted-foreground">reasoningEffort: <code className="text-foreground">{effective.reasoning_effort}</code></span>
          </CardContent>
        </Card>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="max-w-3xl text-sm text-muted-foreground">{t('settings.llm.desc')}</p>
        <div className="flex items-center gap-2">
          <Button size="sm" variant="outline" onClick={handleClear} disabled={busy} data-testid="llm-clear">
            {t('settings.llm.clearTitle')}
          </Button>
          <Button size="sm" onClick={openCreate} data-testid="llm-new-profile">
            {t('settings.llm.newProfile')}
          </Button>
        </div>
      </div>

      {profiles.length === 0 ? (
        <Card className="border-dashed border-border/70">
          <CardContent className="p-8 text-center text-sm text-muted-foreground" data-testid="llm-empty">
            {t('settings.llm.empty')}
          </CardContent>
        </Card>
      ) : (
        <div className="grid gap-3">
          {profiles.map((p) => {
            const isDefault = defaultId === p.id;
            const fresh = testResults[p.id];
            const lastTest = fresh ?? p.last_test;
            return (
              <Card key={p.id} className="border-border/70" data-testid={`llm-profile-${p.id}`}>
                <CardContent className="flex flex-wrap items-start justify-between gap-3 p-4">
                  <div className="min-w-0 space-y-1">
                    <div className="flex items-center gap-2">
                      <span className="font-medium" data-testid={`llm-profile-name-${p.id}`}>{p.name}</span>
                      {isDefault && (
                        <Badge data-testid={`llm-profile-default-badge-${p.id}`}>{t('settings.llm.defaultBadge')}</Badge>
                      )}
                    </div>
                    <div className="truncate text-xs text-muted-foreground">{p.base_url}</div>
                    <div className="text-xs text-muted-foreground">
                      {t('settings.llm.fieldModel')}: {p.model || t('settings.llm.usePatchDefault')} · maxTokens: {p.max_tokens ?? t('settings.llm.usePatchDefault')} · effort: {p.reasoning_effort ?? 'default'} · key: <code data-testid={`llm-profile-key-${p.id}`}>{p.api_key_masked || '—'}</code>
                    </div>
                    {lastTest && (
                      <div
                        className={`text-xs ${lastTest.ok ? 'text-emerald-600' : 'text-destructive'}`}
                        data-testid={`llm-profile-lasttest-${p.id}`}
                      >
                        {lastTest.ok
                          ? `${t('settings.llm.testOkShort')} · ${lastTest.latency_ms}ms${lastTest.model_echo ? ` · ${lastTest.model_echo}` : ''}`
                          : `${t('settings.llm.testFailShort')}: ${probeResultText(t, lastTest)}`}
                      </div>
                    )}
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy || testingId === p.id || !p.has_key}
                      onClick={() => handleTestProfile(p)}
                      data-testid={`llm-profile-test-${p.id}`}
                    >
                      {testingId === p.id ? t('settings.llm.testing') : t('settings.llm.testBtn')}
                    </Button>
                    {!isDefault && (
                      <Button size="sm" variant="outline" disabled={busy} onClick={() => void handleSetDefault(p)} data-testid={`llm-profile-setdefault-${p.id}`}>
                        {t('settings.llm.setDefault')}
                      </Button>
                    )}
                    <Button size="sm" variant="outline" disabled={busy} onClick={() => openEdit(p)} data-testid={`llm-profile-edit-${p.id}`}>
                      {t('common.edit')}
                    </Button>
                    <Button size="sm" variant="outline" disabled={busy} onClick={() => handleDelete(p)} data-testid={`llm-profile-delete-${p.id}`}>
                      {t('common.delete')}
                    </Button>
                  </div>
                </CardContent>
              </Card>
            );
          })}
        </div>
      )}

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>{form.id === null ? t('settings.llm.newProfile') : t('settings.llm.editProfile')}</DialogTitle>
            <DialogDescription>{t('settings.llm.dialogDesc')}</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1">
              <Label htmlFor="llm-p-name">{t('settings.llm.fieldName')}</Label>
              <Input
                id="llm-p-name"
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                data-testid="llm-form-name"
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="llm-p-url">{t('settings.llm.fieldBaseUrl')}</Label>
              <Input
                id="llm-p-url"
                value={form.base_url}
                placeholder="https://llm.example.com/anthropic/tokenplan"
                onChange={(e) => setForm((f) => ({ ...f, base_url: e.target.value }))}
                data-testid="llm-form-url"
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="llm-p-key">{t('settings.llm.fieldApiKey')}</Label>
              <Input
                id="llm-p-key"
                type="password"
                value={form.api_key}
                placeholder={form.id === null ? '' : t('settings.llm.keyKeepPlaceholder')}
                onChange={(e) => setForm((f) => ({ ...f, api_key: e.target.value }))}
                autoComplete="new-password"
                data-testid="llm-form-key"
              />
              <p className="text-xs text-muted-foreground">{t('settings.llm.keyHint')}</p>
            </div>
            <div className="space-y-1">
              <Label htmlFor="llm-p-model">{t('settings.llm.fieldModel')}</Label>
              <Input
                id="llm-p-model"
                value={form.model}
                placeholder={t('settings.llm.modelPlaceholder')}
                onChange={(e) => setForm((f) => ({ ...f, model: e.target.value }))}
                data-testid="llm-form-model"
              />
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1">
                <Label htmlFor="llm-p-maxtokens">maxTokens</Label>
                <Input
                  id="llm-p-maxtokens"
                  type="number"
                  min={1}
                  value={form.max_tokens}
                  placeholder="65536"
                  onChange={(e) => setForm((f) => ({ ...f, max_tokens: e.target.value }))}
                  data-testid="llm-form-maxtokens"
                />
              </div>
              <div className="space-y-1">
                <Label>{t('settings.llm.fieldEffort')}</Label>
                <Select
                  value={form.reasoning_effort}
                  onValueChange={(v) => setForm((f) => ({ ...f, reasoning_effort: v as ReasoningEffort }))}
                >
                  <SelectTrigger data-testid="llm-form-effort">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="default">{t('settings.llm.effortDefault')}</SelectItem>
                    <SelectItem value="off">off</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
            {formError && (
              <Alert variant="destructive" data-testid="llm-form-error">
                <AlertDescription>{formError}</AlertDescription>
              </Alert>
            )}
            {draftTest && (
              <Alert variant={draftTest.ok ? 'default' : 'destructive'} data-testid="llm-draft-test-result">
                <AlertDescription>
                  {probeResultText(t, draftTest)}
                  {draftTest.ok ? ` · ${draftTest.latency_ms}ms` : ''}
                </AlertDescription>
              </Alert>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" disabled={draftTesting} onClick={() => void handleDraftTest()} data-testid="llm-draft-test">
              {draftTesting ? t('settings.llm.testing') : t('settings.llm.testBtn')}
            </Button>
            <Button disabled={saving} onClick={handleSave} data-testid="llm-form-save">
              {saving ? t('settings.saving') : t('settings.save')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {confirmState && (
        <ConfirmDialog
          open
          title={confirmState.title}
          message={confirmState.message}
          danger={confirmState.danger}
          onConfirm={() =>
            void runLocked(async () => {
              setConfirmState(null);
              await confirmState.onConfirm();
            })
          }
          onCancel={() => setConfirmState(null)}
        />
      )}
    </div>
  );
}
