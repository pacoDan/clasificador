from __future__ import annotations

from dataclasses import dataclass

from backend.ai.pool import AIProviderPool
from backend.commands.base import Command
from backend.models import (
    AIProviderConfig,
    AIProviderCreate,
    AIProviderUpdate,
    ClientApiKeyCreated,
)
from backend.storage import Storage


@dataclass(slots=True)
class CreateProviderCommand(Command[AIProviderConfig]):
    storage: Storage
    pool: AIProviderPool
    payload: AIProviderCreate
    name: str = "create_provider"

    async def execute(self) -> AIProviderConfig:
        created = await self.storage.create_provider(self.payload)
        await self.pool.sync_providers(await self.storage.list_providers())
        return created


@dataclass(slots=True)
class UpdateProviderCommand(Command[AIProviderConfig | None]):
    storage: Storage
    pool: AIProviderPool
    provider_id: str
    payload: AIProviderUpdate
    name: str = "update_provider"

    async def execute(self) -> AIProviderConfig | None:
        updated = await self.storage.update_provider(self.provider_id, self.payload)
        if updated is not None:
            await self.pool.sync_providers(await self.storage.list_providers())
        return updated


@dataclass(slots=True)
class DeleteProviderCommand(Command[bool]):
    storage: Storage
    pool: AIProviderPool
    provider_id: str
    name: str = "delete_provider"

    async def execute(self) -> bool:
        deleted = await self.storage.delete_provider(self.provider_id)
        if deleted:
            await self.pool.sync_providers(await self.storage.list_providers())
        return deleted


@dataclass(slots=True)
class CreateClientApiKeyCommand(Command[ClientApiKeyCreated]):
    """Generate a new API key allowing another frontend/view or script to call this backend."""

    storage: Storage
    label: str
    name: str = "create_client_api_key"

    async def execute(self) -> ClientApiKeyCreated:
        return await self.storage.create_client_api_key(self.label)


@dataclass(slots=True)
class RevokeClientApiKeyCommand(Command[bool]):
    storage: Storage
    key_id: str
    name: str = "revoke_client_api_key"

    async def execute(self) -> bool:
        return await self.storage.revoke_client_api_key(self.key_id)
