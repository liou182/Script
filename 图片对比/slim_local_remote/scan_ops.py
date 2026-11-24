#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
精简版核心：
  1) 本地-远程 仅按相对路径 + 文件名判定公有/独有
  2) 对 "公有" 集合执行 删除 / 剪切(归档) 操作
  3) 不复用 compare_dirs.py, 零 MD5 / 零二次相似度 / 零分桶

  依赖: paramiko
"""

import os
import sys
import shlex
import shutil
import posixpath
from typing import Dict, List, Tuple, Optional, Callable


# ---------------------------------------------------------------------------
# SSH 连接
# ---------------------------------------------------------------------------

def build_ssh_client(host: str, port: int, username: str,
                     password: Optional[str] = None,
                     key_file: Optional[str] = None,
                     timeout: int = 10):
    """支持密码 / 私钥 / 本机默认 key 三种认证"""
    import paramiko
    client = paramiko.SSHClient()
    try:
        client.load_system_host_keys()
    except Exception:
        pass
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    kwargs = dict(hostname=host, port=int(port), username=username, timeout=timeout)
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


# ---------------------------------------------------------------------------
# 扫描两侧 → 相对路径集合
# ---------------------------------------------------------------------------

def scan_local(local_dir: str, progress_cb: Optional[Callable[[int, int, str], None]] = None) -> List[str]:
    """递归列出本地目录下所有文件的 POSIX 风格相对路径"""
    local_dir = os.path.abspath(local_dir)
    results: List[str] = []
    for root, _dirs, files in os.walk(local_dir):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, local_dir).replace(os.sep, "/")
            results.append(rel)
    results.sort()
    if progress_cb:
        try:
            progress_cb(len(results), len(results), "scan-local")
        except Exception:
            pass
    return results


def scan_remote(client, remote_dir: str, timeout: int = 1800) -> List[str]:
    """通过 find 递归列出远程目录下所有文件的相对路径"""
    cmd = f'find {shlex.quote(remote_dir)} -type f -printf "%P\\n"'
    _stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", errors="replace")
    err = stderr.read().decode("utf-8", errors="replace")
    if err.strip() and "No such file" not in err:
        print(f"[WARN] find stderr: {err.strip()}", file=sys.stderr)
    items = [line.strip() for line in out.splitlines() if line.strip()]
    items.sort()
    return items


# ---------------------------------------------------------------------------
# 集合判定
# ---------------------------------------------------------------------------

def classify(local_list: List[str], remote_list: List[str]) -> Dict[str, List[str]]:
    """
    三分类:
      common     - 两侧都有
      only_local - 仅本地有
      only_remote - 仅远程有
    列表顺序保持按路径字典序稳定输出, 方便 UI 逐行展示。
    """
    local_set = set(local_list)
    remote_set = set(remote_list)
    common     = sorted(local_set & remote_set)
    only_local = sorted(local_set - remote_set)
    only_remote = sorted(remote_set - local_set)
    return {
        "common":      common,
        "only_local":  only_local,
        "only_remote": only_remote,
    }


# ---------------------------------------------------------------------------
# 本地操作 (文件/目录都支持)
# ---------------------------------------------------------------------------

def local_delete(base_dir: str, rel_paths: List[str],
                 progress_cb: Optional[Callable[[int, int, str, str], None]] = None
                 ) -> Tuple[List[str], List[str]]:
    """删除 base_dir 下指定相对路径 (文件或目录)。返回 (ok, fail)"""
    ok: List[str] = []
    fail: List[str] = []
    total = len(rel_paths)
    base_dir = os.path.abspath(base_dir)

    for idx, rel in enumerate(rel_paths, 1):
        abs_path = os.path.join(base_dir, rel.replace("/", os.sep))
        try:
            if os.path.isdir(abs_path):
                shutil.rmtree(abs_path, ignore_errors=False)
            elif os.path.exists(abs_path):
                os.remove(abs_path)
            else:
                fail.append(f"{rel}  (路径不存在)")
                if progress_cb:
                    progress_cb(idx, total, rel, "del")
                continue
            ok.append(rel)
        except Exception as e:
            fail.append(f"{rel}  ({e})")
        if progress_cb:
            progress_cb(idx, total, rel, "del")
    return ok, fail


def local_move_to_archive(base_dir: str, archive_root: str,
                          rel_paths: List[str],
                          progress_cb: Optional[Callable[[int, int, str, str], None]] = None
                          ) -> Tuple[List[Tuple[str, str]], List[str]]:
    """
    把 base_dir 下的 rel_paths 剪切到 archive_root 下, 保留相对路径结构。
    返回 (ok [(rel_src, abs_dst)], fail [error strings])
    """
    ok: List[Tuple[str, str]] = []
    fail: List[str] = []
    total = len(rel_paths)
    base_dir = os.path.abspath(base_dir)
    os.makedirs(archive_root, exist_ok=True)

    for idx, rel in enumerate(rel_paths, 1):
        src = os.path.join(base_dir, rel.replace("/", os.sep))
        dst = os.path.join(archive_root, rel.replace("/", os.sep))
        dst_parent = os.path.dirname(dst)
        try:
            if not os.path.exists(src):
                fail.append(f"{rel}  (源不存在)")
            else:
                os.makedirs(dst_parent, exist_ok=True)
                shutil.move(src, dst)
                ok.append((rel, dst))
        except Exception as e:
            fail.append(f"{rel} -> {dst}  ({e})")
        if progress_cb:
            progress_cb(idx, total, rel, "mv")
    return ok, fail


# ---------------------------------------------------------------------------
# 远程操作
# ---------------------------------------------------------------------------

def _remote_tmp_path(prefix: str = "cmp") -> str:
    import os as _os
    import time as _time
    return (f"/tmp/.{prefix}_{_os.getpid()}_{int(_time.time())}_"
            f"{_os.urandom(4).hex()}.lst")


def _remote_write_nul_list(client, items: List[str], prefix: str = "cmp") -> str:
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
    try:
        paths = " ".join(shlex.quote(p) for p in tmp_paths if p)
        if paths:
            client.exec_command(f'rm -f {paths}')
    except Exception:
        pass


def _remote_read_tmp_text(client, tmp_path: str, max_bytes: int = 500 * 1024) -> str:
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


def remote_delete(client, base_dir: str, rel_paths: List[str],
                  progress_cb: Optional[Callable[[int, int, str, str], None]] = None
                  ) -> Tuple[List[str], List[str]]:
    """批量删除远程 base_dir 下的相对路径"""
    ok: List[str] = []
    fail: List[str] = []
    total = len(rel_paths)
    if not rel_paths:
        return ok, fail

    abs_list = [posixpath.join(base_dir, p) for p in rel_paths]

    list_tmp = ""
    err_tmp = ""
    try:
        list_tmp = _remote_write_nul_list(client, abs_list, "slim_rm")
        err_tmp = _remote_tmp_path("slim_rmerr")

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
        fields = []
        while True:
            chunk = out.read(256 * 1024)
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                piece, buf = buf.split(b"\0", 1)
                fields.append(piece.decode("utf-8", errors="surrogateescape"))
            while len(fields) >= 2:
                status = fields.pop(0)
                p_abs = fields.pop(0)
                # 反向映射回相对路径
                try:
                    idx = abs_list.index(p_abs)
                    rel = rel_paths[idx]
                except ValueError:
                    rel = p_abs
                if status == "OK":
                    ok.append(rel)
                else:
                    fail.append(f"{rel}  (删除失败)")
                done += 1
                if progress_cb:
                    progress_cb(done, total, rel, "del")

        if fail:
            err_text = _remote_read_tmp_text(client, err_tmp)
            if err_text:
                fail[-1] = f"{fail[-1]}  (远端错误: {err_text[:800]})"
    finally:
        _remote_remove_tmp(client, list_tmp, err_tmp)

    return ok, fail


def remote_move_to_archive(client, base_dir: str, archive_root: str,
                          rel_paths: List[str],
                          progress_cb: Optional[Callable[[int, int, str, str], None]] = None
                          ) -> Tuple[List[Tuple[str, str]], List[str]]:
    """批量 mv 远程文件到 archive_root 下, 保持相对路径结构"""
    ok: List[Tuple[str, str]] = []
    fail: List[str] = []
    total = len(rel_paths)

    # 先建好归档根
    _stdin, stdout, stderr = client.exec_command(
        f'mkdir -p {shlex.quote(archive_root)}')
    if stdout.channel.recv_exit_status() != 0:
        err = stderr.read().decode(errors="replace").strip()
        return ok, [f"归档根创建失败: {err}"]

    if not rel_paths:
        return ok, fail

    # 1) 整理 pairs(交替 src/dst) + 去重父目录
    pairs: List[str] = []
    parents: List[str] = []
    seen_parents = set()
    abs_src: Dict[str, str] = {}   # rel -> 远程绝对源路径
    for rel in rel_paths:
        src_abs = posixpath.join(base_dir, rel)
        dst_abs = posixpath.join(archive_root, rel)
        dst_parent = posixpath.dirname(dst_abs)
        abs_src[rel] = src_abs
        pairs.append(src_abs)
        pairs.append(dst_abs)
        if dst_parent and dst_parent not in seen_parents:
            seen_parents.add(dst_parent)
            parents.append(dst_parent)

    parents_tmp = ""
    pairs_tmp = ""
    err_tmp = ""
    try:
        parents_tmp = _remote_write_nul_list(client, parents, "slim_mkdir")
        pairs_tmp   = _remote_write_nul_list(client, pairs,   "slim_mvpair")
        err_tmp     = _remote_tmp_path("slim_mverr")

        # 2) 批量 mkdir -p
        if parents:
            _sin, pout, perr = client.exec_command(
                f'xargs -0 -a {shlex.quote(parents_tmp)} -r -n 300 '
                f'mkdir -p --')
            p_ec = pout.channel.recv_exit_status()
            if p_ec != 0:
                p_err = perr.read().decode(errors="replace").strip()
                fail.append(f"批量创建父目录失败 (exit={p_ec}) {p_err}")

        # 3) 批量 mv, 逐条以 NUL 回传 OK/FAIL
        script = (
            'if mv -f -- "$0" "$1"; then '
            'printf "OK\\000%s\\000%s\\000" "$0" "$1"; '
            'else '
            'printf "FAIL\\000%s\\000%s\\000" "$0" "$1"; '
            'fi'
        )
        cmd = (f'xargs -0 -a {shlex.quote(pairs_tmp)} -r -n 2 '
               f'sh -c {shlex.quote(script)} 2>>{shlex.quote(err_tmp)}')
        _stdin, out, _err = client.exec_command(cmd)

        done = 0
        buf = b""
        fields = []
        # 需要在 pairs 中定位 src
        def find_rel_by_src(src_abs: str) -> Optional[str]:
            # 反查 rel: abs_src 字典
            for r, s in abs_src.items():
                if s == src_abs:
                    return r
            return None

        while True:
            chunk = out.read(256 * 1024)
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                piece, buf = buf.split(b"\0", 1)
                fields.append(piece.decode("utf-8", errors="surrogateescape"))
            while len(fields) >= 3:
                status = fields.pop(0)
                src_abs = fields.pop(0)
                dst_abs = fields.pop(0)
                rel = find_rel_by_src(src_abs) or src_abs
                if status == "OK":
                    ok.append((rel, dst_abs))
                else:
                    fail.append(f"{rel} -> {dst_abs}  (mv 失败)")
                done += 1
                if progress_cb:
                    progress_cb(done, total, rel, "mv")

        if fail:
            err_text = _remote_read_tmp_text(client, err_tmp)
            if err_text:
                fail[-1] = f"{fail[-1]}  (远端错误: {err_text[:800]})"
    finally:
        _remote_remove_tmp(client, parents_tmp, pairs_tmp, err_tmp)

    return ok, fail
