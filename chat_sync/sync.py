"""Synchronize individual rollouts through the existing rclone crypt remote."""

from dataclasses import dataclass
import configparser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
from time import time

from .sessions import Session, local_rollout_paths, open_rollout, rollout_history, rollout_id, upload_name, zstd


REMOTE = "codex-crypt"
DEVICE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
DATE_PARTS = re.compile(r"\d{4}/\d{2}/\d{2}")


class SyncError(Exception):
    pass


@dataclass(frozen=True)
class RemoteFile:
    key: str
    size: int
    modified: str

    @property
    def device(self) -> str:
        return self.key.split("/", 1)[0]

    @property
    def filename(self) -> str:
        return self.key.rsplit("/", 1)[-1]

    @property
    def id(self) -> str:
        return rollout_id(self.filename)

    @classmethod
    def from_values(cls, key, size, modified):
        if not isinstance(key, str) or not isinstance(size, int) or not isinstance(modified, str):
            return None
        parts = key.split("/")
        if len(parts) not in (3, 6) or not DEVICE.fullmatch(parts[0]) or parts[1] != "sessions":
            return None
        if not rollout_id(parts[-1]):
            return None
        if len(parts) == 6 and not DATE_PARTS.fullmatch("/".join(parts[2:5])):
            return None
        return cls(key, size, modified)


def split_target(value: str) -> tuple[str, str, str]:
    remote, separator, target = value.partition(":")
    bucket, slash, prefix = target.partition("/")
    if (not separator or not re.fullmatch(r"[\w][\w .-]*", remote)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", bucket)
            or any(char in prefix for char in "\r\n\x00")
            or (slash and any(segment in ("", ".", "..") for segment in prefix.split("/")))):
        raise SyncError("Укажите именованный S3 remote, бакет и допустимый префикс.")
    return remote, bucket, prefix


class Rclone:
    def __init__(self, executable: str):
        self.executable = executable
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith(("RCLONE_CRYPT_", "RCLONE_CONFIG_CODEX_CRYPT_"))
        }

    def run(self, *args: str) -> str:
        try:
            result = subprocess.run(
                [self.executable, "--contimeout", "6s", "--timeout", "25s",
                 "--retries", "1", "--low-level-retries", "2", *args],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=180, env=self.env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except FileNotFoundError as error:
            raise SyncError("rclone не найден. Установите его и добавьте в PATH.") from error
        except subprocess.TimeoutExpired as error:
            raise SyncError("rclone не успел завершить запрос.") from error
        except OSError as error:
            raise SyncError("Не удалось запустить rclone.") from error
        if result.returncode:
            error = result.stderr.lower()
            if any(word in error for word in (b"no such host", b"lookup ", b"operation not permitted", b"network is unreachable")):
                hint = "Облако недоступно. Проверьте сеть и DNS."
            elif any(word in error for word in (b"statuscode: 403", b"accessdenied", b"signaturedoesnotmatch")):
                hint = "S3-хранилище отклонило запрос. Проверьте ключ и разрешения токена."
            else:
                hint = f"rclone не выполнил операцию (код {result.returncode}). Проверьте настройки codex-crypt."
            raise SyncError(hint)
        return result.stdout.decode("utf-8", errors="replace")

    def configured(self) -> bool:
        return bool(shutil.which(self.executable) and f"{REMOTE}:" in self.run("listremotes").splitlines())

    def crypt_config(self):
        config = configparser.ConfigParser(interpolation=None)
        try:
            config.read_string(self.run("config", "redacted", REMOTE))
            return config[REMOTE]
        except (KeyError, configparser.Error) as error:
            raise SyncError("Настройте codex-crypt через chat-sync config.") from error

    def verify_remote(self):
        remote = self.crypt_config()
        try:
            split_target(remote.get("remote", ""))
            valid = (
                remote.get("type") == "crypt"
                and remote.get("filename_encryption", "standard") == "standard"
                and remote.getboolean("directory_name_encryption", fallback=True)
                and not remote.getboolean("no_data_encryption", fallback=False)
                and remote.get("password")
                and remote.get("password2")
            )
        except (ValueError, SyncError):
            valid = False
        if not valid:
            raise SyncError("Настройте codex-crypt поверх S3 с двумя паролями и стандартным шифрованием имён.")

    def count_bucket_entries(self) -> int:
        remote, bucket, _ = split_target(self.crypt_config().get("remote", ""))
        output = self.run("lsf", f"{remote}:{bucket}", "--max-depth", "1")
        return sum(bool(line.strip()) for line in output.splitlines())

    def list_files(self) -> dict[str, RemoteFile]:
        output = self.run(
            "lsjson", f"{REMOTE}:", "--recursive", "--files-only", "--no-mimetype",
            "--include", "rollout-*.jsonl", "--include", "rollout-*.jsonl.zst",
        )
        try:
            items = json.loads(output)
            if not isinstance(items, list):
                raise ValueError
        except ValueError as error:
            raise SyncError("rclone вернул некорректный список файлов.") from error
        files = {}
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("Path"), str):
                continue
            entry = RemoteFile.from_values(item["Path"], item.get("Size"), item.get("ModTime", ""))
            if entry:
                files[entry.key] = entry
        return files

    def download(self, entry: RemoteFile, destination: Path):
        self.run("copyto", f"{REMOTE}:{entry.key}", str(destination), "--ignore-times")

    def upload(self, source: Path, key: str):
        self.run("copyto", str(source), f"{REMOTE}:{key}", "--ignore-times")

    def delete(self, key: str):
        self.run("deletefile", f"{REMOTE}:{key}")


@dataclass(frozen=True)
class ProbeResult:
    available: bool
    text: str


@dataclass(frozen=True)
class CloudHealth:
    bucket: ProbeResult
    crypt: ProbeResult
    checked_at: float


def probe_cloud(transport: Rclone) -> CloudHealth:
    try:
        total = transport.count_bucket_entries()
        bucket = ProbeResult(True, f"Записей верхнего уровня — {total}.")
    except SyncError as error:
        bucket = ProbeResult(False, str(error))

    try:
        transport.verify_remote()
        files = transport.list_files()
        devices = {entry.device for entry in files.values()}
        sessions = {(entry.device, entry.id) for entry in files.values()}
        crypt = ProbeResult(True, f"Распознано сессий — {len(sessions)}, устройств — {len(devices)}.")
    except SyncError as error:
        crypt = ProbeResult(False, str(error))
    return CloudHealth(bucket, crypt, time())


class Library:
    def __init__(self, root: Path, device: str, transport: Rclone):
        self.root = root
        self.device = device
        self.transport = transport
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cache = self.root / "cache"
        self.cache.mkdir(mode=0o700, exist_ok=True)
        self.index = self.root / "cloud.json"

    def read_index(self) -> dict[str, RemoteFile]:
        try:
            with self.index.open(encoding="utf-8") as file:
                values = json.load(file)
        except FileNotFoundError:
            return {}
        except (ValueError, OSError) as error:
            raise SyncError("Не удалось прочитать локальный каталог облака.") from error
        if not isinstance(values, dict):
            raise SyncError("Не удалось прочитать локальный каталог облака.")
        files = {}
        for key, value in values.items():
            if isinstance(value, dict):
                entry = RemoteFile.from_values(key, value.get("size"), value.get("modified"))
                if entry:
                    files[entry.key] = entry
        return files

    def save_index(self, files: dict[str, RemoteFile]):
        staging = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root, delete=False) as file:
                staging = Path(file.name)
                json.dump({key: {"size": entry.size, "modified": entry.modified}
                           for key, entry in files.items()}, file)
            os.replace(staging, self.index)
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)

    def cache_path(self, entry: RemoteFile) -> Path:
        identity = json.dumps([entry.key, entry.size, entry.modified]).encode()
        return self.cache / hashlib.sha256(identity).hexdigest() / entry.filename

    def receive(self, progress) -> tuple[dict[str, RemoteFile], int]:
        self.transport.verify_remote()
        files = self.transport.list_files()
        targets = [entry for entry in files.values() if not self.cache_path(entry).is_file()]
        for number, entry in enumerate(targets, 1):
            progress(f"Получение сессий · {number} из {len(targets)}")
            destination = self.cache_path(entry)
            destination.parent.mkdir(mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.cache) as temporary:
                staging = Path(temporary) / entry.filename
                self.transport.download(entry, staging)
                if entry.size >= 0 and staging.stat().st_size != entry.size:
                    raise SyncError("Размер полученной сессии изменился. Обновите облако ещё раз.")
                staging.chmod(0o600)
                os.replace(staging, destination)
        self.save_index(files)
        self.clean_cache(files)
        return files, len(targets)

    def refresh(self, progress) -> str:
        _, received = self.receive(progress)
        return f"Облако обновлено · получено копий: {received}"

    def clean_cache(self, files: dict[str, RemoteFile]):
        active = {self.cache_path(entry).parent for entry in files.values()}
        for directory in self.cache.iterdir():
            if directory in active or directory.is_symlink() or not re.fullmatch(r"[a-f0-9]{64}", directory.name):
                continue
            shutil.rmtree(directory, ignore_errors=True)

    def own_files(self) -> dict[str, RemoteFile]:
        self.transport.verify_remote()
        own = {key: entry for key, entry in self.transport.list_files().items() if entry.device == self.device}
        current = {key: entry for key, entry in self.read_index().items() if entry.device != self.device}
        current.update(own)
        self.save_index(current)
        return current

    def synchronize(self, sessions: list[Session], progress, *, selected: bool = False) -> str:
        current, received = self.receive(progress)
        copies = {}
        for entry in sorted(current.values(), key=lambda entry: (entry.key.endswith(".zst"), entry.key)):
            copies.setdefault(entry.id, []).append(entry)
        if not selected:
            owned = {entry.id for entry in current.values() if entry.device == self.device}
            sessions = [session for session in sessions if session.id in owned]
        sent = conflicts = skipped = 0
        for number, session in enumerate(sessions, 1):
            if not session.local or session.device != self.device or rollout_id(session.path.name) != session.id:
                raise SyncError("Публиковать можно только исходные сессии этого устройства.")
            progress(f"Сравнение сессий · {number} из {len(sessions)}")
            cloud = copies.get(session.id, ())
            key = next((entry.key for entry in cloud if entry.device == self.device),
                       f"{self.device}/sessions/{upload_name(session.path)}")
            with tempfile.TemporaryDirectory(dir=self.root) as temporary:
                staging = Path(temporary) / PurePosixPath(key).name
                try:
                    target = zstd.open(staging, "wb") if key.endswith(".zst") else staging.open("wb")
                    with target, open_rollout(session.path) as source:
                        shutil.copyfileobj(source, target)
                    local_history = rollout_history(staging, session.id)
                    cloud_histories = [rollout_history(self.cache_path(entry), entry.id) for entry in cloud]
                except (OSError, EOFError, ValueError, zstd.ZstdError):
                    skipped += 1
                    continue
                divergent = [entry for entry, history in zip(cloud, cloud_histories)
                             if not local_history.startswith(history) and not history.startswith(local_history)]
                if divergent:
                    conflicts += 1
                if any(entry.key == key for entry in divergent):
                    continue
                if any(history.startswith(local_history) for history in cloud_histories):
                    continue
                self.transport.upload(staging, key)
                current[key] = RemoteFile(key, staging.stat().st_size, "")
                self.save_index(current)
                sent += 1
        result = f"Отправлено: {sent} · получено копий: {received}"
        if conflicts:
            result += f" · чатов с разошедшимися ветками: {conflicts}"
        if skipped:
            result += f" · файлов, которые не удалось сравнить: {skipped}"
        self.clean_cache(current)
        return result

    def unpublish(self, identifiers: set[str], progress) -> str:
        current = self.own_files()
        targets = [entry for entry in current.values() if entry.device == self.device and entry.id in identifiers]
        for number, entry in enumerate(targets, 1):
            progress(f"Удаление из облака · {number} из {len(targets)}")
            self.transport.delete(entry.key)
            del current[entry.key]
            self.save_index(current)
        self.clean_cache(current)
        return f"Снято с синхронизации: {len({entry.id for entry in targets})}"


    def delete_sessions(self, codex_home: Path, sessions: list[Session], identifiers: set[str], progress) -> str:
        local = [session for session in sessions if session.local]
        executable = shutil.which("codex") if local else None
        if local and not executable:
            raise SyncError("Для удаления исходной сессии установите Codex CLI и добавьте его в PATH.")

        indexed = self.read_index()
        progress("Проверка облачных копий…")
        if self.transport.configured():
            self.transport.verify_remote()
            copies = self.transport.list_files()
        elif any(entry.id in identifiers for entry in indexed.values()):
            raise SyncError("Настройте codex-crypt, чтобы проверить и удалить облачные копии.")
        else:
            copies = {}

        targets = [entry for entry in copies.values() if entry.id in identifiers]
        if any(entry.device != self.device for entry in targets):
            raise SyncError("Найдены облачные копии другого устройства. Снимите их с синхронизации на том устройстве.")

        for number, entry in enumerate(targets, 1):
            progress(f"Удаление облачных копий · {number} из {len(targets)}")
            self.transport.delete(entry.key)
            if entry.key in indexed:
                del indexed[entry.key]
                self.save_index(indexed)

        progress("Удаление скачанных копий…")
        for directory in self.cache.iterdir():
            if directory.is_symlink() or not directory.is_dir() or not re.fullmatch(r"[a-f0-9]{64}", directory.name):
                continue
            for path in directory.iterdir():
                if rollout_id(path.name) in identifiers:
                    path.unlink(missing_ok=True)
        remaining = {key: entry for key, entry in indexed.items() if entry.id not in identifiers}
        if remaining != indexed:
            self.save_index(remaining)

        local_ids = {session.id for session in local}
        local.sort(key=lambda session: session.parent_id in local_ids)
        for number, session in enumerate(local, 1):
            # Codex can already have removed a selected descendant with its parent.
            if not session.path.is_file() and not any(
                rollout_id(path.name) == session.id and path.is_file() for path in local_rollout_paths(codex_home)
            ):
                continue
            progress(f"Удаление исходников Codex · {number} из {len(local)}")
            try:
                result = subprocess.run(
                    [executable, "delete", "--force", session.id],
                    cwd=codex_home, env={**os.environ, "CODEX_HOME": str(codex_home)},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=120, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except (OSError, subprocess.TimeoutExpired):
                result = None
            if result is None or result.returncode:
                prefix = "Облачные копии удалены. " if targets else ""
                raise SyncError(prefix + f"Codex подтвердил удаление {number - 1} из {len(local)} исходников. "
                                "Закройте открытые сессии и повторите операцию.")

        return "Сессия удалена навсегда"
