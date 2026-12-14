"""Launch arguments, session environment ordering, and sync after exit."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from itmux.config import ConfigManager
from itmux.exceptions import ITerm2Error
from itmux.iterm2.bridge import ITerm2Bridge
from itmux.models import ProjectConfig, WindowConfig
from itmux.orchestrator import ProjectOrchestrator


@pytest.mark.asyncio
async def test_add_passes_environment_and_cwd_before_launch(mock_config_manager, mock_iterm2_bridge, tmp_path):
    project = ProjectConfig(name="project", cwd=tmp_path, environments={"MY_KEY": "value;"})
    mock_config_manager.get_project.return_value = project
    events = []
    mock_iterm2_bridge.add_window.side_effect = lambda *a, **kw: events.append("window")
    orchestrator = ProjectOrchestrator(mock_config_manager, mock_iterm2_bridge)
    orchestrator.sync = AsyncMock()
    with patch("itmux.orchestrator.apply_session_environments", side_effect=lambda *a, **kw: events.append("env")) as apply:
        await orchestrator.add("project", "window", command=("echo", ""), launch="exec")
    assert events == ["env", "window"]
    apply.assert_called_once_with("project", {"MY_KEY": "value;"}, strict=True)
    mock_iterm2_bridge.add_window.assert_awaited_once_with(
        "project", "window", cwd=tmp_path, command=("echo", ""), launch="exec"
    )
    orchestrator.sync.assert_awaited_once_with("project")


@pytest.mark.asyncio
async def test_sync_after_disappearance_does_not_register_gone_window(mock_config_manager, mock_iterm2_bridge):
    mock_config_manager.get_project.return_value = ProjectConfig(
        name="project", tmux_windows=[WindowConfig(name="existing")]
    )
    mock_iterm2_bridge.add_window.return_value = None
    window = MagicMock()
    window.async_get_variable = AsyncMock(return_value="existing")
    mock_iterm2_bridge.find_windows_by_tmux_session.return_value = [(window, "1", "0")]
    mock_iterm2_bridge.window_manager.tag_window = AsyncMock()
    orchestrator = ProjectOrchestrator(mock_config_manager, mock_iterm2_bridge)
    with patch("itmux.orchestrator.apply_session_environments"), \
         patch.object(orchestrator, "_tmux_has_session", return_value=True), \
         patch.object(orchestrator, "_save_tmux_resurrect"):
        await orchestrator.add("project", "gone", command=("true",))
    configs = mock_config_manager.update_project.call_args.args[1]
    assert [window.name for window in configs] == ["existing"]


@pytest.mark.asyncio
async def test_invalid_exec_command_has_no_side_effects(mock_config_manager, mock_iterm2_bridge):
    orchestrator = ProjectOrchestrator(mock_config_manager, mock_iterm2_bridge)
    orchestrator._ensure_project_open_for_add = AsyncMock()
    orchestrator.sync = AsyncMock()
    with patch("itmux.orchestrator.apply_session_environments") as apply:
        with pytest.raises(ValueError, match="use ./-tool or an absolute path"):
            await orchestrator.add("project", "window", command=("-tool", "-arg"), launch="exec")
    orchestrator._ensure_project_open_for_add.assert_not_awaited()
    apply.assert_not_called()
    mock_iterm2_bridge.add_window.assert_not_awaited()
    orchestrator.sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_launch_environment_failure_aborts_creation_and_releases_lock(tmp_path):
    path = tmp_path / "config.json"
    manager = ConfigManager(path)
    manager.create_project("project")
    bridge = MagicMock()
    bridge.get_tmux_connection = AsyncMock(return_value=object())
    bridge.add_window = AsyncMock()
    orchestrator = ProjectOrchestrator(manager, bridge)
    orchestrator.sync = AsyncMock()
    with patch("itmux.orchestrator.apply_session_environments", side_effect=ITerm2Error("env failed")):
        with pytest.raises(ITerm2Error, match="env failed"):
            await orchestrator.add("project", "window", command=("true",))
    bridge.add_window.assert_not_awaited()
    orchestrator.sync.assert_not_awaited()
    async with ConfigManager(path).async_transaction(timeout=.3):
        pass


@pytest.mark.asyncio
async def test_cancel_during_launch_releases_lock_and_does_not_sync(tmp_path):
    path = tmp_path / "config.json"
    manager = ConfigManager(path)
    manager.create_project("project")
    bridge = MagicMock()
    bridge.get_tmux_connection = AsyncMock(return_value=object())
    entered = asyncio.Event()
    async def add_window(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    bridge.add_window = AsyncMock(side_effect=add_window)
    orchestrator = ProjectOrchestrator(manager, bridge)
    orchestrator.sync = AsyncMock()
    with patch("itmux.orchestrator.apply_session_environments"):
        task = asyncio.create_task(orchestrator.add("project", "window", command=("true",)))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    orchestrator.sync.assert_not_awaited()
    async with ConfigManager(path).async_transaction(timeout=.3):
        pass


@pytest.mark.asyncio
async def test_real_add_serializes_both_hooks_through_launch(tmp_path):
    path = tmp_path / "config.json"
    ConfigManager(path).create_project("project", [WindowConfig(name="existing")])
    bridge = ITerm2Bridge(AsyncMock(), MagicMock())
    connection = MagicMock()
    bridge.get_tmux_connection = AsyncMock(return_value=connection)
    existing = MagicMock()
    existing.async_get_variable = AsyncMock(return_value="existing")
    created = MagicMock()
    created.current_tab = MagicMock(tmux_window_id="2")
    created.window_id = "i-2"
    created.async_activate = AsyncMock(side_effect=RuntimeError("closed"))
    bridge.window_manager.tag_window = AsyncMock()
    bridge.find_windows_by_tmux_session = AsyncMock(return_value=[(existing, "1", "0")])
    hooks = []
    events = []

    def instance():
        orchestrator = ProjectOrchestrator(ConfigManager(path), bridge)
        orchestrator._tmux_has_session = MagicMock(return_value=True)
        orchestrator._save_tmux_resurrect = MagicMock()
        return orchestrator

    main, creation_hook, exit_hook = instance(), instance(), instance()

    async def create_window():
        hooks.append(asyncio.create_task(creation_hook.sync("project")))
        await asyncio.sleep(.1)
        assert not hooks[0].done()
        events.append("creation hook waited")
        return created

    async def send(command):
        if "respawn-pane" in command:
            hooks.append(asyncio.create_task(exit_hook.sync("project")))
            await asyncio.sleep(.1)
            assert not hooks[1].done()
            events.append("exit hook waited")
        if command.startswith("list-windows"):
            return "@1\n"
        return ""

    connection.async_create_window = AsyncMock(side_effect=create_window)
    connection.async_send_command = AsyncMock(side_effect=send)
    with patch("itmux.orchestrator.apply_session_environments"):
        await asyncio.wait_for(main.add("project", "temporary", command=("true",)), timeout=3)
        await asyncio.wait_for(asyncio.gather(*hooks), timeout=3)
    assert events == ["creation hook waited", "exit hook waited"]
    assert [w.name for w in ConfigManager(path).get_project("project").tmux_windows] == ["existing"]
