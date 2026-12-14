"""Launch arguments, session environment ordering, and sync after exit."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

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
    with patch("itmux.orchestrator.apply_session_environments", side_effect=lambda *a: events.append("env")) as apply:
        await orchestrator.add("project", "window", command=("echo", ""), launch="exec")
    assert events == ["env", "window"]
    apply.assert_called_once_with("project", {"MY_KEY": "value;"})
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
