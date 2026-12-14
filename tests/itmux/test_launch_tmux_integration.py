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
    socket = "itmux23-test-" + uuid.uuid4().hex
    base = [binary, "-L", socket, "-f", "/dev/null"]

    def run(*args):
        return subprocess.run(base + list(args), capture_output=True, text=True, timeout=5)

    result = run("new-session", "-d", "-s", "probe", "/bin/sleep", "60")
    if result.returncode:
        run("kill-server")
        pytest.fail(result.stderr)
    env = os.environ.copy()
    env["PATH"] = "/usr/bin:/bin"
    client = subprocess.Popen(base + ["-C", "attach-session", "-t", "probe"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env)
    try:
        time.sleep(0.2)
        selector = selectors.DefaultSelector()
        selector.register(client.stdout, selectors.EVENT_READ)
        while selector.select(0.1):
            os.read(client.stdout.fileno(), 65536)
        selector.close()
        yield base, run, client
    finally:
        client.terminate()
        try:
            client.wait(timeout=2)
        except subprocess.TimeoutExpired:
            client.kill()
            client.wait(timeout=2)
        run("kill-server")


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
    command_path = str(helper_dir) + ":/usr/bin:/bin"
    env = os.environ.copy()
    env["PATH"] = str(wrapper_dir) + ":/usr/bin:/bin"
    env.pop("TMUX", None)
    cwd = tmp_path / "cwd $ #;"
    cwd.mkdir()
    special = ["", "space here", "a'b", 'a"b', "$HOME", "#hash", "semi;", "slash\\", "newline\nx", "tab\tx"]

    for inherited in ("on", "failed"):
        assert run("set-option", "-gw", "remain-on-exit", inherited).returncode == 0
        for mode in ("single", "direct", "exec", "shell"):
            output = tmp_path / f"{inherited}-{mode}.json"
            apply_session_environments("probe", {
                "PATH": command_path, "PROBE_VALUE": "back\\;", "PROBE_OUT": str(output),
                "SHELL": "/bin/sh", "HOME": str(tmp_path),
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
                argv = (str(target), *special)
                launch = mode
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
                if mode == "shell" or window_id not in windows:
                    break
                time.sleep(0.05)
            if mode == "shell":
                assert window_id in windows
                state = run("display-message", "-p", "-t", window_id, "#{pane_dead}")
                assert state.stdout.strip() == "0"
                run("kill-window", "-t", window_id)
            else:
                assert window_id not in windows
