"""Back up one stable, read-only SQLite snapshot during an in-place Mac upgrade."""

import shutil
import sqlite3
import time
from contextlib import closing


def backup_database(path, destination):
    temporary = destination.with_suffix(".sqlite3.partial")
    if destination.exists() or temporary.exists():
        raise SystemExit("备份文件已存在，未覆盖原文件。")
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as source:
        # Keep the snapshot even when another connection commits between backup steps.
        source.execute("BEGIN")
        source.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        pages = source.execute("PRAGMA page_count").fetchone()[0]
        page_size = source.execute("PRAGMA page_size").fetchone()[0]
        size = pages * page_size
        free = shutil.disk_usage(destination.parent).free
        print(f"数据库 {size / 2**30:.2f} GiB，可用 {free / 2**30:.2f} GiB。", flush=True)
        if free < size + 1024**3:
            raise SystemExit("空间不足，请留出数据库大小和至少 1 GiB 余量，未重启。")
        started = last_progress = time.monotonic()
        last_message = started - 5
        lowest = pages + 1

        def progress(status, remaining, total):
            nonlocal lowest, last_progress, last_message
            now = time.monotonic()
            busy = status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            if not busy and remaining < lowest:
                last_progress = now
                lowest = remaining
            if now - last_progress >= 120:
                raise SystemExit("备份连续 120 秒没有推进，已退出，未重启服务。")
            if now - last_message >= 5 or status == sqlite3.SQLITE_DONE:
                last_message = now
                label = "等待数据库锁" if busy else (
                    f"复制进度 {(total - remaining) / max(total, 1):.1%}，剩余 {remaining} 页"
                )
                print(f"{label}，耗时 {now - started:.0f} 秒", flush=True)

        with closing(sqlite3.connect(temporary)) as target:
            source.backup(target, pages=2048, progress=progress)
            source.rollback()  # Release the pinned WAL before scanning the destination.
            print("复制完成，正在校验备份，文件大小将保持不变。", flush=True)
            last_message = time.monotonic()

            def checking():
                nonlocal last_message
                now = time.monotonic()
                if now - last_message >= 10:
                    last_message = now
                    print(f"校验中，累计耗时 {now - started:.0f} 秒", flush=True)
                return 0

            target.set_progress_handler(checking, 100000)
            if target.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise SystemExit("备份验证失败，未重启服务。")
    temporary.rename(destination)
