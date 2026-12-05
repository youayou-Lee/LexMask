"""Issue#419 供料引擎 LLM API 运行时配置（管理面）。

三层：
  * A 存储层（``app/core/agent_llm_runtime.py``）——多 profile 持久化/解析/
    掩码/patch 渲染；无文件 = env 现状（零迁移）；
  * B API 契约（``app/api/agent_md_llm.py`` + ``app/services/agent_llm_probe.py``）——
    super_admin 门、write-only key、连通测试机读码、审计无 key；
  * C 调度器逐 run 注入（``scheduler._apply_llm_profile``）——env 覆盖 +
    patch 换路 + run 目录证据；无配置时逐字节兼容（验收 #5）。

全部合成值、无网络、无真实案卷、无固定 /tmp 路径（一律 tmp_path）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.agent_llm_runtime import (
    PATCH_BASENAME,
    PATCH_DEFAULT_MAX_TOKENS,
    PATCH_DEFAULT_MODEL,
    RUNTIME_PATCH_NAME,
    AgentLlmConfig,
    AgentLlmProfile,
    load_llm_runtime,
    mask_key,
    render_patch,
    resolve_active_profile,
    resolve_effective,
    save_llm_runtime,
)

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    from app.core.config import settings

    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr(settings, "DATA_DIR", str(d))
    return d


def _profile(**kw) -> AgentLlmProfile:
    base = dict(
        id="p1",
        name="千帆测试档",
        base_url="https://llm.example.com/anthropic/tokenplan",
        api_key="sk-test-abcd1234",
    )
    base.update(kw)
    return AgentLlmProfile(**base)


# ---------------------------------------------------------------------------
# A 存储层
# ---------------------------------------------------------------------------


class TestStorage:
    def test_roundtrip_keeps_plaintext_on_disk(self, data_dir):
        cfg = AgentLlmConfig(profiles=[_profile()], default_profile_id="p1", updated_at="2026-12-05T00:00:00+00:00")
        save_llm_runtime(cfg)
        loaded = load_llm_runtime()
        assert loaded is not None
        assert loaded.profiles[0].api_key == "sk-test-abcd1234"  # 服务端明文在盘
        assert loaded.default_profile_id == "p1"

    def test_no_file_means_env_status_quo(self, data_dir):
        assert load_llm_runtime() is None
        assert resolve_active_profile() is None

    def test_bad_json_falls_back_to_none(self, data_dir, caplog):
        (data_dir / "agent_md_llm.json").write_text("{not json", encoding="utf-8")
        assert load_llm_runtime() is None

    def test_mask_key(self):
        assert mask_key("sk-test-abcd1234") == "****1234"
        assert mask_key("ab") == "**"
        assert mask_key("") == ""

    def test_active_profile_missing_default_warns_and_returns_none(self, data_dir, caplog):
        save_llm_runtime(AgentLlmConfig(profiles=[_profile()], default_profile_id="ghost"))
        assert resolve_active_profile() is None  # 不猜：默认指向不存在的 profile = 无活跃

    def test_active_profile_resolves_default(self, data_dir):
        save_llm_runtime(AgentLlmConfig(profiles=[_profile(), _profile(id="p2", name="备用")], default_profile_id="p2"))
        p = resolve_active_profile()
        assert p is not None and p.id == "p2"

    def test_render_patch_none_when_no_overrides(self):
        assert render_patch(_profile()) is None

    def test_render_patch_with_overrides(self):
        text = render_patch(_profile(model="my-model-x", max_tokens=8192, reasoning_effort="off"))
        assert text is not None
        assert "my-model-x" in text
        assert "maxTokens: 8192" in text
        assert 'reasoningEffort: "off"' in text
        # Issue#401 契约不回退：catalog 必须声明视觉输入能力，否则看图全失效
        assert "inputModalities" in text
        assert "api_key" not in text and "sk-test" not in text  # patch 永无 key

    def test_render_patch_max_tokens_only_keeps_default_model(self):
        text = render_patch(_profile(max_tokens=4096))
        assert PATCH_DEFAULT_MODEL in text
        assert "maxTokens: 4096" in text

    def test_render_patch_merge_matrix_partial_overrides(self):
        """A7（①.5）：部分覆盖时未指定字段保 vendored 现役值，不置空——
        「模板+运行时替换」实现错成整文件替换时这里必须红。"""
        only_model = render_patch(_profile(model="my-model-x"))
        assert only_model is not None
        assert f"maxTokens: {PATCH_DEFAULT_MAX_TOKENS}" in only_model  # maxTokens 保现役
        assert "my-model-x" in only_model
        only_effort = render_patch(_profile(reasoning_effort="off"))
        assert only_effort is not None
        assert PATCH_DEFAULT_MODEL in only_effort
        assert f"maxTokens: {PATCH_DEFAULT_MAX_TOKENS}" in only_effort
        assert 'reasoningEffort: "off"' in only_effort

    def test_model_whitespace_only_means_patch_default(self, client):
        """分歧②（①.5）：Issue E「模型名非空」与 Issue A「空=现役值」矛盾已按
        A 口径拍板（模型名可选）——纯空白串 trim 后 = 用现役值，不 422。"""
        created = _create_profile(client, model="   ")
        assert created["model"] == ""
        assert resolve_effective()["model_source"] == "patch_default"

    def test_effective_summary_has_no_key(self, data_dir):
        from app.core.agent_llm_runtime import effective_summary

        save_llm_runtime(AgentLlmConfig(profiles=[_profile()], default_profile_id="p1"))
        p = resolve_active_profile()
        s = effective_summary(p, patch=True)
        assert s["profile_id"] == "p1"
        assert "api_key" not in json.dumps(s)
        assert s["patch"] == RUNTIME_PATCH_NAME

    def test_resolve_effective_env_source(self, data_dir, monkeypatch):
        monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
        snap = resolve_effective()
        assert snap["source"] == "env"
        assert snap["profile"] is None
        assert snap["model"] == PATCH_DEFAULT_MODEL
        assert snap["max_tokens"] == PATCH_DEFAULT_MAX_TOKENS

    def test_resolve_effective_runtime_source(self, data_dir):
        save_llm_runtime(AgentLlmConfig(profiles=[_profile(model="my-model-x", max_tokens=8192)], default_profile_id="p1"))
        snap = resolve_effective()
        assert snap["source"] == "runtime"
        assert snap["model"] == "my-model-x" and snap["model_source"] == "profile"
        assert snap["max_tokens"] == 8192
        assert snap["profile"]["api_key_masked"] == "****1234"
        assert "api_key" not in snap["profile"]  # 外发形状剥掉明文字段名
        assert "sk-test" not in json.dumps(snap["profile"])

    def test_config_file_has_no_readable_world_perms(self, data_dir):
        import os

        save_llm_runtime(AgentLlmConfig(profiles=[_profile()], default_profile_id="p1"))
        mode = os.stat(data_dir / "agent_md_llm.json").st_mode & 0o777
        assert mode == 0o600, "key 明文落盘文件必须 0600（与 auth.json 同级敏感面）"

    def test_concurrent_saves_leave_valid_json(self, data_dir):
        """B12（①.5）：并发写必须原子——读者永远看到完整 JSON（tmp+replace）。"""
        import threading

        errors: list[str] = []

        def _writer(i: int) -> None:
            try:
                for _ in range(10):
                    save_llm_runtime(AgentLlmConfig(profiles=[_profile(id=f"p{i}")], default_profile_id=f"p{i}"))
                    cfg = load_llm_runtime()
                    assert cfg is not None, "读到半截文件（非原子写）"
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors[:3]
        assert load_llm_runtime().default_profile_id in {f"p{i}" for i in range(4)}


# ---------------------------------------------------------------------------
# B API 契约
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(data_dir, monkeypatch):
    from app.core import auth
    from app.main import app

    monkeypatch.setattr(auth, "_AUTH_FILE", str(data_dir.parent / "auth.json"))
    auth.create_user("root419", "Passw0rd!", role="super_admin")
    auth.create_user("plain419", "Passw0rd!", role="user")
    return TestClient(app)


def _hdr(client, who: str) -> dict[str, str]:
    from app.core import auth

    return {"Authorization": f"Bearer {auth.create_token(who)}"}


def _create_profile(client, **kw) -> dict:
    body = dict(
        name="档A", base_url="https://llm.example.com/anthropic", api_key="sk-test-abcd1234",
    )
    body.update(kw)
    resp = client.post("/api/v1/agent-md-llm/profiles", json=body, headers=_hdr(client, "root419"))
    assert resp.status_code == 201, resp.text
    return resp.json()


def _assert_no_key_text(obj, key="sk-test-abcd1234"):
    assert key not in json.dumps(obj), "key 明文泄漏进 API 响应"


class TestApiContract:
    def _create(self, client, **kw) -> dict:
        return _create_profile(client, **kw)

    def test_non_super_admin_denied(self, client):
        for method, path in [
            ("get", "/api/v1/agent-md-llm"),
            ("post", "/api/v1/agent-md-llm/profiles"),
            ("put", "/api/v1/agent-md-llm/profiles/x"),
            ("delete", "/api/v1/agent-md-llm/profiles/x"),
            ("put", "/api/v1/agent-md-llm/profiles/x/default"),
            ("post", "/api/v1/agent-md-llm/test"),
            ("delete", "/api/v1/agent-md-llm"),
            ("get", "/api/v1/agent-md-llm/effective"),
        ]:
            resp = client.request(method, path, json={}, headers=_hdr(client, "plain419"))
            assert resp.status_code == 403, f"{method} {path}: {resp.status_code}"
        resp = client.get("/api/v1/agent-md-llm")
        assert resp.status_code == 401

    def test_create_masks_key_and_stores_plaintext(self, client, data_dir):
        created = self._create(client)
        _assert_no_key_text(created)
        assert created["api_key_masked"] == "****1234"
        assert created["has_key"] is True
        on_disk = (data_dir / "agent_md_llm.json").read_text(encoding="utf-8")
        assert "sk-test-abcd1234" in on_disk  # 服务端明文在盘（掩码是 API 外发形状，盘上是原模型）

    def test_update_without_api_key_keeps_old(self, client, data_dir):
        created = self._create(client)
        pid = created["id"]
        resp = client.put(
            f"/api/v1/agent-md-llm/profiles/{pid}",
            json={"name": "档A2", "base_url": "https://llm.example.com/anthropic", "model": "m2"},
            headers=_hdr(client, "root419"),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "档A2"
        assert resp.json()["api_key_masked"] == "****1234"
        disk = load_llm_runtime()
        assert disk.profiles[0].api_key == "sk-test-abcd1234"

    def test_update_with_new_key_replaces(self, client):
        created = self._create(client)
        pid = created["id"]
        resp = client.put(
            f"/api/v1/agent-md-llm/profiles/{pid}",
            json={"name": "档A", "base_url": "https://llm.example.com/anthropic", "api_key": "sk-new-9999zzzz"},  # public-tree-scan: ignore-line(credential_literal) 合成值
            headers=_hdr(client, "root419"),
        )
        assert resp.status_code == 200
        assert resp.json()["api_key_masked"] == "****zzzz"
        assert load_llm_runtime().profiles[0].api_key == "sk-new-9999zzzz"

    def test_validation_422(self, client):
        root = _hdr(client, "root419")
        bad_bodies = [
            {"name": "", "base_url": "https://x.example.com", "api_key": "k"},
            {"name": "x", "base_url": "ftp://x.example.com", "api_key": "k"},
            {"name": "x", "base_url": "not-a-url", "api_key": "k"},
            {"name": "x", "base_url": "https://x.example.com"},  # create 缺 key
            {"name": "x", "base_url": "https://x.example.com", "api_key": "  "},
            {"name": "x", "base_url": "https://x.example.com", "api_key": "k", "max_tokens": 0},
            {"name": "x", "base_url": "https://x.example.com", "api_key": "k", "max_tokens": -5},
            {"name": "x", "base_url": "https://x.example.com", "api_key": "k", "reasoning_effort": "high"},
        ]
        for body in bad_bodies:
            resp = client.post("/api/v1/agent-md-llm/profiles", json=body, headers=root)
            assert resp.status_code == 422, f"{body} -> {resp.status_code}"

    def test_set_default_requires_complete_profile(self, client):
        # 先直写一个无 key profile（create API 要求 key，造不出半套配置）
        save_llm_runtime(AgentLlmConfig(profiles=[_profile(id="nokey", api_key="", name="无key档")]))
        resp = client.put("/api/v1/agent-md-llm/profiles/nokey/default", headers=_hdr(client, "root419"))
        assert resp.status_code == 422
        # 再走 API 建完整 profile（追加进同一文件）并设默认
        created = self._create(client)
        pid = created["id"]
        resp = client.put(f"/api/v1/agent-md-llm/profiles/{pid}/default", headers=_hdr(client, "root419"))
        assert resp.status_code == 200
        assert load_llm_runtime().default_profile_id == pid
        listing = client.get("/api/v1/agent-md-llm", headers=_hdr(client, "root419")).json()
        assert listing["default_profile_id"] == pid

    def test_delete_default_profile_falls_back_to_env(self, client):
        created = self._create(client)
        pid = created["id"]
        client.put(f"/api/v1/agent-md-llm/profiles/{pid}/default", headers=_hdr(client, "root419"))
        resp = client.delete(f"/api/v1/agent-md-llm/profiles/{pid}", headers=_hdr(client, "root419"))
        assert resp.status_code == 200
        body = resp.json()
        assert body["fell_back_to_env"] is True
        assert "环境变量" in body["message"]
        cfg = load_llm_runtime()
        assert cfg.profiles == [] and cfg.default_profile_id is None
        assert resolve_effective()["source"] == "env"

    def test_clear_all_returns_to_env(self, client, data_dir):
        self._create(client)
        assert (data_dir / "agent_md_llm.json").exists()
        resp = client.delete("/api/v1/agent-md-llm", headers=_hdr(client, "root419"))
        assert resp.status_code == 200
        assert not (data_dir / "agent_md_llm.json").exists()
        assert resp.json()["source"] == "env"

    def test_get_list_never_leaks_key_field(self, client):
        self._create(client)
        body = client.get("/api/v1/agent-md-llm", headers=_hdr(client, "root419")).json()
        _assert_no_key_text(body)
        for p in body["profiles"]:
            assert "api_key" not in p
            assert p["api_key_masked"].startswith("****")

    def test_effective_endpoint(self, client):
        self._create(client, model="m-x", max_tokens=8192)
        pid = client.get("/api/v1/agent-md-llm", headers=_hdr(client, "root419")).json()["profiles"][0]["id"]
        client.put(f"/api/v1/agent-md-llm/profiles/{pid}/default", headers=_hdr(client, "root419"))
        eff = client.get("/api/v1/agent-md-llm/effective", headers=_hdr(client, "root419")).json()
        assert eff["source"] == "runtime"
        assert eff["model"] == "m-x" and eff["max_tokens"] == 8192
        _assert_no_key_text(eff)

    def test_audit_has_no_key(self, client, monkeypatch):
        """审计打桩为内存记录器（audit handler 在 import 时绑定真实 DATA_DIR，
        沿用 test_admin_api.audit_events 手法）。"""
        import app.api.agent_md_llm as llm_api

        recorded: list[dict] = []

        def _record(action, resource_type, resource_id="", user="anonymous", detail=None):
            recorded.append({"action": action, "resource_type": resource_type,
                             "resource_id": resource_id, "user": user, "detail": detail or {}})

        monkeypatch.setattr(llm_api, "audit_log", _record)
        self._create(client)
        pid = client.get("/api/v1/agent-md-llm", headers=_hdr(client, "root419")).json()["profiles"][0]["id"]
        client.put(f"/api/v1/agent-md-llm/profiles/{pid}/default", headers=_hdr(client, "root419"))
        client.delete(f"/api/v1/agent-md-llm/profiles/{pid}", headers=_hdr(client, "root419"))
        client.delete("/api/v1/agent-md-llm", headers=_hdr(client, "root419"))
        actions = [(e["action"], e["resource_type"]) for e in recorded]
        assert ("create", "agent_md_llm") in actions
        assert ("set_default", "agent_md_llm") in actions
        assert ("delete", "agent_md_llm") in actions
        assert ("clear", "agent_md_llm") in actions
        assert all(e["user"] == "root419" for e in recorded), "审计必须带操作者"
        assert "sk-test-abcd1234" not in json.dumps(recorded), "审计永无 key 明文（字段名不算，值算）"


# ---------------------------------------------------------------------------
# B7 连通测试（monkeypatch httpx，无网络）
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"model": "echo-model"}

    def json(self):
        return self._payload

    @property
    def text(self):
        return json.dumps(self._payload)


class _FakeAsyncClient:
    captured: dict = {}
    response: _FakeResponse | None = None
    exc: Exception | None = None

    def __init__(self, **kw):
        _FakeAsyncClient.captured["kw"] = kw

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        _FakeAsyncClient.captured.update(url=url, headers=headers, json=json)
        if _FakeAsyncClient.exc is not None:
            raise _FakeAsyncClient.exc
        return _FakeAsyncClient.response


@pytest.fixture()
def probe_env(monkeypatch):
    import app.services.agent_llm_probe as probe

    _FakeAsyncClient.captured = {}
    _FakeAsyncClient.response = _FakeResponse()
    _FakeAsyncClient.exc = None
    monkeypatch.setattr(probe, "httpx", type("M", (), (lambda base: {
        "AsyncClient": _FakeAsyncClient,
        "HTTPError": base,
        "TimeoutException": type("TimeoutException", (base,), {}),
        "ConnectError": type("ConnectError", (base,), {}),
    })(type("HTTPError", (Exception,), {}))))
    return _FakeAsyncClient


class TestProbe:
    async def _run(self, **kw):
        from app.services.agent_llm_probe import probe_anthropic

        body = dict(
            base_url="https://llm.example.com/anthropic/",
            api_key="sk-test-abcd1234",
            model="m-1",
        )
        body.update(kw)
        return await probe_anthropic(**body)

    @pytest.mark.asyncio
    async def test_ok_has_model_echo_and_latency(self, probe_env):
        result = await self._run()
        assert result.ok is True
        assert result.model_echo == "echo-model"
        assert result.latency_ms >= 0
        assert result.error_code is None

    @pytest.mark.asyncio
    async def test_request_shape_anthropic_one_token(self, probe_env):
        await self._run()
        cap = probe_env.captured
        assert cap["url"] == "https://llm.example.com/anthropic/v1/messages"  # 尾斜杠归一
        assert cap["json"]["max_tokens"] == 1
        assert cap["json"]["model"] == "m-1"
        assert cap["headers"]["x-api-key"] == "sk-test-abcd1234"
        assert "anthropic-version" in cap["headers"]

    @pytest.mark.asyncio
    async def test_error_code_mapping(self, probe_env):
        from app.services.agent_llm_probe import probe_anthropic

        for status, code in [(401, "KEY_INVALID"), (404, "MODEL_NOT_FOUND"), (400, "BAD_REQUEST"), (429, "RATE_LIMITED"), (502, "PROVIDER_ERROR")]:
            probe_env.response = _FakeResponse(status_code=status, payload={"error": {"message": "boom"}})
            result = await probe_anthropic(base_url="https://x.com", api_key="k", model="m")
            assert result.ok is False
            assert result.error_code == code, f"{status} -> {result.error_code}"
            assert result.message

    @pytest.mark.asyncio
    async def test_403_body_disambiguates_model_vs_key(self, probe_env):
        """①.5 分歧⑨处置（D5 实证 2026-12-05）：qianfan 对不支持模型回 403（非 404），
        须按响应体分流——否则错模型名被误报「key 无效」。"""
        from app.services.agent_llm_probe import probe_anthropic

        class _TextResponse:
            def __init__(self, status_code, text):
                self.status_code = status_code
                self.text = text

            def json(self):
                return {}


        probe_env.response = _TextResponse(403, '{"error": {"code": "token_plan_person_model_not_supported", "message": "The current model does not support Token Plan Person"}}')
        result = await probe_anthropic(base_url="https://x.com", api_key="k", model="bad-model")
        assert result.error_code == "MODEL_NOT_FOUND", result

        probe_env.response = _TextResponse(403, '{"error": {"code": "invalid_iam_token"}}')
        result = await probe_anthropic(base_url="https://x.com", api_key="k", model="m")
        assert result.error_code == "KEY_INVALID", result

    @pytest.mark.asyncio
    async def test_error_body_string_form_no_500(self, probe_env):
        """门⑥ M-2：供应商 error 字段可能是字符串（非 dict）——判型防 AttributeError。"""
        from app.services.agent_llm_probe import probe_anthropic

        probe_env.response = _FakeResponse(status_code=400, payload={"error": "plain string error"})
        result = await probe_anthropic(base_url="https://x.com", api_key="k", model="m")
        assert result.ok is False and result.error_code == "BAD_REQUEST"
        assert "plain string error" in (result.message or "")

    @pytest.mark.asyncio
    async def test_timeout_and_network(self, probe_env):
        import app.services.agent_llm_probe as probe
        from app.services.agent_llm_probe import probe_anthropic

        probe_env.exc = probe.httpx.TimeoutException("timeout")
        result = await probe_anthropic(base_url="https://x.com", api_key="k", model="m")
        assert result.error_code == "TIMEOUT"
        probe_env.exc = probe.httpx.ConnectError("refused")
        result = await probe_anthropic(base_url="https://x.com", api_key="k", model="m")
        assert result.error_code == "NETWORK_ERROR"

    @pytest.mark.asyncio
    async def test_probe_never_logs_key(self, probe_env, caplog):
        """B10（①.5）：连通测试全程日志无 key 明文（Issue D 红线直测）。"""
        import logging

        import app.services.agent_llm_probe as probe
        from app.services.agent_llm_probe import probe_anthropic

        with caplog.at_level(logging.DEBUG, logger="app.services.agent_llm_probe"):
            probe_env.response = _FakeResponse(status_code=401, payload={"error": {"message": "bad key"}})
            await probe_anthropic(base_url="https://x.com", api_key="sk-secret-9999", model="m")  # public-tree-scan: ignore-line(credential_literal) 合成值
            probe_env.exc = probe.httpx.ConnectError("refused https://x.com")
            await probe_anthropic(base_url="https://x.com", api_key="sk-secret-9999", model="m")  # public-tree-scan: ignore-line(credential_literal) 合成值
        assert "sk-secret-9999" not in caplog.text, "key 明文落进了日志"

    @pytest.mark.asyncio
    async def test_profile_test_accepts_draft_overrides(self, client, probe_env):
        """门⑥ I-2：档级测试带草稿 base_url/model——key 用存盘值，端点用草稿值。"""
        created = _create_profile(client)
        pid = created["id"]
        resp = client.post(
            f"/api/v1/agent-md-llm/profiles/{pid}/test",
            json={"base_url": "https://draft.example.com/anthropic", "model": "draft-model"},
            headers=_hdr(client, "root419"),
        )
        assert resp.status_code == 200, resp.text
        cap = probe_env.captured
        assert cap["url"] == "https://draft.example.com/anthropic/v1/messages"  # 草稿端点
        assert cap["json"]["model"] == "draft-model"  # 草稿模型
        assert cap["headers"]["x-api-key"] == "sk-test-abcd1234"  # key 存盘值

    @pytest.mark.asyncio
    async def test_profile_level_test_uses_stored_key(self, client, probe_env):
        created = _create_profile(client)
        pid = created["id"]
        resp = client.post(f"/api/v1/agent-md-llm/profiles/{pid}/test", headers=_hdr(client, "root419"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        # 服务端取存盘 key 发请求——前端从不回传
        assert probe_env.captured["headers"]["x-api-key"] == "sk-test-abcd1234"
        # 最近测试结果落 profile（无 key）
        p = client.get("/api/v1/agent-md-llm", headers=_hdr(client, "root419")).json()["profiles"][0]
        assert p["last_test"]["ok"] is True
        assert "api_key" not in json.dumps(p["last_test"])


# ---------------------------------------------------------------------------
# C 调度器逐 run 注入
# ---------------------------------------------------------------------------

FAKE_ENV_AGENT = '''
import json, os, sys
from pathlib import Path
run_dir = Path(os.environ["AGENT_RUN_DIR"])
(run_dir / "probe.json").write_text(json.dumps({
    "key": os.environ.get("DEEPSEEK_API_KEY", ""),
    "base_url": os.environ.get("DEEPSEEK_BASE_URL", ""),
    "argv": sys.argv[1:],
}), encoding="utf-8")
Path(os.environ["AGENT_LEDGER_PATH"]).write_text(json.dumps({"entries": []}), encoding="utf-8")
print("fake agent done")
'''


def _write_env_probe_agent(tmp_path: Path) -> Path:
    p = tmp_path / "env_probe_agent.py"
    p.write_text(FAKE_ENV_AGENT, encoding="utf-8")
    return p


def _run_fake(tmp_path: Path, agent_cmd: list[str]) -> dict:
    from app.services.agent_runtime.scheduler import AgentRuntime

    run_dir = tmp_path / "run"
    rt = AgentRuntime(root=tmp_path / "agent_runs")
    spec = {
        "run_dir": str(run_dir),
        "md_path": str(run_dir / "原文.md"),
        "ledger_path": str(run_dir / "ledger.json"),
        "spec_version": "2.2",
        "pages": 1,
        "timeout_sec": 30.0,
        "agent_cmd": list(agent_cmd),
    }
    task_id = rt.submit(run_dir, spec)
    return rt.wait(task_id, timeout=30.0), run_dir


class TestSchedulerInjection:
    def test_no_runtime_config_byte_identical_cmd(self, data_dir, tmp_path, monkeypatch):
        """验收#5 单测级：无运行时配置 = env 无覆盖 + cmd 逐字节不变。"""
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
        wrapper = [sys.executable, str(_write_env_probe_agent(tmp_path)), "--patch", f"/app/x/{PATCH_BASENAME}"]
        result, run_dir = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
        probe = json.loads((run_dir / "probe.json").read_text())
        assert probe["key"] == "" and probe["base_url"] == ""
        assert probe["argv"] == ["--patch", f"/app/x/{PATCH_BASENAME}"]
        assert not (run_dir / "agent_md_llm_effective.json").exists()

    def test_env_override_applied(self, data_dir, tmp_path):
        save_llm_runtime(AgentLlmConfig(profiles=[_profile()], default_profile_id="p1"))
        wrapper = [sys.executable, str(_write_env_probe_agent(tmp_path))]
        result, run_dir = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
        probe = json.loads((run_dir / "probe.json").read_text())
        assert probe["key"] == "sk-test-abcd1234"
        assert probe["base_url"] == "https://llm.example.com/anthropic/tokenplan"
        # run 目录证据（无 key）
        evidence = json.loads((run_dir / "agent_md_llm_effective.json").read_text(encoding="utf-8"))
        assert evidence["profile_id"] == "p1"
        assert "sk-test" not in json.dumps(evidence)
        assert not (run_dir / RUNTIME_PATCH_NAME).exists()  # 无 patch 覆盖不生成

    def test_env_override_wins_over_parent_decoy(self, data_dir, tmp_path, monkeypatch):
        """C6（①.5）：诱饵法钉死「优先运行时配置（覆盖 os.environ）」——
        父进程 env 预置假值，子进程必须看到 profile 值且 ≠ 诱饵值。"""
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-decoy-0000")
        monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://parent-decoy.example.com")
        save_llm_runtime(AgentLlmConfig(profiles=[_profile()], default_profile_id="p1"))
        wrapper = [sys.executable, str(_write_env_probe_agent(tmp_path))]
        result, run_dir = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
        probe = json.loads((run_dir / "probe.json").read_text())
        assert probe["key"] == "sk-test-abcd1234"
        assert probe["key"] != "sk-decoy-0000"
        assert probe["base_url"] == "https://llm.example.com/anthropic/tokenplan"
        assert probe["base_url"] != "https://parent-decoy.example.com"

    def test_env_base_url_passthrough_is_verbatim(self, data_dir, tmp_path):
        """B13（①.5）：dsh env 通道对带路径 base_url（qianfan tokenplan 形态）
        逐字符透传，不拼接不改写（拼接是连通测试通道自己的事，两通道互不污染）。"""
        tricky = "https://llm.example.com/anthropic/tokenplan/personal/"
        save_llm_runtime(AgentLlmConfig(profiles=[_profile(base_url=tricky)], default_profile_id="p1"))
        wrapper = [sys.executable, str(_write_env_probe_agent(tmp_path))]
        result, run_dir = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
        probe = json.loads((run_dir / "probe.json").read_text())
        assert probe["base_url"] == tricky, "env 通道必须逐字符透传 base_url"

    def test_apply_never_logs_key(self, data_dir, tmp_path, caplog):
        """B10（①.5）：调度器注入路径日志无 key 明文。"""
        import logging

        save_llm_runtime(AgentLlmConfig(
            profiles=[_profile(model="my-model-x", max_tokens=8192)], default_profile_id="p1",
        ))
        wrapper = [sys.executable, str(_write_env_probe_agent(tmp_path)), "--patch", f"/app/x/{PATCH_BASENAME}"]
        with caplog.at_level(logging.DEBUG, logger="app.services.agent_runtime.scheduler"):
            result, _ = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
        assert "sk-test-abcd1234" not in caplog.text, "key 明文落进了调度器日志"

    def test_vendored_patch_untouched_after_overrides(self, data_dir, tmp_path):
        """A7（①.5）：vendored 原件 sha256 不变量——「模板+运行时替换」最容易被
        图省事实现破坏的约束（Issue C：不改动 vendored 原件）。"""
        import hashlib

        vendored = Path(__file__).resolve().parents[1] / "app" / "services" / "redact_skill" / PATCH_BASENAME
        before = hashlib.sha256(vendored.read_bytes()).hexdigest()
        save_llm_runtime(AgentLlmConfig(
            profiles=[_profile(model="my-model-x", max_tokens=8192, reasoning_effort="off")],
            default_profile_id="p1",
        ))
        wrapper = [
            "bash", "-c",
            f'cp -f "$AGENT_SOURCE_PATH" src.pdf; {sys.executable} "$0" --patch /app/x/{PATCH_BASENAME} --json hi',
            str(_write_env_probe_agent(tmp_path)),
        ]
        result, run_dir = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
        after = hashlib.sha256(vendored.read_bytes()).hexdigest()
        assert before == after, "vendored patch 原件被改写"

    def test_swap_patch_arg_preserves_quotes_and_literal_dollar(self):
        """门⑥ I-1/M-1：带引号路径必须保留引号（残留尾引号会吞掉后续参数）；
        替换必须走 lambda（路径含 \\g<0> 等序列不得被 re 当组引用解释）。"""
        from app.services.agent_runtime.scheduler import _swap_patch_arg

        quoted = ["bash", "-c", 'dsh headless --patch "/app/x/agent-profile-patch.yml" --json hi']
        new, swapped = _swap_patch_arg(quoted, "/app/cache/agent_md_llm.patch.yml")
        assert swapped and '--patch "/app/cache/agent_md_llm.patch.yml" --json hi' in new[2]

        single = ["bash", "-c", "dsh --patch '/app/x/agent-profile-patch.yml'"]
        new, swapped = _swap_patch_arg(single, "/app/cache/agent_md_llm.patch.yml")
        assert swapped and "--patch '/app/cache/agent_md_llm.patch.yml'" in new[2]

        inj = ["bash", "-c", "dsh --patch /app/x/agent-profile-patch.yml --json hi"]
        new, swapped = _swap_patch_arg(inj, r"/app/cache/\g<0>x/agent_md_llm.patch.yml")
        new, swapped = _swap_patch_arg(inj, r"/app/cache/\g<0>x/agent_md_llm.patch.yml")
        assert swapped and r"/app/cache/\g<0>x/agent_md_llm.patch.yml --json hi" in new[2]  # 组引用不被解释、后续参数不被吞
    def test_patch_swap_adjacent_argv_form_explicit(self, data_dir, tmp_path):
        """门⑥ M-3：相邻 argv wrapper 形态（--patch 与路径分列）显式换路断言。"""
        save_llm_runtime(AgentLlmConfig(
            profiles=[_profile(model="my-model-x", max_tokens=8192)], default_profile_id="p1",
        ))
        wrapper = [sys.executable, str(_write_env_probe_agent(tmp_path)), "--patch", f"/app/x/{PATCH_BASENAME}"]
        result, run_dir = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
        probe = json.loads((run_dir / "probe.json").read_text())
        argv = probe["argv"]
        new_path = argv[argv.index("--patch") + 1]
        assert Path(new_path).name == RUNTIME_PATCH_NAME
        assert "my-model-x" in Path(new_path).read_text(encoding="utf-8")

    def test_inflight_run_uses_materialized_config(self, data_dir, tmp_path):
        """C7（①.5）：在途任务隔离——run 起后删配置，本次 run 用已物化的
        env/patch 跑完（env 在 run 开始时已捕获，不受后续配置删除影响）。"""
        import time

        from app.services.agent_runtime.scheduler import AgentRuntime

        slow_agent = tmp_path / "slow_agent.py"
        slow_agent.write_text(
            "import json, os, time\n"
            "from pathlib import Path\n"
            "run_dir = Path(os.environ['AGENT_RUN_DIR'])\n"
            "(run_dir / 'started.marker').write_text('1', encoding='utf-8')\n"  # 哨兵：env 已物化
            "time.sleep(0.5)\n"
            "(run_dir / 'probe.json').write_text(json.dumps({\n"
            "    'key': os.environ.get('DEEPSEEK_API_KEY', ''),\n"
            "}), encoding='utf-8')\n"
            "Path(os.environ['AGENT_LEDGER_PATH']).write_text(json.dumps({'entries': []}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        save_llm_runtime(AgentLlmConfig(profiles=[_profile()], default_profile_id="p1"))
        run_dir = tmp_path / "run"
        rt = AgentRuntime(root=tmp_path / "agent_runs")
        spec = {
            "run_dir": str(run_dir),
            "md_path": str(run_dir / "原文.md"),
            "ledger_path": str(run_dir / "ledger.json"),
            "spec_version": "2.2",
            "pages": 1,
            "timeout_sec": 30.0,
            "agent_cmd": [sys.executable, str(slow_agent)],
        }
        task_id = rt.submit(run_dir, spec)
        # 等哨兵：env 已按当时配置物化、子进程已在跑 → 再删配置不惊扰在途 run
        marker = run_dir / "started.marker"
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), "agent 未如期启动"
        (data_dir / "agent_md_llm.json").unlink()
        result = rt.wait(task_id, timeout=30.0)
        assert result["status"] == "succeeded", result.get("error")
        probe = json.loads((run_dir / "probe.json").read_text())
        assert probe["key"] == "sk-test-abcd1234", "在途 run 被配置删除影响（非逐 run 物化）"

    def test_patch_swap_applied(self, data_dir, tmp_path):
        save_llm_runtime(AgentLlmConfig(
            profiles=[_profile(model="my-model-x", max_tokens=8192, reasoning_effort="off")],
            default_profile_id="p1",
        ))
        wrapper = [
            "bash", "-c",
            f'cp -f "$AGENT_SOURCE_PATH" src.pdf; {sys.executable} "$0" --patch /app/x/{PATCH_BASENAME} --json hi',
            str(_write_env_probe_agent(tmp_path)),
        ]
        result, run_dir = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
        probe = json.loads((run_dir / "probe.json").read_text())
        argv = probe["argv"]
        assert "--patch" in argv
        new_path = argv[argv.index("--patch") + 1]
        assert new_path != f"/app/x/{PATCH_BASENAME}"
        assert Path(new_path).name == RUNTIME_PATCH_NAME
        patch_text = Path(new_path).read_text(encoding="utf-8")
        assert "my-model-x" in patch_text and "maxTokens: 8192" in patch_text
        assert 'reasoningEffort: "off"' in patch_text
        assert "sk-test" not in patch_text

    def test_patch_required_but_wrapper_has_no_patch_token_fails_closed(self, data_dir, tmp_path):
        save_llm_runtime(AgentLlmConfig(profiles=[_profile(model="my-model-x")], default_profile_id="p1"))
        wrapper = [sys.executable, str(_write_env_probe_agent(tmp_path)), "--json"]
        result, run_dir = _run_fake(tmp_path, wrapper)
        assert result["status"] == "failed"
        assert result["error"]["code"] == "AGENT_CONFIG_ERROR", result["error"]
        # 不静默：错误消息说明 patch 通道缺失
        assert "patch" in result["error"]["message"]

    def test_env_only_profile_without_patch_token_ok(self, data_dir, tmp_path):
        """仅 key/base_url 覆盖、无 patch 需求 → wrapper 无 --patch 也照常跑。"""
        save_llm_runtime(AgentLlmConfig(profiles=[_profile()], default_profile_id="p1"))
        wrapper = [sys.executable, str(_write_env_probe_agent(tmp_path))]
        result, _ = _run_fake(tmp_path, wrapper)
        assert result["status"] == "succeeded", result.get("error")
