"""iTmux CLI entry point."""

import asyncio
import os
import sys
import click
import iterm2
from pathlib import Path

from .config import ConfigManager, DEFAULT_CONFIG_PATH
from .orchestrator import ProjectOrchestrator
from .iterm2 import ITerm2Bridge
from .tmux.cwd import validate_launch_command
from .exceptions import (
    ProjectNotFoundError,
    ProjectNotOpenError,
    ITerm2Error,
    ConfigError,
    CwdError,
)


async def get_orchestrator() -> ProjectOrchestrator:
    """iTerm2に接続してOrchestratorインスタンスを作成."""
    connection = await iterm2.Connection.async_create()
    app = await iterm2.async_get_app(connection)

    # 環境変数があれば優先、なければDEFAULT_CONFIG_PATHを使用
    config_path_str = os.environ.get("ITMUX_CONFIG_PATH")
    config_path = Path(config_path_str) if config_path_str else DEFAULT_CONFIG_PATH

    config_manager = ConfigManager(config_path)
    bridge = ITerm2Bridge(connection, app)

    return ProjectOrchestrator(config_manager, bridge)


def get_config_manager() -> ConfigManager:
    """ConfigManager インスタンスを作成（ITMUX_CONFIG_PATH 対応）."""
    config_path_str = os.environ.get("ITMUX_CONFIG_PATH")
    config_path = Path(config_path_str) if config_path_str else DEFAULT_CONFIG_PATH
    return ConfigManager(config_path)


def handle_config_errors(func):
    """Config 系コマンドの共通エラーハンドリング."""
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except ProjectNotFoundError as e:
            click.echo(f"✗ Error: {e}", err=True)
            sys.exit(1)
        except ConfigError as e:
            click.echo(f"✗ Config Error: {e}", err=True)
            sys.exit(1)
        except ValueError as e:
            click.echo(f"✗ Error: {e}", err=True)
            sys.exit(1)

    wrapper.__name__ = func.__name__
    wrapper.__doc__ = func.__doc__
    return wrapper


def format_project_config(project_name: str, project) -> str:
    """プロジェクト設定を人間可読形式に整形."""
    lines = [f"Project: {project_name}"]
    lines.append(f"Name: {project.name}")

    if project.description:
        lines.append(f"Description: {project.description}")

    if project.cwd:
        lines.append(f"Cwd: {project.cwd}")
    else:
        lines.append("Cwd: (not set)")

    if project.tmux_windows:
        lines.append("Windows:")
        for window in project.tmux_windows:
            lines.append(f"  - {window.name}")
    else:
        lines.append("Windows: (none)")

    return "\n".join(lines)


def run_async_command(coro, success_message: str, handle_value_error: bool = False):
    """非同期コマンドを実行し、共通のエラーハンドリングを適用.

    Args:
        coro: 実行する非同期コルーチン
        success_message: 成功時のメッセージ
        handle_value_error: ValueErrorをハンドリングするか
    """
    try:
        asyncio.run(coro)
        click.echo(success_message)
    except ValueError as e:
        if handle_value_error:
            click.echo(f"✗ Error: {e}", err=True)
            sys.exit(1)
        raise
    except ProjectNotFoundError as e:
        click.echo(f"✗ Error: {e}", err=True)
        sys.exit(1)
    except ProjectNotOpenError as e:
        click.echo(f"✗ Error: {e}", err=True)
        sys.exit(1)
    except ITerm2Error as e:
        click.echo(f"✗ iTerm2 Error: {e}", err=True)
        sys.exit(1)
    except CwdError as e:
        click.echo(f"✗ Error: {e}", err=True)
        sys.exit(1)
    except ConfigError as e:
        click.echo(f"✗ Config Error: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"✗ Unexpected error: {e}", err=True)
        sys.exit(1)


@click.group()
@click.version_option()
def main():
    """iTerm2 + tmux orchestration tool for project-based window management."""
    # hookから呼び出すコマンドパスを環境変数に設定（未設定の場合のみ）
    if "ITMUX_COMMAND" not in os.environ:
        # sys.argv[0]を絶対パスに変換
        command_path = os.path.abspath(sys.argv[0])
        os.environ["ITMUX_COMMAND"] = command_path


@main.command()
@click.argument("project")
@click.option("--no-default", is_flag=True, help="Do not create default window if project has no windows")
def open(project: str, no_default: bool):
    """Open or restore a project window set."""
    async def _open():
        orchestrator = await get_orchestrator()
        await orchestrator.open(project, create_default=not no_default)

    run_async_command(_open(), f"✓ Opened project: {project}")


@main.command()
@click.argument("project", required=False)
@click.option("--all", is_flag=True, help="Sync all projects (check session existence)")
def sync(project: str | None, all: bool):
    """Sync project configuration with current tmux session state."""
    async def _sync():
        orchestrator = await get_orchestrator()
        await orchestrator.sync(project, sync_all=all)

    message = "✓ Synced all projects" if all else f"✓ Synced project: {project or 'current'}"
    run_async_command(_sync(), message, handle_value_error=True)


@main.command()
@click.argument("project", required=False)
@click.option("--debounce", is_flag=True, help="Enable debounce (skip if saved within 1 second)")
def save(project: str | None, debounce: bool):
    """Save tmux session state with tmux-resurrect."""
    async def _save():
        orchestrator = await get_orchestrator()
        orchestrator.save(project, debounce=debounce)

    message = f"✓ Saved session: {project or 'current'}"
    run_async_command(_save(), message, handle_value_error=True)


@main.command()
@click.argument("project", required=False)
def close(project: str | None):
    """Close and detach a project window set."""
    async def _close():
        orchestrator = await get_orchestrator()
        await orchestrator.close(project)

    run_async_command(_close(), f"✓ Closed project: {project or 'current'}", handle_value_error=True)


class AddCommand(click.Command):
    """Keep the command after -- separate from Click's positional arguments."""

    def parse_args(self, ctx, args):
        if "--" in args:
            index = args.index("--")
            command = args[index + 1:]
            if not command or not command[0]:
                raise click.UsageError("Specify a non-empty command after --.", ctx)
            ctx.meta["add_command"] = tuple(command)
            args = args[:index]
        return super().parse_args(ctx, args)


@main.command(cls=AddCommand, context_settings={"help_option_names": ["--help"]})
@click.argument("project", required=False)
@click.argument("window", required=False)
@click.option(
    "--launch", type=click.Choice(["direct", "exec", "shell"]), default="direct",
    help=("Launch mode: direct executes argv without a shell and closes on exit; "
          "exec resolves in a login interactive shell and closes on exit; "
          "shell runs in a login interactive shell and leaves a login shell on exit. "
          "For exec, command names cannot start with '-'; use ./-tool or an absolute path. "
          "For a startup command, remain-on-exit is disabled on the new pane."),
)
@click.pass_context
def add(ctx: click.Context, project: str | None, window: str | None, launch: str):
    """Add a window. Use -- COMMAND [ARGS...] to run a startup command."""
    command = ctx.meta.get("add_command")
    if command is not None:
        try:
            validate_launch_command(command, launch)
        except ValueError as e:
            raise click.UsageError(str(e), ctx) from e

    async def _add():
        orchestrator = await get_orchestrator()
        if command is None:
            await orchestrator.add(project, window)
        else:
            await orchestrator.add(project, window, command=command, launch=launch)

    run_async_command(_add(), f"✓ Added window to project: {project or 'current'}", handle_value_error=True)


@main.group()
def config():
    """Manage project configuration."""
    pass


@config.command("show")
@click.argument("project")
@handle_config_errors
def config_show(project: str):
    """Show project configuration."""
    manager = get_config_manager()
    project_config = manager.get_project(project)
    click.echo(format_project_config(project, project_config))


@config.group("set")
def config_set():
    """Set project configuration values."""
    pass


@config_set.command("cwd")
@click.argument("project")
@click.argument("path")
@handle_config_errors
def config_set_cwd(project: str, path: str):
    """Set the working directory for a project."""
    manager = get_config_manager()
    manager.set_project_cwd(project, path)
    project_config = manager.get_project(project)
    click.echo(f"✓ Set cwd for project '{project}': {project_config.cwd}")


@config.group("unset")
def config_unset():
    """Unset project configuration values."""
    pass


@config_unset.command("cwd")
@click.argument("project")
@handle_config_errors
def config_unset_cwd(project: str):
    """Remove the working directory setting for a project."""
    manager = get_config_manager()
    manager.unset_project_cwd(project)
    click.echo(f"✓ Unset cwd for project '{project}'")


@main.command()
def list():
    """List all managed projects."""
    async def _list():
        orchestrator = await get_orchestrator()
        return await orchestrator.list_async()

    try:
        projects = asyncio.run(_list())

        if not projects:
            click.echo("No projects configured.")
            return

        click.echo("Projects:")
        for project_name, info in projects.items():
            description = f" - {info['description']}" if info.get('description') else ""
            click.echo(f"  {project_name} ({info['count']} windows){description}")
            for window in info['windows']:
                click.echo(f"    - {window}")
    except ConfigError as e:
        click.echo(f"✗ Config Error: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"✗ Unexpected error: {e}", err=True)
        sys.exit(1)


@main.command()
def current():
    """Show current project name."""
    async def _current():
        orchestrator = await get_orchestrator()
        return orchestrator.current()

    try:
        project_name = asyncio.run(_current())
        click.echo(project_name)
    except ValueError:
        # tmuxセッション外: 何も出力せずexit code 1を返す
        sys.exit(1)


if __name__ == "__main__":
    main()
