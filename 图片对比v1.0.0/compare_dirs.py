#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
目录 vs 目录 多文件对比工具 (独立脚本)

支持两种模式:
  1. 本地-本地 : 两个 Windows 本地目录互相比
  2. 远程-远程 : 同一 SSH 主机上的两个 Linux 目录互相比

两种模式都支持:
  - 多组目录对 (pairs)
  - 三阶段判定 : 路径名是否都有 -> MD5 是否一致 -> 相似度二次比对
  - 结果分类: MATCHED / SIMILAR / DIFFERS / ONLY_A / ONLY_B
  - 跨目录重复路径分析 (多对目录时,同一侧内相对路径重复)
  - CSV 流式报告导出 (大目录边比边写,不占满内存)
  - 百万级优化: 本地线程池算 MD5、远程 xargs -P 并发 md5sum、结果有界保留

依赖: paramiko (远程模式), Pillow (图片相似度,可选)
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
from typing import Dict, Tuple, List, Optional, Callable

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff"}
MAX_SECONDARY_BYTES = 16 * 1024 * 1024   # 超过此大小不做二次比对
TEXT_COMPARE_CHARS = 30000               # 文本相似度最多比对的字符数
KEEP_LIMIT = 200000                      # 每类结果内存最多保留条数

CSV_HEADER = [
    "pair", "status", "rel_path",
    "side_a_full", "side_b_full",
    "side_a_md5", "side_b_md5",
    "secondary_method", "secondary_score",
    "secondary_similar", "secondary_note",
]

_STATUS_BY_KIND = {
    "only_a":   "ONLY_A",
    "only_b":   "ONLY_B",
    "matched":  "MATCHED",
    "similar":  "SIMILAR",
    "differs":  "DIFFERS",
}


# ===========================================================================
# 第一部分: 文件源抽象 —— 本地实现 和 远程实现 共享同一套接口
# ===========================================================================

# 每个 side 返回的 Dict[str, str] 都是 {相对正斜杠路径: 绝对路径}


# ---------------------------------------------------------------------------
# 本地 side
# ---------------------------------------------------------------------------

def local_scan_dir(local_dir: str) -> Dict[str, str]:
    """递归扫描本地目录"""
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


def local_md5(file_path: str, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.md5()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def local_read_bytes(file_path: str, max_bytes: int) -> bytes:
    with open(file_path, "rb") as f:
        return f.read(max_bytes)


# ---------------------------------------------------------------------------
# 远程 side
# ---------------------------------------------------------------------------

def build_ssh_client(host: str, port: int, username: str,
                     password: str = None, key_file: str = None,
                     timeout: int = 10):
    """支持密码 / 私钥 / 默认 key 三种认证"""
    import paramiko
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
    try:
        client.get_transport().set_keepalive(30)
    except Exception:
        pass
    return client


def remote_scan_dir(client, remote_dir: str, timeout: int = 1800) -> List[str]:
    """通过 find 递归列出远程目录下所有文件的相对路径"""
    cmd = f'find "{remote_dir}" -type f -printf "%P\\n"'
    _stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", errors="replace")
    err = stderr.read().decode("utf-8", errors="replace")
    if err.strip() and "No such file" not in err:
        print(f"[WARN] find stderr: {err.strip()}", file=sys.stderr)
    return [line.strip() for line in out.splitlines() if line.strip()]


def remote_is_dir(client, remote_path: str) -> bool:
    cmd = f'test -d {shlex.quote(remote_path)} && echo DIR || echo NO'
    _stdin, stdout, _ = client.exec_command(cmd)
    return stdout.read().decode().strip() == "DIR"


def _parse_md5sum_line(line: bytes, out: Dict[str, str]) -> None:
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


def _remote_write_file_list(client, rel_paths: List[str]) -> str:
    """把相对路径列表以 NUL 分隔写到远程临时文件"""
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


def remote_md5_map(client, remote_dir: str,
                   rel_paths: Optional[List[str]] = None,
                   jobs: int = 4,
                   timeout: int = 7200) -> Dict[str, str]:
    """批量并行计算远程 MD5 (find + xargs -P + md5sum)"""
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


def remote_read_bytes(client, remote_path: str, max_bytes: int,
                      retries: int = 1) -> bytes:
    """通过 SFTP 读取远程文件前 max_bytes 字节"""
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


# ---------------------------------------------------------------------------
# 文件操作 (本地 / 远程 统一接口)
# ---------------------------------------------------------------------------

def local_delete(paths: List[str], progress_cb=None) -> Dict[str, List[str]]:
    """批量删除本地路径 (文件/目录自动判断)"""
    ok: List[str] = []
    fail: List[str] = []
    total = len(paths)
    for idx, p in enumerate(paths, 1):
        try:
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=False)
            else:
                os.remove(p)
            ok.append(p)
        except Exception as e:
            fail.append(f"{p}  ({e})")
        if progress_cb:
            try:
                progress_cb(idx, total, p, "del")
            except Exception:
                pass
    return {"ok": ok, "fail": fail}


def local_move_list(items: List[Tuple[str, str]], archive_root: str,
                    progress_cb=None) -> Dict[str, List[str]]:
    """
    把本地文件 mv 到 archive_root 下,保持相对路径不变。
    items = [(rel_path, src_abs_path), ...]
    """
    ok: List[Tuple[str, str]] = []
    fail: List[str] = []
    total = len(items)

    os.makedirs(archive_root, exist_ok=True)

    for idx, (rel, src_abs) in enumerate(items, 1):
        dst_abs = os.path.join(archive_root, rel.replace("/", os.sep))
        dst_parent = os.path.dirname(dst_abs)
        try:
            os.makedirs(dst_parent, exist_ok=True)
            shutil.move(src_abs, dst_abs)
            ok.append((src_abs, dst_abs))
        except Exception as e:
            fail.append(f"{src_abs} -> {dst_abs}  ({e})")
        if progress_cb:
            try:
                progress_cb(idx, total, src_abs, "mv")
            except Exception:
                pass

    return {"ok": ok, "fail": fail}


def remote_delete(client, paths: List[str],
                  progress_cb=None) -> Dict[str, List[str]]:
    """批量删除远程路径"""
    ok: List[str] = []
    fail: List[str] = []
    total = len(paths)

    for idx, p in enumerate(paths, 1):
        try:
            if remote_is_dir(client, p):
                cmd = f'rm -rf {shlex.quote(p)}'
            else:
                cmd = f'rm -f {shlex.quote(p)}'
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


def remote_move_list(client, items: List[Tuple[str, str]],
                     archive_root: str,
                     progress_cb=None) -> Dict[str, List[str]]:
    """
    把远程文件 mv 到 archive_root 下,保持相对路径不变。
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


# ===========================================================================
# 第二部分: 相似度二次比对
# ===========================================================================

def _dhash(image) -> int:
    """差值哈希: 8x8 = 64 bit"""
    from PIL import Image as _PILImage
    small = image.resize((9, 8), _PILImage.LANCZOS).convert("L")
    px = list(small.getdata())
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            left = px[base + col]
            right = px[base + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def _image_similarity(a_bytes: bytes, b_bytes: bytes) -> Dict:
    from PIL import Image
    im1 = Image.open(io.BytesIO(a_bytes))
    im2 = Image.open(io.BytesIO(b_bytes))
    h1, h2 = _dhash(im1), _dhash(im2)

    dist = bin(h1 ^ h2).count("1")
    score = (64 - dist) / 64 * 100.0
    return {
        "method": "image-dHash",
        "score": round(score, 1),
        "note": f"{im1.width}x{im1.height} vs {im2.width}x{im2.height}, "
                f"汉明距离 {dist}/64",
    }


def _text_similarity(a_bytes: bytes, b_bytes: bytes) -> Optional[Dict]:
    try:
        t1 = a_bytes.decode("utf-8")
        t2 = b_bytes.decode("utf-8")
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


# 侧类型常量: "local" 或 "remote"
SIDE_LOCAL = "local"
SIDE_REMOTE = "remote"


def secondary_compare(
    ext: str,
    a_bytes_provider: Callable[[], bytes],
    b_bytes_provider: Callable[[], bytes],
    threshold: float = 90.0,
) -> Dict:
    """
    MD5 不一致时的二次比对。

    a_bytes_provider / b_bytes_provider 是两个惰性回调,只有真的要比对时
    才去读字节,避免 MD5 一致时的额外 IO。

    返回 {"method","score","similar","note"}
    """
    try:
        a_bytes = a_bytes_provider()
        b_bytes = b_bytes_provider()
    except Exception as e:
        return {"method": "none", "score": 0.0, "similar": False,
                "note": f"读取失败: {e}"}

    if not a_bytes and not b_bytes:
        return {"method": "none", "score": 100.0, "similar": True,
                "note": "两边都是空文件"}

    result = None
    image_error = ""
    if ext in IMAGE_EXTS:
        try:
            result = _image_similarity(a_bytes, b_bytes)
        except Exception as e:
            image_error = f"图片相似度计算失败: {type(e).__name__}: {e}"

    if result is None:
        result = _text_similarity(a_bytes, b_bytes)

    if result is None:
        return {"method": "none", "score": 0.0, "similar": False,
                "note": image_error or "二进制文件,无可用二次比对方式"}

    result["similar"] = result["score"] >= threshold
    return result


# ===========================================================================
# 第三部分: 核心对比流程 (同时支持 local-local 和 remote-remote)
# ===========================================================================

def make_pair(label: str, side_a_dir: str, side_b_dir: str,
              side_type: str) -> Dict:
    """
    side_type: "local-local" / "remote-remote" / "local-remote"
    label: 自动生成或用户给
    """
    if side_type == "local-local":
        a_type = b_type = "local"
        label = label or (
            f"{os.path.basename(os.path.normpath(side_a_dir))}"
            f" ⇄ {os.path.basename(os.path.normpath(side_b_dir))}"
        )
        return {
            "label": label,
            "side_type": "local-local",
            "side_a_type": "local",
            "side_b_type": "local",
            "side_a_dir": os.path.abspath(side_a_dir),
            "side_b_dir": os.path.abspath(side_b_dir),
        }
    elif side_type == "remote-remote":
        a_type = b_type = "remote"
        label = label or (
            f"{posixpath.basename(side_a_dir.rstrip('/')) or '/'} ⇄ "
            f"{posixpath.basename(side_b_dir.rstrip('/')) or '/'}"
        )
        return {
            "label": label,
            "side_type": "remote-remote",
            "side_a_type": "remote",
            "side_b_type": "remote",
            "side_a_dir": side_a_dir,
            "side_b_dir": side_b_dir,
        }
    elif side_type == "local-remote":
        label = label or (
            f"{os.path.basename(os.path.normpath(side_a_dir))} ⇄ "
            f"{posixpath.basename(side_b_dir.rstrip('/')) or '/'}"
        )
        return {
            "label": label,
            "side_type": "local-remote",
            "side_a_type": "local",
            "side_b_type": "remote",
            "side_a_dir": os.path.abspath(side_a_dir),
            "side_b_dir": side_b_dir,
        }
    else:
        raise ValueError(
            f"未知 side_type: {side_type}. "
            f"支持 local-local / remote-remote / local-remote")


def _side_type_of(pair: Dict, which: str) -> str:
    """返回 'local' 或 'remote'"""
    return pair.get(f"side_{which}_type", "local")


def _is_remote(pair: Dict, which: str) -> bool:
    """which: 'a' 或 'b'"""
    return _side_type_of(pair, which) == "remote"


def _join_path(pair: Dict, which: str, base: str, rel: str) -> str:
    which_type = _side_type_of(pair, which)
    if which_type == "local":
        return os.path.join(base, rel.replace("/", os.sep))
    else:
        return posixpath.join(base, rel)


def compare_pairs(
    pairs: List[Dict],
    threshold: float = 90.0,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    row_cb: Optional[Callable[[str, Dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    stop_flag: Optional[threading.Event] = None,
    csv_path: Optional[str] = None,
    hash_workers: Optional[int] = None,
    remote_jobs: int = 4,
    ssh_client=None,          # remote-remote 时必传
) -> Dict:
    """
    核心对比函数。

    返回:
      {
        "pairs": [ {label, side_type, side_a_dir, side_b_dir,
                    count_a, count_b, only_a, only_b, common, matched,
                    similar, differs, error} ],
        "entries": { only_a: [...], only_b: [...], matched: [...],
                     similar: [...], differs: [...] },
        "counts": {...}, "truncated": [...], "keep_limit": int,
        "threshold": float, "stopped": bool, "csv_path": str,
        "duplicates": { a: {...}, b: {...} },   # 多目录对时才分析
      }
    """

    entries: Dict[str, List[Dict]] = {
        "only_a": [], "only_b": [], "matched": [],
        "similar": [], "differs": [],
    }
    counters = {k: 0 for k in entries}
    truncated = set()
    pair_infos: List[Dict] = []
    npairs = max(len(pairs), 1)

    # 多目录对跨侧重复路径分析
    dup_tmpdir = None
    dup_a_tmp: List[str] = []
    dup_b_tmp: List[str] = []
    dup_a_seen: Dict[str, int] = {}
    dup_b_seen: Dict[str, int] = {}
    duplicates: Dict[str, Dict] = {}
    if len(pairs) > 1:
        dup_tmpdir = tempfile.mkdtemp(prefix="cmp_dup_")

    if hash_workers is None:
        hash_workers = min(8, os.cpu_count() or 4)
    hash_workers = max(1, int(hash_workers))
    remote_jobs = max(1, int(remote_jobs))

    # 流式写 CSV
    csv_file = None
    csv_writer = None
    csv_buf: List[List[str]] = []

    if csv_path:
        csv_file = open(csv_path, "w", newline="", encoding="utf-8-sig")
        csv_writer = csv.writer(csv_file)
        csv_writer.writerow([
            f"# compare_dirs report generated at "
            f"{datetime.datetime.now().isoformat(timespec='seconds')}"
        ])
        csv_writer.writerow([f"# similarity_threshold: {threshold}%"])
        csv_writer.writerow([
            f"# hash_workers: {hash_workers}, remote_jobs: {remote_jobs}"
        ])
        for p in pairs:
            csv_writer.writerow([
                f"# pair [{p['label']}] ({p['side_type']}) "
                f"{p['side_a_dir']} <-> {p['side_b_dir']}"
            ])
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

    def entry_to_row(kind: str, e: Dict) -> List[str]:
        sec = e.get("secondary") or {}
        if sec:
            sim_flag = "YES" if sec.get("similar") else "NO"
            method = sec.get("method", "")
            score = str(sec.get("score", ""))
            note = sec.get("note", "")
        else:
            sim_flag, method, score = "", "", ""
            note = e.get("error", "")
        return [
            e["label"], _STATUS_BY_KIND.get(kind, kind.upper()), e["rel"],
            e["side_a"], e["side_b"], e["side_a_md5"], e["side_b_md5"],
            method, score, sim_flag, note,
        ]

    def emit(kind: str, entry: Dict):
        counters[kind] += 1
        pi = entry["pair"]
        if pi < len(pair_infos):
            pair_infos[pi][kind] += 1
        if csv_writer:
            csv_buf.append(entry_to_row(kind, entry))
            if len(csv_buf) >= 500:
                csv_flush()
        if len(entries[kind]) < KEEP_LIMIT:
            entries[kind].append(entry)
        else:
            truncated.add(kind)
        if row_cb:
            try:
                row_cb(kind, entry)
            except Exception:
                pass

    # 远程 side 的客户端复用 (remote-remote 时两边都用同一个 client)
    if any(p["side_type"] == "remote-remote" for p in pairs):
        if ssh_client is None:
            raise ValueError("remote-remote 模式需要传入 ssh_client")

    executor = ThreadPoolExecutor(max_workers=hash_workers)
    max_pending = max(hash_workers * 8, 16)

    try:
        for pi, pair in enumerate(pairs):
            if stop_flag and stop_flag.is_set():
                break

            label = pair["label"]
            stype = pair["side_type"]
            pair_base = 100.0 * pi / npairs
            pair_span = 100.0 / npairs

            info = {
                "label": label,
                "side_type": stype,
                "side_a_type": pair.get("side_a_type"),
                "side_b_type": pair.get("side_b_type"),
                "side_a_dir": pair["side_a_dir"],
                "side_b_dir": pair["side_b_dir"],
                "count_a": 0, "count_b": 0,
                "only_a": 0, "only_b": 0, "common": 0,
                "matched": 0, "similar": 0, "differs": 0,
                "error": "",
            }
            pair_infos.append(info)

            prog(pair_base, f"扫描目录对 {pi + 1}/{npairs}: {label}")

            # ---- 扫描 side A ----
            try:
                a_dir = pair["side_a_dir"]
                if _side_type_of(pair, "a") == "local":
                    a_files = local_scan_dir(a_dir)
                else:
                    if not remote_is_dir(ssh_client, a_dir):
                        msg = f"⚠ [{label}] 远程 side A 目录不存在: {a_dir}"
                        info["error"] = msg
                        if log_cb: log_cb(msg)
                        continue
                    a_list = remote_scan_dir(ssh_client, a_dir)
                    a_files = {rel: posixpath.join(a_dir, rel) for rel in a_list}
            except FileNotFoundError as e:
                msg = f"⚠ [{label}] {e}"
                info["error"] = msg
                if log_cb: log_cb(msg)
                continue
            except Exception as e:
                msg = f"⚠ [{label}] side A 扫描失败: {e}"
                info["error"] = msg
                if log_cb: log_cb(msg)
                continue

            # ---- 扫描 side B ----
            try:
                b_dir = pair["side_b_dir"]
                if _side_type_of(pair, "b") == "local":
                    b_files = local_scan_dir(b_dir)
                else:
                    if not remote_is_dir(ssh_client, b_dir):
                        msg = f"⚠ [{label}] 远程 side B 目录不存在: {b_dir}"
                        info["error"] = msg
                        if log_cb: log_cb(msg)
                        continue
                    b_list = remote_scan_dir(ssh_client, b_dir)
                    b_files = {rel: posixpath.join(b_dir, rel) for rel in b_list}
            except FileNotFoundError as e:
                msg = f"⚠ [{label}] {e}"
                info["error"] = msg
                if log_cb: log_cb(msg)
                continue
            except Exception as e:
                msg = f"⚠ [{label}] side B 扫描失败: {e}"
                info["error"] = msg
                if log_cb: log_cb(msg)
                continue

            # ---- 跨侧重复路径: 写入临时文件 ----
            if dup_tmpdir:
                a_key = a_dir
                b_key = b_dir
                if a_key not in dup_a_seen:
                    dup_a_seen[a_key] = pi
                    dup_a_tmp.append(
                        _write_paths_tmp(list(a_files.keys()), pi,
                                         dup_tmpdir, "a"))
                if b_key not in dup_b_seen:
                    dup_b_seen[b_key] = pi
                    dup_b_tmp.append(
                        _write_paths_tmp(list(b_files.keys()), pi,
                                         dup_tmpdir, "b"))

            # ---- 集合运算 ----
            a_keys = set(a_files.keys())
            b_keys = set(b_files.keys())
            only_a = sorted(a_keys - b_keys)
            only_b = sorted(b_keys - a_keys)
            common = sorted(a_keys & b_keys)

            info["count_a"] = len(a_keys)
            info["count_b"] = len(b_keys)
            info["only_a"] = len(only_a)
            info["only_b"] = len(only_b)
            info["common"] = len(common)

            # ---- 直接输出单侧文件 ----
            for rel in only_a:
                emit("only_a", {
                    "pair": pi, "label": label, "rel": rel,
                    "side_a": a_files[rel], "side_b": "",
                    "side_a_md5": "", "side_b_md5": "",
                    "secondary": None, "error": "",
                })
            for rel in only_b:
                emit("only_b", {
                    "pair": pi, "label": label, "rel": rel,
                    "side_a": "", "side_b": b_files[rel],
                    "side_a_md5": "", "side_b_md5": "",
                    "secondary": None, "error": "",
                })

            if not common:
                prog(pair_base + pair_span, f"{label} 完成")
                continue

            # ---- 计算 common 文件的 MD5 ----
            total = len(common)

            prog(pair_base + pair_span * 0.15,
                 f"计算 MD5 ({total} 个) {pi + 1}/{npairs}: {label}")

            # side A 的 MD5
            if _side_type_of(pair, "a") == "local":
                a_md5_map: Dict[str, str] = {}  # 本地侧在分发时线程池算
            else:
                try:
                    a_md5_map = remote_md5_map(
                        ssh_client, a_dir, rel_paths=common, jobs=remote_jobs)
                except Exception as e:
                    info["error"] = f"side A 远程 MD5 批量失败: {e}"
                    a_md5_map = {}

            # side B 的 MD5
            if _side_type_of(pair, "b") == "local":
                b_md5_map: Dict[str, str] = {}
            else:
                try:
                    b_md5_map = remote_md5_map(
                        ssh_client, b_dir, rel_paths=common, jobs=remote_jobs)
                except Exception as e:
                    info["error"] = (info.get("error", "")
                                     + f" | side B 远程 MD5 批量失败: {e}").strip(" |")
                    b_md5_map = {}

            a_is_remote = _side_type_of(pair, "a") == "remote"
            b_is_remote = _side_type_of(pair, "b") == "remote"

            done = 0

            def _finalize(rel: str, a_abs: str, b_abs: str,
                          a_md5: str, b_md5: str) -> None:
                nonlocal done
                ext = os.path.splitext(rel)[1].lower()
                entry = {
                    "pair": pi, "label": label, "rel": rel,
                    "side_a": a_abs, "side_b": b_abs,
                    "side_a_md5": a_md5, "side_b_md5": b_md5,
                    "secondary": None, "error": "",
                }

                if a_md5 == b_md5:
                    emit("matched", entry)
                else:
                    # 准备二次比对的惰性 provider —— per-side
                    if a_is_remote:
                        a_provider: Callable[[], bytes] = (
                            lambda p=a_abs: remote_read_bytes(
                                ssh_client, p, MAX_SECONDARY_BYTES))
                    else:
                        a_provider = (
                            lambda p=a_abs: local_read_bytes(
                                p, MAX_SECONDARY_BYTES))

                    if b_is_remote:
                        b_provider: Callable[[], bytes] = (
                            lambda p=b_abs: remote_read_bytes(
                                ssh_client, p, MAX_SECONDARY_BYTES))
                    else:
                        b_provider = (
                            lambda p=b_abs: local_read_bytes(
                                p, MAX_SECONDARY_BYTES))

                    sec = secondary_compare(ext, a_provider, b_provider, threshold)
                    entry["secondary"] = sec
                    if sec["similar"]:
                        emit("similar", entry)
                    else:
                        emit("differs", entry)

                done += 1
                if done % 200 == 0 or done == total:
                    prog(pair_base + pair_span * (0.15 + 0.85 * done / total),
                         f"对比 {done}/{total} ({label})")

            # ---- 分发计算 (四种组合) ----
            if a_is_remote and b_is_remote:
                # 两边远程: 从 md5_map 取,缺失回退 SFTP
                for rel in common:
                    if stop_flag and stop_flag.is_set():
                        break
                    a_abs = a_files[rel]
                    b_abs = b_files[rel]
                    a_md5 = a_md5_map.get(rel, "")
                    b_md5 = b_md5_map.get(rel, "")

                    if not a_md5:
                        try:
                            h = hashlib.md5()
                            sftp = ssh_client.open_sftp()
                            try:
                                with sftp.open(a_abs, "rb") as f:
                                    while True:
                                        c = f.read(65536)
                                        if not c:
                                            break
                                        h.update(c)
                            finally:
                                sftp.close()
                            a_md5 = h.hexdigest()
                        except Exception as e:
                            emit("differs", {
                                "pair": pi, "label": label, "rel": rel,
                                "side_a": a_abs, "side_b": b_abs,
                                "side_a_md5": a_md5, "side_b_md5": b_md5,
                                "secondary": None,
                                "error": f"side A 读取失败: {e}",
                            })
                            done += 1
                            continue

                    if not b_md5:
                        try:
                            h = hashlib.md5()
                            sftp = ssh_client.open_sftp()
                            try:
                                with sftp.open(b_abs, "rb") as f:
                                    while True:
                                        c = f.read(65536)
                                        if not c:
                                            break
                                        h.update(c)
                            finally:
                                sftp.close()
                            b_md5 = h.hexdigest()
                        except Exception as e:
                            emit("differs", {
                                "pair": pi, "label": label, "rel": rel,
                                "side_a": a_abs, "side_b": b_abs,
                                "side_a_md5": a_md5, "side_b_md5": b_md5,
                                "secondary": None,
                                "error": f"side B 读取失败: {e}",
                            })
                            done += 1
                            continue

                    _finalize(rel, a_abs, b_abs, a_md5, b_md5)

            elif not a_is_remote and not b_is_remote:
                # 两边本地: 线程池并发算
                pending = deque()

                for rel in common:
                    if stop_flag and stop_flag.is_set():
                        break
                    a_abs = a_files[rel]
                    b_abs = b_files[rel]
                    pending.append((
                        rel, a_abs, b_abs,
                        executor.submit(local_md5, a_abs),
                        executor.submit(local_md5, b_abs),
                    ))

                    if len(pending) >= max_pending:
                        r, aa, bb, fa, fb = pending.popleft()
                        try:
                            am = fa.result()
                            bm = fb.result()
                        except Exception as e:
                            emit("differs", {
                                "pair": pi, "label": label, "rel": r,
                                "side_a": aa, "side_b": bb,
                                "side_a_md5": "", "side_b_md5": "",
                                "secondary": None,
                                "error": f"本地读取失败: {e}",
                            })
                            done += 1
                            continue
                        _finalize(r, aa, bb, am, bm)

                while pending:
                    r, aa, bb, fa, fb = pending.popleft()
                    try:
                        am = fa.result()
                        bm = fb.result()
                    except Exception as e:
                        emit("differs", {
                            "pair": pi, "label": label, "rel": r,
                            "side_a": aa, "side_b": bb,
                            "side_a_md5": "", "side_b_md5": "",
                            "secondary": None,
                            "error": f"本地读取失败: {e}",
                        })
                        done += 1
                        continue
                    _finalize(r, aa, bb, am, bm)

            else:
                # 混合: 一侧远程(从 md5_map 取 + 回退 SFTP),一侧本地(线程池)
                # 为了保持并发,把远程 MD5 收集到一个 dict,然后和本地线程池一起处理
                remote_side_a = a_is_remote

                def _remote_md5(abs_path: str, md5_map: Dict[str, str],
                                rel_key: str) -> str:
                    md5 = md5_map.get(rel_key, "")
                    if md5:
                        return md5
                    h = hashlib.md5()
                    sftp = ssh_client.open_sftp()
                    try:
                        with sftp.open(abs_path, "rb") as f:
                            while True:
                                c = f.read(65536)
                                if not c:
                                    break
                                h.update(c)
                    finally:
                        sftp.close()
                    return h.hexdigest()

                pending = deque()

                for rel in common:
                    if stop_flag and stop_flag.is_set():
                        break
                    a_abs = a_files[rel]
                    b_abs = b_files[rel]

                    # 远程侧同步算 MD5 (从 map 取或 SFTP)
                    try:
                        if remote_side_a:
                            a_md5_val = _remote_md5(a_abs, a_md5_map, rel)
                            # 本地侧放线程池
                            pending.append((
                                rel, a_abs, b_abs, a_md5_val,
                                executor.submit(local_md5, b_abs),
                                None,
                            ))
                        else:
                            b_md5_val = _remote_md5(b_abs, b_md5_map, rel)
                            pending.append((
                                rel, a_abs, b_abs, b_md5_val,
                                None,
                                executor.submit(local_md5, a_abs),
                            ))
                    except Exception as e:
                        failed_abs = a_abs if remote_side_a else b_abs
                        emit("differs", {
                            "pair": pi, "label": label, "rel": rel,
                            "side_a": a_abs, "side_b": b_abs,
                            "side_a_md5": "", "side_b_md5": "",
                            "secondary": None,
                            "error": f"远程 {failed_abs} 读取失败: {e}",
                        })
                        done += 1
                        continue

                    if len(pending) >= max_pending:
                        item = pending.popleft()
                        r, aa, bb, remote_md5, fa, fb = item
                        try:
                            local_md5_val = fa.result() if fa else fb.result()
                        except Exception as e:
                            emit("differs", {
                                "pair": pi, "label": label, "rel": r,
                                "side_a": aa, "side_b": bb,
                                "side_a_md5": "", "side_b_md5": "",
                                "secondary": None,
                                "error": f"本地读取失败: {e}",
                            })
                            done += 1
                            continue
                        if remote_side_a:
                            _finalize(r, aa, bb, remote_md5, local_md5_val)
                        else:
                            _finalize(r, aa, bb, local_md5_val, remote_md5)

                while pending:
                    item = pending.popleft()
                    r, aa, bb, remote_md5, fa, fb = item
                    try:
                        local_md5_val = fa.result() if fa else fb.result()
                    except Exception as e:
                        emit("differs", {
                            "pair": pi, "label": label, "rel": r,
                            "side_a": aa, "side_b": bb,
                            "side_a_md5": "", "side_b_md5": "",
                            "secondary": None,
                            "error": f"本地读取失败: {e}",
                        })
                        done += 1
                        continue
                    if remote_side_a:
                        _finalize(r, aa, bb, remote_md5, local_md5_val)
                    else:
                        _finalize(r, aa, bb, local_md5_val, remote_md5)

            a_files = None
            b_files = None
            prog(pair_base + pair_span, f"{label} 完成")

        # ---- 多路归并跨侧重复路径 ----
        if dup_tmpdir and not (stop_flag and stop_flag.is_set()):
            prog(99, "分析跨目录重复路径...")
            pair_labels = [p["label"] for p in pairs]

            if len(dup_a_tmp) >= 2:
                bases_a = [p["side_a_dir"] for p in pairs]
                # side A 可能 local 或 remote,按每对的类型分别选 join
                def _join_a(pair=bases_a[0]):
                    def _fn(base, rel, p=pairs[0]):
                        return _join_path(p, "a", base, rel)
                    return _fn
                # 简化: 用第一个 pair 的 side_a_type 决定 join 策略
                join_a = (
                    (lambda base, rel: os.path.join(base, rel.replace("/", os.sep)))
                    if _side_type_of(pairs[0], "a") == "local"
                    else (lambda base, rel: posixpath.join(base, rel))
                )
                duplicates["a"] = _merge_cross_duplicates(
                    dup_a_tmp, pair_labels, bases_a, join_a)

            if len(dup_b_tmp) >= 2:
                bases_b = [p["side_b_dir"] for p in pairs]
                join_b = (
                    (lambda base, rel: os.path.join(base, rel.replace("/", os.sep)))
                    if _side_type_of(pairs[0], "b") == "local"
                    else (lambda base, rel: posixpath.join(base, rel))
                )
                duplicates["b"] = _merge_cross_duplicates(
                    dup_b_tmp, pair_labels, bases_b, join_b)

    finally:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            executor.shutdown(wait=False)
        if dup_tmpdir:
            shutil.rmtree(dup_tmpdir, ignore_errors=True)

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


# ===========================================================================
# 第四部分: 跨目录重复路径分析工具 (与原 compare_files 同逻辑)
# ===========================================================================

def _write_paths_tmp(rel_paths, pair_index: int, tmpdir: str, scope: str) -> str:
    tmp_path = os.path.join(tmpdir, f"{scope}_{pair_index}.lst")
    with open(tmp_path, "w", encoding="utf-8", errors="surrogateescape",
              newline="\n") as f:
        for rel in sorted(rel_paths):
            f.write(f"{pair_index}\t{rel}\n")
    return tmp_path


def _merge_cross_duplicates(tmp_files: List[str], pair_labels: List[str],
                            bases: List[str], join_fn,
                            keep_limit: int = KEEP_LIMIT) -> Dict:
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
    scope: "a" 或 "b"
    """
    info = (report.get("duplicates") or {}).get(scope) or {}
    header = ["scope", "rel_path", "occurrences", "pair_label", "full_path"]

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([
            f"# duplicate paths (side {scope.upper()}) generated at "
            f"{datetime.datetime.now().isoformat(timespec='seconds')}"
        ])
        w.writerow([
            f"# total rel_paths: {info.get('total', 0)}, "
            f"listed rel_paths: {len(info.get('entries') or [])}, "
            f"truncated: {bool(info.get('truncated'))}"
        ])
        for p in report.get("pairs", []):
            w.writerow([
                f"# pair [{p['label']}] {p['side_a_dir']} <-> {p['side_b_dir']}"
            ])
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


def export_entries_csv(report: Dict, kinds: List[str], csv_path: str) -> int:
    """导出指定类别的明细到 CSV"""
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([
            f"# compare_dirs report generated at "
            f"{datetime.datetime.now().isoformat(timespec='seconds')}"
        ])
        w.writerow([f"# similarity_threshold: {report.get('threshold', '')}%"])
        w.writerow([f"# kinds: {', '.join(kinds)}"])
        for p in report.get("pairs", []):
            w.writerow([
                f"# pair [{p['label']}] ({p['side_type']}) "
                f"{p['side_a_dir']} <-> {p['side_b_dir']}"
            ])
        w.writerow([])
        w.writerow(CSV_HEADER)

        n = 0
        for kind in kinds:
            for e in report.get("entries", {}).get(kind, []):
                sec = e.get("secondary") or {}
                if sec:
                    sim_flag = "YES" if sec.get("similar") else "NO"
                    method = sec.get("method", "")
                    score = str(sec.get("score", ""))
                    note = sec.get("note", "")
                else:
                    sim_flag, method, score = "", "", ""
                    note = e.get("error", "")
                w.writerow([
                    e["label"], _STATUS_BY_KIND.get(kind, kind.upper()), e["rel"],
                    e["side_a"], e["side_b"], e["side_a_md5"], e["side_b_md5"],
                    method, score, sim_flag, note,
                ])
                n += 1
    return n


# ===========================================================================
# 第五部分: CLI 入口
# ===========================================================================

def main():
    parser = argparse.ArgumentParser(
        description="目录 vs 目录 多文件对比工具 (本地-本地 / 远程-远程)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 本地 vs 本地 (支持多对)
  python compare_dirs.py local-local \\
      --pair "D:\\prod|D:\\backup" \\
      --pair "D:\\data|E:\\data_copy"

  # 远程 vs 远程 (同一 SSH 主机上两个远程目录)
  python compare_dirs.py remote-remote \\
      --host 10.0.0.5 --user root --password xxx \\
      --pair "/data/releases|/data/backup/20261117" \\
      --pair "/etc|/etc_backup"
""",
    )

    # 子命令: local-local / remote-remote
    sub = parser.add_subparsers(dest="mode", required=True)

    # ---- 本地-本地 ----
    p_local = sub.add_parser("local-local", help="两个 Windows 本地目录对比")
    _add_pair_arg(p_local)

    # ---- 远程-远程 ----
    p_remote = sub.add_parser("remote-remote", help="同一 SSH 主机上两个 Linux 目录对比")
    p_remote.add_argument("--host", required=True, help="SSH 主机 IP / 域名")
    p_remote.add_argument("--port", type=int, default=22, help="SSH 端口 (默认 22)")
    p_remote.add_argument("--user", required=True, help="SSH 用户名")
    auth = p_remote.add_mutually_exclusive_group()
    auth.add_argument("--password", help="SSH 密码")
    auth.add_argument("--key-file", help="SSH 私钥路径")
    _add_pair_arg(p_remote)

    # ---- 公共参数 ----
    for p in (p_local, p_remote):
        p.add_argument("--threshold", type=float, default=90.0,
                       help="二次比对相似度阈值百分比 (默认 90)")
        p.add_argument("--hash-workers", type=int,
                       default=min(8, os.cpu_count() or 4),
                       help="本地 MD5 并行线程数 (默认 CPU 数,最多 8)")
        p.add_argument("--remote-jobs", type=int, default=4,
                       help="远程 md5sum 并发进程数 (默认 4)")
        p.add_argument("--output", "-o", default=None,
                       help="导出 CSV 报告路径")

    args = parser.parse_args()

    # ---- 解析 pairs ----
    pairs: List[Dict] = []
    stype = "local-local" if args.mode == "local-local" else "remote-remote"

    for spec in args.pair or []:
        if "|" not in spec:
            parser.error(f"--pair 格式应为 DIR_A|DIR_B,收到: {spec}")
        da, db = spec.split("|", 1)
        da, db = da.strip(), db.strip()
        if stype == "local-local":
            if not os.path.isdir(da):
                parser.error(f"本地目录 A 不存在: {da}")
            if not os.path.isdir(db):
                parser.error(f"本地目录 B 不存在: {db}")
        pairs.append(make_pair("", da, db, stype))

    if not pairs:
        parser.error("请用 --pair 至少指定一个目录对")

    # ---- SSH 连接 (仅 remote-remote) ----
    client = None
    if stype == "remote-remote":
        print(f"[1/2] 连接 {args.host}:{args.port} -> {args.user}",
              file=sys.stderr)
        client = build_ssh_client(
            host=args.host, port=args.port, username=args.user,
            password=args.password, key_file=args.key_file,
        )

    try:
        def progress(pct, text):
            print(f"  [{pct:3d}%] {text}", file=sys.stderr)

        def row(kind, entry):
            print(f"    {_STATUS_BY_KIND.get(kind, kind.upper()):11s} "
                  f"[{entry['label']}] {entry['rel']}", file=sys.stderr)

        print(f"[2/2] 开始对比 {len(pairs)} 个目录对", file=sys.stderr)
        report = compare_pairs(
            pairs,
            threshold=args.threshold,
            progress_cb=progress,
            row_cb=row,
            csv_path=args.output,
            hash_workers=args.hash_workers,
            remote_jobs=args.remote_jobs,
            ssh_client=client,
        )

        # ---- 汇总输出 ----
        print("\n" + "=" * 70)
        print("对比汇总")
        print("=" * 70)
        for p in report["pairs"]:
            print(f"  [{p['label']}] ({p['side_type']}) "
                  f"{p['side_a_dir']} <-> {p['side_b_dir']}")
            print(f"    side A {p['count_a']} / side B {p['count_b']} / "
                  f"同名 {p['common']}"
                  + (f"  ERROR: {p['error']}" if p["error"] else ""))

        c = report["counts"]
        print(f"\n  内容一致(MD5)={c['matched']}  相似={c['similar']}  "
              f"内容不同={c['differs']}  仅 A={c['only_a']}  仅 B={c['only_b']}")

        dup = report.get("duplicates") or {}
        for scope, name in (("a", "side A"), ("b", "side B")):
            info = dup.get(scope) or {}
            if info:
                extra = (" (明细超上限,导出 CSV 查看)"
                         if info.get("truncated") else "")
                print(f"  {name} 跨目录重复路径: {info.get('total', 0)} 条{extra}")

        if args.output:
            print(f"\n  CSV 报告: {os.path.abspath(args.output)}")
        if report.get("truncated"):
            print(f"  注意: 类别 {report['truncated']} 超过内存保留上限 "
                  f"{report['keep_limit']} 条,完整记录仅在 CSV 中")

    finally:
        if client:
            client.close()
            print("\nSSH 连接已关闭.", file=sys.stderr)


def _add_pair_arg(parser):
    parser.add_argument("--pair", action="append", default=[],
                        metavar="DIR_A|DIR_B",
                        help="目录对,可重复: \"D:\\prod|D:\\backup\" 或 "
                             "\"/data/releases|/data/backup\"")


if __name__ == "__main__":
    main()
