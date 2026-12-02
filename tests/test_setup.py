from contextlib import redirect_stdout
from io import StringIO
import configparser
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chat_sync.setup import config_with_defaults, configure, export_pairing, import_pairing, obscure, pairing_transform, read_device, settings_text
from chat_sync.sync import Rclone, SyncError


ENDPOINT = "http://127.0.0.1:9000"
S3_OPTIONS = {
    "type": "s3", "provider": "Minio", "endpoint": ENDPOINT,
    "region": "us-east-1", "force_path_style": "true", "no_check_bucket": "true",
}
PROFILE_PASSWORD = "synthetic profile passphrase"


class SetupTest(unittest.TestCase):
    def setUp(self):
        executable = shutil.which("rclone") or Path.home() / ".local/bin/rclone"
        if not Path(executable).is_file():
            self.skipTest("rclone is unavailable")
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.transport = Rclone(str(executable))
        self.transport.env = {key: value for key, value in os.environ.items() if not key.upper().startswith("RCLONE_")}
        self.source = self.root / "source.conf"
        self.transport.env["RCLONE_CONFIG"] = str(self.source)
        self.crypt = {
            "type": "crypt", "remote": "s3:private-chat-backup/work/east",
            "filename_encryption": "standard", "directory_name_encryption": "true",
            "filename_encoding": "base32",
            "password": obscure(self.transport, "fixture shared password"),
            "password2": obscure(self.transport, "fixture shared salt"),
        }
        self.source.write_text(settings_text({**S3_OPTIONS, "access_key_id": "source-access-key",
                                              "secret_access_key": "source-secret-key"}, self.crypt),
                               encoding="utf-8")
        self.pairing = self.root / "pairing.rclone"

    def test_pairing_is_encrypted_and_excludes_own_s3_keys(self):
        export_pairing(self.transport, self.pairing, PROFILE_PASSWORD)
        payload = self.pairing.read_bytes()
        self.assertNotIn(self.crypt["password"].encode(), payload)
        decoded = pairing_transform(self.transport, PROFILE_PASSWORD, payload, decrypt=True)
        self.assertNotIn(b"source-access-key", decoded)
        self.assertNotIn(b"source-secret-key", decoded)
        self.assertEqual(import_pairing(self.transport, self.pairing, PROFILE_PASSWORD), (S3_OPTIONS, self.crypt))
        with self.assertRaises(SyncError):
            import_pairing(self.transport, self.pairing, "wrong-password")
        with self.assertRaises(FileExistsError):
            export_pairing(self.transport, self.pairing, PROFILE_PASSWORD)
        self.assertEqual(self.pairing.read_bytes(), payload)

    def test_receiver_uses_its_own_keys_and_imports_crypt_settings(self):
        target = self.root / "receiver"
        target.mkdir()
        export_pairing(self.transport, self.pairing, PROFILE_PASSWORD)
        output = StringIO()
        with (patch("builtins.input", side_effect=["1", "2", str(self.pairing), "1", "second-device"]),
              patch("getpass.getpass", side_effect=[PROFILE_PASSWORD, "target-access-key", "target-secret-key", ""]),
              redirect_stdout(output)):
            configure(self.transport, target, "windows")
        config = (target / "rclone.conf").read_text()
        self.assertIn("target-secret-key", config)
        self.assertIn(self.crypt["password"], config)
        self.assertIn(self.crypt["password2"], config)
        self.assertNotIn("source-secret-key", config)
        self.assertNotIn("target-secret-key", output.getvalue())
        self.assertNotIn(self.crypt["password"], output.getvalue())
        self.assertNotIn("target-secret-key", (target / "settings.json").read_text())
        self.assertEqual(read_device(target, "windows"), "second-device")
        receiver = config_with_defaults(self.transport.executable, target)
        self.assertEqual(receiver.env["RCLONE_CONFIG"], str(target / "rclone.conf"))
        receiver.verify_remote()
        if os.name != "nt":
            self.assertEqual((target / "rclone.conf").stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.pairing.stat().st_mode & 0o777, 0o600)
        self.assertIn("source-secret-key", self.source.read_text())


    def test_new_bucket_with_nested_prefix_and_json_credentials(self):
        target = self.root / "fresh"
        target.mkdir()
        credentials = self.root / "api.json"
        credentials.write_text(json.dumps({"Credentials": {"AccessKeyId": "test-access",
                                                           "SecretAccessKey": "test-secret",
                                                           "SessionToken": "test-sts"}}))
        prompts = ["1", "1", "Other", "https://s3.example.test:9443/service", "test-region",
                   "fresh-bucket", "chat-data/team", "path", "", "2", str(credentials), "new-device"]
        output = StringIO()
        with patch("builtins.input", side_effect=prompts), redirect_stdout(output):
            configure(self.transport, target, "arch")
        stored = configparser.ConfigParser(interpolation=None)
        stored.read(target / "rclone.conf")
        self.assertEqual(stored["s3"]["endpoint"], "https://s3.example.test:9443/service")
        self.assertEqual(stored["s3"]["session_token"], "test-sts")
        self.assertEqual(stored["s3"]["force_path_style"], "true")
        self.assertEqual(stored["codex-crypt"]["remote"], "s3:fresh-bucket/chat-data/team")
        self.assertTrue(stored["codex-crypt"]["password"])
        self.assertNotEqual(stored["codex-crypt"]["password"], stored["codex-crypt"]["password2"])
        self.assertNotIn("test-secret", output.getvalue())
        config_with_defaults(self.transport.executable, target).verify_remote()

    def test_old_pairing_file_still_imports(self):
        old_endpoint = "https://00000000000000000000000000000000.r2.cloudflarestorage.com"
        old_crypt = {**self.crypt, "remote": "r2:agents-sessions/codex"}
        old_payload = json.dumps({"version": 1, "endpoint": old_endpoint, "crypt": old_crypt}).encode()
        self.pairing.write_bytes(pairing_transform(self.transport, PROFILE_PASSWORD, old_payload, decrypt=False))
        storage, crypt = import_pairing(self.transport, self.pairing, PROFILE_PASSWORD)
        self.assertEqual(storage["provider"], "Cloudflare")
        self.assertEqual(storage["endpoint"], old_endpoint)
        self.assertEqual(crypt, old_crypt)

    def test_import_existing_rclone_conf_preserves_credentials(self):
        target = self.root / "imported"
        target.mkdir()
        with patch("builtins.input", side_effect=["1", "3", str(self.source), "their-device"]), redirect_stdout(StringIO()):
            configure(self.transport, target, "arch")
        saved = (target / "rclone.conf").read_text()
        self.assertIn("source-secret-key", saved)
        self.assertIn("private-chat-backup/work/east", saved)
        config_with_defaults(self.transport.executable, target).verify_remote()
