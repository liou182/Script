#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
两个独立下载 TAB (与对比功能完全解耦, 不修改任何对比逻辑):

  ④ SSH 目录下载:  连接远程主机, 把指定远程目录(含递归子目录)按相同
                   相对路径结构下载到本地指定目录。
  ⑤ 数据库路径下载: 连接数据库执行 SQL 片段, 从结果中提取图片/文件的
                   相对路径, 拼接指定前缀(HTTP(S) 或 SSH 远程)下载到
                   本地, 本地同样按相对路径存放。

依赖: paramiko (SSH/SFTP), pymysql (MySQL), sqlite3 (内置),
      psycopg2 (PostgreSQL, 可选, 未安装则该类型不可用)
"""

import os
import io
import queue
import hashlib
import re
import shlex
import shutil
import socket
import sqlite3
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import posixpath
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from typing import Callable, Dict, List, Optional, Tuple

import paramiko

# ===========================================================================
# 通用工具
# ===========================================================================


def norm_rel(raw: str) -> Optional[str]:
    """
    规范化相对路径: 统一 / 分隔, 去掉首尾空白与开头的 ./ 或 /。
    含 ".." 段或空串视为非法, 返回 None (防目录穿越)。
    """
    if raw is None:
        return None
    rel = str(raw).strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    if not rel or rel in (".", "/"):
        return None
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def local_path(local_dir: str, rel: str) -> str:
    """rel (/ 分隔) 映射为本地路径"""
    return os.path.join(local_dir, *rel.split("/"))


class TabWorker(threading.Thread):
    """通用 worker: 跑 fn, 结束/异常都投递到 q"""

    def __init__(self, fn, q: queue.Queue, label: str):
        super().__init__(daemon=True)
        self.fn = fn
        self.q = q
        self.label = label

    def run(self):
        try:
            result = self.fn()
            self.q.put((self.label, "done", result))
        except Exception as e:  # noqa: BLE001
            import traceback
            self.q.put((self.label, "error",
                        f"{type(e).__name__}: {e}",
                        traceback.format_exc()))


class _StopFlag:
    def __init__(self):
        self._ev = threading.Event()

    def set(self):
        self._ev.set()

    def clear(self):
        self._ev.clear()

    def is_set(self):
        return self._ev.is_set()


class ResumeStore:
    """
    断点续下载记录 (SQLite 持久化)。
    进程意外退出/断电后重新打开仍能读取上次进度, 从断开处继续。
    以 job_key 区分任务 (目录/参数组合), 每个相对路径一条记录。
    """

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=20)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._uncommitted = 0
        self._init()

    def _init(self):
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs(
                    job_key TEXT PRIMARY KEY,
                    title   TEXT,
                    total   INTEGER DEFAULT 0,
                    created REAL,
                    updated REAL
                );
                CREATE TABLE IF NOT EXISTS items(
                    job_key TEXT NOT NULL,
                    rel     TEXT NOT NULL,
                    size    INTEGER DEFAULT 0,
                    state   TEXT DEFAULT 'pending',
                    err     TEXT DEFAULT '',
                    updated REAL,
                    PRIMARY KEY(job_key, rel)
                );
                CREATE INDEX IF NOT EXISTS idx_items_job ON items(job_key, state);
                """
            )
            self._conn.commit()

    # ---------- 查询 ----------
    def summary(self, job_key: str) -> Tuple[int, int, int]:
        """返回 (总条数, 已完成, 失败)"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*),"
                " COALESCE(SUM(CASE WHEN state='done' THEN 1 ELSE 0 END),0),"
                " COALESCE(SUM(CASE WHEN state='fail' THEN 1 ELSE 0 END),0)"
                " FROM items WHERE job_key=?", (job_key,)).fetchone()
        return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)

    def has_progress(self, job_key: str) -> bool:
        return self.summary(job_key)[0] > 0

    # ---------- 同步任务清单 ----------
    def sync(self, job_key: str, title: str,
             entries: List[Tuple[str, int]]) -> set:
        """
        用最新的任务清单同步数据库:
          新增 -> pending; 远端大小变化且已完成 -> 重新 pending;
          已不存在的 -> 删除。
        返回已完成的 rel 集合。
        """
        now = time.time()
        cur_rels = {rel for rel, _ in entries}
        with self._lock:
            c = self._conn
            c.execute(
                "INSERT INTO jobs(job_key,title,total,created,updated)"
                " VALUES(?,?,?,?,?)"
                " ON CONFLICT(job_key) DO UPDATE SET"
                " title=excluded.title, total=excluded.total, updated=excluded.updated",
                (job_key, title, len(entries), now, now))
            rows = c.execute(
                "SELECT rel, size, state FROM items WHERE job_key=?",
                (job_key,)).fetchall()
            known: Dict[str, Tuple[int, str]] = {
                r[0]: (int(r[1] or 0), r[2]) for r in rows}
            stale = [r for r in known if r not in cur_rels]
            if stale:
                c.executemany(
                    "DELETE FROM items WHERE job_key=? AND rel=?",
                    [(job_key, r) for r in stale])
            for rel, size in entries:
                prev = known.get(rel)
                size = int(size or 0)
                if prev is None:
                    c.execute(
                        "INSERT INTO items(job_key,rel,size,state,err,updated)"
                        " VALUES(?,?,?,'pending','',?)",
                        (job_key, rel, size, now))
                elif prev[1] == "done" and size and prev[0] and size != prev[0]:
                    c.execute(
                        "UPDATE items SET state='pending', size=?, err='',"
                        " updated=? WHERE job_key=? AND rel=?",
                        (size, now, job_key, rel))
                elif prev[1] != "done":
                    c.execute(
                        "UPDATE items SET size=?, updated=?"
                        " WHERE job_key=? AND rel=?",
                        (size, now, job_key, rel))
            done = {r[0] for r in c.execute(
                "SELECT rel FROM items WHERE job_key=? AND state='done'",
                (job_key,)).fetchall()}
            c.commit()
        return done

    # ---------- 结果标记 ----------
    def mark_done(self, job_key: str, rel: str, size: int = 0):
        with self._lock:
            self._conn.execute(
                "UPDATE items SET state='done', size=?, err='', updated=?"
                " WHERE job_key=? AND rel=?",
                (int(size or 0), time.time(), job_key, rel))
            self._bump()

    def mark_fail(self, job_key: str, rel: str, err: str):
        with self._lock:
            self._conn.execute(
                "UPDATE items SET state='fail', err=?, updated=?"
                " WHERE job_key=? AND rel=?",
                (str(err)[:500], time.time(), job_key, rel))
            self._bump()

    def _bump(self):
        self._uncommitted += 1
        if self._uncommitted >= 10:
            self._conn.commit()
            self._uncommitted = 0

    def flush(self):
        with self._lock:
            self._conn.commit()
            self._uncommitted = 0

    # ---------- 清零 ----------
    def reset(self, job_key: str):
        with self._lock:
            self._conn.execute("DELETE FROM items WHERE job_key=?", (job_key,))
            self._conn.execute("DELETE FROM jobs WHERE job_key=?", (job_key,))
            self._conn.commit()

    def close(self):
        with self._lock:
            try:
                self._conn.commit()
                self._conn.close()
            except Exception:
                pass


# ===========================================================================
# SSH / SFTP 下载核心
# ===========================================================================


def build_ssh(host: str, port: int, username: str,
              password: Optional[str] = None,
              timeout: int = 15) -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs: Dict = {
        "hostname": host, "port": port, "username": username,
        "timeout": timeout, "allow_agent": False, "look_for_keys": False,
    }
    if password:
        kwargs["password"] = password
    else:
        # 无密码时尝试本机默认密钥
        kwargs["allow_agent"] = True
        kwargs["look_for_keys"] = True
    client.connect(**kwargs)
    return client


def close_quietly(obj) -> None:
    if obj is None:
        return
    try:
        obj.close()
    except Exception:
        pass


def _sftp_fetch_one(sftp: paramiko.SFTPClient, remote_abs: str,
                    local_file: str, size: int, stop: _StopFlag,
                    resume: bool = True) -> None:
    """
    下载单个文件。使用固定 .part 临时文件, 若存在则从已有字节偏移续传
    (跨进程也有效)。校验大小后原子改名。
    """
    os.makedirs(os.path.dirname(local_file) or ".", exist_ok=True)
    part = local_file + ".part"
    offset = 0
    if resume and os.path.exists(part):
        try:
            offset = os.path.getsize(part)
        except OSError:
            offset = 0
    elif os.path.exists(part):
        try:
            os.remove(part)
        except OSError:
            pass
    if size and offset > size:
        try:
            os.remove(part)
        except OSError:
            pass
        offset = 0
    if size and offset == size and offset > 0:
        os.replace(part, local_file)
        return
    got = offset
    try:
        with sftp.open(remote_abs, "rb") as src, open(part, "ab") as dst:
            if offset:
                src.seek(offset)
            while True:
                if stop.is_set():
                    raise InterruptedError("已中止")
                chunk = src.read(256 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
                got += len(chunk)
        if size and got != size:
            raise IOError(f"大小不一致: 期望 {size}, 实际 {got}")
        os.replace(part, local_file)
    finally:
        pass


def download_pool(jobs_fn: Callable[[], None], jobs: int):
    """起 jobs 个线程执行 jobs_fn, 等待全部结束"""
    threads = [threading.Thread(target=jobs_fn, daemon=True)
               for _ in range(max(1, jobs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def sftp_download_tree(ssh: paramiko.SSHClient, remote_dir: str,
                       local_dir: str, jobs: int = 4,
                       progress_cb: Optional[Callable[[int, int, str], None]] = None,
                       log_cb: Optional[Callable[[str], None]] = None,
                       stop: Optional[_StopFlag] = None,
                       force: bool = False,
                       walk_cb: Optional[Callable[[int, int, int, int, str], None]] = None
                       ) -> Tuple[int, List[str]]:
    """
    递归下载整个远程目录, 本地保持相同相对路径。

    亿级优化: 远程 `find -printf` 流式列举(一次 SSH 往返, 逐块解析), 列举与
    下载通过有界队列流水线并行, 内存占用只与并发数相关, 不随文件总数增长。

    断点续传: 本地已存在且大小一致的文件直接跳过(force=True 全部重下);
    .part 临时文件从已有字节偏移继续。
    walk_cb: (已扫描, 已下载, 已跳过, 已失败, 当前文件) 节流回调。
    返回 (成功数, 失败列表["rel: 原因"], 最多保留 1000 条)。
    """
    stop = stop or _StopFlag()
    remote_dir = remote_dir.rstrip("/").rstrip("\\") or "/"
    jobs = max(1, min(32, int(jobs or 4)))
    os.makedirs(local_dir, exist_ok=True)
    log = log_cb or (lambda _m: None)

    log(f"流式列举远程目录: {remote_dir}")
    if walk_cb:
        walk_cb(0, 0, 0, 0, remote_dir)

    cmd = f'find {shlex.quote(remote_dir)} -type f -printf "%s\\t%P\\0"'
    chan = ssh.get_transport().open_session()
    chan.settimeout(1.0)
    chan.exec_command(cmd)

    stats = {"scanned": 0, "ok": 0, "skip": 0, "fail": 0}
    lock = threading.Lock()
    fail: List[str] = []
    stderr_buf = bytearray()
    last_report = [0.0]

    def drain_stderr():
        while True:
            try:
                data = chan.recv_stderr(65536)
            except socket.timeout:
                continue
            except Exception:
                return
            if not data:
                return
            if len(stderr_buf) < 2000:
                stderr_buf.extend(data[:2000 - len(stderr_buf)])

    def report(cur: str = ""):
        now = time.time()
        if now - last_report[0] < 0.5:
            return
        last_report[0] = now
        with lock:
            s = dict(stats)
        if walk_cb:
            walk_cb(s["scanned"], s["ok"], s["skip"], s["fail"], cur)

    task_q: queue.Queue = queue.Queue(maxsize=jobs * 8)

    def work():
        try:
            sftp = ssh.open_sftp()   # 每个 worker 独立 SFTP channel
        except Exception as e:  # noqa: BLE001
            with lock:
                stats["fail"] += 1
                if len(fail) < 1000:
                    fail.append(f"<sftp 连接失败>: {e}")
            return
        try:
            while True:
                if stop.is_set():
                    return
                try:
                    item = task_q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if item is None:
                    return
                rel, size = item
                try:
                    _sftp_fetch_one(sftp, posixpath.join(remote_dir, rel),
                                    local_path(local_dir, rel), size,
                                    stop, resume=not force)
                    with lock:
                        stats["ok"] += 1
                except InterruptedError:
                    return
                except Exception as e:  # noqa: BLE001
                    with lock:
                        stats["fail"] += 1
                        if len(fail) < 1000:
                            fail.append(f"{rel}: {e}")
                report(rel)
        finally:
            try:
                sftp.close()
            except Exception:
                pass

    threading.Thread(target=drain_stderr, daemon=True).start()
    workers = [threading.Thread(target=work, daemon=True) for _ in range(jobs)]
    for t in workers:
        t.start()

    buf = b""
    stopped = False
    err: Optional[Exception] = None
    try:
        while True:
            if stop.is_set():
                stopped = True
                break
            try:
                chunk = chan.recv(1024 * 1024)
            except socket.timeout:
                continue
            except Exception as e:  # noqa: BLE001
                err = e
                break
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                rec, buf = buf.split(b"\0", 1)
                if not rec:
                    continue
                size_b, sep, rel_b = rec.partition(b"\t")
                if not sep:
                    continue
                try:
                    size = int(size_b)
                except ValueError:
                    continue
                rel = norm_rel(rel_b.decode("utf-8", errors="surrogateescape"))
                if rel is None:
                    continue
                with lock:
                    stats["scanned"] += 1
                if not force:
                    try:
                        if not size or os.path.getsize(
                                local_path(local_dir, rel)) == size:
                            with lock:
                                stats["skip"] += 1
                            report(rel)
                            continue
                    except OSError:
                        pass
                while True:
                    if stop.is_set():
                        stopped = True
                        break
                    try:
                        task_q.put((rel, size), timeout=0.5)
                        break
                    except queue.Full:
                        continue
                if stopped:
                    break
                report(rel)
    finally:
        try:
            chan.close()
        except Exception:
            pass
        for _ in range(jobs):
            while True:
                try:
                    task_q.put(None, timeout=0.5)
                    break
                except queue.Full:
                    if stop.is_set():
                        break
        for t in workers:
            t.join()

    if err is not None:
        raise err

    err_text = stderr_buf.decode("utf-8", errors="replace").strip()
    with lock:
        s = dict(stats)
    if stopped or stop.is_set():
        log(f"已停止: 扫描 {s['scanned']}, 下载 {s['ok']}, "
            f"跳过 {s['skip']}, 失败 {s['fail']}")
        if not fail:
            fail.append("已停止下载")
    else:
        if s["scanned"] == 0 and err_text:
            raise RuntimeError(f"远程列举失败: {err_text[:500]}")
        if err_text:
            log(f"[WARN] find: {err_text[:500]}")
        if s["fail"] > len(fail):
            log(f"[提示] 失败 {s['fail']} 个, 仅显示前 {len(fail)} 条")
        if walk_cb:
            walk_cb(s["scanned"], s["ok"], s["skip"], s["fail"], "完成")
        if progress_cb:
            total = max(s["scanned"], 1)
            progress_cb(total, total, "")
        log(f"完成: 扫描 {s['scanned']}, 下载 {s['ok']}, "
            f"跳过 {s['skip']}, 失败 {s['fail']}")
    return s["ok"], fail


class _TarChannelStream(io.RawIOBase):
    """把 paramiko channel 包装成可被 tarfile 流式读取的文件对象"""

    def __init__(self, chan, stop: _StopFlag):
        self._chan = chan
        self._stop = stop

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        while True:
            if self._stop.is_set():
                raise InterruptedError("已停止下载")
            try:
                data = self._chan.recv(len(b))
            except socket.timeout:
                continue
            if not data:
                return 0
            b[:len(data)] = data
            return len(data)


def _build_pending_manifest(ssh: paramiko.SSHClient, remote_dir: str,
                            local_dir: str, force: bool,
                            stop: _StopFlag,
                            progress_cb: Optional[Callable[[int, int, int, str], None]] = None,
                            log_cb: Optional[Callable[[str], None]] = None
                            ) -> Tuple[str, int, int, int]:
    """
    远程 find 流式扫描, 生成本次待下载清单(NUL 分隔, 每项 "./相对路径")。
    只写入本地缺失或大小不一致的文件, 因此中断后重跑不会重传已完成内容。
    返回 (清单临时路径, 待下载数, 跳过数, 扫描总数)。
    """
    cmd = f'find {shlex.quote(remote_dir)} -type f -printf "%s\\t%P\\0"'
    chan = ssh.get_transport().open_session()
    chan.settimeout(1.0)
    chan.exec_command(cmd)

    stderr_buf = bytearray()

    def drain_stderr():
        while True:
            try:
                data = chan.recv_stderr(65536)
            except socket.timeout:
                continue
            except Exception:
                return
            if not data:
                return
            if len(stderr_buf) < 2000:
                stderr_buf.extend(data[:2000 - len(stderr_buf)])

    threading.Thread(target=drain_stderr, daemon=True).start()

    tmp = tempfile.NamedTemporaryFile(prefix=".ssh_dl_", suffix=".lst",
                                      dir=local_dir, delete=False)
    scanned = 0
    pending = 0
    skipped = 0
    last_report = [0.0]

    def report(cur: str = ""):
        now = time.time()
        if now - last_report[0] < 0.5:
            return
        last_report[0] = now
        if progress_cb:
            progress_cb(scanned, pending, skipped, cur)

    buf = b""
    recv_err: Optional[Exception] = None
    try:
        while True:
            if stop.is_set():
                raise InterruptedError("已停止列举远程目录")
            try:
                chunk = chan.recv(1024 * 1024)
            except socket.timeout:
                continue
            except Exception as e:  # noqa: BLE001
                recv_err = e
                break
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                rec, buf = buf.split(b"\0", 1)
                if not rec:
                    continue
                size_b, sep, rel_b = rec.partition(b"\t")
                if not sep:
                    continue
                try:
                    size = int(size_b)
                except ValueError:
                    continue
                rel = norm_rel(rel_b.decode("utf-8", errors="surrogateescape"))
                if rel is None:
                    continue
                scanned += 1
                if not force:
                    try:
                        if not size or os.path.getsize(
                                local_path(local_dir, rel)) == size:
                            skipped += 1
                            report(rel)
                            continue
                    except OSError:
                        pass
                tmp.write(b"./" + rel.encode("utf-8", errors="surrogateescape")
                          + b"\0")
                pending += 1
                report(rel)
        if recv_err is not None:
            raise recv_err
        tmp.flush()
        tmp.close()
        err_text = stderr_buf.decode("utf-8", errors="replace").strip()
        if scanned == 0 and err_text:
            raise RuntimeError(f"远程列举失败: {err_text[:500]}")
        if err_text and log_cb:
            log_cb(f"[WARN] find: {err_text[:500]}")
        return tmp.name, pending, skipped, scanned
    except BaseException:
        try:
            tmp.close()
        except Exception:
            pass
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise
    finally:
        try:
            chan.close()
        except Exception:
            pass


def sftp_download_tree_tar(ssh: paramiko.SSHClient, remote_dir: str,
                           local_dir: str,
                           progress_cb: Optional[Callable[[int, int, str], None]] = None,
                           log_cb: Optional[Callable[[str], None]] = None,
                           stop: Optional[_StopFlag] = None,
                           force: bool = False,
                           walk_cb: Optional[Callable[[int, int, int, int, str], None]] = None
                           ) -> Tuple[int, List[str]]:
    """
    高速模式: 先远程 find 生成本次待下载清单, 再让远程 tar 只打包这些文件,
    本地边接收边解包。

    海量小文件的瓶颈是每文件多次 SFTP 往返; 本模式整批只占一条 SSH 连接,
    吞吐由带宽决定。中断后重跑会重新生成清单, 只传输剩余文件, 不会重传已完成内容。
    walk_cb: (已扫描, 已下载, 已跳过, 已失败, 当前文件)。
    返回 (成功数, 失败列表, 最多保留 1000 条)。
    """
    stop = stop or _StopFlag()
    remote_dir = remote_dir.rstrip("/").rstrip("\\") or "/"
    os.makedirs(local_dir, exist_ok=True)
    log = log_cb or (lambda _m: None)

    log(f"高速流式下载(tar): {remote_dir}")
    if walk_cb:
        walk_cb(0, 0, 0, 0, remote_dir)
    log("列举远程文件并生成本次待下载清单(本地已存在同尺寸文件将跳过)...")

    def enum_progress(n_scanned, n_pending, n_skipped, cur):
        if walk_cb:
            walk_cb(n_scanned, 0, n_skipped, 0, cur)

    try:
        manifest, pending, skipped, scanned = _build_pending_manifest(
            ssh, remote_dir, local_dir, force, stop,
            progress_cb=enum_progress, log_cb=log_cb)
    except InterruptedError:
        log("已停止列举远程目录")
        return 0, ["已停止下载"]

    log(f"列举完成: 共 {scanned} 个, 待下载 {pending} 个, 跳过 {skipped} 个")
    if pending == 0:
        try:
            os.unlink(manifest)
        except OSError:
            pass
        if walk_cb:
            walk_cb(scanned, 0, skipped, 0, "完成")
        if progress_cb:
            progress_cb(1, 1, "")
        return 0, []

    cmd = f"tar -C {shlex.quote(remote_dir)} --null -T - -cf -"
    chan = ssh.get_transport().open_session()
    chan.settimeout(1.0)
    chan.exec_command(cmd)

    stderr_buf = bytearray()

    def drain_stderr():
        while True:
            try:
                data = chan.recv_stderr(65536)
            except socket.timeout:
                continue
            except Exception:
                return
            if not data:
                return
            if len(stderr_buf) < 2000:
                stderr_buf.extend(data[:2000 - len(stderr_buf)])

    threading.Thread(target=drain_stderr, daemon=True).start()

    def feed_manifest():
        try:
            with open(manifest, "rb") as f:
                while not stop.is_set():
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    chan.sendall(chunk)
            try:
                chan.shutdown_write()
            except Exception:
                pass
        except Exception:
            pass

    feeder = threading.Thread(target=feed_manifest, daemon=True)
    feeder.start()

    stats = {"seen": 0, "ok": 0, "fail": 0, "bytes": 0}
    fail: List[str] = []
    last_report = [0.0]
    start_ts = time.time()

    def report(cur: str = ""):
        now = time.time()
        if now - last_report[0] < 0.5:
            return
        last_report[0] = now
        if walk_cb:
            walk_cb(scanned, stats["ok"], skipped, stats["fail"], cur)

    stopped = False
    interrupted: Optional[Exception] = None
    try:
        stream = io.BufferedReader(_TarChannelStream(chan, stop), 1024 * 1024)
        with tarfile.open(fileobj=stream, mode="r|", encoding="utf-8",
                          errors="surrogateescape") as tf:
            for member in tf:
                if stop.is_set():
                    stopped = True
                    break
                if not member.isfile():
                    continue
                rel = norm_rel(member.name)
                if rel is None:
                    continue
                stats["seen"] += 1
                dest = local_path(local_dir, rel)
                try:
                    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
                    src = tf.extractfile(member)
                    part = dest + ".part"
                    with open(part, "wb") as f:
                        shutil.copyfileobj(src, f, 1024 * 1024)
                    os.replace(part, dest)
                    try:
                        if member.mtime:
                            os.utime(dest, (member.mtime, member.mtime))
                    except OSError:
                        pass
                    stats["ok"] += 1
                    stats["bytes"] += member.size
                except Exception as e:  # noqa: BLE001
                    stats["fail"] += 1
                    if len(fail) < 1000:
                        fail.append(f"{rel}: {e}")
                report(rel)
    except InterruptedError:
        stopped = True
    except Exception as e:  # noqa: BLE001
        interrupted = e
    finally:
        try:
            chan.close()
        except Exception:
            pass
        feeder.join(timeout=3)
        try:
            os.unlink(manifest)
        except OSError:
            pass

    elapsed = max(time.time() - start_ts, 0.001)
    mb = stats["bytes"] / 1024 / 1024
    err_text = stderr_buf.decode("utf-8", errors="replace").strip()
    if interrupted is not None:
        if stats["seen"] == 0 and err_text:
            raise RuntimeError(
                f"远程 tar 失败(可关闭『高速模式』改用 SFTP 模式): {err_text[:500]}")
        raise interrupted
    if stopped or stop.is_set():
        log(f"已停止: 待下载 {pending}, 完成 {stats['ok']}, "
            f"失败 {stats['fail']}")
        if not fail:
            fail.append("已停止下载")
    else:
        if err_text:
            log(f"[WARN] tar: {err_text[:500]}")
        if walk_cb:
            walk_cb(scanned, stats["ok"], skipped, stats["fail"], "完成")
        if progress_cb:
            total = max(scanned, 1)
            progress_cb(total, total, "")
        log(f"完成: 共 {scanned}, 下载 {stats['ok']}, 跳过 {skipped}, "
            f"失败 {stats['fail']}, {mb:.1f} MB, "
            f"平均 {stats['ok'] / elapsed:.1f} 个/s")
    return stats["ok"], fail


def sftp_download_rels(ssh: paramiko.SSHClient, remote_root: str,
                       rels: List[str], local_dir: str, jobs: int = 4,
                       progress_cb: Optional[Callable[[int, int, str], None]] = None,
                       stop: Optional[_StopFlag] = None,
                       store: Optional[ResumeStore] = None,
                       job_key: str = "",
                       title: str = "",
                       force: bool = False,
                       log_cb: Optional[Callable[[str], None]] = None
                       ) -> Tuple[List[str], List[str]]:
    """按相对路径列表从 remote_root 下载 (数据库 TAB 的 SSH 模式), 支持断点续传"""
    stop = stop or _StopFlag()
    remote_root = remote_root.rstrip("/")

    done: set = set()
    if store is not None and job_key:
        done = store.sync(job_key, title or remote_root,
                          [(rel, 0) for rel in rels])
        if force:
            done = set()
        elif done:
            t, d, f = store.summary(job_key)
            log_cb and log_cb(
                f"断点记录: 共 {t} 个, 已完成 {d} 个, 失败 {f} 个 → 本次续传")

    pending: List[str] = []
    skipped = 0
    for rel in rels:
        if not force and rel in done:
            if os.path.exists(local_path(local_dir, rel)):
                skipped += 1
                continue
        pending.append(rel)
    if log_cb:
        log_cb(f"本次需下载 {len(pending)} 个 (跳过已完成 {skipped} 个), 并发 {jobs}")

    ok: List[str] = []
    fail: List[str] = []
    lock = threading.Lock()
    idx = [0]
    total = len(pending) + skipped
    base = skipped

    def work():
        sftp = ssh.open_sftp()
        try:
            while True:
                if stop.is_set():
                    return
                with lock:
                    if idx[0] >= len(pending):
                        return
                    rel = pending[idx[0]]
                    idx[0] += 1
                    cur = idx[0]
                remote_abs = posixpath.join(remote_root, rel)
                local_file = local_path(local_dir, rel)
                succeeded = False
                try:
                    st = sftp.stat(remote_abs)
                    _sftp_fetch_one(sftp, remote_abs, local_file,
                                    st.st_size or 0, stop, resume=not force)
                    succeeded = True
                    with lock:
                        ok.append(rel)
                    if store is not None and job_key:
                        store.mark_done(job_key, rel, st.st_size or 0)
                except InterruptedError:
                    with lock:
                        fail.append(f"{rel}: 已中止")
                    if store is not None and job_key:
                        store.mark_fail(job_key, rel, "已中止")
                    return
                except Exception as e:  # noqa: BLE001
                    with lock:
                        fail.append(f"{rel}: {e}")
                    if store is not None and job_key:
                        store.mark_fail(job_key, rel, str(e))
                if progress_cb:
                    progress_cb(base + cur, total,
                                rel if succeeded else f"[失败] {rel}")
        finally:
            try:
                sftp.close()
            except Exception:
                pass

    download_pool(work, jobs)
    if store is not None and job_key:
        store.flush()
    return ok, fail


# ===========================================================================
# HTTP 下载核心
# ===========================================================================


def http_download_rels(prefix: str, rels: List[str], local_dir: str,
                       jobs: int = 4, timeout: int = 30,
                       progress_cb: Optional[Callable[[int, int, str], None]] = None,
                       stop: Optional[_StopFlag] = None,
                       store: Optional[ResumeStore] = None,
                       job_key: str = "",
                       title: str = "",
                       force: bool = False,
                       log_cb: Optional[Callable[[str], None]] = None
                       ) -> Tuple[List[str], List[str]]:
    """prefix + rel 逐个 HTTP(S) GET, 本地按 rel 存放; 支持 Range 断点续传"""
    stop = stop or _StopFlag()
    base_url = prefix.rstrip("/")

    done: set = set()
    if store is not None and job_key:
        done = store.sync(job_key, title or base_url,
                          [(rel, 0) for rel in rels])
        if force:
            done = set()
        elif done:
            t, d, f = store.summary(job_key)
            log_cb and log_cb(
                f"断点记录: 共 {t} 个, 已完成 {d} 个, 失败 {f} 个 → 本次续传")

    pending: List[str] = []
    skipped = 0
    for rel in rels:
        if not force and rel in done:
            if os.path.exists(local_path(local_dir, rel)):
                skipped += 1
                continue
        pending.append(rel)
    if log_cb:
        log_cb(f"本次需下载 {len(pending)} 个 (跳过已完成 {skipped} 个), 并发 {jobs}")

    ok: List[str] = []
    fail: List[str] = []
    lock = threading.Lock()
    idx = [0]
    total = len(pending) + skipped

    def fetch_one(opener, url, local_file):
        part = local_file + ".part"
        offset = 0
        if not force and os.path.exists(part):
            try:
                offset = os.path.getsize(part)
            except OSError:
                offset = 0
        elif force and os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        req = urllib.request.Request(url)
        if offset:
            req.add_header("Range", f"bytes={offset}-")
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            if status >= 400:
                raise IOError(f"HTTP {status}")
            if offset and status != 206:
                # 服务器不支持 Range, 重头写
                offset = 0
            mode = "ab" if offset else "wb"
            got = offset
            with open(part, mode) as dst:
                while True:
                    if stop.is_set():
                        raise InterruptedError("已中止")
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
                    got += len(chunk)
            ctype_len = resp.headers.get("Content-Length")
            if offset and status == 206 and ctype_len:
                if got != offset + int(ctype_len):
                    raise IOError(
                        f"大小不一致: 期望 {offset + int(ctype_len)}, 实际 {got}")
        os.replace(part, local_file)
        return 0

    def work():
        opener = urllib.request.build_opener()
        opener.addheaders = [("User-Agent", "file-tool/1.0")]
        while True:
            if stop.is_set():
                return
            with lock:
                if idx[0] >= len(pending):
                    return
                rel = pending[idx[0]]
                idx[0] += 1
                cur = idx[0]
            url = f"{base_url}/{urllib.parse.quote(rel)}"
            local_file = local_path(local_dir, rel)
            succeeded = False
            try:
                os.makedirs(os.path.dirname(local_file) or ".", exist_ok=True)
                fetch_one(opener, url, local_file)
                succeeded = True
                with lock:
                    ok.append(rel)
                if store is not None and job_key:
                    store.mark_done(job_key, rel)
            except InterruptedError:
                with lock:
                    fail.append(f"{rel}: 已中止")
                if store is not None and job_key:
                    store.mark_fail(job_key, rel, "已中止")
                return
            except Exception as e:  # noqa: BLE001
                with lock:
                    fail.append(f"{rel}: {e}")
                if store is not None and job_key:
                    store.mark_fail(job_key, rel, str(e))
            if progress_cb:
                progress_cb(skipped + cur, total,
                            rel if succeeded else f"[失败] {rel}")

    download_pool(work, max(1, jobs))
    if store is not None and job_key:
        store.flush()
    return ok, fail


# ===========================================================================
# 数据库访问 (MySQL / SQLite / PostgreSQL)
# ===========================================================================


def db_connect(kind: str, host: str, port: int, user: str,
               password: str, database: str):
    """返回 (conn, 参数占位符样式); kind: mysql/sqlite/postgres"""
    if kind == "mysql":
        import pymysql
        conn = pymysql.connect(host=host, port=port, user=user,
                               password=password, database=database,
                               charset="utf8mb4",
                               connect_timeout=10)
        return conn, "%s"
    if kind == "sqlite":
        import sqlite3
        if not database:
            raise ValueError("请填写 SQLite 数据库文件路径")
        conn = sqlite3.connect(database, timeout=10)
        return conn, "?"
    if kind == "postgres":
        try:
            import psycopg2  # noqa: F401
        except ImportError:
            raise RuntimeError("PostgreSQL 驱动未安装: 请先 pip install psycopg2-binary")
        import psycopg2
        conn = psycopg2.connect(host=host, port=port, user=user,
                                password=password, dbname=database,
                                connect_timeout=10)
        return conn, "%s"
    raise ValueError(f"不支持的数据库类型: {kind}")


def db_query(conn, sql: str) -> Tuple[List[str], List[List]]:
    """执行查询, 返回 (列名列表, 行列表); 只允许 SELECT/SHOW 开头"""
    s = sql.strip().rstrip(";").lstrip()
    head = s.split(None, 1)[0].lower() if s else ""
    if head not in ("select", "show", "with"):
        raise ValueError("只允许执行 SELECT / SHOW / WITH 查询")
    cur = conn.cursor()
    try:
        cur.execute(s)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchall()
    finally:
        try:
            cur.close()
        except Exception:
            pass
    return cols, rows


def extract_rels(columns: List[str], rows: List[List],
                 col_key: str) -> Tuple[List[str], int]:
    """
    从查询结果的若干列提取相对路径 (兼容 1/2/3 列甚至更多)。
    col_key: 列名或从 1 开始的列序号, 支持逗号分隔多列; 为空则取全部列。
    返回 (跨列去重并规范化后的 rel 列表, 非空但非法的单元格数)
    """
    if col_key.strip():
        idxs: List[int] = []
        lowers = [c.lower() for c in columns]
        for token in re.split(r"[,，;\s]+", col_key.strip()):
            if not token:
                continue
            if token.isdigit():
                i = int(token) - 1
                if i < 0 or i >= len(columns):
                    raise ValueError(
                        f"列序号超出范围: {token} (共 {len(columns)} 列)")
                idxs.append(i)
            else:
                try:
                    idxs.append(lowers.index(token.lower()))
                except ValueError:
                    raise ValueError(
                        f"找不到列 '{token}', 结果列: "
                        f"{', '.join(columns) or '(无)'}")
        if not idxs:
            raise ValueError("请填写有效的路径列")
    else:
        idxs = list(range(len(columns)))
    if not idxs:
        raise ValueError("查询结果没有可用列")

    seen = set()
    rels: List[str] = []
    bad = 0
    for r in rows:
        for i in idxs:
            val = r[i] if i < len(r) else None
            if val is None:
                continue
            if isinstance(val, str) and not val.strip():
                continue   # 空字符串直接跳过 (多列查询常见空值)
            rel = norm_rel(val)
            if rel is None:
                bad += 1
                continue
            if rel not in seen:
                seen.add(rel)
                rels.append(rel)
    return rels, bad


# ===========================================================================
# TAB ④: SSH 目录下载
# ===========================================================================


class SshDownloadTab(ttk.Frame):
    """④ SSH 远程目录 -> 本地, 按相对路径递归下载"""

    def __init__(self, master, log_dir: str = "logs/ssh-download"):
        super().__init__(master)
        self.log_dir = log_dir
        os.makedirs(log_dir, exist_ok=True)
        self.q: queue.Queue = queue.Queue()
        self.thread: Optional[TabWorker] = None
        self.stop = _StopFlag()
        # 显式连接: 连接成功后持有 client, 下载直接复用
        self.ssh_client: Optional[paramiko.SSHClient] = None
        self._conn_key: Optional[Tuple] = None
        self._busy = False
        self._build()
        self.after(120, self._drain)

    # ---------- UI ----------
    def _build(self):
        pad = {"padx": 6, "pady": 4}

        frm_conn = ttk.LabelFrame(self, text="① SSH 连接")
        frm_conn.pack(fill="x", **pad)
        r1 = ttk.Frame(frm_conn)
        r1.pack(fill="x", padx=6, pady=2)
        ttk.Label(r1, text="主机:").pack(side="left")
        self.var_host = tk.StringVar()
        ttk.Entry(r1, textvariable=self.var_host, width=22).pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="端口:").pack(side="left")
        self.var_port = tk.StringVar(value="22")
        ttk.Entry(r1, textvariable=self.var_port, width=6).pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="用户:").pack(side="left")
        self.var_user = tk.StringVar(value="root")
        ttk.Entry(r1, textvariable=self.var_user, width=12).pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="密码:").pack(side="left")
        self.var_pass = tk.StringVar()
        ttk.Entry(r1, textvariable=self.var_pass, width=16,
                  show="*").pack(side="left", padx=(2, 10))
        self.btn_connect = ttk.Button(r1, text="连接", width=7,
                                      command=self._connect)
        self.btn_connect.pack(side="left", padx=(0, 4))
        self.btn_disconnect = ttk.Button(r1, text="断开", width=7,
                                         command=self._disconnect,
                                         state="disabled")
        self.btn_disconnect.pack(side="left", padx=(0, 8))
        self.var_conn = tk.StringVar(value="未连接")
        tk.Label(r1, textvariable=self.var_conn, fg="#b00",
                 width=26, anchor="w").pack(side="left")

        frm_dir = ttk.LabelFrame(self, text="② 目录与并发")
        frm_dir.pack(fill="x", **pad)
        r2 = ttk.Frame(frm_dir)
        r2.pack(fill="x", padx=6, pady=2)
        ttk.Label(r2, text="远程目录:").pack(side="left")
        self.var_remote = tk.StringVar()
        ttk.Entry(r2, textvariable=self.var_remote).pack(
            side="left", fill="x", expand=True, padx=(2, 10))
        ttk.Label(r2, text="并发(普通):").pack(side="left")
        self.var_jobs = tk.StringVar(value="4")
        ttk.Entry(r2, textvariable=self.var_jobs, width=5).pack(side="left", padx=(2, 0))
        r3 = ttk.Frame(frm_dir)
        r3.pack(fill="x", padx=6, pady=2)
        ttk.Label(r3, text="本地目录:").pack(side="left")
        self.var_local = tk.StringVar()
        ttk.Entry(r3, textvariable=self.var_local).pack(
            side="left", fill="x", expand=True, padx=(2, 6))
        ttk.Button(r3, text="浏览...", width=8,
                   command=self._pick_local).pack(side="left")
        self.var_fast = tk.BooleanVar(value=True)
        ttk.Checkbutton(r3, text="高速模式(tar 流式)",
                        variable=self.var_fast).pack(side="left", padx=(10, 0))

        frm_btn = ttk.LabelFrame(self, text="③ 下载 (需先连接)")
        frm_btn.pack(fill="x", **pad)
        r4 = ttk.Frame(frm_btn)
        r4.pack(fill="x", padx=6, pady=4)
        self.btn_start = ttk.Button(r4, text="▶ 开始下载", command=self._start,
                                    state="disabled")
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(r4, text="■ 停止", command=self._stop,
                                   state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        self.btn_reset = ttk.Button(r4, text="清零重来",
                                    command=self._reset_and_start)
        self.btn_reset.pack(side="left", padx=(0, 6))
        self.var_status = tk.StringVar(value="就绪")
        tk.Label(r4, textvariable=self.var_status,
                 fg="#666").pack(side="left", padx=10)
        self.var_resume = tk.StringVar(value="断点记录: -")
        tk.Label(r4, textvariable=self.var_resume,
                 fg="#1f77b4").pack(side="left", padx=6)
        self.pb = ttk.Progressbar(r4, mode="determinate", length=200)
        self.pb.pack(side="right")

        frm_log = ttk.LabelFrame(self, text="日志")
        frm_log.pack(fill="both", expand=True, **pad)
        self.txt = tk.Text(frm_log, height=12, wrap="none",
                           font=("Consolas", 9))
        vsb = ttk.Scrollbar(frm_log, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=vsb.set)
        self.txt.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        vsb.pack(side="right", fill="y", pady=4)

    def _pick_local(self):
        d = filedialog.askdirectory(title="选择本地下载目录")
        if d:
            self.var_local.set(d)

    # ---------- 连接管理 ----------
    def _conn_params(self) -> Tuple[str, int, str, str]:
        host = self.var_host.get().strip()
        if not host:
            raise ValueError("请填写主机地址")
        try:
            port = int(self.var_port.get().strip() or 22)
        except ValueError:
            raise ValueError("端口必须是数字")
        user = self.var_user.get().strip() or "root"
        return host, port, user, self.var_pass.get()

    def _set_conn_state(self, connected: bool, text: str):
        self.var_conn.set(text)
        self.btn_connect.configure(state="disabled" if connected else "normal")
        self.btn_disconnect.configure(state="normal" if connected else "disabled")
        self.btn_start.configure(
            state="normal" if connected and not self._busy else "disabled")

    def _connect(self):
        if self.ssh_client is not None:
            return
        try:
            host, port, user, pwd = self._conn_params()
        except Exception as e:
            messagebox.showerror("错误", str(e))
            return
        self.btn_connect.configure(state="disabled")
        self.var_conn.set("连接中...")
        self._log(f"连接 {user}@{host}:{port} ...")
        key = (host, port, user, pwd)

        def job():
            return build_ssh(host, port, user, pwd or None)

        def run():
            try:
                client = job()
                self.q.put(("ssh-conn", "connected", client, key))
            except Exception as e:  # noqa: BLE001
                self.q.put(("ssh-conn", "conn_error",
                            f"{type(e).__name__}: {e}"))

        threading.Thread(target=run, daemon=True).start()

    def _disconnect(self):
        close_quietly(self.ssh_client)
        self.ssh_client = None
        self._conn_key = None
        self._set_conn_state(False, "未连接")
        self._log("已断开 SSH 连接")

    def _ensure_connected(self) -> Optional[paramiko.SSHClient]:
        """下载前校验: 必须先连接, 且参数与连接时一致"""
        if self.ssh_client is None:
            messagebox.showwarning("提示", "请先点击『连接』建立 SSH 连接")
            return None
        try:
            key = self._conn_params()
        except Exception as e:
            messagebox.showerror("错误", str(e))
            return None
        if self._conn_key and key != self._conn_key:
            messagebox.showwarning(
                "提示", "连接参数已修改, 请先『断开』再重新『连接』")
            return None
        return self.ssh_client

    def _log(self, msg: str):
        self.txt.insert("end", f"{time.strftime('%H:%M:%S')}  {msg}\n")
        self.txt.see("end")

    def _drain(self):
        try:
            while True:
                item = self.q.get_nowait()
                label, kind = item[0], item[1]
                if kind == "log":
                    self._log(item[2])
                elif kind == "progress":
                    cur, total, note = item[2], item[3], item[4]
                    self.pb["maximum"] = max(1, total)
                    self.pb["value"] = cur
                    self.var_status.set(f"{cur}/{total}")
                    if note.startswith("[失败]"):
                        self._log(note)
                elif kind == "walk":
                    scanned, downloaded, skipped, failed = (
                        item[2], item[3], item[4], item[5])
                    self.var_status.set(
                        f"扫描 {scanned} / 下载 {downloaded} / "
                        f"跳过 {skipped} / 失败 {failed}")
                    self.var_resume.set(f"已跳过: {skipped}")
                    self.pb["maximum"] = max(1, scanned)
                    self.pb["value"] = downloaded + skipped + failed
                elif kind == "done":
                    ok_count, fail = item[2]
                    self._log(f"完成: 成功 {ok_count}, 失败 {len(fail)}")
                    for e in fail[:30]:
                        self._log(f"  FAIL: {e}")
                    self._set_busy(False)
                    if fail:
                        messagebox.showwarning(
                            "下载完成(部分失败)",
                            f"成功 {ok_count}, 失败 {len(fail)}\n"
                            f"可稍后再次『开始下载』从断点继续")
                    else:
                        messagebox.showinfo("下载完成", f"成功 {ok_count} 个文件")
                elif kind == "connected":
                    client, key = item[2], item[3]
                    self.ssh_client = client
                    self._conn_key = key
                    self._set_conn_state(True, f"已连接 {key[2]}@{key[0]}:{key[1]}")
                    self._log(f"已连接 {key[2]}@{key[0]}:{key[1]}")
                    self.btn_connect.configure(state="disabled")
                elif kind == "conn_error":
                    self.ssh_client = None
                    self._conn_key = None
                    self.var_conn.set("连接失败")
                    self.btn_connect.configure(state="normal")
                    self.btn_disconnect.configure(state="disabled")
                    self._log(f"✗ 连接失败: {item[2]}")
                    messagebox.showerror("连接失败", item[2])
                elif kind == "error":
                    self._log(f"✗ {item[2]}")
                    self._set_busy(False)
                    messagebox.showerror("失败", item[2])
        except queue.Empty:
            pass
        self.after(120, self._drain)

    def _set_busy(self, busy: bool):
        self._busy = busy
        self.btn_start.configure(
            state="normal" if (not busy and self.ssh_client is not None)
            else "disabled")
        self.btn_stop.configure(state="normal" if busy else "disabled")
        if not busy:
            self.var_status.set("就绪" if self.pb["value"] == 0 else "已停止/完成")

    # ---------- 动作 ----------
    def _validate(self):
        remote = self.var_remote.get().strip()
        local = self.var_local.get().strip()
        if not remote:
            raise ValueError("请填写远程目录")
        if not local:
            raise ValueError("请填写本地下载目录")
        try:
            jobs = max(1, min(16, int(self.var_jobs.get().strip() or 4)))
        except ValueError:
            raise ValueError("并发必须是数字")
        return remote, local, jobs

    def _start(self, force: bool = False):
        if self.thread and self.thread.is_alive():
            return
        ssh = self._ensure_connected()
        if ssh is None:
            return
        try:
            remote, local, jobs = self._validate()
        except Exception as e:
            messagebox.showerror("错误", str(e))
            return
        self.stop.clear()
        self._set_busy(True)
        fast = bool(self.var_fast.get())
        mode = "高速流式(tar)" if fast else f"SFTP 并发 {jobs}"
        self._log(f"{'清零重来' if force else '开始'}{mode}下载 "
                  f"{remote} -> {local}")

        def job():
            os.makedirs(local, exist_ok=True)
            last_log = [0.0]

            def walk_cb(scanned, downloaded, skipped, failed, cur):
                # 进度: 状态栏实时刷新, 日志每 5 秒记一次
                self.q.put(("ssh-dl", "walk", scanned, downloaded,
                            skipped, failed, cur))
                now = time.time()
                if now - last_log[0] >= 5.0:
                    last_log[0] = now
                    self.q.put(("ssh-dl", "log",
                                f"进度: 已接收 {scanned}, 下载 {downloaded}, "
                                f"跳过 {skipped}, 失败 {failed}"))

            kwargs = dict(
                progress_cb=lambda c, t, n: self.q.put(
                    ("ssh-dl", "progress", c, t, n)),
                log_cb=lambda m: self.q.put(("ssh-dl", "log", m)),
                stop=self.stop, force=force, walk_cb=walk_cb)
            if fast:
                return sftp_download_tree_tar(ssh, remote, local, **kwargs)
            return sftp_download_tree(ssh, remote, local, jobs=jobs, **kwargs)

        self.thread = TabWorker(job, self.q, "ssh-dl")
        self.thread.start()

    def _reset_and_start(self):
        """忽略本地已存在文件, 全部重新下载"""
        if self.thread and self.thread.is_alive():
            messagebox.showinfo("提示", "正在下载, 请先停止")
            return
        if self.ssh_client is None:
            messagebox.showwarning("提示", "请先点击『连接』建立 SSH 连接")
            return
        try:
            remote, local, _jobs = self._validate()
        except Exception as e:
            messagebox.showerror("错误", str(e))
            return
        if not messagebox.askyesno(
                "确认重下", f"忽略本地已存在文件, 全部重新下载?\n"
                            f"远程: {remote}\n本地: {local}"):
            return
        self._log("已请求全部重新下载")
        self._start(force=True)

    def _stop(self):
        self.stop.set()
        self._log("已请求停止, 等待当前操作结束...")


# ===========================================================================
# TAB ⑤: 数据库路径下载
# ===========================================================================


class DbDownloadTab(ttk.Frame):
    """⑤ 数据库 SQL -> 相对路径列表 -> 拼前缀下载到本地"""

    def __init__(self, master, log_dir: str = "logs/db-download"):
        super().__init__(master)
        self.log_dir = log_dir
        os.makedirs(log_dir, exist_ok=True)
        self.q: queue.Queue = queue.Queue()
        self.thread: Optional[TabWorker] = None
        self.stop = _StopFlag()
        # SSH 模式的显式连接 (HTTP 模式不使用)
        self.ssh_client: Optional[paramiko.SSHClient] = None
        self._conn_key: Optional[Tuple] = None
        # 断点续下载记录
        self.store = ResumeStore(os.path.join(log_dir, "resume.db"))
        self._last_job_key = ""
        self._build()
        self.after(120, self._drain)

    # ---------- UI ----------
    def _build(self):
        pad = {"padx": 6, "pady": 4}

        # 数据库连接
        frm_db = ttk.LabelFrame(self, text="① 数据库连接")
        frm_db.pack(fill="x", **pad)
        r1 = ttk.Frame(frm_db)
        r1.pack(fill="x", padx=6, pady=2)
        ttk.Label(r1, text="类型:").pack(side="left")
        self.var_dbkind = tk.StringVar(value="mysql")
        cb = ttk.Combobox(r1, textvariable=self.var_dbkind, width=10,
                          state="readonly",
                          values=["mysql", "sqlite", "postgres"])
        cb.pack(side="left", padx=(2, 10))
        cb.bind("<<ComboboxSelected>>", lambda _e: self._on_kind_changed())
        ttk.Label(r1, text="主机:").pack(side="left")
        self.var_host = tk.StringVar(value="127.0.0.1")
        self.ent_host = ttk.Entry(r1, textvariable=self.var_host, width=18)
        self.ent_host.pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="端口:").pack(side="left")
        self.var_port = tk.StringVar(value="3306")
        self.ent_port = ttk.Entry(r1, textvariable=self.var_port, width=6)
        self.ent_port.pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="用户:").pack(side="left")
        self.var_user = tk.StringVar(value="root")
        self.ent_user = ttk.Entry(r1, textvariable=self.var_user, width=10)
        self.ent_user.pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="密码:").pack(side="left")
        self.var_pass = tk.StringVar()
        self.ent_pass = ttk.Entry(r1, textvariable=self.var_pass, width=12,
                                  show="*")
        self.ent_pass.pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="库/文件:").pack(side="left")
        self.var_dbname = tk.StringVar()
        ttk.Entry(r1, textvariable=self.var_dbname, width=16).pack(
            side="left", fill="x", expand=True, padx=(2, 6))
        ttk.Button(r1, text="浏览...", width=7,
                   command=self._pick_dbfile).pack(side="left")

        # SQL
        frm_sql = ttk.LabelFrame(
            self, text="② SQL 查询 (结果可含 1/2/3 列路径, 如 "
                       "SELECT IMG1, IMG2, IMG3 FROM ...)")
        frm_sql.pack(fill="x", **pad)
        self.txt_sql = tk.Text(frm_sql, height=5, wrap="none",
                               font=("Consolas", 10))
        self.txt_sql.pack(fill="x", padx=6, pady=(4, 2))
        self.txt_sql.insert(
            "1.0", "SELECT SERVICE_IMG1, SERVICE_IMG2, SERVICE_IMG3 "
                   "FROM test_icare_jc.wm_order")
        r2 = ttk.Frame(frm_sql)
        r2.pack(fill="x", padx=6, pady=(0, 4))
        ttk.Label(r2, text="路径列 (空=全部列; 可填 IMG1,IMG2 或 1,2,3):").pack(side="left")
        self.var_col = tk.StringVar()
        ttk.Entry(r2, textvariable=self.var_col, width=26).pack(
            side="left", padx=(2, 10))
        ttk.Label(r2, text="空值自动跳过; 多列自动去重",
                  foreground="#888").pack(side="left")

        # 下载方式
        frm_dl = ttk.LabelFrame(self, text="③ 下载方式")
        frm_dl.pack(fill="x", **pad)
        r3 = ttk.Frame(frm_dl)
        r3.pack(fill="x", padx=6, pady=2)
        self.var_mode = tk.StringVar(value="http")
        tk.Radiobutton(r3, text="HTTP(S) 前缀", variable=self.var_mode,
                       value="http",
                       command=self._on_mode_changed).pack(side="left")
        tk.Radiobutton(r3, text="SSH 远程", variable=self.var_mode,
                       value="ssh",
                       command=self._on_mode_changed).pack(side="left", padx=(8, 10))
        self.lbl_prefix = ttk.Label(r3, text="HTTP(S) 前缀:")
        self.lbl_prefix.pack(side="left")
        self.var_prefix = tk.StringVar()
        ttk.Entry(r3, textvariable=self.var_prefix).pack(
            side="left", fill="x", expand=True, padx=(2, 6))

        # SSH 参数 (仅 ssh 模式启用)
        self.frm_ssh = ttk.LabelFrame(
            frm_dl, text="SSH 远程服务器 (SSH 模式必填, 先连接再下载)")
        r4 = ttk.Frame(self.frm_ssh)
        r4.pack(fill="x", padx=6, pady=2)
        ttk.Label(r4, text="主机:").pack(side="left")
        self.var_ssh_host = tk.StringVar()
        self.ent_ssh_host = ttk.Entry(r4, textvariable=self.var_ssh_host, width=18)
        self.ent_ssh_host.pack(side="left", padx=(2, 10))
        ttk.Label(r4, text="端口:").pack(side="left")
        self.var_ssh_port = tk.StringVar(value="22")
        self.ent_ssh_port = ttk.Entry(r4, textvariable=self.var_ssh_port, width=6)
        self.ent_ssh_port.pack(side="left", padx=(2, 10))
        ttk.Label(r4, text="用户:").pack(side="left")
        self.var_ssh_user = tk.StringVar(value="root")
        self.ent_ssh_user = ttk.Entry(r4, textvariable=self.var_ssh_user, width=10)
        self.ent_ssh_user.pack(side="left", padx=(2, 10))
        ttk.Label(r4, text="密码:").pack(side="left")
        self.var_ssh_pass = tk.StringVar()
        self.ent_ssh_pass = ttk.Entry(r4, textvariable=self.var_ssh_pass, width=14,
                                      show="*")
        self.ent_ssh_pass.pack(side="left", padx=(2, 8))
        self.btn_ssh_connect = ttk.Button(r4, text="连接", width=7,
                                          command=self._ssh_connect)
        self.btn_ssh_connect.pack(side="left", padx=(0, 4))
        self.btn_ssh_disconnect = ttk.Button(r4, text="断开", width=7,
                                             command=self._ssh_disconnect,
                                             state="disabled")
        self.btn_ssh_disconnect.pack(side="left", padx=(0, 8))
        self.var_ssh_conn = tk.StringVar(value="未连接")
        tk.Label(r4, textvariable=self.var_ssh_conn, fg="#b00",
                 width=24, anchor="w").pack(side="left")

        r5 = ttk.Frame(frm_dl)
        r5.pack(fill="x", padx=6, pady=2)
        ttk.Label(r5, text="本地下载目录:").pack(side="left")
        self.var_local = tk.StringVar()
        ttk.Entry(r5, textvariable=self.var_local).pack(
            side="left", fill="x", expand=True, padx=(2, 6))
        ttk.Button(r5, text="浏览...", width=8,
                   command=self._pick_local).pack(side="left")
        ttk.Label(r5, text="并发:").pack(side="left", padx=(10, 0))
        self.var_jobs = tk.StringVar(value="4")
        ttk.Entry(r5, textvariable=self.var_jobs, width=5).pack(side="left", padx=(2, 0))

        # 按钮 + 进度
        frm_btn = ttk.LabelFrame(self, text="④ 执行")
        frm_btn.pack(fill="x", **pad)
        r6 = ttk.Frame(frm_btn)
        r6.pack(fill="x", padx=6, pady=4)
        self.btn_start = ttk.Button(r6, text="▶ 查询并下载", command=self._start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(r6, text="■ 停止", command=self._stop,
                                   state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        self.btn_reset = ttk.Button(r6, text="清零重来",
                                    command=self._reset_and_start)
        self.btn_reset.pack(side="left", padx=(0, 6))
        self.var_status = tk.StringVar(value="就绪")
        tk.Label(r6, textvariable=self.var_status,
                 fg="#666").pack(side="left", padx=10)
        self.var_resume = tk.StringVar(value="断点记录: -")
        tk.Label(r6, textvariable=self.var_resume,
                 fg="#1f77b4").pack(side="left", padx=6)
        self.pb = ttk.Progressbar(r6, mode="determinate", length=200)
        self.pb.pack(side="right")

        frm_log = ttk.LabelFrame(self, text="日志")
        frm_log.pack(fill="both", expand=True, **pad)
        self.txt = tk.Text(frm_log, height=10, wrap="none",
                           font=("Consolas", 9))
        vsb = ttk.Scrollbar(frm_log, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=vsb.set)
        self.txt.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        vsb.pack(side="right", fill="y", pady=4)

        self._on_mode_changed()
        self._on_kind_changed()

    # ---------- UI 状态切换 ----------
    def _on_mode_changed(self):
        ssh_on = self.var_mode.get() == "ssh"
        if ssh_on:
            self.frm_ssh.pack(fill="x", padx=6, pady=2, after=self.lbl_prefix.master)
            self.lbl_prefix.configure(text="远程根目录:")
            if not self.var_prefix.get().strip():
                self.var_prefix.set("/data/upload")
        else:
            self.frm_ssh.pack_forget()
            self.lbl_prefix.configure(text="HTTP(S) 前缀:")
            if self.var_prefix.get().strip() == "/data/upload":
                self.var_prefix.set("")
        self._update_start_btn()

    def _update_start_btn(self):
        need_ssh = self.var_mode.get() == "ssh"
        ok = (not need_ssh) or (self.ssh_client is not None)
        self.btn_start.configure(state="normal" if ok else "disabled")

    def _on_kind_changed(self):
        sqlite_on = self.var_dbkind.get() == "sqlite"
        for w in (self.ent_host, self.ent_port, self.ent_user, self.ent_pass):
            w.configure(state="disabled" if sqlite_on else "normal")
        if sqlite_on:
            self.var_port.set("0")
        elif self.var_dbkind.get() == "mysql":
            self.var_port.set("3306")
        elif self.var_dbkind.get() == "postgres":
            self.var_port.set("5432")

    def _pick_dbfile(self):
        f = filedialog.askopenfilename(title="选择 SQLite 数据库文件",
                                       filetypes=[("SQLite", "*.db *.sqlite *.sqlite3"),
                                                  ("所有文件", "*.*")])
        if f:
            self.var_dbkind.set("sqlite")
            self.var_dbname.set(f)
            self._on_kind_changed()

    def _pick_local(self):
        d = filedialog.askdirectory(title="选择本地下载目录")
        if d:
            self.var_local.set(d)

    # ---------- SSH 显式连接 ----------
    def _ssh_params(self) -> Tuple[str, int, str, str]:
        host = self.var_ssh_host.get().strip()
        if not host:
            raise ValueError("SSH 模式请填写 SSH 主机")
        try:
            port = int(self.var_ssh_port.get().strip() or 22)
        except ValueError:
            raise ValueError("SSH 端口必须是数字")
        user = self.var_ssh_user.get().strip() or "root"
        return host, port, user, self.var_ssh_pass.get()

    def _ssh_connect(self):
        if self.ssh_client is not None:
            return
        try:
            host, port, user, pwd = self._ssh_params()
        except Exception as e:
            messagebox.showerror("错误", str(e))
            return
        self.btn_ssh_connect.configure(state="disabled")
        self.var_ssh_conn.set("连接中...")
        self._log(f"连接 SSH {user}@{host}:{port} ...")
        key = (host, port, user, pwd)

        def run():
            try:
                client = build_ssh(host, port, user, pwd or None)
                self.q.put(("db-conn", "connected", client, key))
            except Exception as e:  # noqa: BLE001
                self.q.put(("db-conn", "conn_error",
                            f"{type(e).__name__}: {e}"))

        threading.Thread(target=run, daemon=True).start()

    def _ssh_disconnect(self):
        close_quietly(self.ssh_client)
        self.ssh_client = None
        self._conn_key = None
        self.var_ssh_conn.set("未连接")
        self.btn_ssh_connect.configure(state="normal")
        self.btn_ssh_disconnect.configure(state="disabled")
        self._log("已断开 SSH 连接")
        self._update_start_btn()

    def _ensure_ssh(self) -> Optional[paramiko.SSHClient]:
        if self.var_mode.get() != "ssh":
            return None
        if self.ssh_client is None:
            messagebox.showwarning("提示", "SSH 模式请先点击『连接』建立 SSH 连接")
            return None
        try:
            key = self._ssh_params()
        except Exception as e:
            messagebox.showerror("错误", str(e))
            return None
        if self._conn_key and key != self._conn_key:
            messagebox.showwarning(
                "提示", "SSH 连接参数已修改, 请先『断开』再重新『连接』")
            return None
        return self.ssh_client

    def _log(self, msg: str):
        self.txt.insert("end", f"{time.strftime('%H:%M:%S')}  {msg}\n")
        self.txt.see("end")

    def _drain(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[1]
                if kind == "log":
                    self._log(item[2])
                elif kind == "progress":
                    cur, total, note = item[2], item[3], item[4]
                    self.pb["maximum"] = max(1, total)
                    self.pb["value"] = cur
                    self.var_status.set(f"{cur}/{total}")
                    if note.startswith("[失败]"):
                        self._log(note)
                elif kind == "done":
                    info = item[2]
                    self._log(f"完成: 查得 {info['found']} 条路径, "
                              f"下载成功 {len(info['ok'])}, 失败 {len(info['fail'])}")
                    for e in info["fail"][:30]:
                        self._log(f"  FAIL: {e}")
                    self._set_busy(False)
                    if self._last_job_key:
                        self._refresh_resume_label(self._last_job_key)
                    if info["fail"]:
                        messagebox.showwarning(
                            "完成(部分失败)",
                            f"查得 {info['found']} 条, 成功 {len(info['ok'])}, "
                            f"失败 {len(info['fail'])}\n"
                            f"可稍后再次『查询并下载』从断点继续")
                    else:
                        messagebox.showinfo(
                            "完成", f"查得 {info['found']} 条, 成功下载 "
                            f"{len(info['ok'])} 个文件")
                elif kind == "connected":
                    client, key = item[2], item[3]
                    self.ssh_client = client
                    self._conn_key = key
                    self.var_ssh_conn.set(f"已连接 {key[2]}@{key[0]}:{key[1]}")
                    self.btn_ssh_connect.configure(state="disabled")
                    self.btn_ssh_disconnect.configure(state="normal")
                    self._log(f"已连接 SSH {key[2]}@{key[0]}:{key[1]}")
                    self._update_start_btn()
                elif kind == "conn_error":
                    self.ssh_client = None
                    self._conn_key = None
                    self.var_ssh_conn.set("连接失败")
                    self.btn_ssh_connect.configure(state="normal")
                    self.btn_ssh_disconnect.configure(state="disabled")
                    self._log(f"✗ SSH 连接失败: {item[2]}")
                    messagebox.showerror("SSH 连接失败", item[2])
                elif kind == "error":
                    self._log(f"✗ {item[2]}")
                    self._set_busy(False)
                    messagebox.showerror("失败", item[2])
        except queue.Empty:
            pass
        self.after(120, self._drain)

    def _set_busy(self, busy: bool):
        self.btn_stop.configure(state="normal" if busy else "disabled")
        if busy:
            self.btn_start.configure(state="disabled")
        else:
            self.var_status.set("就绪")
            self._update_start_btn()

    # ---------- 动作 ----------
    def _collect_params(self) -> Dict:
        kind = self.var_dbkind.get().strip()
        host = self.var_host.get().strip()
        user = self.var_user.get().strip()
        dbname = self.var_dbname.get().strip()
        sql = self.txt_sql.get("1.0", "end").strip()
        col_key = self.var_col.get()
        mode = self.var_mode.get()
        prefix = self.var_prefix.get().strip()
        local = self.var_local.get().strip()
        try:
            jobs = max(1, min(16, int(self.var_jobs.get().strip() or 4)))
            port = int(self.var_port.get().strip() or 0)
        except ValueError:
            raise ValueError("端口/并发必须是数字")
        if kind != "sqlite" and not host:
            raise ValueError("请填写数据库主机")
        if not dbname:
            raise ValueError("请填写数据库名 (SQLite 则为数据库文件路径)")
        if not sql:
            raise ValueError("请输入 SQL 查询")
        if not prefix:
            raise ValueError(
                "请填写前缀 (HTTP 如 http://ip:port/static) 或远程根目录 (SSH)")
        if not local:
            raise ValueError("请填写本地下载目录")
        return {"kind": kind, "host": host, "port": port, "user": user,
                "dbname": dbname, "sql": sql, "col_key": col_key,
                "mode": mode, "prefix": prefix, "local": local, "jobs": jobs}

    def _job_key(self, p: Dict) -> str:
        raw = "|".join([
            "db", p["kind"], p["host"], str(p["port"]), p["user"], p["dbname"],
            hashlib.sha1(p["sql"].encode("utf-8")).hexdigest(),
            p["col_key"], p["mode"], p["prefix"].rstrip("/"),
            self.var_ssh_host.get().strip(),
            self.var_ssh_port.get().strip(),
            self.var_ssh_user.get().strip(),
            os.path.abspath(p["local"]),
        ])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _refresh_resume_label(self, job_key: str):
        try:
            t, d, f = self.store.summary(job_key)
        except Exception:
            return
        self.var_resume.set(
            f"断点记录: 完成 {d}/{t}, 失败 {f}" if t else "断点记录: -")

    def _start(self, force: bool = False):
        if self.thread and self.thread.is_alive():
            return
        try:
            p = self._collect_params()
            job_key = self._job_key(p)
        except Exception as e:
            messagebox.showerror("错误", str(e))
            return
        ssh = self._ensure_ssh()
        if p["mode"] == "ssh" and ssh is None:
            return

        kind, host, user, dbname = p["kind"], p["host"], p["user"], p["dbname"]
        port, sql, col_key = p["port"], p["sql"], p["col_key"]
        mode, prefix, local, jobs = p["mode"], p["prefix"], p["local"], p["jobs"]

        self.stop.clear()
        self._set_busy(True)
        self._last_job_key = job_key
        self._refresh_resume_label(job_key)
        self._log(f"{'清零重来' if force else '开始'} 连接数据库 "
                  f"{kind}://{host or dbname} ...")
        title = f"{kind}:{dbname} [{mode}] {prefix} -> {local}"

        def job():
            conn = None
            try:
                conn, _ph = db_connect(
                    kind, host, port, user,
                    self.var_pass.get() or "", dbname)
                cols, rows = db_query(conn, sql)
                rels, bad = extract_rels(cols, rows, col_key)
                self.q.put(("db-dl", "log",
                            f"查询返回 {len(rows)} 行, 提取到 {len(rels)} 条有效"
                            f"相对路径 (非空但非法 {bad} 个)"))
                if not rels:
                    return {"found": len(rels), "ok": [], "fail": []}
                os.makedirs(local, exist_ok=True)

                prog = lambda c, t, n: self.q.put(
                    ("db-dl", "progress", c, t, n))
                logc = lambda m: self.q.put(("db-dl", "log", m))

                if mode == "ssh":
                    # 复用已建立的连接 (不自动关闭, 供下次继续使用)
                    ok, fail = sftp_download_rels(
                        ssh, prefix, rels, local, jobs=jobs,
                        progress_cb=prog, stop=self.stop,
                        store=self.store, job_key=job_key, title=title,
                        force=force, log_cb=logc)
                else:
                    ok, fail = http_download_rels(
                        prefix, rels, local, jobs=jobs,
                        progress_cb=prog, stop=self.stop,
                        store=self.store, job_key=job_key, title=title,
                        force=force, log_cb=logc)
                return {"found": len(rels), "ok": ok, "fail": fail}
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        self.thread = TabWorker(job, self.q, "db-dl")
        self.thread.start()

    def _reset_and_start(self):
        """清零当前任务断点记录后重头下载"""
        if self.thread and self.thread.is_alive():
            messagebox.showinfo("提示", "正在下载, 请先停止")
            return
        try:
            p = self._collect_params()
            job_key = self._job_key(p)
        except Exception as e:
            messagebox.showerror("错误", str(e))
            return
        if not messagebox.askyesno(
                "确认清零", "清空该任务的断点记录, 从头重新下载?\n"
                            f"本地: {p['local']}"):
            return
        self.store.reset(job_key)
        self._refresh_resume_label(job_key)
        self._log("已清零断点记录")
        self._start(force=True)

    def _stop(self):
        self.stop.set()
        self._log("已请求停止...")
