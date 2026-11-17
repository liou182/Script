#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Windows 本地 <-> Linux 远程  文件对比工具

功能:
  1. 支持多组「本地目录 <-> 远程目录」对比
  2. 结果分类:
     - MATCHED : 路径/文件名一致，且 MD5 一致
     - SIMILAR : 路径/文件名一致，MD5 不同，但二次比对(图片相似度/文本相似度)判定相似
     - DIFFERS : 路径/文件名一致，MD5 与二次比对都不一致
     - LOCAL_ONLY / REMOTE_ONLY : 仅一侧存在
  3. 导出 CSV 报告（含全部路径、MD5、二次比对分值与结论）
  4. 远程清理（删除 / 剪切到归档目录），仅作用于 MATCHED
  5. 多目录对下的跨目录重复路径分析: 本地各目录之间、远程各目录之间
     是否存在相同的相对路径（便于发现重复/重叠的目录内容）

依赖: paramiko, Pillow
"""

import os
import io
import re
import sys
import csv
import time
import shlex
import heapq
import shutil
import difflib
import itertools
import tempfile
import posixpath
import hashlib
import argparse
import datetime
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Tuple, List, Optional

import paramiko


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff"}
MAX_SECONDARY_BYTES = 16 * 1024 * 1024   # 超过此大小不做二次比对
TEXT_COMPARE_CHARS = 30000               # 文本相似度最多比对的字符数
KEEP_LIMIT = 200000                      # 每类结果内存中最多保留的条数（防止超大目录内存溢出）


# ---------------------------------------------------------------------------
# 本地 (Windows)
# ---------------------------------------------------------------------------

def scan_local_dir(local_dir: str) -> Dict[str, str]:
    """递归扫描目录，返回 {相对正斜杠路径: 本地绝对路径}"""
    local_dir = os.path.abspath(local_dir)
    if not os.path.isdir(local_dir):
        raise FileNotFoundError(f"本地目录不存在: {local_dir}")

    result: Dict[str, str] = {}
    for root, _dirs, files in os.walk(local_dir):
        for fname in files:
            abs_path = os.path.join(root, fname)
            rel_path = os.path.relpath(abs_path, local_dir).replace(os.sep, "/")
            result[rel_path] = abs_path
    return result


def md5_local(file_path: str, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.md5()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 远程 (Linux)
# ---------------------------------------------------------------------------

def build_ssh_client(host: str, port: int, username: str,
                     password: str = None, key_file: str = None,
                     timeout: int = 10) -> paramiko.SSHClient:
    """支持密码 / 私钥 / 默认 key 三种认证"""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    kwargs = dict(hostname=host, port=port, username=username, timeout=timeout)
    if key_file:
        kwargs["key_filename"] = key_file
    elif password is not None:
        kwargs["password"] = password
    else:
        kwargs["look_for_keys"] = True
        kwargs["allow_agent"] = True

    client.connect(**kwargs)
    # 长任务保活，避免大目录扫描/计算 MD5 期间连接被回收
    try:
        client.get_transport().set_keepalive(30)
    except Exception:
        pass
    return client


def scan_remote_dir(client: paramiko.SSHClient, remote_dir: str,
                    timeout: int = 1800) -> List[str]:
    """通过 find 递归列出远程目录下所有文件的相对路径"""
    cmd = f'find "{remote_dir}" -type f -printf "%P\\n"'
    _stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", errors="replace")
    err = stderr.read().decode("utf-8", errors="replace")
    if err.strip() and "No such file" not in err:
        print(f"[WARN] find stderr: {err.strip()}", file=sys.stderr)

    return [line.strip() for line in out.splitlines() if line.strip()]


def _parse_md5sum_line(line: bytes, out: Dict[str, str]) -> None:
    """解析 md5sum 输出行: '<32位hash>  ./相对路径'"""
    text = line.decode("utf-8", errors="replace").rstrip("\r")
    if len(text) < 34:
        return
    digest = text[:32]
    if not re.fullmatch(r"[0-9a-f]{32}", digest):
        return
    sep = text[32:34]
    if sep not in ("  ", " *"):
        return
    rel = text[34:]
    if rel.startswith("./"):
        rel = rel[2:]
    if rel:
        out[rel] = digest


def _remote_write_file_list(client: paramiko.SSHClient,
                            rel_paths: List[str]) -> str:
    """把相对路径列表以 NUL 分隔写到远程临时文件，供 xargs -a 读取"""
    tmp_path = f"/tmp/.cmp_files_{os.getpid()}_{int(time.time())}.lst"
    sftp = client.open_sftp()
    try:
        with sftp.open(tmp_path, "wb") as f:
            buf = bytearray()
            for rel in rel_paths:
                buf.extend(rel.encode("utf-8", errors="surrogateescape"))
                buf.append(0)
                if len(buf) >= 4 * 1024 * 1024:
                    f.write(bytes(buf))
                    buf.clear()
            if buf:
                f.write(bytes(buf))
    finally:
        sftp.close()
    return tmp_path


def remote_md5_map(client: paramiko.SSHClient, remote_dir: str,
                   rel_paths: Optional[List[str]] = None,
                   jobs: int = 4,
                   timeout: int = 7200) -> Dict[str, str]:
    """
    批量并行计算远程 MD5（find/文件列表 + xargs -P + md5sum，流式解析）。

    rel_paths 不为 None 时只计算这些文件（两侧都存在的文件），
    可跳过远程独有文件，几十万文件也能显著缩短耗时。
    """
    jobs = max(1, int(jobs))
    tmp_list = None
    try:
        if rel_paths is None:
            cmd = (f'cd {shlex.quote(remote_dir)} && '
                   f'find . -type f -print0 | '
                   f'xargs -0 -r -n 512 -P {jobs} md5sum')
        else:
            if not rel_paths:
                return {}
            tmp_list = _remote_write_file_list(client, rel_paths)
            cmd = (f'cd {shlex.quote(remote_dir)} && '
                   f'xargs -0 -a {shlex.quote(tmp_list)} '
                   f'-r -n 512 -P {jobs} md5sum')

        _stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)

        result: Dict[str, str] = {}
        buf = b""
        while True:
            chunk = stdout.read(1024 * 1024)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                _parse_md5sum_line(line, result)
        if buf:
            _parse_md5sum_line(buf, result)

        err = stderr.read().decode("utf-8", errors="replace").strip()
        if not result and err:
            raise RuntimeError(f"md5sum 批量计算失败: {err[:300]}")
        return result

    finally:
        if tmp_list:
            try:
                client.exec_command(f'rm -f {shlex.quote(tmp_list)}')
            except Exception:
                pass


def md5_remote_sftp(client: paramiko.SSHClient, remote_file_path: str,
                    chunk_size: int = 65536) -> str:
    """通过 SFTP 流式读取计算 MD5"""
    sftp = client.open_sftp()
    try:
        h = hashlib.md5()
        with sftp.open(remote_file_path, "rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    finally:
        sftp.close()


def remote_read_bytes(client: paramiko.SSHClient, remote_path: str,
                      max_bytes: int = MAX_SECONDARY_BYTES,
                      retries: int = 1) -> bytes:
    """通过 SFTP 读取远程文件前 max_bytes 字节；读到空内容时重试一次"""
    last_err = None
    for _ in range(max(0, retries) + 1):
        sftp = client.open_sftp()
        try:
            with sftp.open(remote_path, "rb") as f:
                data = f.read(max_bytes)
        finally:
            sftp.close()
        if data:
            return data
        last_err = IOError("远程文件读取为空")
    raise last_err


def remote_path_exists(client: paramiko.SSHClient, remote_path: str) -> bool:
    cmd = f'test -e {shlex.quote(remote_path)} && echo YES || echo NO'
    _stdin, stdout, _ = client.exec_command(cmd)
    return stdout.read().decode().strip() == "YES"


def remote_is_dir(client: paramiko.SSHClient, remote_path: str) -> bool:
    cmd = f'test -d {shlex.quote(remote_path)} && echo DIR || echo NO'
    _stdin, stdout, _ = client.exec_command(cmd)
    return stdout.read().decode().strip() == "DIR"


# ---------------------------------------------------------------------------
# 二次比对: MD5 不同时，判断内容是否"实质相似"
# ---------------------------------------------------------------------------

def _dhash(image) -> int:
    """差值哈希: 8x8 = 64 bit"""
    from PIL import Image
    small = image.resize((9, 8), Image.LANCZOS).convert("L")
    px = list(small.getdata())
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            left = px[base + col]
            right = px[base + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def _image_similarity(local_bytes: bytes, remote_bytes: bytes) -> Dict:
    """图片差值哈希相似度；解析失败时抛出异常，由调用方记录原因"""
    from PIL import Image
    im1 = Image.open(io.BytesIO(local_bytes))
    im2 = Image.open(io.BytesIO(remote_bytes))
    h1, h2 = _dhash(im1), _dhash(im2)

    dist = bin(h1 ^ h2).count("1")
    score = (64 - dist) / 64 * 100.0
    return {
        "method": "image-dHash",
        "score": round(score, 1),
        "note": f"{im1.width}x{im1.height} vs {im2.width}x{im2.height}, "
                f"汉明距离 {dist}/64",
    }


def _text_similarity(local_bytes: bytes, remote_bytes: bytes) -> Optional[Dict]:
    try:
        t1 = local_bytes.decode("utf-8")
        t2 = remote_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None

    t1 = t1[:TEXT_COMPARE_CHARS]
    t2 = t2[:TEXT_COMPARE_CHARS]
    if not t1 and not t2:
        return {"method": "text", "score": 100.0, "note": "两边都是空文件"}

    ratio = difflib.SequenceMatcher(None, t1, t2, autojunk=False).ratio()
    return {
        "method": "text",
        "score": round(ratio * 100, 1),
        "note": f"对比 {len(t1)} / {len(t2)} 字符",
    }


def secondary_compare(client: paramiko.SSHClient,
                      local_abs: str, remote_abs: str,
                      threshold: float = 90.0) -> Dict:
    """
    MD5 不一致时的二次比对。
    图片 -> 差值哈希相似度；文本 -> difflib 相似度；其他 -> 无法比对。
    返回 {"method","score","similar","note"}
    """
    try:
        local_size = os.path.getsize(local_abs)
    except OSError as e:
        return {"method": "none", "score": 0.0, "similar": False,
                "note": f"本地文件读取失败: {e}"}

    if local_size > MAX_SECONDARY_BYTES:
        return {"method": "none", "score": 0.0, "similar": False,
                "note": f"文件过大({local_size // (1024 * 1024)}MB)，跳过二次比对"}

    try:
        local_bytes = open(local_abs, "rb").read(MAX_SECONDARY_BYTES)
        remote_bytes = remote_read_bytes(client, remote_abs)
    except Exception as e:
        return {"method": "none", "score": 0.0, "similar": False,
                "note": f"读取失败: {e}"}

    ext = os.path.splitext(local_abs)[1].lower()
    result = None
    image_error = ""
    if ext in IMAGE_EXTS:
        try:
            result = _image_similarity(local_bytes, remote_bytes)
        except Exception as e:
            image_error = f"图片相似度计算失败: {type(e).__name__}: {e}"
    if result is None:
        result = _text_similarity(local_bytes, remote_bytes)

    if result is None:
        return {"method": "none", "score": 0.0, "similar": False,
                "note": image_error or "二进制文件，无可用二次比对方式"}

    result["similar"] = result["score"] >= threshold
    return result


# ---------------------------------------------------------------------------
# 跨目录重复路径分析 (本地各目录之间 / 远程各目录之间)
# ---------------------------------------------------------------------------

def _write_paths_tmp(rel_paths, pair_index: int, tmpdir: str, scope: str) -> str:
    """
    把某个目录对扫描到的相对路径排序后写入临时文件，每行: "pair_index\\t相对路径"。

    排序后落盘，结束时多路归并即可找重复路径，避免同时把多个目录的
    路径集合全部驻留内存（百万级文件时内存占用更可控）。
    """
    tmp_path = os.path.join(tmpdir, f"{scope}_{pair_index}.lst")
    with open(tmp_path, "w", encoding="utf-8", errors="surrogateescape",
              newline="\n") as f:
        for rel in sorted(rel_paths):
            f.write(f"{pair_index}\t{rel}\n")
    return tmp_path


def _merge_cross_duplicates(tmp_files: List[str], pair_labels: List[str],
                            bases: List[str], join_fn,
                            keep_limit: int = KEEP_LIMIT) -> Dict:
    """
    归并多个已排序的路径文件，找出在不同目录对中重复出现的相对路径。

    返回:
      {
        "total": 重复路径总条数,
        "entries": [ {rel, pairs:[对下标..], labels:[标签..], paths:[完整路径..]} ],
        "keep_limit": int,
        "truncated": 明细是否因超过保留上限被截断,
      }
    """
    def _iter(path: str):
        with open(path, "r", encoding="utf-8",
                  errors="surrogateescape") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                idx_s, rel = line.split("\t", 1)
                yield (rel, int(idx_s))

    total = 0
    entries: List[Dict] = []
    truncated = False

    merged = heapq.merge(*[_iter(p) for p in tmp_files], key=lambda x: x[0])
    for rel, group in itertools.groupby(merged, key=lambda x: x[0]):
        idxs = sorted({i for _rel, i in group})
        if len(idxs) < 2:
            continue
        total += 1
        if len(entries) < keep_limit:
            entries.append({
                "rel": rel,
                "pairs": idxs,
                "labels": [pair_labels[i] if i < len(pair_labels) else str(i)
                           for i in idxs],
                "paths": [join_fn(bases[i], rel) for i in idxs],
            })
        else:
            truncated = True

    return {"total": total, "entries": entries,
            "keep_limit": keep_limit, "truncated": truncated}


def export_duplicates_csv(report: Dict, scope: str, csv_path: str) -> int:
    """
    导出「本地重复路径 / 远程重复路径」明细，返回写入的路径行数。

    同一个相对路径在多个目录出现时，按「每个完整路径一行」展开导出，
    避免路径列里塞入多个路径组成的列表，方便 Excel 直接筛选/排序。
    scope: "local" | "remote"
    """
    info = (report.get("duplicates") or {}).get(scope) or {}
    header = ["scope", "rel_path", "occurrences", "pair_label", "full_path"]

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([f"# duplicate paths ({scope}) generated at "
                    f"{datetime.datetime.now().isoformat(timespec='seconds')}"])
        w.writerow([f"# total rel_paths: {info.get('total', 0)}, "
                    f"listed rel_paths: {len(info.get('entries') or [])}, "
                    f"truncated: {bool(info.get('truncated'))}"])
        for p in report.get("pairs", []):
            w.writerow([f"# pair [{p['label']}] {p['local_dir']} <-> "
                        f"{p['remote_dir']}"])
        w.writerow([])
        w.writerow(header)

        n = 0
        for e in info.get("entries") or []:
            labels = e.get("labels") or []
            paths = e.get("paths") or []
            for i, full_path in enumerate(paths):
                label = labels[i] if i < len(labels) else ""
                w.writerow([scope, e["rel"], len(paths), label, full_path])
                n += 1
    return n


# ---------------------------------------------------------------------------
# 对比核心 (支持多目录对)
# ---------------------------------------------------------------------------

CSV_HEADER = ["pair", "status", "rel_path", "local_full_path",
              "remote_full_path", "local_md5", "remote_md5",
              "secondary_method", "secondary_score",
              "secondary_similar", "secondary_note"]

_STATUS_BY_KIND = {
    "only_local": "LOCAL_ONLY",
    "only_remote": "REMOTE_ONLY",
    "matched": "MATCHED",
    "similar": "SIMILAR",
    "differs": "DIFFERS",
}


def entry_to_row(kind: str, e: Dict) -> List[str]:
    """把结果条目转成 CSV 一行"""
    sec = e.get("secondary") or {}
    if sec:
        sim_flag = "YES" if sec.get("similar") else "NO"
        method = sec.get("method", "")
        score = str(sec.get("score", ""))
        note = sec.get("note", "")
    else:
        sim_flag, method, score = "", "", ""
        note = e.get("error", "")
    return [e["label"], _STATUS_BY_KIND.get(kind, kind.upper()), e["rel"],
            e["local"], e["remote"], e["local_md5"], e["remote_md5"],
            method, score, sim_flag, note]


def make_pair(label: str, local_dir: str, remote_dir: str) -> Dict:
    return {
        "label": label or f"{os.path.basename(os.path.normpath(local_dir))}"
                           f" ⇄ {posixpath.basename(remote_dir.rstrip('/')) or '/'}",
        "local_dir": os.path.abspath(local_dir),
        "remote_dir": remote_dir,
    }


def compare_pairs(client: paramiko.SSHClient,
                  pairs: List[Dict],
                  threshold: float = 90.0,
                  progress_cb=None,
                  row_cb=None,
                  stop_flag: Optional[threading.Event] = None,
                  csv_path: Optional[str] = None,
                  hash_workers: Optional[int] = None,
                  remote_jobs: int = 4) -> Dict:
    """
    多目录对对比（并行版）。

    并行策略:
      - 本地 MD5: 线程池 (hashlib 释放 GIL，适合磁盘 IO 并发)
      - 远程 MD5: xargs -P + md5sum，只计算两侧都存在的文件
      - 哈希与比较重叠进行，用有界队列控制内存
      - 结果边对比边流式写 CSV（500 行批量 flush）

    返回:
      {
        "pairs": [ {label, local_dir, remote_dir, local_count, remote_count,
                    only_local, only_remote, common, matched, similar,
                    differs, error} ],
        "entries": { only_local: [..], only_remote: [..], matched: [..],
                     similar: [..], differs: [..] },
        "counts": {...}, "truncated": [...], "keep_limit": int,
        "threshold": float, "stopped": bool, "csv_path": str,
        "duplicates": { local: {...}, remote: {...} },   # 多目录对时才分析
      }

    条目结构: {pair, label, rel, local, remote, local_md5, remote_md5,
               secondary, error}
    """
    entries: Dict[str, List[Dict]] = {
        "only_local": [], "only_remote": [], "matched": [],
        "similar": [], "differs": [],
    }
    counters = {k: 0 for k in entries}
    truncated = set()
    pair_infos: List[Dict] = []
    npairs = max(len(pairs), 1)

    # 跨目录重复路径分析：每个目录对扫描完成后把路径排序写入临时文件，
    # 结束时多路归并，避免多份路径集合同时驻留内存。
    dup_tmpdir = None
    dup_local_tmp: List[str] = []
    dup_remote_tmp: List[str] = []
    dup_local_seen: Dict[str, int] = {}
    dup_remote_seen: Dict[str, int] = {}
    duplicates: Dict[str, Dict] = {}
    if len(pairs) > 1:
        dup_tmpdir = tempfile.mkdtemp(prefix="cmp_dup_")

    if hash_workers is None:
        hash_workers = min(8, os.cpu_count() or 4)
    hash_workers = max(1, int(hash_workers))
    remote_jobs = max(1, int(remote_jobs))

    # 流式写 CSV：边对比边落盘，超大目录也不会占用大量内存
    csv_file = None
    csv_writer = None
    csv_buf: List[List[str]] = []

    if csv_path:
        csv_file = open(csv_path, "w", newline="", encoding="utf-8-sig")
        csv_writer = csv.writer(csv_file)
        csv_writer.writerow([f"# compare_report generated at "
                            f"{datetime.datetime.now().isoformat(timespec='seconds')}"])
        csv_writer.writerow([f"# similarity_threshold: {threshold}%"])
        csv_writer.writerow([f"# hash_workers: {hash_workers}, "
                             f"remote_jobs: {remote_jobs}"])
        for p in pairs:
            csv_writer.writerow([f"# pair [{p['label']}] {p['local_dir']} "
                                 f"<-> {p['remote_dir']}"])
        csv_writer.writerow([])
        csv_writer.writerow(CSV_HEADER)
        csv_file.flush()

    def csv_flush():
        if csv_writer and csv_buf:
            csv_writer.writerows(csv_buf)
            csv_buf.clear()
            csv_file.flush()

    def prog(pct: float, text: str):
        if progress_cb:
            progress_cb(int(max(0, min(100, pct))), text)

    def emit(kind: str, entry: Dict):
        counters[kind] += 1
        pi = entry["pair"]
        if pi < len(pair_infos):
            pair_infos[pi][kind] += 1
        if csv_writer:
            csv_buf.append(entry_to_row(kind, entry))
            if len(csv_buf) >= 500:
                csv_flush()
        # 超过保留上限后只统计计数，不再占用内存（完整数据已实时写入 CSV）
        if len(entries[kind]) < KEEP_LIMIT:
            entries[kind].append(entry)
        else:
            truncated.add(kind)
        if row_cb:
            try:
                row_cb(kind, entry)
            except Exception:
                pass

    executor = ThreadPoolExecutor(max_workers=hash_workers)
    max_pending = max(hash_workers * 8, 16)

    try:
        for pi, pair in enumerate(pairs):
            if stop_flag and stop_flag.is_set():
                break

            label = pair["label"]
            remote_dir = pair["remote_dir"]
            pair_base = 100.0 * pi / npairs
            pair_span = 100.0 / npairs

            info = {
                "label": label,
                "local_dir": pair["local_dir"],
                "remote_dir": remote_dir,
                "local_count": 0, "remote_count": 0, "only_local": 0,
                "only_remote": 0, "common": 0, "matched": 0, "similar": 0,
                "differs": 0, "error": "",
            }
            pair_infos.append(info)

            prog(pair_base, f"扫描目录 {pi + 1}/{npairs}: {label}")

            try:
                local_files = scan_local_dir(pair["local_dir"])
            except Exception as e:
                info["error"] = f"本地目录扫描失败: {e}"
                continue

            # 同一目录被多个目录对复用时跳过，避免把全部文件误判为重复路径
            if dup_tmpdir and pair["local_dir"] not in dup_local_seen:
                dup_local_seen[pair["local_dir"]] = pi
                dup_local_tmp.append(
                    _write_paths_tmp(local_files.keys(), pi, dup_tmpdir, "local"))

            if not remote_is_dir(client, remote_dir):
                info["error"] = f"远程目录不存在: {remote_dir}"
                continue

            try:
                remote_files = scan_remote_dir(client, remote_dir)
            except Exception as e:
                info["error"] = f"远程目录扫描失败: {e}"
                continue

            remote_key = remote_dir.rstrip("/") or "/"
            if dup_tmpdir and remote_key not in dup_remote_seen:
                dup_remote_seen[remote_key] = pi
                dup_remote_tmp.append(
                    _write_paths_tmp(remote_files, pi, dup_tmpdir, "remote"))

            local_keys = set(local_files.keys())
            remote_keys = set(remote_files)
            only_local = sorted(local_keys - remote_keys)
            only_remote = sorted(remote_keys - local_keys)
            common = sorted(local_keys & remote_keys)

            info["local_count"] = len(local_keys)
            info["remote_count"] = len(remote_keys)
            info["only_local"] = len(only_local)
            info["only_remote"] = len(only_remote)
            info["common"] = len(common)

            # 单侧文件立即输出，不留在内存
            for rel in only_local:
                emit("only_local", {
                    "pair": pi, "label": label, "rel": rel,
                    "local": local_files[rel], "remote": "",
                    "local_md5": "", "remote_md5": "",
                    "secondary": None, "error": "",
                })
            for rel in only_remote:
                emit("only_remote", {
                    "pair": pi, "label": label, "rel": rel,
                    "local": "",
                    "remote": posixpath.join(remote_dir, rel),
                    "local_md5": "", "remote_md5": "",
                    "secondary": None, "error": "",
                })

            if not common:
                prog(pair_base + pair_span, f"{label} 完成")
                continue

            # 远程 MD5：只计算两侧都存在的文件，多进程并行
            prog(pair_base + pair_span * 0.2,
                 f"远程并行计算 MD5 ({len(common)} 个) "
                 f"{pi + 1}/{npairs}: {label}")
            md5_map: Dict[str, str] = {}
            try:
                md5_map = remote_md5_map(client, remote_dir,
                                         rel_paths=common, jobs=remote_jobs)
            except Exception as e:
                info["error"] = f"远程 MD5 批量计算失败，回退逐文件: {e}"

            total = len(common)
            done = 0

            def process(rel: str, local_abs: str, fut) -> None:
                nonlocal done
                entry = {
                    "pair": pi, "label": label, "rel": rel,
                    "local": local_abs,
                    "remote": posixpath.join(remote_dir, rel),
                    "local_md5": "", "remote_md5": "",
                    "secondary": None, "error": "",
                }

                try:
                    entry["local_md5"] = fut.result()
                except Exception as e:
                    entry["error"] = f"本地读取失败: {e}"
                    emit("differs", entry)
                    done += 1
                    return

                try:
                    remote_md5 = md5_map.get(rel)
                    if not remote_md5:
                        remote_md5 = md5_remote_sftp(client, entry["remote"])
                    entry["remote_md5"] = remote_md5
                except Exception as e:
                    entry["error"] = f"远程读取失败: {e}"
                    emit("differs", entry)
                    done += 1
                    return

                if entry["local_md5"] == remote_md5:
                    emit("matched", entry)
                else:
                    sec = secondary_compare(client, local_abs, entry["remote"],
                                            threshold)
                    entry["secondary"] = sec
                    if sec["similar"]:
                        emit("similar", entry)
                    else:
                        emit("differs", entry)

                done += 1
                if done % 200 == 0 or done == total:
                    prog(pair_base + pair_span * (0.2 + 0.8 * done / total),
                         f"对比 {done}/{total} ({label})")

            pending = deque()
            for rel in common:
                if stop_flag and stop_flag.is_set():
                    break
                local_abs = local_files[rel]
                pending.append((rel, local_abs,
                                executor.submit(md5_local, local_abs)))
                if len(pending) >= max_pending:
                    r, la, fut = pending.popleft()
                    process(r, la, fut)

            while pending:
                r, la, fut = pending.popleft()
                process(r, la, fut)

            local_files = None  # 及时释放该目录对的内存
            prog(pair_base + pair_span, f"{label} 完成")

        # 多路归并找出跨目录重复的相对路径（本地 / 远程各自独立统计）
        if dup_tmpdir and not (stop_flag and stop_flag.is_set()):
            prog(99, "分析跨目录重复路径...")
            pair_labels = [p["label"] for p in pairs]
            if len(dup_local_tmp) >= 2:
                duplicates["local"] = _merge_cross_duplicates(
                    dup_local_tmp, pair_labels,
                    [p["local_dir"] for p in pairs],
                    lambda base, rel: os.path.join(
                        base, rel.replace("/", os.sep)))
            if len(dup_remote_tmp) >= 2:
                duplicates["remote"] = _merge_cross_duplicates(
                    dup_remote_tmp, pair_labels,
                    [p["remote_dir"] for p in pairs],
                    lambda base, rel: posixpath.join(base, rel))

    finally:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:  # Python 3.8 兼容
            executor.shutdown(wait=False)
        if dup_tmpdir:
            shutil.rmtree(dup_tmpdir, ignore_errors=True)

    # ---- 汇总 ----
    stopped = bool(stop_flag and stop_flag.is_set())
    counts = dict(counters)
    if not stopped:
        prog(100, "对比完成")

    csv_flush()
    if csv_file:
        csv_file.close()

    return {
        "pairs": pair_infos,
        "entries": entries,
        "counts": counts,
        "truncated": sorted(truncated),
        "keep_limit": KEEP_LIMIT,
        "threshold": threshold,
        "stopped": stopped,
        "csv_path": csv_path or "",
        "duplicates": duplicates,
    }


# ---------------------------------------------------------------------------
# CSV 报告 (按类别导出，供 GUI「导出本页」使用)
# ---------------------------------------------------------------------------

def export_entries_csv(report: Dict, kinds: List[str], csv_path: str) -> int:
    """
    导出指定类别的明细到 CSV，返回写入行数。
    kinds: ["matched"] / ["similar"] / ["differs"] 或组合。
    """
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([f"# compare_report generated at "
                    f"{datetime.datetime.now().isoformat(timespec='seconds')}"])
        w.writerow([f"# similarity_threshold: {report.get('threshold', '')}%"])
        w.writerow([f"# kinds: {', '.join(kinds)}"])
        for p in report.get("pairs", []):
            w.writerow([f"# pair [{p['label']}] {p['local_dir']} <-> "
                        f"{p['remote_dir']}"])
        w.writerow([])
        w.writerow(CSV_HEADER)

        n = 0
        for kind in kinds:
            for e in report.get("entries", {}).get(kind, []):
                w.writerow(entry_to_row(kind, e))
                n += 1
    return n


# ---------------------------------------------------------------------------
# 远程文件操作
# ---------------------------------------------------------------------------

def remote_delete(client: paramiko.SSHClient,
                  paths: List[str],
                  progress_cb=None) -> Dict[str, List[str]]:
    """批量删除远程路径 (文件/目录自动判断)"""
    ok: List[str] = []
    fail: List[str] = []
    total = len(paths)

    for idx, p in enumerate(paths, 1):
        try:
            cmd = (f'rm -rf {shlex.quote(p)}' if remote_is_dir(client, p)
                   else f'rm -f {shlex.quote(p)}')
            _stdin, stdout, stderr = client.exec_command(cmd)
            ec = stdout.channel.recv_exit_status()
            err = stderr.read().decode(errors="replace").strip()
            if ec == 0:
                ok.append(p)
            else:
                fail.append(f"{p}  (exit={ec}) {err}")
        except Exception as e:
            fail.append(f"{p}  ({e})")

        if progress_cb:
            try:
                progress_cb(idx, total, p, "del")
            except Exception:
                pass

    return {"ok": ok, "fail": fail}


def remote_move_list(client: paramiko.SSHClient,
                     items: List[Tuple[str, str]],
                     archive_root: str,
                     progress_cb=None) -> Dict[str, List[str]]:
    """
    把远程文件 mv 到 archive_root 下，保持相对路径不变。
    items = [(rel_path, src_abs_path), ...]
    """
    ok: List[Tuple[str, str]] = []
    fail: List[str] = []
    total = len(items)

    _stdin, stdout, stderr = client.exec_command(
        f'mkdir -p {shlex.quote(archive_root)}')
    if stdout.channel.recv_exit_status() != 0:
        err = stderr.read().decode(errors="replace").strip()
        return {"ok": ok, "fail": [f"归档根创建失败: {err}"]}

    for idx, (rel, src_abs) in enumerate(items, 1):
        dst_abs = posixpath.join(archive_root, rel)
        dst_parent = posixpath.dirname(dst_abs)

        _stdin, stdout, stderr = client.exec_command(
            f'mkdir -p {shlex.quote(dst_parent)}')
        if stdout.channel.recv_exit_status() != 0:
            fail.append(f"mkdir {dst_parent} 失败: "
                        f"{stderr.read().decode(errors='replace').strip()}")
        else:
            _stdin, stdout, stderr = client.exec_command(
                f'mv -f {shlex.quote(src_abs)} {shlex.quote(dst_abs)}')
            mv_ec = stdout.channel.recv_exit_status()
            mv_err = stderr.read().decode(errors="replace").strip()
            if mv_ec == 0:
                ok.append((src_abs, dst_abs))
            else:
                fail.append(f"mv {src_abs} -> {dst_abs} exit={mv_ec} {mv_err}")

        if progress_cb:
            try:
                progress_cb(idx, total, src_abs, "mv")
            except Exception:
                pass

    return {"ok": ok, "fail": fail}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Windows 本地 vs Linux 远程 多目录文件对比工具")
    parser.add_argument("--pair", action="append", default=[],
                        metavar="LOCAL_DIR|REMOTE_DIR",
                        help="目录对，可重复: \"D:\\proj|/home/user/proj\"")
    parser.add_argument("--local-dir", help="单个本地目录（配合 --remote-dir）")
    parser.add_argument("--remote-dir", help="单个远程目录（配合 --local-dir）")
    parser.add_argument("--host", required=True, help="远程主机 IP / 域名")
    parser.add_argument("--port", type=int, default=22, help="SSH 端口 (默认 22)")
    parser.add_argument("--user", required=True, help="SSH 登录用户名")

    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--password", help="SSH 密码")
    auth.add_argument("--key-file", help="SSH 私钥路径")

    parser.add_argument("--threshold", type=float, default=90.0,
                        help="二次比对相似度阈值百分比 (默认 90)")
    parser.add_argument("--hash-workers", type=int,
                        default=min(8, os.cpu_count() or 4),
                        help="本地 MD5 并行线程数 (默认 CPU 数，最多 8)")
    parser.add_argument("--remote-jobs", type=int, default=4,
                        help="远程 md5sum 并发进程数 (默认 4)")
    parser.add_argument("--output", "-o", default=None,
                        help="导出 CSV 报告路径")

    args = parser.parse_args()

    pairs: List[Dict] = []
    for spec in args.pair:
        if "|" not in spec:
            parser.error(f"--pair 格式应为 LOCAL|REMOTE，收到: {spec}")
        local_dir, remote_dir = spec.split("|", 1)
        pairs.append(make_pair("", local_dir.strip(), remote_dir.strip()))

    if args.local_dir and args.remote_dir:
        pairs.append(make_pair("", args.local_dir, args.remote_dir))

    if not pairs:
        parser.error("请用 --pair 或 --local-dir/--remote-dir 指定至少一个目录对")

    print(f"[1/2] 连接 {args.host}:{args.port} -> {args.user}", file=sys.stderr)
    client = build_ssh_client(host=args.host, port=args.port,
                              username=args.user, password=args.password,
                              key_file=args.key_file)
    try:
        def progress(pct, text):
            print(f"  [{pct:3d}%] {text}", file=sys.stderr)

        def row(kind, entry):
            print(f"    {kind.upper():11s} [{entry['label']}] {entry['rel']}",
                  file=sys.stderr)

        print(f"[2/2] 开始对比 {len(pairs)} 个目录对", file=sys.stderr)
        report = compare_pairs(client, pairs, threshold=args.threshold,
                               progress_cb=progress, row_cb=row,
                               csv_path=args.output,
                               hash_workers=args.hash_workers,
                               remote_jobs=args.remote_jobs)

        print("\n" + "=" * 70)
        print("对比汇总")
        print("=" * 70)
        for p in report["pairs"]:
            print(f"  [{p['label']}] 本地 {p['local_count']} / 远程 "
                  f"{p['remote_count']} / 同名 {p['common']}"
                  + (f"  ERROR: {p['error']}" if p["error"] else ""))
        c = report["counts"]
        print(f"  内容一致(MD5)={c['matched']}  相似={c['similar']}  "
              f"内容不同={c['differs']}  仅本地={c['only_local']}  "
              f"仅远程={c['only_remote']}")

        dup = report.get("duplicates") or {}
        for scope, name in (("local", "本地"), ("remote", "远程")):
            info = dup.get(scope) or {}
            if info:
                extra = " (明细超上限，见界面导出)" if info.get("truncated") else ""
                print(f"  {name}重复路径: {info.get('total', 0)} 条{extra}")

        if args.output:
            print(f"  CSV 报告: {os.path.abspath(args.output)}")
        if report.get("truncated"):
            print(f"  注意: 类别 {report['truncated']} 超过内存保留上限 "
                  f"{report['keep_limit']} 条，完整记录仅在 CSV 中")
    finally:
        client.close()
        print("\nSSH 连接已关闭.", file=sys.stderr)


if __name__ == "__main__":
    main()
