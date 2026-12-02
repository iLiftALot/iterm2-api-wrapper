from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from typing import TYPE_CHECKING, ParamSpec, TypeVar


if TYPE_CHECKING:
    from ..state import iTermState


P = ParamSpec("P")
T = TypeVar("T")


async def wait_for_cleanup(future: asyncio.Future[T]) -> T:
    """Finish cleanup before propagating caller cancellation."""
    cancelled = False

    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled = True

    result = future.result()

    if cancelled:
        raise asyncio.CancelledError

    return result


class LoopManager:
    """Resolve and reconcile the event loop that owns an :class:`iTermState`."""

    def __init__(self, state: iTermState):
        self._state = state

    @staticmethod
    def _usable_loop(loop: asyncio.AbstractEventLoop | None) -> asyncio.AbstractEventLoop | None:
        if loop is None or loop.is_closed():
            return None
        return loop

    async def run_on(
        self,
        loop: asyncio.AbstractEventLoop,
        operation: Callable[P, Awaitable[T]],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Invoke an async callable on the specified connection loop."""
        if asyncio.get_running_loop() is loop:
            return await operation(*args, **kwargs)

        finished: Future[None] = Future()

        async def invoke() -> T:
            if not finished.set_running_or_notify_cancel():
                raise asyncio.CancelledError
            try:
                return await operation(*args, **kwargs)
            finally:
                finished.set_result(None)

        coro = invoke()

        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            return await asyncio.wrap_future(future)
        except RuntimeError:
            coro.close()
            self._discard_loop(loop)
            raise
        except asyncio.CancelledError:
            # A cancelled proxy can be done before its owner-loop task has unwound.
            if not finished.cancel():
                await wait_for_cleanup(asyncio.wrap_future(finished))
            raise

    def _discard_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._state._event_loop is loop:
            self._state._event_loop = None
        if self._state.connection.loop is loop:
            self._state.connection.loop = None

    def _reconcile_loop(self) -> asyncio.AbstractEventLoop | None:
        state_loop = self._usable_loop(self._state._event_loop)
        connection_loop = self._usable_loop(self._state.connection.loop)

        if state_loop is None and self._state._event_loop is not None:
            self._state._event_loop = None
        if connection_loop is None and self._state.connection.loop is not None:
            self._state.connection.loop = None

        loop = state_loop or connection_loop
        if loop is None:
            return None

        self._state._event_loop = loop
        self._state.connection.loop = loop
        return loop

    def require_loop(self) -> asyncio.AbstractEventLoop:
        loop = self._reconcile_loop()
        if loop is None:
            raise RuntimeError("No usable iTerm event loop is available on this state.")

        if not loop.is_running():
            raise RuntimeError("The iTerm event loop is not running; recreate or refresh the client.")

        return loop

    def _on_correct_loop(self) -> bool:
        loop = self.loop
        if loop is None or not loop.is_running():
            return False

        try:
            return asyncio.get_running_loop() is loop
        except RuntimeError:
            return False

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """Get and reconcile the event loop associated with this state."""
        return self._reconcile_loop()
