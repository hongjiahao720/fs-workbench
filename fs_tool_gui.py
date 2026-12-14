# -*- coding: utf-8 -*-
"""FS加工处理工具：字段命名、结构体检、膨胀检查和 Hive SQL 生成。"""
import datetime
import os
import queue
import re
import sys
import threading
import traceback
import zipfile

HERE = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
        else os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    DND_OK = True
except Exception:
    DND_OK = False

import fspaths
import fs_workbench as WB


APP_NAME = "FS加工处理工具"
FONT = ("Microsoft YaHei UI", 10)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
FONT_T = ("Microsoft YaHei UI", 15, "bold")
MONO = ("Consolas", 10)
STATUS_LABEL = {
    "waiting": "等待处理",
    "running": "处理中",
    "ok": "完成",
    "warn": "有警告",
    "blocked": "被阻断",
    "error": "失败",
}


def activate_sheet(path, sheet_name):
    """打开 Excel 时定位到指定 sheet，不重写工作簿数据。"""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True)
        names = list(wb.sheetnames)
        wb.close()
        if sheet_name not in names:
            return False
        idx = names.index(sheet_name)
        with zipfile.ZipFile(path) as z:
            items = [(i, z.read(i.filename)) for i in z.infolist()]
        xml = [v for i, v in items if i.filename == "xl/workbook.xml"][0].decode("utf-8")
        if re.search(r'activeTab="\d+"', xml):
            new = re.sub(r'activeTab="\d+"', 'activeTab="%d"' % idx, xml, count=1)
        elif "<workbookView" in xml:
            new = re.sub(r"<workbookView", '<workbookView activeTab="%d"' % idx,
                         xml, count=1)
        else:
            return False
        if new == xml:
            return True
        tmp = path + ".tmp"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for info, data in items:
                z.writestr(info, new.encode("utf-8")
                           if info.filename == "xl/workbook.xml" else data)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


class ToolApp:
    def __init__(self):
        self.root = TkinterDnD.Tk() if DND_OK else tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("1380x820")
        self.root.minsize(1080, 680)
        self.root.configure(bg="#f3f5f8")
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.q = queue.Queue()
        self.files = {}
        self.sql_store = {}
        self.busy = False
        self.cancel_event = threading.Event()
        self.buttons = []

        self.threshold_var = tk.StringVar(value="60")
        self.dt_var = tk.StringVar(value="")
        self.quick_var = tk.BooleanVar(value=False)
        self.sheet_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="请拖入 FS 或点击“添加 FS”")
        self.score_var = tk.StringVar(value="尚未体检")
        self.file_title_var = tk.StringVar(value="未选择 FS")

        self._style()
        self._build()
        self._bind_dnd()
        self.root.after(80, self._drain)

        argv = WB.expand_paths(sys.argv[1:])
        if argv:
            self.root.after(250, lambda: self.add_paths(argv))

    # ------------------------------------------------------------------ UI
    def _style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Treeview", rowheight=27, font=FONT)
        style.configure("Treeview.Heading", font=FONT_B)
        style.configure("Primary.TButton", font=FONT_B, padding=(14, 7))
        style.configure("Step.TButton", font=FONT, padding=(10, 6))
        style.configure("TLabelframe.Label", font=FONT_B)

    def _build(self):
        head = tk.Frame(self.root, bg="#f3f5f8")
        head.pack(fill="x", padx=16, pady=(12, 5))
        tk.Label(head, text=APP_NAME, font=FONT_T, bg="#f3f5f8",
                 fg="#1f2d3d").pack(side="left")
        tk.Label(head, text="命名 · 结构体检 · 膨胀检查 · Hive SQL",
                 font=FONT, bg="#f3f5f8", fg="#718096").pack(side="left", padx=14)
        tk.Label(head, text="词库：" + fspaths.ensure(), font=("Microsoft YaHei UI", 8),
                 bg="#f3f5f8", fg="#8a96a5").pack(side="right")

        toolbar = tk.Frame(self.root, bg="#f3f5f8")
        toolbar.pack(fill="x", padx=16, pady=(2, 5))
        self._button(toolbar, "添加 FS", self.pick_files, primary=False)
        self._button(toolbar, "添加文件夹", self.pick_folder, primary=False)
        tk.Frame(toolbar, width=14, bg="#f3f5f8").pack(side="left")
        self._button(toolbar, "一键加工（默认）", lambda: self.start("full"), primary=True)
        self._button(toolbar, "字段命名", lambda: self.start("naming"))
        self._button(toolbar, "结构体检", lambda: self.start("structure"))
        self._button(toolbar, "膨胀检查 SQL", lambda: self.start("expansion"))
        self._button(toolbar, "Hive SQL", lambda: self.start("hive"))
        self.stop_btn = self._button(toolbar, "停止", self.cancel, primary=False)
        self.buttons.remove(self.stop_btn)

        cfg = tk.Frame(self.root, bg="#f3f5f8")
        cfg.pack(fill="x", padx=16, pady=(0, 8))
        tk.Label(cfg, text="体检阈值", font=FONT, bg="#f3f5f8").pack(side="left")
        tk.Spinbox(cfg, from_=0, to=999999, width=7, textvariable=self.threshold_var,
                   font=FONT).pack(side="left", padx=(5, 12))
        tk.Label(cfg, text="分区日期", font=FONT, bg="#f3f5f8").pack(side="left")
        tk.Entry(cfg, width=13, textvariable=self.dt_var, font=FONT).pack(
            side="left", padx=(5, 4))
        tk.Label(cfg, text="留空=昨天", font=("Microsoft YaHei UI", 8),
                 bg="#f3f5f8", fg="#8a96a5").pack(side="left", padx=(0, 12))
        tk.Checkbutton(cfg, text="快速模式：仅查右表键重复", variable=self.quick_var,
                       font=FONT, bg="#f3f5f8", activebackground="#f3f5f8").pack(
            side="left", padx=(0, 4))
        tk.Label(cfg, text="不勾选=完整 fanout/match_rate",
                 font=("Microsoft YaHei UI", 8), bg="#f3f5f8",
                 fg="#8a96a5").pack(side="left", padx=(0, 12))
        tk.Checkbutton(cfg, text="把问题写回“存在问题”sheet（可选）",
                       variable=self.sheet_var, font=FONT, bg="#f3f5f8",
                       activebackground="#f3f5f8").pack(side="left")

        tk.Label(self.root, textvariable=self.status_var, font=FONT, bg="#f3f5f8",
                 fg="#2f5597", anchor="w").pack(fill="x", padx=16, pady=(0, 6))

        paned = ttk.Panedwindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill="both", expand=True, padx=16, pady=(0, 8))

        left = ttk.Labelframe(paned, text="FS 文件", padding=6)
        middle = ttk.Labelframe(paned, text="处理结果", padding=6)
        right = ttk.Labelframe(paned, text="SQL 代码（双击文件可切回结果）", padding=6)
        paned.add(left, weight=2)
        paned.add(middle, weight=3)
        paned.add(right, weight=5)

        filebar = tk.Frame(left, bg="#f3f5f8")
        filebar.pack(fill="x", pady=(0, 5))
        self._small_button(filebar, "全部清空", self.clear_files)
        tk.Label(filebar, text="右键文件可从列表移除", font=("Microsoft YaHei UI", 8),
                 bg="#f3f5f8", fg="#8a96a5").pack(side="left", padx=5)

        self.file_tree = ttk.Treeview(
            left, columns=("name", "status"), show="headings", selectmode="extended")
        self.file_tree.heading("name", text="文件")
        self.file_tree.heading("status", text="状态")
        self.file_tree.column("name", width=260, minwidth=180)
        self.file_tree.column("status", width=90, stretch=False)
        fscroll = ttk.Scrollbar(left, command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=fscroll.set)
        self.file_tree.pack(side="left", fill="both", expand=True)
        fscroll.pack(side="right", fill="y")
        self.file_tree.bind("<<TreeviewSelect>>", self._on_file_select)
        self.file_tree.bind("<Double-1>", lambda _e: self._show_sql_for_active())
        self.file_tree.bind("<Button-3>", self._file_context_menu)
        self.file_tree.tag_configure("ok", foreground="#18794e")
        self.file_tree.tag_configure("warn", foreground="#9a6700")
        self.file_tree.tag_configure("blocked", foreground="#c0392b")
        self.file_tree.tag_configure("error", foreground="#c0392b")
        self.file_menu = tk.Menu(self.root, tearoff=0)
        self.file_menu.add_command(label="从列表移除", command=self.remove_selected_files)
        self.file_menu.add_separator()
        self.file_menu.add_command(label="全部清空", command=self.clear_files)

        info = tk.Frame(middle, bg="white")
        info.pack(fill="x", pady=(0, 6))
        tk.Label(info, textvariable=self.file_title_var, font=FONT_B, bg="white",
                 fg="#1f2d3d", anchor="w").pack(fill="x", padx=8, pady=(7, 2))
        tk.Label(info, textvariable=self.score_var, font=FONT, bg="white",
                 fg="#52606d", anchor="w").pack(fill="x", padx=8, pady=(0, 7))

        quick = tk.Frame(middle, bg="#f3f5f8")
        quick.pack(fill="x", pady=(0, 5))
        self._small_button(quick, "打开 FS", self.open_fs)
        self._small_button(quick, "打开 ★待确认", lambda: self.open_sheet("★待确认"))
        self._small_button(quick, "打开 缺词根", lambda: self.open_sheet("缺词根"))
        self._small_button(quick, "打开 存在问题", lambda: self.open_sheet("存在问题"))

        self.issue_tree = ttk.Treeview(
            middle, columns=("level", "where", "what", "fix"), show="headings")
        for key, title, width in (
                ("level", "级别", 75), ("where", "位置", 130),
                ("what", "问题", 250), ("fix", "修改建议", 320)):
            self.issue_tree.heading(key, text=title)
            self.issue_tree.column(key, width=width, minwidth=60)
        iscroll = ttk.Scrollbar(middle, command=self.issue_tree.yview)
        self.issue_tree.configure(yscrollcommand=iscroll.set)
        self.issue_tree.pack(side="left", fill="both", expand=True)
        iscroll.pack(side="right", fill="y")
        self.issue_tree.tag_configure("阻断", foreground="#c0392b")
        self.issue_tree.tag_configure("严重", foreground="#9a6700")
        self.issue_tree.tag_configure("警告", foreground="#2463a9")

        sqlbar = tk.Frame(right, bg="white")
        sqlbar.pack(fill="x", pady=(0, 5))
        self._small_button(sqlbar, "复制当前 SQL", self.copy_sql)
        self._small_button(sqlbar, "导出当前 SQL", self.export_sql)
        self.sql_hint = tk.Label(
            sqlbar, text="SQL 只保存在软件中，点击“导出”才写入文件",
            font=("Microsoft YaHei UI", 8), bg="white", fg="#8a96a5")
        self.sql_hint.pack(side="left", padx=8)

        self.sql_nb = ttk.Notebook(right)
        self.sql_nb.pack(fill="both", expand=True)

        bottom = ttk.Labelframe(self.root, text="运行日志", padding=4)
        bottom.pack(fill="x", padx=16, pady=(0, 10))
        self.log = tk.Text(bottom, height=6, font=("Consolas", 9), bg="#111827",
                           fg="#d1d5db", relief="flat", wrap="word")
        lscroll = ttk.Scrollbar(bottom, command=self.log.yview)
        self.log.configure(yscrollcommand=lscroll.set)
        self.log.pack(side="left", fill="x", expand=True)
        lscroll.pack(side="right", fill="y")
        self.log.configure(state="disabled")

    def _button(self, parent, text, command, primary=False):
        btn = ttk.Button(parent, text=text, command=command,
                         style="Primary.TButton" if primary else "Step.TButton")
        btn.pack(side="left", padx=(0, 6))
        self.buttons.append(btn)
        return btn

    def _small_button(self, parent, text, command):
        btn = ttk.Button(parent, text=text, command=command)
        btn.pack(side="left", padx=(0, 5))
        self.buttons.append(btn)
        return btn

    def _bind_dnd(self):
        if not DND_OK:
            return
        try:
            self.file_tree.drop_target_register(DND_FILES)
            self.file_tree.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:
            pass

    # --------------------------------------------------------------- files
    def add_paths(self, paths):
        files = WB.expand_paths(paths)
        if not files:
            self.log_line("没有找到可处理的 .xlsx 文件")
            return
        for path in files:
            if path in self.files:
                continue
            self.files[path] = {
                "path": path,
                "name": os.path.basename(path),
                "status": "waiting",
                "naming": None,
                "structure": None,
                "hive": None,
            }
            self.sql_store[path] = {}
            self.file_tree.insert("", "end", iid=path,
                                  values=(os.path.basename(path), "等待处理"))
        first = next(iter(self.files), None)
        if first and not self.file_tree.selection():
            self.file_tree.selection_set(first)
            self.file_tree.focus(first)
            self._on_file_select()
        self.status_var.set("已加入 %d 份 FS；默认会一键处理全部文件" % len(self.files))

    def pick_files(self):
        paths = filedialog.askopenfilenames(
            title="选择 FS 文件",
            filetypes=[("Excel 工作簿", "*.xlsx"), ("全部文件", "*.*")])
        if paths:
            self.add_paths(paths)

    def pick_folder(self):
        path = filedialog.askdirectory(title="选择包含 FS 的文件夹")
        if path:
            self.add_paths([path])

    def _on_drop(self, event):
        self.add_paths(self.root.tk.splitlist(event.data))

    def _selected(self):
        selected = list(self.file_tree.selection())
        if selected:
            return selected
        return list(self.files)

    def _selected_exact(self):
        return list(self.file_tree.selection())

    def _active(self):
        selected = list(self.file_tree.selection())
        return selected[0] if selected else (next(iter(self.files), None))

    def _file_context_menu(self, event):
        row = self.file_tree.identify_row(event.y)
        if not row:
            return
        if row not in self.file_tree.selection():
            self.file_tree.selection_set(row)
            self.file_tree.focus(row)
            self._on_file_select()
        try:
            self.file_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.file_menu.grab_release()

    def remove_selected_files(self):
        paths = self._selected_exact()
        if not paths:
            messagebox.showinfo("没有选择", "请先选择要移除的 FS")
            return
        if self.busy:
            messagebox.showinfo("正在处理", "当前批次结束后才能移除文件")
            return
        names = "\n".join(os.path.basename(p) for p in paths[:12])
        extra = "\n…" if len(paths) > 12 else ""
        if not messagebox.askyesno(
                "从列表移除",
                "只从工具列表移除，不会删除磁盘文件：\n\n" + names + extra):
            return
        self._remove_paths(paths)
        self.status_var.set("已从列表移除 %d 份 FS" % len(paths))

    def clear_files(self):
        if self.busy:
            messagebox.showinfo("正在处理", "当前批次结束后才能清空列表")
            return
        paths = list(self.files)
        if not paths:
            return
        if not messagebox.askyesno(
                "全部清空",
                "清空工具列表中的 %d 份 FS？\n不会删除磁盘上的 FS 文件。" % len(paths)):
            return
        self._remove_paths(paths)
        self.status_var.set("已清空 FS 列表")

    def _remove_paths(self, paths):
        for path in paths:
            if self.file_tree.exists(path):
                self.file_tree.delete(path)
            self.files.pop(path, None)
            self.sql_store.pop(path, None)
        remaining = next(iter(self.files), None)
        if remaining:
            self.file_tree.selection_set(remaining)
            self.file_tree.focus(remaining)
            self._on_file_select()
        else:
            self.file_title_var.set("未选择 FS")
            self.score_var.set("尚未体检")
            self._show_issues([])
            for tab in self.sql_nb.tabs():
                self.sql_nb.forget(tab)

    def _on_file_select(self, _event=None):
        path = self._active()
        if not path:
            self.file_title_var.set("未选择 FS")
            self.score_var.set("尚未体检")
            self._show_issues([])
            for tab in self.sql_nb.tabs():
                self.sql_nb.forget(tab)
            return
        state = self.files[path]
        self.file_title_var.set(state["name"])
        st = state.get("structure")
        if st:
            self.score_var.set(
                "%s｜评分 %s｜问题 %s 条｜%s" % (
                    "结构体检通过" if st["passed"] else "结构体检未通过",
                    st["score"], len(st["issues"]), st["sheet"]))
            self._show_issues(st["issues"])
        else:
            self.score_var.set("尚未体检")
            self._show_issues([])
        self._show_sql_for_active()

    def _show_issues(self, issues):
        for item in self.issue_tree.get_children():
            self.issue_tree.delete(item)
        for row in issues:
            level = row.get("level", "")
            self.issue_tree.insert(
                "", "end",
                values=(level, row.get("where", ""), row.get("what", ""),
                        row.get("fix", "")),
                tags=(level,))

    def _set_status(self, path, status):
        if path not in self.files:
            return
        self.files[path]["status"] = status
        tag = status if status in ("ok", "warn", "blocked", "error") else ""
        self.file_tree.item(path, values=(
            self.files[path]["name"], STATUS_LABEL.get(status, status)), tags=(tag,))

    # ------------------------------------------------------------ actions
    def settings(self):
        try:
            threshold = int(float(self.threshold_var.get().strip()))
        except ValueError:
            raise ValueError("体检阈值必须是 0–100 的整数")
        if not 0 <= threshold <= 999999:
            raise ValueError("体检阈值必须在 0–999999 之间")
        dt = self.dt_var.get().strip()
        if dt:
            datetime.date.fromisoformat(dt)
        return {
            "threshold": threshold,
            "dt": dt,
            "quick": self.quick_var.get(),
            "catalog": "hive_catalog_hms",
            "layer": "",
        }

    def start(self, action):
        if self.busy:
            messagebox.showinfo("正在处理", "当前批次尚未结束")
            return
        files = self._selected()
        if not files:
            messagebox.showinfo("没有 FS", "请先添加要处理的 FS")
            return
        try:
            settings = self.settings()
        except (ValueError, TypeError) as exc:
            messagebox.showerror("参数错误", str(exc))
            return
        busy = WB.find_busy_files(files)
        if busy:
            detail = "\n".join("%s：%s" % (os.path.basename(p), reason)
                               for p, reason in busy[:12])
            messagebox.showerror(
                "文件被占用",
                "以下 FS 正被 WPS/Excel 等程序占用。\n"
                "请全部关闭并保存后重新执行：\n\n" + detail)
            self.log_line("已阻止执行：有 %d 份 FS 被占用" % len(busy))
            return

        self.busy = True
        self.cancel_event.clear()
        self._set_buttons(False)
        self.status_var.set("正在处理 %d 份 FS…" % len(files))
        write_sheet = bool(self.sheet_var.get())
        threading.Thread(
            target=self._work,
            args=(action, files, settings, write_sheet),
            daemon=True,
        ).start()

    def cancel(self):
        if self.busy:
            self.cancel_event.set()
            self.status_var.set("已请求停止：当前步骤结束后停止")

    def _work(self, action, files, settings, write_sheet):
        done = 0
        for n, path in enumerate(files, 1):
            if self.cancel_event.is_set():
                break
            name = os.path.basename(path)
            self.q.put(("row", path, "running"))
            self.q.put(("log", "[%d/%d] %s" % (n, len(files), name)))
            try:
                if action in ("full", "naming"):
                    naming = WB.run_naming(
                        path, log=lambda text, p=path: self.q.put(("log", text)))
                    self.q.put(("naming", path, naming))
                    if action == "naming":
                        self.q.put(("row", path, "ok"))

                if action in ("full", "structure", "expansion", "hive"):
                    structure = WB.run_structure(
                        path, settings, write_sheet=write_sheet,
                        include_check_sql=action in ("full", "expansion"),
                        log=lambda text, p=path: self.q.put(("log", text)))
                    self.q.put(("structure", path, structure))
                    if not structure["passed"]:
                        self.q.put(("row", path, "blocked"))
                        if action == "hive":
                            self.q.put(("log", "结构体检未通过，禁止生成 Hive SQL"))
                        done += 1
                        continue
                    else:
                        self.q.put(("row", path, "ok"
                                    if action in ("structure", "expansion") else "warn"))

                    if action in ("structure", "expansion"):
                        done += 1
                        continue

                if action in ("full", "hive"):
                    hive = WB.run_hive_sql(
                        path, settings,
                        log=lambda text, p=path: self.q.put(("log", text)))
                    self.q.put(("hive", path, hive))
                    self.q.put(("row", path,
                                "ok" if hive["status"] == "sql" else
                                "warn" if hive["status"] == "draft" else "blocked"))

                done += 1
            except SystemExit as exc:
                self.q.put(("row", path, "error"))
                self.q.put(("log", "%s：%s" % (name, exc)))
            except Exception:
                self.q.put(("row", path, "error"))
                self.q.put(("log", "%s 出错：\n%s" % (name, traceback.format_exc())))
        self.q.put(("end", done))

    # --------------------------------------------------------------- SQL
    def _store_sql(self, kind, text, state, path):
        box = self.sql_store.setdefault(path, {})
        box[kind] = {"text": text, "status": state}
        if path == self._active():
            self._show_sql_for_active()

    def _show_sql_for_active(self):
        for tab in self.sql_nb.tabs():
            self.sql_nb.forget(tab)
        path = self._active()
        if not path:
            return
        box = self.sql_store.get(path, {})
        for key, title in (("check", "膨胀检查 SQL"), ("hive", "Hive SQL")):
            item = box.get(key)
            if not item or not item.get("text"):
                continue
            self._sql_tab(title, item["text"])

    def _sql_tab(self, title, text):
        frame = tk.Frame(self.sql_nb, bg="white")
        yscroll = tk.Scrollbar(frame, orient="vertical", width=18, takefocus=False)
        xscroll = tk.Scrollbar(frame, orient="horizontal", takefocus=False)
        view = tk.Text(frame, font=MONO, wrap="none", undo=False,
                       bg="#fbfcfe", fg="#202a36", insertbackground="#202a36",
                       relief="flat", padx=8, pady=8)
        view.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        yscroll.configure(command=view.yview)
        xscroll.configure(command=view.xview)
        view.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        view.insert("1.0", text or "")
        self._highlight_sql(view)
        view.configure(state="disabled")
        self._bind_sql_scroll(view, yscroll, xscroll)
        self.sql_nb.add(frame, text=title)

    def _bind_sql_scroll(self, view, yscroll, xscroll):
        def wheel(event):
            if getattr(event, "num", None) == 4:
                units = -3
            elif getattr(event, "num", None) == 5:
                units = 3
            else:
                delta = getattr(event, "delta", 0)
                units = -3 if delta > 0 else 3 if delta < 0 else 0
            if units:
                view.yview_scroll(units, "units")
            return "break"

        for widget in (view, yscroll, xscroll):
            widget.bind("<MouseWheel>", wheel)
            widget.bind("<Button-4>", wheel)
            widget.bind("<Button-5>", wheel)
        view.bind("<Button-1>", lambda _e: view.focus_set())
        view.bind("<Prior>", lambda _e: (view.yview_scroll(-1, "pages"), "break")[1])
        view.bind("<Next>", lambda _e: (view.yview_scroll(1, "pages"), "break")[1])
        view.bind("<Home>", lambda _e: (view.yview_moveto(0), "break")[1])
        view.bind("<End>", lambda _e: (view.yview_moveto(1), "break")[1])

    def _highlight_sql(self, widget):
        widget.tag_configure("kw", foreground="#075985", font=("Consolas", 10, "bold"))
        widget.tag_configure("comment", foreground="#6b7280")
        widget.tag_configure("string", foreground="#9a3412")
        text = widget.get("1.0", "end-1c")
        for match in re.finditer(r"--[^\n]*|/\*.*?\*/", text, re.S):
            widget.tag_add("comment", "1.0+%dc" % match.start(),
                           "1.0+%dc" % match.end())
        for match in re.finditer(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"", text):
            widget.tag_add("string", "1.0+%dc" % match.start(),
                           "1.0+%dc" % match.end())
        for match in re.finditer(
                r"\b(SELECT|FROM|LEFT|RIGHT|INNER|JOIN|ON|WHERE|GROUP|BY|"
                r"ORDER|HAVING|AS|WITH|UNION|ALL|CASE|WHEN|THEN|ELSE|END|"
                r"COUNT|SUM|AVG|MIN|MAX|CONCAT|SUBSTR|COALESCE|DISTINCT)\b",
                text, re.I):
            widget.tag_add("kw", "1.0+%dc" % match.start(),
                           "1.0+%dc" % match.end())

    def _current_sql(self):
        tab = self.sql_nb.select()
        if not tab:
            return ""
        frame = self.root.nametowidget(tab)
        for child in frame.winfo_children():
            if isinstance(child, tk.Text):
                return child.get("1.0", "end-1c")
        return ""

    def copy_sql(self):
        text = self._current_sql()
        if not text:
            messagebox.showinfo("没有 SQL", "当前没有可复制的 SQL")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status_var.set("SQL 已复制到剪贴板")

    def export_sql(self):
        text = self._current_sql()
        path = self._active()
        if not text or not path:
            messagebox.showinfo("没有 SQL", "当前没有可导出的 SQL")
            return
        title = self.sql_nb.tab(self.sql_nb.select(), "text").replace(" ", "")
        initial = "%s-%s.sql" % (os.path.splitext(os.path.basename(path))[0], title)
        target = filedialog.asksaveasfilename(
            title="导出 SQL", initialfile=initial,
            defaultextension=".sql",
            filetypes=[("SQL 文件", "*.sql"), ("全部文件", "*.*")])
        if target:
            WB.save_text(target, text)
            self.status_var.set("SQL 已导出：" + target)
            self.log_line("导出 SQL：" + target)

    # ------------------------------------------------------------- utility
    def log_line(self, text):
        line = "[%s] %s\n" % (datetime.datetime.now().strftime("%H:%M:%S"), text)
        self.log.configure(state="normal")
        self.log.insert("end", line)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _set_buttons(self, enabled):
        for btn in self.buttons:
            try:
                btn.configure(state="normal" if enabled else "disabled")
            except Exception:
                pass

    def _drain(self):
        try:
            while True:
                event = self.q.get_nowait()
                kind = event[0]
                if kind == "log":
                    self.log_line(event[1])
                elif kind == "row":
                    self._set_status(event[1], event[2])
                elif kind == "naming":
                    self.files[event[1]]["naming"] = event[2]
                elif kind == "structure":
                    path, data = event[1], event[2]
                    self.files[path]["structure"] = data
                    if data.get("check_sql"):
                        self._store_sql("check", data["check_sql"], "ok", path)
                    if path == self._active():
                        self._on_file_select()
                elif kind == "hive":
                    path, data = event[1], event[2]
                    self.files[path]["hive"] = data
                    if data.get("sql"):
                        self._store_sql("hive", data["sql"], data["status"], path)
                    if path == self._active():
                        self._show_sql_for_active()
                elif kind == "end":
                    self.busy = False
                    self._set_buttons(True)
                    if self.cancel_event.is_set():
                        self.status_var.set("已停止，已完成 %d 份" % event[1])
                    else:
                        self.status_var.set("处理结束，已完成 %d 份" % event[1])
        except queue.Empty:
            pass
        self.root.after(80, self._drain)

    def open_fs(self):
        path = self._active()
        if path:
            os.startfile(path)

    def open_sheet(self, sheet):
        path = self._active()
        if path:
            activate_sheet(path, sheet)
            os.startfile(path)

    def close(self):
        if self.busy and not messagebox.askyesno(
                "仍在处理", "当前批次仍在运行，确定关闭窗口？"):
            return
        self.cancel_event.set()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    ToolApp().run()
