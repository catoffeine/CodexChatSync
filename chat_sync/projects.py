"""Resolve saved project paths and open local directories in the desktop file manager."""

from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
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


def project_location(sessions: Iterable[Session], key: str) -> ProjectLocation | None:
    candidates = sorted(
        (session for session in sessions if session.project_key == key),
        key=lambda session: (not session.local, -session.updated, session.id),
    )
    if not candidates:
        return None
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
