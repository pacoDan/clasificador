from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from backend.adapters.ai_adapters import (
    AIAdapterRegistry,
    AIInvocationRequest,
    AIProviderAdapter,
)
from backend.adapters.markdown_format import MarkdownDiagramNormalizer
from backend.commands.base import Command, CommandBus
from backend.config import Settings
from backend.main import create_app
from backend.models import AIProviderConfig, ProviderKind


def test_markdown_normalizer_enforces_plantuml_and_keeps_ascii() -> None:
    raw = (
        "```markdown\n"
        "# Arquitectura\n\n"
        "```uml\n"
        "@startuml\n"
        "A -> B : Peticion\n"
        "@enduml\n"
        "```\n\n"
        "```ascii\n"
        "+-----+\n"
        "| IMG |\n"
        "+-----+\n"
        "```\n"
        "```"
    )
    normalized = MarkdownDiagramNormalizer.normalize(raw)
    assert normalized.startswith("# Arquitectura")
    assert "```plantuml\n@startuml" in normalized
    assert "```ascii\n+-----+" in normalized


@pytest.mark.asyncio
async def test_custom_ai_adapter_extensibility() -> None:
    class CustomMockAdapter(AIProviderAdapter):
        kind = ProviderKind.MOCK

        async def invoke(
            self,
            http: httpx.AsyncClient,
            provider: AIProviderConfig,
            req: AIInvocationRequest,
            image_b64: str | None,
        ) -> str:
            return f"CUSTOM_OK:{provider.name}"

    registry = AIAdapterRegistry()
    registry.register(CustomMockAdapter())
    adapter = registry.resolve(ProviderKind.MOCK)
    async with httpx.AsyncClient() as http:
        out = await adapter.invoke(
            http,
            AIProviderConfig(id="1", name="Extensible", kind=ProviderKind.MOCK, model="m"),
            AIInvocationRequest(system_prompt="s", user_prompt="u"),
            None,
        )
    assert out == "CUSTOM_OK:Extensible"


@pytest.mark.asyncio
async def test_command_bus_executes_hooks_and_returns_result() -> None:
    events: list[str] = []

    class PingCommand(Command[str]):
        name = "ping"

        async def execute(self) -> str:
            events.append("execute")
            return "pong"

    bus = CommandBus()

    async def before(cmd: Command[object]) -> None:
        events.append(f"before:{cmd.name}")

    async def after(cmd: Command[object]) -> None:
        events.append(f"after:{cmd.name}")

    bus.add_before_hook(before)
    bus.add_after_hook(after)

    res = await bus.dispatch(PingCommand())
    assert res == "pong"
    assert events == ["before:ping", "execute", "after:ping"]


@pytest.mark.asyncio
async def test_client_api_keys_and_protected_headless_api(tmp_path: Path) -> None:
    # Enable client API key requirement with an initial bootstrap key for external views
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        require_client_api_key=True,
        system_api_keys="tmd_bootstrap_secret",
    )
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Health remains open for startup checks (like iniciar.bat)
            health = await client.get("/api/health")
            assert health.status_code == 200
            assert health.json()["require_client_api_key"] is True

            # Protected endpoint rejects missing key
            unauth = await client.get("/api/providers")
            assert unauth.status_code == 401

            # Protected endpoint succeeds with X-API-Key
            auth_headers = {"X-API-Key": "tmd_bootstrap_secret"}
            caps = await client.get("/api/capabilities", headers=auth_headers)
            assert caps.status_code == 200
            assert "plantuml" in caps.json()["diagram_rules"]["uml_diagrams"]

            # Create a new Client API key for a future external view
            created_res = await client.post(
                "/api/client-keys",
                json={"label": "Vista React Futura"},
                headers=auth_headers,
            )
            assert created_res.status_code == 201
            created = created_res.json()
            new_key = created["api_key"]
            assert new_key.startswith("tmd_")

            # Use the newly generated key via Authorization: Bearer
            bearer_res = await client.get(
                "/api/providers",
                headers={"Authorization": f"Bearer {new_key}"},
            )
            assert bearer_res.status_code == 200

            # Revoke the key and confirm it is immediately rejected
            del_res = await client.delete(
                f"/api/client-keys/{created['id']}",
                headers=auth_headers,
            )
            assert del_res.status_code == 200

            after_revoke = await client.get(
                "/api/providers",
                headers={"X-API-Key": new_key},
            )
            assert after_revoke.status_code == 401
