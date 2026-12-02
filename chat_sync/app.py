"""Loopback Flask interface for browsing and synchronizing Codex chats."""

from collections import Counter
from dataclasses import asdict, dataclass
from hashlib import sha256
import hmac
import os
from pathlib import Path
import secrets
from shlex import quote
import sqlite3
from threading import Lock, Thread
from time import monotonic, time
from types import MappingProxyType

from flask import Flask, abort, jsonify, render_template, request

from .continuation import fork_branch
from .projects import OpenProjectError, ProjectFolders, open_project_folder, project_location, resolve_project_folder
from .sessions import Session, local_rollout_paths, read_session, rollout_history, zstd
from .sync import Library, SyncError, probe_cloud


SYNC_ACTIONS = ("sync", "refresh", "publish", "publish-shared", "unpublish", "delete")
DELETE_HOLD_SECONDS = 2
DELETE_HOLD_EXPIRY = 30


@dataclass(frozen=True)
class DeletePlan:
    ids: tuple[str, ...]
    projects: tuple[str, ...] = ()
    include_descendants: bool = False


@dataclass(frozen=True)
class Snapshot:
    sessions: dict[str, Session]
    owners: dict[str, tuple[str, ...]]
    skipped: int
    cloud_known: bool
    branches: dict[str, tuple[tuple[str, Session], ...]]

    def versions(self, session: Session) -> tuple[tuple[str, Session], ...]:
        return self.branches.get(session.id, (("local", session),))

    def preferred(self, session: Session) -> Session:
        return self.versions(session)[0][1]

    def updated(self, session: Session) -> float:
        return max(item.updated for _, item in self.versions(session))


class Catalog:
    def __init__(self, codex_home: Path, library: Library):
        self.home = codex_home
        self.library = library
        self.parsed = {}
        self.histories = {}

    def scan(self) -> Snapshot:
        files = self.library.read_index()
        sources = [(path, self.library.device, True, "local") for path in local_rollout_paths(self.home)]
        for entry in files.values():
            path = self.library.cache_path(entry)
            if path.is_file():
                sources.append((path, entry.device, False, sha256(entry.key.encode()).hexdigest()))

        parsed = {}
        sessions = {}
        candidates = {}
        skipped = 0
        for path, device, local, source in sources:
            if path.is_symlink():
                continue
            try:
                stat = path.stat()
                version = (path, device, local, stat.st_mtime_ns, stat.st_size)
                session = self.parsed.get(version) or read_session(path, device, local)
            except (OSError, EOFError, ValueError, zstd.ZstdError):
                skipped += 1
                continue
            if not session:
                continue
            parsed[version] = session
            candidates.setdefault(session.id, []).append((source, session, version))
            previous = sessions.get(session.id)
            if not previous or (session.local, session.updated) > (previous.local, previous.updated):
                sessions[session.id] = session
        self.parsed = parsed

        branches = {}
        histories = {}
        for identifier, versions in candidates.items():
            canonical = sessions[identifier]
            versions = [item for item in versions if not item[1].local or item[1] is canonical]
            if len(versions) == 1:
                source, session, _ = versions[0]
                if source != "local":
                    branches[identifier] = ((source, session),)
                continue
            versions.sort(key=lambda item: (not item[1].local, -item[1].updated, item[0]))
            distinct = {}
            for source, session, signature in versions:
                try:
                    history = self.histories.get(signature) or rollout_history(session.path, identifier)
                except (OSError, EOFError, ValueError, zstd.ZstdError):
                    history = None
                histories[signature] = history
                distinct.setdefault(history or source, (source, session))
            branches[identifier] = tuple(
                item for history, item in distinct.items()
                if not isinstance(history, bytes) or not any(
                    isinstance(other, bytes) and len(other) > len(history) and other.startswith(history)
                    for other in distinct
                )
            )
        self.histories = histories

        owners = {}
        for file in files.values():
            owners.setdefault(file.id, set()).add(file.device)
        return Snapshot(
            MappingProxyType(sessions),
            MappingProxyType({key: tuple(sorted(devices)) for key, devices in owners.items()}),
            skipped,
            self.library.index.is_file(),
            MappingProxyType(branches),
        )


class Coordinator:
    def __init__(self, catalog: Catalog):
        self.catalog = catalog
        self.lock = Lock()
        self.continuation_lock = Lock()
        try:
            self.snapshot = catalog.scan()
            self.job = {"running": False, "text": "", "error": False}
        except (OSError, SyncError):
            empty = MappingProxyType({})
            self.snapshot = Snapshot(empty, empty, 0, False, empty)
            self.job = {"running": False, "text": "Не удалось открыть локальную библиотеку.", "error": True}
        self.thread = None
        self.sync = None
        self.delete_holds: dict[str, tuple[DeletePlan, float]] = {}
        self.cloud_thread = None
        self.cloud_generation = 0
        self.cloud = {"running": False, "result": None}

    def state(self):
        with self.lock:
            return self.snapshot, {**self.job, "sync": self.sync}

    def set_job(self, job: dict):
        self.job = job
        if job.get("action") in SYNC_ACTIONS:
            self.sync = {key: job[key] for key in ("running", "text", "error", "action", "finished_at")}

    def cloud_state(self):
        with self.lock:
            return self.cloud

    def start_cloud_check(self, *, restart: bool = False):
        with self.lock:
            if restart or not self.cloud["running"]:
                self.cloud = {**self.cloud, "running": True}
                self.cloud_generation += 1
                self.cloud_thread = Thread(target=self.check_cloud, args=(self.cloud_generation,), daemon=True)
                self.cloud_thread.start()
            return self.cloud

    def check_cloud(self, generation: int):
        result = asdict(probe_cloud(self.catalog.library.transport))
        with self.lock:
            if generation == self.cloud_generation:
                self.cloud = {"running": False, "result": result}

    def deletable(self, identifier: str) -> bool:
        session = self.snapshot.sessions.get(identifier)
        return bool(session and (session.local or self.catalog.library.device in self.snapshot.owners.get(identifier, ())))

    def start_delete_hold(self, ids: tuple[str, ...], projects: tuple[str, ...], count: int | None,
                          *, include_descendants: bool = False):
        with self.lock:
            if self.job["running"]:
                return None, None, "Другая операция уже выполняется.", 409
            if projects:
                items = self.snapshot.sessions.values()
                ids = tuple(sorted(item.id for item in items if item.project_key in projects))
                found = {item.project_key for item in items if item.project_key in projects}
                if len(ids) != count or found != set(projects):
                    return None, None, "Состав проектов изменился. Перечитайте список и повторите выбор.", 409
            if not ids or any(not self.deletable(item) for item in ids):
                return None, None, "Выбранные чаты должны быть исходниками или облачными копиями этого устройства.", 400

            now = monotonic()
            self.delete_holds = {key: value for key, value in self.delete_holds.items()
                                 if now - value[1] < DELETE_HOLD_EXPIRY}
            token = secrets.token_urlsafe(24)
            plan = DeletePlan(ids, projects, include_descendants)
            self.delete_holds[token] = plan, now
            return token, plan, "", 201

    def start(self, action: str, identifiers: list[str], delete_hold: str | None = None):
        with self.lock:
            if self.job["running"] or self.continuation_lock.locked():
                return "Другая операция уже выполняется.", 409
            sessions = self.snapshot.sessions
            device = self.catalog.library.device
            if action in ("publish", "sync") and any(
                    identifier not in sessions or not sessions[identifier].local for identifier in identifiers):
                return "Выберите локальные сессии.", 400
            if action == "unpublish" and any(device not in self.snapshot.owners.get(identifier, ()) for identifier in identifiers):
                return "Выберите сессии, опубликованные с этого устройства.", 400
            plan = None
            if action == "delete":
                hold = self.delete_holds.pop(delete_hold, None)
                if (not hold or hold[0].ids != tuple(sorted(identifiers))
                        or not DELETE_HOLD_SECONDS <= monotonic() - hold[1] < DELETE_HOLD_EXPIRY):
                    return "Удерживайте кнопку удаления до завершения подтверждения.", 400
                if any(not self.deletable(item) for item in identifiers):
                    return "Выбранные чаты больше недоступны для удаления.", 409
                plan = hold[0]
            self.set_job({"running": True, "text": "Подготовка…", "error": False, "action": action, "finished_at": None})
            self.thread = Thread(target=self.run, args=(action, identifiers, plan))
            self.thread.start()
        return "", 202

    def progress(self, text: str):
        with self.lock:
            self.set_job({**self.job, "text": text})

    def run(self, action: str, identifiers: list[str], plan: DeletePlan | None):
        library = self.catalog.library
        text = "Локальные сессии обновлены"
        error = False
        try:
            if action == "refresh":
                text = library.refresh(self.progress)
            elif action in ("sync", "publish", "publish-shared"):
                latest = self.catalog.scan().sessions
                if any(identifier not in latest or not latest[identifier].local for identifier in identifiers):
                    raise SyncError("Исходная сессия перемещена или недоступна. Перечитайте локальные чаты.")
                copies = ([latest[identifier] for identifier in identifiers] if identifiers
                          else [session for session in latest.values() if session.local])
                text = library.synchronize(copies, self.progress, selected=bool(identifiers))
            elif action == "unpublish":
                text = library.unpublish(set(identifiers), self.progress)
            elif plan is not None:
                latest = self.catalog.scan().sessions
                roots = set(plan.ids)
                if not roots.issubset(latest):
                    raise SyncError("Список чатов изменился. Перечитайте локальную библиотеку.")
                if plan.projects and {item.id for item in latest.values() if item.project_key in plan.projects} != roots:
                    raise SyncError("Состав проектов изменился. Перечитайте список и заново подтвердите удаление.")

                children = {}
                for item in latest.values():
                    if item.parent_id:
                        children.setdefault(item.parent_id, []).append(item.id)
                related = set()
                pending = list(roots)
                while pending:
                    current = pending.pop()
                    if current not in related:
                        related.add(current)
                        pending.extend(children.get(current, ()))
                if not plan.include_descendants and related != roots:
                    hint = "Добавьте их проекты" if plan.projects else "Отметьте также дочерние чаты"
                    raise SyncError(f"Найдены дочерние чаты за пределами выбора. {hint} и повторите удаление.")
                text = library.delete_sessions(self.catalog.home, [latest[item] for item in sorted(related)],
                                               related, self.progress)
                if plan.projects:
                    text = f"Удалено проектов: {len(plan.projects)} · чатов: {len(related)}"
                elif not plan.include_descendants:
                    text = f"Удалено чатов: {len(related)}"
                identifiers = sorted(related)
        except SyncError as exc:
            text, error = str(exc), True
        except (OSError, EOFError, ValueError, zstd.ZstdError):
            text, error = "Не удалось обработать файл сессии или локальный кэш.", True
        finally:
            if action in SYNC_ACTIONS:
                self.start_cloud_check(restart=True)
            try:
                snapshot = self.catalog.scan()
            except (OSError, SyncError):
                snapshot = self.snapshot
                text, error = "Не удалось перечитать локальную библиотеку.", True
            with self.lock:
                self.snapshot = snapshot
                self.set_job({
                    "running": False, "text": text, "error": error, "action": action,
                    "finished_at": time(), "ids": identifiers if not error else [],
                })

    def join(self):
        if self.thread is not None:
            self.thread.join()


def summary(session: Session, snapshot: Snapshot, device: str) -> dict:
    owners = snapshot.owners.get(session.id, ())
    canonical = snapshot.sessions[session.id]
    return {
        "id": session.id,
        "title": session.title,
        "project": canonical.project,
        "project_key": canonical.project_key,
        "device": session.device,
        "local": canonical.local,
        "branch_count": len(snapshot.versions(canonical)),
        "date": session.date,
        "updated": snapshot.updated(canonical),
        "owners": owners,
        "can_remove": device in owners,
        "can_delete": canonical.local or device in owners,
    }


def matches(session: Session, terms: list[str]) -> bool:
    if not terms:
        return True
    metadata = f"{session.title}\n{session.project}\n{session.cwd}\n{session.device}".casefold()
    search = [term for term in terms if term not in metadata]
    for message in session.messages:
        if not search:
            break
        if message.role in ("user", "assistant"):
            text = message.text.casefold()
            search = [term for term in search if term not in text]
    return not search


def create_app(codex_home: Path, library: Library) -> Flask:
    app = Flask(__name__)
    app.config.update(TRUSTED_HOSTS=["127.0.0.1", "localhost"], MAX_CONTENT_LENGTH=64_000)
    coordinator = Coordinator(Catalog(codex_home, library))
    folders = ProjectFolders(library.root)
    app.extensions["coordinator"] = coordinator
    token = secrets.token_urlsafe(32)

    @app.errorhandler(sqlite3.Error)
    def folder_settings_error(error):
        return jsonify(error="Не удалось открыть или сохранить настройки папок проектов."), 503

    @app.before_request
    def require_local_client():
        if request.path.startswith("/api/"):
            supplied = request.headers.get("X-Chat-Sync-Token", "")
            if not hmac.compare_digest(supplied.encode(), token.encode()):
                abort(403)

    @app.after_request
    def protect_local_data(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.path.startswith("/api/") or request.path == "/":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        return render_template("index.html", token=token, device=library.device)

    @app.get("/api/library")
    def list_sessions():
        snapshot, job = coordinator.state()
        ordered = sorted(snapshot.sessions.values(), key=lambda item: (-snapshot.updated(item), item.id))
        counts = Counter(item.project_key for item in ordered)
        latest_sessions = {}
        for item in ordered:
            latest_sessions.setdefault(item.project_key, item)
        latest_first = sorted(latest_sessions.values(),
                              key=lambda item: (-snapshot.updated(item), item.project.casefold(), item.project_key))
        projects = [
            {"key": item.project_key, "name": item.project, "count": counts[item.project_key]}
            for item in latest_first
        ]
        terms = request.args.get("q", "")[:400].casefold().split()
        return jsonify(
            projects=projects,
            sessions=[summary(snapshot.preferred(item), snapshot, library.device) for item in ordered if any(
                matches(version, terms) for _, version in snapshot.versions(item)
            )],
            total=len(ordered),
            skipped=snapshot.skipped,
            local_count=sum(item.local for item in snapshot.sessions.values()),
            peer_count=sum(not item.local or any(owner != library.device for owner in snapshot.owners.get(item.id, ()))
                           for item in snapshot.sessions.values()),
            shared_count=sum(library.device in owners for owners in snapshot.owners.values()),
            cloud_known=snapshot.cloud_known,
            job=job,
        )

    @app.get("/api/project-folder")
    @app.post("/api/project-folder")
    def project_folder():
        if request.method == "POST":
            body = request.get_json(silent=True)
            key = body.get("key") if isinstance(body, dict) else None
        else:
            key = request.args.get("key")
        if not isinstance(key, str) or not key:
            return jsonify(error="Укажите проект."), 400
        snapshot, _ = coordinator.state()
        sessions = snapshot.sessions.values()
        location = project_location(sessions, key, folders.get(key))
        if location is None:
            return jsonify(error="Проект отсутствует в локальной библиотеке."), 404
        if request.method == "GET":
            return jsonify(asdict(location))
        if "cwd" in body:
            try:
                folder = None if body["cwd"] is None else resolve_project_folder(body["cwd"])
            except ValueError as error:
                return jsonify(error=str(error)), 400
            folders.set(key, folder)
            return jsonify(asdict(project_location(sessions, key, str(folder) if folder is not None else None)))
        if not location.can_open:
            return jsonify(error="Локальная папка проекта недоступна."), 409
        try:
            open_project_folder(location.path)
        except OpenProjectError as error:
            return jsonify(error=str(error)), 503
        return jsonify(opened=True)

    @app.get("/api/chats/<identifier>")
    def chat(identifier):
        snapshot, _ = coordinator.state()
        canonical = snapshot.sessions.get(identifier)
        if canonical is None:
            return jsonify(error="Сессия отсутствует в локальной библиотеке."), 404
        versions = snapshot.versions(canonical)
        branch = request.args.get("branch")
        source, session = next((item for item in versions if item[0] == branch), versions[0])
        location = project_location(snapshot.sessions.values(), canonical.project_key, folders.get(canonical.project_key))
        return jsonify(
            **summary(session, snapshot, library.device),
            cwd=session.cwd,
            local_folder=location.path if location and (location.can_open or location.manual) else "",
            branch=source,
            source_local=session.local,
            branches=[{"id": key, "device": item.device, "local": item.local, "updated": item.updated}
                      for key, item in versions],
            messages=[asdict(message) for message in session.messages],
        )

    @app.post("/api/chats/<identifier>/continue")
    def continue_chat(identifier):
        with coordinator.lock:
            if coordinator.job["running"] or not coordinator.continuation_lock.acquire(blocking=False):
                return jsonify(error="Дождитесь завершения текущей операции."), 409
            snapshot = coordinator.snapshot
        try:
            body = request.get_json(silent=True)
            source = body.get("branch") if isinstance(body, dict) else None
            canonical = snapshot.sessions.get(identifier)
            if not canonical or not isinstance(source, str):
                return jsonify(error="Выберите существующую ветку."), 400
            session = dict(snapshot.versions(canonical)).get(source)
            if not session:
                return jsonify(error="Эта ветка обновилась. Откройте чат заново."), 409
            folder = body.get("cwd")
            if folder is None:
                location = project_location(snapshot.sessions.values(), canonical.project_key,
                                            folders.get(canonical.project_key))
                folder = location.path if location and location.can_open else ""
            try:
                cwd = resolve_project_folder(folder)
            except ValueError as error:
                return jsonify(error=str(error)), 400
            new_id = fork_branch(codex_home, session, cwd)
            # Codex has already persisted the fork, so a failed scan must not turn it into a failed import.
            try:
                updated = coordinator.catalog.scan()
            except (OSError, SyncError):
                pass
            else:
                with coordinator.lock:
                    coordinator.snapshot = updated
            directory = "'" + str(cwd).replace("'", "''") + "'" if os.name == "nt" else quote(str(cwd))
            return jsonify(id=new_id, command=f"codex resume -C {directory} {new_id}"), 201
        except SyncError as error:
            return jsonify(error=str(error)), 409
        finally:
            coordinator.continuation_lock.release()

    @app.get("/api/cloud")
    def get_cloud():
        return jsonify(coordinator.cloud_state())

    @app.post("/api/cloud")
    def check_cloud():
        return jsonify(coordinator.start_cloud_check()), 202

    @app.get("/api/job")
    def get_job():
        return jsonify(coordinator.state()[1])

    @app.post("/api/delete/hold")
    def prepare_delete():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Выберите чаты или проекты."), 400
        identifier = data.get("id")
        ids = data.get("ids")
        projects = data.get("projects")
        count = data.get("count")
        if sum(target is not None for target in (identifier, ids, projects)) != 1:
            return jsonify(error="Выберите чаты или проекты."), 400
        if identifier is not None:
            if not isinstance(identifier, str) or len(identifier) != 36:
                return jsonify(error="Выберите сессию этого устройства."), 400
            ids = [identifier]
        if ids is not None and (not isinstance(ids, list) or not 1 <= len(ids) <= 500
                                or any(not isinstance(item, str) or len(item) != 36 for item in ids)):
            return jsonify(error="Выберите до 500 чатов."), 400
        if projects is not None and (not isinstance(projects, list) or not 1 <= len(projects) <= 500
                                     or any(not isinstance(key, str) or not key for key in projects)
                                     or type(count) is not int or not 1 <= count <= 500):
            return jsonify(error="Выберите проекты, содержащие в сумме до 500 чатов."), 400

        hold, plan, error, status = coordinator.start_delete_hold(
            tuple(sorted(set(ids or ()))), tuple(dict.fromkeys(projects or ())), count,
            include_descendants=identifier is not None,
        )
        if error:
            return jsonify(error=error), status
        return jsonify(hold=hold, ids=plan.ids, duration_ms=DELETE_HOLD_SECONDS * 1000), status

    @app.post("/api/job")
    def start_job():
        data = request.get_json(silent=True)
        actions = ("scan", *SYNC_ACTIONS)
        if not isinstance(data, dict) or data.get("action") not in actions:
            return jsonify(error="Неизвестная операция."), 400
        action = data["action"]
        identifiers = data.get("ids", [])
        if (not isinstance(identifiers, list) or len(identifiers) > 500
                or any(not isinstance(identifier, str) or len(identifier) > 36 for identifier in identifiers)
                or (action in ("publish", "unpublish", "delete") and not identifiers)):
            return jsonify(error="Выберите до 500 сессий."), 400
        if action == "publish-shared" and identifiers:
            return jsonify(error="Обновление использует текущий список облачных копий."), 400
        hold = data.get("hold")
        if hold is not None and (not isinstance(hold, str) or len(hold) > 64):
            return jsonify(error="Некорректное подтверждение удаления."), 400
        error, status = coordinator.start(action, list(dict.fromkeys(identifiers)), hold)
        return jsonify(error=error, job=coordinator.state()[1]), status

    return app
