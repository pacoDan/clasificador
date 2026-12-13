from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Generic, TypeVar

TResult = TypeVar("TResult")
CommandHook = Callable[["Command[object]"], Awaitable[None]]


class Command(ABC, Generic[TResult]):
    """Command pattern contract: encapsulates a single self-contained domain action."""

    name: str = "command"

    @abstractmethod
    async def execute(self) -> TResult:
        """Run the command and return its typed result."""


class CommandBus:
    """Central dispatcher for domain commands.

    Allows HTTP endpoints, future CLIs, folder batch workers, or external frontends
    to invoke identical operations with centralized hooks/auditing.
    """

    def __init__(self) -> None:
        self._before_hooks: list[CommandHook] = []
        self._after_hooks: list[CommandHook] = []

    def add_before_hook(self, hook: CommandHook) -> None:
        self._before_hooks.append(hook)

    def add_after_hook(self, hook: CommandHook) -> None:
        self._after_hooks.append(hook)

    async def dispatch(self, command: Command[TResult]) -> TResult:
        for hook in self._before_hooks:
            await hook(command)  # type: ignore[arg-type]
        result = await command.execute()
        for hook in self._after_hooks:
            await hook(command)  # type: ignore[arg-type]
        return result
