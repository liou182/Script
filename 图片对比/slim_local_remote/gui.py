#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
精简版 GUI: 本地-远程 文件名比对工具 (只操作远程公有文件)

核心功能:
  1) 本地目录 A <-> SSH 远程目录 B  只按 "相对路径+文件名" 判定公有/独有
  2) 只对 "公有" 的远程文件执行: 删除 / 剪切归档
  3) 不做 MD5 / 不做相似度二次比对 / 不做分桶 / 不做跨目录重复

启动: python main.py  或双击 dist/slim_tool.exe
"""

import os
import queue
import threading
import datetime
import traceback
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import scan_ops as core


# ---------------------------------------------------------------------------
# Worker 线程 (扫描 / 操作)
# ---------------------------------------------------------------------------

class WorkerThread(threading.Thread):
    """跑一次性任务, 通过 q 回传进度/结果/异常"""

    def __init__(self, task_fn, q: "queue.Queue", label: str):
        super().__init__(daemon=True)
        self._fn = task_fn
        self._q = q
        self._label = label

    def run(self):
        try:
            self._q.put(("log", f"[{self._label}] 开始 ..."))
            result = self._fn()
            self._q.put(("done", self._label, result))
        except Exception as e:
            tb = traceback.format_exc()
            self._q.put(("error", self._label, f"{e}\n{tb}"))


# ---------------------------------------------------------------------------
# 主界面
# ---------------------------------------------------------------------------

class SlimCompareApp:

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("本地↔远程 文件名比对工具 (精简版)")
        self.root.geometry("1100x720")

        # 状态
        self.ssh_client = None
        self.classified = None           # {"common": [...], "only_local": [...], "only_remote": [...]}
        self.local_dir_var  = tk.StringVar()
        self.remote_dir_var = tk.StringVar()
        self.host_var       = tk.StringVar()
        self.port_var       = tk.StringVar(value="22")
        self.user_var       = tk.StringVar(value="root")
        self.pass_var       = tk.StringVar()
        self.archive_local_var  = tk.StringVar()
        self.archive_remote_var = tk.StringVar()

        self.q: "queue.Queue" = queue.Queue()
        self.worker: WorkerThread | None = None

        self._build_ui()
        self.root.after(80, self._drain_queue)

    # ----------- UI -----------

    def _build_ui(self):
        pad = {"padx": 6, "pady": 4}

        # === 上部: 连接区 + 目录区 ===
        top = ttk.LabelFrame(self.root, text="① 连接 & 目录")
        top.pack(fill=tk.X, **pad)

        # 本地目录
        row1 = ttk.Frame(top)
        row1.pack(fill=tk.X, padx=6, pady=2)
        ttk.Label(row1, text="本地目录 A:").pack(side=tk.LEFT)
        ttk.Entry(row1, textvariable=self.local_dir_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        ttk.Button(row1, text="浏览...", width=8,
                   command=self._pick_local).pack(side=tk.LEFT)

        # 远程 SSH 连接
        row2 = ttk.Frame(top)
        row2.pack(fill=tk.X, padx=6, pady=2)
        ttk.Label(row2, text="SSH Host:").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.host_var, width=18).pack(side=tk.LEFT, padx=2)
        ttk.Label(row2, text="Port:").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.port_var, width=6).pack(side=tk.LEFT, padx=2)
        ttk.Label(row2, text="User:").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.user_var, width=12).pack(side=tk.LEFT, padx=2)
        ttk.Label(row2, text="密码:").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.pass_var, width=14, show="*").pack(side=tk.LEFT, padx=2)
        ttk.Button(row2, text="连接", width=8,
                   command=self._connect_ssh).pack(side=tk.LEFT, padx=2)

        # 远程目录
        row3 = ttk.Frame(top)
        row3.pack(fill=tk.X, padx=6, pady=2)
        ttk.Label(row3, text="远程目录 B:").pack(side=tk.LEFT)
        ttk.Entry(row3, textvariable=self.remote_dir_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        ttk.Button(row3, text="断开", width=8,
                   command=self._disconnect_ssh).pack(side=tk.LEFT)
        self.conn_status = ttk.Label(row3, text="(未连接)", foreground="#888")
        self.conn_status.pack(side=tk.LEFT, padx=8)

        # === 扫描按钮 + 进度 ===
        scan_bar = ttk.Frame(self.root)
        scan_bar.pack(fill=tk.X, **pad)
        self.btn_scan = ttk.Button(scan_bar, text="② 开始扫描 & 判定",
                                   command=self._start_scan)
        self.btn_scan.pack(side=tk.LEFT)
        self.progress = ttk.Progressbar(scan_bar, mode="indeterminate")
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)

        # === 中部: 三列结果 ===
        mid = ttk.LabelFrame(self.root, text="③ 判定结果")
        mid.pack(fill=tk.BOTH, expand=True, **pad)

        paned = ttk.PanedWindow(mid, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True)

        self.tree_common,   self.cnt_common   = self._make_tree(paned, "公有 (两侧都有)", "#1f77b4")
        self.tree_only_loc, self.cnt_only_loc = self._make_tree(paned, "仅本地 A 有",     "#2ca02c")
        self.tree_only_rem, self.cnt_only_rem = self._make_tree(paned, "仅远程 B 有",     "#ff7f0e")

        paned.add(self.tree_common.master, weight=2)
        paned.add(self.tree_only_loc.master, weight=1)
        paned.add(self.tree_only_rem.master, weight=1)

        # === 下部: 公有文件操作区 ===
        bot = ttk.LabelFrame(self.root, text="④ 对『公有』文件的操作")
        bot.pack(fill=tk.X, **pad)

        # --- 本地侧 ---
        row4 = ttk.Frame(bot)
        row4.pack(fill=tk.X, padx=6, pady=2)
        ttk.Label(row4, text="本地侧归档目录 (剪切时使用):").pack(side=tk.LEFT)
        ttk.Entry(row4, textvariable=self.archive_local_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        ttk.Button(row4, text="浏览...", width=8,
                   command=self._pick_archive_local).pack(side=tk.LEFT)

        # --- 远程侧 ---
        row5 = ttk.Frame(bot)
        row5.pack(fill=tk.X, padx=6, pady=2)
        ttk.Label(row5, text="远程侧归档目录 (剪切时使用):").pack(side=tk.LEFT)
        ttk.Entry(row5, textvariable=self.archive_remote_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=4)

        # --- 动作按钮 ---
        row6 = ttk.Frame(bot)
        row6.pack(fill=tk.X, padx=6, pady=4)
        ttk.Label(row6, text="本地侧:", foreground="#2ca02c",
                  font=("", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row6, text="删除公有",
                   command=lambda: self._start_op("local_delete")).pack(side=tk.LEFT, padx=2)
        ttk.Button(row6, text="剪切到归档",
                   command=lambda: self._start_op("local_move")).pack(side=tk.LEFT, padx=2)

        ttk.Separator(row6, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=10)

        ttk.Label(row6, text="远程侧:", foreground="#ff7f0e",
                  font=("", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row6, text="删除公有",
                   command=lambda: self._start_op("remote_delete")).pack(side=tk.LEFT, padx=2)
        ttk.Button(row6, text="剪切到归档",
                   command=lambda: self._start_op("remote_move")).pack(side=tk.LEFT, padx=2)

        ttk.Separator(row6, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=10)
        ttk.Button(row6, text="导出公有列表 (CSV)",
                   command=self._export_common).pack(side=tk.LEFT, padx=2)

        # === 底部: 日志 ===
        log_frame = ttk.LabelFrame(self.root, text="⑤ 日志")
        log_frame.pack(fill=tk.BOTH, expand=False, **pad)
        self.log_text = tk.Text(log_frame, height=8, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

    def _make_tree(self, parent: ttk.PanedWindow, title: str, color: str):
        frm = ttk.Frame(parent)
        top = ttk.Frame(frm)
        top.pack(fill=tk.X)
        lbl = ttk.Label(top, text=title, font=("", 10, "bold"), foreground=color)
        lbl.pack(side=tk.LEFT, padx=4)
        cnt = ttk.Label(top, text="(0)", foreground="#666")
        cnt.pack(side=tk.LEFT)

        tree = ttk.Treeview(frm, columns=("rel",), show="headings", selectmode="browse")
        tree.heading("rel", text="相对路径")
        tree.column("rel", anchor="w")
        vsb = ttk.Scrollbar(frm, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        return tree, cnt

    # ----------- 浏览/选择 -----------

    def _pick_local(self):
        d = filedialog.askdirectory(title="选择本地目录 A")
        if d:
            self.local_dir_var.set(d)

    def _pick_archive_local(self):
        d = filedialog.askdirectory(title="选择本地归档目录 (建议一个空目录)")
        if d:
            self.archive_local_var.set(d)

    # ----------- SSH 连接 -----------

    def _connect_ssh(self):
        host = self.host_var.get().strip()
        user = self.user_var.get().strip()
        if not host or not user:
            messagebox.showwarning("提示", "请先填写 Host 和 User")
            return
        self.btn_scan.configure(state=tk.DISABLED)
        self._log(f"正在连接 {user}@{host}:{self.port_var.get().strip()} ...")

        def do():
            return core.build_ssh_client(
                host=host,
                port=int(self.port_var.get().strip() or 22),
                username=user,
                password=self.pass_var.get() or None,
                timeout=15,
            )

        WorkerThread(do, self.q, "ssh-connect").start()

    def _disconnect_ssh(self):
        if self.ssh_client is not None:
            try:
                self.ssh_client.close()
            except Exception:
                pass
            self.ssh_client = None
        self.conn_status.configure(text="(未连接)", foreground="#888")
        self._log("SSH 已断开")

    # ----------- 扫描 -----------

    def _start_scan(self):
        local_dir = self.local_dir_var.get().strip()
        remote_dir = self.remote_dir_var.get().strip()
        if not local_dir or not os.path.isdir(local_dir):
            messagebox.showwarning("提示", "请先选择有效的本地目录")
            return
        if self.ssh_client is None:
            messagebox.showwarning("提示", "请先点击『连接』建立 SSH 连接")
            return
        if not remote_dir:
            messagebox.showwarning("提示", "请填写远程目录 B")
            return

        self._set_busy(True)
        self._log(f"开始扫描: A={local_dir}  B={remote_dir}")

        client = self.ssh_client

        def do_scan():
            local_list  = core.scan_local(local_dir)
            remote_list = core.scan_remote(client, remote_dir)
            cls = core.classify(local_list, remote_list)
            return cls, local_dir, remote_dir

        WorkerThread(do_scan, self.q, "scan").start()

    # ----------- 操作 -----------

    def _start_op(self, action: str):
        if self.classified is None:
            messagebox.showwarning("提示", "请先执行扫描并等待结果")
            return

        rels = list(self.classified["common"])   # 始终对全部公有文件操作
        if not rels:
            messagebox.showinfo("提示", "公有列表为空, 无可操作文件")
            return

        local_dir  = self.local_dir_var.get().strip()
        remote_dir = self.remote_dir_var.get().strip()
        client     = self.ssh_client

        # --- 本地侧 ---
        if action == "local_delete":
            if not local_dir or not os.path.isdir(local_dir):
                messagebox.showwarning("提示", "请先选择有效的本地目录 A")
                return
            if not messagebox.askyesno("确认",
                f"本地侧要删除 {len(rels)} 个文件/目录, 确认?"):
                return
            self._set_busy(True)
            self._log(f"本地侧删除: {len(rels)} 项")
            def do():
                return core.local_delete(local_dir, rels,
                                          progress_cb=self._progress_cb)
            WorkerThread(do, self.q, "local-delete").start()

        elif action == "local_move":
            arch = self.archive_local_var.get().strip()
            if not arch:
                messagebox.showwarning("提示", "请先填写 本地侧归档目录")
                return
            if not local_dir or not os.path.isdir(local_dir):
                messagebox.showwarning("提示", "请先选择有效的本地目录 A")
                return
            if not messagebox.askyesno("确认",
                f"本地侧把 {len(rels)} 项剪切到 {arch}, 确认?"):
                return
            self._set_busy(True)
            self._log(f"本地侧剪切到 {arch}: {len(rels)} 项")
            def do():
                return core.local_move_to_archive(local_dir, arch, rels,
                                                   progress_cb=self._progress_cb)
            WorkerThread(do, self.q, "local-move").start()

        # --- 远程侧 ---
        elif action == "remote_delete":
            if client is None:
                messagebox.showwarning("提示", "SSH 未连接")
                return
            if not remote_dir:
                messagebox.showwarning("提示", "请填写远程目录 B")
                return
            if not messagebox.askyesno("确认",
                f"远程侧要删除 {len(rels)} 个文件/目录, 确认?"):
                return
            self._set_busy(True)
            self._log(f"远程侧删除: {len(rels)} 项")
            def do():
                return core.remote_delete(client, remote_dir, rels,
                                          progress_cb=self._progress_cb)
            WorkerThread(do, self.q, "remote-delete").start()

        elif action == "remote_move":
            if client is None:
                messagebox.showwarning("提示", "SSH 未连接")
                return
            if not remote_dir:
                messagebox.showwarning("提示", "请填写远程目录 B")
                return
            arch = self.archive_remote_var.get().strip()
            if not arch:
                messagebox.showwarning("提示", "请先填写 远程侧归档目录")
                return
            if not messagebox.askyesno("确认",
                f"远程侧把 {len(rels)} 项 mv 到 {arch}, 确认?"):
                return
            self._set_busy(True)
            self._log(f"远程侧 mv 到 {arch}: {len(rels)} 项")
            def do():
                return core.remote_move_to_archive(client, remote_dir, arch, rels,
                                                    progress_cb=self._progress_cb)
            WorkerThread(do, self.q, "remote-move").start()

    def _export_common(self):
        if self.classified is None:
            messagebox.showinfo("提示", "请先扫描")
            return
        fpath = filedialog.asksaveasfilename(
            title="导出公有列表", defaultextension=".csv",
            filetypes=[("CSV", "*.csv")])
        if not fpath:
            return
        try:
            with open(fpath, "w", encoding="utf-8-sig", newline="") as f:
                f.write("relative_path\n")
                for rel in self.classified["common"]:
                    f.write(rel + "\n")
            self._log(f"已导出 {len(self.classified['common'])} 条公有路径 → {fpath}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    # ----------- 进度回调 (worker 线程安全: 直接写 queue) -----------

    def _progress_cb(self, done: int, total: int, item: str, op: str):
        self.q.put(("progress", done, total, item, op))

    # ----------- 主线程: 处理 queue -----------

    def _drain_queue(self):
        try:
            while True:
                msg = self.q.get_nowait()
                tag = msg[0]

                if tag == "log":
                    self._log(msg[1])

                elif tag == "progress":
                    _done, _total, item, op = msg[1], msg[2], msg[3], msg[4]
                    self._log(f"  [{op}] {msg[1]}/{msg[2]}  {msg[3]}")

                elif tag == "done":
                    label = msg[1]
                    result = msg[2]
                    self._set_busy(False)
                    self._handle_done(label, result)

                elif tag == "error":
                    label = msg[1]
                    err = msg[2]
                    self._set_busy(False)
                    self._log(f"[错误] {label}\n{err}")
                    messagebox.showerror("错误", f"{label} 失败:\n{err}")
        except queue.Empty:
            pass
        finally:
            self.root.after(80, self._drain_queue)

    def _handle_done(self, label: str, result):
        if label == "ssh-connect":
            self.ssh_client = result
            self.conn_status.configure(
                text=f"已连接 {self.user_var.get()}@{self.host_var.get()}",
                foreground="#1f77b4")
            self._log("SSH 连接成功")

        elif label == "scan":
            cls, local_dir, remote_dir = result
            self.classified = cls
            self._populate_trees(cls)
            self._log(f"扫描完成: A={len(cls['only_local'])} 仅本地 | "
                      f"公={len(cls['common'])} | B={len(cls['only_remote'])} 仅远程")

        elif label in ("local-delete", "remote-delete"):
            ok, fail = result
            self._log(f"[{label}] OK={len(ok)} FAIL={len(fail)}")
            for e in fail[:20]:
                self._log(f"  FAIL: {e}")
            if fail:
                messagebox.showwarning("部分失败",
                    f"成功 {len(ok)}, 失败 {len(fail)} (详情见日志)")
            else:
                messagebox.showinfo("完成", f"{label} 成功 {len(ok)} 项")

        elif label in ("local-move", "remote-move"):
            ok, fail = result
            self._log(f"[{label}] OK={len(ok)} FAIL={len(fail)}")
            for e in fail[:20]:
                self._log(f"  FAIL: {e}")
            if fail:
                messagebox.showwarning("部分失败",
                    f"成功 {len(ok)}, 失败 {len(fail)} (详情见日志)")
            else:
                messagebox.showinfo("完成", f"{label} 成功 {len(ok)} 项")

    # ----------- 填充结果 Treeview -----------

    def _populate_trees(self, cls):
        for tree in (self.tree_common, self.tree_only_loc, self.tree_only_rem):
            for iid in tree.get_children():
                tree.delete(iid)

        for rel in cls["common"]:
            self.tree_common.insert("", tk.END, values=(rel,))
        for rel in cls["only_local"]:
            self.tree_only_loc.insert("", tk.END, values=(rel,))
        for rel in cls["only_remote"]:
            self.tree_only_rem.insert("", tk.END, values=(rel,))

        self.cnt_common.configure(text=f"({len(cls['common'])})")
        self.cnt_only_loc.configure(text=f"({len(cls['only_local'])})")
        self.cnt_only_rem.configure(text=f"({len(cls['only_remote'])})")

    # ----------- UI 状态 -----------

    def _set_busy(self, busy: bool):
        state = tk.DISABLED if busy else tk.NORMAL
        self.btn_scan.configure(state=state)
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()

    def _log(self, msg: str):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_text.insert(tk.END, f"[{ts}] {msg}\n")
        self.log_text.see(tk.END)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main():
    root = tk.Tk()
    SlimCompareApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
