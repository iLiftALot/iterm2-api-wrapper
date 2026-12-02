from __future__ import annotations

import asyncio
import sys
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import typer

from iterm2_api_wrapper import cli
from iterm2_api_wrapper.core.typings import CommandExecutionResult, HexCodeEnum
from iterm2_api_wrapper.utils.async_path import AsyncPath


if TYPE_CHECKING:
    from typer import Context

    from iterm2_api_wrapper.state import iTermState
else:
    Context = iTermState = object


def as_ctx(ctx: object) -> Context:
    return cast(Context, ctx)


def as_state(state: object) -> iTermState:
    return cast(iTermState, state)


def test_kwarg_conversion_splits_args_and_key_value_pairs() -> None:
    args, kwargs = cli.kwarg_conversion(("plain", "name=Alice", "path=/tmp/a=b"))

    assert args == ("plain",)
    assert kwargs == {"name": "Alice", "path": "/tmp/a=b"}


def test_cli_boolean_coercion_accepts_known_values_and_rejects_unknown_values() -> None:
    assert cli._coerce_cli_bool(True) is True
    assert cli._coerce_cli_bool("YES") is True
    assert cli._coerce_cli_bool("off") is False

    with pytest.raises(ValueError, match="Expected a boolean value"):
        cli._coerce_cli_bool("sometimes")


def test_variable_values_for_scope_falls_back_when_dynamic_probe_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    cli._SCOPE_VARIABLE_CACHE.clear()
    monkeypatch.setattr(
        cli, "_static_variable_values_for_scope", lambda scope: [(f"{scope}.fallback", f"{scope} fallback variable")]
    )

    def fail_create_client(**kwargs: Any) -> object:
        raise RuntimeError("offline")

    monkeypatch.setattr(cli, "create_iterm_client", fail_create_client)

    assert cli._variable_values_for_scope("session") == [("session.fallback", "session fallback variable")]


def test_func_to_args_completion_returns_remaining_function_parameters() -> None:
    ctx = as_ctx(SimpleNamespace(params={"func_name": "send_command", "args": ("command='",)}))

    completions = cli.func_to_args_completion("pa", ctx)

    assert ("path='", "path: 'str | None' = None (positional or keyword)") in completions
    assert cli.func_to_args_completion("", as_ctx(SimpleNamespace(params={"func_name": "missing"}))) == []


def test_function_name_completion_includes_hex_command() -> None:
    assert ("send_hex_codes", "Send HexCodeEnum control or escape sequence members") in cli.function_name_completion(
        "send"
    )


def test_get_variable_completion_returns_scopes_before_scope_is_known() -> None:
    ctx = as_ctx(SimpleNamespace(params={"func_name": "get_variable", "args": ()}))

    completions = cli.func_to_args_completion("s", ctx)

    assert completions == [("session", "Variables for the active session")]


def test_get_variable_completion_returns_variables_for_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli,
        "_variable_values_for_scope",
        lambda scope, *, refresh=False: [
            ("gitBranch", "Current Git branch"),
            ("gitRepo", "Current Git repository"),
            ("home", "Home directory"),
        ],
    )
    ctx = as_ctx(SimpleNamespace(params={"func_name": "get_variable", "args": ("user",)}))

    completions = cli.func_to_args_completion("git", ctx)

    assert completions == [("gitBranch", "Current Git branch"), ("gitRepo", "Current Git repository")]


def test_get_variable_completion_supports_keyword_style(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli,
        "_variable_values_for_scope",
        lambda scope, *, refresh=False: [("path", "Current path"), ("profileName", "Current profile name")],
    )
    ctx = as_ctx(SimpleNamespace(params={"func_name": "get_variable", "args": ("scope=session",)}))

    completions = cli.func_to_args_completion("variable=p", ctx)

    assert completions == [("variable=path", "Current path"), ("variable=profileName", "Current profile name")]


def test_send_hex_codes_completion_uses_hex_code_enum_members() -> None:
    ctx = as_ctx(SimpleNamespace(params={"func_name": "send_hex_codes", "args": ()}))

    completions = cli.func_to_args_completion("CNTRL_", ctx)

    assert ("CNTRL_C", f"Hex code {HexCodeEnum.CNTRL_C.value!r}") in completions
    assert ("CNTRL_U", f"Hex code {HexCodeEnum.CNTRL_U.value!r}") in completions


def test_variable_values_for_scope_suppresses_completion_probe_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class FakeClient:
        loop = "loop"

        def __enter__(self) -> FakeClient:
            print("noisy setup stdout")
            return self

        def __exit__(self, *args: object) -> None:
            print("noisy teardown stdout")

        def get_state(self) -> object:
            return SimpleNamespace(get_variable=lambda scope, variable: "coroutine")

    monkeypatch.setattr(cli, "create_iterm_client", lambda **kwargs: FakeClient())
    monkeypatch.setattr(cli, "run_coro", lambda coro, event_loop: {"user.gitBranch": "main"})
    cli._SCOPE_VARIABLE_CACHE.clear()

    assert cli._variable_values_for_scope("user", refresh=True) == [
        ("user.gitBranch", "'user' variable 'user.gitBranch'")
    ]
    captured = capsys.readouterr()
    assert "noisy setup stdout" not in captured.out
    assert "noisy teardown stdout" not in captured.out


def test_run_coro_executes_on_supplied_loop() -> None:
    async def scenario() -> str:
        return "done"

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    try:
        assert cli.run_coro(scenario(), loop) == "done"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def test_profiles_completion_filters_profile_names(monkeypatch: pytest.MonkeyPatch) -> None:
    profiles = [
        SimpleNamespace(name="Default", guid="1"),
        SimpleNamespace(name="Dev", guid="2"),
        SimpleNamespace(name=None, guid="3"),
    ]
    monkeypatch.setattr(cli, "run_until_complete", lambda fn: profiles)

    assert cli.profiles_completion("De", as_ctx(SimpleNamespace())) == [
        ("Default", "Profile: Default (1)"),
        ("Dev", "Profile: Dev (2)"),
    ]


def test_default_profile_name_uses_wrapper_and_rejects_missing_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def run_default_profile(fn: object) -> object:
        assert fn is cli.PartialProfile.async_get_default
        return SimpleNamespace(name="Default")

    monkeypatch.setattr(cli, "run_until_complete", run_default_profile)
    assert cli._default_profile_name() == "Default"

    monkeypatch.setattr(cli, "run_until_complete", lambda fn: SimpleNamespace(name=None))
    with pytest.raises(RuntimeError, match="default profile does not have a name"):
        cli._default_profile_name()


def test_send_command_uses_default_command_and_resolves_path() -> None:
    class FakeState:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def run_command(self, command: str, **kwargs: Any) -> CommandExecutionResult:
            self.calls.append({"command": command, **kwargs})
            return CommandExecutionResult(output="output", status=None)

    async def scenario() -> None:
        state = FakeState()
        result = await cli.send_command(as_state(state), command=None, path=".", timeout=2)

        assert result == CommandExecutionResult(output="output", status=None)
        assert state.calls == [
            {
                "command": "echo 'Hello from iTerm2 API Wrapper!'",
                "path": str(await AsyncPath(".").expanduser().aresolve()),
                "suppress_broadcast": True,
                "timeout": 2.0,
            }
        ]

    asyncio.run(scenario())


def test_send_hex_codes_delegates_to_state_escape_sequence() -> None:
    class FakeState:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send_escape_sequence(self, *sequences: str, **kwargs: Any) -> bool:
            self.calls.append({"sequences": sequences, **kwargs})
            return True

    async def scenario() -> None:
        state = FakeState()
        result = await cli.send_hex_codes(
            as_state(state), "CNTRL_C", "ESCAPE_B", broadcast="true", timeout="3.5", wait="yes"
        )

        assert result is True
        assert state.calls == [{"sequences": ("CNTRL_C", "ESCAPE_B"), "broadcast": True, "timeout": 3.5, "wait": True}]

    asyncio.run(scenario())


def test_show_capabilities_collects_support_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        fake_capabilities = SimpleNamespace(
            supports_foo=lambda connection: True,
            supports_bar=lambda connection: False,
            unrelated=lambda connection: True,
        )
        import iterm2

        monkeypatch.setitem(sys.modules, "iterm2.capabilities", fake_capabilities)
        monkeypatch.setattr(iterm2, "capabilities", fake_capabilities, raising=False)
        monkeypatch.setattr(cli.log, "info", lambda *args, **kwargs: None)

        result = await cli.show_capabilities(as_state(SimpleNamespace(connection="connection")))

        assert result == {"supports_bar": False, "supports_foo": True}

    asyncio.run(scenario())


def test_alert_cli_helpers_delegate_to_alert_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        state = as_state(
            SimpleNamespace(
                connection="connection",
                window=SimpleNamespace(window_id="window"),
                profile=SimpleNamespace(name="Default"),
            )
        )

        async def fake_alert_handler(**kwargs: Any) -> int:
            return 1000

        async def fake_text_handler(**kwargs: Any) -> str:
            return "typed"

        async def fake_poly_handler(**kwargs: Any) -> dict[str, Any]:
            return {"button": "OK"}

        monkeypatch.setattr(cli, "alert_handler", fake_alert_handler)
        monkeypatch.setattr(cli, "text_input_alert_handler", fake_text_handler)
        monkeypatch.setattr(cli, "poly_modal_alert_handler", fake_poly_handler)
        monkeypatch.setattr(cli.log, "info", lambda *args, **kwargs: None)

        assert await cli.test_alerts(state) == 1000
        assert await cli.test_text_input_alert(state) == "typed"
        assert await cli.test_poly_modal_alert(state) == {"button": "OK"}
        assert await cli.test_all_alerts(state) == (1000, "typed", {"button": "OK"})

    asyncio.run(scenario())


def test_main_rejects_unknown_function(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.log, "info", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.log, "error", lambda *args, **kwargs: None)

    with pytest.raises(typer.Exit) as exc:
        cli.main("missing", [], new_tab=False, profile_name="Default", debug=False)

    assert exc.value.exit_code == 1


def test_main_dispatches_selected_function(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class FakeClient:
        loop = "loop"

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get_state(self) -> str:
            return "state"

    async def fake_send_command(state: str, command: str) -> str:
        return f"{state}:{command}"

    def fake_create_client(**kwargs: Any) -> FakeClient:
        calls.append(kwargs)
        return FakeClient()

    def fake_run_coro(coro: Any, event_loop: object) -> str:
        assert event_loop == "loop"
        try:
            coro.close()
        except AttributeError:
            pass
        return "output"

    monkeypatch.setattr(cli, "send_command", fake_send_command)
    monkeypatch.setattr(cli, "create_iterm_client", fake_create_client)
    monkeypatch.setattr(cli, "run_coro", fake_run_coro)
    monkeypatch.setattr(cli.log, "info", lambda *args, **kwargs: None)

    cli.main("send_command", ["echo hi"], new_tab=True, profile_name="Default", debug=True)

    assert calls == [
        {"timeout": None, "debug": True, "new_tab": True, "activate": False, "dedicated_profile_name": "Default"}
    ]


def test_main_dispatches_send_hex_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeClient:
        loop = "loop"

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get_state(self) -> str:
            return "state"

    async def fake_send_hex_codes(state: str, *sequences: str) -> str:
        return f"{state}:{','.join(sequences)}"

    def fake_run_coro(coro: Any, event_loop: object) -> str:
        assert event_loop == "loop"
        try:
            coro.close()
        except AttributeError:
            pass
        return "output"

    monkeypatch.setattr(cli, "send_hex_codes", fake_send_hex_codes)
    monkeypatch.setattr(cli, "create_iterm_client", lambda **kwargs: FakeClient())
    monkeypatch.setattr(cli, "run_coro", fake_run_coro)
    monkeypatch.setattr(cli.log, "info", lambda *args, **kwargs: None)

    cli.main("send_hex_codes", ["CNTRL_C"], new_tab=False, profile_name="Default", debug=False)
