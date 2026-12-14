"""Concurrency and failure coverage for the shared configuration transaction."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

from filelock import Timeout
import pytest

from itmux.config import ConfigManager
from itmux.exceptions import ITerm2Error
from itmux.models import WindowConfig
from itmux.orchestrator import ProjectOrchestrator


def window_names(manager, project):
    return [w.name for w in manager.get_project(project).tmux_windows]


def test_stale_caches_and_different_project_writers_preserve_updates(tmp_path):
    path = tmp_path / "config.json"
    original = ConfigManager(path)
    original.create_project("a")
    original.create_project("b")
    first, second = ConfigManager(path), ConfigManager(path)
    first.load()
    second.load()
    first.update_project("a", [WindowConfig(name="one")])
    second.set_project_cwd("b", tmp_path)
    result = ConfigManager(path)
    assert window_names(result, "a") == ["one"]
    assert result.get_project("b").cwd == tmp_path.resolve()


def test_processes_serialize_snapshot_and_read_latest(tmp_path):
    path = tmp_path / "config.json"
    ready, release, finished = (tmp_path / name for name in ("ready", "release", "finished"))
    code = r'''
import sys,time
from pathlib import Path
from itmux.config import ConfigManager
from itmux.models import WindowConfig
path,ready,release,finished=map(Path,sys.argv[1:5])
with ConfigManager(path).transaction() as tx:
    tx.create_project("one", [WindowConfig(name="window")])
    ready.touch()
    deadline=time.monotonic()+10
    while not release.exists():
        if time.monotonic()>deadline: raise RuntimeError("release timed out")
        time.sleep(.02)
finished.touch()
'''
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
    process = subprocess.Popen([sys.executable, "-c", code, str(path), str(ready), str(release), str(finished)], env=env)
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert ready.exists(), "writer did not acquire lock"
        code2 = r'''
import sys
from pathlib import Path
from itmux.config import ConfigManager
path,started,done=map(Path,sys.argv[1:])
started.touch()
ConfigManager(path).create_project("two")
done.touch()
'''
        second_started = tmp_path / "second-started"
        second_done = tmp_path / "second"
        second = subprocess.Popen([sys.executable, "-c", code2, str(path), str(second_started), str(second_done)], env=env)
        try:
            deadline = time.monotonic() + 5
            while not second_started.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            assert second_started.exists(), "second writer did not start"
            time.sleep(.15)
            assert not second_done.exists()
            release.touch()
            assert process.wait(timeout=5) == 0
            assert second.wait(timeout=5) == 0
            assert finished.exists() and second_done.exists()
            assert set(ConfigManager(path).list_projects()) == {"one", "two"}
        finally:
            if second.poll() is None:
                second.kill()
                second.wait(timeout=5)
    finally:
        release.touch()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.asyncio
async def test_wait_is_nonblocking_and_cancelled_waiter_never_owns_lock(tmp_path):
    path = tmp_path / "config.json"
    first, second = ConfigManager(path), ConfigManager(path)
    acquired = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with first.async_transaction() as tx:
            tx.create_project("first")
            acquired.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await acquired.wait()
    async def wait_for_lock():
        async with second.async_transaction():
            pytest.fail("cancelled waiter must not acquire")
    waiter = asyncio.create_task(wait_for_lock())
    await asyncio.sleep(.12)
    assert not waiter.done()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    await task
    async with second.async_transaction(timeout=.3) as tx:
        tx.create_project("second")
    assert set(ConfigManager(path).list_projects()) == {"first", "second"}


@pytest.mark.asyncio
async def test_timeout_exception_and_cancel_during_transaction_release_lock(tmp_path):
    path = tmp_path / "config.json"
    first, second = ConfigManager(path), ConfigManager(path)
    async with first.async_transaction() as tx:
        tx.create_project("saved")
        with pytest.raises(Timeout):
            async with second.async_transaction(timeout=.05):
                pass
        # Synchronous access from a different task must not block the loop.
        with pytest.raises(Timeout):
            second.create_project("blocked")
    with pytest.raises(RuntimeError):
        async with first.async_transaction() as tx:
            tx.create_project("rolled-back")
            raise RuntimeError("failure")
    entered = asyncio.Event()
    async def cancelled_holder():
        async with first.async_transaction() as tx:
            tx.create_project("cancelled")
            entered.set()
            await asyncio.Event().wait()
    task = asyncio.create_task(cancelled_holder())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with second.async_transaction(timeout=.3) as tx:
        tx.create_project("after")
    assert set(ConfigManager(path).list_projects()) == {"saved", "after"}


@pytest.mark.asyncio
async def test_real_add_and_hook_syncs_do_not_restore_exited_window(tmp_path):
    path = tmp_path / "config.json"
    ConfigManager(path).create_project("project", [WindowConfig(name="existing")])
    old_hook_ready = asyncio.Event()
    release_old_hook = asyncio.Event()
    phases = []

    class Window:
        def __init__(self, name):
            self.name = name
        async def async_get_variable(self, _):
            return self.name

    existing, new = Window("existing"), Window("temporary")
    live = [existing]
    bridge = MagicMock()
    bridge.get_tmux_connection = AsyncMock(return_value=object())
    bridge.find_windows_by_tmux_session = AsyncMock(
        side_effect=lambda _: [(w, str(i + 1), str(i)) for i, w in enumerate(live)]
    )
    async def tag_window(window, project, name):
        window.name = name
        if window is new and asyncio.current_task().get_name() == "creation-hook":
            phases.append("creation snapshot")
            old_hook_ready.set()
            await release_old_hook.wait()
    bridge.window_manager.tag_window = AsyncMock(side_effect=tag_window)

    def orchestrator():
        instance = ProjectOrchestrator(ConfigManager(path), bridge)
        instance._tmux_has_session = MagicMock(return_value=True)
        instance._save_tmux_resurrect = MagicMock()
        return instance
    main, creation_hook, exit_hook = orchestrator(), orchestrator(), orchestrator()
    hook_tasks = []

    async def add_window(*args, **kwargs):
        live.append(new)
        old = asyncio.create_task(creation_hook.sync("project"), name="creation-hook")
        hook_tasks.append(old)
        await old_hook_ready.wait()
        live.remove(new)
        after = asyncio.create_task(exit_hook.sync("project"), name="exit-hook")
        hook_tasks.append(after)
        await asyncio.sleep(.1)
        assert not after.done(), "exit hook must wait for older snapshot's lock"
        phases.append("exit hook waited")
        release_old_hook.set()
        return "window-id"

    bridge.add_window = AsyncMock(side_effect=add_window)
    with patch("itmux.orchestrator.apply_session_environments"):
        await main.add("project", "temporary")
        await asyncio.gather(*hook_tasks)
    assert phases == ["creation snapshot", "exit hook waited"]
    assert window_names(ConfigManager(path), "project") == ["existing"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["connection", "list", "tag", "session"])
async def test_sync_failures_do_not_write_and_release_lock(tmp_path, failure):
    path = tmp_path / "config.json"
    ConfigManager(path).create_project("project", [WindowConfig(name="preserved")])
    bridge = MagicMock()
    bridge.get_tmux_connection = AsyncMock(return_value=object())
    window = MagicMock()
    window.async_get_variable = AsyncMock(return_value="new")
    bridge.find_windows_by_tmux_session = AsyncMock(return_value=[(window, "1", "0")])
    bridge.window_manager.tag_window = AsyncMock()
    orchestrator = ProjectOrchestrator(ConfigManager(path), bridge)
    orchestrator._save_tmux_resurrect = MagicMock()
    if failure == "session":
        orchestrator._tmux_has_session = MagicMock(side_effect=ITerm2Error("connection failed"))
    else:
        orchestrator._tmux_has_session = MagicMock(return_value=True)
        if failure == "connection":
            bridge.get_tmux_connection.side_effect = ITerm2Error("connection failed")
        elif failure == "list":
            bridge.find_windows_by_tmux_session.side_effect = ITerm2Error("list failed")
        else:
            bridge.window_manager.tag_window.side_effect = ITerm2Error("tag failed")
    with pytest.raises(ITerm2Error):
        await orchestrator.sync("project")
    assert window_names(ConfigManager(path), "project") == ["preserved"]
    async with ConfigManager(path).async_transaction(timeout=.3):
        pass


@pytest.mark.asyncio
async def test_open_creation_is_serialized_with_sync_all(tmp_path):
    path = tmp_path / "config.json"
    bridge = MagicMock()
    opening = asyncio.Event()
    release = asyncio.Event()
    bridge.find_windows_by_project = AsyncMock(return_value=[])
    async def open_windows(*args, **kwargs):
        opening.set()
        await release.wait()
    bridge.open_project_windows = AsyncMock(side_effect=open_windows)
    bridge.setup_hooks = AsyncMock()
    opener = ProjectOrchestrator(ConfigManager(path), bridge)
    opener._is_tmux_running = MagicMock(return_value=True)
    syncer = ProjectOrchestrator(ConfigManager(path), bridge)
    syncer._tmux_has_session = MagicMock(return_value=True)
    syncer._sync_windows_from_tmux_session = AsyncMock(return_value=[WindowConfig(name="new")])
    syncer._save_tmux_resurrect = MagicMock()
    open_task = asyncio.create_task(opener.open("project"))
    await opening.wait()
    sync_task = asyncio.create_task(syncer.sync(sync_all=True))
    await asyncio.sleep(.1)
    assert not sync_task.done()
    release.set()
    await asyncio.gather(open_task, sync_task)
    assert window_names(ConfigManager(path), "project") == []
    syncer._tmux_has_session.assert_called_once_with("project")


@pytest.mark.asyncio
async def test_sync_all_failure_rolls_back_prior_project_changes(tmp_path):
    path = tmp_path / "config.json"
    manager = ConfigManager(path)
    manager.create_project("first", [WindowConfig(name="old")])
    manager.create_project("second", [WindowConfig(name="old")])
    orchestrator = ProjectOrchestrator(manager, MagicMock())
    orchestrator._tmux_has_session = MagicMock(side_effect=[False, ITerm2Error("session check failed")])
    orchestrator._save_tmux_resurrect = MagicMock()
    with pytest.raises(ITerm2Error):
        await orchestrator.sync(sync_all=True)
    fresh = ConfigManager(path)
    assert window_names(fresh, "first") == ["old"]
    assert window_names(fresh, "second") == ["old"]


@pytest.mark.asyncio
async def test_successful_empty_sync_keeps_existing_windows(tmp_path):
    path = tmp_path / "config.json"
    manager = ConfigManager(path)
    manager.create_project("project", [WindowConfig(name="preserved")])
    bridge = MagicMock()
    bridge.get_tmux_connection = AsyncMock(return_value=object())
    bridge.find_windows_by_tmux_session = AsyncMock(return_value=[])
    orchestrator = ProjectOrchestrator(manager, bridge)
    orchestrator._tmux_has_session = MagicMock(return_value=True)
    orchestrator._save_tmux_resurrect = MagicMock()
    await orchestrator.sync("project")
    assert window_names(ConfigManager(path), "project") == ["preserved"]
