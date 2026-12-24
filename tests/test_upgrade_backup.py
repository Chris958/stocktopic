import io
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from stocktopic.upgrade_backup import backup_database


class BackupTests(unittest.TestCase):
    def test_writes_during_backup_do_not_restart_or_change_the_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "live.sqlite3"
            dest = Path(folder) / "snapshot.sqlite3"
            with closing(sqlite3.connect(src)) as writer:
                writer.execute("PRAGMA page_size=4096")
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE test (data BLOB)")
                writer.execute("INSERT INTO test VALUES(zeroblob(12000000))")
                writer.commit()
                output = io.StringIO()

                def write_while_copying(message, **kwargs):
                    output.write(message)
                    if "复制进度" in message and "剩余 0 页" not in message:
                        writer.execute("INSERT INTO test VALUES(1)")
                        writer.commit()

                with patch("stocktopic.upgrade_backup.print", write_while_copying):
                    backup_database(src, dest)
                self.assertGreater(writer.execute("SELECT count(*) FROM test").fetchone()[0], 1)
                with closing(sqlite3.connect(dest)) as restored:
                    self.assertEqual(restored.execute("SELECT count(*) FROM test").fetchone()[0], 1)
                    self.assertEqual(restored.execute("PRAGMA quick_check").fetchone(), ("ok",))
                self.assertIn("100.0%", output.getvalue())
                self.assertIn("正在校验", output.getvalue())

    def test_insufficient_disk_never_publishes_a_partial_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "live.sqlite3"
            dest = Path(folder) / "snapshot.sqlite3"
            with closing(sqlite3.connect(src)) as db:
                db.execute("CREATE TABLE test (n INT)")
            with patch("shutil.disk_usage") as usage, redirect_stdout(io.StringIO()):
                usage.return_value.free = 1
                with self.assertRaisesRegex(SystemExit, "空间不足"):
                    backup_database(src, dest)
            self.assertFalse(dest.exists())
