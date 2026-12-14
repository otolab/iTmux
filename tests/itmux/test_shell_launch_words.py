"""Regression tests for command words through the real launch builder."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from itmux.tmux.cwd import launch_respawn_pane_command


@pytest.mark.parametrize(
    ("mode", "name", "form"),
    [(mode, name, form) for mode in ("shell", "exec")
     for name in ("equal=name", "if", "a'b #;$(x)") for form in ("PATH", "relative")]
    + [(mode, "-tool", form) for mode in ("shell", "exec") for form in ("relative", "absolute")]
    + [("shell", "-tool", "PATH")],
)
def test_shell_command_word_is_executed_with_exact_arguments(
    tmp_path, monkeypatch, mode, name, form
):
    executable = tmp_path / name
    output = tmp_path / "output.json"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "with open(os.environ['PROBE_OUT'], 'w') as f:\n"
        " json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd()}, f)\n"
    )
    executable.chmod(0o755)
    args = ("", "-arg", "space here", "a'b", 'a"b', "$HOME", "#hash", "semi;", "slash\\", "line\nbreak")
    program = "./" + name if form == "relative" else str(executable) if form == "absolute" else name
    command = (program, *args)

    # Capture the exact argv before tmux quoting; the shell script and wrapper
    # are still produced by the production command builder.
    raw = []
    def capture(value):
        raw.append(value)
        return "ARG"
    monkeypatch.setattr("itmux.tmux.cwd._tmux_quote", capture)
    launch_respawn_pane_command("1", tmp_path, command, mode)
    wrapper = raw[raw.index("--") + 1:]
    assert wrapper[:2] == ["/bin/sh", "-c"]

    rc = tmp_path / "shellrc"
    rc.write_text('export PATH="$PROBE_PATH"\n')
    env = {
        "HOME": str(tmp_path), "ZDOTDIR": str(tmp_path),
        "ENV": str(rc), "SHELL": "/bin/sh",
        "PATH": str(tmp_path) + ":/usr/bin:/bin",
        "PROBE_PATH": str(tmp_path) + ":/usr/bin:/bin",
        "PROBE_OUT": str(output), "LC_ALL": "C",
    }
    result = subprocess.run(wrapper, cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stderr
    assert output.exists(), result.stderr
    recorded = json.loads(output.read_text())
    assert recorded["argv"] == list(args)
    assert Path(recorded["cwd"]).resolve() == tmp_path.resolve()
