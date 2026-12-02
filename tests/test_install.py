import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from install import rclone_archive, unpack_rclone


class InstallerTest(unittest.TestCase):
    def test_native_archive_names_and_checksum_before_extraction(self):
        self.assertTrue(rclone_archive("Darwin", "arm64").endswith("osx-arm64.zip"))
        self.assertTrue(rclone_archive("Windows", "AMD64").endswith("windows-amd64.zip"))
        filename = rclone_archive("Linux", "x86_64")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / filename
            destination = root / "app" / "rclone"
            binary = b"synthetic binary fixture"
            with ZipFile(archive, "w") as zipped:
                zipped.writestr(f"{archive.stem}/rclone", binary)
                zipped.writestr("../outside", b"not part of installation")
            with self.assertRaises(ValueError):
                unpack_rclone(archive, "0" * 64, destination)
            self.assertFalse(destination.exists())
            unpack_rclone(archive, hashlib.sha256(archive.read_bytes()).hexdigest(), destination)
            self.assertEqual(destination.read_bytes(), binary)
            self.assertFalse((root / "outside").exists())
