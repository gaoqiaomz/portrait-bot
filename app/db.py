"""SQLite 持久化：任务、日志、密码缓存。"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL,
    status       TEXT NOT NULL,              -- queued/downloading/extracting/organizing/waiting/done/failed/skipped
    stage        TEXT DEFAULT '',
    progress     INTEGER DEFAULT 0,
    source       TEXT DEFAULT 'tg',          -- tg / watch / web
    chat_id      INTEGER,
    message_id   INTEGER,
    file_name    TEXT,
    file_size    INTEGER DEFAULT 0,
    local_path   TEXT,
    extract_dir  TEXT,
    archive_kind TEXT,
    group_key    TEXT,
    group_dir    TEXT,
    vol_parts    INTEGER DEFAULT 0,
    vol_deadline REAL,
    password     TEXT,
    author       TEXT,
    author_note  TEXT,
    author_locked INTEGER DEFAULT 0,         -- 1 = 人工指定，识别阶段不再覆盖
    reorg_from   TEXT,                       -- 重新归档前的原路径（回滚用）
    reorg_at     REAL,                       -- 最近一次重新归档的时间
    target_path  TEXT,
    url          TEXT,                       -- 链接抓取任务的原始地址
    error        TEXT,
    notify       INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS task_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    ts      REAL NOT NULL,
    line    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_log_task ON task_log(task_id);
CREATE TABLE IF NOT EXISTS pwd_cache (
    fp   TEXT PRIMARY KEY,
    pwd  TEXT,
    ts   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dedup (
    key  TEXT PRIMARY KEY,
    ts   REAL NOT NULL
);
"""


class DB:
    def __init__(self, path: Path):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        self._migrate()

    def _migrate(self) -> None:
        """给老库补列（升级时不丢历史任务）。"""
        cols = {r["name"] for r in self.query("PRAGMA table_info(tasks)")}
        for name, ddl in (
            ("extract_dir", "TEXT"),
            ("group_key", "TEXT"),
            ("group_dir", "TEXT"),
            ("vol_parts", "INTEGER DEFAULT 0"),
            ("vol_deadline", "REAL"),
            ("url", "TEXT"),
            ("author_locked", "INTEGER DEFAULT 0"),
            ("reorg_from", "TEXT"),
            ("reorg_at", "REAL"),
        ):
            if name not in cols:
                self.execute_and_commit(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}")
        # 老任务里 author 是自动识别的结果，不能被当成人工指定
        self.execute_and_commit(
            "UPDATE tasks SET author_locked=0 WHERE author_locked IS NULL")

    # ---------- 基础 ----------
    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute_and_commit(self, sql: str, params: tuple = ()) -> None:
        with self._lock:
            self._conn.execute(sql, params)
            self._conn.commit()

    # ---------- 任务 ----------
    def create_task(self, **kw: Any) -> int:
        now = time.time()
        data = {
            "created_at": now,
            "updated_at": now,
            "status": "queued",
            **kw,
        }
        cols = ",".join(data)
        ph = ",".join("?" * len(data))
        with self._lock:
            cur = self._conn.execute(
                f"INSERT INTO tasks ({cols}) VALUES ({ph})", tuple(data.values())
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_task(self, task_id: int, **kw: Any) -> None:
        if not kw:
            return
        kw["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in kw)
        with self._lock:
            self._conn.execute(
                f"UPDATE tasks SET {sets} WHERE id=?", (*kw.values(), task_id)
            )
            self._conn.commit()

    def get_task(self, task_id: int) -> dict | None:
        return self.one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def update_task_if(self, task_id: int, expect: tuple[str, ...], **kw: Any) -> bool:
        """条件更新：只有当任务当前状态还在 expect 里才写。

        并发修改的兜底：同一个任务被两个请求同时改作者时，先读到 done 的那个
        可能已经把状态改成 organizing，第二个请求的 WHERE 就匹配不上，
        于是它只能去读最新状态重来，不会两边同时搬文件。
        """
        if not kw:
            return False
        kw["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in kw)
        ph = ",".join("?" * len(expect))
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE tasks SET {sets} WHERE id=? AND status IN ({ph})",
                (*kw.values(), task_id, *expect),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def active_group_task(self, key: str) -> dict | None:
        return self.one(
            "SELECT * FROM tasks WHERE group_key=? AND status IN "
            "('collecting','waiting_volumes','queued','extracting') "
            "ORDER BY id DESC LIMIT 1",
            (key,),
        )

    def list_tasks(self, limit: int = 100) -> list[dict]:
        return self.query("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,))

    def stats(self) -> dict:
        rows = self.query("SELECT status, COUNT(*) c FROM tasks GROUP BY status")
        out = {r["status"]: r["c"] for r in rows}
        out["total"] = sum(out.values())
        return out

    # ---------- 日志 ----------
    def log(self, task_id: int, line: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO task_log (task_id, ts, line) VALUES (?,?,?)",
                (task_id, time.time(), line),
            )
            self._conn.commit()

    def logs(self, task_id: int, limit: int = 400) -> list[dict]:
        rows = self.query(
            "SELECT ts, line FROM task_log WHERE task_id=? ORDER BY id DESC LIMIT ?",
            (task_id, limit),
        )
        return list(reversed(rows))

    # ---------- 密码缓存 ----------
    def cached_password(self, fp: str) -> str | None:
        row = self.one("SELECT pwd FROM pwd_cache WHERE fp=?", (fp,))
        return row["pwd"] if row else None

    def cache_password(self, fp: str, pwd: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO pwd_cache (fp, pwd, ts) VALUES (?,?,?)",
                (fp, pwd or "", time.time()),
            )
            self._conn.commit()

    # ---------- 去重（同一文件重复发送）----------
    def seen(self, key: str) -> bool:
        if not key:
            return False
        return self.one("SELECT 1 FROM dedup WHERE key=?", (key,)) is not None

    def mark_seen(self, key: str) -> None:
        if not key:
            return
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO dedup (key, ts) VALUES (?,?)", (key, time.time())
            )
            self._conn.commit()
