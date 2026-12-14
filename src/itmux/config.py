"""iTmux configuration management."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import json
from pathlib import Path
import time
from typing import Optional

from filelock import FileLock, Timeout

from .models import Config, ProjectConfig, WindowConfig
from .exceptions import ConfigError, ProjectNotFoundError


DEFAULT_CONFIG_PATH = Path.home() / ".itmux" / "config.json"


class ConfigTransaction:
    """A freshly loaded configuration, owned by a held configuration lock."""

    def __init__(self, config: Config):
        self._config = config
        self._dirty = False

    def get_project(self, project_name: str) -> ProjectConfig:
        try:
            return self._config.projects[project_name]
        except KeyError:
            raise ProjectNotFoundError(f"Project '{project_name}' not found") from None

    def list_projects(self) -> list[str]:
        return list(self._config.projects)

    def update_project(self, project_name: str, windows: list[WindowConfig]) -> None:
        self.get_project(project_name).tmux_windows = windows
        self._dirty = True

    def add_window(self, project_name: str, window: WindowConfig) -> None:
        project = self.get_project(project_name)
        if any(w.name == window.name for w in project.tmux_windows):
            raise ConfigError(f"Window '{window.name}' already exists in project '{project_name}'")
        project.tmux_windows.append(window)
        self._dirty = True

    def set_project_cwd(self, project_name: str, cwd: str | Path) -> None:
        project = self.get_project(project_name)
        path = Path(cwd).expanduser().resolve(strict=False)
        if not path.exists():
            raise ConfigError(f"Directory does not exist: {path}")
        if not path.is_dir():
            raise ConfigError(f"Not a directory: {path}")
        project.cwd = path
        self._dirty = True

    def unset_project_cwd(self, project_name: str) -> None:
        self.get_project(project_name).cwd = None
        self._dirty = True

    def create_project(self, project_name: str, windows: Optional[list[WindowConfig]] = None) -> None:
        if project_name in self._config.projects:
            raise ConfigError(f"Project '{project_name}' already exists")
        self._config.projects[project_name] = ProjectConfig(name=project_name, tmux_windows=windows or [])
        self._dirty = True

    def delete_project(self, project_name: str) -> None:
        self.get_project(project_name)
        del self._config.projects[project_name]
        self._dirty = True


class ConfigManager:
    """Read and update a configuration under one stable, process-wide lock."""

    def __init__(self, config_path: Optional[Path] = None):
        self.config_path = config_path or DEFAULT_CONFIG_PATH
        self.lock_path = self.config_path.parent / f".{self.config_path.name}.lock"
        self._config: Optional[Config] = None

    def _read_unlocked(self) -> Config:
        if not self.config_path.exists():
            return Config(projects={})
        try:
            with self.config_path.open("r", encoding="utf-8") as f:
                return Config.model_validate(json.load(f))
        except json.JSONDecodeError as e:
            raise ConfigError(f"Invalid JSON format: {e}") from e
        except Exception as e:
            raise ConfigError(f"Failed to load config: {e}") from e

    def _write_unlocked(self, config: Config) -> None:
        try:
            with self.config_path.open("w", encoding="utf-8") as f:
                json.dump(config.model_dump(mode="json", exclude_none=True), f, indent=2, ensure_ascii=False)
                f.write("\n")
        except Exception as e:
            raise ConfigError(f"Failed to save config: {e}") from e

    def _new_lock(self) -> FileLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.lock_path), timeout=10)

    @contextmanager
    def transaction(self):
        """Synchronous read-modify-write transaction; never block an event loop."""
        lock = self._new_lock()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            timeout = 10
        else:
            # Synchronous callers on an event loop cannot safely wait for a
            # transaction owned by another task in that same loop.
            timeout = 0
        with lock.acquire(timeout=timeout):
            tx = ConfigTransaction(self._read_unlocked())
            yield tx
            if tx._dirty:
                self._write_unlocked(tx._config)
            self._config = tx._config

    @asynccontextmanager
    async def async_transaction(self, timeout: float = 10):
        """Acquire without blocking the event loop or leaving executor work behind."""
        lock = self._new_lock()
        deadline = time.monotonic() + timeout if timeout >= 0 else None
        while True:
            try:
                lock.acquire(timeout=0)
                break
            except Timeout:
                if deadline is not None and time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.05)
        try:
            tx = ConfigTransaction(self._read_unlocked())
            yield tx
            if tx._dirty:
                self._write_unlocked(tx._config)
            self._config = tx._config
        finally:
            lock.release()

    def load(self) -> Config:
        with self.transaction() as tx:
            return tx._config

    def get_project(self, project_name: str) -> ProjectConfig:
        if self._config is None:
            self.load()
        assert self._config is not None
        try:
            return self._config.projects[project_name]
        except KeyError:
            raise ProjectNotFoundError(f"Project '{project_name}' not found") from None

    def list_projects(self) -> list[str]:
        if self._config is None:
            self.load()
        assert self._config is not None
        return list(self._config.projects)

    def update_project(self, project_name: str, windows: list[WindowConfig]) -> None:
        with self.transaction() as tx:
            tx.update_project(project_name, windows)

    def add_window(self, project_name: str, window: WindowConfig) -> None:
        with self.transaction() as tx:
            tx.add_window(project_name, window)

    def set_project_cwd(self, project_name: str, cwd: str | Path) -> None:
        with self.transaction() as tx:
            tx.set_project_cwd(project_name, cwd)

    def unset_project_cwd(self, project_name: str) -> None:
        with self.transaction() as tx:
            tx.unset_project_cwd(project_name)

    def create_project(self, project_name: str, windows: Optional[list[WindowConfig]] = None) -> None:
        with self.transaction() as tx:
            tx.create_project(project_name, windows)

    def delete_project(self, project_name: str) -> None:
        with self.transaction() as tx:
            tx.delete_project(project_name)


def load_config(config_path: Optional[Path] = None) -> Config:
    """Load a config using the function API."""
    return ConfigManager(config_path).load()


def get_project(project_name: str, config_path: Optional[Path] = None) -> ProjectConfig:
    """Get a project using the function API."""
    return ConfigManager(config_path).get_project(project_name)


def list_projects(config_path: Optional[Path] = None) -> list[str]:
    """List projects using the function API."""
    return ConfigManager(config_path).list_projects()
