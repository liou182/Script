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
import codecs
import zlib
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
# 二次比对: 全量读取文件内容, 不设字节/字符上限
KEEP_LIMIT = 200000                      # 每类结果内存最多保留条数
MEM_BUDGET_BYTES = 512 * 1024 * 1024     # 二次比对全局内存预算(并发叠加保护)
TEXT_EXACT_CHARS = 60000                 # 小文本用精确 difflib 的阈值


# ---------------------------------------------------------------------------
# 扫描结果缓存: 同一 pair 在进程内复用扫描产物, 避免重复遍历大目录
# ---------------------------------------------------------------------------
# key 由 _pair_cache_key() 生成, value 分两种结构:
#   普通模式   -> ("normal", a_files, a_sizes, b_files, b_sizes)
#   分桶模式   -> ("bucket", tmpdir, a_paths, a_count, b_paths, b_count)
_SCAN_CACHE: Dict[str, Tuple] = {}
# 分桶模式里已缓存的 tmpdir 路径集合, finally 清理时要跳过
_BUCKET_TMPDIRS: set = set()


def _side_fingerprint(which: str, pair: Dict, client) -> str:
    """生成某侧的唯一指纹, 用于构造 pair 缓存 key.

    远程侧: host:port + dir; 本地侧: dir.
    不纳入 mtime/文件列表, 缓存默认"进程内目录未变化"——用户在 UI 上
    连续切换 compare_level 时, 目录几乎不可能变; 若需强制刷新可调用
    clear_scan_cache().
    """
    dir_path = pair[f"side_{which}_dir"]
    if _side_type_of(pair, which) == "remote":
        host = port = "?"
        try:
            t = client.get_transport()
            if t:
                host, port = t.getpeername()[:2]
        except Exception:
            pass
        return f"remote:{host}:{port}:{dir_path}"
    return f"local:{dir_path}"


def _pair_cache_key(pair: Dict, ssh_client=None) -> str:
    ca = _client_for(pair, "a", ssh_client)
    cb = _client_for(pair, "b", ssh_client)
    return _side_fingerprint("a", pair, ca) + "|" + _side_fingerprint("b", pair, cb)


def get_scan_cache(key: str):
    return _SCAN_CACHE.get(key)


def set_scan_cache(key: str, value: Tuple):
    _SCAN_CACHE[key] = value
    if value and value[0] == "bucket":
        _BUCKET_TMPDIRS.add(value[1])


def invalidate_scan_cache(key: str):
    """失效单个 pair 的缓存; 若为分桶模式, 同时清理临时目录."""
    v = _SCAN_CACHE.pop(key, None)
    if v and v[0] == "bucket":
        tmpdir = v[1]
        _BUCKET_TMPDIRS.discard(tmpdir)
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:
            pass


def clear_scan_cache():
    """清空全部缓存, 分桶模式相关临时目录一并清理."""
    for v in _SCAN_CACHE.values():
        if v and v[0] == "bucket":
            try:
                shutil.rmtree(v[1], ignore_errors=True)
            except Exception:
                pass
    _SCAN_CACHE.clear()
    _BUCKET_TMPDIRS.clear()


def scan_cache_stats() -> Dict[str, int]:
    n_bucket = sum(1 for v in _SCAN_CACHE.values() if v and v[0] == "bucket")
    return {"total": len(_SCAN_CACHE), "bucket": n_bucket,
            "normal": len(_SCAN_CACHE) - n_bucket}


class _MemGate:
    """加权内存预算闸门: 大文件比对按预计占用申请额度, 避免多线程叠加崩溃"""

    def __init__(self, budget: int):
        self.budget = max(1, int(budget))
        self.used = 0
        self._cv = threading.Condition()

    def acquire(self, need: int) -> int:
        need = max(1, min(int(need), self.budget))  # 单次不超过总预算, 避免互等
        with self._cv:
            while self.used + need > self.budget:
                self._cv.wait()
            self.used += need
        return need

    def release(self, need: int) -> None:
        with self._cv:
            self.used = max(0, self.used - int(need))
            self._cv.notify_all()


_MEM_GATE = _MemGate(MEM_BUDGET_BYTES)

# 亿级模式: 按路径哈希分桶落盘, 逐桶归并比对, 内存占用与文件总数解耦
BUCKET_COUNT = 256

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

def _iter_local_meta(local_dir: str):
    """递归扫描本地目录, 逐条产出 (相对路径, 大小)。使用 scandir 避免额外 stat。"""
    stack = [(local_dir, "")]
    while stack:
        abs_dir, rel_dir = stack.pop()
        try:
            it = os.scandir(abs_dir)
        except OSError:
            continue
        with it:
            for de in it:
                try:
                    if de.is_dir(follow_symlinks=False):
                        rel_sub = f"{rel_dir}{de.name}/" if rel_dir else f"{de.name}/"
                        stack.append((de.path, rel_sub))
                        continue
                    if not de.is_file(follow_symlinks=False):
                        continue        # 跳过符号链接/设备/管道, 避免环路
                    size = de.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                rel = f"{rel_dir}{de.name}" if rel_dir else de.name
                yield rel, size


def local_scan_dir_meta(local_dir: str) -> Tuple[Dict[str, str], Dict[str, int]]:
    """返回 ({rel: abs_path}, {rel: size})"""
    local_dir = os.path.abspath(local_dir)
    if not os.path.isdir(local_dir):
        raise FileNotFoundError(f"本地目录不存在: {local_dir}")

    files: Dict[str, str] = {}
    sizes: Dict[str, int] = {}
    for rel, size in _iter_local_meta(local_dir):
        files[rel] = os.path.join(local_dir, rel.replace("/", os.sep))
        sizes[rel] = size
    return files, sizes


def local_scan_dir(local_dir: str) -> Dict[str, str]:
    """递归扫描本地目录"""
    local_dir = os.path.abspath(local_dir)
    if not os.path.isdir(local_dir):
        raise FileNotFoundError(f"本地目录不存在: {local_dir}")

    result: Dict[str, str] = {}
    for rel, _size in _iter_local_meta(local_dir):
        result[rel] = os.path.join(local_dir, rel.replace("/", os.sep))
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


def _open_local_stream(file_path: str):
    """打开本地文件流(调用方负责 close)"""
    return open(file_path, "rb")


class _RemoteStream:
    """远程文件的只读流包装: 关闭时同时释放 SFTP 通道"""

    def __init__(self, client, remote_path: str):
        self._sftp = client.open_sftp()
        try:
            self._f = self._sftp.open(remote_path, "rb")
        except Exception:
            self._sftp.close()
            raise

    def read(self, n: int = -1) -> bytes:
        return self._f.read(n)

    def seek(self, offset: int, whence: int = 0):
        return self._f.seek(offset, whence)

    def tell(self):
        return self._f.tell()

    def close(self) -> None:
        try:
            self._f.close()
        finally:
            self._sftp.close()


def _open_side_stream(is_remote: bool, client, file_path: str):
    """返回该侧文件的流打开函数(惰性, 调用方负责 close)"""
    if is_remote:
        return lambda: _RemoteStream(client, file_path)
    return lambda: _open_local_stream(file_path)


# ---------------------------------------------------------------------------
# 远程 side
# ---------------------------------------------------------------------------

def build_ssh_client(host: str, port: int, username: str,
                     password: str = None, key_file: str = None,
                     timeout: int = 10):
    """支持密码 / 私钥 / 默认 key 三种认证"""
    import paramiko
    client = paramiko.SSHClient()
    # 优先复用本机已知主机指纹; 未知主机仍按原行为放行(不改变连接成功率)
    try:
        client.load_system_host_keys()
    except Exception:
        pass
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


def _remote_tmp_path(prefix: str = "cmp") -> str:
    """生成一个进程内唯一的远程临时文件路径(避免并发/同秒内碰撞)"""
    return (f"/tmp/.{prefix}_{os.getpid()}_{int(time.time())}_"
            f"{os.urandom(4).hex()}.lst")


def _remote_write_nul_list(client, items: List[str],
                           prefix: str = "cmp") -> str:
    """把字符串列表以 NUL 分隔写到远程临时文件, 返回临时路径"""
    tmp_path = _remote_tmp_path(prefix)
    sftp = client.open_sftp()
    try:
        with sftp.open(tmp_path, "wb") as f:
            buf = bytearray()
            for it in items:
                buf.extend(it.encode("utf-8", errors="surrogateescape"))
                buf.append(0)
                if len(buf) >= 4 * 1024 * 1024:
                    f.write(bytes(buf))
                    buf.clear()
            if buf:
                f.write(bytes(buf))
        try:
            sftp.chmod(tmp_path, 0o600)
        except Exception:
            pass
    finally:
        sftp.close()
    return tmp_path


def _remote_remove_tmp(client, *tmp_paths: str) -> None:
    """清理远程临时文件(失败静默, 不影响主流程)"""
    try:
        paths = " ".join(shlex.quote(p) for p in tmp_paths if p)
        if paths:
            client.exec_command(f'rm -f {paths}')
    except Exception:
        pass


def _remote_read_tmp_text(client, tmp_path: str,
                          max_bytes: int = 500 * 1024) -> str:
    """读取远程临时文件文本(失败返回空串, 不影响主流程)"""
    if not tmp_path:
        return ""
    try:
        sftp = client.open_sftp()
        try:
            with sftp.open(tmp_path, "rb") as f:
                data = f.read(max_bytes)
        finally:
            sftp.close()
        return data.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _remote_write_file_list(client, rel_paths: List[str]) -> str:
    """把相对路径列表以 NUL 分隔写到远程临时文件"""
    return _remote_write_nul_list(client, rel_paths, prefix="cmp_files")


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


def _iter_remote_meta(client, remote_dir: str, timeout: int = 3600):
    """流式产出 (相对路径, 大小), 不把整棵树读进内存"""
    cmd = f'find {shlex.quote(remote_dir)} -type f -printf "%P\\t%s\\n"'
    _stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    buf = b""
    while True:
        chunk = stdout.read(2 * 1024 * 1024)
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if not line:
                continue
            text = line.decode("utf-8", errors="surrogateescape")
            rel, _sep, size_s = text.rpartition("\t")
            if not rel:
                continue
            try:
                yield rel, int(size_s)
            except ValueError:
                continue
    if buf:
        text = buf.decode("utf-8", errors="surrogateescape")
        rel, _sep, size_s = text.rpartition("\t")
        if rel:
            try:
                yield rel, int(size_s)
            except ValueError:
                pass
    err = stderr.read().decode("utf-8", errors="replace").strip()
    if err and "No such file" not in err:
        print(f"[WARN] find stderr: {err.strip()}", file=sys.stderr)


def remote_scan_meta(client, remote_dir: str, timeout: int = 3600) -> Dict[str, int]:
    """一次 find 拿到远程目录下所有文件的 (相对路径 -> 大小)"""
    return dict(_iter_remote_meta(client, remote_dir, timeout))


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
    """
    批量删除远程路径。

    批量实现: 只上传一份 NUL 清单, 再由远端一次 xargs + rm -rf 执行。
    rm -rf 对文件和目录通用, 因此不再需要逐路径 remote_is_dir 探测,
    SSH 往返次数从"每文件 2 次"降为"上传 1 次 + 执行 1 次"。
    返回结构与逐文件版本保持一致: {"ok": [...], "fail": [...]}
    """
    ok: List[str] = []
    fail: List[str] = []
    total = len(paths)

    if not paths:
        return {"ok": ok, "fail": fail}

    list_tmp = ""
    err_tmp = ""
    try:
        list_tmp = _remote_write_nul_list(client, paths, "cmp_rm")
        err_tmp = _remote_tmp_path("cmp_rmerr")

        script = (
            'if rm -rf -- "$0"; then '
            'printf "OK\\000%s\\000" "$0"; '
            'else '
            'printf "FAIL\\000%s\\000" "$0"; '
            'fi'
        )
        cmd = (f'xargs -0 -a {shlex.quote(list_tmp)} -r -n 1 '
               f'sh -c {shlex.quote(script)} 2>>{shlex.quote(err_tmp)}')
        _stdin, out, _err = client.exec_command(cmd)

        done = 0
        buf = b""
        fields: deque = deque()
        while True:
            chunk = out.read(256 * 1024)
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                piece, buf = buf.split(b"\0", 1)
                fields.append(piece.decode("utf-8", errors="surrogateescape"))
            while len(fields) >= 2:
                status = fields.popleft()
                p = fields.popleft()
                if status == "OK":
                    ok.append(p)
                else:
                    fail.append(f"{p}  (删除失败)")
                done += 1
                if progress_cb:
                    try:
                        progress_cb(done, total, p, "del")
                    except Exception:
                        pass

        if fail:
            err_text = _remote_read_tmp_text(client, err_tmp)
            if err_text:
                # 附加到已有失败项, 避免多出一条无法对应路径的记录
                fail[-1] = f"{fail[-1]}  (远端错误: {err_text[:800]})"
    finally:
        _remote_remove_tmp(client, list_tmp, err_tmp)

    return {"ok": ok, "fail": fail}


def remote_move_list(client, items: List[Tuple[str, str]],
                     archive_root: str,
                     progress_cb=None) -> Dict[str, List[str]]:
    """
    把远程文件 mv 到 archive_root 下,保持相对路径不变。
    items = [(rel_path, src_abs_path), ...]

    批量实现: 本地先去重父目录, 上传两份 NUL 清单, 再由远端:
      1) 一次 xargs + mkdir -p 建好所有父目录(去重后)
      2) 一次 xargs + mv 循环搬移, 逐条以 NUL 分隔回传结果
    SSH 往返次数从"每文件 2 次"降为固定几次, 远端仍是本地 mv, 速度大幅提升。
    返回结构与逐文件版本保持一致: {"ok": [(src, dst)], "fail": [...]}
    """
    ok: List[Tuple[str, str]] = []
    fail: List[str] = []
    total = len(items)

    # 归档根必须先建好(空清单时也要保证归档根存在)
    _stdin, stdout, stderr = client.exec_command(
        f'mkdir -p {shlex.quote(archive_root)}')
    if stdout.channel.recv_exit_status() != 0:
        err = stderr.read().decode(errors="replace").strip()
        return {"ok": ok, "fail": [f"归档根创建失败: {err}"]}

    if not items:
        return {"ok": ok, "fail": fail}

    # 1) 本地整理: src/dst 交替清单 + 去重后的父目录清单
    pairs: List[str] = []
    parents: List[str] = []
    seen_parents = set()
    for rel, src_abs in items:
        dst_abs = posixpath.join(archive_root, rel)
        dst_parent = posixpath.dirname(dst_abs)
        pairs.append(src_abs)
        pairs.append(dst_abs)
        if dst_parent and dst_parent not in seen_parents:
            seen_parents.add(dst_parent)
            parents.append(dst_parent)

    parents_tmp = ""
    pairs_tmp = ""
    err_tmp = ""
    try:
        parents_tmp = _remote_write_nul_list(client, parents, "cmp_mkdir")
        pairs_tmp = _remote_write_nul_list(client, pairs, "cmp_mvpair")
        err_tmp = _remote_tmp_path("cmp_mverr")

        # 2) 一次往返内建好所有父目录(已去重, 分批避免命令行过长)
        if parents:
            _sin, pout, perr = client.exec_command(
                f'xargs -0 -a {shlex.quote(parents_tmp)} -r -n 300 '
                f'mkdir -p --')
            p_ec = pout.channel.recv_exit_status()
            if p_ec != 0:
                p_err = perr.read().decode(errors="replace").strip()
                fail.append(f"批量创建父目录失败 (exit={p_ec}) {p_err}")

        # 3) 一次往返内批量 mv, 逐条以 NUL 分隔回传 OK/FAIL
        script = (
            'if mv -f -- "$0" "$1"; then '
            'printf "OK\\000%s\\000%s\\000" "$0" "$1"; '
            'else '
            'printf "FAIL\\000%s\\000%s\\000" "$0" "$1"; '
            'fi'
        )
        cmd = (f'xargs -0 -a {shlex.quote(pairs_tmp)} -r -n 2 '
               f'sh -c {shlex.quote(script)} 2>>{shlex.quote(err_tmp)}')
        _sin, out, _err = client.exec_command(cmd)

        done = 0
        buf = b""
        fields: deque = deque()
        while True:
            chunk = out.read(256 * 1024)
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                piece, buf = buf.split(b"\0", 1)
                fields.append(piece.decode("utf-8", errors="surrogateescape"))
            while len(fields) >= 3:
                status = fields.popleft()
                src = fields.popleft()
                dst = fields.popleft()
                if status == "OK":
                    ok.append((src, dst))
                else:
                    fail.append(f"mv {src} -> {dst} 失败")
                done += 1
                if progress_cb:
                    try:
                        progress_cb(done, total, src, "mv")
                    except Exception:
                        pass

        if fail:
            err_text = _remote_read_tmp_text(client, err_tmp)
            if err_text:
                # 附加到已有失败项, 避免多出一条无法对应路径的记录
                fail[-1] = f"{fail[-1]}  (远端错误: {err_text[:800]})"
    finally:
        _remote_remove_tmp(client, parents_tmp, pairs_tmp, err_tmp)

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


def _counts_ratio(c1: Dict[bytes, int], c2: Dict[bytes, int]) -> float:
    """两个块哈希多重集的覆盖率相似度"""
    n1, n2 = sum(c1.values()), sum(c2.values())
    if not n1 and not n2:
        return 100.0
    if not n1 or not n2:
        return 0.0
    inter = sum(min(v, c2.get(h, 0)) for h, v in c1.items())
    return 200.0 * inter / (n1 + n2)


def _stream_signature(open_fn, size: int) -> Optional[Dict[bytes, int]]:
    """单侧流式摘要: 逐块读取并计算块哈希, 内存有界, 覆盖全文
    非 UTF-8 内容返回 None(按二进制处理)"""
    size = max(0, int(size))
    chunk = max(512, size // 100000)   # 自适应块大小, 摘要条目数有界
    step = max(1, chunk // 2)          # 半块重叠, 降低错位影响
    got = _MEM_GATE.acquire(32 * 1024 * 1024)
    counts: Dict[bytes, int] = {}
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        f = open_fn()
        try:
            buf = bytearray()
            while True:
                data = f.read(1 << 20)
                if not data:
                    break
                decoder.decode(data)   # 仅做编码校验, 不驻留文本
                buf.extend(data)
                while len(buf) >= chunk:
                    mv = memoryview(buf)[:chunk]
                    h = hashlib.blake2b(mv, digest_size=8).digest()
                    mv.release()
                    counts[h] = counts.get(h, 0) + 1
                    del buf[:step]
            if buf:
                h = hashlib.blake2b(bytes(buf), digest_size=8).digest()
                counts[h] = counts.get(h, 0) + 1
        finally:
            f.close()
    except UnicodeDecodeError:
        return None
    finally:
        _MEM_GATE.release(got)
    return counts


def _side_image_digest(open_fn, size: int):
    """单侧图片摘要: 只保留 64 位 dHash, 处理完立即释放图像
    图片不设大小限制, 全量解码; 内存由全局预算闸门串行化"""
    from PIL import Image
    f = open_fn()
    try:
        im = Image.open(f)
        w, h = im.size
    finally:
        f.close()
    est = max(64 * 1024 * 1024, w * h * 5)  # 原图解码 + 灰度副本估算
    got = _MEM_GATE.acquire(est)
    try:
        f = open_fn()
        try:
            im = Image.open(f)
            digest = _dhash(im)
            return digest, f"{im.width}x{im.height}"
        finally:
            f.close()
    finally:
        _MEM_GATE.release(got)


def _read_exact(open_fn) -> bytes:
    f = open_fn()
    try:
        return f.read()
    finally:
        f.close()


def _text_similarity(a_bytes: bytes, b_bytes: bytes) -> Optional[Dict]:
    try:
        t1 = a_bytes.decode("utf-8")
        t2 = b_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None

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
    a_open: Callable[[], object],
    b_open: Callable[[], object],
    a_size: int = 0,
    b_size: int = 0,
    threshold: float = 90.0,
) -> Dict:
    """
    MD5 不一致时的二次比对(全量内容, 不设大小上限)。

    a_open / b_open: 惰性返回二进制流的函数(本地文件或远程 SFTP 流),
    一次只处理一侧, 处理完立即关闭, 避免两侧文件同时驻留内存。

    返回 {"method","score","similar","note"}
    """
    a_size = max(0, int(a_size or 0))
    b_size = max(0, int(b_size or 0))
    try:
        if not a_size and not b_size:
            return {"method": "none", "score": 100.0, "similar": True,
                    "note": "两边都是空文件"}

        result = None
        image_error = ""
        if ext in IMAGE_EXTS:
            try:
                h1, wh1 = _side_image_digest(a_open, a_size)
                h2, wh2 = _side_image_digest(b_open, b_size)
                dist = bin(h1 ^ h2).count("1")
                score = (64 - dist) / 64 * 100.0
                result = {
                    "method": "image-dHash",
                    "score": round(score, 1),
                    "note": f"{wh1} vs {wh2}, 汉明距离 {dist}/64",
                }
            except Exception as e:
                image_error = f"图片相似度计算失败: {type(e).__name__}: {e}"

        if result is None:
            if a_size + b_size <= TEXT_EXACT_CHARS:
                got = _MEM_GATE.acquire(a_size + b_size + 1024 * 1024)
                try:
                    a_bytes = _read_exact(a_open)
                    b_bytes = _read_exact(b_open)
                finally:
                    _MEM_GATE.release(got)
                result = _text_similarity(a_bytes, b_bytes)
            else:
                # 大文本: 两侧依次流式摘要, 不保存全文
                c1 = _stream_signature(a_open, a_size)
                c2 = _stream_signature(b_open, b_size)
                if c1 is not None and c2 is not None:
                    result = {
                        "method": "text-chunk",
                        "score": round(_counts_ratio(c1, c2), 1),
                        "note": f"对比 {a_size} / {b_size} 字节",
                    }

        if result is None:
            return {"method": "none", "score": 0.0, "similar": False,
                    "note": image_error or "二进制文件,无可用二次比对方式"}

        result["similar"] = result["score"] >= threshold
        return result
    except Exception as e:
        return {"method": "none", "score": 0.0, "similar": False,
                "note": f"读取失败: {e}"}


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


def _client_for(pair: Dict, which: str, default):
    """取某侧的 SSH client: 优先 pair 上挂的 client_a/client_b, 否则回退全局默认.

    同主机 remote-remote 模式不传 client_a/client_b, 两侧都回退到 default,
    行为与历史完全一致; 跨服务器模式分别挂两个 client, 实现两侧不同主机.
    """
    return pair.get(f"client_{which}") or default


def _join_path(pair: Dict, which: str, base: str, rel: str) -> str:
    which_type = _side_type_of(pair, which)
    if which_type == "local":
        return os.path.join(base, rel.replace("/", os.sep))
    else:
        return posixpath.join(base, rel)


# ===========================================================================
# 第三部分-B: 亿级模式 —— 按路径哈希分桶落盘, 逐桶归并比对
#   内存占用只与「单桶文件数」相关(约 总数/256), 与总文件数解耦
# ===========================================================================

def _bucket_no(rel: str, buckets: int) -> int:
    return zlib.crc32(rel.encode("utf-8", errors="surrogateescape")) % buckets


def _write_side_buckets(items, out_dir: str, prefix: str,
                        buckets: int = BUCKET_COUNT) -> Tuple[List[str], int]:
    """把 (rel, size) 流写进 buckets 个文件, 返回 (文件路径列表, 总数)"""
    paths = [os.path.join(out_dir, f"{prefix}_{i:03d}.dat")
             for i in range(buckets)]
    handles = [
        open(p, "w", encoding="utf-8", errors="surrogateescape",
             newline="\n", buffering=64 * 1024)
        for p in paths
    ]
    count = 0
    try:
        for rel, size in items:
            handles[_bucket_no(rel, buckets)].write(f"{size}\t{rel}\n")
            count += 1
    finally:
        for h in handles:
            h.close()
    return paths, count


def _load_bucket(path: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        for line in f:
            if not line:
                continue
            size_s, _sep, rel = line.rstrip("\n").partition("\t")
            if not rel:
                continue
            try:
                out[rel] = int(size_s)
            except ValueError:
                continue
    return out


def _skip_done(store, pair_idx: int, rels: List[str],
               chunk: int = 50000) -> List[str]:
    """从已排序的 rel 列表中剔除断点库中已完成的项(分块查询, 控制内存)"""
    if not rels or store is None:
        return rels
    out: List[str] = []
    total = len(rels)
    for i in range(0, total, chunk):
        part = rels[i:i + chunk]
        done = store.done_in_range(pair_idx, part[0], part[-1])
        if done:
            out.extend(r for r in part if r not in done)
        else:
            out.extend(part)
    return out


def _remote_md5_via_sftp(client, abs_path: str) -> str:
    h = hashlib.md5()
    sftp = client.open_sftp()
    try:
        with sftp.open(abs_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
    finally:
        sftp.close()
    return h.hexdigest()


def _hash_local_chunked(items: List[Tuple[str, str]],
                        executor: ThreadPoolExecutor,
                        chunk_size: int = 2000) -> Dict[str, str]:
    """items: [(rel, abs_path)], 分批提交线程池, 避免一次生成百万个 Future"""
    out: Dict[str, str] = {}
    for start in range(0, len(items), chunk_size):
        batch = items[start:start + chunk_size]
        paths = [p for _rel, p in batch]
        try:
            for (rel, _p), digest in zip(batch, executor.map(local_md5, paths)):
                out[rel] = digest
        except Exception:
            for rel, p in batch:
                try:
                    out[rel] = local_md5(p)
                except Exception:
                    out[rel] = ""
    return out


def compare_pair_external(
    pair: Dict, pi: int, info: Dict,
    emit, prog,
    threshold: float = 90.0,
    hash_workers: int = 4,
    remote_jobs: int = 4,
    ssh_client=None,
    stop_flag: Optional[threading.Event] = None,
    buckets: int = BUCKET_COUNT,
    compare_level: str = "sim",
    base_pct: float = 0.0,
    span_pct: float = 100.0,
) -> None:
    """亿级模式单目录对比: 分桶扫描 -> 逐桶归并 -> 只对同尺寸文件算哈希"""
    label = pair["label"]
    a_dir, b_dir = pair["side_a_dir"], pair["side_b_dir"]
    a_remote = _side_type_of(pair, "a") == "remote"
    b_remote = _side_type_of(pair, "b") == "remote"
    # 跨服务器: 两侧可能是不同主机的 client
    ca = _client_for(pair, "a", ssh_client)
    cb = _client_for(pair, "b", ssh_client)

    ck = _pair_cache_key(pair, ssh_client)
    cached = get_scan_cache(ck)
    use_cache = bool(cached and cached[0] == "bucket")

    if use_cache:
        # 命中缓存: 直接复用上次扫好的桶文件, 跳过目录遍历
        _, tmpdir, a_paths, a_count, b_paths, b_count = cached
    else:
        tmpdir = tempfile.mkdtemp(prefix="cmp_ext_")
    executor = ThreadPoolExecutor(max_workers=max(1, int(hash_workers)))

    try:
        if not use_cache:
            # ---- 扫描 + 分桶 (流式, 内存 O(1)) ----
            prog(base_pct + span_pct * 0.02,
                 f"[分桶模式] 扫描 side A: {label}")
            if a_remote:
                if not remote_is_dir(ca, a_dir):
                    raise FileNotFoundError(f"远程 side A 目录不存在: {a_dir}")
                a_items = _iter_remote_meta(ca, a_dir)
            else:
                adir_abs = os.path.abspath(a_dir)
                if not os.path.isdir(adir_abs):
                    raise FileNotFoundError(f"本地目录不存在: {a_dir}")
                a_items = _iter_local_meta(adir_abs)
            a_paths, a_count = _write_side_buckets(a_items, tmpdir, "a", buckets)

            if stop_flag and stop_flag.is_set():
                return

            prog(base_pct + span_pct * 0.12,
                 f"[分桶模式] 扫描 side B: {label}")
            if b_remote:
                if not remote_is_dir(cb, b_dir):
                    raise FileNotFoundError(f"远程 side B 目录不存在: {b_dir}")
                b_items = _iter_remote_meta(cb, b_dir)
            else:
                bdir_abs = os.path.abspath(b_dir)
                if not os.path.isdir(bdir_abs):
                    raise FileNotFoundError(f"本地目录不存在: {b_dir}")
                b_items = _iter_local_meta(bdir_abs)
            b_paths, b_count = _write_side_buckets(b_items, tmpdir, "b", buckets)

            # 扫描成功 → 写入缓存
            set_scan_cache(ck, ("bucket", tmpdir, a_paths, a_count, b_paths, b_count))
        else:
            # 命中缓存: 只更新进度条, 不做目录遍历
            prog(base_pct + span_pct * 0.08,
                 f"[分桶模式] 命中扫描缓存 (跳过遍历): {label}")

        info["count_a"] = a_count
        info["count_b"] = b_count

        # ---- 逐桶归并 ----
        for bi in range(buckets):
            if stop_flag and stop_flag.is_set():
                return
            a_map = _load_bucket(a_paths[bi])
            b_map = _load_bucket(b_paths[bi])
            if not a_map and not b_map:
                continue

            a_keys, b_keys = set(a_map), set(b_map)
            for rel in sorted(a_keys - b_keys):
                emit("only_a", {
                    "pair": pi, "label": label, "rel": rel,
                    "side_a": _join_path(pair, "a", a_dir, rel), "side_b": "",
                    "side_a_md5": "", "side_b_md5": "",
                    "secondary": None, "error": "",
                })
            for rel in sorted(b_keys - a_keys):
                emit("only_b", {
                    "pair": pi, "label": label, "rel": rel,
                    "side_a": "", "side_b": _join_path(pair, "b", b_dir, rel),
                    "side_a_md5": "", "side_b_md5": "",
                    "secondary": None, "error": "",
                })

            common = a_keys & b_keys
            info["common"] += len(common)

            # ---- 仅按路径名: 不读文件内容, 公有直接归 matched ----
            if compare_level == "path":
                for rel in sorted(common):
                    emit("matched", {
                        "pair": pi, "label": label, "rel": rel,
                        "side_a": _join_path(pair, "a", a_dir, rel),
                        "side_b": _join_path(pair, "b", b_dir, rel),
                        "side_a_md5": "", "side_b_md5": "",
                        "secondary": {
                            "similar": True, "method": "path-only",
                            "score": "", "note": "仅按路径名匹配",
                        },
                        "error": "",
                    })
                prog(base_pct + span_pct * (0.12 + 0.88 * (bi + 1) / buckets),
                     f"[分桶模式] {bi + 1}/{buckets} 桶完成 ({label})")
                continue

            # 尺寸预筛: 大小不同 -> 内容必然不同, 跳过哈希
            # 注意: 图片即使尺寸不同也可能视觉相似, 不做尺寸预筛, 强制走 MD5 + 图片相似度
            same_size: List[str] = []
            for rel in common:
                ext = os.path.splitext(rel)[1].lower()
                if ext in IMAGE_EXTS:
                    same_size.append(rel)
                elif a_map[rel] == b_map[rel]:
                    same_size.append(rel)
                else:
                    emit("differs", {
                        "pair": pi, "label": label, "rel": rel,
                        "side_a": _join_path(pair, "a", a_dir, rel),
                        "side_b": _join_path(pair, "b", b_dir, rel),
                        "side_a_md5": "", "side_b_md5": "",
                        "secondary": {
                            "similar": False, "method": "size-check",
                            "score": "", "note": f"{a_map[rel]} != {b_map[rel]}",
                        },
                        "error": "",
                    })
            if not same_size:
                prog(base_pct + span_pct * (0.12 + 0.88 * (bi + 1) / buckets),
                     f"[分桶模式] {bi + 1}/{buckets} 桶完成 ({label})")
                continue

            # ---- 计算两侧 MD5 (只对同尺寸候选) ----
            a_md5: Dict[str, str] = {}
            b_md5: Dict[str, str] = {}
            if a_remote:
                try:
                    a_md5 = remote_md5_map(
                        ca, a_dir, rel_paths=same_size, jobs=remote_jobs)
                except Exception:
                    a_md5 = {}
            else:
                a_md5 = _hash_local_chunked(
                    [(r, _join_path(pair, "a", a_dir, r)) for r in same_size],
                    executor)

            if b_remote:
                try:
                    b_md5 = remote_md5_map(
                        cb, b_dir, rel_paths=same_size, jobs=remote_jobs)
                except Exception:
                    b_md5 = {}
            else:
                b_md5 = _hash_local_chunked(
                    [(r, _join_path(pair, "b", b_dir, r)) for r in same_size],
                    executor)

            # ---- 判定 ----
            for rel in same_size:
                if stop_flag and stop_flag.is_set():
                    return
                a_abs = _join_path(pair, "a", a_dir, rel)
                b_abs = _join_path(pair, "b", b_dir, rel)
                am = a_md5.get(rel, "")
                bm = b_md5.get(rel, "")

                if not am:
                    try:
                        am = _remote_md5_via_sftp(ca, a_abs) if a_remote \
                            else local_md5(a_abs)
                    except Exception as e:
                        emit("differs", {
                            "pair": pi, "label": label, "rel": rel,
                            "side_a": a_abs, "side_b": b_abs,
                            "side_a_md5": "", "side_b_md5": "",
                            "secondary": None, "error": f"side A 读取失败: {e}",
                        })
                        continue
                if not bm:
                    try:
                        bm = _remote_md5_via_sftp(cb, b_abs) if b_remote \
                            else local_md5(b_abs)
                    except Exception as e:
                        emit("differs", {
                            "pair": pi, "label": label, "rel": rel,
                            "side_a": a_abs, "side_b": b_abs,
                            "side_a_md5": am, "side_b_md5": "",
                            "secondary": None, "error": f"side B 读取失败: {e}",
                        })
                        continue

                entry = {
                    "pair": pi, "label": label, "rel": rel,
                    "side_a": a_abs, "side_b": b_abs,
                    "side_a_md5": am, "side_b_md5": bm,
                    "secondary": None, "error": "",
                }

                if am == bm:
                    emit("matched", entry)
                    continue

                # md5 层级: MD5 不同直接判 differs, 不做相似度
                if compare_level == "md5":
                    entry["secondary"] = {
                        "similar": False, "method": "md5",
                        "score": "", "note": "MD5 不同",
                    }
                    emit("differs", entry)
                    continue

                ext = os.path.splitext(rel)[1].lower()
                # 全量比对: 单侧流式处理, 内存由全局预算闸门控制
                a_open = _open_side_stream(a_remote, ca, a_abs)
                b_open = _open_side_stream(b_remote, cb, b_abs)
                sec = secondary_compare(ext, a_open, b_open,
                                        a_map.get(rel, 0), b_map.get(rel, 0),
                                        threshold)
                entry["secondary"] = sec
                emit("similar" if sec["similar"] else "differs", entry)

            prog(base_pct + span_pct * (0.12 + 0.88 * (bi + 1) / buckets),
                 f"[分桶模式] {bi + 1}/{buckets} 桶完成 ({label})")

    finally:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            executor.shutdown(wait=False)
        # 缓存的桶目录保留给下次复用; 非缓存才清理
        if not use_cache:
            shutil.rmtree(tmpdir, ignore_errors=True)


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
    external_mode: bool = False,      # 亿级模式: 分桶落盘, 内存不随文件数增长
    bucket_count: int = BUCKET_COUNT,
    compare_level: str = "sim",   # 对比层级: path(仅路径名) < md5(路径+MD5) < sim(路径+MD5+相似度)
    session=None,             # SessionStore: 传入则记录断点并跳过已完成比对项
    session_progress_cb: Optional[Callable[[int], None]] = None,
    csv_append: bool = False,  # 断点续跑时追加写 CSV
    result_store=None,         # ResultStore: 传入则全量持久化明细(不受内存上限)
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
        if external_mode:
            if log_cb:
                log_cb("ℹ 分桶模式下跳过「跨目录重复路径」分析(该分析需要全量路径常驻)")
        else:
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
        if csv_append and os.path.exists(csv_path) and os.path.getsize(csv_path) > 0:
            # 断点续跑: 追加写入, 不重复表头
            csv_file = open(csv_path, "a", newline="", encoding="utf-8")
            csv_writer = csv.writer(csv_file)
        else:
            csv_file = open(csv_path, "w", newline="", encoding="utf-8-sig")
            csv_writer = csv.writer(csv_file)
            csv_writer.writerow([
                f"# compare_dirs report generated at "
                f"{datetime.datetime.now().isoformat(timespec='seconds')}"
            ])
            csv_writer.writerow([f"# similarity_threshold: {threshold}%"])
            csv_writer.writerow([f"# compare_level: {compare_level}"])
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
        if session is not None:
            # 记录断点: 该 rel 已完成比对, 续跑时不再重复处理
            try:
                session.mark_done(pi, entry["rel"])
            except Exception:
                pass
        if result_store is not None:
            # 全量持久化明细, 操作/导出不再受内存保留上限限制
            try:
                result_store.add(kind, entry)
            except Exception:
                pass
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

    # 远程 side 必须有可用 client: 每侧优先用 pair 挂的 client_a/client_b,
    # 否则回退全局 ssh_client (同主机 remote-remote 两侧共用同一个 client)
    for _p in pairs:
        for _w in ("a", "b"):
            if _is_remote(_p, _w) and (_p.get(f"client_{_w}") or ssh_client) is None:
                raise ValueError(
                    f"远程侧 {_w.upper()} 需要 SSH client "
                    f"(传入 ssh_client 或在 pair 上挂 client_{_w})")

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

            # 跨服务器: 每侧可取不同主机的 client (回退全局 ssh_client)
            ca = _client_for(pair, "a", ssh_client)
            cb = _client_for(pair, "b", ssh_client)

            prog(pair_base, f"扫描目录对 {pi + 1}/{npairs}: {label}")

            # ---- 亿级模式: 分桶落盘比对 ----
            if external_mode:
                if log_cb:
                    log_cb(f"ℹ [{label}] 启用分桶模式 (单桶内存 ≈ 总数/{bucket_count})")
                try:
                    compare_pair_external(
                        pair, pi, info, emit, prog,
                        threshold=threshold, hash_workers=hash_workers,
                        remote_jobs=remote_jobs, ssh_client=ssh_client,
                        stop_flag=stop_flag, buckets=bucket_count,
                        compare_level=compare_level,
                        base_pct=pair_base, span_pct=pair_span)
                except Exception as e:
                    msg = f"⚠ [{label}] 分桶对比失败: {e}"
                    info["error"] = msg
                    if log_cb:
                        log_cb(msg)
                prog(pair_base + pair_span, f"{label} 完成")
                continue

            # ---- 普通模式扫描 (带缓存) ----
            ck = _pair_cache_key(pair, ssh_client)
            cached = get_scan_cache(ck)
            a_files = a_sizes = b_files = b_sizes = None

            if cached and cached[0] == "normal":
                # 命中缓存, 直接用上次扫好的文件列表
                _, a_files, a_sizes, b_files, b_sizes = cached
                prog(pair_base + pair_span * 0.02,
                     f"命中扫描缓存 (跳过遍历): {label}")
                if log_cb:
                    log_cb(f"⚡ [{label}] 复用扫描缓存 ({len(a_files)}+{len(b_files)} 文件)")
            else:
                # ---- 扫描 side A ----
                try:
                    a_dir = pair["side_a_dir"]
                    if _side_type_of(pair, "a") == "local":
                        a_files, a_sizes = local_scan_dir_meta(a_dir)
                    else:
                        if not remote_is_dir(ca, a_dir):
                            msg = f"⚠ [{label}] 远程 side A 目录不存在: {a_dir}"
                            info["error"] = msg
                            if log_cb: log_cb(msg)
                            continue
                        a_sizes = remote_scan_meta(ca, a_dir)
                        a_files = {rel: posixpath.join(a_dir, rel) for rel in a_sizes}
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
                        b_files, b_sizes = local_scan_dir_meta(b_dir)
                    else:
                        if not remote_is_dir(cb, b_dir):
                            msg = f"⚠ [{label}] 远程 side B 目录不存在: {b_dir}"
                            info["error"] = msg
                            if log_cb: log_cb(msg)
                            continue
                        b_sizes = remote_scan_meta(cb, b_dir)
                        b_files = {rel: posixpath.join(b_dir, rel) for rel in b_sizes}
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

                # 扫描成功 → 写入缓存
                set_scan_cache(ck, ("normal", a_files, a_sizes, b_files, b_sizes))
                if log_cb:
                    log_cb(f"💾 [{label}] 扫描结果已缓存")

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

            # ---- 断点续扫: 跳过已完成的 rel (统计仍按全量) ----
            if session is not None:
                n0 = len(only_a) + len(only_b) + len(common)
                only_a = _skip_done(session, pi, only_a)
                only_b = _skip_done(session, pi, only_b)
                common = _skip_done(session, pi, common)
                skipped = n0 - (len(only_a) + len(only_b) + len(common))
                if skipped:
                    if log_cb:
                        log_cb(f"↻ [{label}] 断点续扫: 已完成 {skipped} 项, "
                               f"剩余 {n0 - skipped} 项")
                    if session_progress_cb:
                        try:
                            session_progress_cb(session.done_count())
                        except Exception:
                            pass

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

            # ---- 仅按路径名: 不读文件内容, 公有直接归 matched ----
            if compare_level == "path":
                for rel in common:
                    emit("matched", {
                        "pair": pi, "label": label, "rel": rel,
                        "side_a": a_files[rel], "side_b": b_files[rel],
                        "side_a_md5": "", "side_b_md5": "",
                        "secondary": {
                            "similar": True, "method": "path-only",
                            "score": "", "note": "仅按路径名匹配",
                        },
                        "error": "",
                    })
                prog(pair_base + pair_span, f"{label} 完成 (仅按路径名)")
                continue

            # ---- 尺寸预筛: 大小不同 -> 内容必然不同(跳过 MD5) ----
            # 注意: 图片即使尺寸不同也可能视觉相似, 不做尺寸预筛, 强制走 MD5 + 图片相似度
            same_size_common: List[str] = []
            for rel in common:
                ext = os.path.splitext(rel)[1].lower()
                if ext in IMAGE_EXTS:
                    same_size_common.append(rel)
                elif a_sizes.get(rel, -1) == b_sizes.get(rel, -1):
                    same_size_common.append(rel)
                else:
                    emit("differs", {
                        "pair": pi, "label": label, "rel": rel,
                        "side_a": a_files[rel], "side_b": b_files[rel],
                        "side_a_md5": "", "side_b_md5": "",
                        "secondary": {
                            "similar": False, "method": "size-check",
                            "score": "",
                            "note": f"{a_sizes.get(rel, -1)} != {b_sizes.get(rel, -1)}",
                        },
                        "error": "",
                    })
            common = same_size_common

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
                        ca, a_dir, rel_paths=common, jobs=remote_jobs)
                except Exception as e:
                    info["error"] = f"side A 远程 MD5 批量失败: {e}"
                    a_md5_map = {}

            # side B 的 MD5
            if _side_type_of(pair, "b") == "local":
                b_md5_map: Dict[str, str] = {}
            else:
                try:
                    b_md5_map = remote_md5_map(
                        cb, b_dir, rel_paths=common, jobs=remote_jobs)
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
                elif compare_level == "md5":
                    # md5 层级: MD5 不同直接判 differs, 不做相似度
                    entry["secondary"] = {
                        "similar": False, "method": "md5",
                        "score": "", "note": "MD5 不同",
                    }
                    emit("differs", entry)
                else:
                    # 全量比对: 单侧流式处理, 内存由全局预算闸门控制
                    a_open = _open_side_stream(a_is_remote, ca, a_abs)
                    b_open = _open_side_stream(b_is_remote, cb, b_abs)
                    sec = secondary_compare(
                        ext, a_open, b_open,
                        a_sizes.get(rel, 0), b_sizes.get(rel, 0), threshold)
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
                            sftp = ca.open_sftp()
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
                            sftp = cb.open_sftp()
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
                remote_client = ca if remote_side_a else cb

                def _remote_md5(abs_path: str, md5_map: Dict[str, str],
                                rel_key: str) -> str:
                    md5 = md5_map.get(rel_key, "")
                    if md5:
                        return md5
                    h = hashlib.md5()
                    sftp = remote_client.open_sftp()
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
            if session is not None:
                session.flush_done()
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
                    dup_a_tmp, pair_labels, bases_a, join_a,
                    result_store=result_store, scope="a")

            if len(dup_b_tmp) >= 2:
                bases_b = [p["side_b_dir"] for p in pairs]
                join_b = (
                    (lambda base, rel: os.path.join(base, rel.replace("/", os.sep)))
                    if _side_type_of(pairs[0], "b") == "local"
                    else (lambda base, rel: posixpath.join(base, rel))
                )
                duplicates["b"] = _merge_cross_duplicates(
                    dup_b_tmp, pair_labels, bases_b, join_b,
                    result_store=result_store, scope="b")

    finally:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            executor.shutdown(wait=False)
        if dup_tmpdir:
            shutil.rmtree(dup_tmpdir, ignore_errors=True)
        if result_store is not None:
            try:
                result_store.flush()
            except Exception:
                pass

    stopped = bool(stop_flag and stop_flag.is_set())
    counts = dict(counters)
    if not stopped:
        prog(100, "对比完成")

    csv_flush()
    if csv_file:
        csv_file.close()
    if session is not None:
        try:
            session.flush_done()
            session.set_meta({
                "finished": "0" if stopped else "1",
                "last_update": datetime.datetime.now().isoformat(
                    timespec="seconds"),
            })
        except Exception:
            pass

    return {
        "pairs": pair_infos,
        "entries": entries,
        "counts": counts,
        "truncated": sorted(truncated),
        "keep_limit": KEEP_LIMIT,
        "threshold": threshold,
        "compare_level": compare_level,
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
                            keep_limit: int = KEEP_LIMIT,
                            result_store=None, scope: str = "") -> Dict:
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
        entry = {
            "rel": rel,
            "pairs": idxs,
            "labels": [pair_labels[i] if i < len(pair_labels) else str(i)
                       for i in idxs],
            "paths": [join_fn(bases[i], rel) for i in idxs],
        }
        if result_store is not None:
            # 全量落盘: 重复路径导出不受内存保留上限影响
            try:
                result_store.add_dup(scope, entry)
            except Exception:
                pass
        if len(entries) < keep_limit:
            entries.append(entry)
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
        w.writerow([f"# compare_level: {report.get('compare_level', '')}"])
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
        p.add_argument("--compare-level", default="sim",
                       choices=["path", "md5", "sim"],
                       help="对比层级(递进): path=仅路径名, md5=路径+MD5, "
                            "sim=路径+MD5+相似度 (默认 sim)")
        p.add_argument("--hash-workers", type=int,
                       default=min(8, os.cpu_count() or 4),
                       help="本地 MD5 并行线程数 (默认 CPU 数,最多 8)")
        p.add_argument("--remote-jobs", type=int, default=4,
                       help="远程 md5sum 并发进程数 (默认 4)")
        p.add_argument("--output", "-o", default=None,
                       help="导出 CSV 报告路径")
        p.add_argument("--external", action="store_true",
                       help="亿级模式: 路径分桶落盘, 内存不随文件数增长(千万级以上建议开启)")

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
            external_mode=args.external,
            compare_level=args.compare_level,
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
