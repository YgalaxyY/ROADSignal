"""Offline checks for the encrypted Windows transfer snapshot."""

import io
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from deploy import windows_transfer


class WindowsTransferTests(unittest.TestCase):
    def database(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
            db.execute("INSERT INTO sample VALUES (?)", (value,))
            db.commit()

    def rows(self, path):
        with closing(sqlite3.connect(path)) as db:
            return db.execute("SELECT value FROM sample").fetchall()

    def test_export_restore_uses_archive_outside_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "source"
            target = base / "target"
            archive = base / "outside" / "windows-transfer.zip.enc"
            key = base / "windows-transfer.key"
            env = b"TELEGRAM_BOT_TOKEN=offline-transfer-test\n"
            source.mkdir()
            (source / ".env").write_bytes(env)
            for index, name in enumerate(windows_transfer.FILES[1:]):
                self.database(source / name, f"value-{index}")

            with patch.multiple(windows_transfer, ROOT=source, KEY=key), redirect_stdout(io.StringIO()) as output:
                windows_transfer.export(archive)

            self.assertTrue(archive.is_file())
            self.assertFalse((source / "captures" / "windows-transfer.zip.enc").exists())
            self.assertIn("Do not commit", output.getvalue())
            self.assertNotIn(env, archive.read_bytes())

            (target / "captures").mkdir(parents=True)
            with patch.multiple(windows_transfer, ROOT=target, KEY=key), redirect_stdout(io.StringIO()):
                windows_transfer.restore(archive)

            self.assertEqual((target / ".env").read_bytes(), env)
            for index, name in enumerate(windows_transfer.FILES[1:]):
                self.assertEqual(self.rows(target / name), [(f"value-{index}",)])

    def test_default_archive_stays_outside_repository(self):
        self.assertEqual(windows_transfer.default_archive("export", None), windows_transfer.ARCHIVE)
        self.assertNotEqual(windows_transfer.default_archive("export", None), windows_transfer.LEGACY_ARCHIVE)
        explicit = Path("custom-transfer.zip.enc")
        self.assertEqual(windows_transfer.default_archive("restore", explicit), explicit)


if __name__ == "__main__":
    unittest.main()
