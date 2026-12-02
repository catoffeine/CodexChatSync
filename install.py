# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///

"""Install Chat Sync and provide rclone when it is missing."""

import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from chat_sync.runtime import DATA_DIR, RCLONE_NAME, find_rclone


ROOT = Path(__file__).resolve().parent
RCLONE_VERSION = "v1.76.0"
RCLONE_RELEASE = f"https://downloads.rclone.org/{RCLONE_VERSION}"


def rclone_archive(system: str, machine: str) -> str:
    systems = {"Linux": "linux", "Darwin": "osx", "Windows": "windows"}
    architectures = {
        "x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64",
        "x86": "386", "i386": "386", "i686": "386", "armv7l": "arm-v7",
    }
    allowed = {"linux": {"amd64", "arm64", "386", "arm-v7"}, "osx": {"amd64", "arm64"},
               "windows": {"amd64", "arm64", "386"}}
    os_id = systems.get(system)
    arch = architectures.get(machine.lower())
    if arch not in allowed.get(os_id, ()):
        raise ValueError("Для этой платформы установите rclone через системный менеджер пакетов.")
    return f"rclone-{RCLONE_VERSION}-{os_id}-{arch}.zip"


def unpack_rclone(archive: Path, expected_hash: str, destination: Path):
    with archive.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected_hash.lower():
        raise ValueError("Контрольная сумма архива rclone не совпала.")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = None
    try:
        with ZipFile(archive) as zipped, zipped.open(f"{archive.stem}/{destination.name}") as binary:
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
                staging = Path(stream.name)
                shutil.copyfileobj(binary, stream)
        staging.chmod(0o700)
        os.replace(staging, destination)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def install_rclone(data_dir: Path):
    if find_rclone(data_dir):
        return
    filename = rclone_archive(platform.system(), platform.machine())
    print(f"Загрузка {filename} с downloads.rclone.org…", flush=True)
    with urlopen(f"{RCLONE_RELEASE}/SHA256SUMS", timeout=30) as response:
        checksums = response.read(65536).decode("ascii")
    match = re.search(rf"^([a-f0-9]{{64}})[ \t]+\*?{re.escape(filename)}[ \t]*\r?$", checksums, re.I | re.M)
    if not match:
        raise ValueError("Официальная контрольная сумма для этого архива отсутствует.")
    with tempfile.TemporaryDirectory(prefix="chat-sync-install-") as directory:
        archive = Path(directory) / filename
        with urlopen(f"{RCLONE_RELEASE}/{filename}", timeout=60) as response, archive.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        unpack_rclone(archive, match[1], data_dir / "bin" / RCLONE_NAME)


def main():
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("Установите uv и откройте новый терминал.")
    try:
        install_rclone(DATA_DIR)
        subprocess.run([uv, "tool", "install", "--reinstall", str(ROOT)], check=True)
    except subprocess.CalledProcessError:
        raise SystemExit("Установку Chat Sync завершить не удалось.")
    except (OSError, ValueError, KeyError, BadZipFile) as error:
        raise SystemExit(f"Установка остановлена. {error}")
    print("Для настройки запустите chat-sync config.")


if __name__ == "__main__":
    main()
