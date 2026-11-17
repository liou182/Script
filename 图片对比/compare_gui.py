#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Windows 本地 <-> Linux 远程  文件对比工具  (图形界面版)

支持:
  - 多个「本地目录 <-> 远程目录」目录对
  - 结果分类: 内容一致(MD5) / 相似(MD5不同但二次比对相似) / 内容不同 /
              仅本地存在 / 仅远程存在
  - 跨目录重复路径: 本地多个目录之间、远程多个目录之间相对路径相同的文件
  - CSV 报告导出
  - 远程清理: 删除 / 剪切到归档目录 (仅作用于 MD5 一致的文件)

启动:  python compare_gui.py
"""

import os
import posixpath
import queue
import threading
import traceback
import datetime
from typing import List, Dict, Tuple
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import compare_files as core


# 结果 Tab 定义: (key, 标题, 颜色)
TAB_SPECS = [
    ("matched",     "内容一致",   "#38761d"),
    ("similar",     "相似",       "#8a6d00"),
    ("differs",     "同名内容不同",   "#990000"),
    ("only_local",  "仅本地",     "#a61c00"),
    ("only_remote", "仅远程",     "#b45f06"),
    ("dup_local",   "本地重复",   "#1c4587"),
    ("dup_remote",  "远程重复",   "#674ea7"),
]

# 结果表格 Tab 的完整名称（用于导出对话框标题等）
TAB_FULL_TITLE = {
    "matched": "内容一致(MD5)",
    "similar": "相似(MD5不同)",
    "differs": "同名内容不同",
    "only_local": "仅本地存在",
    "only_remote": "仅远程存在",
    "dup_local": "本地重复路径",
    "dup_remote": "远程重复路径",
}

# 重复路径结果 Tab -> report["duplicates"] 中的 scope
DUP_SCOPES = {"dup_local": "local", "dup_remote": "remote"}


def format_detail(kind: str, entry: Dict) -> str:
    """生成结果表格的详情列"""
    if kind == "matched":
        return f"MD5 {entry['local_md5']}"
    if kind == "similar":
        sec = entry.get("secondary") or {}
        return (f"相似度 {sec.get('score')}% ({sec.get('method')}) "
                f"{sec.get('note', '')}")
    if kind == "differs":
        if entry.get("error"):
            return f"错误: {entry['error']}"
        sec = entry.get("secondary") or {}
        lm = (entry.get("local_md5") or "")[:10]
        rm = (entry.get("remote_md5") or "")[:10]
        prefix = ""
        if sec.get("method") not in (None, "", "none"):
            prefix = f"相似度 {sec.get('score')}%  "
        return f"{lm}.. vs {rm}.. | {prefix}{sec.get('note', '')}"
    if kind == "only_local":
        return entry["local"]
    return entry["remote"]


OP_KINDS = [
    ("matched",     "内容一致(MD5)", "#38761d"),
    ("similar",     "相似(MD5不同)", "#8a6d00"),
    ("differs",     "同名内容不同",  "#990000"),
]

UI_ROW_LIMIT = 3000   # 每个结果页最多渲染的行数，避免几十万行撑爆 Tk 内存


def collect_op_items(report: Dict,
                     kinds: List[str]) -> List[Tuple[str, str, str, str]]:
    """
    远程操作条目，可跨多个类别选择。
    只包含"本地和远程都存在"的类别: matched / similar / differs。
    返回 [(rel_for_dst, src_abs, label, kind)]

    说明:
      - 归档统一放在归档根下（保持原相对路径），不再按目录对标签分子目录
      - 多个目录对指向同一远程目录时，同一源文件只保留一次，避免重复 mv 报错
    """
    seen = set()
    items: List[Tuple[str, str, str, str]] = []
    for kind in kinds:
        for e in report["entries"].get(kind, []):
            src = e["remote"]
            if not src or src in seen:
                continue
            seen.add(src)
            items.append((e["rel"], src, e["label"], kind))
    return items


# ---------------------------------------------------------------------------
# 后台线程: 扫描 + 对比
# ---------------------------------------------------------------------------

def compare_worker(stop_flag: threading.Event,
                   ui_queue: queue.Queue,
                   pairs: List[Dict],
                   host: str, port: int,
                   user: str, password: str, key_file: str,
                   threshold: float,
                   csv_out: str = "",
                   hash_workers: int = 8,
                   remote_jobs: int = 4):
    def log(msg):
        ui_queue.put(("log", msg))

    multi = len(pairs) > 1

    def row_cb(kind, entry):
        display = (f"[{entry['label']}] {entry['rel']}" if multi
                   else entry["rel"])
        ui_queue.put(("row", kind,
                      f"{entry['pair']}:{entry['rel']}",
                      display, format_detail(kind, entry)))

    try:
        log(f"[1/2] 连接 {host}:{port} -> {user}")
        client = core.build_ssh_client(
            host=host, port=port, username=user,
            password=password or None,
            key_file=key_file or None,
        )
        try:
            log(f"[2/2] 开始对比 {len(pairs)} 个目录对 "
                f"(本地哈希线程 {hash_workers} / 远程并发 {remote_jobs})")
            report = core.compare_pairs(
                client, pairs,
                threshold=threshold,
                progress_cb=lambda pct, text: ui_queue.put(
                    ("progress", pct, text)),
                row_cb=row_cb,
                stop_flag=stop_flag,
                csv_path=(csv_out.strip() if csv_out and csv_out.strip()
                          else None),
                hash_workers=hash_workers,
                remote_jobs=remote_jobs,
            )

            for p in report["pairs"]:
                line = (f"  [{p['label']}] 本地 {p['local_count']} / "
                        f"远程 {p['remote_count']} / 同名 {p['common']}")
                if p["error"]:
                    line += f"   错误: {p['error']}"
                log(line)

            c = report["counts"]
            log("-" * 60)
            log(f"汇总  内容一致={c['matched']}  相似={c['similar']}  "
                f"同名内容不同={c['differs']}  仅本地={c['only_local']}  "
                f"仅远程={c['only_remote']}")

            dup = report.get("duplicates") or {}
            for scope, name in (("local", "本地"), ("remote", "远程")):
                info = dup.get(scope) or {}
                if info:
                    line = f"{name}重复路径: {info.get('total', 0)} 条"
                    if info.get("truncated"):
                        line += (f"（明细超过 {info.get('keep_limit', 0)} 条，"
                                 f"请导出该页查看完整数据）")
                    log(line)

            if report.get("csv_path"):
                log(f"[CSV] 报告已写入: {report['csv_path']}")
            if report.get("truncated"):
                log(f"[注意] 类别 {report['truncated']} 超过内存保留上限 "
                    f"{report.get('keep_limit')} 条，界面仅显示前 "
                    f"{report.get('keep_limit')} 条，完整记录以 CSV 为准")

            ui_queue.put(("done", True, report))

        finally:
            client.close()
            log("SSH 连接已关闭.")

    except Exception:
        tb = traceback.format_exc()
        log("发生错误:\n" + tb)
        ui_queue.put(("done", False, tb))


# ---------------------------------------------------------------------------
# 后台线程: 远程文件操作
# ---------------------------------------------------------------------------

def op_worker(stop_flag: threading.Event,
              ui_queue: queue.Queue,
              report: Dict,
              kinds: List[str],         # ["matched","similar","differs"] 子集
              action: str,              # "delete" | "move"
              archive_root: str,
              login: Dict):
    import csv as _csv

    log_dir = os.path.join(os.getcwd(), "op_logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception:
        log_dir = os.getcwd()
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(log_dir, f"op_audit_{stamp}.log")
    csv_path = os.path.join(log_dir, f"op_audit_{stamp}.csv")

    log_f = open(log_path, "a", encoding="utf-8")
    csv_f = open(csv_path, "w", newline="", encoding="utf-8-sig")
    csv_w = _csv.writer(csv_f)
    csv_w.writerow(["time", "action", "kind", "pair", "src", "dst",
                    "result", "note"])
    csv_f.flush()

    def log(msg):
        ui_queue.put(("op_log", msg))
        try:
            log_f.write(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
                        f"{msg}\n")
            log_f.flush()
        except Exception:
            pass

    def audit(kind, pair, src, dst, result, note=""):
        try:
            csv_w.writerow([
                datetime.datetime.now().isoformat(timespec="seconds"),
                action, kind, pair, src, dst, result, note,
            ])
            csv_f.flush()
        except Exception:
            pass

    try:
        items = collect_op_items(report, kinds)
        if not items:
            log("所选类别下没有可操作的远程文件。")
            ui_queue.put(("op_done", True))
            return

        log(f"[1/2] 将对 {len(items)} 个远程文件执行: "
            f"{'删除' if action == 'delete' else '剪切到归档'}")
        for kind in kinds:
            n = sum(1 for it in items if it[3] == kind)
            log(f"      类别 {kind}: {n} 个")
        if action == "move":
            log(f"      归档根: {archive_root}")
            for rel, src, label, kind in items[:8]:
                log(f"        [{kind}][{label}] {src} -> "
                    f"{posixpath.join(archive_root, rel)}")
            if len(items) > 8:
                log(f"        ... 还有 {len(items) - 8} 个")

        src_meta = {src: (kind, label) for _rel, src, label, kind in items}

        log(f"[2/2] 连接 {login['host']}:{login['port']} -> {login['user']}")
        client = core.build_ssh_client(
            host=login["host"], port=login["port"],
            username=login["user"],
            password=login.get("password"),
            key_file=login.get("key_file"),
        )
        try:
            if action == "delete":
                paths = [src for _rel, src, _label, _kind in items]

                def _progress(idx, total, path, _kind):
                    ui_queue.put(("op_progress",
                                  int(idx / max(total, 1) * 100),
                                  f"删除中 {idx}/{total}"))

                result = core.remote_delete(client, paths,
                                            progress_cb=_progress)
                for ok_p in result["ok"]:
                    kind, label = src_meta.get(ok_p, ("", ""))
                    audit(kind, label, ok_p, "", "OK")
                    log(f"  ✓ 删除 {ok_p}")
                for fail_msg in result["fail"]:
                    kind, label, src = "", "", ""
                    for s, (k, l) in src_meta.items():
                        if fail_msg.startswith(s):
                            kind, label, src = k, l, s
                            break
                    audit(kind, label, src, "", "FAIL", fail_msg)
                    log(f"  ✗ {fail_msg}")
                log(f"汇总: 成功 {len(result['ok'])} / "
                    f"失败 {len(result['fail'])}")
                audit("", "", "", "", "SUMMARY",
                      f"delete ok={len(result['ok'])} "
                      f"fail={len(result['fail'])}")

            else:
                move_items = [(rel, src) for rel, src, _label, _kind in items]

                def _progress(idx, total, src, _kind):
                    ui_queue.put(("op_progress",
                                  int(idx / max(total, 1) * 100),
                                  f"剪切中 {idx}/{total}"))

                result = core.remote_move_list(client, move_items,
                                               archive_root,
                                               progress_cb=_progress)
                for src, dst in result["ok"]:
                    kind, label = src_meta.get(src, ("", ""))
                    audit(kind, label, src, dst, "OK")
                    log(f"  ✓ {src} -> {dst}")
                for fail_msg in result["fail"]:
                    kind, label, src = "", "", ""
                    for s, (k, l) in src_meta.items():
                        if fail_msg.startswith(s):
                            kind, label, src = k, l, s
                            break
                    audit(kind, label, src, "", "FAIL", fail_msg)
                    log(f"  ✗ {fail_msg}")
                log(f"汇总: 成功 {len(result['ok'])} / "
                    f"失败 {len(result['fail'])}")
                audit("", "", "", "", "SUMMARY",
                      f"move ok={len(result['ok'])} "
                      f"fail={len(result['fail'])}")

            log(f"[审计] 操作日志: {log_path}")
            log(f"[审计] 操作明细: {csv_path}")
            ui_queue.put(("op_done", True))

        finally:
            client.close()
            log("SSH 连接已关闭.")

    except Exception:
        tb = traceback.format_exc()
        log("发生错误:\n" + tb)
        ui_queue.put(("op_done", False))

    finally:
        try:
            log_f.close()
            csv_f.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class CompareApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("文件对比工具  -  Windows 本地 vs Linux 远程 (多目录)")
        # 按屏幕宽度自适应加宽，给右侧运行日志留出更宽的空间
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        win_w = max(1200, min(int(sw * 0.82), 1600))
        win_h = max(820, min(int(sh * 0.86), 960))
        self.geometry(f"{win_w}x{win_h}")
        self.minsize(1080, 700)

        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop_flag = threading.Event()
        self._op_stop_flag = threading.Event()
        self._last_report: dict | None = None
        self._last_login: dict = {}

        self._pairs: List[Dict] = []
        self._tab_index: Dict[str, int] = {}
        self._tab_title: Dict[str, str] = {}
        self._tab_count: Dict[str, int] = {k: 0 for k, _t, _c in TAB_SPECS}
        self._tab_rows: Dict[str, int] = {k: 0 for k, _t, _c in TAB_SPECS}
        self._limit_warned: set = set()

        self._build_ui()
        self.after(100, self._drain_queue)

    # -- UI 构建 -----------------------------------------------------------

    def _build_ui(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        # 标签栏紧凑化：结果页较多，缩小字体和内边距，避免后面的标签被挤出可视区
        try:
            style.configure("TNotebook.Tab", padding=(9, 2),
                            font=("Microsoft YaHei", 9))
        except tk.TclError:
            pass

        # 整体左右分栏: 左侧配置 + 结果, 右侧运行日志贯穿全高
        root_pane = ttk.Panedwindow(self, orient="horizontal")
        root_pane.pack(fill="both", expand=True, padx=(10, 6), pady=(10, 6))
        self.root_pane = root_pane

        left = ttk.Frame(root_pane)
        root_pane.add(left, weight=4)

        frm_cfg = ttk.LabelFrame(left, text="连接配置 & 目录对")
        frm_cfg.pack(fill="x", pady=(0, 4))
        frm_cfg.columnconfigure(1, weight=1)
        frm_cfg.columnconfigure(3, weight=1)

        # 主机 / 端口
        ttk.Label(frm_cfg, text="远程主机:").grid(
            row=0, column=0, sticky="e", padx=4, pady=2)
        self.var_host = tk.StringVar(value="192.168.1.100")
        ttk.Entry(frm_cfg, textvariable=self.var_host).grid(
            row=0, column=1, sticky="we", padx=4, pady=2)
        ttk.Label(frm_cfg, text="端口:").grid(
            row=0, column=2, sticky="e", padx=4, pady=2)
        self.var_port = tk.StringVar(value="22")
        ttk.Entry(frm_cfg, textvariable=self.var_port, width=7).grid(
            row=0, column=3, sticky="w", padx=4, pady=2)

        # 用户 / 认证方式
        ttk.Label(frm_cfg, text="用户名:").grid(
            row=1, column=0, sticky="e", padx=4, pady=2)
        self.var_user = tk.StringVar(value="root")
        ttk.Entry(frm_cfg, textvariable=self.var_user).grid(
            row=1, column=1, sticky="we", padx=4, pady=2)

        ttk.Label(frm_cfg, text="认证方式:").grid(
            row=1, column=2, sticky="e", padx=4, pady=2)
        self.var_auth = tk.StringVar(value="password")
        frm_auth = ttk.Frame(frm_cfg)
        frm_auth.grid(row=1, column=3, sticky="w", padx=4, pady=2)
        ttk.Radiobutton(frm_auth, text="密码", variable=self.var_auth,
                        value="password").pack(side="left")
        ttk.Radiobutton(frm_auth, text="私钥", variable=self.var_auth,
                        value="key").pack(side="left", padx=(8, 0))

        # 密码 / 私钥
        ttk.Label(frm_cfg, text="密码:").grid(
            row=2, column=0, sticky="e", padx=4, pady=2)
        self.var_pwd = tk.StringVar()
        ttk.Entry(frm_cfg, textvariable=self.var_pwd, show="*").grid(
            row=2, column=1, sticky="we", padx=4, pady=2)

        ttk.Label(frm_cfg, text="私钥文件:").grid(
            row=2, column=2, sticky="e", padx=4, pady=2)
        row_key = ttk.Frame(frm_cfg)
        row_key.grid(row=2, column=3, sticky="we", padx=4, pady=2)
        self.var_key = tk.StringVar()
        ttk.Entry(row_key, textvariable=self.var_key).pack(
            side="left", fill="x", expand=True)
        ttk.Button(row_key, text="...", width=3,
                   command=self._pick_key).pack(side="left", padx=(4, 0))

        # 待添加的目录
        ttk.Label(frm_cfg, text="本地目录:").grid(
            row=3, column=0, sticky="e", padx=4, pady=2)
        row_loc = ttk.Frame(frm_cfg)
        row_loc.grid(row=3, column=1, columnspan=3, sticky="we",
                     padx=4, pady=2)
        self.var_local = tk.StringVar()
        ttk.Entry(row_loc, textvariable=self.var_local).pack(
            side="left", fill="x", expand=True)
        ttk.Button(row_loc, text="选择...", width=7,
                   command=self._pick_local_dir).pack(side="left", padx=(4, 0))

        ttk.Label(frm_cfg, text="远程目录:").grid(
            row=4, column=0, sticky="e", padx=4, pady=2)
        row_rem = ttk.Frame(frm_cfg)
        row_rem.grid(row=4, column=1, columnspan=3, sticky="we",
                     padx=4, pady=2)
        self.var_remote = tk.StringVar(value="/home/")
        ttk.Entry(row_rem, textvariable=self.var_remote).pack(
            side="left", fill="x", expand=True)
        ttk.Button(row_rem, text="＋ 添加到列表", width=13,
                   command=self._add_pair).pack(side="left", padx=(4, 0))

        # 目录对列表
        frm_pairs = ttk.LabelFrame(frm_cfg, text="对比目录对")
        frm_pairs.grid(row=5, column=0, columnspan=4, sticky="we",
                       padx=4, pady=(4, 3))
        frm_pairs.columnconfigure(0, weight=1)

        self.tree_pairs = ttk.Treeview(
            frm_pairs, columns=("local", "remote"),
            show="tree headings", height=3, selectmode="extended")
        self.tree_pairs.heading("#0", text="标签", anchor="w")
        self.tree_pairs.heading("local", text="本地目录", anchor="w")
        self.tree_pairs.heading("remote", text="远程目录", anchor="w")
        self.tree_pairs.column("#0", width=200, stretch=False)
        self.tree_pairs.column("local", width=380, stretch=True)
        self.tree_pairs.column("remote", width=380, stretch=True)
        self.tree_pairs.grid(row=0, column=0, sticky="we")

        vs_pairs = ttk.Scrollbar(frm_pairs, orient="vertical",
                                 command=self.tree_pairs.yview)
        self.tree_pairs.configure(yscrollcommand=vs_pairs.set)
        vs_pairs.grid(row=0, column=1, sticky="ns")

        rows_btn = ttk.Frame(frm_pairs)
        rows_btn.grid(row=0, column=2, sticky="ns", padx=(6, 0))
        ttk.Button(rows_btn, text="删除选中", width=9,
                   command=self._remove_pair).pack(pady=(0, 4))
        ttk.Button(rows_btn, text="清空", width=9,
                   command=self._clear_pairs).pack()

        # CSV / 阈值
        self.var_csv_enable = tk.BooleanVar(value=True)
        ttk.Checkbutton(frm_cfg, text="导出 CSV 报告",
                        variable=self.var_csv_enable).grid(
            row=6, column=0, sticky="e", padx=4, pady=2)

        row_csv = ttk.Frame(frm_cfg)
        row_csv.grid(row=6, column=1, sticky="we", padx=4, pady=2)
        self.var_csv = tk.StringVar(
            value=os.path.join(os.getcwd(), "compare_report.csv"))
        ttk.Entry(row_csv, textvariable=self.var_csv).pack(
            side="left", fill="x", expand=True)
        ttk.Button(row_csv, text="浏览...", width=7,
                   command=self._pick_csv).pack(side="left", padx=(4, 0))

        ttk.Label(frm_cfg, text="相似度阈值(%):").grid(
            row=6, column=2, sticky="e", padx=4, pady=2)
        self.var_threshold = tk.StringVar(value="90")
        ttk.Entry(frm_cfg, textvariable=self.var_threshold, width=7).grid(
            row=6, column=3, sticky="w", padx=4, pady=2)

        # 并行参数
        ttk.Label(frm_cfg, text="本地哈希线程:").grid(
            row=7, column=0, sticky="e", padx=4, pady=2)
        self.var_hash_workers = tk.StringVar(
            value=str(min(8, os.cpu_count() or 4)))
        ttk.Entry(frm_cfg, textvariable=self.var_hash_workers, width=7).grid(
            row=7, column=1, sticky="w", padx=4, pady=2)

        ttk.Label(frm_cfg, text="远程 md5sum 并发:").grid(
            row=7, column=2, sticky="e", padx=4, pady=2)
        self.var_remote_jobs = tk.StringVar(value="4")
        ttk.Entry(frm_cfg, textvariable=self.var_remote_jobs, width=7).grid(
            row=7, column=3, sticky="w", padx=4, pady=2)

        # 按钮区
        frm_btn = ttk.Frame(left)
        frm_btn.pack(fill="x", pady=4)
        self.btn_start = ttk.Button(frm_btn, text="▶ 开始对比",
                                    command=self._start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(frm_btn, text="■ 中止",
                                   command=self._stop, state="disabled")
        self.btn_stop.pack(side="left", padx=6)

        self.var_status = tk.StringVar(value="就绪")
        tk.Label(frm_btn, textvariable=self.var_status,
                 fg="#666").pack(side="left", padx=12)

        self.pb = ttk.Progressbar(frm_btn, mode="determinate", length=260)
        self.pb.pack(side="right")

        # 结果区（左侧下方）
        self.notebook = ttk.Notebook(left)
        self.notebook.pack(fill="both", expand=True)

        self.trees: Dict[str, ttk.Treeview] = {}
        self._tab_count_labels: Dict[str, tk.Label] = {}
        for key, title, color in TAB_SPECS:
            tab = ttk.Frame(self.notebook)
            self._tab_index[key] = len(self._tab_index)
            self._tab_title[key] = TAB_FULL_TITLE.get(key, title)
            # 标签文字保持固定长度，条数放到页内右侧，避免数字变大后挤掉后面的标签
            self.notebook.add(tab, text=title)

            frm_tab_bar = ttk.Frame(tab)
            frm_tab_bar.pack(fill="x", padx=2, pady=(2, 3))
            ttk.Button(frm_tab_bar, text="导出本页 CSV",
                       command=lambda k=key: self._export_tab(k)).pack(
                side="left")
            if key in DUP_SCOPES:
                hint = ("（同一相对路径出现在多个"
                        + ("本地" if DUP_SCOPES[key] == "local" else "远程")
                        + "目录；仅多目录对时分析）")
            else:
                hint = "（仅导出已保留明细，完整记录见运行 CSV）"
            count_lbl = tk.Label(frm_tab_bar, text="共 0 条",
                                 fg=color,
                                 font=("Microsoft YaHei", 9, "bold"))
            count_lbl.pack(side="right", padx=(8, 4))
            self._tab_count_labels[key] = count_lbl
            tk.Label(frm_tab_bar, text=hint, fg="#777").pack(
                side="left", padx=8)

            frm_body = ttk.Frame(tab)
            frm_body.pack(fill="both", expand=True)

            tree = ttk.Treeview(frm_body, columns=("detail",),
                                show="tree headings")
            tree.heading("#0", text="路径", anchor="w")
            tree.heading("detail", text="详情", anchor="w")
            tree.column("#0", width=520, stretch=True)
            tree.column("detail", width=400, stretch=True)

            vs = ttk.Scrollbar(frm_body, orient="vertical",
                               command=tree.yview)
            tree.configure(yscrollcommand=vs.set)
            tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="right", fill="y")

            tree.tag_configure(key, foreground=color)
            self.trees[key] = tree

        # 远程操作 Tab
        tab_op = ttk.Frame(self.notebook)
        self.notebook.add(tab_op, text="远程操作")

        frm_scope = ttk.LabelFrame(tab_op, text="操作范围 (本地和远程都存在)")
        frm_scope.pack(fill="x", padx=8, pady=(8, 4))

        frm_kinds = tk.Frame(frm_scope)
        frm_kinds.pack(fill="x", padx=8, pady=(6, 2))
        self.op_kind_vars: Dict[str, tk.BooleanVar] = {}
        self.op_kind_btns: Dict[str, tk.Checkbutton] = {}
        defaults = {"matched": True, "similar": True, "differs": False}
        for key, label, color in OP_KINDS:
            var = tk.BooleanVar(value=defaults[key])
            self.op_kind_vars[key] = var
            btn = tk.Checkbutton(frm_kinds, text=f"{label} (0)",
                                 variable=var, fg=color,
                                 font=("Microsoft YaHei", 10, "bold"))
            btn.pack(side="left", padx=(0, 14))
            self.op_kind_btns[key] = btn

        tk.Label(frm_scope,
                 text="可勾选一个或多个类别；本地文件保留不动，只处理远程副本。"
                      "归档统一放到归档根下，保持原相对路径。",
                 fg="#555").pack(anchor="w", padx=8, pady=(0, 8))

        frm_action = ttk.LabelFrame(tab_op, text="动作")
        frm_action.pack(fill="x", padx=8, pady=4)

        self.var_op_action = tk.StringVar(value="move")
        ttk.Radiobutton(frm_action, text="① 删除远程文件",
                        variable=self.var_op_action,
                        value="delete").grid(
            row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Radiobutton(frm_action, text="② 剪切到远程归档目录 (保留原相对路径)",
                        variable=self.var_op_action,
                        value="move").grid(
            row=1, column=0, sticky="w", padx=6, pady=4)

        ttk.Label(frm_action, text="归档根目录:").grid(
            row=1, column=1, sticky="e", padx=(20, 4))
        row_arc = ttk.Frame(frm_action)
        row_arc.grid(row=1, column=2, sticky="we", padx=4)
        frm_action.columnconfigure(2, weight=1)
        self.var_archive = tk.StringVar()
        ttk.Entry(row_arc, textvariable=self.var_archive).pack(
            side="left", fill="x", expand=True)
        ttk.Button(row_arc, text="说明", width=6,
                   command=self._pick_archive_demo).pack(side="left",
                                                         padx=(4, 0))

        frm_op_btn = ttk.Frame(tab_op)
        frm_op_btn.pack(fill="x", padx=8, pady=6)
        self.btn_op_preview = ttk.Button(frm_op_btn, text="预览将操作...",
                                         command=self._preview_op)
        self.btn_op_preview.pack(side="left")
        self.btn_op_run = ttk.Button(frm_op_btn, text="⚠ 执行远程操作",
                                     command=self._run_op)
        self.btn_op_run.pack(side="left", padx=6)
        self.btn_op_stop = ttk.Button(frm_op_btn, text="■ 中止",
                                      command=self._stop_op,
                                      state="disabled")
        self.btn_op_stop.pack(side="left")

        self.var_op_status = tk.StringVar(value="等对比完成后再操作")
        tk.Label(frm_op_btn, textvariable=self.var_op_status,
                 fg="#666").pack(side="left", padx=12)

        self.pb_op = ttk.Progressbar(frm_op_btn, mode="determinate",
                                     length=240)
        self.pb_op.pack(side="right")

        frm_op_log = ttk.LabelFrame(tab_op, text="执行日志 / 结果")
        frm_op_log.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        self.txt_op_log = tk.Text(frm_op_log, height=10, wrap="none",
                                  font=("Consolas", 10))
        vs3 = ttk.Scrollbar(frm_op_log, orient="vertical",
                            command=self.txt_op_log.yview)
        self.txt_op_log.configure(yscrollcommand=vs3.set)
        self.txt_op_log.pack(side="left", fill="both", expand=True)
        vs3.pack(side="right", fill="y")

        # 运行日志 (右侧整列)
        frm_log = ttk.LabelFrame(root_pane, text="运行日志")
        root_pane.add(frm_log, weight=1)
        frm_log.columnconfigure(0, weight=1)
        frm_log.rowconfigure(0, weight=1)
        self.txt_log = tk.Text(frm_log, width=46, height=10, wrap="none",
                               font=("Consolas", 9))
        vs2 = ttk.Scrollbar(frm_log, orient="vertical",
                            command=self.txt_log.yview)
        hs2 = ttk.Scrollbar(frm_log, orient="horizontal",
                            command=self.txt_log.xview)
        self.txt_log.configure(yscrollcommand=vs2.set,
                               xscrollcommand=hs2.set)
        self.txt_log.grid(row=0, column=0, sticky="nsew")
        vs2.grid(row=0, column=1, sticky="ns")
        hs2.grid(row=1, column=0, sticky="we")

        # 窗口真正映射后再设置分隔位置，避免未布局时宽度为 1 导致左侧被压成 0
        self.after(200, self._apply_initial_sash)

    def _apply_initial_sash(self):
        try:
            width = self.root_pane.winfo_width()
            if width > 400:
                self.root_pane.sashpos(0, int(width * 0.68))
        except Exception:
            pass

    # -- 文件/目录选择 -----------------------------------------------------

    def _pick_local_dir(self):
        d = filedialog.askdirectory(title="选择本地目录")
        if d:
            self.var_local.set(d)

    def _pick_key(self):
        f = filedialog.askopenfilename(
            title="选择 SSH 私钥文件",
            filetypes=[("所有文件", "*.*"),
                       ("PEM 私钥", "*.pem"),
                       ("OpenSSH 私钥", "id_*")])
        if f:
            self.var_key.set(f)

    def _pick_csv(self):
        d = filedialog.asksaveasfilename(
            title="保存 CSV 报告", defaultextension=".csv",
            initialfile="compare_report.csv",
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")])
        if d:
            self.var_csv.set(d)

    def _pick_archive_demo(self):
        messagebox.showinfo(
            "说明",
            "归档目录是远程 Linux 服务器上的路径，无法用本地对话框选择。\n\n"
            f"当前值: {self.var_archive.get() or '(空)'}\n\n"
            "示例:\n  /home/deploy/_archive_20261117\n"
            "  /data/backup/2026-11-17")

    # -- 目录对管理 -------------------------------------------------------

    def _refresh_pairs(self):
        for iid in self.tree_pairs.get_children():
            self.tree_pairs.delete(iid)
        for i, p in enumerate(self._pairs):
            self.tree_pairs.insert("", "end", iid=str(i), text=p["label"],
                                   values=(p["local_dir"], p["remote_dir"]))

    def _add_pair(self, silent: bool = False) -> bool:
        local_dir = self.var_local.get().strip()
        remote_dir = self.var_remote.get().strip()

        if not local_dir:
            if not silent:
                messagebox.showerror("参数错误", "请选择本地目录")
            return False
        if not os.path.isdir(local_dir):
            if not silent:
                messagebox.showerror("路径错误",
                                     f"本地目录不存在:\n{local_dir}")
            return False
        if not remote_dir:
            if not silent:
                messagebox.showerror("参数错误", "请填写远程目录")
            return False

        pair = core.make_pair("", local_dir, remote_dir)
        for p in self._pairs:
            if (p["local_dir"] == pair["local_dir"]
                    and p["remote_dir"] == pair["remote_dir"]):
                if not silent:
                    messagebox.showinfo("已存在", "该目录对已在列表中")
                return True

        self._pairs.append(pair)
        self._refresh_pairs()
        self._append_log(f"[目录对] 已添加: {pair['label']}  "
                         f"{pair['local_dir']} <-> {pair['remote_dir']}")
        return True

    def _remove_pair(self):
        sel = self.tree_pairs.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选择要删除的目录对")
            return
        for iid in sorted((int(s) for s in sel), reverse=True):
            if 0 <= iid < len(self._pairs):
                self._pairs.pop(iid)
        self._refresh_pairs()

    def _clear_pairs(self):
        if not self._pairs:
            return
        if messagebox.askyesno("确认", "清空所有目录对？"):
            self._pairs.clear()
            self._refresh_pairs()

    # -- 开始 / 中止 -------------------------------------------------------

    def _reset_tabs(self):
        for key, tree in self.trees.items():
            for item in tree.get_children():
                tree.delete(item)
            self._tab_count[key] = 0
            self._tab_rows[key] = 0
            self._update_tab_count_label(key)
        self._limit_warned.clear()

    def _update_tab_count_label(self, key: str):
        label = self._tab_count_labels.get(key)
        if label is not None:
            label.configure(text=f"共 {self._tab_count[key]} 条")

    # -- 结果导出 ---------------------------------------------------------

    def _export_tab(self, kind: str):
        if not self._last_report:
            messagebox.showwarning("无数据", "请先执行对比生成结果")
            return

        if kind in DUP_SCOPES:
            self._export_dup_tab(kind)
            return

        entries = self._last_report.get("entries", {}).get(kind) or []
        total = self._last_report.get("counts", {}).get(kind, 0)
        if not entries:
            messagebox.showinfo("空", "该页没有可导出的记录"
                                if not total else "明细未保留，请查看运行 CSV")
            return

        path = filedialog.asksaveasfilename(
            title=f"导出 {self._tab_title[kind]}",
            defaultextension=".csv",
            initialfile=f"{kind}.csv",
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")])
        if not path:
            return

        try:
            n = core.export_entries_csv(self._last_report, [kind], path)
        except Exception as e:
            messagebox.showerror("导出失败", str(e))
            return

        truncated = kind in (self._last_report.get("truncated") or [])
        if truncated:
            messagebox.showinfo(
                "已导出",
                f"已导出 {n} 条（界面保留上限 "
                f"{self._last_report.get('keep_limit')} 条）。\n\n"
                f"该类别总记录 {total} 条，完整数据见本次运行 CSV:\n"
                f"{self._last_report.get('csv_path', '')}")
        else:
            messagebox.showinfo("已导出", f"已导出 {n} 条记录到:\n{path}")
        self._append_log(f"[导出] {kind}: {n} 条 -> {path}")

    def _export_dup_tab(self, kind: str):
        """导出「本地重复路径 / 远程重复路径」明细"""
        scope = DUP_SCOPES[kind]
        info = (self._last_report.get("duplicates") or {}).get(scope) or {}
        total = info.get("total", 0)
        if not total:
            messagebox.showinfo(
                "空", "没有重复路径记录。\n\n"
                      "重复路径分析只在存在至少两个目录对时进行。")
            return

        path = filedialog.asksaveasfilename(
            title=f"导出 {self._tab_title[kind]}",
            defaultextension=".csv",
            initialfile=f"{kind}.csv",
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")])
        if not path:
            return

        try:
            n = core.export_duplicates_csv(self._last_report, scope, path)
        except Exception as e:
            messagebox.showerror("导出失败", str(e))
            return

        if info.get("truncated"):
            messagebox.showinfo(
                "已导出",
                f"已导出 {n} 条路径明细（{total} 个重复相对路径，"
                f"内存保留上限 {info.get('keep_limit', 0)} 个）。\n\n"
                "同一相对路径出现多次时，每个完整路径单独占一行。")
        else:
            messagebox.showinfo(
                "已导出",
                f"已导出 {n} 条路径明细（{total} 个重复相对路径）到:\n{path}")
        self._append_log(f"[导出] {kind}: {n} 条 -> {path}")

    def _populate_dup_tabs(self, report: Dict):
        """对比完成后把跨目录重复路径填充到对应结果页"""
        dup = report.get("duplicates") or {}
        for key, scope in DUP_SCOPES.items():
            info = dup.get(scope) or {}
            tree = self.trees.get(key)
            if tree is None:
                continue

            for item in tree.get_children():
                tree.delete(item)
            self._tab_rows[key] = 0

            shown = 0
            for e in (info.get("entries") or [])[:UI_ROW_LIMIT]:
                labels = e.get("labels") or []
                detail = (f"{len(e['paths'])} 处: "
                          + " | ".join(f"[{lab}] {p}" for lab, p
                                       in zip(labels, e["paths"])))
                uid = f"{key}:{e['rel']}"
                if tree.exists(uid):
                    continue
                tree.insert("", "end", iid=uid, text=e["rel"],
                            values=(detail,), tags=(key,))
                shown += 1

            total = info.get("total", 0)
            self._tab_count[key] = total
            self._update_tab_count_label(key)
            self._tab_rows[key] = shown
            if total > shown:
                self._limit_warned.add(key)
                self._append_log(
                    f"[提示] {self._tab_title[key]} 共 {total} 条，界面仅显示 "
                    f"{shown} 条，完整明细请导出该页")

    def _start(self):
        if not self._pairs:
            if not self._add_pair(silent=True):
                messagebox.showerror("参数错误",
                                     "请至少添加一个对比目录对")
                return

        if not self.var_host.get().strip():
            messagebox.showerror("参数错误", "请填写远程主机")
            return
        try:
            port = int(self.var_port.get())
        except ValueError:
            messagebox.showerror("参数错误", "端口必须是整数")
            return
        try:
            threshold = float(self.var_threshold.get())
            if not 0 <= threshold <= 100:
                raise ValueError
        except ValueError:
            messagebox.showerror("参数错误", "相似度阈值必须是 0-100 的数字")
            return
        try:
            hash_workers = int(self.var_hash_workers.get())
            remote_jobs = int(self.var_remote_jobs.get())
            if not 1 <= hash_workers <= 64:
                raise ValueError
            if not 1 <= remote_jobs <= 64:
                raise ValueError
        except ValueError:
            messagebox.showerror("参数错误",
                                 "本地哈希线程 / 远程并发必须是 1-64 的整数")
            return

        auth = self.var_auth.get()
        pwd = self.var_pwd.get() if auth == "password" else ""
        key_file = self.var_key.get() if auth == "key" else ""
        if auth == "key":
            if not key_file:
                messagebox.showerror("参数错误", "私钥认证需要选择私钥文件")
                return
            if not os.path.isfile(key_file):
                messagebox.showerror("私钥不存在",
                                     f"找不到私钥文件:\n{key_file}")
                return

        self._reset_tabs()
        for kind_key, kind_label, _color in OP_KINDS:
            self.op_kind_btns[kind_key].configure(text=f"{kind_label} (0)")
        self.txt_log.delete("1.0", "end")
        self.pb["value"] = 0
        self.var_status.set("运行中...")

        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self._stop_flag.clear()

        pairs = [dict(p) for p in self._pairs]
        self._thread = threading.Thread(
            target=compare_worker,
            args=(self._stop_flag, self._queue, pairs,
                  self.var_host.get(), port, self.var_user.get(), pwd,
                  key_file, threshold,
                  self.var_csv.get() if self.var_csv_enable.get() else "",
                  hash_workers, remote_jobs),
            daemon=True,
        )
        self._thread.start()

    def _stop(self):
        if self._thread and self._thread.is_alive():
            self._stop_flag.set()
            self.var_status.set("中止中...")

    # -- 远程操作 ---------------------------------------------------------

    def _selected_kinds(self) -> List[str]:
        return [k for k, v in self.op_kind_vars.items() if v.get()]

    def _preview_op(self):
        if not self._last_report:
            messagebox.showwarning("无数据", "请先执行对比生成结果")
            return

        action = self.var_op_action.get()
        kinds = self._selected_kinds()
        if not kinds:
            messagebox.showwarning("未选类别", "请至少勾选一个操作类别")
            return

        items = collect_op_items(self._last_report, kinds)
        if not items:
            messagebox.showinfo("空", "所选类别下没有可操作的远程文件")
            return

        archive_root = self.var_archive.get().strip()
        lines = [f"动作: {'删除远程文件' if action == 'delete' else '剪切到归档'}"]
        if action == "move":
            lines.append(f"归档根: {archive_root or '(未填)'}")
        lines.append(f"范围: {len(items)} 个 (本地和远程都存在)")
        for kind in kinds:
            n = sum(1 for it in items if it[3] == kind)
            lines.append(f"      {kind}: {n} 个")
        lines.append("-" * 60)

        multi = len(self._last_report.get("pairs", [])) > 1
        for rel, src, label, kind in items[:50]:
            prefix = f"[{label}] " if multi else ""
            lines.append(f"  [{kind}] {prefix}{src}")
            if action == "move":
                lines.append(f"      -> {posixpath.join(archive_root, rel)}")
        if len(items) > 50:
            lines.append(f"  ... 还有 {len(items) - 50} 个未显示")
        lines.append("-" * 60)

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
        ttk.Button(top, text="关闭", command=top.destroy).pack(pady=6)

    def _run_op(self):
        if not self._last_report:
            messagebox.showwarning("无数据", "请先执行对比生成结果")
            return

        action = self.var_op_action.get()
        archive_root = self.var_archive.get().strip()
        if action == "move" and not archive_root:
            messagebox.showerror("参数缺失", "剪切动作必须填写远程归档根目录")
            return

        kinds = self._selected_kinds()
        if not kinds:
            messagebox.showwarning("未选类别", "请至少勾选一个操作类别")
            return

        items = collect_op_items(self._last_report, kinds)
        if not items:
            messagebox.showinfo("空", "所选类别下没有可操作的远程文件")
            return

        detail = "\n".join(f"  {k}: {sum(1 for it in items if it[3] == k)} 个"
                           for k in kinds)
        if action == "delete":
            warn = ""
            if "differs" in kinds:
                warn = ("\n⚠ 注意: 其中包含【同名内容不同】的文件，"
                        "远程版本内容与本地不同，删除后无法从本地恢复。\n")
            ok = messagebox.askyesno(
                "⚠ 危险操作",
                f"即将永久删除 {len(items)} 个远程文件!\n\n{detail}\n{warn}"
                "\n确定继续吗？")
        else:
            ok = messagebox.askyesno(
                "确认",
                f"将把 {len(items)} 个远程文件剪切到:\n  {archive_root}\n\n"
                f"{detail}\n\n(本地副本保持不动)\n确定继续吗？")
        if not ok:
            return

        self.txt_op_log.delete("1.0", "end")
        self.pb_op["value"] = 0
        self.var_op_status.set("执行中...")
        self.btn_op_run.configure(state="disabled")
        self.btn_op_preview.configure(state="disabled")
        self.btn_op_stop.configure(state="normal")
        self._op_stop_flag.clear()

        self._thread = threading.Thread(
            target=op_worker,
            args=(self._op_stop_flag, self._queue, self._last_report,
                  kinds, action, archive_root, self._last_login),
            daemon=True,
        )
        self._thread.start()

    def _stop_op(self):
        if self._thread and self._thread.is_alive():
            self._op_stop_flag.set()
            self.var_op_status.set("中止中...")

    # -- 队列消费 ---------------------------------------------------------

    def _bump_tab(self, key: str):
        self._tab_count[key] += 1
        self._update_tab_count_label(key)

    def _drain_queue(self):
        try:
            while True:
                msg = self._queue.get_nowait()
                kind = msg[0]

                if kind == "log":
                    self._append_log(msg[1])

                elif kind == "progress":
                    self.pb["value"] = msg[1]
                    if len(msg) > 2:
                        self.var_status.set(msg[2])

                elif kind == "row":
                    _, tree_key, uid, display, detail = msg
                    tree = self.trees[tree_key]
                    if (self._tab_rows[tree_key] < UI_ROW_LIMIT
                            and not tree.exists(uid)):
                        tree.insert("", "end", iid=uid, text=display,
                                    values=(detail,), tags=(tree_key,))
                        self._tab_rows[tree_key] += 1
                    elif (self._tab_rows[tree_key] >= UI_ROW_LIMIT
                          and tree_key not in self._limit_warned):
                        self._limit_warned.add(tree_key)
                        self._append_log(
                            f"[提示] {self._tab_title[tree_key]} 行数超过 "
                            f"{UI_ROW_LIMIT}，界面仅显示前 {UI_ROW_LIMIT} 行，"
                            f"完整明细请查看 CSV 导出")
                    self._bump_tab(tree_key)

                elif kind == "done":
                    self.btn_start.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    ok = msg[1]
                    self.var_status.set("完成 ✓" if ok else "失败 ✗")
                    if not ok and len(msg) > 2:
                        messagebox.showerror("执行失败", str(msg[2])[:600])
                    if ok:
                        self.pb["value"] = 100

                    if ok and len(msg) > 2 and isinstance(msg[2], dict):
                        self._last_report = msg[2]
                        self._last_login = dict(
                            host=self.var_host.get(),
                            port=int(self.var_port.get()),
                            user=self.var_user.get(),
                            password=self.var_pwd.get()
                                     if self.var_auth.get() == "password"
                                     else None,
                            key_file=self.var_key.get()
                                     if self.var_auth.get() == "key"
                                     else None,
                        )
                        pairs = self._last_report.get("pairs") or []
                        if pairs:
                            default_arc = posixpath.join(
                                pairs[0]["remote_dir"],
                                "_archive_"
                                + datetime.datetime.now().strftime("%Y%m%d"))
                            self.var_archive.set(default_arc)

                        # 刷新操作类别勾选框的数量
                        counts = self._last_report.get("counts", {})
                        for key, label, _color in OP_KINDS:
                            self.op_kind_btns[key].configure(
                                text=f"{label} ({counts.get(key, 0)})")

                        self._populate_dup_tabs(self._last_report)

                        self.var_op_status.set("对比完成，可以执行远程操作")
                        self.btn_op_run.configure(state="normal")
                        self.btn_op_preview.configure(state="normal")
                        self._append_log("[提示] 结果已缓存，可切换到"
                                         "【远程操作】Tab 执行清理。")

                elif kind == "op_log":
                    self.txt_op_log.insert("end", msg[1] + "\n")
                    self.txt_op_log.see("end")

                elif kind == "op_progress":
                    self.pb_op["value"] = msg[1]
                    if len(msg) > 2:
                        self.var_op_status.set(msg[2])

                elif kind == "op_done":
                    ok = msg[1]
                    self.btn_op_run.configure(state="normal")
                    self.btn_op_preview.configure(state="normal")
                    self.btn_op_stop.configure(state="disabled")
                    if ok:
                        self.pb_op["value"] = 100
                    self.var_op_status.set("操作完成 ✓" if ok else "操作失败 ✗")
                    self._append_log("[提示] 远程操作已完成，如需同步远端最新"
                                     "状态请重新点击【▶ 开始对比】。")

        except queue.Empty:
            pass

        self.after(100, self._drain_queue)

    def _append_log(self, text: str):
        self.txt_log.insert("end", text + "\n")
        self.txt_log.see("end")


# ---------------------------------------------------------------------------

def main():
    CompareApp().mainloop()


if __name__ == "__main__":
    main()
