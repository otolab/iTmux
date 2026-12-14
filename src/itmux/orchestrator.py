"""iTmux project orchestrator."""

import asyncio
import os
import subprocess
from typing import Optional

from .config import ConfigManager
from .iterm2 import ITerm2Bridge
from .models import WindowConfig, ProjectConfig
from .exceptions import (
    ITerm2Error,
    ProjectNotFoundError,
    ProjectNotOpenError,
    ProjectNotOpenReason,
)
from .tmux.environment import apply_session_environments
from .tmux.cwd import validate_cwd_path, validate_launch_command


class ProjectOrchestrator:
    """プロジェクトのopen/close/add/list機能を提供するオーケストレーター."""

    def __init__(self, config_manager: ConfigManager, iterm2_bridge: ITerm2Bridge):
        """
        Args:
            config_manager: 設定管理インスタンス
            iterm2_bridge: iTerm2ブリッジインスタンス
        """
        self.config = config_manager
        self.bridge = iterm2_bridge

    def _tmux_has_session(self, session_name: str) -> bool:
        """tmuxセッションが存在するか確認.

        Args:
            session_name: セッション名

        Returns:
            bool: セッションが存在すればTrue
        """
        env = os.environ.copy()
        env["LC_ALL"] = "C"
        result = subprocess.run(
            ["tmux", "has-session", "-t", session_name],
            capture_output=True, text=True, env=env,
        )
        if result.returncode == 0:
            return True
        error = result.stderr.strip()
        if (error.startswith("can't find session:") or
                error.startswith("no server running on ") or
                (error.startswith("error connecting to ") and
                 error.endswith("(No such file or directory)"))):
            return False
        raise ITerm2Error(f"Failed to check tmux session: {error or 'unknown error'}")

    _SYNC_EPHEMERAL_PROJECT_FIELDS = frozenset({"name", "tmux_windows"})

    def _has_user_defined_project_metadata(self, project: ProjectConfig) -> bool:
        """名前と tmux 由来情報以外のユーザー設定があるか判定する."""
        for field_name in ProjectConfig.model_fields:
            if field_name in self._SYNC_EPHEMERAL_PROJECT_FIELDS:
                continue
            value = getattr(project, field_name)
            if value is None:
                continue
            if field_name == "environments" and not value:
                continue
            if field_name == "description" and not value:
                continue
            return True
        return False

    def _should_delete_project_on_sync(self, project: ProjectConfig) -> bool:
        """tmux セッション不在時にプロジェクトを削除すべきか判定する."""
        return not self._has_user_defined_project_metadata(project)

    def _handle_session_absent_on_sync(self, project_name: str, config) -> None:
        """tmux セッション不在時の sync 処理（削除または tmux_windows クリア）."""
        import sys

        try:
            project = config.get_project(project_name)
        except ProjectNotFoundError:
            return

        if self._should_delete_project_on_sync(project):
            print(
                f"[sync] Session not found, deleting project: {project_name}",
                file=sys.stderr,
            )
            config.delete_project(project_name)
        else:
            print(
                f"[sync] Session not found, preserving user metadata: {project_name}",
                file=sys.stderr,
            )
            config.update_project(project_name, [])

    async def _sync_windows_from_tmux_session(self, project_name: str) -> list[WindowConfig]:
        """tmuxセッションのウィンドウ一覧を取得し、タグ付けしてconfig用リストを返す.

        bridge.find_windows_by_tmux_session()を使ってセッションのウィンドウを検出し、
        各ウィンドウにタグ付けしてWindowConfigのリストを返します。

        Args:
            project_name: プロジェクト名（= tmuxセッション名）

        Returns:
            list[WindowConfig]: ウィンドウ設定のリスト
        """
        import sys

        try:
            tmux_conn = await self.bridge.get_tmux_connection(project_name)
        except Exception as e:
            raise ITerm2Error(f"Failed to get tmux connection for sync: {e}") from e

        # セッションに属するウィンドウを検出（共通ヘルパー使用）
        matched_windows = await self.bridge.find_windows_by_tmux_session(tmux_conn)
        print(f"[sync] matched {len(matched_windows)} iTerm2 windows", file=sys.stderr)

        # window_index順にソート
        matched_windows.sort(key=lambda x: int(x[2]))

        # 各ウィンドウにタグ付け（重複を避ける）
        result = []
        used_names = set()
        counter = 1

        for window, tmux_window_id, window_index in matched_windows:
            window_name = await window.async_get_variable("user.window_name")

            # 既存の名前が重複している場合、または未タグの場合は新しい名前を生成
            if not window_name or window_name in used_names:
                while True:
                    candidate = f"window-{counter}"
                    if candidate not in used_names:
                        break
                    counter += 1
                if window_name and window_name in used_names:
                    print(f"[sync] Renaming duplicate '{window_name}' to '{candidate}'", file=sys.stderr)
                else:
                    print(f"[sync] Auto-tagging tmux@{tmux_window_id} as '{candidate}'", file=sys.stderr)
                window_name = candidate

            used_names.add(window_name)

            # タグ付け（user.projectIDとuser.window_name）
            await self.bridge.window_manager.tag_window(window, project_name, window_name)
            result.append(WindowConfig(name=window_name))

        return result

    def _resolve_project_name(self, project_name: Optional[str]) -> str:
        """プロジェクト名を解決（引数 or tmux session）.

        Args:
            project_name: プロジェクト名（Noneの場合は自動検出）

        Returns:
            str: 解決されたプロジェクト名

        Raises:
            ValueError: プロジェクト名が指定されておらず、tmuxセッションからも取得できない
        """
        if project_name is None:
            # tmux内で実行されている場合、session名を取得
            if os.environ.get("TMUX"):
                try:
                    result = subprocess.run(
                        ["tmux", "display-message", "-p", "#{session_name}"],
                        capture_output=True,
                        text=True,
                        check=True,
                        env=os.environ.copy()
                    )
                    project_name = result.stdout.strip()
                    if project_name:
                        return project_name
                except Exception:
                    pass

            raise ValueError("No project specified and not running in tmux session")

        return project_name

    async def _ensure_project_open_for_add(self, project_name: str) -> None:
        """add 前にプロジェクトが iTerm2 で開いていることを確認.

        Args:
            project_name: プロジェクト名

        Raises:
            ProjectNotOpenError: プロジェクトが iTerm2 で開いていない
        """
        try:
            await self.bridge.get_tmux_connection(project_name)
            return
        except ITerm2Error:
            pass

        has_tmux = self._tmux_has_session(project_name)

        async with self.config.async_transaction() as config:
            try:
                config.get_project(project_name)
                has_config = True
            except ProjectNotFoundError:
                has_config = False

        if has_tmux:
            reason = ProjectNotOpenReason.TMUX_DETACHED
        elif has_config:
            reason = ProjectNotOpenReason.NOT_OPEN
        else:
            reason = ProjectNotOpenReason.NOT_FOUND

        raise ProjectNotOpenError(project_name, reason)

    def _generate_window_name(self, project_name: str, config=None) -> str:
        """ウィンドウ名を自動生成.

        Args:
            project_name: プロジェクト名

        Returns:
            str: 生成されたウィンドウ名（例: "window-1", "window-2"）
        """
        project = (config or self.config).get_project(project_name)
        existing_windows = {w.name for w in project.tmux_windows}

        counter = 1
        while True:
            candidate = f"window-{counter}"
            if candidate not in existing_windows:
                return candidate
            counter += 1

    @staticmethod
    def _should_save_resurrect(project_name: str, debounce_seconds: float = 1.0) -> bool:
        """tmux-resurrect保存のdebounce判定.

        Args:
            project_name: プロジェクト名
            debounce_seconds: debounce時間（秒）

        Returns:
            bool: 保存を実行すべき場合True
        """
        import time
        from pathlib import Path

        lock_file = Path.home() / ".itmux" / f".last_save_{project_name}"
        now = time.time()

        if lock_file.exists():
            try:
                last = float(lock_file.read_text().strip())
                if now - last < debounce_seconds:
                    return False  # 指定秒数以内なのでスキップ
            except (ValueError, OSError):
                pass  # ファイル読み取り失敗時は実行

        # タイムスタンプ更新
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text(str(now))
        return True

    def _save_tmux_resurrect(self, debounce: bool = False, project_name: str = "") -> None:
        """tmux-resurrectで状態を保存.

        Args:
            debounce: debounce判定を行うか
            project_name: debounce判定用のプロジェクト名（debounce=Trueの場合必須）

        tmux-continuumの自動保存の代替として、sync時に手動で保存を実行します。
        tmux-resurrectの保存スクリプトが存在する場合のみ実行します。
        """
        import sys
        import subprocess
        from pathlib import Path

        # debounce判定
        if debounce:
            if not project_name:
                print(f"[save] Error: project_name required for debounce", file=sys.stderr)
                return
            if not self._should_save_resurrect(project_name):
                print(f"[save] Skipped (debounce)", file=sys.stderr)
                return

        save_script = Path.home() / ".tmux" / "plugins" / "tmux-resurrect" / "scripts" / "save.sh"

        if not save_script.exists():
            # tmux-resurrectがインストールされていない場合はスキップ
            return

        try:
            # subprocess.runに明示的に環境変数を渡す（hookから実行される場合のPATH問題対策）
            result = subprocess.run(
                [str(save_script)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env=os.environ.copy()
            )
            if result.returncode != 0:
                print(f"[save] tmux-resurrect save failed: {result.stderr}", file=sys.stderr)
            else:
                print(f"[save] tmux-resurrect saved", file=sys.stderr)
        except subprocess.TimeoutExpired:
            print(f"[save] tmux-resurrect save timeout", file=sys.stderr)
        except Exception as e:
            print(f"[save] tmux-resurrect save error: {e}", file=sys.stderr)

    def list(self) -> dict:
        """プロジェクト一覧取得.

        Returns:
            dict: プロジェクト情報の辞書
                {
                    "project-name": {
                        "windows": ["window1", "window2"],
                        "count": 2,
                        "description": "プロジェクトの説明" (Optional)
                    }
                }
        """
        return self._list_projects(self.config)

    async def list_async(self) -> dict:
        """Read the project list without blocking the event loop on the lock."""
        async with self.config.async_transaction() as config:
            return self._list_projects(config)

    @staticmethod
    def _list_projects(config) -> dict:
        result = {}
        for project_name in config.list_projects():
            project = config.get_project(project_name)
            result[project_name] = {
                "windows": [w.name for w in project.tmux_windows],
                "count": len(project.tmux_windows),
                "description": project.description,
            }
        return result

    def _is_tmux_running(self) -> bool:
        """tmuxプロセスが起動しているかチェック.

        Returns:
            bool: tmuxが起動していればTrue
        """
        result = subprocess.run(
            ["tmux", "ls"],
            capture_output=True,
            env=os.environ.copy()
        )
        return result.returncode == 0

    def _restore_tmux_sessions(self) -> None:
        """tmux-resurrectで保存されたセッションを復元.

        tmux-resurrectのrestore.shを実行して全セッションを復元します。
        """
        import sys
        from pathlib import Path

        restore_script = Path.home() / ".tmux" / "plugins" / "tmux-resurrect" / "scripts" / "restore.sh"
        if not restore_script.exists():
            print("[restore] tmux-resurrect not installed, skipping restore", file=sys.stderr)
            return

        print("[restore] Restoring tmux sessions...", file=sys.stderr)
        try:
            result = subprocess.run(
                [str(restore_script)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False
            )
            if result.returncode != 0:
                print(f"[restore] Failed: {result.stderr}", file=sys.stderr)
            else:
                print("[restore] Sessions restored", file=sys.stderr)
        except subprocess.TimeoutExpired:
            print("[restore] Timeout", file=sys.stderr)
        except Exception as e:
            print(f"[restore] Error: {e}", file=sys.stderr)

    async def open(self, project_name: str, create_default: bool = True) -> None:
        """プロジェクトを開く.

        プロジェクトが存在しない場合は自動作成します。

        Args:
            project_name: プロジェクト名
            create_default: プロジェクトのウィンドウが0個の場合、defaultウィンドウを作成するか

        Raises:
            ITerm2Error: iTerm2操作が失敗
        """
        # 0. tmuxが起動していない場合、tmux-resurrectで復元
        if not self._is_tmux_running():
            self._restore_tmux_sessions()

        # Keep sync/hooks out until the configuration and the opened state agree.
        async with self.config.async_transaction() as config:
            try:
                project = config.get_project(project_name)
            except ProjectNotFoundError:
                config.create_project(project_name, windows=[])
                project = config.get_project(project_name)

            if project.cwd:
                validate_cwd_path(project.cwd)

            existing_windows = await self.bridge.find_windows_by_project(project_name)
            existing_window_names = set()
            for window in existing_windows:
                window_name = await window.async_get_variable("user.window_name")
                if window_name:
                    existing_window_names.add(window_name)

            windows_to_open = [
                w for w in project.tmux_windows
                if w.name not in existing_window_names
            ]
            if windows_to_open or (not project.tmux_windows and create_default):
                await self.bridge.open_project_windows(
                    project_name,
                    windows_to_open,
                    project.environments,
                    cwd=project.cwd,
                )
            elif project.environments:
                apply_session_environments(project_name, project.environments)

        # 4. hookを設定（自動同期を有効化）
        # セッションスコープのhook（after-new-window等）は上書きされるため、
        # グローバルのsession-closedも上書きされるため、何回openしても多重登録されない
        itmux_command = os.environ.get("ITMUX_COMMAND", "itmux")
        await self.bridge.setup_hooks(project_name, itmux_command=itmux_command)

    async def sync(self, project_name: Optional[str] = None, sync_all: bool = False) -> None:
        """プロジェクトの状態を同期（tmuxセッション → config.json）.

        Args:
            project_name: プロジェクト名（省略時はtmux sessionから自動検出、sync_all=Trueの場合は無視）
            sync_all: 全プロジェクトの整合性をチェック（session-closed hookから呼ばれる）

        Raises:
            ProjectNotFoundError: プロジェクトが存在しない（sync_all=Falseの場合のみ）
        """
        import sys
        print(f"[sync] START pid={os.getpid()}", file=sys.stderr)

        if sync_all:
            await self._sync_all_projects()
        else:
            await self._sync_single_project(project_name)

        # tmux-resurrectで状態を保存（continuum代替）
        self._save_tmux_resurrect()

        print(f"[sync] END", file=sys.stderr)

    def save(self, project_name: Optional[str] = None, debounce: bool = False) -> None:
        """tmux-resurrectで状態を保存.

        Args:
            project_name: プロジェクト名（debounce=Trueの場合は必須、省略時はtmux sessionから自動検出）
            debounce: debounce判定を行うか（連続実行の防止）

        Raises:
            ValueError: project_nameが必要だが指定されていない
        """
        import sys
        print(f"[save] START pid={os.getpid()}", file=sys.stderr)

        # debounce有効時はproject_name必須
        if debounce:
            if not project_name:
                project_name = self._resolve_project_name(None)

        # tmux-resurrect保存実行
        self._save_tmux_resurrect(debounce=debounce, project_name=project_name or "")

        print(f"[save] END", file=sys.stderr)

    async def _sync_all_projects(self) -> None:
        async with self.config.async_transaction() as config:
            await self._sync_all_projects_locked(config)

    async def _sync_all_projects_locked(self, config) -> None:
        """全プロジェクトの整合性をチェック（session-closed hookから呼ばれる）.

        セッションが存在しないプロジェクトは、ユーザー設定が残っていれば
        tmux_windows をクリアして保持し、ウィンドウ定義のみの場合は削除する。
        """
        import sys
        print(f"[sync] Checking all projects", file=sys.stderr)

        for proj_name in config.list_projects():
            if not self._tmux_has_session(proj_name):
                self._handle_session_absent_on_sync(proj_name, config)

    async def _sync_single_project(self, project_name: Optional[str] = None) -> None:
        async with self.config.async_transaction() as config:
            await self._sync_single_project_locked(project_name, config)

    async def _sync_single_project_locked(self, project_name: Optional[str], config) -> None:
        """単一プロジェクトの状態を同期（tmuxセッション → config.json）.

        tmux セッションが存在しない場合、ユーザー設定が残っていれば
        tmux_windows をクリアして保持し、ウィンドウ定義のみの場合は削除する。
        セッションが存在する場合、ウィンドウリストを config.json に反映する。

        Args:
            project_name: プロジェクト名（省略時は環境変数から取得）

        Raises:
            ProjectNotFoundError: プロジェクトが存在しない
        """
        import sys

        # 1. プロジェクト名決定
        project_name = self._resolve_project_name(project_name)
        print(f"[sync] project={project_name}", file=sys.stderr)

        # 2. tmuxセッションが存在するかチェック
        if not self._tmux_has_session(project_name):
            self._handle_session_absent_on_sync(project_name, config)
            return

        # 3. tmuxセッションのウィンドウを取得し、iTerm2ウィンドウにタグ付け
        print(f"[sync] Getting windows from tmux session", file=sys.stderr)
        windows_config = await self._sync_windows_from_tmux_session(project_name)
        print(f"[sync] Got {len(windows_config)} windows", file=sys.stderr)

        # 4. 設定を更新
        if windows_config:
            try:
                config.update_project(project_name, windows_config)
                print(f"[sync] Config updated", file=sys.stderr)
            except ProjectNotFoundError:
                # プロジェクトが存在しない場合は作成してから更新
                print(f"[sync] Project not found, creating", file=sys.stderr)
                config.create_project(project_name, windows_config)
                print(f"[sync] Project created", file=sys.stderr)

    async def close(self, project_name: Optional[str] = None) -> None:
        """プロジェクトを閉じる（自動同期）.

        Args:
            project_name: プロジェクト名（省略時はtmux sessionから自動検出）

        Raises:
            ProjectNotFoundError: プロジェクトが存在しない
        """
        # 1. プロジェクト名決定
        project_name = self._resolve_project_name(project_name)

        # 2. プロジェクトのiTerm2ウィンドウを検索
        windows = await self.bridge.find_windows_by_project(project_name)

        # 3. ウィンドウが見つからなければ何もしない
        if not windows:
            return

        # 4. 同期
        await self.sync(project_name)

        # 5. セッション全体をdetach（1つのウィンドウをアクティブにしてDetachすれば全ウィンドウが閉じる）
        import iterm2
        if windows:
            await windows[0].async_activate()

            # メニューアイテムが有効かチェック
            menu_state = await iterm2.MainMenu.async_get_menu_item_state(
                self.bridge.connection,
                "tmux.Detach"
            )

            if menu_state.enabled:
                await iterm2.MainMenu.async_select_menu_item(
                    self.bridge.connection,
                    "tmux.Detach"
                )
            else:
                # メニューが無効な場合はtmuxコマンドで直接detach
                tmux_conn = await self.bridge.get_tmux_connection(project_name)
                await tmux_conn.async_send_command("detach-client")

    def current(self) -> str:
        """現在のプロジェクト名を取得.

        Returns:
            str: プロジェクト名

        Raises:
            ValueError: tmuxセッション外で実行された場合
        """
        return self._resolve_project_name(None)

    async def add(
        self, project_name: Optional[str] = None, window_name: Optional[str] = None,
        *, command: Optional[tuple[str, ...]] = None, launch: str = "direct",
    ) -> None:
        """プロジェクトに新規ウィンドウ追加.

        Args:
            project_name: プロジェクト名（省略時はtmux sessionから自動検出）
            window_name: ウィンドウ名（省略時は自動生成）
            command: 起動コマンドの argv（省略時は既定シェル）
            launch: 起動方式（direct / exec / shell）

        Raises:
            ProjectNotFoundError: プロジェクトが存在しない
            ProjectNotOpenError: プロジェクトが iTerm2 で開いていない
        """
        # Reject invalid launch input before acquiring a connection or changing state.
        if command is not None:
            validate_launch_command(command, launch)

        # 1. プロジェクト名決定
        project_name = self._resolve_project_name(project_name)

        # 2. iTerm2 で開いていることを確認
        await self._ensure_project_open_for_add(project_name)

        # Command launches hold the same lock as hook syncs through creation,
        # respawn and tagging. Background hooks do not wait for their own syncs.
        async with self.config.async_transaction() as config:
            if window_name is None:
                window_name = self._generate_window_name(project_name, config)
            project = config.get_project(project_name)
            if project.cwd:
                validate_cwd_path(project.cwd)
            if command is not None:
                apply_session_environments(project_name, project.environments, strict=True)
                await self.bridge.add_window(
                    project_name, window_name, cwd=project.cwd, command=command, launch=launch
                )

        if command is None:
            apply_session_environments(project_name, project.environments)
            await self.bridge.add_window(project_name, window_name, cwd=project.cwd)

        # 5. 状態を同期（hookも実行されるが、確実性のため明示的に呼ぶ）
        # after-new-window hookが発火するが、タイミングによっては
        # user.window_name設定前にsyncが実行される可能性があるため、
        # tag_window()完了後に明示的にsyncを実行する
        await self.sync(project_name)
