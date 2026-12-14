"""Launch through an isolated tmux control client; never use the user's server."""

import json
import os
from pathlib import Path
import selectors
import shlex
import shutil
import subprocess
import sys
import time
import uuid

import pytest

from itmux.tmux.cwd import launch_respawn_pane_command
from itmux.tmux.environment import apply_session_environments


@pytest.fixture
def tmux_control(tmp_path):
    binary = shutil.which("tmux")
    if not binary:
        pytest.skip("tmux is not installed")
    # macOS AF_UNIX paths are short; pytest's tmp_path can exceed the limit.
    socket = Path("/tmp") / ("itm23-" + uuid.uuid4().hex + ".sock")
    base = [binary, "-S", str(socket), "-f", "/dev/null"]

    def run(*args):
        return subprocess.run(base + list(args), capture_output=True, text=True, timeout=5)

    client = None
    try:
        result = run("new-session", "-d", "-s", "probe", "/bin/sleep", "60")
        if result.returncode:
            pytest.fail(result.stderr)
        env = os.environ.copy()
        env["PATH"] = "/usr/bin:/bin"
        client = subprocess.Popen(base + ["-C", "attach-session", "-t", "probe"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=env)
        time.sleep(0.2)
        selector = selectors.DefaultSelector()
        selector.register(client.stdout, selectors.EVENT_READ)
        while selector.select(0.1):
            os.read(client.stdout.fileno(), 65536)
        selector.close()
        yield base, run, client
    finally:
        if client is not None:
            client.terminate()
            try:
                client.wait(timeout=2)
            except subprocess.TimeoutExpired:
                client.kill()
                client.wait(timeout=2)
        run("kill-server")
        socket.unlink(missing_ok=True)


def send(client, command):
    client.stdin.write((command + "\n").encode())
    client.stdin.flush()
    selector = selectors.DefaultSelector()
    selector.register(client.stdout, selectors.EVENT_READ)
    output = b""
    deadline = time.monotonic() + 5
    try:
        while time.monotonic() < deadline:
            if not selector.select(0.1):
                continue
            data = os.read(client.stdout.fileno(), 65536)
            if not data:
                break
            output += data
            if b"%end " in output or b"%error " in output:
                break
    finally:
        selector.close()
    assert b"%end " in output and b"%error " not in output, output.decode(errors="replace")


def wait_json(path):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if path.exists():
            try:
                return json.loads(path.read_text())
            except json.JSONDecodeError:
                pass
        time.sleep(0.05)
    pytest.fail(f"launch did not write {path}")


def test_control_launch_and_project_environment(tmux_control, tmp_path):
    base, run, client = tmux_control
    wrapper_dir = tmp_path / "wrapper"
    wrapper_dir.mkdir()
    wrapper = wrapper_dir / "tmux"
    wrapper.write_text("#!/bin/sh\nexec " + " ".join(map(shlex.quote, base)) + ' "$@"\n')
    wrapper.chmod(0o755)
    helper_dir = tmp_path / "programs"
    helper_dir.mkdir()
    target = helper_dir / "equal=name"
    target.write_text(
        f"#!{sys.executable}\n"
        "import json,os,sys\n"
        "with open(os.environ['PROBE_OUT'], 'w') as f:\n"
        " json.dump({'args':sys.argv[1:],'cwd':os.getcwd(),"
        "'env':os.environ['PROBE_VALUE'],'path':os.environ['PATH']}, f)\n"
    )
    target.chmod(0o755)
    keyword = helper_dir / "if"
    keyword.write_text(target.read_text())
    keyword.chmod(0o755)
    command_path = str(helper_dir) + ":/usr/bin:/bin"
    shellrc = tmp_path / "shellrc"
    shellrc.write_text('export PATH="$LAUNCH_PATH"\n')
    env = os.environ.copy()
    env["PATH"] = str(wrapper_dir) + ":/usr/bin:/bin"
    env.pop("TMUX", None)
    cwd = tmp_path / "cwd $ #;"
    cwd.mkdir()
    dash_program = cwd / "-tool"
    dash_program.write_text(target.read_text())
    dash_program.chmod(0o755)
    special = ["", "-arg", "space here", "a'b", 'a"b', "$HOME", "#hash", "semi;", "slash\\", "newline\nx", "tab\tx"]

    for inherited in ("on", "failed"):
        assert run("set-option", "-gw", "remain-on-exit", inherited).returncode == 0
        for mode in ("single", "direct", "exec", "shell", "exec_if", "shell_if", "exec_relative", "exec_absolute"):
            output = tmp_path / f"{inherited}-{mode}.json"
            apply_session_environments("probe", {
                "PATH": command_path, "PROBE_VALUE": "back\\;", "PROBE_OUT": str(output),
                "SHELL": "/bin/sh", "HOME": str(tmp_path),
                "ENV": str(shellrc), "LAUNCH_PATH": command_path,
            }, env=env)
            actual = run("show-environment", "-t", "probe", "PROBE_VALUE")
            assert actual.stdout.strip() == "PROBE_VALUE=back\\;"
            result = run("new-window", "-d", "-P", "-F", "#{window_id}", "-t", "probe", "/bin/sleep", "60")
            assert result.returncode == 0, result.stderr
            window_id = result.stdout.strip()
            send(client, f"set-option -p -t {window_id} remain-on-exit off")
            assert run("show-options", "-p", "-t", window_id, "remain-on-exit").stdout.strip() == "remain-on-exit off"
            assert run("show-options", "-gw", "remain-on-exit").stdout.strip() == f"remain-on-exit {inherited}"
            if mode == "single":
                argv = ("equal=name",)
                launch = "direct"
                expected = []
            else:
                launch = mode.split("_", 1)[0]
                if mode.endswith("_if"):
                    program = "if"
                elif mode == "exec_relative":
                    program = "./-tool"
                elif mode == "exec_absolute":
                    program = str(dash_program)
                else:
                    program = "equal=name"
                argv = (program, *special)
                expected = special
            send(client, launch_respawn_pane_command(window_id, cwd, argv, launch))
            record = wait_json(output)
            assert record["args"] == expected
            assert Path(record["cwd"]).resolve() == cwd.resolve()
            assert record["env"] == "back\\;"
            if mode in ("single", "direct"):
                assert record["path"] == command_path
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                windows = run("list-windows", "-t", "probe", "-F", "#{window_id}").stdout.splitlines()
                if mode.startswith("shell") or window_id not in windows:
                    break
                time.sleep(0.05)
            if mode.startswith("shell"):
                assert window_id in windows
                state = run("display-message", "-p", "-t", window_id, "#{pane_dead}")
                assert state.stdout.strip() == "0"
                run("kill-window", "-t", window_id)
            else:
                assert window_id not in windows


@pytest.mark.asyncio
async def test_real_add_with_separate_tmux_hook_syncs(tmux_control, tmp_path):
    """The actual add path must not wait for hooks blocked on its lock."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from itmux.config import ConfigManager
    from itmux.iterm2.bridge import ITerm2Bridge
    from itmux.models import WindowConfig
    from itmux.orchestrator import ProjectOrchestrator

    base, run, client = tmux_control
    assert run("rename-window", "-t", "probe:0", "existing").returncode == 0
    path = tmp_path / "config.json"
    ConfigManager(path).create_project("probe", [WindowConfig(name="existing")])
    helper = tmp_path / "hook.py"
    helper.write_text('''
import asyncio, subprocess, sys, traceback
from pathlib import Path
from itmux.config import ConfigManager
from itmux.orchestrator import ProjectOrchestrator

socket, root, mode = sys.argv[1:]
root = Path(root)
(root / (mode + '-started')).touch()
class Window:
    def __init__(self, name): self.name = name
    async def async_get_variable(self, _): return self.name
class WindowManager:
    async def tag_window(self, *args): pass
class Bridge:
    window_manager = WindowManager()
    async def get_tmux_connection(self, _): return object()
    async def find_windows_by_tmux_session(self, _):
        p = subprocess.run(['tmux', '-S', socket, 'list-windows', '-t', 'probe', '-F', '#{window_id}:#{window_index}:#{window_name}'], capture_output=True, text=True, check=True)
        result = []
        for line in p.stdout.splitlines():
            wid, index, name = line.split(':', 2)
            result.append((Window(name), wid[1:], index))
        return result
try:
    obj = ProjectOrchestrator(ConfigManager(root / 'config.json'), Bridge())
    obj._tmux_has_session = lambda _: True
    obj._save_tmux_resurrect = lambda: None
    asyncio.run(obj.sync('probe'))
except BaseException:
    (root / (mode + '-error')).write_text(traceback.format_exc())
finally:
    (root / (mode + '-done')).touch()
''')
    for event, mode in (("after-new-window", "create"), ("window-unlinked", "exit")):
        command = shlex.join([sys.executable, str(helper), str(base[2]), str(tmp_path), mode])
        hook = "run-shell -b " + shlex.quote(command)
        result = run("set-hook", "-t", "probe", event, hook)
        assert result.returncode == 0, result.stderr

    async def wait_marker(name, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for mode in ("create", "exit"):
                error = tmp_path / (mode + "-error")
                if error.exists():
                    pytest.fail(error.read_text())
            if (tmp_path / name).exists():
                return
            await asyncio.sleep(.02)
        pytest.fail(f"timed out waiting for {name}")

    class Window:
        def __init__(self, name): self.name = name
        async def async_get_variable(self, _): return self.name
    bridge = ITerm2Bridge(AsyncMock(), MagicMock())
    connection = MagicMock()
    bridge.get_tmux_connection = AsyncMock(return_value=connection)
    bridge.window_manager.tag_window = AsyncMock()
    created = MagicMock()
    created.window_id = "iterm-temp"
    created.async_activate = AsyncMock(side_effect=RuntimeError("window disappeared"))

    async def create_window():
        result = run("new-window", "-d", "-P", "-F", "#{window_id}", "-t", "probe", "-n", "temporary", "/bin/sleep", "60")
        assert result.returncode == 0, result.stderr
        created.current_tab = MagicMock(tmux_window_id=result.stdout.strip()[1:])
        await wait_marker("create-started")
        assert not (tmp_path / "create-done").exists(), "creation hook must wait for add lock"
        return created

    async def send_command(command):
        if command.startswith("list-windows"):
            result = run("list-windows", "-t", "probe", "-F", "#{window_id}")
            assert result.returncode == 0, result.stderr
            return result.stdout
        send(client, command)
        if "respawn-pane" in command:
            await wait_marker("exit-started")
            assert not (tmp_path / "exit-done").exists(), "exit hook must wait for add lock"
        return ""

    async def find_windows(_):
        result = run("list-windows", "-t", "probe", "-F", "#{window_id}:#{window_index}:#{window_name}")
        assert result.returncode == 0, result.stderr
        values = []
        for line in result.stdout.splitlines():
            wid, index, name = line.split(":", 2)
            values.append((Window(name), wid[1:], index))
        return values

    connection.async_create_window = AsyncMock(side_effect=create_window)
    connection.async_send_command = AsyncMock(side_effect=send_command)
    bridge.find_windows_by_tmux_session = AsyncMock(side_effect=find_windows)
    orchestrator = ProjectOrchestrator(ConfigManager(path), bridge)
    orchestrator._tmux_has_session = MagicMock(return_value=True)
    orchestrator._save_tmux_resurrect = MagicMock()
    with patch("itmux.orchestrator.apply_session_environments"):
        await asyncio.wait_for(orchestrator.add("probe", "temporary", command=("/usr/bin/true",)), timeout=8)
    await wait_marker("create-done")
    await wait_marker("exit-done")
    assert [w.name for w in ConfigManager(path).get_project("probe").tmux_windows] == ["existing"]
