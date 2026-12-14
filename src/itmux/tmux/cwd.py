"""tmuxセッションへの作業ディレクトリ（cwd）適用."""

import os
import shlex
import sys
from pathlib import Path
from typing import Optional

from ..exceptions import CwdError


def validate_cwd_path(cwd: Path) -> None:
    """cwd が存在するディレクトリか検証（runtime 用）.

    Args:
        cwd: 検証するパス

    Raises:
        CwdError: パスが存在しない、またはディレクトリでない
    """
    if not cwd.exists():
        raise CwdError(f"Directory does not exist: {cwd}")
    if not cwd.is_dir():
        raise CwdError(f"Not a directory: {cwd}")


def cwd_creation_args(cwd: Optional[Path]) -> list[str]:
    """tmux new-session / new-window の -c 引数."""
    if cwd is None:
        return []
    return ["-c", str(cwd)]


def _tmux_quote(value: str) -> str:
    """Quote an argument for tmux's command parser, not a shell."""
    escaped = (value.replace("\\", "\\\\").replace('"', '\\"')
               .replace("$", "\\$").replace("\n", "\\n")
               .replace("\r", "\\r").replace("\t", "\\t"))
    return f'"{escaped}"'


def validate_launch_command(command: tuple[str, ...], launch: str) -> None:
    """Reject ambiguous exec command names before any launch side effects."""
    if not command or not command[0]:
        raise ValueError("A non-empty launch command is required")
    if launch == "exec" and command[0].startswith("-"):
        raise ValueError(
            "exec launch command must not start with '-'; use ./-tool or an absolute path"
        )


def launch_respawn_pane_command(
    tmux_window_id: str, cwd: Optional[Path], command: tuple[str, ...], launch: str
) -> str:
    """Build a respawn command preserving argv through the tmux parser."""
    validate_launch_command(command, launch)
    if launch == "direct":
        if len(command) == 1:
            python = sys.executable
            if not os.path.isabs(python) or not os.access(python, os.X_OK):
                raise ValueError("Python executable for direct launch is not available")
            argv = [python, "-c", "import os,sys; os.execvp(sys.argv[1],sys.argv[1:])", *command]
        else:
            argv = list(command)
    elif launch in ("exec", "shell"):
        # The first word must not be parsed as an assignment or reserved word.
        # shlex.quote deliberately leaves strings such as 'if' and 'a=b' bare.
        shell_command = "'" + command[0].replace("'", "'\"'\"'") + "'"
        if len(command) > 1:
            shell_command += " " + shlex.join(command[1:])
        if launch == "exec":
            shell_command = "exec " + shell_command
        else:
            shell_command += '; exec "${SHELL:-/bin/sh}" -l'
        # Select SHELL inside the pane, so the project session environment applies.
        argv = ["/bin/sh", "-c", 'exec "${SHELL:-/bin/sh}" -lic "$1"', "itmux", shell_command]
    else:
        raise ValueError(f"Unknown launch mode: {launch}")

    args = ["respawn-pane", "-t", "@" + tmux_window_id.lstrip("@"), "-k"]
    if cwd is not None:
        args.extend(["-c", str(cwd)])
    args.extend(["--", *argv])
    return " ".join(_tmux_quote(arg) for arg in args)


def cwd_respawn_pane_command(tmux_window_id: str, cwd: Path) -> str:
    """iTerm2 ネイティブウィンドウ作成後に pane の cwd を適用する tmux コマンド.

    async_create_window() では起動時 cwd を指定できないため、
    new-window -c と同等の開始ディレクトリを respawn-pane で設定する。
    """
    path = shlex.quote(str(cwd))
    wid = tmux_window_id.lstrip("@")
    return f"respawn-pane -t @{wid} -c {path} -k"
