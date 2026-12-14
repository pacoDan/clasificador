from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from backend.adapters.ai_adapters import (
    AIInvocationRequest,
    AnthropicAdapter,
    GeminiAdapter,
    OpenAICompatibleAdapter,
    ProviderPermanentError,
)
from backend.config import Settings, parse_api_key_list
from backend.main import create_app
from backend.models import AIProviderConfig, ProviderKind
from backend.storage import Storage


def test_parse_api_key_list_handles_quotes_bearer_delimiters_and_placeholders() -> None:
    keys = parse_api_key_list(
        ' "AQ.valid_key_1" , \'Bearer AQ.valid_key_2\'; sk-xxx\nAQ.valid_key_1 ',
        "key1, AIzaValid3",
    )
    assert keys == ["AQ.valid_key_1", "AQ.valid_key_2", "AIzaValid3"]


def test_settings_reads_singular_and_plural_env_keys(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                'GEMINI_API_KEY="AQ.single_gemini_key"',
                "GEMINI_API_KEYS=AQ.single_gemini_key,AIzaSecondKey",
                "GEMINI_MODEL=gemini-3.5-flash-lite",
                "OPENAI_API_KEY=Bearer sk-live-openai-1",
                "GROQ_API_KEY=gsk_live_groq_1",
                "ANTHROPIC_API_KEY=sk-ant-live-1",
            ]
        ),
        encoding="utf-8",
    )

    cfg = Settings(_env_file=env_file, data_dir=tmp_path / "data")
    specs = cfg.configured_env_providers()

    assert len(specs) == 5
    gemini = [s for s in specs if s.kind == ProviderKind.GEMINI]
    assert [g.api_key for g in gemini] == ["AQ.single_gemini_key", "AIzaSecondKey"]
    assert all(g.model == "gemini-3.5-flash-lite" for g in gemini)

    openai_like = [s for s in specs if s.kind == ProviderKind.OPENAI_COMPATIBLE]
    assert len(openai_like) == 2
    assert openai_like[0].api_key == "sk-live-openai-1"
    assert openai_like[1].api_key == "gsk_live_groq_1"
    assert "groq.com" in openai_like[1].base_url

    anthropic = [s for s in specs if s.kind == ProviderKind.ANTHROPIC]
    assert len(anthropic) == 1
    assert anthropic[0].api_key == "sk-ant-live-1"


@pytest.mark.asyncio
async def test_storage_syncs_env_providers_even_when_db_already_has_mock(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"

    # 1. First boot with NO .env keys -> seeds Mock Vision AI
    cfg_empty = Settings(_env_file=None, data_dir=data_dir)
    storage = Storage(cfg_empty)
    await storage.init()
    providers_initial = await storage.list_providers()
    assert len(providers_initial) == 1
    assert providers_initial[0].kind == ProviderKind.MOCK
    assert providers_initial[0].enabled is True
    await storage.close()

    # 2. User later adds real Gemini key to .env and restarts -> must sync and disable Mock
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GEMINI_API_KEYS=AQ.real_key_v1\nGEMINI_MODEL=gemini-flash-latest\n",
        encoding="utf-8",
    )
    cfg_with_env = Settings(_env_file=env_file, data_dir=data_dir)
    storage2 = Storage(cfg_with_env)
    await storage2.init()
    providers_after = await storage2.list_providers()

    mock_prov = next(p for p in providers_after if p.kind == ProviderKind.MOCK)
    gemini_prov = next(p for p in providers_after if p.kind == ProviderKind.GEMINI)
    assert mock_prov.enabled is False
    assert gemini_prov.enabled is True
    assert gemini_prov.api_key == "AQ.real_key_v1"
    assert gemini_prov.model == "gemini-flash-latest"

    # 3. User rotates API key and model in .env -> re-sync updates in place without duplicating
    env_file.write_text(
        "GEMINI_API_KEYS=AQ.real_key_v2\nGEMINI_MODEL=gemini-3.5-flash-lite\n",
        encoding="utf-8",
    )
    cfg_rotated = Settings(_env_file=env_file, data_dir=data_dir)
    stats = await storage2.sync_env_providers(cfg_rotated, reenable_existing=True)
    assert stats["updated"] == 1
    assert stats["created"] == 0

    providers_final = await storage2.list_providers()
    gemini_list = [p for p in providers_final if p.kind == ProviderKind.GEMINI]
    assert len(gemini_list) == 1
    assert gemini_list[0].api_key == "AQ.real_key_v2"
    assert gemini_list[0].model == "gemini-3.5-flash-lite"
    await storage2.close()


@pytest.mark.asyncio
async def test_gemini_adapter_uses_header_normalizes_model_and_filters_thoughts() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "internal chain of thought", "thought": True},
                                {"text": "# Documento Final\n\nTexto limpio."},
                            ]
                        }
                    }
                ]
            },
        )

    adapter = GeminiAdapter()
    provider = AIProviderConfig(
        id="g1",
        name="Gemini Env",
        kind=ProviderKind.GEMINI,
        model="models/gemini-flash-latest",
        api_key="AQ.test_key_12345",
    )
    req = AIInvocationRequest(
        system_prompt="Convierte a Markdown.",
        user_prompt="Transcribe la imagen.",
        mime_type="image/png",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        out = await adapter.invoke(http, provider, req, image_b64="AAAA")

    assert out == "# Documento Final\n\nTexto limpio."
    assert captured["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent"
    )
    assert "?key=" not in str(captured["url"])
    assert captured["headers"]["x-goog-api-key"] == "AQ.test_key_12345"  # type: ignore[index]
    body = captured["body"]
    assert isinstance(body, dict)
    assert "systemInstruction" in body
    assert body["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"


def test_gemini_adapter_builds_vertex_express_url_cleanly() -> None:
    url = GeminiAdapter._build_url("https://aiplatform.googleapis.com/v1", "gemini-3.5-flash-lite")
    assert url == (
        "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-3.5-flash-lite:generateContent"
    )


@pytest.mark.asyncio
async def test_adapters_reject_tmd_client_keys_and_validate_cloud_keys() -> None:
    req = AIInvocationRequest(system_prompt="sys", user_prompt="hi")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as http:
        # Gemini rejects Todos a MD client key
        with pytest.raises(ProviderPermanentError, match="Client API Key"):
            await GeminiAdapter().invoke(
                http,
                AIProviderConfig(
                    id="g1",
                    name="Gemini Bad",
                    kind=ProviderKind.GEMINI,
                    model="gemini-flash-latest",
                    api_key="tmd_not_a_gemini_key",
                ),
                req,
                None,
            )

        # OpenAI cloud rejects missing key before hitting network
        with pytest.raises(ProviderPermanentError, match="Falta API key"):
            await OpenAICompatibleAdapter().invoke(
                http,
                AIProviderConfig(
                    id="o1",
                    name="OpenAI Missing",
                    kind=ProviderKind.OPENAI_COMPATIBLE,
                    model="gpt-4o-mini",
                    api_key="",
                    base_url="https://api.openai.com/v1",
                ),
                req,
                None,
            )

        # Anthropic rejects Todos a MD client key
        with pytest.raises(ProviderPermanentError, match="Client API Key"):
            await AnthropicAdapter().invoke(
                http,
                AIProviderConfig(
                    id="a1",
                    name="Claude Bad",
                    kind=ProviderKind.ANTHROPIC,
                    model="claude-3-5-sonnet-latest",
                    api_key="tmd_wrong_key",
                ),
                req,
                None,
            )


@pytest.mark.asyncio
async def test_openai_adapter_normalizes_urls_bearer_and_local_ollama() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "OK"}}]},
        )

    adapter = OpenAICompatibleAdapter()
    req = AIInvocationRequest(system_prompt="s", user_prompt="u")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        # Bare OpenAI root + accidental Bearer prefix + reasoning model (no temperature)
        out = await adapter.invoke(
            http,
            AIProviderConfig(
                id="o1",
                name="OpenAI",
                kind=ProviderKind.OPENAI_COMPATIBLE,
                model="o3-mini",
                api_key="Bearer sk-test-999",
                base_url="https://api.openai.com",
            ),
            req,
            None,
        )
        assert out == "OK"
        assert captured["url"] == "https://api.openai.com/v1/chat/completions"
        assert captured["headers"]["authorization"] == "Bearer sk-test-999"  # type: ignore[index]
        assert "temperature" not in captured["body"]  # type: ignore[operator]

        # Local Ollama without API key succeeds
        out_local = await adapter.invoke(
            http,
            AIProviderConfig(
                id="ol1",
                name="Ollama",
                kind=ProviderKind.OPENAI_COMPATIBLE,
                model="qwen2.5vl:7b",
                api_key="",
                base_url="http://localhost:11434/v1",
            ),
            req,
            None,
        )
        assert out_local == "OK"
        assert "authorization" not in captured["headers"]  # type: ignore[operator]


@pytest.mark.asyncio
async def test_anthropic_adapter_normalizes_v1_base_url() -> None:
    captured_url = ""

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_url
        captured_url = str(request.url)
        return httpx.Response(200, json={"content": [{"type": "text", "text": "Claude OK"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        out = await AnthropicAdapter().invoke(
            http,
            AIProviderConfig(
                id="a1",
                name="Claude",
                kind=ProviderKind.ANTHROPIC,
                model="claude-3-5-sonnet-latest",
                api_key="sk-ant-valid",
                base_url="https://api.anthropic.com/v1",
            ),
            AIInvocationRequest(system_prompt="sys", user_prompt="hi"),
            None,
        )
    assert out == "Claude OK"
    assert captured_url == "https://api.anthropic.com/v1/messages"


@pytest.mark.asyncio
async def test_api_rejects_tmd_provider_key_and_supports_test_endpoint(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Creating a Gemini provider with a tmd_ client key must return 400
            bad = await client.post(
                "/api/providers",
                json={
                    "name": "Gemini Wrong Key",
                    "kind": "gemini",
                    "model": "gemini-flash-latest",
                    "api_key": "tmd_2R_client_key_by_mistake",
                },
            )
            assert bad.status_code == 400
            assert "tmd_" in bad.json()["detail"]

            # Test endpoint works for seeded Mock provider
            providers = (await client.get("/api/providers")).json()
            mock_id = providers[0]["id"]
            test_res = await client.post(f"/api/providers/{mock_id}/test")
            assert test_res.status_code == 200
            assert test_res.json()["ok"] is True
