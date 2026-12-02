from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
from shlex import quote
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from chat_sync.__main__ import check_cloud, main
from chat_sync.app import create_app
from chat_sync.projects import open_project_folder
from chat_sync.sessions import project_identity, rollout_id, zstd
from chat_sync.sync import Library, Rclone, SyncError, probe_cloud


ARCH_ID = "00000000-0000-4000-8000-000000000001"
MAC_ID = "00000000-0000-4000-8000-000000000002"
UNSELECTED_ID = "00000000-0000-4000-8000-000000000003"
TIMESTAMP = "2026-12-02T10:00:00Z"


def rollout_name(identifier):
    return f"rollout-2026-12-02T10-00-00-{identifier}.jsonl"


def write_fixture(path, first_line, cwd, origin, timestamp=TIMESTAMP, parent=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": rollout_id(path.name), "cwd": cwd, "timestamp": timestamp,
        "originator": "codex_cli_rs", "cli_version": "0.166.0", "source": "cli",
        "git": {"repository_url": origin},
    }
    if parent:
        meta["parent_thread_id"] = parent
        meta["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": 1}}}
    records = [
        ("session_meta", meta),
        ("event_msg", {"type": "user_message", "message": first_line}),
        ("response_item", {"type": "message", "role": "user",
                           "content": [{"type": "input_text", "text": first_line}]}),
        ("response_item", {"type": "message", "role": "assistant",
                           "content": [{"type": "output_text", "text": "**готово**\n\n<strong>литерал</strong>"}]}),
    ]
    content = "".join(json.dumps({"type": kind, "payload": payload, "timestamp": timestamp}) + "\n"
                      for kind, payload in records).encode()
    path.write_bytes(zstd.compress(content) if path.name.endswith(".zst") else content)


def continued_version(data, text, timestamp):
    record = {"type": "event_msg", "timestamp": timestamp, "payload": {"type": "user_message", "message": text}}
    return data + (json.dumps(record) + "\n").encode()


class ProjectTest(unittest.TestCase):
    def test_project_matches_across_platform_paths(self):
        self.assertEqual(
            project_identity(r"C:\work\other-name", "git@example.test:demo/repo.git"),
            project_identity("/Users/demo/work/repo", "https://example.test/demo/repo"),
        )


    def test_native_folder_launchers_handle_paths_with_spaces(self):
        with TemporaryDirectory(prefix="chat sync folder ") as folder:
            with (patch("chat_sync.projects.sys.platform", "win32"),
                  patch("chat_sync.projects.os.startfile", create=True) as startfile):
                open_project_folder(folder)
                startfile.assert_called_once_with(folder)

            for platform, available, expected in (
                ("darwin", {}, ["/usr/bin/open", folder]),
                ("linux", {"xdg-open": "/usr/bin/xdg-open"}, ["/usr/bin/xdg-open", folder]),
                ("linux", {"gio": "/usr/bin/gio"}, ["/usr/bin/gio", "open", folder]),
            ):
                with (patch("chat_sync.projects.sys.platform", platform),
                      patch("chat_sync.projects.shutil.which", side_effect=available.get),
                      patch("chat_sync.projects.subprocess.Popen") as launcher):
                    launcher.return_value.wait.return_value = 0
                    open_project_folder(folder)
                    self.assertEqual(launcher.call_args.args[0], expected)


class LocalCryptTest(unittest.TestCase):
    def setUp(self):
        executable = shutil.which("rclone") or Path.home() / ".local/bin/rclone"
        if not Path(executable).is_file():
            self.skipTest("rclone is unavailable")
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.backing = self.root / "backing"
        (self.backing / "agents-sessions/codex").mkdir(parents=True)
        config = self.root / "fixture.conf"
        password = subprocess.check_output([executable, "obscure", "-"], input=b"test-password\n").decode().strip()
        salt = subprocess.check_output([executable, "obscure", "-"], input=b"test-salt\n").decode().strip()
        config.write_text(
            f"[r2]\ntype = alias\nremote = {self.backing.as_posix()}\n"
            f"[codex-crypt]\ntype = crypt\nremote = r2:agents-sessions/codex\npassword = {password}\npassword2 = {salt}\n",
            encoding="utf-8",
        )
        self.rclone = Rclone(str(executable))
        self.rclone.env = {key: value for key, value in os.environ.items() if not key.upper().startswith("RCLONE_")}
        self.rclone.env["RCLONE_CONFIG"] = str(config)

        self.home = self.root / "codex"
        self.original = self.home / "archived_sessions" / (rollout_name(ARCH_ID) + ".zst")
        write_fixture(self.original, "Локальный запрос", "/test/repos/demo", "git@example.test:demo/repo.git")
        write_fixture(self.home / "sessions/2026/12/02" / rollout_name(UNSELECTED_ID),
                      "Чат вне выбора", "/test/other", "")
        self.peer = self.root / rollout_name(MAC_ID)
        write_fixture(self.peer, "Удалённый пример", "/Users/test/same", "https://example.test/demo/repo")
        self.library = Library(self.root / "library", "arch", self.rclone)
        self.app = create_app(self.home, self.library)
        self.addCleanup(self.wait_cloud)
        self.client = self.app.test_client()
        self.assertFalse(any(self.backing.rglob("*.bin")))
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        token = re.search(rb'name="chat-sync-token" content="([^"]+)"', page.data)[1].decode()
        self.headers = {"X-Chat-Sync-Token": token}

    def wait_cloud(self):
        thread = self.app.extensions["coordinator"].cloud_thread
        if thread is not None:
            thread.join()

    def job(self, action, ids=None):
        response = self.client.post("/api/job", json={"action": action, "ids": ids or []}, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        self.app.extensions["coordinator"].join()
        state = self.client.get("/api/job", headers=self.headers).json
        self.assertFalse(state["error"], state["text"])
        self.wait_cloud()

    def test_selective_publish_remove_and_offline_library(self):
        peer_key = f"mac/sessions/2026/12/02/{self.peer.name}"
        own_key = f"arch/sessions/2026/12/02/{rollout_name(ARCH_ID)}"
        self.assertEqual(self.rclone.list_files(), {})
        self.job("publish", [ARCH_ID])
        self.assertEqual(set(self.rclone.list_files()), {own_key})
        self.assertTrue(self.original.is_file())
        self.rclone.upload(self.peer, peer_key)
        self.job("refresh")

        offline = create_app(self.home, Library(self.library.root, "arch", Rclone("unavailable")))
        snapshot, _ = offline.extensions["coordinator"].state()
        self.assertEqual(set(snapshot.sessions), {ARCH_ID, UNSELECTED_ID, MAC_ID})
        self.assertEqual(snapshot.sessions[ARCH_ID].project_key, snapshot.sessions[MAC_ID].project_key)

        result = self.client.get("/api/library?q=литерал", headers=self.headers).json
        self.assertEqual(len(result["sessions"]), 3)
        chat = self.client.get(f"/api/chats/{ARCH_ID}", headers=self.headers).json
        self.assertEqual([msg["role"] for msg in chat["messages"]], ["user", "assistant"])

        prohibited = self.client.post("/api/job", json={"action": "unpublish", "ids": [MAC_ID]}, headers=self.headers)
        self.assertEqual(prohibited.status_code, 400)
        self.job("unpublish", [ARCH_ID])
        self.assertEqual(set(self.rclone.list_files()), {peer_key})
        self.assertTrue(self.original.is_file())
        self.rclone.delete(peer_key)
        self.job("refresh")
        self.assertEqual(self.client.get(f"/api/chats/{MAC_ID}", headers=self.headers).status_code, 404)

    def test_other_s3_bucket_and_prefix_use_the_same_sync_operations(self):
        bucket_dir = self.backing / "other-bucket/folder/team"
        bucket_dir.mkdir(parents=True)
        config = self.root / "unrelated-s3.conf"
        original = Path(self.rclone.env["RCLONE_CONFIG"]).read_text()
        config.write_text(original.replace("[r2]", "[warehouse]").replace(
            "r2:agents-sessions/codex", "warehouse:other-bucket/folder/team"))
        self.rclone.env["RCLONE_CONFIG"] = str(config)
        self.assertEqual(self.rclone.count_bucket_entries(), 1)
        self.job("publish", [ARCH_ID])
        self.assertEqual({file.id for file in self.rclone.list_files().values()}, {ARCH_ID})
        self.assertTrue(any(file.is_file() for file in bucket_dir.rglob("*")))
        self.assertFalse(any(file.is_file() for file in (self.backing / "agents-sessions").rglob("*")))

    def test_republish_uses_latest_local_file_and_refreshes_cloud_counts(self):
        self.job("publish", [ARCH_ID])
        key = next(iter(self.rclone.list_files()))
        cloud_url = "/api/cloud"
        cloud = self.client.get(cloud_url, headers=self.headers).json
        self.assertIn("сессий — 1, устройств — 1", cloud["result"]["crypt"]["text"])

        receiving = Library(self.root / "receiving", "mac", self.rclone)
        receiving.refresh(lambda _: None)
        old_copy = receiving.cache_path(receiving.read_index()[key])
        self.assertTrue(old_copy.is_file())

        continued = self.home / "sessions/2026/12/02" / rollout_name(ARCH_ID)
        continued.parent.mkdir(parents=True, exist_ok=True)
        continued.write_bytes(zstd.decompress(self.original.read_bytes()))
        self.original.unlink()
        with continued.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"type": "event_msg", "timestamp": "2026-12-02T11:00:00Z",
                                   "payload": {"type": "user_message", "message": "Продолжение тестового чата"}}) + "\n")

        self.job("publish", [ARCH_ID])
        self.assertEqual(set(self.rclone.list_files()), {key})
        receiving.refresh(lambda _: None)
        new_copy = receiving.cache_path(receiving.read_index()[key])
        self.assertEqual(new_copy.read_bytes(), continued.read_bytes())
        self.assertFalse(old_copy.exists())
        self.assertIn("сессий — 1, устройств — 1",
                      self.client.get(cloud_url, headers=self.headers).json["result"]["crypt"]["text"])

        self.job("unpublish", [ARCH_ID])
        self.assertIn("сессий — 0, устройств — 0",
                      self.client.get(cloud_url, headers=self.headers).json["result"]["crypt"]["text"])

    def test_republish_replaces_legacy_compressed_cloud_object(self):
        key = f"arch/sessions/2026/12/02/{self.original.name}"
        self.rclone.upload(self.original, key)
        self.job("publish", [ARCH_ID])
        files = self.rclone.list_files()
        self.assertEqual(set(files), {key})
        downloaded = self.root / self.original.name
        self.rclone.download(files[key], downloaded)
        with zstd.open(downloaded, "rb") as archive:
            self.assertEqual(archive.read(), zstd.decompress(self.original.read_bytes()))

    def test_older_cloud_probe_cannot_overwrite_post_publish_result(self):
        old_result = probe_cloud(self.rclone)
        started, release = Event(), Event()

        def delayed_probe(transport):
            if not started.is_set():
                started.set()
                release.wait(timeout=10)
                return old_result
            return probe_cloud(transport)

        with patch("chat_sync.app.probe_cloud", side_effect=delayed_probe):
            try:
                response = self.client.post("/api/cloud", headers=self.headers)
                self.assertEqual(response.status_code, 202)
                thread = self.app.extensions["coordinator"].cloud_thread
                self.assertTrue(started.wait(timeout=5))
                self.job("publish", [ARCH_ID])
            finally:
                release.set()
            thread.join(timeout=5)
        cloud = self.client.get("/api/cloud", headers=self.headers).json
        self.assertFalse(cloud["running"])
        self.assertIn("сессий — 1, устройств — 1", cloud["result"]["crypt"]["text"])

    def test_publish_shared_only_updates_currently_published_local_sessions(self):
        self.job("publish-shared")
        self.assertEqual(self.rclone.list_files(), {})

        stale_id = "00000000-0000-4000-8000-000000000011"
        stale_path = self.home / "sessions/2026/12/02" / rollout_name(stale_id)
        write_fixture(stale_path, "Ранее опубликованный чат", "/test/other", "")
        peer_local = self.home / "sessions/2026/12/02" / rollout_name(MAC_ID)
        write_fixture(peer_local, "Локальный чат с копией на другом устройстве", "/test/peer", "")
        new_id = "00000000-0000-4000-8000-000000000012"
        write_fixture(self.home / "sessions/2026/12/02" / rollout_name(new_id),
                      "Локальный чат без синхронизации", "/test/other", "")
        self.job("scan")
        self.job("publish", [ARCH_ID, UNSELECTED_ID, stale_id])

        stale_key = next(key for key, entry in self.rclone.list_files().items() if entry.id == stale_id)
        self.rclone.delete(stale_key)
        peer_key = f"mac/sessions/2026/12/02/{self.peer.name}"
        self.rclone.upload(self.peer, peer_key)
        existing = {key for key, entry in self.rclone.list_files().items() if entry.device == "arch"}

        current = self.home / "sessions/2026/12/02" / rollout_name(UNSELECTED_ID)
        with current.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "event_msg", "timestamp": "2026-12-02T12:00:00Z",
                                     "payload": {"type": "user_message", "message": "Проверка новой версии"}}) + "\n")
        with patch.object(self.rclone, "upload", wraps=self.rclone.upload) as upload:
            self.job("publish-shared")
        self.assertEqual([next(key for key in existing if UNSELECTED_ID in key)],
                         [call.args[1] for call in upload.call_args_list])
        stored = self.rclone.list_files()
        self.assertEqual(set(stored), existing | {peer_key})
        updated = next(file for file in stored.values() if file.id == UNSELECTED_ID)
        download = self.root / "updated.jsonl"
        self.rclone.download(updated, download)
        self.assertEqual(download.read_bytes(), current.read_bytes())
        self.assertIn("Отправлено: 1", self.client.get("/api/job", headers=self.headers).json["text"])

    def test_sync_uses_cloud_continuation_without_rewriting_local_rollout(self):
        self.job("sync", [ARCH_ID])
        base = zstd.decompress(self.original.read_bytes())
        key = next(iter(self.rclone.list_files()))
        cloud = self.root / rollout_name(ARCH_ID)
        cloud.write_bytes(continued_version(base, "Облачное продолжение", "2026-12-02T09:00:00Z"))
        self.rclone.upload(cloud, key)

        with patch.object(self.rclone, "upload", wraps=self.rclone.upload) as upload:
            self.job("sync")
            upload.assert_not_called()
        self.assertEqual(zstd.decompress(self.original.read_bytes()), base)
        chat = self.client.get(f"/api/chats/{ARCH_ID}", headers=self.headers).json
        self.assertEqual(chat["branch_count"], 1)
        self.assertTrue(chat["local"])
        self.assertFalse(chat["source_local"])
        self.assertEqual(chat["messages"][-1]["text"], "Облачное продолжение")

    def test_sync_ignores_json_formatting_and_never_overwrites_from_a_partial_record(self):
        self.job("sync", [ARCH_ID])
        key = next(iter(self.rclone.list_files()))
        base = zstd.decompress(self.original.read_bytes())
        reformatted = b"".join(
            (json.dumps(json.loads(line), sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
            for line in base.splitlines()
        )
        cloud = self.root / rollout_name(ARCH_ID)
        cloud.write_bytes(reformatted)
        self.rclone.upload(cloud, key)

        with patch.object(self.rclone, "upload", wraps=self.rclone.upload) as upload:
            self.job("sync")
            chat = self.client.get(f"/api/chats/{ARCH_ID}", headers=self.headers).json
            self.assertEqual(chat["branch_count"], 1)
            self.original.write_bytes(zstd.compress(base + b'{"type":'))
            self.job("sync")
            state = self.client.get("/api/job", headers=self.headers).json
            self.assertIn("файлов, которые не удалось сравнить: 1", state["text"])
            upload.assert_not_called()

    def test_sync_preserves_both_branches_and_continues_the_requested_one(self):
        self.job("sync", [ARCH_ID])
        base = zstd.decompress(self.original.read_bytes())
        own = next(iter(self.rclone.list_files()))
        local_version = continued_version(base, "Локальная ветка", "2026-12-02T11:00:00Z")
        self.original.write_bytes(zstd.compress(local_version))
        cloud = self.root / rollout_name(ARCH_ID)
        cloud_version = continued_version(base, "Облачная ветка", "2026-12-02T12:00:00Z")
        cloud.write_bytes(cloud_version)
        peer = f"mac/sessions/{cloud.name}"
        self.rclone.upload(cloud, peer)

        self.job("sync")
        self.assertEqual(set(self.rclone.list_files()), {own, peer})
        files = self.rclone.list_files()
        for name, expected in ((own, local_version), (peer, cloud_version)):
            self.rclone.download(files[name], cloud)
            self.assertEqual(cloud.read_bytes(), expected)

        url = f"/api/chats/{ARCH_ID}"
        local = self.client.get(url, headers=self.headers).json
        self.assertEqual(local["messages"][-1]["text"], "Локальная ветка")
        self.assertEqual(local["branch_count"], 2)
        remote = next(branch for branch in local["branches"] if branch["device"] == "mac")
        chosen = self.client.get(url, query_string={"branch": remote["id"]}, headers=self.headers).json
        self.assertEqual(chosen["messages"][-1]["text"], "Облачная ветка")
        search = self.client.get("/api/library?q=Облачная+ветка", headers=self.headers).json
        self.assertEqual([item["id"] for item in search["sessions"]], [ARCH_ID])

        with patch("chat_sync.app.fork_branch", return_value=MAC_ID) as fork:
            response = self.client.post(url + "/continue", json={"branch": remote["id"], "cwd": str(self.root)},
                                        headers=self.headers)
            self.assertEqual(response.status_code, 201)
            directory = f"'{self.root}'" if os.name == "nt" else quote(str(self.root))
            self.assertEqual(response.json["command"], f"codex resume -C {directory} {MAC_ID}")
            self.assertEqual(fork.call_args.args[1].path.read_bytes(), cloud_version)

    def test_import_cloud_chat_into_an_explicit_local_folder(self):
        source = self.root / "original project path"
        source.mkdir()
        write_fixture(self.peer, "Облачный чат", str(source), "git@example.test:demo/another-repo.git")
        key = f"mac/sessions/{self.peer.name}"
        self.rclone.upload(self.peer, key)
        self.job("sync")
        url = f"/api/chats/{MAC_ID}"
        chat = self.client.get(url, headers=self.headers).json
        self.assertEqual(chat["cwd"], str(source))
        self.assertEqual(chat["local_folder"], "")

        target = (self.root / "my project's clone").resolve()
        target.mkdir()
        branch = {"branch": chat["branch"]}
        with patch("chat_sync.app.fork_branch", return_value=ARCH_ID) as fork:
            for invalid in ({}, {"cwd": "relative/path"}, {"cwd": str(self.peer)},
                            {"cwd": str(target / "missing")}, {"cwd": 1}):
                with self.subTest(invalid=invalid):
                    response = self.client.post(url + "/continue", json={**branch, **invalid}, headers=self.headers)
                    self.assertEqual(response.status_code, 400)
            fork.assert_not_called()
            response = self.client.post(url + "/continue", json={**branch, "cwd": str(target)}, headers=self.headers)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(fork.call_args.args[2], target)
            directory = "'" + str(target).replace("'", "''") + "'" if os.name == "nt" else quote(str(target))
            self.assertEqual(response.json["command"], f"codex resume -C {directory} {ARCH_ID}")

    def test_sync_keeps_conflicting_cloud_copy_at_its_original_key(self):
        self.job("sync", [ARCH_ID])
        base = zstd.decompress(self.original.read_bytes())
        own = next(iter(self.rclone.list_files()))
        self.original.write_bytes(zstd.compress(continued_version(base, "Ветка на диске", TIMESTAMP)))
        cloud = self.root / rollout_name(ARCH_ID)
        cloud_version = continued_version(base, "Другая ветка в облаке", TIMESTAMP)
        cloud.write_bytes(cloud_version)
        self.rclone.upload(cloud, own)
        with patch.object(self.rclone, "upload", wraps=self.rclone.upload) as upload:
            self.job("sync")
            upload.assert_not_called()
        self.rclone.download(self.rclone.list_files()[own], cloud)
        self.assertEqual(cloud.read_bytes(), cloud_version)
        chat = self.client.get(f"/api/chats/{ARCH_ID}", headers=self.headers).json
        self.assertEqual(chat["branch_count"], 2)
        self.assertEqual({branch["local"] for branch in chat["branches"]}, {True, False})

    def test_cloud_check_displays_counts_only(self):
        key = f"mac/sessions/2026/12/02/{self.peer.name}"
        self.rclone.upload(self.peer, key)
        stdout = StringIO()
        with redirect_stdout(stdout):
            status = check_cloud(self.rclone, self.home)
        self.assertEqual(status, 0)
        self.assertIn("локальных сессий по именам файлов — 2", stdout.getvalue())
        self.assertIn("сессий — 1, устройств — 1", stdout.getvalue())
        self.assertNotIn(self.peer.name, stdout.getvalue())
        self.assertFalse(self.library.index.exists())
        self.assertEqual(list(self.library.cache.iterdir()), [])

    def test_ui_cloud_check_preserves_sync_status_and_cache(self):
        cloud_url = "/api/cloud"
        self.assertEqual(self.client.get(cloud_url, headers=self.headers).json, {"running": False, "result": None})
        self.assertIsNone(self.client.get("/api/job", headers=self.headers).json["sync"])

        key = f"mac/sessions/2026/12/02/{self.peer.name}"
        self.rclone.upload(self.peer, key)
        response = self.client.post(cloud_url, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json["running"])
        self.app.extensions["coordinator"].cloud_thread.join()
        result = self.client.get(cloud_url, headers=self.headers).json["result"]
        self.assertTrue(result["bucket"]["available"])
        self.assertTrue(result["crypt"]["available"])
        self.assertIn("сессий — 1", result["crypt"]["text"])
        self.assertNotIn(self.peer.name, str(result))
        self.assertFalse(self.library.index.exists())
        self.assertEqual(list(self.library.cache.iterdir()), [])

        self.job("refresh")
        status = self.client.get("/api/job", headers=self.headers).json["sync"]
        self.assertEqual(status["action"], "refresh")
        self.assertFalse(status["running"])
        self.assertFalse(status["error"])
        self.assertGreater(status["finished_at"], 0)
        self.job("scan")
        self.assertEqual(self.client.get("/api/job", headers=self.headers).json["sync"], status)

        with patch.object(self.rclone, "count_bucket_entries", side_effect=SyncError("R2 недоступен.")):
            self.client.post(cloud_url, headers=self.headers)
            self.app.extensions["coordinator"].cloud_thread.join()
        result = self.client.get(cloud_url, headers=self.headers).json["result"]
        self.assertFalse(result["bucket"]["available"])
        self.assertTrue(result["crypt"]["available"])
        self.assertEqual(self.client.get("/api/job", headers=self.headers).json["sync"], status)

    def test_projects_sorted_by_the_latest_event_across_sessions(self):
        identifier = "00000000-0000-4000-8000-000000000004"
        recent = self.home / "sessions/2026/12/02" / rollout_name(identifier)
        write_fixture(recent, "Пример с инструментом", "/test/same-project", "https://example.test/demo/repo",
                      timestamp="2026-12-01T10:00:00Z")
        with recent.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"type": "response_item", "timestamp": "2026-12-02T11:00:00Z",
                                   "payload": {"type": "function_call", "name": "fixture"}}) + "\n")
            file.write(json.dumps({"type": "event_msg", "timestamp": "invalid", "payload": {}}) + "\n")

        self.job("scan")
        library = self.client.get("/api/library", headers=self.headers).json
        self.assertEqual(library["sessions"][0]["id"], identifier)
        self.assertEqual([(project["name"], project["count"]) for project in library["projects"]],
                         [("repo", 2), ("other", 1)])
        filtered = self.client.get("/api/library?q=Чат вне выбора", headers=self.headers).json
        self.assertEqual(filtered["projects"], library["projects"])

    def test_ui_prints_address_after_binding(self):
        argv = ["chat_sync", "--port", "9341", "--codex-home", str(self.home),
                "--data-dir", str(self.root / "server")]
        stdout = StringIO()
        with (patch("sys.argv", argv), patch("chat_sync.__main__.make_server") as make_server,
              redirect_stdout(stdout)):
            server = make_server.return_value.__enter__.return_value
            server.server_port = 9341
            main()
        self.assertEqual(make_server.call_args.args[:2], ("127.0.0.1", 9341))
        server.serve_forever.assert_called_once()
        self.assertIn("http://127.0.0.1:9341", stdout.getvalue())

    def prepare_delete(self, identifier):
        with patch("chat_sync.app.monotonic", return_value=50):
            response = self.client.post("/api/delete/hold", json={"id": identifier}, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["duration_ms"], 2000)
        return response.json["hold"]

    def issue_delete(self, identifier, hold=None, now=53):
        with patch("chat_sync.app.monotonic", return_value=now):
            return self.client.post("/api/job", headers=self.headers,
                                    json={"action": "delete", "ids": [identifier], "hold": hold})

    def test_permanent_delete_rejects_tap_wrong_chat_and_expired_hold(self):
        self.assertEqual(self.issue_delete(ARCH_ID).status_code, 400)
        self.assertEqual(self.issue_delete(ARCH_ID, self.prepare_delete(ARCH_ID), now=51).status_code, 400)
        self.assertEqual(self.issue_delete(UNSELECTED_ID, self.prepare_delete(ARCH_ID)).status_code, 400)
        self.assertEqual(self.issue_delete(ARCH_ID, self.prepare_delete(ARCH_ID), now=81).status_code, 400)
        self.assertTrue(self.original.exists())

    def test_permanent_delete_removes_codex_archive_cache_and_own_cloud(self):
        if not shutil.which("codex"):
            self.skipTest("Codex CLI is unavailable")
        child_id = "00000000-0000-4000-8000-000000000005"
        child = self.home / "sessions/2026/12/02" / rollout_name(child_id)
        write_fixture(child, "Вымышленная дочерняя сессия", str(self.root), "", parent=ARCH_ID)
        self.job("scan")
        self.job("publish", [ARCH_ID, child_id])
        peer_key = f"mac/sessions/2026/12/02/{self.peer.name}"
        self.rclone.upload(self.peer, peer_key)
        self.job("refresh")

        index = self.library.read_index()
        entry = next(entry for entry in index.values() if entry.id == ARCH_ID)
        cached = self.library.cache_path(entry)
        cached.parent.mkdir(exist_ok=True)
        cached.write_bytes(zstd.decompress(self.original.read_bytes()))

        hold = self.prepare_delete(ARCH_ID)
        with patch.dict(os.environ, {"CODEX_SQLITE_HOME": str(self.home), "CODEX_THREAD_STORE_HOME": str(self.home)}):
            response = self.issue_delete(ARCH_ID, hold)
            self.assertEqual(response.status_code, 202)
            self.app.extensions["coordinator"].join()
        status = self.client.get("/api/job", headers=self.headers).json
        self.assertFalse(status["error"], status["text"])
        self.assertFalse(self.original.exists())
        self.assertFalse(child.exists())
        self.assertFalse(cached.exists())
        self.assertEqual(set(self.rclone.list_files()), {peer_key})
        self.assertEqual(self.client.get(f"/api/chats/{ARCH_ID}", headers=self.headers).status_code, 404)
        self.assertEqual(self.client.get(f"/api/chats/{UNSELECTED_ID}", headers=self.headers).status_code, 200)
        self.assertEqual(self.issue_delete(ARCH_ID, hold).status_code, 400)

    def test_permanent_delete_preserves_sessions_published_by_another_device(self):
        key = f"mac/sessions/2026/12/02/{rollout_name(ARCH_ID)}"
        self.rclone.upload(self.peer, key)
        with patch("chat_sync.sync.shutil.which", side_effect=lambda name: name):
            result = self.issue_delete(ARCH_ID, self.prepare_delete(ARCH_ID))
            self.assertEqual(result.status_code, 202)
            self.app.extensions["coordinator"].join()
        job = self.client.get("/api/job", headers=self.headers).json
        self.assertTrue(job["error"])
        self.assertIn("другого устройства", job["text"])
        self.assertTrue(self.original.exists())
        self.assertIn(key, self.rclone.list_files())

    def project_ticket(self, keys, count):
        with patch("chat_sync.app.monotonic", return_value=50):
            return self.client.post("/api/delete/hold", headers=self.headers, json={"projects": keys, "count": count})

    def issue_bulk_delete(self, ticket, ids=None):
        with patch("chat_sync.app.monotonic", return_value=53):
            return self.client.post("/api/job", headers=self.headers, json={
                "action": "delete", "ids": ids or ticket["ids"], "hold": ticket["hold"],
            })

    def test_delete_two_projects_removes_only_their_chats_and_cloud_copies(self):
        if not shutil.which("codex"):
            self.skipTest("Codex CLI is unavailable")
        other_repo = self.root / "other"
        git_dir = other_repo / ".git"
        git_dir.mkdir(parents=True)
        marker = git_dir / "config"
        marker.write_text("[core]\n")
        other = self.home / "sessions/2026/12/02" / rollout_name(UNSELECTED_ID)
        write_fixture(other, "Чат второго проекта", str(other_repo), "")
        kept_id = "00000000-0000-4000-8000-000000000009"
        kept = self.home / "sessions/2026/12/02" / rollout_name(kept_id)
        write_fixture(kept, "Чат третьего проекта", "/test/kept", "")
        self.job("scan")
        self.job("publish", [ARCH_ID, UNSELECTED_ID, kept_id])
        keys = ["git:example.test/demo/repo", "folder:other"]
        self.assertEqual(self.project_ticket(keys, 1).status_code, 409)
        response = self.project_ticket(keys, 2)
        self.assertEqual(response.status_code, 201)
        self.assertCountEqual(response.json["ids"], [ARCH_ID, UNSELECTED_ID])
        self.assertEqual(self.issue_bulk_delete(response.json, [ARCH_ID]).status_code, 400)

        response = self.project_ticket(keys, 2)
        with patch.dict(os.environ, {"CODEX_SQLITE_HOME": str(self.home), "CODEX_THREAD_STORE_HOME": str(self.home)}):
            self.assertEqual(self.issue_bulk_delete(response.json).status_code, 202)
            self.app.extensions["coordinator"].join()
        job = self.client.get("/api/job", headers=self.headers).json
        self.assertFalse(job["error"], job["text"])
        self.assertFalse(self.original.exists())
        self.assertFalse(other.exists())
        self.assertTrue(kept.exists())
        self.assertTrue(marker.exists())
        self.assertEqual({entry.id for entry in self.rclone.list_files().values()}, {kept_id})
        library = self.client.get("/api/library", headers=self.headers).json
        self.assertEqual([project["key"] for project in library["projects"]], ["folder:kept"])

    def test_project_delete_rechecks_scope_before_any_mutation(self):
        keys = ["git:example.test/demo/repo", "folder:other"]
        response = self.project_ticket(keys, 2)
        self.assertEqual(response.status_code, 201)
        extra = self.home / "sessions/2026/12/02" / rollout_name("00000000-0000-4000-8000-000000000010")
        write_fixture(extra, "Чат, созданный после подтверждения", "/test/other", "")
        self.assertEqual(self.issue_bulk_delete(response.json).status_code, 202)
        self.app.extensions["coordinator"].join()
        job = self.client.get("/api/job", headers=self.headers).json
        self.assertTrue(job["error"])
        self.assertIn("Состав проектов изменился", job["text"])
        self.assertTrue(self.original.exists())
        self.assertTrue(extra.exists())

    def test_delete_selected_chats_keeps_unchecked_session_in_same_project(self):
        if not shutil.which("codex"):
            self.skipTest("Codex CLI is unavailable")
        origin = "git@example.test:demo/repo.git"
        checked_path = self.home / "sessions/2026/12/02" / rollout_name(UNSELECTED_ID)
        write_fixture(checked_path, "Второй отмеченный чат", "/test/repos/demo", origin)
        kept_id = "00000000-0000-4000-8000-000000000013"
        kept_path = self.home / "sessions/2026/12/02" / rollout_name(kept_id)
        write_fixture(kept_path, "Неотмеченный чат", "/test/repos/demo", origin)
        self.job("scan")
        self.job("publish", [ARCH_ID, UNSELECTED_ID, kept_id])

        with patch("chat_sync.app.monotonic", return_value=50):
            ticket = self.client.post("/api/delete/hold", headers=self.headers,
                                      json={"ids": [UNSELECTED_ID, ARCH_ID]})
        self.assertEqual(ticket.status_code, 201)
        self.assertCountEqual(ticket.json["ids"], [ARCH_ID, UNSELECTED_ID])
        with patch.dict(os.environ, {"CODEX_SQLITE_HOME": str(self.home), "CODEX_THREAD_STORE_HOME": str(self.home)}):
            self.assertEqual(self.issue_bulk_delete(ticket.json).status_code, 202)
            self.app.extensions["coordinator"].join()
        job = self.client.get("/api/job", headers=self.headers).json
        self.assertFalse(job["error"], job["text"])
        self.assertFalse(self.original.exists())
        self.assertFalse(checked_path.exists())
        self.assertTrue(kept_path.exists())
        self.assertEqual({entry.id for entry in self.rclone.list_files().values()}, {kept_id})
        projects = self.client.get("/api/library", headers=self.headers).json["projects"]
        self.assertEqual([(project["key"], project["count"]) for project in projects],
                         [("git:example.test/demo/repo", 1)])

    def test_delete_selected_chats_rejects_unchecked_descendant(self):
        child_id = "00000000-0000-4000-8000-000000000014"
        child_path = self.home / "sessions/2026/12/02" / rollout_name(child_id)
        write_fixture(child_path, "Дочерний чат", "/test/repos/demo",
                      "git@example.test:demo/repo.git", parent=ARCH_ID)
        self.job("scan")
        with patch("chat_sync.app.monotonic", return_value=50):
            ticket = self.client.post("/api/delete/hold", headers=self.headers, json={"ids": [ARCH_ID]})
        self.assertEqual(ticket.status_code, 201)
        self.assertEqual(self.issue_bulk_delete(ticket.json).status_code, 202)
        self.app.extensions["coordinator"].join()
        job = self.client.get("/api/job", headers=self.headers).json
        self.assertTrue(job["error"])
        self.assertIn("Отметьте также дочерние чаты", job["text"])
        self.assertTrue(self.original.exists())
        self.assertTrue(child_path.exists())

    def test_project_folder_prefers_local_git_root_and_opens_only_catalogued_project(self):
        checkout = self.root / "Checkout with spaces"
        folder = checkout / "src" / "feature"
        folder.mkdir(parents=True)
        (checkout / ".git").write_text("gitdir: /synthetic/worktree\n")
        write_fixture(self.original, "Чат в рабочем дереве", str(folder), "git@example.test:demo/repo.git")
        self.job("scan")
        key = "git:example.test/demo/repo"
        route = "/api/project-folder"
        actual = self.client.get(route, query_string={"key": key}, headers=self.headers)
        self.assertEqual(actual.json, {"path": str(checkout.resolve()), "local": True, "can_open": True, "manual": False})
        with patch("chat_sync.app.open_project_folder") as opener:
            self.assertEqual(self.client.post(route, headers=self.headers, json={"key": "/tmp"}).status_code, 404)
            self.assertEqual(self.client.post(route, headers=self.headers, json={"path": "/tmp"}).status_code, 400)
            self.assertEqual(self.client.post(route, headers=self.headers, json={"key": key}).status_code, 200)
            opener.assert_called_once_with(str(checkout.resolve()))

    def test_project_folder_copies_remote_path_but_never_launches_it_locally(self):
        saved_path = r"C:\Users\Someone\Work Folder"
        write_fixture(self.peer, "Чат на другом устройстве", saved_path, "https://example.test/peer/remote")
        self.rclone.upload(self.peer, f"windows/sessions/2026/12/02/{self.peer.name}")
        self.job("refresh")
        key = "git:example.test/peer/remote"
        route = "/api/project-folder"
        actual = self.client.get(route, query_string={"key": key}, headers=self.headers)
        self.assertEqual(actual.json, {"path": saved_path, "local": False, "can_open": False, "manual": False})
        with patch("chat_sync.app.open_project_folder") as opener:
            self.assertEqual(self.client.post(route, headers=self.headers, json={"key": key}).status_code, 409)
            opener.assert_not_called()

    def test_project_folder_override_survives_restart_and_can_be_reset(self):
        old = (self.root / "original clone").resolve()
        new = (self.root / "new clone").resolve()
        old.mkdir()
        new.mkdir()
        (old / ".git").mkdir()
        origin = "git@example.test:demo/repo.git"
        write_fixture(self.original, "Локальный чат", str(old), origin)
        self.rclone.upload(self.peer, f"mac/sessions/{self.peer.name}")
        self.job("sync")
        key = "git:example.test/demo/repo"
        body = {"key": key}
        route = "/api/project-folder"
        chat_url = f"/api/chats/{MAC_ID}"
        self.assertEqual(self.client.get(chat_url, headers=self.headers).json["local_folder"], str(old))
        self.assertEqual(self.client.post(route, headers=self.headers, json={**body, "cwd": "missing"}).status_code, 400)
        saved = self.client.post(route, headers=self.headers, json={**body, "cwd": str(new)})
        self.assertEqual(saved.json, {"path": str(new), "local": True, "can_open": True, "manual": True})

        restarted = create_app(self.home, Library(self.library.root, "arch", self.rclone)).test_client()
        token = re.search(rb'name="chat-sync-token" content="([^"]+)"', restarted.get("/").data)[1].decode()
        headers = {"X-Chat-Sync-Token": token}
        chat = restarted.get(chat_url, headers=headers).json
        self.assertEqual(chat["local_folder"], str(new))
        self.assertEqual(restarted.get(f"/api/chats/{ARCH_ID}", headers=headers).json["cwd"], str(old))
        with patch("chat_sync.app.open_project_folder") as opener:
            self.assertEqual(restarted.post(route, headers=headers, json=body).status_code, 200)
            opener.assert_called_once_with(str(new))
        with patch("chat_sync.app.fork_branch", return_value=UNSELECTED_ID) as fork:
            response = restarted.post(chat_url + "/continue", headers=headers, json={"branch": chat["branch"]})
            self.assertEqual(response.status_code, 201)
            self.assertEqual(fork.call_args.args[2], new)

        new.rmdir()
        stale = restarted.get(route, query_string=body, headers=headers)
        self.assertEqual(stale.json, {"path": str(new), "local": True, "can_open": False, "manual": True})
        reset = restarted.post(route, headers=headers, json={**body, "cwd": None})
        self.assertEqual(reset.json, {"path": str(old), "local": True, "can_open": True, "manual": False})

    def test_api_requires_token_and_local_host(self):
        self.assertEqual(self.client.get("/api/library").status_code, 403)
        self.assertEqual(self.client.post("/api/cloud").status_code, 403)
        self.assertEqual(self.client.post("/api/project-folder", json={"key": "folder:other"}).status_code, 403)
        self.assertEqual(self.client.get("/", headers={"Host": "untrusted.test"}).status_code, 400)
        with self.client.get("/static/app.js") as asset:
            self.assertEqual(asset.status_code, 200)


if __name__ == "__main__":
    unittest.main()
