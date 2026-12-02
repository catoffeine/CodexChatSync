"""Read Codex rollouts without modifying the original files."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit

try:
    from compression import zstd
except ImportError:
    import zstandard as zstd


ROLLOUT = re.compile(
    r"rollout-(?P<date>\d{4}-\d{2}-\d{2})T\d{2}-\d{2}-\d{2}-"
    r"(?P<id>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl(?:\.zst)?",
    re.IGNORECASE,
)
INJECTED = (
    "<environment_context>", "<permissions instructions>", "<skills_instructions>",
    "<collaboration_mode>", "<user_action>", "<subagent_notification>",
    "# AGENTS.md instructions", "# Context from my IDE setup:",
)
EVENT_ROLES = {
    "user_message": "user",
    "agent_message": "assistant",
    "assistant_message": "assistant",
}
TOOL_CALLS = {"function_call", "custom_tool_call", "web_search_call", "local_shell_call"}
TOOL_OUTPUTS = {"function_call_output", "custom_tool_call_output"}


@dataclass(frozen=True)
class Message:
    role: str
    text: str
    timestamp: str


@dataclass(frozen=True)
class Session:
    id: str
    path: Path
    device: str
    local: bool
    project: str
    project_key: str
    cwd: str
    title: str
    messages: tuple[Message, ...]
    updated: float
    parent_id: str | None

    @property
    def date(self) -> str:
        return datetime.fromtimestamp(self.updated).strftime("%d.%m.%Y")


def rollout_id(name: str) -> str | None:
    match = ROLLOUT.fullmatch(name)
    return match["id"].lower() if match else None


def local_rollout_paths(codex_home: Path):
    for subdir in ("sessions", "archived_sessions"):
        for path in (codex_home / subdir).rglob("rollout-*.jsonl*"):
            if rollout_id(path.name) and not path.is_symlink():
                yield path


def upload_name(path: Path) -> str:
    match = ROLLOUT.fullmatch(path.name)
    if not match:
        raise ValueError("Неподдерживаемое имя файла сессии.")
    return str(PurePosixPath(*match["date"].split("-"), path.name.removesuffix(".zst")))


def open_rollout(path: Path):
    if path.name.endswith(".zst"):
        return zstd.open(path, "rb")
    return path.open("rb")


def rollout_history(path: Path, identifier: str) -> bytes:
    """Return fixed-width record hashes so prefix tests respect JSONL record boundaries."""
    records = bytearray()
    with open_rollout(path) as file:
        for line in file:
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("Invalid rollout record")
            if record.get("type") == "session_meta":
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    raise ValueError("Invalid rollout metadata")
                meta = payload.get("meta", payload)
                if not isinstance(meta, dict) or meta.get("id", identifier) != identifier:
                    raise ValueError("Rollout ID mismatch")
            canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
            records.extend(sha256(canonical.encode()).digest())
    if not records:
        raise ValueError("Empty rollout")
    return bytes(records)


def project_identity(cwd: str, origin: str) -> tuple[str, str]:
    if origin:
        try:
            if "://" in origin:
                url = urlsplit(origin)
                host, repo = url.hostname, url.path
            else:
                ssh = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):(.+)", origin)
                host, repo = ssh.groups() if ssh else ("", "")
            repo = repo.strip("/").removesuffix(".git")
            if host and repo:
                return repo.rsplit("/", 1)[-1], f"git:{host.casefold()}/{repo.casefold()}"
        except ValueError:
            pass
    parts = cwd.replace(chr(92), "/").rstrip("/").split("/")
    name = parts[-1] if parts and not re.fullmatch(r"[a-zA-Z]:", parts[-1]) else ""
    return (name, f"folder:{name.casefold()}") if name else ("Без проекта", "unknown")


def message_from_record(kind: str, payload: dict, timestamp: str) -> Message | None:
    item_type = payload.get("type")
    if kind == "event_msg" and isinstance(item_type, str) and item_type in EVENT_ROLES:
        role, text = EVENT_ROLES[item_type], payload.get("message", "")
    elif kind == "response_item" and item_type == "message":
        role = payload.get("role")
        if role not in ("user", "assistant"):
            return None
        content = payload.get("content")
        text = "\n".join(
            item["text"] for item in (content if isinstance(content, list) else [])
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
        if role == "user" and text.lstrip().startswith(INJECTED):
            return None
    elif kind == "response_item" and isinstance(item_type, str) and item_type in TOOL_CALLS | TOOL_OUTPUTS:
        role = "tool"
        if item_type in TOOL_CALLS:
            name = payload.get("name") or item_type
            details = payload.get("arguments") or payload.get("input") or payload.get("action") or ""
        else:
            name, details = "Результат инструмента", payload.get("output", "")
        if not isinstance(details, str):
            details = json.dumps(details, ensure_ascii=False)
        text = f"{name}\n{details[:8000]}"
        if len(details) > 8000:
            text += "\n…"
    else:
        return None
    if isinstance(text, str) and text.strip():
        return Message(role, text.strip(), timestamp)
    return None


def read_session(path: Path, device: str, local: bool) -> Session | None:
    identifier = rollout_id(path.name)
    if not identifier:
        return None
    cwd = origin = ""
    parent_id = None
    meta_found = False
    messages: list[Message] = []
    last_turn: tuple[Message, str] | None = None
    updated = None
    with open_rollout(path) as file:
        for line in file:
            try:
                record = json.loads(line)
            except (UnicodeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            timestamp = record.get("timestamp")
            timestamp = timestamp if isinstance(timestamp, str) else ""
            if timestamp:
                try:
                    date = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                    elapsed = (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
                    updated = elapsed if updated is None else max(updated, elapsed)
                except (ValueError, OverflowError, OSError):
                    pass
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = record.get("type")
            if kind == "session_meta" and not meta_found:
                meta_found = True
                meta = payload.get("meta")
                meta = meta if isinstance(meta, dict) else payload
                git = payload.get("git") or meta.get("git")
                cwd = meta["cwd"] if isinstance(meta.get("cwd"), str) else ""
                parent = meta.get("parent_thread_id")
                source = meta.get("source")
                subagent = source.get("subagent") if isinstance(source, dict) else None
                spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
                if not parent and isinstance(spawn, dict):
                    parent = spawn.get("parent_thread_id")
                if isinstance(parent, str):
                    parent_id = parent.lower()
                if isinstance(git, dict) and isinstance(git.get("repository_url"), str):
                    origin = git["repository_url"]
            message = message_from_record(kind, payload, timestamp)
            if not message:
                continue
            if message.role != "tool":
                if last_turn:
                    previous, previous_kind = last_turn
                    if previous_kind != kind and (previous.role, previous.text) == (message.role, message.text):
                        last_turn = None
                        continue
                last_turn = message, kind
            messages.append(message)
    if not meta_found and not messages:
        return None
    if updated is None:
        updated = path.stat().st_mtime
    project, key = project_identity(cwd, origin)
    first = next((message.text for message in messages if message.role == "user"), "")
    title = " ".join(first.split())[:130] or "Сессия без сообщения"
    return Session(identifier, path, device, local, project, key, cwd, title, tuple(messages), updated, parent_id)
