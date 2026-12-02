"""Prepare an existing branch for continuation through the local Codex CLI."""

from contextlib import suppress
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import tempfile
from threading import Thread
from uuid import UUID

from .sessions import Session, local_rollout_paths, open_rollout, rollout_history, rollout_id, zstd
from .sync import SyncError


def fork_branch(codex_home: Path, session: Session, cwd: Path) -> str:
    executable = shutil.which("codex")
    if not executable:
        raise SyncError("Для продолжения облачной ветки установите Codex CLI.")
    try:
        with tempfile.TemporaryDirectory(prefix="chat-sync-branch-") as temporary:
            path = Path(temporary) / session.path.name.removesuffix(".zst")
            with open_rollout(session.path) as source, path.open("wb") as target:
                shutil.copyfileobj(source, target)
            rollout_history(path, session.id)
            identifier = fork_rollout(executable, codex_home, session.id, path, cwd)
            if not any(rollout_id(item.name) == identifier and item.is_file()
                       for item in local_rollout_paths(codex_home)):
                raise SyncError("Codex не сохранил новую сессию на диске.")
            return identifier
    except (OSError, EOFError, ValueError, zstd.ZstdError) as error:
        raise SyncError("Не удалось подготовить файл выбранной ветки.") from error


def fork_rollout(executable: str, home: Path, identifier: str, path: Path, cwd: Path) -> str:
    replies = Queue()
    with subprocess.Popen(
        [executable, "app-server", "--listen", "stdio://"],
        cwd=cwd, env={**os.environ, "CODEX_HOME": str(home)},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        def read_replies():
            try:
                for line in process.stdout:
                    try:
                        value = json.loads(line)
                    except (UnicodeError, ValueError):
                        continue
                    if isinstance(value, dict) and value.get("id") in (1, 2) and "method" not in value:
                        replies.put(value)
            finally:
                replies.put(None)

        def send(message):
            process.stdin.write(json.dumps(message).encode() + b"\n")
            process.stdin.flush()

        def request(number, method, params):
            send({"id": number, "method": method, "params": params})
            response = replies.get(timeout=20)
            result = response and response.get("result")
            if not isinstance(result, dict):
                raise SyncError("Codex не смог подготовить ветку. Проверьте поддержку thread/fork в вашей версии CLI.")
            return result

        reader = Thread(target=read_replies, daemon=True)
        reader.start()
        try:
            request(1, "initialize", {
                "clientInfo": {"name": "chat-sync", "version": "0.2.0"},
                "capabilities": {"experimentalApi": True},
            })
            send({"method": "initialized"})
            result = request(2, "thread/fork", {
                "threadId": identifier, "path": str(path), "cwd": str(cwd), "excludeTurns": True,
            })
            thread = result.get("thread")
            new_id = str(UUID(str(thread.get("id")))) if isinstance(thread, dict) else ""
            if not new_id or new_id == identifier:
                raise ValueError("Codex did not create a new thread")
            return new_id
        except Empty as error:
            raise SyncError("Codex не успел подготовить выбранную ветку.") from error
        except (OSError, ValueError) as error:
            raise SyncError("Codex не подтвердил создание новой сессии.") from error
        finally:
            with suppress(OSError):
                process.stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
            reader.join(timeout=1)
