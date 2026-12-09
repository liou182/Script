#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
文件对比工具 - 统一入口 GUI

三个顶层 Tab 管理三种对比模式:
  ① 本地对比 (Windows 本地目录 vs 本地目录)
  ② 远程对比 (同一 SSH 主机上 Linux 目录 vs Linux 目录)
  ③ 本地↔远程对比 (本地 Windows 目录 vs 远程 Linux 目录)

功能:
  - 多目录对批量对比
  - 三阶段判定:路径名 / MD5 / 相似度二次比对
  - 结果分类:内容一致 / 相似 / 同名内容不同 / 仅 A / 仅 B / 跨目录重复
  - 文件操作:按类别+目标侧执行 删除 / 剪切到归档 (保持相对路径)
  - 操作审计日志自动落盘
  - 每个 Tab 独立日志目录:
      logs/local-local/
      logs/remote-remote/
      logs/local-remote/

启动:
  python file_compare_tool.py
  或双击 dist/file_compare_tool.exe
"""

import os
import uuid
import posixpath
import queue
import re
import time
import json
import threading
import traceback
import datetime
import csv as _csv
from typing import List, Dict, Optional
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import compare_dirs as core
from session_store import SessionStore, ResultStore


# ===========================================================================
# 常量
# ===========================================================================

MODE_LOCAL_LOCAL = "local-local"
MODE_REMOTE_REMOTE = "remote-remote"
MODE_LOCAL_REMOTE = "local-remote"
MODE_CROSS = "remote-remote-cross"  # 跨服务器: side A/B 为不同 SSH 主机

TABS = [
    (MODE_LOCAL_LOCAL,   "①  本地对比",        "logs/local-local"),
    (MODE_REMOTE_REMOTE, "②  远程对比",        "logs/remote-remote"),
    (MODE_LOCAL_REMOTE,  "③  本地↔远程对比",   "logs/local-remote"),
]

RESULT_TABS = [
    ("matched",     "内容一致",     "#38761d"),
    ("similar",     "相似",         "#8a6d00"),
    ("differs",     "同名内容不同", "#990000"),
    ("only_a",      "仅 side A",    "#a61c00"),
    ("only_b",      "仅 side B",    "#b45f06"),
    ("dup_a",       "side A 重复",  "#1c4587"),
    ("dup_b",       "side B 重复",  "#674ea7"),
]

_FN_BAD = re.compile(r"[^\w\-.]+", re.UNICODE)


def _safe_name(text: str, limit: int = 24) -> str:
    """把目录名清洗成可安全用于文件名的片段(保留中英文/数字/-/_/.)"""
    s = _FN_BAD.sub("-", str(text or "")).strip("-._")
    return s[:limit] or "root"


def _dirs_tag(pairs: List[Dict], archive_root: str = "",
              max_pairs: int = 2) -> str:
    """根据对比目录对生成可读的文件名片段, 如 data~backup"""
    parts = []
    for p in (pairs or [])[:max_pairs]:
        a = _safe_name(os.path.basename(os.path.normpath(p.get("side_a_dir") or "")))
        b = _safe_name(os.path.basename(os.path.normpath(p.get("side_b_dir") or "")))
        parts.append(f"{a}~{b}")
    if pairs and len(pairs) > max_pairs:
        parts.append(f"p{len(pairs)}")
    tag = "_".join(parts) or "root"
    if archive_root:
        tag = tag[:60] + "_to_" + _safe_name(
            os.path.basename(os.path.normpath(archive_root)))
    return tag[:90]


TAB_FULL_TITLE = {
    "matched":  "内容一致 (MD5)",
    "similar":  "相似 (MD5 不同)",
    "differs":  "同名内容不同",
    "only_a":   "仅 side A 存在",
    "only_b":   "仅 side B 存在",
    "dup_a":    "side A 跨目录重复",
    "dup_b":    "side B 跨目录重复",
}

DUP_SCOPES = {"dup_a": "a", "dup_b": "b"}
UI_ROW_LIMIT = 3000


# ===========================================================================
# 后台线程: 对比
# ===========================================================================

_STATUS_TO_KIND = {
    "ONLY_A": "only_a", "ONLY_B": "only_b",
    "MATCHED": "matched", "SIMILAR": "similar", "DIFFERS": "differs",
}


def _backfill_from_csv(path, mode, ui_queue, row_sent, pairs, keep_limit,
                       result_store=None):
    """断点续跑时把 CSV 中已有的历史结果回填到界面与操作集合
    返回 (总条数, 各类别条数, 各类别 entry 列表)
    result_store 不为空时同时把历史记录导入结果明细库"""
    n = 0
    counts = {}
    entries = {}
    label_to_pi = {p.get("label"): i for i, p in enumerate(pairs or [])}
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        for row in _csv.reader(f):
            if not row or len(row) < 3:
                continue
            kind = _STATUS_TO_KIND.get(row[1])
            if kind is None:
                continue
            counts[kind] = counts.get(kind, 0) + 1
            if row_sent.get(kind, 0) < UI_ROW_LIMIT:
                row_sent[kind] = row_sent.get(kind, 0) + 1
                note = row[10] if len(row) > 10 else ""
                ui_queue.put((mode, "row", kind, f"bf:{row[0]}:{row[2]}",
                              f"[{row[0]}] {row[2]}", note))
            entry = {
                "pair": label_to_pi.get(row[0], 0),
                "label": row[0],
                "rel": row[2],
                "side_a": row[3] if len(row) > 3 else "",
                "side_b": row[4] if len(row) > 4 else "",
                "side_a_md5": row[5] if len(row) > 5 else "",
                "side_b_md5": row[6] if len(row) > 6 else "",
                "secondary": {},
                "error": "",
            }
            if result_store is not None:
                method = row[7] if len(row) > 7 else ""
                score = row[8] if len(row) > 8 else ""
                sim = row[9] if len(row) > 9 else ""
                note = row[10] if len(row) > 10 else ""
                if method or score or sim or note:
                    entry["secondary"] = {
                        "method": method, "score": score,
                        "similar": (sim == "YES"), "note": note,
                    }
                result_store.add(kind, entry)
            lst = entries.setdefault(kind, [])
            if len(lst) < keep_limit:
                lst.append(entry)
            n += 1
    if result_store is not None:
        try:
            result_store.flush()
        except Exception:
            pass
    for k, c in counts.items():
        ui_queue.put((mode, "row_count", k, c))
    return n, counts, entries


def compare_worker(mode: str,
                   stop_flag: threading.Event,
                   ui_queue: queue.Queue,
                   pairs: List[Dict],
                   login: Dict,
                   threshold: float,
                   csv_out: str,
                   hash_workers: int,
                   remote_jobs: int,
                   log_dir: str,
                   external_mode: bool = False,
                   session_path: str = "",
                   csv_append: bool = False,
                   compare_level: str = "sim"):

    os.makedirs(log_dir, exist_ok=True)

    def log(msg):
        ui_queue.put((mode, "log", msg))

    # 断点会话库: 记录已完成比对项, 支持续跑
    store = None
    if session_path:
        try:
            store = SessionStore(session_path, meta={
                "mode": mode, "pairs": len(pairs),
                "threshold": threshold, "csv_path": csv_out or "",
                "compare_level": compare_level,
            })
            dc = store.done_count()
            if dc:
                log(f"[断点] 已加载历史进度: {dc} 项已完成, 本次将跳过")
        except Exception as e:
            log(f"[断点] 会话库不可用, 本次不记录断点: {e}")
            store = None

    # 本轮对比的唯一标识: 同一轮(含续跑)复用同一任务库, 重新对比则换新任务库
    run_id = ""
    try:
        if store is not None:
            run_id = store.get_meta("run_id") or ""
            if not run_id:
                run_id = uuid.uuid4().hex
                store.set_meta({"run_id": run_id})
    except Exception:
        run_id = ""
    if not run_id:
        run_id = uuid.uuid4().hex

    # 类别行推送限流: 表格只保留前 UI_ROW_LIMIT 行, 计数按批上报
    row_sent: Dict[str, int] = {}
    row_pending: Dict[str, int] = {}
    last_count_flush = [0.0]

    def row_cb(kind, entry):
        sent = row_sent.get(kind, 0)
        if sent < UI_ROW_LIMIT:
            row_sent[kind] = sent + 1
            ui_queue.put((mode, "row", kind,
                          f"{entry['pair']}:{entry['rel']}",
                          f"[{entry['label']}] {entry['rel']}",
                          _fmt_detail(kind, entry)))
        p = row_pending.get(kind, 0) + 1
        now = time.monotonic()
        # 计数近似实时刷新: 每 20 条或每 0.2 秒上报一次, 避免"有行但计数还是 0"
        if p >= 20 or now - last_count_flush[0] >= 0.2:
            last_count_flush[0] = now
            row_pending[kind] = 0
            ui_queue.put((mode, "row_count", kind, p))
        else:
            row_pending[kind] = p

    # 若续跑但找不到历史 CSV, 无法回填历史结果, 改为完整重跑避免界面空白
    if csv_append and not (csv_out and os.path.exists(csv_out)):
        log("[断点] 未找到历史 CSV, 本次完整重跑")
        csv_append = False
        if store is not None:
            try:
                store.reset()
                run_id = uuid.uuid4().hex
                store.set_meta({"run_id": run_id})
            except Exception:
                pass

    # ---- 结果明细库: 全量持久化, 操作/导出不受内存 20W 上限限制 ----
    result_store = None
    result_path = ""
    if session_path:
        try:
            result_path = (session_path[:-3] + "_results.db"
                           if session_path.endswith(".db")
                           else session_path + "_results.db")
            result_store = ResultStore(result_path)
            old_rid = store.get_meta("result_run_id") if store is not None else ""
            if old_rid != run_id:
                # 新一轮对比: 直接换掉旧明细库文件, 同时释放磁盘占用
                try:
                    result_store.close()
                    for _sfx in ("", "-wal", "-shm"):
                        try:
                            os.remove(result_path + _sfx)
                        except OSError:
                            pass
                    result_store = ResultStore(result_path)
                except Exception:
                    try:
                        result_store.clear()
                    except Exception:
                        pass
                if store is not None:
                    store.set_meta({"result_run_id": run_id})
            n_old = sum(result_store.counts().values())
            if n_old:
                log(f"[结果] 已加载历史明细 {n_old} 条(支持全量操作)")
        except Exception as e:
            log(f"[结果] 明细库不可用, 本次操作仍受内存上限限制: {e}")
            result_store = None
            result_path = ""

    # 断点续跑: 先把 CSV 里已完成的记录回填到界面, 否则续跑时界面会空白
    bf_counts = {}
    bf_entries = {}
    if csv_append and csv_out and os.path.exists(csv_out):
        try:
            # 明细库记录数少于 CSV 时, 回填同时把缺失的历史记录导入明细库
            import_store = None
            if result_store is not None:
                try:
                    db_n = sum(result_store.counts().values())
                    with open(csv_out, "rb") as _f:
                        csv_lines = sum(1 for _ in _f)
                    # 注释/表头行数 ≈ 5 + 目录对数
                    data_lines = max(0, csv_lines - (5 + len(pairs)))
                    if db_n < data_lines:
                        import_store = result_store
                except Exception:
                    import_store = None
            n_bf, bf_counts, bf_entries = _backfill_from_csv(
                csv_out, mode, ui_queue, row_sent, pairs, core.KEEP_LIMIT,
                import_store)
            if n_bf:
                log(f"[断点] 已回填历史结果 {n_bf} 条到界面与操作集合")
        except Exception as e:
            log(f"[断点] 回填历史结果失败(不影响本次对比): {e}")

    client = None
    client_a = None
    client_b = None
    cross = bool(login and login.get("cross"))
    need_ssh = mode != MODE_LOCAL_LOCAL

    def _connect_one(li: Dict, tag: str):
        log(f"[连接] {tag} {li['host']}:{li['port']} -> {li['user']}")
        c = core.build_ssh_client(
            host=li["host"], port=li["port"],
            username=li["user"],
            password=li.get("password") or None,
            key_file=li.get("key_file") or None,
        )
        log(f"      ✓ {tag} SSH 连接成功")
        return c

    try:
        if cross:
            log("[1/2] 跨服务器模式: 连接 side A 与 side B 两台主机")
            try:
                client_a = _connect_one(login["a"], "side A")
            except Exception as e:
                err_name = type(e).__name__
                log(f"      ✗ side A SSH 连接失败: {err_name}: {e}")
                ui_queue.put((mode, "done", False, f"side A SSH 连接失败: {e}"))
                return
            try:
                client_b = _connect_one(login["b"], "side B")
            except Exception as e:
                err_name = type(e).__name__
                log(f"      ✗ side B SSH 连接失败: {err_name}: {e}")
                ui_queue.put((mode, "done", False, f"side B SSH 连接失败: {e}"))
                return
            # 把两侧 client 挂到每个 pair, 引擎按侧取用 (可不同主机)
            for _p in pairs:
                _p["client_a"] = client_a
                _p["client_b"] = client_b
        elif need_ssh:
            log(f"[1/2] 连接 {login['host']}:{login['port']} -> {login['user']}")
            try:
                client = core.build_ssh_client(
                    host=login["host"], port=login["port"],
                    username=login["user"],
                    password=login.get("password") or None,
                    key_file=login.get("key_file") or None,
                )
                log(f"      ✓ SSH 连接成功")
            except Exception as e:
                # 尝试细分 paramiko 常见错误
                err_name = type(e).__name__
                hint = ""
                emsg = str(e)
                if "AuthenticationException" in err_name or "auth fail" in emsg.lower():
                    hint = "(认证失败:检查用户名/密码/私钥)"
                elif "NoValidConnectionsError" in err_name or "timeout" in emsg.lower() or "timed out" in emsg.lower():
                    hint = "(连接超时:检查主机IP/端口/防火墙)"
                elif "SocketError" in err_name or "Name or service not known" in emsg:
                    hint = "(主机名无法解析)"
                log(f"      ✗ SSH 连接失败: {err_name}: {emsg} {hint}")
                ui_queue.put((mode, "done", False, f"SSH 连接失败: {emsg}"))
                return
        else:
            log("[1/2] 本地模式,无需 SSH")

        log(f"[2/2] 开始对比 {len(pairs)} 个目录对 "
            f"(层级 {compare_level} / 哈希线程 {hash_workers} / 远程并发 {remote_jobs}"
            f"{' / 分桶模式' if external_mode else ''})")

        def _pair_log(msg):
            ui_queue.put((mode, "log", msg))

        report = core.compare_pairs(
            pairs, threshold=threshold,
            progress_cb=lambda p, t: ui_queue.put((mode, "progress", p, t)),
            row_cb=row_cb,
            log_cb=_pair_log,
            stop_flag=stop_flag,
            csv_path=csv_out or None,
            hash_workers=hash_workers,
            remote_jobs=remote_jobs,
            ssh_client=client,
            external_mode=external_mode,
            session=store,
            csv_append=csv_append,
            result_store=result_store,
            compare_level=compare_level,
        )
        report["run_id"] = run_id
        report["result_db"] = result_path

        # 合并断点回填的历史结果, 使界面计数与后续操作覆盖完整数据
        if bf_counts:
            rc = dict(report.get("counts") or {})
            for _k, _c in bf_counts.items():
                rc[_k] = rc.get(_k, 0) + _c
            report["counts"] = rc
        if bf_entries:
            rent = report.setdefault("entries", {})
            for _k, _lst in bf_entries.items():
                rent[_k] = _lst + list(rent.get(_k) or [])

        # 冲出未满批的类别计数, 保证界面计数准确
        for k, n in list(row_pending.items()):
            if n:
                ui_queue.put((mode, "row_count", k, n))
                row_pending[k] = 0

        for p in report["pairs"]:
            line = (f"  [{p['label']}] A={p['count_a']} B={p['count_b']} "
                    f"common={p['common']}")
            if p["error"]:
                line += f"  错误: {p['error']}"
            log(line)

        c = report["counts"]
        log("-" * 60)
        log(f"汇总  一致={c['matched']}  相似={c['similar']}  "
            f"不同={c['differs']}  仅 A={c['only_a']}  仅 B={c['only_b']}")

        for scope, name in (("a", "side A"), ("b", "side B")):
            info = (report.get("duplicates") or {}).get(scope) or {}
            if info:
                log(f"{name} 跨目录重复: {info.get('total', 0)} 条"
                    + (" (界面仅展示前20万,导出含全量)"
                       if info.get("truncated") else ""))

        if report.get("csv_path"):
            log(f"[CSV] {report['csv_path']}")
        if report.get("truncated"):
            log(f"[注意] {report['truncated']} 超内存保留上限 "
                f"{report.get('keep_limit')} 条(界面仅前 {UI_ROW_LIMIT} 行); "
                f"文件操作与「导出本页」已改用结果明细库, 数量不受限")

        ui_queue.put((mode, "done", True, report))

    except Exception:
        tb = traceback.format_exc()
        log("发生错误:\n" + tb)
        ui_queue.put((mode, "done", False, tb))
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        if client:
            try:
                client.close()
                log("SSH 已关闭.")
            except Exception:
                pass
        for _c, _tag in ((client_a, "side A SSH"), (client_b, "side B SSH")):
            if _c:
                try:
                    _c.close()
                    log(f"{_tag} 已关闭.")
                except Exception:
                    pass
        if result_store is not None:
            try:
                result_store.close()
            except Exception:
                pass


# ===========================================================================
# 后台线程: 文件操作
# ===========================================================================

def op_worker(mode: str,
              stop_flag: threading.Event,
              ui_queue: queue.Queue,
              report: Dict,
              kinds: List[str],
              side: str,
              action: str,
              archive_root: str,
              login: Dict,
              log_dir: str):

    os.makedirs(log_dir, exist_ok=True)
    os.makedirs(os.path.join(log_dir, "ops"), exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    audit_log = os.path.join(log_dir, "ops", f"audit_{stamp}.log")
    audit_csv = os.path.join(log_dir, "ops", f"audit_{stamp}.csv")

    log_f = open(audit_log, "a", encoding="utf-8")
    csv_f = open(audit_csv, "w", newline="", encoding="utf-8-sig")
    csv_w = _csv.writer(csv_f)
    csv_w.writerow(["time", "action", "side", "kind", "src", "dst", "result", "note"])

    _log_n = [0]

    def log(msg):
        ui_queue.put((mode, "op_log", msg))
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_f.write(f"[{ts}] {msg}\n")
        _log_n[0] += 1
        if _log_n[0] % 200 == 0:
            log_f.flush()

    _audit_buf = []

    def audit_flush():
        if _audit_buf:
            csv_w.writerows(_audit_buf)
            _audit_buf.clear()
            csv_f.flush()

    def audit(kind, src, dst, ok, note=""):
        _audit_buf.append([
            datetime.datetime.now().isoformat(timespec="seconds"),
            action, side, kind, src, dst,
            "OK" if ok else "FAIL", note])
        if len(_audit_buf) >= 2000:
            audit_flush()

    def collect_entries(report, kinds, side):
        path_key = "side_a" if side == "a" else "side_b"
        seen = set()
        items = []
        for k in kinds:
            for e in report["entries"].get(k, []):
                src = e.get(path_key, "")
                if not src or src in seen:
                    continue
                seen.add(src)
                items.append((e["rel"], src, e["label"], k))
        return items

    def get_pair_for_rel(report, rel):
        """根据 rel 找到第一个包含它的 pair (取 pair info 里的 side_type)"""
        # 简化: 取第一个 pair 的 side_type 作为默认
        return report.get("pairs", [{}])[0]

    res = None
    res_path = (report or {}).get("result_db") or ""
    if res_path and os.path.exists(res_path):
        try:
            res = ResultStore(res_path)
        except Exception as e:
            log(f"[结果] 明细库打开失败, 退回内存结果(受20W上限): {e}")
            res = None

    try:
        # 优先使用结果明细库: 不受内存保留上限, 可操作全部结果
        items = [] if res is not None else collect_entries(report, kinds, side)
        total_items = (res.count(kinds, side) if res is not None
                       else len(items))
        if not total_items:
            log("所选类别/侧面没有可操作文件.")
            ui_queue.put((mode, "op_done", True))
            return

        log(f"[1/2] {action} {total_items} 个 side {side.upper()} 文件")
        for k in kinds:
            n = (res.count([k], side) if res is not None
                 else sum(1 for it in items if it[3] == k))
            log(f"      {k}: {n}")
        if action == "move":
            log(f"      归档根: {archive_root}")

        client = None
        # 判断目标侧是 local 还是 remote —— 从第一个包含该 side 的 pair 取类型
        any_pair_with_side = None
        for p in report.get("pairs", []):
            if (side == "a" and p.get("side_a_type") == "remote") \
               or (side == "b" and p.get("side_b_type") == "remote"):
                any_pair_with_side = p
                break
        # 取第一个 pair 做默认类型判断
        target_is_remote = False
        if report.get("pairs"):
            default_pair = report["pairs"][0]
            target_is_remote = (
                (side == "a" and default_pair.get("side_a_type") == "remote")
                or (side == "b" and default_pair.get("side_b_type") == "remote")
            )

        if target_is_remote:
            # 跨服务器模式: 按目标侧取对应主机的登录信息
            li = login[side] if (login and login.get("cross")) else login
            log(f"[2/2] 连接 {li.get('host','?')}:{li.get('port',22)} -> {li.get('user','?')}")
            try:
                client = core.build_ssh_client(
                    host=li["host"], port=li["port"],
                    username=li["user"],
                    password=li.get("password") or None,
                    key_file=li.get("key_file") or None,
                )
                # 快速验证连接
                client.exec_command("echo ok")[1].channel.recv_exit_status()
            except Exception as e:
                log(f"✗ SSH 连接失败: {e}")
                ui_queue.put((mode, "op_done", False))
                return
        else:
            log("[2/2] 目标侧是本地,无需 SSH")

        # ---- 任务持久化: 支持断点续操作 ----
        store = None
        try:
            import hashlib as _hl
            rid = (report or {}).get("run_id") or "norun"
            # 批次标识与结果条数无关, 只由轮次/动作/目标侧/类别决定
            ikey = _hl.md5("|".join([
                rid, action, side, archive_root or "", ",".join(sorted(kinds)),
            ]).encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
            ops_path = os.path.join(
                log_dir, "ops",
                f"tasks_{mode}_{action}_{_dirs_tag(report.get('pairs'), archive_root)}"
                f"_{rid[:12]}_{ikey}.db")
            # 旧命名任务库自动改名, 保留已有断点续操作进度
            _old_ops = os.path.join(
                log_dir, "ops", f"tasks_{mode}_{action}_{rid}_{ikey}.db")
            if not os.path.exists(ops_path) and os.path.exists(_old_ops):
                try:
                    os.replace(_old_ops, ops_path)
                except OSError:
                    ops_path = _old_ops
            store = SessionStore(ops_path, meta={
                "mode": mode, "action": action, "count": total_items})
            stats = store.task_stats()
            if (stats.get("done") and not stats.get("failed")
                    and store.pending_count(action) == 0):
                log(f"[断点] 该批 {total_items} 项已全部执行完成, 无需重复操作")
                log("[提示] 如需重新执行, 请在重新对比时选择「重新开始」")
                ui_queue.put((mode, "op_done", True))
                return

            def _task_rows():
                source = (res.iter_items(kinds, side) if res is not None
                          else ((rel, src, label, k)
                                for rel, src, label, k in items))
                for rel, src, _label, k in source:
                    if action == "move":
                        dst = (posixpath.join(archive_root, rel)
                               if target_is_remote
                               else os.path.join(archive_root,
                                                 rel.replace("/", os.sep)))
                    else:
                        dst = ""
                    yield (rel, src, dst, k)

            buf = []
            prepared = 0
            for row in _task_rows():
                buf.append(row)
                prepared += 1
                if len(buf) >= 5000:
                    store.add_tasks(buf, action)
                    buf = []
                    if prepared % 100000 == 0:
                        log(f"  … 已生成任务 {prepared}/{total_items}")
                        ui_queue.put((mode, "op_progress", 0,
                                      f"已生成任务 {prepared}/{total_items}"))
            if buf:
                store.add_tasks(buf, action)
            requeued = store.requeue_failed(action)
            pn = store.pending_count(action)
            log(f"[任务] 共 {total_items} 项, 待执行 {pn} 项"
                + ("" if pn == total_items else " (含上次未完成部分)"))
            if requeued:
                log(f"[重试] {requeued} 项上次失败/跳过的任务已重置为待执行")
        except Exception as e:
            log(f"[断点] 任务库不可用, 本次一次性执行: {e}")
            store = None

        # 实际待执行数量(任务库按 src 去重, 可能少于结果条数)
        run_total = (store.pending_count(action) if store is not None
                     else total_items)
        BATCH = 5000
        total_ok = 0
        total_fail = 0
        shown = 0
        done_n = 0

        try:
            while True:
                if stop_flag and stop_flag.is_set():
                    log("已中止; 未完成部分已保存, 下次执行同一批可继续")
                    break

                if store is not None:
                    rows = store.fetch_pending(BATCH, action)
                else:
                    rows = [(None, rel, src, "", k)
                            for rel, src, _l, k in items[done_n:done_n + BATCH]]
                if not rows:
                    break

                if action == "delete":
                    if target_is_remote and client is None:
                        raise RuntimeError("SSH client 未就绪,无法远程删除")
                    paths = [r[2] for r in rows]
                    result = (core.remote_delete(client, paths)
                              if target_is_remote
                              else core.local_delete(paths))
                    ok_paths = set(result["ok"])
                    fail_map = {m.split("  (")[0]: m for m in result["fail"]}
                    ok_ids, fail_ids = [], []
                    for r in rows:
                        if r[2] in ok_paths:
                            ok_ids.append(r[0])
                            audit(r[4] or "", r[2], "", True)
                            if shown < 500:
                                log(f"  ✓ 删除 {r[2]}")
                                shown += 1
                        else:
                            fail_ids.append(r[0])
                            msg = fail_map.get(r[2], f"{r[2]}  删除失败")
                            audit(r[4] or "", r[2], "", False, msg)
                            if shown < 500:
                                log(f"  ✗ {msg}")
                                shown += 1
                    total_ok += len(ok_ids)
                    total_fail += len(fail_ids)
                    if store is not None:
                        store.mark_tasks(ok_ids, "done")
                        store.mark_tasks(fail_ids, "failed")
                else:
                    if target_is_remote and client is None:
                        raise RuntimeError("SSH client 未就绪,无法远程剪切")
                    move_items = [(r[1], r[2]) for r in rows]
                    result = (core.remote_move_list(client, move_items,
                                                    archive_root)
                              if target_is_remote
                              else core.local_move_list(move_items, archive_root))
                    ok_map = {s: d for s, d in result["ok"]}
                    fail_map = {}
                    for m in result["fail"]:
                        if m.startswith("mv ") and " -> " in m:
                            fail_map[m[3:].split(" -> ")[0]] = m
                    ok_ids, fail_ids = [], []
                    for r in rows:
                        if r[2] in ok_map:
                            ok_ids.append(r[0])
                            audit(r[4] or "", r[2], ok_map[r[2]], True)
                            if shown < 500:
                                log(f"  ✓ {r[2]} -> {ok_map[r[2]]}")
                                shown += 1
                        else:
                            fail_ids.append(r[0])
                            msg = fail_map.get(r[2], f"mv {r[2]} 失败")
                            audit(r[4] or "", r[2], "", False, msg)
                            if shown < 500:
                                log(f"  ✗ {msg}")
                                shown += 1
                    total_ok += len(ok_ids)
                    total_fail += len(fail_ids)
                    if store is not None:
                        store.mark_tasks(ok_ids, "done")
                        store.mark_tasks(fail_ids, "failed")

                done_n += len(rows)
                pct = int(100 * done_n / max(1, run_total))
                ui_queue.put((mode, "op_progress", pct,
                              f"已处理 {done_n}/{run_total} "
                              f"(成功 {total_ok} / 失败 {total_fail})"))
                if done_n % 50000 == 0:
                    log(f"  … 进度 {done_n}/{run_total} "
                        f"(成功 {total_ok} / 失败 {total_fail})")

            audit_flush()
            log(f"汇总: 成功 {total_ok} / 失败 {total_fail}")
            log(f"[审计] {audit_log}")
            log(f"[审计] {audit_csv}")
            ui_queue.put((mode, "op_done", True))

        finally:
            audit_flush()
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass
            if res is not None:
                try:
                    res.close()
                except Exception:
                    pass
            if client:
                try:
                    client.close()
                    log("SSH 已关闭.")
                except Exception:
                    pass

    except Exception:
        tb = traceback.format_exc()
        log("发生错误:\n" + tb)
        ui_queue.put((mode, "op_done", False))
    finally:
        try:
            log_f.close()
            csv_f.close()
        except Exception:
            pass
        if res is not None:
            try:
                res.close()
            except Exception:
                pass


# ===========================================================================
# 辅助
# ===========================================================================

def _fmt_detail(kind: str, entry: Dict) -> str:
    if kind == "matched":
        sec = entry.get("secondary") or {}
        if sec.get("method") == "path-only":
            return sec.get("note", "仅按路径名匹配")
        return f"MD5 {entry['side_a_md5']}"
    if kind == "similar":
        sec = entry.get("secondary") or {}
        return (f"相似度 {sec.get('score')}% ({sec.get('method')}) "
                f"{sec.get('note', '')}")
    if kind == "differs":
        if entry.get("error"):
            return f"错误: {entry['error']}"
        sec = entry.get("secondary") or {}
        am = (entry.get("side_a_md5") or "")[:10]
        bm = (entry.get("side_b_md5") or "")[:10]
        pfx = ""
        if sec.get("method") not in (None, "", "none"):
            pfx = f"相似度 {sec.get('score')}%  "
        return f"{am}.. vs {bm}.. | {pfx}{sec.get('note', '')}"
    return entry.get("side_a", "") or entry.get("side_b", "")


# ===========================================================================
# GUI —— 每个模式一个完整 Tab
# ===========================================================================

class ModeTab(ttk.Frame):
    def __init__(self, master, mode: str, log_dir: str, app):
        super().__init__(master)
        self.mode = mode
        self.log_dir = log_dir
        self.app = app  # 主应用实例,共享 queue / stop_flag 等

        self.pairs: List[Dict] = []
        self.last_report: Optional[Dict] = None
        self.thread: Optional[threading.Thread] = None
        self.op_thread: Optional[threading.Thread] = None
        self.stop_flag = threading.Event()
        self.op_stop_flag = threading.Event()

        self.tab_count: Dict[str, int] = {k: 0 for k, _t, _c in RESULT_TABS}
        self.tab_rows: Dict[str, int] = {k: 0 for k, _t, _c in RESULT_TABS}
        self.limit_warned: set = set()

        self._build()

    # ---------- UI ----------
    def _build(self):
        need_ssh = (self.mode != MODE_LOCAL_LOCAL)
        a_is_local = (self.mode in (MODE_LOCAL_LOCAL, MODE_LOCAL_REMOTE))
        b_is_local = (self.mode == MODE_LOCAL_LOCAL)

        # 顶层左右分割: 左=主操作区  右=运行日志
        outer = ttk.Panedwindow(self, orient="horizontal")
        outer.pack(fill="both", expand=True, padx=4, pady=4)
        self.outer_pane = outer
        left = ttk.Frame(outer)
        right = ttk.Frame(outer)
        outer.add(left, weight=1)
        outer.add(right, weight=1)

        # ========== 左侧: 垂直三段 ==========
        # 段 1: SSH + 目录对 + 参数 + 按钮 (固定顶部,fill="x")
        # 段 2: 结果 Tab (fill="both" expand=True,占最大空间)
        # 段 3: 文件操作区 (固定底部,fill="x")

        # --- SSH ---
        if need_ssh:
            self._build_ssh(left)

        # --- 目录对 + 参数 ---
        frm_cfg = ttk.LabelFrame(left, text="目录对比配置")
        frm_cfg.pack(fill="x", pady=(4, 0))

        side_a_label = ("本地目录" if a_is_local else "远程目录")
        side_b_label = ("本地目录" if b_is_local else "远程目录")

        # side A 独占一行,输入框尽量宽
        row_a = ttk.Frame(frm_cfg)
        row_a.pack(fill="x", padx=4, pady=2)
        ttk.Label(row_a, text=f"side A [{side_a_label}]:", width=18,
                  anchor="e").pack(side="left")
        self.var_a = tk.StringVar()
        ttk.Entry(row_a, textvariable=self.var_a).pack(
            side="left", fill="x", expand=True, padx=(4, 4))
        if a_is_local:
            ttk.Button(row_a, text="选择...", width=8,
                       command=lambda v=self.var_a: self._pick_dir(v, "side A")).pack(side="left")

        # side B 独占一行
        row_b = ttk.Frame(frm_cfg)
        row_b.pack(fill="x", padx=4, pady=2)
        ttk.Label(row_b, text=f"side B [{side_b_label}]:", width=18,
                  anchor="e").pack(side="left")
        self.var_b = tk.StringVar()
        ttk.Entry(row_b, textvariable=self.var_b).pack(
            side="left", fill="x", expand=True, padx=(4, 4))
        if b_is_local:
            ttk.Button(row_b, text="选择...", width=8,
                       command=lambda v=self.var_b: self._pick_dir(v, "side B")).pack(side="left")

        # 目录对按钮统一一行
        row_btns = ttk.Frame(frm_cfg)
        row_btns.pack(fill="x", padx=4, pady=(4, 2))
        ttk.Button(row_btns, text="＋ 添加目录对", width=14,
                   command=self._add_pair).pack(side="left")
        ttk.Button(row_btns, text="删除选中", width=10,
                   command=self._remove_pair).pack(side="left", padx=6)
        ttk.Button(row_btns, text="清空列表", width=10,
                   command=self._clear_pairs).pack(side="left")

        # 目录对列表
        frm_pairs = ttk.Frame(frm_cfg)
        frm_pairs.pack(fill="x", padx=4, pady=(2, 2))
        self.tree_pairs = ttk.Treeview(
            frm_pairs, columns=("a", "b"),
            show="tree headings", height=3, selectmode="extended")
        self.tree_pairs.heading("#0", text="标签", anchor="w")
        self.tree_pairs.heading("a", text="side A", anchor="w")
        self.tree_pairs.heading("b", text="side B", anchor="w")
        self.tree_pairs.column("#0", width=150, stretch=False)
        self.tree_pairs.column("a", width=400, stretch=True)
        self.tree_pairs.column("b", width=400, stretch=True)
        self.tree_pairs.pack(side="left", fill="x", expand=True)
        vs_p = ttk.Scrollbar(frm_pairs, orient="vertical", command=self.tree_pairs.yview)
        self.tree_pairs.configure(yscrollcommand=vs_p.set)
        vs_p.pack(side="right", fill="y")

        # CSV 一行
        row_csv = ttk.Frame(frm_cfg)
        row_csv.pack(fill="x", padx=4, pady=2)
        self.var_csv_enable = tk.BooleanVar(value=True)
        ttk.Checkbutton(row_csv, text="导出 CSV 报告",
                        variable=self.var_csv_enable).pack(side="left")
        self.var_csv = tk.StringVar(
            value=os.path.join(self.log_dir, f"report_{datetime.datetime.now().strftime('%Y%m%d')}.csv"))
        ttk.Entry(row_csv, textvariable=self.var_csv).pack(
            side="left", fill="x", expand=True, padx=(6, 4))
        ttk.Button(row_csv, text="浏览...", width=8,
                   command=self._pick_csv).pack(side="left")

        # 参数一行
        row_par = ttk.Frame(frm_cfg)
        row_par.pack(fill="x", padx=4, pady=(0, 4))
        ttk.Label(row_par, text="相似度阈值(%):").pack(side="left")
        self.var_threshold = tk.StringVar(value="90")
        ttk.Entry(row_par, textvariable=self.var_threshold, width=6).pack(side="left", padx=(2, 12))
        ttk.Label(row_par, text="本地哈希线程:").pack(side="left")
        self.var_hash = tk.StringVar(value=str(min(8, os.cpu_count() or 4)))
        ttk.Entry(row_par, textvariable=self.var_hash, width=6).pack(side="left", padx=(2, 12))
        ttk.Label(row_par, text="远程并发:").pack(side="left")
        self.var_rjobs = tk.StringVar(value="4")
        ttk.Entry(row_par, textvariable=self.var_rjobs, width=6).pack(side="left", padx=(2, 16))
        self.var_external = tk.BooleanVar(value=False)
        tk.Checkbutton(row_par, text="亿级模式(分桶,低内存)",
                       variable=self.var_external).pack(side="left")

        # 对比方式一行 (递进: 路径名字 ⊂ MD5 ⊂ 相似度)
        row_cmp = ttk.Frame(frm_cfg)
        row_cmp.pack(fill="x", padx=4, pady=(0, 4))
        ttk.Label(row_cmp, text="对比方式:").pack(side="left")
        self.var_cmp_path = tk.BooleanVar(value=True)
        tk.Checkbutton(row_cmp, text="路径名字(基础)",
                       variable=self.var_cmp_path,
                       state="disabled").pack(side="left", padx=(2, 8))
        self.var_cmp_md5 = tk.BooleanVar(value=True)
        tk.Checkbutton(row_cmp, text="MD5",
                       variable=self.var_cmp_md5,
                       command=self._on_cmp_md5_toggle).pack(side="left", padx=(0, 8))
        self.var_cmp_sim = tk.BooleanVar(value=True)
        tk.Checkbutton(row_cmp, text="相似度",
                       variable=self.var_cmp_sim,
                       command=self._on_cmp_sim_toggle).pack(side="left", padx=(0, 8))
        tk.Label(row_cmp, text="(递进: 勾相似度自动含 MD5+路径, 只勾路径则不读文件内容)",
                 fg="#888").pack(side="left")

        # 按钮 + 进度
        frm_btn = ttk.Frame(left)
        frm_btn.pack(fill="x", pady=4)
        self.btn_start = ttk.Button(frm_btn, text="▶ 开始对比", command=self._start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(frm_btn, text="■ 中止", command=self._stop, state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        self.var_status = tk.StringVar(value="就绪")
        tk.Label(frm_btn, textvariable=self.var_status, fg="#666").pack(side="left", padx=12)
        self.pb = ttk.Progressbar(frm_btn, mode="determinate", length=280)
        self.pb.pack(side="right")

        # --- 结果 Tab (核心区域,占最大空间) ---
        nb_res = ttk.Notebook(left)
        nb_res.pack(fill="both", expand=True, pady=(4, 0))
        self.trees: Dict[str, ttk.Treeview] = {}
        self.count_labels: Dict[str, tk.Label] = {}

        for key, title, color in RESULT_TABS:
            tab = ttk.Frame(nb_res)
            nb_res.add(tab, text=title)
            bar = ttk.Frame(tab)
            bar.pack(fill="x", padx=2, pady=(2, 3))
            ttk.Button(bar, text="导出本页 CSV",
                       command=lambda k=key: self._export_tab(k)).pack(side="left")
            tk.Label(bar, text="仅多目录对时分析" if key in DUP_SCOPES
                             else "界面仅前 3000 行,完整看 CSV",
                     fg="#777").pack(side="left", padx=8)
            cl = tk.Label(bar, text="共 0 条", fg=color,
                          font=("Microsoft YaHei", 9, "bold"))
            cl.pack(side="right", padx=6)
            self.count_labels[key] = cl

            body = ttk.Frame(tab)
            body.pack(fill="both", expand=True)
            tree = ttk.Treeview(body, columns=("detail",), show="tree headings")
            tree.heading("#0", text="路径", anchor="w")
            tree.heading("detail", text="详情", anchor="w")
            tree.column("#0", width=520, stretch=True)
            tree.column("detail", width=400, stretch=True)
            vs = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=vs.set)
            tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="right", fill="y")
            tree.tag_configure(key, foreground=color)
            self.trees[key] = tree

        # --- 文件操作区 (固定底部) ---
        frm_op = ttk.LabelFrame(left, text="文件操作 (对比完成后)")
        frm_op.pack(fill="x", pady=(4, 0))
        frm_op.columnconfigure(1, weight=1)

        row1 = ttk.Frame(frm_op)
        row1.pack(fill="x", padx=4, pady=2)
        ttk.Label(row1, text="目标侧:").pack(side="left")
        # 本地-远程模式默认操作远程侧(side B); 其余模式默认 side A
        default_side = "b" if (a_is_local and not b_is_local) else "a"
        self.var_side = tk.StringVar(value=default_side)
        ttk.Radiobutton(row1, text="side A", variable=self.var_side, value="a").pack(side="left", padx=2)
        ttk.Radiobutton(row1, text="side B", variable=self.var_side, value="b").pack(side="left", padx=2)
        tk.Label(row1, text="(另一侧保留)", fg="#777").pack(side="left", padx=10)

        ttk.Label(row1, text="类别:").pack(side="left", padx=(14, 0))
        self.op_vars: Dict[str, tk.BooleanVar] = {}
        self.op_btns: Dict[str, tk.Checkbutton] = {}
        defaults = {"matched": True, "similar": True, "differs": False}
        for k, label, color in (("matched", "一致", "#38761d"),
                                ("similar", "相似", "#8a6d00"),
                                ("differs", "不同", "#990000")):
            v = tk.BooleanVar(value=defaults[k])
            self.op_vars[k] = v
            b = tk.Checkbutton(row1, text=f"{label}(0)",
                               variable=v, font=("Microsoft YaHei", 9, "bold"))
            b.pack(side="left", padx=(0, 6))
            self.op_btns[k] = b

        ttk.Label(row1, text="动作:").pack(side="left", padx=(14, 0))
        self.var_action = tk.StringVar(value="move")
        ttk.Radiobutton(row1, text="删除",
                        variable=self.var_action, value="delete").pack(side="left", padx=2)
        ttk.Radiobutton(row1, text="剪切到归档",
                        variable=self.var_action, value="move").pack(side="left", padx=2)

        row2 = ttk.Frame(frm_op)
        row2.pack(fill="x", padx=4, pady=(0, 2))
        ttk.Label(row2, text="归档根:").pack(side="left")
        self.var_archive = tk.StringVar()
        ttk.Entry(row2, textvariable=self.var_archive).pack(side="left", fill="x", expand=True, padx=4)
        target_a_local = a_is_local
        target_b_local = b_is_local
        # 归档根选择按钮只在"目标侧是本地"时可用;
        # 目标侧是远程时必须手动填远程路径
        self._archive_pick_btn = ttk.Button(
            row2, text="选择本地...", width=10,
            command=lambda: self._pick_archive())
        self._archive_hint = tk.Label(row2, text="(远程路径,手动填)", fg="#777")

        def _sync_archive_pick(*_):
            side_now = self.var_side.get()
            is_local = target_a_local if side_now == "a" else target_b_local
            self._archive_pick_btn.pack_forget()
            self._archive_hint.pack_forget()
            if is_local:
                self._archive_pick_btn.pack(side="left")
            else:
                self._archive_hint.pack(side="left")

        self._sync_archive_pick = _sync_archive_pick
        self.var_side.trace_add("write", _sync_archive_pick)
        _sync_archive_pick()

        row3 = ttk.Frame(frm_op)
        row3.pack(fill="x", padx=4, pady=(0, 4))
        self.btn_preview = ttk.Button(row3, text="预览将操作...", command=self._preview)
        self.btn_preview.pack(side="left")
        self.btn_run = ttk.Button(row3, text="⚠ 执行操作", command=self._run_op)
        self.btn_run.pack(side="left", padx=6)
        self.btn_op_stop = ttk.Button(row3, text="■ 中止", command=self._stop_op, state="disabled")
        self.btn_op_stop.pack(side="left")
        self.var_op_status = tk.StringVar(value="等对比完成")
        tk.Label(row3, textvariable=self.var_op_status, fg="#666").pack(side="left", padx=12)
        self.pb_op = ttk.Progressbar(row3, mode="determinate", length=160)
        self.pb_op.pack(side="right")

        # ========== 右侧: 运行日志 / 操作日志 (两个 Tab,省出左侧高度给结果区) ==========
        nb_log = ttk.Notebook(right)
        nb_log.pack(fill="both", expand=True)
        self.nb_log = nb_log

        tab_run = ttk.Frame(nb_log)
        nb_log.add(tab_run, text=f"运行日志 ({self.mode})")
        self.txt_log = tk.Text(tab_run, wrap="none", font=("Consolas", 9))
        vs2 = ttk.Scrollbar(tab_run, orient="vertical", command=self.txt_log.yview)
        hs2 = ttk.Scrollbar(tab_run, orient="horizontal", command=self.txt_log.xview)
        self.txt_log.configure(yscrollcommand=vs2.set, xscrollcommand=hs2.set)
        self.txt_log.grid(row=0, column=0, sticky="nsew")
        tab_run.columnconfigure(0, weight=1)
        tab_run.rowconfigure(0, weight=1)
        vs2.grid(row=0, column=1, sticky="ns")
        hs2.grid(row=1, column=0, sticky="we")

        tab_oplog = ttk.Frame(nb_log)
        nb_log.add(tab_oplog, text="操作日志")
        self.txt_op_log = tk.Text(tab_oplog, wrap="none", font=("Consolas", 9))
        vs3 = ttk.Scrollbar(tab_oplog, orient="vertical", command=self.txt_op_log.yview)
        hs3 = ttk.Scrollbar(tab_oplog, orient="horizontal", command=self.txt_op_log.xview)
        self.txt_op_log.configure(yscrollcommand=vs3.set, xscrollcommand=hs3.set)
        self.txt_op_log.grid(row=0, column=0, sticky="nsew")
        tab_oplog.columnconfigure(0, weight=1)
        tab_oplog.rowconfigure(0, weight=1)
        vs3.grid(row=0, column=1, sticky="ns")
        hs3.grid(row=1, column=0, sticky="we")

        self.after(200, self.reset_split)

    def reset_split(self):
        """左操作区 / 右日志 各占一半"""
        try:
            self.update_idletasks()
            self.app._apply_sash(self.outer_pane)
        except Exception:
            pass

    # ---------- 对比方式联动 ----------
    def _on_cmp_sim_toggle(self):
        # 递进: 勾相似度 => 自动勾 MD5 (路径为基础, 始终生效)
        if self.var_cmp_sim.get():
            self.var_cmp_md5.set(True)

    def _on_cmp_md5_toggle(self):
        # 递进: 取消 MD5 => 相似度自动取消
        if not self.var_cmp_md5.get():
            self.var_cmp_sim.set(False)

    def _compare_level(self) -> str:
        if self.var_cmp_sim.get():
            return "sim"
        if self.var_cmp_md5.get():
            return "md5"
        return "path"

    # ---------- 文件选择 ----------
    def _pick_dir(self, var, which):
        d = filedialog.askdirectory(title=f"选择 {which} 目录")
        if d:
            var.set(d)

    def _pick_csv(self):
        d = filedialog.asksaveasfilename(
            title="保存 CSV 报告", defaultextension=".csv",
            initialfile=self.var_csv.get() or "report.csv",
            filetypes=[("CSV", "*.csv"), ("所有文件", "*.*")])
        if d:
            self.var_csv.set(d)

    def _pick_archive(self):
        d = filedialog.askdirectory(title="选择归档根目录")
        if d:
            self.var_archive.set(d)

    # ---------- 目录对 ----------
    def _refresh_pairs(self):
        for i in self.tree_pairs.get_children():
            self.tree_pairs.delete(i)
        for i, p in enumerate(self.pairs):
            self.tree_pairs.insert("", "end", iid=str(i), text=p["label"],
                                   values=(p["side_a_dir"], p["side_b_dir"]))

    def _add_pair(self, silent=False):
        a = self.var_a.get().strip()
        b = self.var_b.get().strip()
        if not a or not b:
            if not silent:
                messagebox.showerror("错误", "请填写 side A 和 side B")
            return False
        # 本地侧校验
        if self.mode != MODE_REMOTE_REMOTE:
            if not os.path.isdir(a):
                if not silent:
                    messagebox.showerror("错误", f"side A 不存在:\n{a}")
                return False
        if self.mode != MODE_LOCAL_LOCAL:
            # remote side B: 不校验,SSH 连上后才知道
            pass
        else:
            if not os.path.isdir(b):
                if not silent:
                    messagebox.showerror("错误", f"side B 不存在:\n{b}")
                return False

        pair = core.make_pair("", a, b, self.mode)
        for p in self.pairs:
            if p["side_a_dir"] == pair["side_a_dir"] \
               and p["side_b_dir"] == pair["side_b_dir"]:
                if not silent:
                    messagebox.showinfo("已存在", "该目录对已在列表")
                return True
        self.pairs.append(pair)
        self._refresh_pairs()
        self._log(f"[目录对] + {pair['label']}  {pair['side_a_dir']} <-> {pair['side_b_dir']}")
        return True

    def _remove_pair(self):
        sel = self.tree_pairs.selection()
        if not sel:
            return
        for iid in sorted((int(s) for s in sel), reverse=True):
            if 0 <= iid < len(self.pairs):
                self.pairs.pop(iid)
        self._refresh_pairs()

    def _clear_pairs(self):
        if self.pairs and messagebox.askyesno("确认", "清空所有目录对?"):
            # 顺便清扫描缓存: 这些 pair 对应的缓存条目一起失效
            core.clear_scan_cache()
            self.pairs.clear()
            self._refresh_pairs()

    # ---------- SSH: 可被子类覆盖的钩子 (跨服务器模式) ----------
    def _build_ssh(self, parent):
        """渲染单个 SSH 连接区块 (同主机模式). 跨服务器子类覆盖为两个区块."""
        frm_ssh = ttk.LabelFrame(parent, text="SSH 连接")
        frm_ssh.pack(fill="x")
        frm_ssh.columnconfigure(1, weight=1)
        frm_ssh.columnconfigure(5, weight=1)

        ttk.Label(frm_ssh, text="主机:").grid(row=0, column=0, sticky="e", padx=4, pady=2)
        self.var_host = tk.StringVar(value="192.168.212.151")
        ttk.Entry(frm_ssh, textvariable=self.var_host, width=18).grid(row=0, column=1, sticky="we", padx=4, pady=2)
        ttk.Label(frm_ssh, text="端口:").grid(row=0, column=2, sticky="e", padx=4, pady=2)
        self.var_port = tk.StringVar(value="22")
        ttk.Entry(frm_ssh, textvariable=self.var_port, width=5).grid(row=0, column=3, sticky="w", padx=4, pady=2)
        ttk.Label(frm_ssh, text="用户:").grid(row=0, column=4, sticky="e", padx=4, pady=2)
        self.var_user = tk.StringVar(value="root")
        ttk.Entry(frm_ssh, textvariable=self.var_user, width=14).grid(row=0, column=5, sticky="we", padx=4, pady=2)
        ttk.Label(frm_ssh, text="密码:").grid(row=0, column=6, sticky="e", padx=4, pady=2)
        self.var_pwd = tk.StringVar()
        ttk.Entry(frm_ssh, textvariable=self.var_pwd, show="*", width=14).grid(row=0, column=7, sticky="we", padx=4, pady=2)

    def _validate_login(self, login):
        """校验登录信息, 返回 (ok, error_msg). 同主机模式校验单条; 子类覆盖."""
        if not login.get("host"):
            return False, "请填写 SSH 主机"
        if not login.get("password"):
            return False, "请填写 SSH 密码"
        return True, ""

    def _session_key_extra(self):
        """断点会话 key 的额外片段; 跨服务器模式返回两侧主机标识以隔离会话库."""
        return ""

    # ---------- SSH 参数 ----------
    def _collect_login(self):
        if self.mode == MODE_LOCAL_LOCAL:
            return {}
        port = int(self.var_port.get())
        return {
            "host": self.var_host.get().strip(),
            "port": port,
            "user": self.var_user.get().strip(),
            "password": self.var_pwd.get(),
        }

    # ---------- 开始 / 中止 ----------
    def _reset_tabs(self):
        for k, tree in self.trees.items():
            for it in tree.get_children():
                tree.delete(it)
            self.tab_count[k] = 0
            self.tab_rows[k] = 0
            self._update_count_label(k)
        self.limit_warned.clear()

    def _update_count_label(self, k):
        self.count_labels[k].configure(text=f"共 {self.tab_count[k]} 条")

    def _start(self):
        if not self.pairs:
            if not self._add_pair(silent=True):
                messagebox.showerror("错误", "请至少添加一个目录对")
                return

        # SSH 校验
        login = {}
        if self.mode != MODE_LOCAL_LOCAL:
            try:
                login = self._collect_login()
            except Exception as e:
                messagebox.showerror("SSH 错误", str(e))
                return
            _ok, _err = self._validate_login(login)
            if not _ok:
                messagebox.showerror("错误", _err)
                return
        try:
            threshold = float(self.var_threshold.get())
            assert 0 <= threshold <= 100
            hw = int(self.var_hash.get())
            rj = int(self.var_rjobs.get())
            assert 1 <= hw <= 64 and 1 <= rj <= 64
        except Exception:
            messagebox.showerror("错误", "参数不合法")
            return

        os.makedirs(self.log_dir, exist_ok=True)
        csv_out = self.var_csv.get() if self.var_csv_enable.get() else ""

        # ---- 断点会话: 同一目录对/阈值/对比层级复用同一个会话库 ----
        import hashlib as _hl
        compare_level = self._compare_level()
        key_src = "|".join(
            [self.mode]
            + [f"{p['side_a_dir']}<->{p['side_b_dir']}" for p in self.pairs]
            + [f"th={threshold}", f"lv={compare_level}",
               self._session_key_extra()])
        skey = _hl.md5(key_src.encode("utf-8",
                                      errors="surrogateescape")).hexdigest()[:16]
        sess_dir = os.path.join(self.log_dir, "sessions")
        os.makedirs(sess_dir, exist_ok=True)
        session_path = os.path.join(
            sess_dir, f"{self.mode}_{_dirs_tag(self.pairs)}_{skey}.db")
        # 旧命名(仅哈希)的会话库自动改名, 保留已有断点进度
        _old_session = os.path.join(sess_dir, f"{self.mode}_{skey}.db")
        if not os.path.exists(session_path) and os.path.exists(_old_session):
            try:
                os.replace(_old_session, session_path)
            except OSError:
                session_path = _old_session

        csv_append = False
        if os.path.exists(session_path):
            try:
                probe = SessionStore(session_path)
                done_n = probe.done_count()
                meta_csv = probe.get_meta("csv_path", "") or ""
                probe.close()
                if done_n:
                    ans = messagebox.askyesnocancel(
                        "发现未完成的对比",
                        f"检测到相同目录对的历史进度:\n"
                        f"已完成 {done_n} 个文件的比对。\n\n"
                        f"「是」继续上次进度(推荐)\n"
                        f"「否」重新开始(清空历史进度)\n"
                        f"「取消」不开始")
                    if ans is None:
                        return
                    if ans:
                        csv_append = True
                        if not csv_out and meta_csv:
                            csv_out = meta_csv
                    else:
                        st = SessionStore(session_path)
                        st.reset()
                        # 重新开始 => 换新 run_id, 使上一轮已执行的任务库不再复用
                        st.set_meta({"run_id": uuid.uuid4().hex})
                        st.close()
            except Exception as e:
                self._log(f"[断点] 读取历史会话失败, 本次重新开始: {e}")

        # 所有 return 路径已走完, 现在才禁用按钮 + 重置界面
        self._reset_tabs()
        self.txt_log.delete("1.0", "end")
        self.pb["value"] = 0
        self.var_status.set("运行中...")
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.stop_flag.clear()

        self.thread = threading.Thread(
            target=compare_worker,
            args=(self.mode, self.stop_flag, self.app.queue,
                  [dict(p) for p in self.pairs], login,
                  threshold, csv_out, hw, rj, self.log_dir,
                  bool(self.var_external.get()),
                  session_path, csv_append, compare_level),
            daemon=True,
        )
        self.thread.start()

    def _stop(self):
        if self.thread and self.thread.is_alive():
            self.stop_flag.set()
            self.var_status.set("中止中...")

    # ---------- 文件操作 ----------
    def _collect_op_items(self):
        path_key = "side_a" if self.var_side.get() == "a" else "side_b"
        kinds = [k for k, v in self.op_vars.items() if v.get()]
        seen, items = set(), []
        for k in kinds:
            for e in (self.last_report or {}).get("entries", {}).get(k, []):
                src = e.get(path_key, "")
                if not src or src in seen:
                    continue
                seen.add(src)
                items.append((e["rel"], src, e["label"], k))
        return items, kinds

    def _open_result_store(self):
        """打开本轮对比的结果明细库(全量, 不受内存上限)"""
        p = (self.last_report or {}).get("result_db") or ""
        if p and os.path.exists(p):
            try:
                return ResultStore(p)
            except Exception as e:
                self._log(f"[结果] 明细库打开失败, 使用内存结果: {e}")
        return None

    def _preview(self):
        if not self.last_report:
            messagebox.showwarning("无数据", "请先对比")
            return
        side = self.var_side.get()
        kinds = [k for k, v in self.op_vars.items() if v.get()]
        res = self._open_result_store()
        try:
            if res is not None:
                total = res.count(kinds, side)
                head = res.head_items(kinds, side, 60)
                per_kind = [(k, res.count([k], side)) for k in kinds]
            else:
                items, _kinds = self._collect_op_items()
                total = len(items)
                head = items[:60]
                per_kind = [(k, sum(1 for it in items if it[3] == k))
                            for k in kinds]
        finally:
            if res is not None:
                res.close()
        if not total:
            messagebox.showinfo("空", "所选类别/侧面无文件")
            return
        act = self.var_action.get()
        lines = [f"模式: {self.mode}", f"动作: {'删除' if act=='delete' else '剪切'}",
                 f"目标侧: side {side.upper()}",
                 f"文件数: {total}"]
        for k, n in per_kind:
            lines.append(f"      {k}: {n}")
        if act == "move":
            lines.append(f"归档根: {self.var_archive.get()}")
        lines.append("-" * 50)
        for rel, src, label, k in head:
            lines.append(f"  [{k}][{label}] {src}")
        if total > len(head):
            lines.append(f"  ... 还有 {total - len(head)} 个")

        top = tk.Toplevel(self)
        top.title("操作预览")
        top.geometry("760x540")
        txt = tk.Text(top, wrap="none", font=("Consolas", 10))
        vs = ttk.Scrollbar(top, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=vs.set)
        txt.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")
        txt.insert("1.0", "\n".join(lines))
        txt.configure(state="disabled")

    def _run_op(self):
        if not self.last_report:
            messagebox.showwarning("无数据", "请先对比")
            return
        side = self.var_side.get()
        kinds = [k for k, v in self.op_vars.items() if v.get()]
        res = self._open_result_store()
        try:
            total = (res.count(kinds, side) if res is not None
                     else len(self._collect_op_items()[0]))
        finally:
            if res is not None:
                res.close()
        if not total:
            messagebox.showinfo("空", "所选类别/侧面无文件")
            return
        act = self.var_action.get()
        archive = self.var_archive.get().strip()
        if act == "move" and not archive:
            messagebox.showerror("参数", "剪切必须填归档根目录")
            return

        login = {}
        # 判断目标侧是否需要 SSH
        target_need_ssh = False
        for p in (self.last_report.get("pairs") or []):
            st = p.get("side_a_type" if side == "a" else "side_b_type")
            if st == "remote":
                target_need_ssh = True
                break
        if target_need_ssh:
            try:
                login = self._collect_login()
            except Exception as e:
                messagebox.showerror("SSH 错误", str(e))
                return

        if not messagebox.askyesno(
                "⚠ 危险操作",
                f"side {side.upper()} 的 {total} 个文件\n"
                f"将{'永久删除' if act=='delete' else '剪切到归档'}!\n\n"
                f"动作: {'删除' if act=='delete' else '剪切'}\n"
                f"类别: {kinds}\n"
                f"归档根: {archive or '(N/A)'}\n\n确定?"):
            return

        self.txt_op_log.delete("1.0", "end")
        try:
            self.nb_log.select(1)   # 自动切到「操作日志」页
        except Exception:
            pass
        self.pb_op["value"] = 0
        self.var_op_status.set("执行中...")
        self.btn_run.configure(state="disabled")
        self.btn_preview.configure(state="disabled")
        self.btn_op_stop.configure(state="normal")
        self.op_stop_flag.clear()

        self.op_thread = threading.Thread(
            target=op_worker,
            args=(self.mode, self.op_stop_flag, self.app.queue,
                  self.last_report, kinds, side, act, archive, login,
                  self.log_dir),
            daemon=True,
        )
        self.op_thread.start()

    def _stop_op(self):
        if self.op_thread and self.op_thread.is_alive():
            self.op_stop_flag.set()
            self.var_op_status.set("中止中...")

    # ---------- 导出 ----------
    def _export_tab(self, k):
        if not self.last_report:
            return
        if k in DUP_SCOPES:
            scope = DUP_SCOPES[k]
            info = (self.last_report.get("duplicates") or {}).get(scope) or {}
            if not info.get("total"):
                messagebox.showinfo("空", "该页无记录")
                return
            path = filedialog.asksaveasfilename(
                title=f"导出 {TAB_FULL_TITLE[k]}", defaultextension=".csv",
                initialfile=f"{self.mode}_{k}.csv",
                filetypes=[("CSV", "*.csv")])
            if not path:
                return
            res = self._open_result_store()
            try:
                if res is not None and res.dup_total(scope):
                    # 从结果明细库导出全量重复路径(不受内存 200000 条上限)
                    n = 0
                    db_total = res.dup_total(scope)
                    with open(path, "w", newline="",
                              encoding="utf-8-sig") as f:
                        w = _csv.writer(f)
                        w.writerow([
                            f"# duplicate paths (side {scope.upper()}) "
                            f"generated at "
                            f"{datetime.datetime.now().isoformat(timespec='seconds')}"])
                        w.writerow([
                            f"# total rel_paths: {db_total}, "
                            f"listed rel_paths: {db_total}, truncated: False"])
                        for p in self.last_report.get("pairs", []):
                            w.writerow([
                                f"# pair [{p['label']}] {p['side_a_dir']} "
                                f"<-> {p['side_b_dir']}"])
                        w.writerow([])
                        w.writerow(["scope", "rel_path", "occurrences",
                                    "pair_label", "full_path"])
                        for rel, occ, labels_j, paths_j in res.iter_dups(scope):
                            labels = json.loads(labels_j or "[]")
                            paths = json.loads(paths_j or "[]")
                            for i, fp in enumerate(paths):
                                w.writerow([
                                    scope, rel, occ,
                                    labels[i] if i < len(labels) else "", fp])
                                n += 1
                else:
                    n = core.export_duplicates_csv(
                        self.last_report, scope, path)
                self._log(f"[导出] {k}: {n} 条 -> {path}")
            except Exception as e:
                messagebox.showerror("失败", str(e))
            finally:
                if res is not None:
                    res.close()
            return

        res = self._open_result_store()
        db_total = res.counts().get(k, 0) if res is not None else 0
        entries = self.last_report.get("entries", {}).get(k) or []
        if not db_total and not entries:
            if res is not None:
                res.close()
            messagebox.showinfo("空", "该页无记录")
            return
        path = filedialog.asksaveasfilename(
            title=f"导出 {TAB_FULL_TITLE[k]}", defaultextension=".csv",
            initialfile=f"{self.mode}_{k}.csv",
            filetypes=[("CSV", "*.csv")])
        if not path:
            if res is not None:
                res.close()
            return
        try:
            if res is not None:
                # 从结果明细库导出全量(不受内存 20W 上限)
                n = 0
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    w = _csv.writer(f)
                    w.writerow([
                        f"# compare_dirs report generated at "
                        f"{datetime.datetime.now().isoformat(timespec='seconds')}"]
                    )
                    w.writerow([
                        f"# similarity_threshold: "
                        f"{self.last_report.get('threshold', '')}%"])
                    w.writerow([
                        f"# compare_level: "
                        f"{self.last_report.get('compare_level', '')}"])
                    w.writerow([f"# kinds: {k}"])
                    for p in self.last_report.get("pairs", []):
                        w.writerow([
                            f"# pair [{p['label']}] ({p['side_type']}) "
                            f"{p['side_a_dir']} <-> {p['side_b_dir']}"])
                    w.writerow([])
                    w.writerow(core.CSV_HEADER)
                    status = core._STATUS_BY_KIND.get(k, k.upper())
                    for r in res.iter_rows(k):
                        w.writerow([r[0], status, r[1], r[2], r[3],
                                    r[4], r[5], r[6], r[7], r[8], r[9]])
                        n += 1
                extra = ""
            else:
                n = core.export_entries_csv(self.last_report, [k], path)
                extra = ""
                if k in (self.last_report.get("truncated") or []):
                    extra = f" (完整见 {self.last_report.get('csv_path', '')})"
            messagebox.showinfo("已导出", f"{n} 条{extra} ->\n{path}")
            self._log(f"[导出] {k}: {n} 条 -> {path}")
        except Exception as e:
            messagebox.showerror("失败", str(e))
        finally:
            if res is not None:
                res.close()

    # ---------- 日志 ----------
    def _log(self, msg):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.txt_log.insert("end", f"[{ts}] {msg}\n")
        self.txt_log.see("end")


# ===========================================================================
# 跨服务器远程对比 Tab: side A / side B 分别连接不同 SSH 主机
# ===========================================================================
class CrossRemoteTab(ModeTab):
    """保留原「同主机 A 目录 vs B 目录」之外, 新增「远程1 vs 远程2」跨主机对比.

    底层 side_type 仍为 remote-remote; 用独立 mode key(MODE_CROSS)做 GUI 消息
    路由与断点会话隔离; 每个 pair 挂 client_a / client_b 两个不同主机的连接.
    """

    def __init__(self, master, log_dir, app):
        super().__init__(master, MODE_CROSS, log_dir, app)

    # ---------- UI: 两个 SSH 连接块 ----------
    def _build_ssh(self, parent):
        fa = ttk.LabelFrame(parent, text="SSH 连接 — side A (远程主机 1)")
        fa.pack(fill="x")
        self._ssh_fields(fa, "a")
        fb = ttk.LabelFrame(parent, text="SSH 连接 — side B (远程主机 2)")
        fb.pack(fill="x", pady=(4, 0))
        self._ssh_fields(fb, "b")

    def _ssh_fields(self, frm, which):
        frm.columnconfigure(1, weight=1)
        frm.columnconfigure(5, weight=1)
        ttk.Label(frm, text="主机:").grid(row=0, column=0, sticky="e", padx=4, pady=2)
        setattr(self, f"var_host_{which}", tk.StringVar(value="192.168.212.151"))
        ttk.Entry(frm, textvariable=getattr(self, f"var_host_{which}"),
                  width=18).grid(row=0, column=1, sticky="we", padx=4, pady=2)
        ttk.Label(frm, text="端口:").grid(row=0, column=2, sticky="e", padx=4, pady=2)
        setattr(self, f"var_port_{which}", tk.StringVar(value="22"))
        ttk.Entry(frm, textvariable=getattr(self, f"var_port_{which}"),
                  width=5).grid(row=0, column=3, sticky="w", padx=4, pady=2)
        ttk.Label(frm, text="用户:").grid(row=0, column=4, sticky="e", padx=4, pady=2)
        setattr(self, f"var_user_{which}", tk.StringVar(value="root"))
        ttk.Entry(frm, textvariable=getattr(self, f"var_user_{which}"),
                  width=14).grid(row=0, column=5, sticky="we", padx=4, pady=2)
        ttk.Label(frm, text="密码:").grid(row=0, column=6, sticky="e", padx=4, pady=2)
        setattr(self, f"var_pwd_{which}", tk.StringVar())
        ttk.Entry(frm, textvariable=getattr(self, f"var_pwd_{which}"),
                  show="*", width=14).grid(row=0, column=7, sticky="we", padx=4, pady=2)

    # ---------- 登录信息 ----------
    def _login_for(self, which):
        return {
            "host": getattr(self, f"var_host_{which}").get().strip(),
            "port": int(getattr(self, f"var_port_{which}").get()),
            "user": getattr(self, f"var_user_{which}").get().strip(),
            "password": getattr(self, f"var_pwd_{which}").get(),
        }

    def _collect_login(self):
        return {"cross": True,
                "a": self._login_for("a"),
                "b": self._login_for("b")}

    def _validate_login(self, login):
        for w, tag in (("a", "side A"), ("b", "side B")):
            li = login[w]
            if not li.get("host"):
                return False, f"请填写 {tag} 的 SSH 主机"
            if not li.get("password"):
                return False, f"请填写 {tag} 的 SSH 密码"
        return True, ""

    def _session_key_extra(self):
        la, lb = self._login_for("a"), self._login_for("b")
        return f"A={la['host']}:{la['port']}|B={lb['host']}:{lb['port']}"

    # ---------- 目录对: 底层 side_type 用 remote-remote ----------
    def _add_pair(self, silent=False):
        a = self.var_a.get().strip()
        b = self.var_b.get().strip()
        if not a or not b:
            if not silent:
                messagebox.showerror("错误", "请填写 side A 和 side B")
            return False
        pair = core.make_pair("", a, b, MODE_REMOTE_REMOTE)
        for p in self.pairs:
            if p["side_a_dir"] == pair["side_a_dir"] \
               and p["side_b_dir"] == pair["side_b_dir"]:
                if not silent:
                    messagebox.showinfo("已存在", "该目录对已在列表")
                return True
        self.pairs.append(pair)
        self._refresh_pairs()
        self._log(f"[目录对] + {pair['label']}  {pair['side_a_dir']} <-> {pair['side_b_dir']}")
        return True


# ===========================================================================
# 主应用
# ===========================================================================

class FileCompareApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("文件对比工具 v1.0")
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        # 按屏幕实际可用区域自适应(小屏 1366x768 也能完整显示,不被裁掉底部)
        w = max(1000, min(sw - 40, 1500))
        h = max(640, min(sh - 90, 960))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 20)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(980, 620)

        # 关闭窗口时清扫描缓存 (分桶模式残留 tmpdir 一起清理)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.queue: queue.Queue = queue.Queue()
        self.tabs: Dict[str, ModeTab] = {}

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        try:
            style.configure("TNotebook.Tab", padding=(14, 5),
                            font=("Microsoft YaHei", 11, "bold"))
        except Exception:
            pass

        top = ttk.Notebook(self)
        top.pack(fill="both", expand=True, padx=6, pady=6)
        self.top_nb = top

        for mode, title, log_dir in TABS:
            os.makedirs(log_dir, exist_ok=True)
            frm = ttk.Frame(top)
            top.add(frm, text=title)
            mt = ModeTab(frm, mode, log_dir, self)
            mt.pack(fill="both", expand=True)
            self.tabs[mode] = mt

        # ---- 跨服务器远程对比 (side A / side B 为不同 SSH 主机) ----
        cross_dir = os.path.join("logs", MODE_CROSS)
        os.makedirs(cross_dir, exist_ok=True)
        frm_cr = ttk.Frame(top)
        top.add(frm_cr, text="⑥  跨服务器远程对比")
        crt = CrossRemoteTab(frm_cr, cross_dir, self)
        crt.pack(fill="both", expand=True)
        self.tabs[MODE_CROSS] = crt

        # ---- 独立功能 TAB (与对比逻辑完全解耦) ----
        from download_tabs import SshDownloadTab, DbDownloadTab
        frm_dl = ttk.Frame(top)
        top.add(frm_dl, text="④  SSH 目录下载")
        SshDownloadTab(frm_dl).pack(fill="both", expand=True)
        frm_db = ttk.Frame(top)
        top.add(frm_db, text="⑤  数据库路径下载")
        DbDownloadTab(frm_db).pack(fill="both", expand=True)

        top.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self.after(100, self._drain)

    def _on_tab_changed(self, _event=None):
        """切换 Tab 后重新把该 Tab 的左右分成 50/50"""
        try:
            frm = self.nametowidget(self.top_nb.select())
        except Exception:
            return
        for t in self.tabs.values():
            if t.master is frm:
                self.after(80, t.reset_split)
                break

    def _apply_sash(self, pane):
        try:
            w = pane.winfo_width()
            if w > 400:
                pane.sashpos(0, int(w * 0.5))
        except Exception:
            pass

    def _on_close(self):
        """窗口关闭: 清扫描缓存 (含分桶模式残留 tmpdir) 并退出."""
        try:
            core.clear_scan_cache()
        except Exception:
            pass
        self.destroy()

    def _handle_msg(self, msg):
        mode = msg[0]
        rest = msg[1:]
        t = self.tabs.get(mode)
        if t is None:
            return
        kind = rest[0]

        if kind == "log":
            t._log(rest[1])

        elif kind == "progress":
            t.pb["value"] = rest[1]
            if len(rest) > 2:
                t.var_status.set(rest[2])

        elif kind == "row":
            _, k, uid, disp, det = rest
            tr = t.trees[k]
            if t.tab_rows[k] < UI_ROW_LIMIT and not tr.exists(uid):
                tr.insert("", "end", iid=uid, text=disp,
                          values=(det,), tags=(k,))
                t.tab_rows[k] += 1
            elif t.tab_rows[k] >= UI_ROW_LIMIT and k not in t.limit_warned:
                t.limit_warned.add(k)
                t._log(f"[提示] {TAB_FULL_TITLE[k]} 超 {UI_ROW_LIMIT} 行,完整看 CSV")

        elif kind == "row_count":
            # 计数按批上报, 避免大结果集逐条推送压垮界面
            _, k, n = rest
            t.tab_count[k] += n
            t._update_count_label(k)

        elif kind == "done":
            ok = rest[1]
            t.btn_start.configure(state="normal")
            t.btn_stop.configure(state="disabled")
            t.var_status.set("完成 ✓" if ok else "失败 ✗")
            t.pb["value"] = 100 if ok else t.pb["value"]
            if ok and len(rest) > 2 and isinstance(rest[2], dict):
                t.last_report = rest[2]
                counts = t.last_report.get("counts", {})
                # 用最终统计强制校准各页签计数, 避免批量上报遗漏导致计数不准
                for k, _t, _c in RESULT_TABS:
                    if k in DUP_SCOPES:
                        continue
                    t.tab_count[k] = counts.get(k, 0)
                    t._update_count_label(k)
                for k in ("matched", "similar", "differs"):
                    if k in t.op_btns:
                        t.op_btns[k].configure(
                            text=f"{t.op_btns[k].cget('text').rsplit(' (',1)[0]} "
                                 f"({counts.get(k, 0)})")
                # dup tabs
                for dup_k, scope in DUP_SCOPES.items():
                    info = (t.last_report.get("duplicates") or {}).get(scope) or {}
                    tr = t.trees.get(dup_k)
                    if tr is None:
                        continue
                    for it in tr.get_children():
                        tr.delete(it)
                    shown = 0
                    for e in (info.get("entries") or [])[:UI_ROW_LIMIT]:
                        labels = e.get("labels") or []
                        detail = (f"{len(e['paths'])} 处: "
                                  + " | ".join(f"[{lab}] {p}"
                                               for lab, p in zip(labels, e["paths"])))
                        uid = f"{dup_k}:{e['rel']}"
                        tr.insert("", "end", iid=uid, text=e["rel"],
                                  values=(detail,), tags=(dup_k,))
                        shown += 1
                    t.tab_count[dup_k] = info.get("total", 0)
                    t.tab_rows[dup_k] = shown
                    t._update_count_label(dup_k)

                t.var_op_status.set("对比完成,可执行文件操作")
                t.btn_run.configure(state="normal")
                t.btn_preview.configure(state="normal")
                t._log("[提示] 结果已缓存")
            elif not ok:
                messagebox.showerror("失败", str(rest[2])[:600] if len(rest) > 2 else "")

        elif kind == "op_log":
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            t.txt_op_log.insert("end", f"[{ts}] {rest[1]}\n")
            t.txt_op_log.see("end")

        elif kind == "op_progress":
            t.pb_op["value"] = rest[1]
            if len(rest) > 2:
                t.var_op_status.set(rest[2])

        elif kind == "op_done":
            ok = rest[1]
            t.btn_run.configure(state="normal")
            t.btn_preview.configure(state="normal")
            t.btn_op_stop.configure(state="disabled")
            t.var_op_status.set("操作完成 ✓" if ok else "操作失败 ✗")

    def _drain(self):
        try:
            while True:
                try:
                    msg = self.queue.get_nowait()
                except queue.Empty:
                    break
                # 单条消息异常不能中断后续消息处理, 否则计数/日志会整体停更
                try:
                    self._handle_msg(msg)
                except Exception:
                    traceback.print_exc()
        finally:
            self.after(100, self._drain)


# ===========================================================================
# 入口
# ===========================================================================

if __name__ == "__main__":
    FileCompareApp().mainloop()
