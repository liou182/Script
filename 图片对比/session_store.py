# -*- coding: utf-8 -*-
"""
对比会话 / 操作任务的持久化存储(SQLite)。

用途:
  1. done 表   —— 记录每个目录对下已比对完成的相对路径, 支持对比断点续扫
  2. tasks 表  —— 记录每个待操作文件及执行状态, 支持操作断点续做
  3. meta 表   —— 保存模式/目录/阈值等会话信息

只依赖 Python 标准库 sqlite3。
"""
import os
import json
import zlib
import sqlite3
import threading
import datetime

# done 表分片数: 按 rel 的 CRC32 哈希均匀分表(0-15)。
# 不用前缀分片, 因为实际路径常共享公共前缀(如全部以 images/ 开头),
# 前缀分片会退化成单表; 哈希分片可保证均匀分布。
_SHARDS = 16


def _shard_of(rel: str) -> int:
    return zlib.crc32(rel.encode("utf-8", errors="surrogateescape")) % _SHARDS


def _done_schema() -> str:
    return "\n".join(
        f"CREATE TABLE IF NOT EXISTS done_s{i} ("
        f"pair_idx INTEGER NOT NULL, rel TEXT NOT NULL, "
        f"PRIMARY KEY (pair_idx, rel)) WITHOUT ROWID;" for i in range(_SHARDS))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
""" + _done_schema() + """
CREATE TABLE IF NOT EXISTS tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    rel        TEXT NOT NULL,
    src        TEXT NOT NULL,
    dst        TEXT,
    kind       TEXT,
    action     TEXT,
    status     TEXT NOT NULL DEFAULT 'pending',
    note       TEXT,
    updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_src ON tasks(src);
CREATE INDEX IF NOT EXISTS idx_task_status ON tasks(status, id);
"""


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


class SessionStore:
    """一个对比会话对应一个 .db 文件"""

    def __init__(self, path: str, meta=None):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self._done_buf = []
        if meta:
            self.set_meta(meta)

    # ---------------- meta ----------------
    def set_meta(self, data: dict) -> None:
        with self._lock:
            self._conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [(str(k), str(v)) for k, v in data.items()])
            self._conn.commit()

    def get_meta(self, key: str, default=None):
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    # ---------------- 对比断点(16 分片) ----------------
    def done_count(self, pair_idx=None) -> int:
        total = 0
        for i in range(_SHARDS):
            if pair_idx is None:
                total += self._conn.execute(
                    f"SELECT COUNT(*) FROM done_s{i}").fetchone()[0]
            else:
                total += self._conn.execute(
                    f"SELECT COUNT(*) FROM done_s{i} WHERE pair_idx=?",
                    (pair_idx,)).fetchone()[0]
        return total

    def done_in_range(self, pair_idx: int, lo: str, hi: str) -> set:
        """返回该范围内已完成比对的 rel 集合(哈希分片需遍历全部表)"""
        out = set()
        with self._lock:
            for s in range(_SHARDS):
                rows = self._conn.execute(
                    f"SELECT rel FROM done_s{s} "
                    f"WHERE pair_idx=? AND rel>=? AND rel<=?",
                    (pair_idx, lo, hi))
                out.update(r[0] for r in rows)
        return out

    def mark_done(self, pair_idx: int, rel: str) -> None:
        self._done_buf.append((int(pair_idx), rel))
        if len(self._done_buf) >= 5000:
            self.flush_done()

    def flush_done(self) -> None:
        if not self._done_buf:
            return
        buf, self._done_buf = self._done_buf, []
        groups = {}
        for pi, rel in buf:
            groups.setdefault(_shard_of(rel), []).append((pi, rel))
        with self._lock:
            for s, rows in groups.items():
                self._conn.executemany(
                    f"INSERT OR IGNORE INTO done_s{s}(pair_idx, rel) "
                    f"VALUES(?, ?)", rows)
            self._conn.commit()

    def reset(self) -> None:
        """清空断点数据(用户选择重新开始)"""
        with self._lock:
            for i in range(_SHARDS):
                self._conn.execute(f"DELETE FROM done_s{i}")
            self._conn.execute("DELETE FROM tasks")
            self._conn.commit()
        self._done_buf.clear()

    # ---------------- 操作任务 ----------------
    def add_tasks(self, items, action: str) -> int:
        """items: [(rel, src, dst, kind)] 或 [(rel, src, kind)]; 返回新增条数"""
        rows = []
        now = _now()
        for it in items:
            if len(it) == 4:
                rel, src, dst, kind = it
            else:
                rel, src, kind = it
                dst = ""
            rows.append((rel, src, dst or "", kind, action, "pending", now))
        with self._lock:
            cur = self._conn.executemany(
                "INSERT OR IGNORE INTO tasks"
                "(rel, src, dst, kind, action, status, updated_at) "
                "VALUES(?,?,?,?,?,?,?)", rows)
            self._conn.commit()
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    def pending_count(self, action=None) -> int:
        if action:
            return self._conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status='pending' "
                "AND action=?", (action,)).fetchone()[0]
        return self._conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status='pending'").fetchone()[0]

    def fetch_pending(self, limit: int, action=None):
        """按 id 顺序取一批未完成任务"""
        if action:
            return self._conn.execute(
                "SELECT id, rel, src, dst, kind FROM tasks "
                "WHERE status='pending' AND action=? ORDER BY id LIMIT ?",
                (action, limit)).fetchall()
        return self._conn.execute(
            "SELECT id, rel, src, dst, kind FROM tasks "
            "WHERE status='pending' ORDER BY id LIMIT ?",
            (limit,)).fetchall()

    def mark_tasks(self, ids, status: str, note: str = "") -> None:
        if not ids:
            return
        now = _now()
        with self._lock:
            self._conn.executemany(
                "UPDATE tasks SET status=?, note=?, updated_at=? WHERE id=?",
                [(status, note, now, i) for i in ids])
            self._conn.commit()

    def requeue_failed(self, action=None) -> int:
        """把失败/跳过的任务重置为 pending, 用于用户修正路径后重试"""
        now = _now()
        with self._lock:
            if action:
                cur = self._conn.execute(
                    "UPDATE tasks SET status='pending', note='', updated_at=? "
                    "WHERE status IN ('failed', 'skipped') AND action=?",
                    (now, action))
            else:
                cur = self._conn.execute(
                    "UPDATE tasks SET status='pending', note='', updated_at=? "
                    "WHERE status IN ('failed', 'skipped')", (now,))
            self._conn.commit()
        return cur.rowcount

    def task_stats(self) -> dict:
        out = {}
        for status, cnt in self._conn.execute(
                "SELECT status, COUNT(*) FROM tasks GROUP BY status"):
            out[status] = cnt
        return out

    def iter_task_rows(self, status: str, action=None):
        """按状态导出任务记录"""
        if action:
            return self._conn.execute(
                "SELECT id, rel, src, dst, kind, action, status, note, "
                "updated_at FROM tasks WHERE status=? AND action=? "
                "ORDER BY id", (status, action))
        return self._conn.execute(
            "SELECT id, rel, src, dst, kind, action, status, note, "
            "updated_at FROM tasks WHERE status=? ORDER BY id", (status,))

    # ---------------- 生命周期 ----------------
    def close(self) -> None:
        try:
            self.flush_done()
        finally:
            try:
                self._conn.commit()
            finally:
                self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False


# ===========================================================================
# 结果明细库: 全量保存对比结果, 使文件操作/导出不受内存保留上限影响
# ===========================================================================

_RESULT_SCHEMA = """
CREATE TABLE IF NOT EXISTS results (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    kind   TEXT NOT NULL,
    pair   INTEGER NOT NULL,
    label  TEXT,
    rel    TEXT NOT NULL,
    side_a TEXT,
    side_b TEXT,
    md5_a  TEXT,
    md5_b  TEXT,
    method TEXT,
    score  TEXT,
    sim    TEXT,
    note   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_result_key ON results(pair, rel);
CREATE INDEX IF NOT EXISTS idx_result_kind ON results(kind, id);
CREATE TABLE IF NOT EXISTS dup_paths (
    scope       TEXT NOT NULL,
    rel         TEXT NOT NULL,
    occurrences INTEGER,
    labels      TEXT,
    paths       TEXT,
    PRIMARY KEY (scope, rel)
) WITHOUT ROWID;
"""


class ResultStore:
    """一个对比轮次对应一个 .db 文件, 逐条持久化全部结果明细"""

    def __init__(self, path: str):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_RESULT_SCHEMA)
        self._conn.commit()
        self._buf = []
        self._dup_buf = []

    def add(self, kind: str, entry: dict) -> None:
        sec = entry.get("secondary") or {}
        if sec:
            sim = "YES" if sec.get("similar") else "NO"
            method = sec.get("method", "")
            score = str(sec.get("score", ""))
            note = sec.get("note", "")
        else:
            sim, method, score = "", "", ""
            note = entry.get("error", "")
        self._buf.append((
            kind, int(entry.get("pair", 0)), entry.get("label", ""),
            entry.get("rel", ""), entry.get("side_a", ""),
            entry.get("side_b", ""), entry.get("side_a_md5", ""),
            entry.get("side_b_md5", ""), method, score, sim, note))
        if len(self._buf) >= 2000:
            self.flush()

    def flush(self) -> None:
        if self._buf:
            buf, self._buf = self._buf, []
            with self._lock:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO results"
                    "(kind, pair, label, rel, side_a, side_b, md5_a, md5_b, "
                    "method, score, sim, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    buf)
                self._conn.commit()
        self.flush_dups()

    def add_dup(self, scope: str, entry: dict) -> None:
        """跨目录重复路径明细: 全量落盘, 导出不受内存上限"""
        self._dup_buf.append((
            scope, entry.get("rel", ""), len(entry.get("paths") or []),
            json.dumps(entry.get("labels") or [], ensure_ascii=False),
            json.dumps(entry.get("paths") or [], ensure_ascii=False)))
        if len(self._dup_buf) >= 2000:
            self.flush_dups()

    def flush_dups(self) -> None:
        if not self._dup_buf:
            return
        buf, self._dup_buf = self._dup_buf, []
        with self._lock:
            self._conn.executemany(
                "INSERT OR REPLACE INTO dup_paths"
                "(scope, rel, occurrences, labels, paths) VALUES(?,?,?,?,?)",
                buf)
            self._conn.commit()

    def dup_total(self, scope: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM dup_paths WHERE scope=?",
            (scope,)).fetchone()[0]

    def iter_dups(self, scope: str, batch: int = 5000):
        """流式产出 (rel, occurrences, labels_json, paths_json)"""
        last = ""
        while True:
            rows = self._conn.execute(
                "SELECT rel, occurrences, labels, paths FROM dup_paths "
                "WHERE scope=? AND rel>? ORDER BY rel LIMIT ?",
                (scope, last, batch)).fetchall()
            if not rows:
                return
            for r in rows:
                yield tuple(r)
            last = rows[-1][0]

    def clear(self) -> None:
        """清空结果(同一会话重新开始新的一轮对比时)"""
        self._buf.clear()
        self._dup_buf.clear()
        with self._lock:
            self._conn.execute("DELETE FROM results")
            self._conn.execute("DELETE FROM dup_paths")
            self._conn.commit()

    def counts(self) -> dict:
        return {k: c for k, c in self._conn.execute(
            "SELECT kind, COUNT(*) FROM results GROUP BY kind")}

    def count(self, kinds, side: str = "a") -> int:
        kinds = list(kinds or [])
        if not kinds:
            return 0
        col = "side_a" if side == "a" else "side_b"
        ph = ",".join("?" * len(kinds))
        return self._conn.execute(
            f"SELECT COUNT(*) FROM results WHERE kind IN ({ph}) "
            f"AND {col}<>''", tuple(kinds)).fetchone()[0]

    def iter_items(self, kinds, side: str = "a", batch: int = 5000):
        """流式产出 (rel, src, label, kind), 供生成操作任务使用"""
        kinds = list(kinds or [])
        if not kinds:
            return
        col = "side_a" if side == "a" else "side_b"
        ph = ",".join("?" * len(kinds))
        last = 0
        while True:
            rows = self._conn.execute(
                f"SELECT id, rel, {col}, label, kind FROM results "
                f"WHERE kind IN ({ph}) AND id>? AND {col}<>'' "
                f"ORDER BY id LIMIT ?", (*kinds, last, batch)).fetchall()
            if not rows:
                return
            for r in rows:
                yield (r[1], r[2], r[3], r[4])
            last = rows[-1][0]

    def head_items(self, kinds, side: str = "a", limit: int = 60):
        """取前若干条(rel, src, label, kind), 用于操作预览"""
        kinds = list(kinds or [])
        if not kinds:
            return []
        col = "side_a" if side == "a" else "side_b"
        ph = ",".join("?" * len(kinds))
        rows = self._conn.execute(
            f"SELECT rel, {col}, label, kind FROM results "
            f"WHERE kind IN ({ph}) AND {col}<>'' ORDER BY id LIMIT ?",
            (*kinds, int(limit))).fetchall()
        return [tuple(r) for r in rows]

    def iter_rows(self, kind: str, batch: int = 5000):
        """流式产出某类别的完整明细(与全局 CSV 列一致)"""
        last = 0
        while True:
            rows = self._conn.execute(
                "SELECT id, label, rel, side_a, side_b, md5_a, md5_b, "
                "method, score, sim, note FROM results "
                "WHERE kind=? AND id>? ORDER BY id LIMIT ?",
                (kind, last, batch)).fetchall()
            if not rows:
                return
            for r in rows:
                yield r[1:]
            last = rows[-1][0]

    def close(self) -> None:
        try:
            self.flush()
        finally:
            try:
                self._conn.commit()
            finally:
                self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False
