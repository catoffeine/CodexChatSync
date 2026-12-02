"""Paths used by the application and its bootstrap installer."""

import os
from pathlib import Path
import shutil


DATA_DIR = Path.home() / ".codex-chat-sync"
RCLONE_NAME = "rclone.exe" if os.name == "nt" else "rclone"


def find_rclone(data_dir: Path) -> str | None:
    executable = shutil.which("rclone")
    if executable:
        return executable
    for path in (data_dir / "bin" / RCLONE_NAME, Path.home() / ".local/bin" / RCLONE_NAME):
        if path.is_file() and (os.name == "nt" or os.access(path, os.X_OK)):
            return str(path)
    return None
