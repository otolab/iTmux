"""CLI parsing, launch construction, and short-lived window handling."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from itmux.cli import main
from itmux.exceptions import ITerm2Error
from itmux.iterm2.bridge import ITerm2Bridge
from itmux.tmux.cwd import launch_respawn_pane_command


@pytest.mark.parametrize(
    ("args", "project", "window", "launch", "command"),
    [
        (["--", "echo"], None, None, "direct", ("echo",)),
        (["proj", "--", "echo", "", "--help"], "proj", None, "direct", ("echo", "", "--help")),
        (["proj", "win", "--launch", "exec", "--", "x", "--", "-a"], "proj", "win", "exec", ("x", "--", "-a")),
        (["--launch", "shell", "--", "-cmd"], None, None, "shell", ("-cmd",)),
    ],
)
def test_cli_command_is_split_before_click(args, project, window, launch, command):
    orchestrator = AsyncMock()
    with patch("itmux.cli.get_orchestrator", AsyncMock(return_value=orchestrator)):
        result = CliRunner().invoke(main, ["add", *args])
    assert result.exit_code == 0, result.output
    orchestrator.add.assert_awaited_once_with(project, window, command=command, launch=launch)


@pytest.mark.parametrize("args", [["--"], ["--", ""], ["--launch", "nope", "--", "cmd"], ["p", "w", "extra"]])
def test_cli_rejects_invalid_inputs_before_connecting(args):
    with patch("itmux.cli.get_orchestrator", AsyncMock()) as connect:
        result = CliRunner().invoke(main, ["add", *args])
    assert result.exit_code == 2
    connect.assert_not_called()


def test_exec_rejects_dash_command_before_connecting():
    with patch("itmux.cli.get_orchestrator", AsyncMock()) as connect:
        result = CliRunner().invoke(main, ["add", "--launch", "exec", "--", "-tool", "-arg"])
    assert result.exit_code == 2
    assert "./-tool" in result.output and "absolute path" in result.output
    connect.assert_not_called()


@pytest.mark.parametrize("mode", ["direct", "shell"])
def test_dash_command_is_allowed_in_other_modes(mode):
    orchestrator = AsyncMock()
    with patch("itmux.cli.get_orchestrator", AsyncMock(return_value=orchestrator)):
        result = CliRunner().invoke(main, ["add", "--launch", mode, "--", "-tool", "-arg"])
    assert result.exit_code == 0, result.output
    orchestrator.add.assert_awaited_once_with(None, None, command=("-tool", "-arg"), launch=mode)
    assert launch_respawn_pane_command("1", None, ("-tool", "-arg"), mode)


@pytest.mark.parametrize("command", [("./-tool", "-arg"), ("/tmp/-tool", "-arg"), ("tool", "-arg")])
def test_exec_accepts_paths_and_dash_arguments(command):
    orchestrator = AsyncMock()
    with patch("itmux.cli.get_orchestrator", AsyncMock(return_value=orchestrator)):
        result = CliRunner().invoke(main, ["add", "--launch", "exec", "--", *command])
    assert result.exit_code == 0, result.output
    orchestrator.add.assert_awaited_once_with(None, None, command=command, launch="exec")
    assert launch_respawn_pane_command("1", None, command, "exec")


def test_builder_rejects_dash_exec_command():
    with pytest.raises(ValueError, match="use ./-tool or an absolute path"):
        launch_respawn_pane_command("1", None, ("-tool",), "exec")


def test_help_describes_modes_and_exit_behavior():
    result = CliRunner().invoke(main, ["add", "--help"])
    assert result.exit_code == 0
    for text in ("direct", "exec", "shell", "closes on exit", "leaves a login shell", "./-tool", "absolute path"):
        assert text in result.output


def test_direct_single_requires_usable_python():
    with patch("itmux.tmux.cwd.sys.executable", "/not/a/python"):
        with pytest.raises(ValueError, match="Python executable"):
            launch_respawn_pane_command("1", None, ("true",), "direct")


def make_bridge():
    bridge = ITerm2Bridge(AsyncMock(), MagicMock())
    connection = AsyncMock()
    window = AsyncMock()
    window.window_id = "i-1"
    window.current_tab = MagicMock(tmux_window_id="42")
    connection.async_create_window.return_value = window
    bridge.get_tmux_connection = AsyncMock(return_value=connection)
    bridge.window_manager.tag_window = AsyncMock()
    return bridge, connection, window


@pytest.mark.asyncio
async def test_bridge_rejects_invalid_exec_before_window_creation():
    bridge, connection, _ = make_bridge()
    with pytest.raises(ITerm2Error, match="./-tool"):
        await bridge.add_window("p", "w", command=("-tool",), launch="exec")
    connection.async_create_window.assert_not_awaited()
    connection.async_send_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_command_uses_respawn_without_pty(tmp_path):
    bridge, connection, window = make_bridge()
    result = await bridge.add_window("p", "w", cwd=tmp_path, command=("cmd", "arg"))
    assert result == "i-1"
    calls = [call.args[0] for call in connection.async_send_command.await_args_list]
    assert calls[0] == "set-option -p -t @42 remain-on-exit off"
    assert '"respawn-pane"' in calls[1]
    window.current_tab.current_session.async_send_text.assert_not_called()
    bridge.window_manager.tag_window.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["activate", "tag"])
async def test_disappeared_window_is_not_tagged_again_and_other_errors_propagate(phase):
    bridge, connection, window = make_bridge()
    if phase == "activate":
        window.async_activate.side_effect = RuntimeError("gone")
    else:
        bridge.window_manager.tag_window.side_effect = RuntimeError("gone")
    connection.async_send_command.side_effect = ["", "", "@99\n"]
    assert await bridge.add_window("p", "w", command=("true",)) is None
    assert connection.async_send_command.await_count == 3
    if phase == "activate":
        bridge.window_manager.tag_window.assert_not_awaited()

    bridge, connection, window = make_bridge()
    window.async_activate.side_effect = RuntimeError("API failure")
    connection.async_send_command.side_effect = ["", "", "@42\n"]
    with pytest.raises(ITerm2Error, match="API failure"):
        await bridge.add_window("p", "w", command=("true",))


@pytest.mark.asyncio
@pytest.mark.parametrize("listing", ["unexpected error", "@42\ninvalid", "@99\n@99", "@:bad"])
async def test_malformed_disappearance_listing_is_not_hidden(listing):
    bridge, connection, window = make_bridge()
    window.async_activate.side_effect = RuntimeError("activation failed")
    connection.async_send_command.side_effect = ["", "", listing]
    with pytest.raises(ITerm2Error, match="Invalid tmux window listing"):
        await bridge.add_window("p", "w", command=("true",))


@pytest.mark.asyncio
async def test_disappearance_query_failure_is_not_hidden():
    bridge, connection, window = make_bridge()
    window.async_activate.side_effect = RuntimeError("activation failed")
    connection.async_send_command.side_effect = ["", "", RuntimeError("listing failed")]
    with pytest.raises(ITerm2Error, match="listing failed"):
        await bridge.add_window("p", "w", command=("true",))


@pytest.mark.asyncio
async def test_disappearance_uses_id_saved_before_respawn():
    bridge, connection, window = make_bridge()
    async def activate():
        window.current_tab = None
        raise RuntimeError("window disappeared")
    window.async_activate.side_effect = activate
    connection.async_send_command.side_effect = ["", "", "@99\n"]
    assert await bridge.add_window("p", "w", command=("true",)) is None


@pytest.mark.asyncio
async def test_respawn_failure_is_not_hidden():
    bridge, connection, window = make_bridge()
    connection.async_send_command.side_effect = ["", RuntimeError("respawn failed")]
    with pytest.raises(ITerm2Error, match="respawn failed"):
        await bridge.add_window("p", "w", command=("true",))
    window.async_activate.assert_not_awaited()
    assert connection.async_send_command.await_count == 2


@pytest.mark.asyncio
async def test_pane_option_failure_is_not_hidden():
    bridge, connection, window = make_bridge()
    connection.async_send_command.side_effect = RuntimeError("set option failed")
    with pytest.raises(ITerm2Error, match="set option failed"):
        await bridge.add_window("p", "w", command=("true",))
    window.async_activate.assert_not_awaited()
    assert connection.async_send_command.await_count == 1


@pytest.mark.asyncio
async def test_create_failure_is_not_hidden():
    bridge, connection, _ = make_bridge()
    connection.async_create_window.side_effect = RuntimeError("create failed")
    with pytest.raises(ITerm2Error, match="create failed"):
        await bridge.add_window("p", "w", command=("true",))
    connection.async_send_command.assert_not_awaited()
