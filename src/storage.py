"""SQLite 状态库:下载记录、去重、统计。

单进程内所有读写都走这里;操作都很轻量,直接同步调用并加锁。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id        INTEGER,
    message_id     INTEGER,
    user_id        INTEGER,
    file_unique_id TEXT,
    file_name      TEXT,
    size           INTEGER DEFAULT 0,
    category       TEXT,
    path           TEXT,
    status         TEXT NOT NULL,   -- queued/paused/downloading/done/failed/skipped/cancelled
    error          TEXT,
    received_bytes INTEGER DEFAULT 0,
    use_user       INTEGER DEFAULT 0,
    user_chat_id   INTEGER DEFAULT 0,
    user_message_id INTEGER DEFAULT 0,
    created_at     REAL,
    finished_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_files_uid    ON files(file_unique_id);
CREATE INDEX IF NOT EXISTS idx_files_cat    ON files(category);
"""

# 视为"已占用"该文件的状态(去重依据;paused 保留 .part 也算占用)
ACTIVE_OR_DONE = ("queued", "paused", "downloading", "done")


class Database:
    def __init__(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            # 旧库迁移:补 received_bytes / use_user / user_chat_id / user_message_id 列
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(files)")}
            if "received_bytes" not in cols:
                self._conn.execute("ALTER TABLE files ADD COLUMN received_bytes INTEGER DEFAULT 0")
            if "use_user" not in cols:
                self._conn.execute("ALTER TABLE files ADD COLUMN use_user INTEGER DEFAULT 0")
            if "user_chat_id" not in cols:
                self._conn.execute("ALTER TABLE files ADD COLUMN user_chat_id INTEGER DEFAULT 0")
            if "user_message_id" not in cols:
                self._conn.execute("ALTER TABLE files ADD COLUMN user_message_id INTEGER DEFAULT 0")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    def insert_file(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        file_unique_id: str,
        file_name: Optional[str],
        size: int,
        status: str = "queued",
        use_user: bool = False,
        user_chat_id: int = 0,
        user_message_id: int = 0,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO files (chat_id, message_id, user_id, file_unique_id,"
                " file_name, size, status, use_user, user_chat_id, user_message_id, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (chat_id, message_id, user_id, file_unique_id, file_name, size,
                 status, int(bool(use_user)), int(user_chat_id or 0),
                 int(user_message_id or 0), time.time()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def has_active_or_done(self, file_unique_id: str) -> bool:
        if not file_unique_id:
            return False
        # 占位符按状态列表动态生成,避免增删状态时参数个数不匹配
        placeholders = ",".join("?" * len(ACTIVE_OR_DONE))
        with self._lock:
            row = self._conn.execute(
                f"SELECT 1 FROM files WHERE file_unique_id=?"
                f" AND status IN ({placeholders}) LIMIT 1",
                (file_unique_id, *ACTIVE_OR_DONE),
            ).fetchone()
            return row is not None

    def get_file(self, file_id: int) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM files WHERE id=?", (file_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_status(
        self,
        file_id: int,
        status: str,
        category: Optional[str] = None,
        path: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        sets = ["status=?"]
        args = [status]
        if category is not None:
            sets.append("category=?")
            args.append(category)
        if path is not None:
            sets.append("path=?")
            args.append(path)
        if error is not None:
            sets.append("error=?")
            args.append(error)
        if status in ("done", "failed", "skipped", "cancelled"):
            sets.append("finished_at=?")
            args.append(time.time())
        args.append(file_id)
        with self._lock:
            self._conn.execute(f"UPDATE files SET {', '.join(sets)} WHERE id=?", args)
            self._conn.commit()

    def set_received(self, file_id: int, received: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE files SET received_bytes=? WHERE id=?", (received, file_id)
            )
            self._conn.commit()

    def set_user_message(
        self, file_id: int, user_message_id: int, user_chat_id: Optional[int] = None,
    ) -> None:
        with self._lock:
            if user_chat_id is not None:
                self._conn.execute(
                    "UPDATE files SET user_message_id=?, user_chat_id=? WHERE id=?",
                    (int(user_message_id), int(user_chat_id), file_id),
                )
            else:
                self._conn.execute(
                    "UPDATE files SET user_message_id=? WHERE id=?",
                    (int(user_message_id), file_id),
                )
            self._conn.commit()

    def get_paused(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM files WHERE status='paused' ORDER BY id"
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_file(self, file_id: int, remove_from_disk: bool = True) -> Optional[dict]:
        """删除记录;若为已完成且文件存在,一并从磁盘删除。返回被删记录供通知。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM files WHERE id=?", (file_id,)
            ).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM files WHERE id=?", (file_id,))
            self._conn.commit()
        record = dict(row)
        if remove_from_disk and record.get("path"):
            p = Path(record["path"])
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        return record

    # ------------------------------------------------------------------
    def list_files(
        self,
        status: Optional[str] = None,
        category: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        where, args = [], []
        if status:
            where.append("status=?")
            args.append(status)
        if category:
            where.append("category=?")
            args.append(category)
        if q:
            where.append("file_name LIKE ?")
            args.append(f"%{q}%")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) FROM files {clause}", args
            ).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT * FROM files {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        return {"total": total, "items": [dict(r) for r in rows]}

    def recent_done(self, limit: int = 6) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM files WHERE status='done' ORDER BY finished_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def stats(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n, COALESCE(SUM(size),0) AS bytes"
                " FROM files GROUP BY status"
            ).fetchall()
            cats = self._conn.execute(
                "SELECT category, COUNT(*) AS n, COALESCE(SUM(size),0) AS bytes"
                " FROM files WHERE status='done' GROUP BY category"
            ).fetchall()
        out = {}
        for r in rows:
            out[r["status"]] = r["n"]
        # 已占用空间:已完成 + 下载中
        out["total_bytes"] = sum(
            r["bytes"] for r in rows if r["status"] in ("done", "downloading")
        )
        out["by_category"] = [dict(r) for r in cats]
        return out
