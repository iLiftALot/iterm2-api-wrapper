from __future__ import annotations

import asyncio
import inspect
import json
import re
import shlex
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, ClassVar, Literal, ParamSpec, TypedDict, TypeVar, cast, overload

from websockets import ConcurrencyError, ConnectionClosed

from .alert import poly_modal_alert_handler
from .api.it2api import iTermAPI
from .api.it2app import async_get_app
from .api.it2broadcast import async_get_broadcast_domain_ids, async_set_broadcast_domain_ids
from .api.it2prompt import PromptMonitor, async_get_prompt, prompt
from .api.it2transaction import Transaction
from .api.it2variable import AppVarEnum, SessionVarEnum, TabVarEnum, UserVarEnum, WindowVarEnum
from .core.typings import CommandExecutionResult, CommandExecutionStatus, HexCodeEnum
from .core.validator import validator
from .screenshot import ScreenshotResult, screenshot
from .utils.async_path import AsyncPath
from .utils.enumerate import async_enumerate
from .utils.logger import get_logger
from .utils.loop_manager import LoopManager, wait_for_cleanup
from .utils.marked_command import MarkedCommand
from .utils.parser import Parser, ParseResult
from .utils.signal import Signal


if TYPE_CHECKING:
    from .api.it2app import App
    from .api.it2profile import PartialProfile, Profile
    from .api.it2prompt import Prompt
    from .api.it2session import Session
    from .api.it2tab import Tab
    from .api.it2window import Window
    from .core.gateway import Connection
    from .core.typings import HexCode

    # fmt: off
    from .api.it2variable import (  # isort: skip
        AppScope, AppVariable, AppVarKey,
        SessionScope, SessionVariable, SessionVarKey,
        TabScope, TabVariable, TabVarKey,
        UserScope, UserVariable, UserVarKey,
        Variable, VariableScope,
        WindowScope, WindowVariable, WindowVarKey
    )
    # fmt: on

_broadcast_scope_lock = Lock()
log = get_logger()
DEFAULT_SHELL_INTEGRATION_PATH = str(Path.home().joinpath(".iterm2_shell_integration.{shell}"))
P = ParamSpec("P")
T = TypeVar("T")


def _has_session_values(*values: object) -> bool:
    return bool([v is not None and bool(str(v).strip()) for v in values])


class User:
    """Helper class for user-defined variable context"""

    user_var_pattern = re.compile(r"([\S]*?)\.?(user\.[\S]*)")

    def __init__(self, state: iTermState) -> None:
        self.__state = state

    def __contains_user_ref(self, name: str) -> bool:
        return bool(self.user_var_pattern.search(name))

    def __is_session_member(self, name: str) -> bool:
        user_ctx_part: str = ""
        maybe_match = self.user_var_pattern.match(name)

        log.debug(f"Checking: {name}... {{}}", maybe_match)

        if maybe_match:
            maybe_prefix_part = maybe_match.group(1)
            maybe_suffix_part = maybe_match.group(2)
            if maybe_prefix_part:
                user_ctx_part = getattr(self.__state.SESSION_VAR, maybe_prefix_part, "")
                log.debug("Found user context part: ", user_ctx_part)
            elif maybe_suffix_part:
                user_ctx_part = maybe_suffix_part
                log.debug("Found user context part: ", user_ctx_part)

        return bool(user_ctx_part)

    def display_name(self, name: str) -> str:
        return f"user.{name}" if not self.__contains_user_ref(name) else name

    @overload
    async def async_get_variable(self, name: Literal["*", UserVarEnum.all]) -> dict[str, str]: ...
    @overload
    async def async_get_variable(self, name: UserVariable) -> str: ...
    async def async_get_variable(self, name: str) -> str | dict[str, str]:
        target = self.__state.session

        if not name.endswith("*"):
            display_name = self.display_name(name)
            if display_name != name:
                direct_value = await target.async_get_variable(name)
                if direct_value is not None:
                    return direct_value
            return await target.async_get_variable(display_name)

        all_session_vars: dict[str, str] = await target.async_get_variable("*")
        all_user_vars = {
            var_name: var_value
            for var_name, var_value in all_session_vars.items()
            if self.__contains_user_ref(var_name) and self.__is_session_member(var_name)
        }

        return all_user_vars


class SelectionMap(TypedDict, total=False):
    session_name: str
    session_id: str
    working_directory: str
    selection: str


@validator
@dataclass
class iTermState:
    """Global iTerm2 state."""

    connection: Connection
    app: App
    window: Window
    tab: Tab
    session: Session
    profile: Profile | PartialProfile

    is_hotkey_window: bool = False

    # Accessors to avoid further imports
    SESSION_VAR: ClassVar[type[SessionVarEnum]] = SessionVarEnum
    """Enum class :class:`SessionVar` for type-hinted :class:`~iterm2.Session` variable options. Use for :meth:`~iTermState.get_variable` methods"""
    GLOBAL_VAR: ClassVar[type[AppVarEnum]] = AppVarEnum
    """Enum class :class:`GlobalVar` for type-hinted global variable options. Use for :meth:`~iTermState.get_variable` methods"""
    TAB_VAR: ClassVar[type[TabVarEnum]] = TabVarEnum
    """Enum class :class:`TabVar` for type-hinted :class:`~iterm2.Tab` variable options. Use for :meth:`~iTermState.get_variable` methods"""
    WINDOW_VAR: ClassVar[type[WindowVarEnum]] = WindowVarEnum
    """Enum class :class:`WindowVar` for type-hinted :class:`~iterm2.Window` variable options. Use for the :meth:`~iTermState.get_variable` method."""
    HEX: ClassVar[type[HexCodeEnum]] = HexCodeEnum
    """Enum class :class:`HexCode` for type-hinted hex codes to use with :meth:`~iTermState.send_escape_sequence`."""

    # refresh_callback and _event_loop are set in client.py after initialization
    _refresh_callback: Callable[[], Awaitable[iTermState]] | Awaitable[iTermState] | None = field(
        default=None, init=False, repr=False
    )
    _event_loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _loop_manager: LoopManager | None = field(default=None, init=False, repr=False)

    # One lock per instance
    _run_command_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    # Shell integration constants
    SI_DEAD_RECHECK_SECONDS: ClassVar[float] = 60.0
    SI_PROBE_TIMEOUT: ClassVar[float] = 1.5
    _si_live_cache: dict[str, tuple[bool, float]] = field(default_factory=dict, init=False, repr=False)

    # --------------------------------------------------
    # Validation Helpers
    # --------------------------------------------------

    def _refresh_from(self, new_state: iTermState) -> None:
        """
        Refresh this state in-place from another state instance.

        `iTermClient` uses this to preserve the identity of `client.state` while
        still updating all underlying iTerm2 objects after a reconnect.
        """
        if not isinstance(new_state, iTermState):
            raise TypeError(f"refresh_from expects an iTermState; got {type(new_state).__name__!r}")

        existing_loop = self.loop_manager.loop
        new_loop = (
            LoopManager._usable_loop(new_state._event_loop)
            or LoopManager._usable_loop(new_state.connection.loop)
            or existing_loop
        )

        self.connection = new_state.connection
        self.app = new_state.app
        self.window = new_state.window
        self.tab = new_state.tab
        self.session = new_state.session
        self.profile = new_state.profile
        self.is_hotkey_window = new_state.is_hotkey_window
        self._refresh_callback = new_state._refresh_callback
        self._event_loop = new_loop
        self._loop_manager = None

        if new_loop is not None:
            self.connection.loop = new_loop

    async def _ensure_state(
        self, refresh_callback: Callable[[], Awaitable[iTermState]] | Awaitable[iTermState] | None = None
    ) -> None:
        """Ensure the state is valid, refreshing if needed."""
        if await self._validated_state():
            return

        callback = refresh_callback or self._refresh_callback
        if callback is None:
            raise RuntimeError("No refresh callback provided to ensure_state")

        new_state: iTermState
        if inspect.iscoroutine(callback) or isinstance(callback, Awaitable):
            new_state = await cast(Awaitable[iTermState], callback)
        else:
            new_state = await callback()
        self._refresh_from(new_state)

    async def _validated_state(self) -> bool:
        """Validate state by checking if iTerm2 objects are still active.

        Checks (in order):
        1. Websocket connection is open/event loop is available and not closed
        2. App instance responds
        3. Session, window, and tab still exist
        """
        try:
            # Check connection is alive and event loop is usable
            if not await self._online():
                return False

            # Check app still responds
            if (current_app := await async_get_app(self.connection, create_if_needed=False)) is None:
                return False
            self.app = current_app

            # Check session still exists
            if (new_session := current_app.get_session_by_id(self.session.session_id, include_buried=False)) is None:
                return False
            self.session = new_session

            # Refresh owning window/tab from the session
            new_window, new_tab = current_app.get_window_and_tab_for_session(new_session)
            if new_window is None or new_tab is None:
                return False
            self.window = new_window
            self.tab = new_tab

            return True
        except (ConnectionClosed, ConcurrencyError, RuntimeError) as e:
            errMsg = (
                f"The connection (iTermState.connection) is receiving or sending messages concurrently:\n{e!r}"
                if isinstance(e, ConcurrencyError)
                else f"The connection (iTermState.connection) is closed or has a runtime error: {e!r}"
            )
            log.error(
                (
                    "The connection (iTermState.connection) is closed:\n"
                    + json.dumps(
                        {
                            "code": e.code,
                            "rcvd": e.rcvd,
                            "sent": e.sent,
                            "rcvd_then_sent": e.rcvd_then_sent,
                            "reason": e.reason,
                        },
                        indent=4,
                    )
                )
                if isinstance(e, ConnectionClosed)
                else errMsg
            )
            return False

    async def _online(self, decode: bool = False) -> bool:
        """
        Check if the iTerm2 connection is online.

        This method performs a passive websocket health check.

        It intentionally avoids reading from the websocket because iTerm2 keeps a
        background dispatcher task running on the same connection. Calling
        `recv()` here races with that dispatcher and can spuriously raise
        :class:`ConcurrencyError` even while the connection is healthy.

        :param decode: Whether to decode the received message, defaults to False
        :type decode: `bool`, optional

        :return: True if the connection is online, False otherwise
        :rtype: `bool`

        :raises :class:`ConnectionClosed`: If the websocket connection is closed
        :raises :class:`ConcurrencyError`: If there is a concurrency error
        :raises RuntimeError: If there is a runtime error
        """
        websocket = self.connection.websocket
        del decode

        # Also check if event loop is still usable
        loop = self.loop
        if loop is None or loop.is_closed() or not loop.is_running():
            log.warning("Event loop is not available or closed during connection check.")
            return False

        if websocket is None:
            log.warning("No websocket connection available on iTermState.")
            return False

        websocket_state = websocket.state
        websocket_state_name = websocket_state.name
        if websocket_state_name != "OPEN":
            log.warning(f"Websocket is not open during connection check: state={websocket_state_name}")
            return False

        close_code = websocket.close_code
        if close_code is not None:
            log.warning(f"Websocket has a close code during connection check: close_code={close_code}")
            return False

        return True

    @property
    def debug(self) -> bool:
        """Check if connection is in debug mode."""
        loop = self.loop
        if loop is None:
            return False
        return loop.get_debug()

    @property
    def loop_manager(self) -> LoopManager:
        """Get the loop manager associated with this state.

        This property ensures that a :class:`LoopManager` instance is created if it doesn't already exist.

        :return: The loop manager associated with this state.
        :rtype: `LoopManager`
        """

        if self._loop_manager is None:
            self._loop_manager = LoopManager(self)
        return self._loop_manager

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """Get the event loop associated with this state.

        This is the loop that all iTerm2 API calls must run on.
        Prefers the explicitly set _event_loop, falling back to connection.loop.
        """
        return self.loop_manager.loop

    @property
    def on_correct_loop(self) -> bool:
        """Check if the current context is running on the connection's event loop.

        Returns:
            True if currently on the connection's loop, False otherwise.
            Also returns False if there's no running loop or no connection loop.
        """
        return self.loop_manager._on_correct_loop()

    # --------------------------------------------------
    # Public API
    # --------------------------------------------------

    async def exec(self, coro_factory: Coroutine[None, None, T]) -> T:
        """Execute a iTerm2-source function on the state loop.

        Ensures that the function runs on the current state loop so that
        the process doesn't hang.

        .. example::
            .. code-block:: python
                await state.exec(state.session.async_inject(...))

        :param coro_factory: The function to run in :class:`Coroutine` form.
        :type coro_factory: Coroutine[None, None, T]

        :return: The return-type of the function passed.
        :rtype: T
        """
        return await coro_factory

    @overload
    async def get_session_var(self, name: Literal["*", SessionVarEnum.all]) -> dict[SessionVarKey, str]: ...
    @overload
    async def get_session_var(self, name: SessionVariable) -> str: ...
    async def get_session_var(self, name: SessionVariable) -> str | dict[SessionVarKey, str]:
        """Get a session variable."""
        ctx = "session" if not (len(parts := name.split(".")) >= 2 and parts[-2] == "user") else "user"
        return await self.get_variable(ctx=ctx, variable=name)

    @overload
    async def get_window_var(self, name: Literal["*", WindowVarEnum.all]) -> dict[WindowVarKey, str]: ...
    @overload
    async def get_window_var(self, name: WindowVariable) -> str: ...
    async def get_window_var(self, name: WindowVariable) -> str | dict[WindowVarKey, str]:
        """Get a window variable."""
        return await self.get_variable(ctx="window", variable=name)

    @overload
    async def get_tab_var(self, name: Literal["*", TabVarEnum.all]) -> dict[TabVarKey, str]: ...
    @overload
    async def get_tab_var(self, name: TabVariable) -> str: ...
    async def get_tab_var(self, name: TabVariable) -> str | dict[TabVarKey, str]:
        """Get a tab variable."""
        return await self.get_variable(ctx="tab", variable=name)

    @overload
    async def get_global_var(self, name: Literal["*", AppVarEnum.all]) -> dict[AppVarKey, str]: ...
    @overload
    async def get_global_var(self, name: AppVariable) -> str: ...
    async def get_global_var(self, name: AppVariable) -> str | dict[AppVarKey, str]:
        """Get a global variable."""
        return await self.get_variable(ctx="iterm2", variable=name)

    @overload
    async def get_user_var(self, name: Literal["*", UserVarEnum.all]) -> dict[UserVarKey, str]: ...
    @overload
    async def get_user_var(self, name: UserVariable) -> str: ...
    async def get_user_var(self, name: str) -> str | dict[UserVarKey, str]:
        """Get a user variable."""
        return await self.get_variable(ctx="user", variable=name)

    @overload
    async def get_variable(
        self,
        ctx: VariableScope,
        variable: Literal["*", AppVarEnum.all, WindowVarEnum.all, TabVarEnum.all, SessionVarEnum.all, UserVarEnum.all],
    ) -> dict[str, str]: ...
    @overload
    async def get_variable(self, ctx: SessionScope, variable: SessionVariable) -> str: ...
    @overload
    async def get_variable(self, ctx: TabScope, variable: TabVariable) -> str: ...
    @overload
    async def get_variable(self, ctx: WindowScope, variable: WindowVariable) -> str: ...
    @overload
    async def get_variable(self, ctx: AppScope, variable: AppVariable) -> str: ...
    @overload
    async def get_variable(self, ctx: UserScope, variable: UserVariable) -> str: ...
    async def get_variable(self, ctx: VariableScope, variable: Variable) -> str | dict[str, str]:
        """Get a variable from the specified context."""

        target: Tab | Window | Session | App | User
        match ctx:
            case "session":
                target = self.session
            case "tab":
                target = self.tab
            case "window":
                target = self.window
            case "iterm2":
                target = self.app
            case "user":
                target = User(self)
            case _:
                raise ValueError(f"Invalid context: {ctx!r}")

        log.debug(
            f"Getting variable: {f'{ctx}.{variable}' if not isinstance(target, User) else f'{target.display_name(variable)}'}"
        )
        result: str | dict[str, str] = await target.async_get_variable(variable)
        return result

    async def send_escape_sequence(
        self, *sequences: HexCode | str, broadcast: bool = False, timeout: float = 2.0, wait: bool = False
    ) -> bool:
        """Send one or more escape/control sequences to the session.

        Each argument may be a :class:`HexCodeEnum` member, a :obj:`~iterm2_api_wrapper.core.typings.HexCodeKey`,
        or a raw string. Member names are resolved to their underlying control bytes.

        Multiple arguments are concatenated in order, so
        ``send_escape_sequence(HexCode.ESC, "B")`` sends `\\x1bb`.

        :param sequences: :class:`HexCodeEnum` members, :obj:`~iterm2_api_wrapper.core.typings.HexCodeKey` names,
            and/or raw strings.
        :type sequences: `tuple[HexCode | str, ...]`
        :param broadcast: If `False`, suppress broadcast to other sessions.
        :type broadcast: `bool`, optional, default=`False`
        :param timeout: Seconds to wait when ``wait=True``.
        :type timeout: `float`, optional, default=2.0
        :param wait: If `False`, return immediately after writing. If `True`,
            wait for a prompt/command event or terminal content change.
        :type wait: `bool`, optional, default=`False`

        :returns: `True` if written, or if a response/change was detected when waiting.
        :rtype: `bool`
        """
        if not sequences:
            raise ValueError("send_escape_sequence requires at least one sequence")

        payload = "".join(self.HEX.resolve(seq) for seq in sequences)
        suppress = not broadcast

        if wait is False:
            await self.session.async_send_text(payload, suppress_broadcast=suppress)
            return True

        async with PromptMonitor(
            self.connection,
            self.session.session_id,
            [PromptMonitor.Mode.PROMPT, PromptMonitor.Mode.COMMAND_START, PromptMonitor.Mode.COMMAND_END],
            snapshot_provider=self._snapshot,
        ) as monitor:
            before = monitor.initial_snapshot
            await self.session.async_send_text(payload, suppress_broadcast=suppress)

            try:
                event = await asyncio.wait_for(monitor.async_get(include_id=True), timeout=timeout)
                log.debug(f"Prompt/command event detected after sending escape sequence(s): {sequences}: {event}")
                return True
            except TimeoutError:
                after = await monitor.refresh_snapshot()
                if after != before:
                    log.debug(f"No prompt event after escape sequence(s), but terminal contents changed: {sequences}")
                    return True

                log.warning(f"Timed out waiting for terminal response after sending escape sequence(s): {sequences}")
                return False

    async def get_selection(self, *, target_session: Session | None = None, all_sessions: bool = False) -> str:
        target_session = target_session if target_session is not None else self.session
        selection_text: str = await target_session.async_get_selection_text()

        if selection_text:
            return selection_text

        seperator = "\n---\n"
        selection_text_template = "{header}\n{sections}"
        selection_text_header_template = "# Selections Across {total_sessions} iTerm Sessions"
        selection_info_section_template = "\n".join([
            f"{seperator}",
            "## Session {session_idx}\n",
            "<selection>",
            "{session_selection}",
            "</selection>\n",
            "<session_metadata>",
            "- Session Name: {session_name}",
            "- Session ID: {session_id}",
            "- Session Directory: {session_directory}",
            "</session_metadata>",
        ])
        selection_info_sections: list[str] = []

        async for session_idx, (*_, session) in async_enumerate(iTermAPI.iter_sessions(self.app, self.window), 1):
            if session is target_session:
                log.debug("Skipping current session...")
                continue

            session_selection: str = await session.async_get_selection_text()

            if not session_selection:
                continue

            session_id: str = session.session_id
            session_directory: str = await session.async_get_variable("path")
            session_name: str = session.name

            selection_info_section = selection_info_section_template.format(
                session_idx=session_idx,
                session_selection=session_selection,
                session_name=session_name,
                session_id=session_id,
                session_directory=session_directory,
            )

            selection_info_sections.append(selection_info_section)

        if selection_info_sections:
            selection_text_header = selection_text_header_template.format(total_sessions=len(selection_info_sections))
            selection_text_sections = "\n".join(selection_info_sections)
            selection_text = selection_text_template.format(
                header=selection_text_header, sections=selection_text_sections
            )

        return selection_text or "<|==| No selections found ==|>"

    async def get_screenshot(self) -> ScreenshotResult:
        return await screenshot(self)

    @overload
    def broadcast(self, /) -> AbstractAsyncContextManager[None]: ...
    @overload
    def broadcast(
        self, operation: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs
    ) -> Coroutine[Any, Any, T]: ...
    def broadcast(
        self, operation: Callable[P, Awaitable[T]] | None = None, /, *args: P.args, **kwargs: P.kwargs
    ) -> AbstractAsyncContextManager[None] | Coroutine[Any, Any, T]:
        if operation is None:
            return self._broadcast_scope()

        async def run() -> T:
            async with self._broadcast_scope():
                manager = self.loop_manager
                return await manager.run_on(manager.require_loop(), operation, *args, **kwargs)

        return run()

    async def run_command(
        self,
        command: str,
        path: str | None = None,
        suppress_broadcast: bool = True,
        timeout: float = 5.0,
        *,
        on_sent: Callable[[Session], None] | None = None,
    ) -> CommandExecutionResult:
        """Run a command and return its output.

        If provided, on_sent receives the exact session on the iTerm event loop
        after the command has been sent.
        """
        safe_command = re.sub(r"(\r|\n)", lambda m: "\\r" if m.group(1) == "\r" else "\\n", command)

        async def send_and_notify(text: str | MarkedCommand) -> None:
            await self._send_text(text, suppress_broadcast=suppress_broadcast)
            if on_sent is not None:
                on_sent(self.session)

        async with self._run_command_lock:
            current_path = await self.get_session_var("path")
            target_path: AsyncPath | None = None
            if path:
                target_path = await AsyncPath(path).absolute().aexpanduser()

                if not await target_path.ais_dir():
                    raise NotADirectoryError(target_path)

            if target_path is not None and current_path != target_path:
                shell_type = await self.get_session_var("shell")
                signal_result = await Signal(self, shell_type).execute(
                    f"builtin cd -- {shlex.quote(target_path.string())}"
                )
                if signal_result.returncode != 0:
                    detail = signal_result.stderr.strip() or signal_result.stdout.strip() or "no shell error output"
                    raise RuntimeError(
                        f"The target shell rejected the directory change to {target_path!r} "
                        f"(status={signal_result.returncode}): {detail}"
                    )

            shell_integration_enabled = await self._shell_integration_enabled()
            log.debug(
                "✅ Shell integration enabled."
                if shell_integration_enabled is True
                else "⚠️ Shell integration disabled; using synthetic marked command script."
            )

            expected_command = safe_command
            initial_snapshot = await self._snapshot()
            initial_prompt = await self._get_prompt()
            initial_prompt_id = initial_prompt.unique_id if initial_prompt is not None else None

            if shell_integration_enabled is True:
                send_cmd_task = send_and_notify(safe_command)
                execution_status = await self._wait_for_prompt(
                    send_cmd_task,
                    timeout=timeout,
                    expected_command=expected_command,
                    initial_prompt_id=initial_prompt_id,
                )
            else:
                with MarkedCommand(safe_command, command_label=safe_command) as marked:
                    send_cmd_task = send_and_notify(marked)
                    execution_status = await self._wait_for_prompt(
                        send_cmd_task,
                        timeout=timeout,
                        expected_command=expected_command,
                        initial_prompt_id=initial_prompt_id,
                    )

            parse_result = await self._run_parser(execution_status.prompt_id, expected_command, initial_snapshot)
            return CommandExecutionResult(output=parse_result.output, status=execution_status)

    # --------------------------------------------------
    # Shell-Integration-Related Helpers
    # --------------------------------------------------

    async def _get_prompt(self, unique_id: str | None = None) -> Prompt | None:
        """Get prompt history from the session."""
        prompt: Prompt | None = await async_get_prompt(self.connection, self.session.session_id, unique_id)
        return prompt

    async def _wait_for_prompt(
        self,
        coro: Awaitable[None],
        *,
        timeout: float = 5.0,
        expected_command: str | None = None,
        initial_prompt_id: str | None = None,
    ) -> CommandExecutionStatus:
        """Wait for shell-integration prompt events for a command."""
        Mode = PromptMonitor.Mode
        modes = [Mode.COMMAND_START, Mode.COMMAND_END, Mode.PROMPT]

        log.debug(
            "Command monitor initialized",
            {
                "session_id": self.session.session_id,
                "timeout": timeout,
                "expected_command": expected_command,
                "initial_prompt_id": initial_prompt_id,
            },
        )

        async with PromptMonitor(
            self.connection, self.session.session_id, modes, snapshot_provider=self._snapshot
        ) as monitor:
            last_snapshot = monitor.initial_snapshot
            saw_expected_start = expected_command is None
            active_prompt_id: str | None = None
            active_command: str | None = None

            await coro

            while True:
                try:
                    event = await asyncio.wait_for(monitor.async_get(include_id=True), timeout=timeout)
                except TimeoutError:
                    current_snapshot = await monitor.refresh_snapshot()
                    if last_snapshot != current_snapshot:
                        log.debug("Prompt event timed out, but terminal contents changed; continuing wait")
                        last_snapshot = current_snapshot
                        continue

                    log.warning(
                        "Timed out waiting for shell-integration prompt event:",
                        {
                            "expected_command": expected_command,
                            "saw_expected_start": saw_expected_start,
                            "active_command": active_command,
                            "active_prompt_id": active_prompt_id,
                            "initial_prompt_id": initial_prompt_id,
                        },
                        "Preserving shell-integration cache...",
                    )
                    return CommandExecutionStatus(
                        prompt_id=active_prompt_id,
                        command=active_command,
                        exit_code=CommandExecutionStatus.ExitCode.GENERAL_FAILURE,
                        timed_out=True,
                    )

                if event[0] == Mode.PROMPT:
                    prompt_obj = event[1]
                    prompt_id = event[2]
                    active_prompt_id = prompt_id or (prompt_obj.unique_id if prompt_obj is not None else None)
                    log.debug("PROMPT DETECTED: ", {"mode": event[0], "prompt_id": active_prompt_id})
                    continue

                if event[0] == Mode.COMMAND_START:
                    command = event[1]
                    prompt_id = event[2]

                    if expected_command is not None and command.strip() != expected_command.strip():
                        log.debug("Ignoring foreign COMMAND_START (initial text / leftover)", {"command": command})
                        continue

                    saw_expected_start = True
                    active_command = command
                    active_prompt_id = prompt_id or active_prompt_id or initial_prompt_id
                    log.debug("COMMAND STARTED: ", {"mode": event[0], "command": active_command})
                    continue

                if event[0] == Mode.COMMAND_END:
                    raw_exit_code = event[1]
                    event_prompt_id = event[2]
                    prompt_id_is_reliable = saw_expected_start

                    if not saw_expected_start:
                        if expected_command is None:
                            log.debug(
                                "Ignoring COMMAND_END preceding matching COMMAND_START",
                                {
                                    "event_prompt_id": event_prompt_id,
                                    "initial_prompt_id": initial_prompt_id,
                                    "expected_command": expected_command,
                                    "active_command": active_command,
                                    "active_prompt_id": active_prompt_id,
                                },
                            )
                            continue

                        current_snapshot = await monitor.refresh_snapshot()
                        if current_snapshot == last_snapshot:
                            log.debug(
                                "Ignoring COMMAND_END without COMMAND_START and without terminal changes",
                                {
                                    "event_prompt_id": event_prompt_id,
                                    "initial_prompt_id": initial_prompt_id,
                                    "expected_command": expected_command,
                                },
                            )
                            continue

                        last_snapshot = current_snapshot
                        saw_expected_start = True
                        active_command = expected_command
                        active_prompt_id = None
                        prompt_id_is_reliable = False
                        log.debug(
                            "Accepting COMMAND_END without COMMAND_START; prompt id is not reliable, using snapshot fallback",
                            {
                                "event_prompt_id": event_prompt_id,
                                "initial_prompt_id": initial_prompt_id,
                                "expected_command": expected_command,
                            },
                        )

                    exit_code = CommandExecutionStatus.ExitCode.coerce(raw_exit_code)
                    prompt_id = active_prompt_id or event_prompt_id or initial_prompt_id
                    if not prompt_id_is_reliable:
                        prompt_id = None

                    log.debug(
                        "COMMAND FINISHED:",
                        {"mode": event[0].value, "raw_exit_code": raw_exit_code, "known_exit_code": exit_code},
                    )

                    return CommandExecutionStatus(prompt_id=prompt_id, command=active_command, exit_code=exit_code)

    async def _run_parser(
        self, prompt_id: str | None, expected_command: str, initial_snapshot: list[str], *, prompt: Prompt | None = None
    ) -> ParseResult:
        """Return command output for a prompt id, or None when the prompt/range is not usable."""
        updated_prompt = prompt if prompt is not None else await self._get_prompt(prompt_id)
        if updated_prompt is None:
            log.error(
                ":error: Unable to get updated prompt; raising RuntimeError.",
                {"prompt_id": prompt_id, "expected_command": expected_command},
                emoji=True,
            )
            raise RuntimeError("Failed to retrieve prompt after command execution.")

        log.debug(
            (
                "Prompt ID unavailable; parser will use the last known prompt with snapshot fallback support..."
                if prompt_id is None
                else "Prompt ID provided; Extracting results..."
            ),
            {"prompt_id": prompt_id, "expected_command": expected_command},
        )

        # fmt: off
        log.debug(
            "OUPUT RANGE:", updated_prompt.output_range.proto,
            "\nCOMMAND RANGE:", updated_prompt.command_range.proto,
            "\nEXCLUDED SUBRANGES:", updated_prompt.excluded_subranges,
            "\nPROMPT RANGE:", updated_prompt.prompt_range.proto,
            "\nCOMMAND:", updated_prompt.command,
            sep="\n",
        )
        # fmt: on

        async with Parser(self, updated_prompt, expected_command, initial_snapshot=initial_snapshot) as parser:
            parse_result = parser.result

        return parse_result

    async def _shell_integration_enabled(self, allow_autoload: bool = True) -> bool:
        """Return True when prompt-monitor output extraction is usable now."""
        sid = self.session.session_id
        loop = self.loop or asyncio.get_running_loop()

        if (cached := self._si_live_cache.get(sid)) is not None:
            live, checked_at = cached
            if live or (loop.time() - checked_at) < self.SI_DEAD_RECHECK_SECONDS:
                return live

        def cache(live: bool) -> bool:
            self._si_live_cache[sid] = (live, loop.time())
            return live

        last_prompt = await self._get_prompt()

        if last_prompt is None:
            auto_load = self.profile.all_properties.get("Load Shell Integration Automatically", 0)
            if allow_autoload and bool(auto_load):
                return cache(await self._ask_load_shell_integration())
            return cache(False)

        last_command = await self.get_variable("session", "lastCommand")
        username = await self.get_variable("session", "username")
        hostname = await self.get_variable("session", "hostname")

        prompt_state = last_prompt.state
        prompt_ready = prompt_state in {prompt.PromptState.EDITING, prompt.PromptState.UNKNOWN}
        has_identity = _has_session_values(last_command, username, hostname)

        if prompt_ready and has_identity:
            log.debug(
                "Shell integration prompt evidence accepted",
                {"prompt_state": prompt_state, "lastCommand": last_command, "username": username, "hostname": hostname},
            )
            return cache(True)

        strict_snapshot = await self._snapshot(filter_all_empty=True)
        if strict_snapshot and not has_identity:
            log.debug(
                "Shell integration prompt evidence rejected: identity variables are missing",
                {
                    "prompt_state": prompt_state,
                    "lastCommand": last_command,
                    "username": username,
                    "hostname": hostname,
                    "line_count": len(strict_snapshot),
                },
            )
            return cache(False)

        job = await self.get_variable("session", "jobName")
        shell = await self.get_variable("session", "shell")

        if job and shell and job != Path(shell).name:
            log.debug(
                "Shell integration prompt exists, but foreground job is not the shell", {"job": job, "shell": shell}
            )
            return cache(False)

        return cache(await self._probe_shell_integration_live())

    async def _probe_shell_integration_live(self, timeout: float | None = None) -> bool:
        async with PromptMonitor(self.connection, self.session.session_id) as monitor:
            await self._send_text("\r", suppress_broadcast=True, clear_line=False)
            try:
                await asyncio.wait_for(
                    monitor.async_get(mode=PromptMonitor.Mode.PROMPT), timeout or self.SI_PROBE_TIMEOUT
                )
            except TimeoutError:
                return False
            return True

    async def _ask_load_shell_integration(self, path: str | None = None, skip_confirm: bool = False) -> bool:
        user_shell = await self.get_session_var("shell")
        si_path = Path(path or DEFAULT_SHELL_INTEGRATION_PATH.format(shell=user_shell))
        load_si_prompt_response = poly_modal_alert_handler(
            connection=self.connection,
            title="Load Shell Integration Confirmation",
            subtitle="Automatic shell integration loading is enabled, but it doesn't seem to be initialized yet "
            "(prompt retrieval capabilities are unavailable).\nWould you like to load shell integration now?\n",
            window_id=self.window.window_id,
            button_names=["Yes", "No"],
            text_field=("/path/to/.iterm2_shell_integration.{zsh,bash,fish}", str(si_path)),
        )
        should_load_shell_integration: bool = skip_confirm is True

        if skip_confirm is False:
            load_si_prompt_response = await load_si_prompt_response
            should_load_shell_integration = str(load_si_prompt_response.button).lower() == "yes"
            si_path = await AsyncPath(load_si_prompt_response.tf_text or si_path).expanduser().aresolve()

        log.debug(f"{should_load_shell_integration=}")

        if should_load_shell_integration:
            if si_path.exists():
                log.debug(f"Loading shell integration at: {si_path!s}")
                cmd = f"source {shlex.quote(str(si_path))}\r"
                send_cmd_coro = self.session.async_send_text(cmd, suppress_broadcast=True)
                si_load_output = await self._wait_for_prompt(send_cmd_coro)
                log.debug("Shell integration loaded: ", {"prompt_id": si_load_output.prompt_id, "command": cmd})
                return await self._shell_integration_enabled(allow_autoload=False)

            log.warning(f"Unknown shell integration file - '{si_path!s}' does not exist.")

        return False

    # --------------------------------------------------
    # Broadcast Helpers
    # --------------------------------------------------

    @asynccontextmanager
    async def _broadcast_scope(self) -> AsyncGenerator[None]:
        manager = self.loop_manager
        loop = manager.require_loop()
        scope = self._broadcast_on_connection()
        enter = asyncio.create_task(manager.run_on(loop, scope.__aenter__))

        async def close() -> None:
            # Entry may still be installing the domains when its caller is cancelled.
            await enter
            await manager.run_on(loop, scope.__aexit__, None, None, None)

        try:
            await asyncio.shield(enter)
            yield
        finally:
            await wait_for_cleanup(asyncio.create_task(close()))

    @asynccontextmanager
    async def _broadcast_on_connection(self) -> AsyncGenerator[None]:
        if not _broadcast_scope_lock.acquire(blocking=False):
            raise RuntimeError("Another broadcast scope is already active")

        try:
            await self._ensure_state()

            connection = self.connection
            members = [s.session_id async for _, _, s in iTermAPI.iter_sessions(self.app, self.window)]

            if self.session.session_id not in members:
                raise RuntimeError("The target session is missing from the broadcast window")

            if len(members) == 1:
                yield
                return

            original = await async_get_broadcast_domain_ids(connection)
            await async_set_broadcast_domain_ids(connection, (members,))

            try:
                yield
            finally:
                await async_set_broadcast_domain_ids(connection, original)
        finally:
            _broadcast_scope_lock.release()

    # --------------------------------------------------
    # Data Transaction Helpers
    # --------------------------------------------------

    async def _send_text(
        self, command: str | MarkedCommand, suppress_broadcast: bool, *, clear_line: bool = True
    ) -> None:
        """Send a command line, optionally clearing text before and after the inserted command."""
        # CTRL+K deletes leftover auto-paired chars beyond the cursor
        command_text = str(command).removesuffix("\r") + self.HEX.CNTRL_K + "\r"

        if clear_line is True:
            # Clears the line before the command
            command_text = self.HEX.CNTRL_U + command_text

        await self.session.async_send_text(command_text, suppress_broadcast=suppress_broadcast)

    async def _snapshot(self, *, trim_end: bool = True, filter_all_empty: bool = False) -> list[str]:
        """Get a transactionally consistent snapshot of the terminal screen contents."""
        async with Transaction(self.connection):
            line_info = await self.session.async_get_line_info()
            start = line_info.overflow
            total_lines = line_info.scrollback_buffer_height + line_info.mutable_area_height
            contents = await self.session.async_get_contents(first_line=start, number_of_lines=total_lines)

        if trim_end:
            while contents and not contents[-1].string.strip():
                contents.pop()

        return [
            line.string
            for line in contents
            if (filter_all_empty is True and line.string.strip()) or (filter_all_empty is False)
        ]

    def asdict(self) -> dict[str, Any]:
        """Convert iTermState to dictionary."""
        return {
            key: {k: v for k, v in value.__dict__.items()} if hasattr(value, "__dict__") else value
            for key, value in self.__dict__.items()
            if not key.startswith("_")
        }
