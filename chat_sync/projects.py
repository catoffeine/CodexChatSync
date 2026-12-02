"""Resolve saved project paths and open local directories in the desktop file manager."""

from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Thread

from .sessions import Session


class OpenProjectError(Exception):
    pass


@dataclass(frozen=True)
class ProjectLocation:
    path: str = ""
    local: bool = False
    can_open: bool = False
    manual: bool = False


class ProjectFolders:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "project-folders.sqlite3"
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute("CREATE TABLE IF NOT EXISTS folders (project TEXT PRIMARY KEY, path TEXT NOT NULL)")

    def get(self, key: str) -> str | None:
        with closing(sqlite3.connect(self.path)) as database:
            row = database.execute("SELECT path FROM folders WHERE project = ?", (key,)).fetchone()
            return row[0] if row else None

    def set(self, key: str, folder: Path | None):
        with closing(sqlite3.connect(self.path)) as database, database:
            if folder is None:
                database.execute("DELETE FROM folders WHERE project = ?", (key,))
            else:
                database.execute("INSERT INTO folders VALUES (?, ?) "
                                 "ON CONFLICT(project) DO UPDATE SET path = excluded.path", (key, str(folder)))


def resolve_project_folder(folder: str) -> Path:
    if not isinstance(folder, str) or not folder or any(ord(char) < 32 or ord(char) == 127 for char in folder):
        raise ValueError("Укажите путь к папке проекта на этом устройстве.")
    try:
        directory = Path(folder).expanduser()
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError
        directory = directory.resolve(strict=True)
    except (OSError, ValueError, RuntimeError) as error:
        raise ValueError("Укажите существующую папку проекта по абсолютному пути или через ~.") from error
    if any(ord(char) < 32 or ord(char) == 127 for char in str(directory)):
        raise ValueError("В пути к папке есть управляющие символы.")
    return directory


def project_location(sessions: Iterable[Session], key: str, manual: str | None = None) -> ProjectLocation | None:
    candidates = sorted(
        (session for session in sessions if session.project_key == key),
        key=lambda session: (not session.local, -session.updated, session.id),
    )
    if not candidates:
        return None
    if manual is not None:
        return ProjectLocation(manual, True, Path(manual).is_dir(), True)
    saved = next((ProjectLocation(session.cwd, session.local) for session in candidates if session.cwd), ProjectLocation())
    for session in candidates:
        if not session.local or not session.cwd:
            continue
        directory = Path(session.cwd)
        if not directory.is_absolute():
            continue
        try:
            directory = directory.resolve(strict=True)
            if not directory.is_dir():
                continue
            for parent in (directory, *directory.parents):
                marker = parent / ".git"
                if marker.is_dir() or marker.is_file():
                    return ProjectLocation(str(parent), True, True)
            return ProjectLocation(str(directory), True, True)
        except (OSError, ValueError, RuntimeError):
            continue
    return saved


def open_project_folder(path: str):
    if not Path(path).is_dir():
        raise OpenProjectError("Папка проекта больше недоступна.")
    try:
        if sys.platform == "win32":
            os.startfile(path)
            return
        if sys.platform == "darwin":
            command = ["/usr/bin/open", path]
        elif sys.platform.startswith("linux"):
            opener = shutil.which("xdg-open")
            gio = shutil.which("gio") if not opener else None
            if opener:
                command = [opener, path]
            elif gio:
                command = [gio, "open", path]
            else:
                raise OpenProjectError("Для открытия папки нужен xdg-open или gio.")
        else:
            raise OpenProjectError("Открытие папки доступно на Linux, macOS и Windows.")
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            if child.wait(timeout=1):
                raise OpenProjectError("Не удалось открыть папку. Проверьте файловый менеджер графического сеанса.")
        except subprocess.TimeoutExpired:
            Thread(target=child.wait, daemon=True).start()
    except OSError as error:
        raise OpenProjectError("Не удалось открыть папку в файловом менеджере.") from error
