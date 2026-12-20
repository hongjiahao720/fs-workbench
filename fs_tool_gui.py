"""FS 加工处理工具。"""
import datetime
from pathlib import Path
import fs_changes
import fs_reports
import fs_decisions
import os
import re
import sys
import traceback
import zipfile

import fs_theme as theme
from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt, QSettings, QThread, Signal, QSize, QItemSelectionModel
from PySide6.QtGui import QShortcut

import fspaths
import fs_ai
import fs_agent
from fs_assistant_ui import Assistant
from studio_ui import Studio, read_file
import fs_model_name as FMN
import fs_workbench as WB
from fs_ui import (BLUE, GREEN, INK, MUTED, ORANGE, RED, STYLE,
                   Results, SqlEditor, SqlColors, SqlPage, box, button, icon, label)
from field_ui import FieldResults, ModeBar

APP_NAME = "FS加工处理工具"
STEPS = ("模型英文命名", "字段命名", "结构体检", "膨胀检查 SQL", "Hive SQL")
ACTIONS = ("model", "naming", "structure", "expansion", "hive")
STATUS = {
    "stale": ("已失效", ORANGE),
    "waiting": ("等待处理", MUTED), "running": ("处理中", BLUE),
    "ok": ("已完成", GREEN), "warn": ("需关注", ORANGE),
    "blocked": ("未通过", RED), "error": ("失败", RED), "stopped": ("已停止", MUTED),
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



class Batch(QThread):
    log = Signal(str)
    changed = Signal(str, dict)

    def __init__(self, paths, action, settings):
        super().__init__()
        self.paths = paths
        self.action = action
        self.settings = settings
        self.done = 0

    def run(self):
        for i, path in enumerate(self.paths, 1):
            if self.isInterruptionRequested():
                break
            self.log.emit(f"[{i}/{len(self.paths)}] {os.path.basename(path)}")
            try:
                self.process(path)
            except (SystemExit, Exception) as exc:
                self.changed.emit(path, dict(status="error", error=str(exc), hive=None))
                self.log.emit(traceback.format_exc())
            self.done += 1

    def review(self, path, st, sql=""):
        phase = "SQL 复核" if sql else "业务逻辑检查"
        self.log.emit("DeepSeek · " + phase)
        try:
            issues = fs_agent.review(path, st, sql)
        except Exception as exc:
            note = phase + "未完成，已退回规则模式：" + str(exc)
            self.log.emit(note)
            self.changed.emit(path, dict(ai_note=note))
            return "warn"
        if not issues:
            return "ok"
        note = "；".join(issues)
        st = dict(st,passed=False,check_sql="",issues=list(st["issues"]))
        st["issues"].extend(dict(level="阻断",where=phase,what=x,fix="前往 AI 助手核对业务口径") for x in issues)
        self.changed.emit(path,dict(status="blocked",step=4 if sql else 2,structure=st.copy(),ai_note=note,hive=None))
        self.log.emit(note)
        return "blocked"

    def process(self, path):
        action = self.action
        model = action == "model" or (action == "full" and self.settings.get("domain"))
        naming = action in ("full", "naming", "modify")
        warning = False
        # 新一轮开始就撤下旧体检和 SQL，失败或停止时也不能显示旧结果。
        state = dict(status="running", step=0 if model else 1, structure=None,
                     hive=None, error="", expansion=False, ai_note="", version=None)
        if model or action == "audit":
            state["model"] = None
        if naming or action == "audit":
            state["naming"] = None
        self.changed.emit(path, state)
        if model:
            domain = self.settings.get("domain") or ""
            if domain and action=="full" and FMN.read_info(path).get("tbl_en"):
                self.log.emit("保留已填模型表名，可用「生成正式表名」预览改名。")
            elif domain:
                res = WB.run_model_name(path, domain, self.settings.get("suffix") or "_df",
                                        log=self.log.emit,
                                        cn_override=(self.settings.get("model_cn") or {}).get(path))
                ok = res.get("status") == "ok"
                self.changed.emit(path, dict(
                    model=res, step=0 if (not ok and action == "model") else 1,
                    status="blocked" if (not ok and action == "model") else "running",
                    error="" if ok else res.get("error", "")))
                if not ok:
                    self.changed.emit(path, dict(status="blocked", step=0))
                    return
            elif action == "model":
                self.changed.emit(path, dict(model=dict(status="blocked", error="没选主题域"),
                                             status="blocked", step=0, error="没选主题域"))
                return
        if action=="audit":
            try:
                result = WB.run_naming(path, preview=True)
            except (Exception,SystemExit) as exc:
                warning = True
                self.changed.emit(path,dict(error="命名预检未完成 · "+str(exc)))
            else:
                warning = bool(result["todo"] or result.get("conflicts"))
                self.changed.emit(path,dict(naming=result,step=2))
        if naming:
            result = WB.run_naming(path, log=self.log.emit, ai=self.settings.get("ai"))
            warning = bool(result["todo"] or result.get("conflicts"))
            status = "warn" if warning else "ok"
            self.changed.emit(path, dict(naming=result, step=1 if action=="naming" else 2,
                                         status=status if action == "naming" else "running"))
            if action == "naming":
                self.changed.emit(path, dict(version=fs_changes.digest(Path(path))))
                return
        if self.isInterruptionRequested():
            self.changed.emit(path, dict(status="stopped"))
            return
        expansion = action in ("full", "expansion")
        version = fs_changes.digest(Path(path))
        st = WB.run_structure(path, self.settings, write_sheet=action != "audit" and self.settings["write_sheet"],
                              include_check_sql=expansion, log=self.log.emit,
                              on_expansion=lambda: self.changed.emit(path, dict(step=3)))
        if action != "audit" and self.settings["write_sheet"]:
            version = fs_changes.digest(Path(path))
        if not version or version != fs_changes.digest(Path(path)):
            self.changed.emit(path, dict(status="stale", error="体检期间 FS 已变化，请重试", structure=None, hive=None))
            return
        self.changed.emit(path, dict(version=version))
        if not st["passed"]:
            self.changed.emit(path, dict(structure=st, status="blocked", step=2))
            return
        hive = action in ("full", "hive")
        status = "warn" if warning or (expansion and not st["check_sql"]) else "ok"
        if action != "audit" and self.settings.get("logic"):
            verdict = self.review(path,st)
            if verdict=="blocked":
                return
            if verdict=="warn":
                status="warn"
        if self.isInterruptionRequested():
            self.changed.emit(path,dict(status="stopped"))
            return
        self.changed.emit(path, dict(structure=st, step=4, expansion=expansion,
                                     status="running" if hive else status))
        if hive:
            if self.isInterruptionRequested():
                self.changed.emit(path, dict(status="stopped"))
                return
            result = WB.run_hive_sql(path, self.settings, log=self.log.emit)
            if version != fs_changes.digest(Path(path)):
                self.changed.emit(path,dict(status="stale",error="生成期间 FS 已变化，请重试",structure=None,hive=None))
                return
            if self.settings.get("review") and result.get("sql"):
                verdict = self.review(path,st,result["sql"])
                if verdict=="blocked":
                    return
                if verdict=="warn":
                    status="warn"
            status = {"sql": status, "draft": "warn", "blocked": "blocked"}.get(
                result["status"], "error")
            self.changed.emit(path, dict(hive=result, status=status, step=4,
                                         error=result.get("msg", "") if status == "error" else ""))


class ToolApp(W.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(icon("layers", BLUE))
        self.appearance = QSettings(os.path.join(os.path.dirname(fs_ai.config_path()),"appearance.ini"),QSettings.IniFormat)
        theme.apply_theme(self,self.appearance.value("dark",False,type=bool))
        theme.style(self, STYLE)
        available = self.screen().availableGeometry()
        self.resize(min(1350, available.width() - 35), min(830, available.height() - 65))
        self.setMinimumSize(980, 610)
        self.setAcceptDrops(True)
        self.files = {}
        self.batch = None
        self.settings = dict(threshold=60, dt="", quick=False, write_sheet=False,
                             catalog="hive_catalog_hms", layer="",
                             domain="", suffix="_df", ai=bool(fs_ai.load_config().get("ai")))
        self.home = fspaths.ensure()
        root = W.QWidget()
        self.setCentralWidget(root)
        outer = box(root, True, gap=0)

        top = W.QFrame()
        top.setObjectName("top")
        header = box(top, margins=(16, 0, 12, 0), gap=4)
        logo = label("")
        logo.setPixmap(icon("layers").pixmap(31, 31))
        header.addWidget(logo)
        header.addWidget(label("FS Workbench", 18, INK, True))
        header.addSpacing(18)
        self.nav = []
        for index, (title, symbol) in enumerate((("FS 工作台","grid"),("SQL 工作区","terminal"),
                                                 ("AI 助手","star"),("知识库","book"))):
            nav = button(" "+title, lambda _, i=index: self.pages.setCurrentIndex(i))
            nav.setObjectName("section")
            nav.setCheckable(True)
            nav.setAutoExclusive(True)
            nav.setIconSize(QSize(18,18))
            nav.theme_icon = lambda n=nav, k=symbol: icon(k,theme.color(BLUE if n.isChecked() else MUTED))
            self.nav.append(nav)
            header.addWidget(nav)
        header.addStretch()
        header.addWidget(label("0.3.0 R5.1",12,MUTED))
        self.library = label("", 13)
        self.theme_button = button("", lambda: self.set_appearance(not theme.is_dark()), flat=True)
        self.theme_button.setIconSize(QSize(18,18))
        header.addWidget(self.theme_button)
        self.config = button(" 设置", self.configure, "gear", True)
        header.addWidget(self.config)
        self.check_library()
        outer.addWidget(top)

        split = W.QSplitter()
        split.setHandleWidth(1)
        split.setChildrenCollapsible(False)
        self.pages = W.QTabWidget()
        self.assistant = Assistant(self)
        self.pages.addTab(split, "FS 工作台")
        self.pages.addTab(self.assistant, "AI 助手")
        self.pages.addTab(self.assistant.library, "知识库")
        self.studio = Studio(self)
        for chat,studio in [(self.assistant.mode,self.studio.mode),(self.assistant.thinking,self.studio.effort)]:
            chat.currentTextChanged.connect(studio.setCurrentText)
            studio.currentTextChanged.connect(chat.setCurrentText)
        self.mapping = fs_reports.Mapping(self.studio)
        self.pages.insertTab(1,self.studio,"SQL 工作区")
        self.pages.tabBar().hide()
        self.pages.currentChanged.connect(self.refresh_appearance)
        outer.addWidget(self.pages, 1)
        side = W.QFrame()
        side.setObjectName("sidebar")
        side.setMinimumWidth(220)
        side.setMaximumWidth(520)
        split.addWidget(side)
        left = box(side, True, (12, 13, 12, 12), 8)
        row = box(None, gap=5)
        left.addLayout(row)
        row.addWidget(label("工作文件", 16, INK, True))
        self.count = label("0", 13, BLUE, True)
        theme.style(self.count, "background:#deebff;color:#2359bd;border-radius:6px;padding:2px 7px;")
        row.addWidget(self.count)
        row.addStretch()
        self.add = button("", self.pick_files, "add", True)
        self.folder = button("", self.pick_folder, "folder", True)
        for btn, tip in ((self.add, "添加 FS 文件"), (self.folder, "添加文件夹（仅当前层）")):
            btn.setToolTip(tip)
            btn.setAccessibleName(tip)
            row.addWidget(btn)
        self.search = W.QLineEdit()
        self.search.addAction(icon("search", MUTED), W.QLineEdit.LeadingPosition)
        self.search.setPlaceholderText("搜索文件")
        self.search.setClearButtonEnabled(True)
        left.addWidget(self.search)
        self.list = W.QListWidget()
        self.list.setAcceptDrops(False)
        self.list.setSelectionMode(W.QAbstractItemView.ExtendedSelection)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self.menu)
        self.list.itemSelectionChanged.connect(self.selection)
        self.search.textChanged.connect(self.filter_files)
        QShortcut("Delete", self.list, context=Qt.WidgetShortcut, activated=self.remove_selected)
        left.addWidget(self.list, 1)
        self.progress_text = label("", 13, MUTED)
        self.progress = W.QProgressBar()
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        left.addWidget(self.progress_text)
        left.addWidget(self.progress)
        self.summary = button(" 审查汇总 / 导出", self.open_summary,"grid")
        left.addWidget(self.summary)
        self.clear = button(" 清空列表", self.clear_all, "trash")
        ai_config = fs_ai.load_config()
        self.ai_options = {}
        self.ai_more = button("AI 增强选项",flat=True)
        self.ai_more.setCheckable(True)
        self.ai_more.toggled.connect(self.show_ai_options)
        left.addWidget(self.ai_more)
        for key,title in (("ai","AI 辅助字段命名"),("logic","AI 检查特殊业务逻辑"),("review","AI 复核 Hive SQL")):
            opt = W.QCheckBox(title)
            opt.setChecked(bool(ai_config.get(key)))
            opt.toggled.connect(lambda value,k=key:self.settings.update({k:value}))
            opt.toggled.connect(self.show_ai_options)
            self.ai_options[key]=opt
            self.settings[key]=opt.isChecked()
            left.addWidget(opt)
        left.addWidget(self.clear)

        pane = W.QWidget()
        split.addWidget(pane)
        split.setSizes([250, 1100])
        split.setStretchFactor(1, 1)
        main = box(pane, True, (16, 11, 16, 10), 9)
        row = box(None, gap=7)
        main.addLayout(row)
        self.mode = ModeBar()
        row.addWidget(self.mode)
        self.mode.currentChanged.connect(self.mode_changed)
        row.addStretch()
        title_row = box(None, gap=6)
        main.addLayout(title_row)
        self.file_logo = label("")
        self.file_logo.setPixmap(icon("file", GREEN).pixmap(25,25))
        title_row.addWidget(self.file_logo)
        self.title = label("", 18, INK, True)
        self.title.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Fixed)
        self.title.setMinimumWidth(0)
        title_row.addWidget(self.title,1)
        self.badge = label("")
        title_row.addWidget(self.badge)
        self.attach_old = button("关联原 SQL", self.open_existing)
        self.single = button("单步执行  ")
        menu = W.QMenu(self.single)
        for key, text in zip(ACTIONS, STEPS):
            menu.addAction(text, lambda checked=False, k=key: self.gen_model_name() if k=="model" else self.start(k))
        self.single.setMenu(menu)
        row.addWidget(self.single)
        self.run_btn = button(" 一键加工", self.run_or_stop, "play", color="white")
        self.run_btn.setObjectName("primary")
        row.addWidget(self.attach_old)
        row.addWidget(self.run_btn)

        self.model_row = W.QWidget()
        mrow = box(self.model_row, gap=6)
        main.addWidget(self.model_row)
        self.mode_info = label("",13,MUTED)
        mode_bar = box(None,gap=6)
        main.addLayout(mode_bar)
        mode_bar.addWidget(self.mode_info,1)
        self.compare_fs_btn = button("核对存量 SQL",lambda:self.open_revision(True),"grid")
        self.compare_fs_btn.setToolTip("读取一份 ECM 下载的 FS，核对 ITBP 标记和中台 SQL")
        mode_bar.addWidget(self.compare_fs_btn)
        mrow.addWidget(label("中文表名", 14, INK, True))
        self.model_cn_edit = W.QLineEdit()
        self.model_cn_edit.setPlaceholderText("读取 FS 中文表名")
        self.model_cn_edit.setMinimumWidth(70)
        self.model_cn_edit.textEdited.connect(self.on_model_cn_edited)
        mrow.addWidget(self.model_cn_edit,1)
        mrow.addWidget(label("主题域", 14, INK, True))
        self.domain_box = W.QComboBox()
        self.domain_box.setMinimumWidth(122)
        self.domain_box.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.domain_box.addItem("未选择", "")
        for d in FMN.load_domains():
            self.domain_box.addItem("%s（%s）" % (d["cn"], d["code"].lower()), d["cn"])
        mrow.addWidget(self.domain_box)
        mrow.addWidget(label("增全量", 14, INK, True))
        self.suffix_box = W.QComboBox()
        for name, code in FMN.SUFFIXES[:2]:
            self.suffix_box.addItem("%s %s" % (name, code), code)
        mrow.addWidget(self.suffix_box)
        self.model_btn = button(" 生成正式表名", self.gen_model_name, "play")
        mrow.addWidget(self.model_btn)


        self.stack = W.QStackedWidget()
        main.addWidget(self.stack, 1)
        welcome = W.QFrame()
        theme.style(welcome, "QFrame#drop {background:#f7faff;border:2px dashed #c0d5fa;border-radius:14px;}")
        welcome.setObjectName("drop")
        self.stack.addWidget(welcome)
        intro = box(welcome, True, gap=15)
        intro.addStretch()
        illustration = label("")
        illustration.setPixmap(icon("layers", BLUE).pixmap(58, 58))
        intro.addWidget(illustration, 0, Qt.AlignCenter)
        self.prompt = label("将 FS 文件或文件夹拖到这里", 21, INK, True)
        intro.addWidget(self.prompt, 0, Qt.AlignCenter)
        intro.addWidget(label("支持多份 .xlsx 文件，文件夹仅处理当前层", 14, MUTED), 0, Qt.AlignCenter)
        options = box(None)
        intro.addLayout(options)
        options.addStretch()
        choose = button(" 添加 FS", self.pick_files, "add", color="white")
        choose.setObjectName("primary")
        options.addWidget(choose)
        options.addWidget(button(" 添加文件夹", self.pick_folder, "folder"))
        options.addStretch()
        self.intro_note = label("", 13, MUTED)
        intro.addWidget(self.intro_note, 0, Qt.AlignCenter)
        intro.addStretch()

        work = W.QSplitter()
        work.setChildrenCollapsible(False)
        work.setHandleWidth(3)
        self.stack.addWidget(work)
        results = W.QWidget()
        results.setMinimumWidth(426)
        results.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Preferred)
        work.addWidget(results)
        body = box(results, True, gap=7)
        self.flow = W.QWidget()
        flow = box(self.flow, margins=(2, 0, 2, 0), gap=6)
        body.addWidget(self.flow)
        self.steps = []
        for i, name in enumerate(("模型英文命名", "字段命名", "结构体检", "膨胀检查", "Hive SQL")):
            if i:
                line = W.QFrame()
                line.setFixedHeight(2)
                theme.style(line, "background:#dce4ef;")
                flow.addWidget(line, 1)
            marker = label("")
            marker.setFixedSize(25, 25)
            marker.setAlignment(Qt.AlignCenter)
            flow.addWidget(marker)
            flow.addWidget(label(name, 13, MUTED))
            self.steps.append(marker)
        self.names = FieldResults(self)
        work.addWidget(self.names.detail)
        work.setStretchFactor(0,1)
        work.setSizes([740,270])
        self.names.detail.hide()
        body.addWidget(self.names.cards)
        self.tabs = W.QTabWidget()
        theme.style(self.tabs.tabBar(),"QTabBar::tab {font-size:14px;margin-right:4px;padding:8px 7px;}")
        body.addWidget(self.tabs, 1)
        all_rows = ("全部", BLUE, "#edf5ff")
        self.issues = Results(("级别", "位置", "问题", "修改建议"),
                              [all_rows, ("阻断", RED, "#fff0f1"), ("严重", "#c15816", "#fff2e8"),
                               ("警告", "#926200", "#fff8df")], [85, 175, 0, 0])
        self.tabs.currentChanged.connect(self.names.tab_changed)
        self.issues.table.setToolTip("双击复制文件名、工作表、问题位置和建议")
        self.issues.table.cellDoubleClicked.connect(self.issue_location)
        self.tabs.addTab(self.issues, "体检结果")
        self.tabs.addTab(self.names, "字段明细")
        self.check_sql = SqlPage(STEPS[3], self.feedback)
        self.hive_sql = SqlPage(STEPS[4], self.feedback)
        for page in (self.check_sql, self.hive_sql):
            self.tabs.addTab(page, page.title)
            page.guard = self.current_result
            edit_btn = button("去编辑",lambda _,p=page:self.edit_generated(p))
            page.layout().itemAt(0).layout().addWidget(edit_btn)
            page.edit_btn = edit_btn
        row = box(None,gap=4)
        body.addLayout(row)
        self.links = []
        for text, sheet, key in (("打开 FS", "", "open"), ("待确认", "★待确认", "info"),
                                 ("缺词根", "缺词根", "book"), ("存在问题", "存在问题", "warn")):
            btn = button(" " + text, lambda _, n=sheet: self.open_sheet(n), key)
            (title_row if len(self.links)<2 else row).addWidget(btn)
            self.links.append(btn)
        self.resolve = button("填写待确认", self.resolve_pending)
        self.resolve.setToolTip("开发者直接填写，保存后重新命名；ITBP 也可以在 Excel 的★待确认工作表填写")
        title_row.addWidget(self.resolve)
        self.links[1].setText("Excel 待确认")
        self.links[1].setToolTip("打开 Excel 的★待确认表，供 ITBP 填写。保存并关闭文件后重新命名。")
        for item in [*self.links, self.resolve]:
            theme.style(item, "padding:5px 7px;")
        self.rule_btn = button(" 记规则", self.remember_rule, "book")
        theme.style(self.rule_btn, "padding:5px 7px;")
        self.rule_btn.setToolTip("用一句自然语言告诉 AI 一条命名规则，确认后写进知识库（20/22/23/24/26）")
        row.addWidget(self.rule_btn)
        self.handoff = button("前往 AI 助手",self.assistant.handoff)
        self.handoff.setToolTip("切换到 AI 助手，发送前请检查关联内容")
        row.addWidget(self.handoff)
        row.addStretch()

        self.log = W.QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        self.log.setMaximumHeight(104)
        self.log.hide()
        outer.addWidget(self.log)
        bottom = W.QFrame()
        bottom.setObjectName("bottom")
        bar = box(bottom, margins=(17, 1, 17, 1))
        self.status = label("就绪", 13, MUTED)
        self.status.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        bar.addWidget(self.status, 1)
        self.log_btn = button("运行日志  ∧", self.toggle_log, flat=True)
        bar.addWidget(self.library)
        bar.addWidget(label("本地工作区", 12, MUTED))
        bar.addWidget(self.log_btn)
        outer.addWidget(bottom)
        self.mode_changed()
        self.refresh_appearance()
        self.studio.workspace.restore(read_file)

    def set_appearance(self, dark):
        key = "sql_dark" if self.pages.currentWidget() is self.studio else "dark"
        self.appearance.setValue(key,dark)
        self.appearance.sync()
        self.refresh_appearance()

    def refresh_appearance(self):
        index = self.pages.currentIndex()
        self.nav[index].setChecked(True)
        sql = self.pages.currentWidget() is self.studio
        dark = self.appearance.value("sql_dark" if sql else "dark", sql, type=bool)
        if theme.is_dark() != dark:
            theme.apply_theme(self,dark)
            for editor in self.findChildren(SqlEditor):
                editor.highlight_line()
            for highlighter in self.findChildren(SqlColors):
                highlighter.rehighlight()
            self.studio.refresh_report_colors()
            self.names.refresh_detail()
            for page in (self.assistant, self.assistant.library):
                if hasattr(page, "refresh_theme"):
                    page.refresh_theme()
        for nav in self.nav:
            nav.setIcon(nav.theme_icon())
        self.theme_button.setIcon(icon("sun" if dark else "moon",theme.color(INK)))
        tip = ("SQL 工作区" if sql else "工作台、助手和知识库") + ("切换到浅色" if dark else "切换到深色")
        self.theme_button.setToolTip(tip)
        self.theme_button.setAccessibleName(tip)

    def show_ai_options(self):
        audit = self.mode.currentData()=="audit"
        self.ai_more.setVisible(not audit)
        for opt in self.ai_options.values():
            opt.setVisible(not audit and self.ai_more.isChecked())
        count = sum(x.isChecked() for x in self.ai_options.values())
        self.ai_more.setText(("收起 AI 选项" if self.ai_more.isChecked() else "AI 增强选项")+
                             (f" · 已启用 {count} 项" if count else " · 已关闭"))

    def update_progress(self):
        n = len(self.files)
        done = sum(f["status"] not in ("waiting","running","stale","stopped") for f in self.files.values())
        self.progress.setRange(0,max(1,n))
        self.progress.setValue(done)
        self.progress_text.setText(f"批次进度      已处理 {done} / {n}")
        self.progress_text.setVisible(bool(n))
        self.progress.setVisible(bool(n))

    def mode_changed(self):
        mode = self.mode.currentData()
        self.flow.setVisible(mode=="full")
        self.tabs.setTabVisible(2,mode!="audit")
        self.tabs.setTabVisible(3,mode!="audit")
        self.show_ai_options()
        self.mode_info.setVisible(mode!="full")
        self.mode_info.setWordWrap(True)
        self.mode_info.setText("选一份 ECM 下载的 FS，查看标记并粘贴中台 SQL。应用前请补充目标 DDL。"
                               if mode=="modify" else "预检命名和结构，不修改文件，不调用 AI。双击问题复制位置，可导出审查汇总。")
        self.intro_note.setText("只读体检，不修改文件" if mode=="audit" else "只补空白英文名，直接写回原件。请先关闭 Excel 或 WPS")
        self.attach_old.setVisible(mode=="modify")
        self.compare_fs_btn.setVisible(mode=="modify")
        self.single.setVisible(mode!="audit")
        self.single.menu().actions()[0].setVisible(mode=="full")
        for opt in self.ai_options.values():
            opt.setEnabled(mode!="audit")
        for item in [self.resolve, self.rule_btn, self.handoff, *self.links[1:]]:
            item.setVisible(mode!="audit")
        self.selection()

    def open_revision(self,from_fs=False):
        if self.batch:
            self.feedback("请等待当前加工完成")
            return
        from fs_revision import RevisionDialog
        studio = self.studio
        doc = studio.doc()
        if from_fs:
            paths = self.selected()
            if len(paths)>1:
                self.feedback("请只选一份从 ECM 下载的当前 FS")
                return
            path = Path(paths[0]).resolve() if paths else None
            matches = [studio.tabs.widget(i) for i in range(studio.tabs.count())]
            matches = [d for d in matches if d.context and Path(d.context[0]).resolve()==path]
            if doc not in matches:
                doc = matches[0] if len(matches)==1 else None
        else:
            path = doc.context[0] if doc and doc.context else None
        dialog = RevisionDialog(self,path,doc)
        dialog.exec()
        dialog.deleteLater()

    def open_existing(self):
        paths = self.selected()
        if len(paths)!=1 or self.batch:
            self.feedback("请选择一份 FS 再关联原 SQL")
            return
        path, _ = W.QFileDialog.getOpenFileName(self,"选择存量开发脚本","","SQL (*.sql *.hql)")
        if path:
            self.studio.open_existing(paths[0], path)

    def issue_location(self, row, column):
        if self.path:
            items = [self.issues.table.item(row,i).text() for i in range(1,4)]
            text = " · ".join([os.path.basename(self.path), (self.files[self.path].get("structure") or {}).get("sheet",""), *items])
            W.QApplication.clipboard().setText(text)
            self.feedback("已复制问题和位置  "+text)

    def open_summary(self):
        if self.files and not self.batch:
            for p in self.files:
                self.expire(p)
            fs_reports.batch_report(self)

    def resolve_pending(self):
        paths = self.selected()
        if len(paths)==1 and not self.batch and self.mode.currentData()!="audit":
            try:
                if fs_decisions.edit_pending(self, paths[0]):
                    self.invalidate(paths[0])
                    self.start("naming")
            except Exception as exc:
                W.QMessageBox.warning(self, "无法填写",str(exc))

    def invalidate(self, path):
        data = self.files[path]
        data.pop("model_cn_default",None)
        self.change(path, dict(status="stale", version=None, structure=None, hive=None,
                               naming=None, model=None, ai_note="", step=-1, error="FS 已变化，请重新体检。"))

    def expire(self, path):
        data = self.files[path]
        if data.get("version"):
            try:
                if data["version"] == fs_changes.digest(Path(path)):
                    return False
            except OSError:
                pass
            self.invalidate(path)
            return True
        return False

    def current_result(self):
        if self.batch or not self.path:
            return False
        if self.expire(self.path) or not self.files[self.path].get("version"):
            self.feedback("结果已失效，请重新加工该 FS。")
            return False
        return True

    def toggle_log(self):
        self.log.setMaximumHeight(70 if self.height() < 710 else 104)
        self.log.setVisible(not self.log.isVisible())
        self.log_btn.setText("运行日志  ∨" if self.log.isVisible() else "运行日志  ∧")

    def feedback(self, text):
        self.status.setText(text)
        self.status.setToolTip(text)
        self.log.appendPlainText(text)

    def check_library(self):
        missing = [n for n in fspaths.SEEDS if not os.path.isfile(os.path.join(self.home, n))]
        self.library.setText("●  词库缺文件" if missing else "●  演示词库" if fspaths.is_demo(self.home) else "●  词库已加载")
        theme.style(self.library, f"color:{RED if missing else GREEN};font-size:13px;")
        self.library.setToolTip("\n".join([self.home] + missing))

    def configure(self):
        dlg = W.QDialog(self)
        dlg.setWindowTitle("加工设置")
        dlg.setMinimumWidth(430)
        form = W.QFormLayout(dlg)
        form.setSpacing(15)
        mode = W.QComboBox()
        mode.setObjectName("appearanceMode")
        mode.addItems(["浅色", "深色"])
        mode.setCurrentIndex(int(theme.is_dark()))
        form.addRow("SQL 工作区主题" if self.pages.currentWidget() is self.studio else "界面主题",mode)
        threshold = W.QSpinBox()
        threshold.setRange(0, 999999)
        threshold.setValue(self.settings["threshold"])
        form.addRow("体检阈值", threshold)
        form.addRow(label("扣分越低越好。达到阈值或存在阻断项时不生成 SQL。", 12, MUTED))
        date = W.QLineEdit(self.settings["dt"])
        date.setPlaceholderText("YYYY-MM-DD，留空使用昨天")
        form.addRow("分区日期", date)
        quick = W.QCheckBox("快速模式（仅检查右表键重复）")
        quick.setChecked(self.settings["quick"])
        form.addRow(quick)
        form.addRow(label("关闭快速模式将检查完整 fanout / match_rate", 12, MUTED))
        write = W.QCheckBox("将问题写回「存在问题」工作表")
        write.setChecked(self.settings["write_sheet"])
        form.addRow(write)
        use_ai = W.QCheckBox("字段命名时调用 AI 给「★待确认」出候选（只出候选不自动采用）")
        use_ai.setChecked(self.ai_options["ai"].isChecked())
        form.addRow(use_ai)
        aicfg = fs_ai.load_config()
        api_key = W.QLineEdit(aicfg.get("api_key", ""))
        api_key.setEchoMode(W.QLineEdit.Password)
        api_key.setPlaceholderText("sk-...（存本机用户目录，不进 exe）")
        form.addRow("AI API Key", api_key)
        ai_model = W.QLineEdit(aicfg.get("model", fs_ai.DEFAULT_MODEL))
        form.addRow("AI 模型", ai_model)
        ai_base = W.QLineEdit(aicfg.get("base_url", fs_ai.DEFAULT_BASE))
        form.addRow("AI 接口地址", ai_base)
        test_row = box(None)
        test_msg = label("", 12, MUTED)
        def test_ai():
            ok, msg = fs_ai.ping({"api_key": api_key.text().strip(),
                                  "model": ai_model.text().strip() or fs_ai.DEFAULT_MODEL,
                                  "base_url": ai_base.text().strip() or fs_ai.DEFAULT_BASE})
            test_msg.setText(msg)
            theme.style(test_msg, "color:%s;font-size:12px;" % (GREEN if ok else RED))
        test_row.addWidget(button(" 测试连接", test_ai, "play"))
        test_row.addWidget(test_msg, 1)
        form.addRow(test_row)
        path = label(self.home, 13, MUTED)
        path.setWordWrap(True)
        path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow("当前词库", path)
        form.addRow(button(" 打开词库目录", lambda: os.startfile(self.home), "folder"))
        form.addRow(label("每份 FS 加工前会重新加载词库。界面主题自动保留。", 12, MUTED))
        row = box(None)
        row.addStretch()
        row.addWidget(button("取消", dlg.reject))
        save = button("确定", dlg.accept)
        save.setObjectName("primary")
        row.addWidget(save)
        form.addRow(row)
        while dlg.exec():
            dt = date.text().strip()
            try:
                if dt:
                    datetime.date.fromisoformat(dt)
            except ValueError:
                W.QMessageBox.warning(self, "日期无效", "请填写有效的分区日期，如 2026-12-01")
                continue
            dark = mode.currentIndex()==1
            if dark != theme.is_dark():
                self.set_appearance(dark)
            self.settings.update(threshold=threshold.value(), dt=dt,
                                 quick=quick.isChecked(), write_sheet=write.isChecked(),
                                 ai=use_ai.isChecked())
            try:
                self.ai_options["ai"].setChecked(use_ai.isChecked())
                fs_ai.save_config({**self.settings,"api_key": api_key.text().strip(),
                                   "model": ai_model.text().strip() or fs_ai.DEFAULT_MODEL,
                                   "base_url": ai_base.text().strip() or fs_ai.DEFAULT_BASE,
                                   "ai": use_ai.isChecked()})
            except Exception as exc:
                W.QMessageBox.warning(self, "AI 配置保存失败", str(exc))
            self.check_library()
            break

    def dragEnterEvent(self, event):
        if not self.batch and event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        if not self.batch:
            self.route_files([u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()])
            event.acceptProposedAction()

    def route_files(self,paths):
        scripts = [p for p in paths if p.lower().endswith(('.sql','.hql'))]
        if len(scripts)!=len(paths):
            self.add_paths([p for p in paths if p not in scripts])
        if scripts:
            self.studio.open_paths(scripts)
            self.pages.setCurrentWidget(self.studio)

    def edit_generated(self,page):
        if self.batch or not page.sql or not page.path or not self.current_result():
            return
        path = Path(page.path)
        self.studio.add(page.output_text(),path.stem+'-'+page.title+page.extension(),
                        context=(str(path),self.files[self.path]['version']),
                        dialect='hive' if page==self.hive_sql else 'starrocks')
        self.pages.setCurrentWidget(self.studio)

    def pick_files(self):
        paths, _ = W.QFileDialog.getOpenFileNames(self, "添加 FS", "", "Excel 文件 (*.xlsx)")
        if paths:
            self.add_paths(paths)

    def pick_folder(self):
        folder = W.QFileDialog.getExistingDirectory(self, "添加文件夹")
        if folder:
            self.add_paths([folder])

    def add_paths(self, paths):
        paths = WB.expand_paths(paths)
        if not paths:
            self.feedback("没有找到可处理的 .xlsx 文件")
            return
        self.search.clear()
        self.list.blockSignals(True)
        self.list.clearSelection()
        for path in paths:
            if path not in self.files:
                item = W.QListWidgetItem(self.list)
                item.setData(Qt.UserRole, path)
                item.setSizeHint(QSize(0, 44))
                line = W.QWidget()
                layout = box(line, margins=(8, 0, 9, 0), gap=8)
                img = label("")
                img.setPixmap(icon("file", GREEN).pixmap(20, 20))
                layout.addWidget(img)
                name = label(os.path.basename(path), 14, INK, True)
                name.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Fixed)
                layout.addWidget(name, 1)
                dot = label("●", 13, MUTED)
                layout.addWidget(dot)
                line.setAttribute(Qt.WA_TransparentForMouseEvents)
                self.list.setItemWidget(item, line)
                self.files[path] = dict(item=item, dot=dot, status="waiting")
                item.setToolTip(path + "\n等待处理")
            self.files[path]["item"].setSelected(True)
        self.list.setCurrentItem(self.files[paths[0]]["item"], QItemSelectionModel.NoUpdate)
        self.list.blockSignals(False)
        self.selection()
        self.feedback(f"已加入 {len(self.files)} 份 FS，按 Ctrl 或 Shift 多选，Ctrl+A 全选")

    def selected(self):
        return [item.data(Qt.UserRole) for item in self.list.selectedItems() if not item.isHidden()]

    def filter_files(self, text):
        self.list.blockSignals(True)
        first = None
        for path, data in self.files.items():
            item = data["item"]
            hide = text.casefold() not in os.path.basename(path).casefold()
            if hide:
                item.setSelected(False)
            elif first is None:
                first = item
            item.setHidden(hide)
        if first and not self.selected():
            self.list.setCurrentItem(first)
            first.setSelected(True)
        self.list.blockSignals(False)
        self.selection()

    def menu(self, pos):
        if self.batch:
            return
        menu = W.QMenu(self)
        menu.addAction("从列表移除", self.remove_selected)
        menu.addAction("全部清空", self.clear_all)
        menu.exec(self.list.viewport().mapToGlobal(pos))

    def remove_selected(self):
        if not self.batch:
            self.list.blockSignals(True)
            for path in self.selected():
                item = self.files.pop(path)["item"]
                self.list.takeItem(self.list.row(item))
            self.list.blockSignals(False)
            self.filter_files(self.search.text())

    def clear_all(self):
        if not self.batch:
            self.list.blockSignals(True)
            self.list.clear()
            self.files.clear()
            self.list.blockSignals(False)
            self.search.clear()
            self.selection()
            self.feedback("文件列表已清空")

    def selection(self):
        paths = self.selected()
        current = self.list.currentItem()
        path = current.data(Qt.UserRole) if current and current.isSelected() and not current.isHidden() else None
        self.path = path or (paths[0] if paths else None)
        self.count.setText(str(len(self.files)))
        self.update_progress()
        self.model_row.setVisible(bool(self.path) and self.mode.currentData()=="full")
        self.file_logo.setVisible(bool(self.path))
        self.title.setVisible(bool(self.path))
        for link in (self.links[0], self.links[1], self.resolve):
            link.setVisible(bool(self.path) and (link is self.links[0] or self.mode.currentData()!="audit"))
        if self.path and not self.batch:
            self.expire(self.path)
        self.summary.setEnabled(bool(self.files) and not self.batch)
        for item in (self.resolve, self.attach_old, *self.links):
            item.setEnabled(len(paths)==1 and not self.batch)
        self.compare_fs_btn.setEnabled(not self.batch)
        self.rule_btn.setEnabled(not self.batch)
        self.model_btn.setEnabled(bool(paths) and not self.batch)
        self.attach_old.setToolTip("选择单份 FS，再选择原有 SQL 文件")
        self.clear.setEnabled(bool(self.files) and not self.batch)
        self.single.setEnabled(bool(paths) and not self.batch)
        if not self.batch:
            self.run_btn.setEnabled(bool(paths))
            self.run_btn.setText({"full":"一键加工","modify":"补空并体检","audit":"只读审查"}[self.mode.currentData()] + (f" ({len(paths)})" if len(paths) > 1 else ""))
        self.stack.setCurrentIndex(1 if self.path else 0)
        self.prompt.setText("没有匹配项，请修改搜索词" if self.search.text() and not paths
                            else "选择左侧文件或拖入新的 FS" if self.files
                            else "将 FS 文件或文件夹拖到这里")
        self.handoff.setEnabled(bool(self.path) and not self.batch)
        self.title.setText(os.path.basename(self.path) if self.path else "FS 工作台")
        self.title.setToolTip(self.path or "")
        self.badge.setVisible(bool(self.path))
        self.display(reset=True)
        if self.path and not self.batch and self.tabs.currentIndex()<=1:
            self.tabs.setCurrentIndex(1 if self.files[self.path].get("naming") and
                                      self.files[self.path]["status"] not in ("blocked","error") else 0)
        if not self.batch and self.mode.currentData()=="full":
            self.load_model_cn()

    def default_model_cn(self, path):
        data = self.files.get(path)
        if data is None:
            return ""
        if "model_cn_default" not in data:
            try:
                data["model_cn_default"] = FMN.read_info(path)["cn"]
            except Exception:
                data["model_cn_default"] = ""
        return data["model_cn_default"]

    def load_model_cn(self):
        path = self.path
        if not path:
            self.model_cn_edit.setText("")
            return
        data = self.files.get(path, {})
        val = data.get("model_cn")
        if val is None:
            val = self.default_model_cn(path)
        self.model_cn_edit.blockSignals(True)
        self.model_cn_edit.setText(val)
        self.model_cn_edit.blockSignals(False)

    def on_model_cn_edited(self, text):
        if self.path and self.path in self.files:
            self.files[self.path]["model_cn"] = text

    def display(self, reset=False):
        data = self.files.get(self.path, {})
        st = data.get("structure") or {}
        naming = data.get("naming") or {}
        hive = data.get("hive") or {}
        status = data.get("status", "waiting")
        caption, color = STATUS[status]
        if status == "ok" and st:
            caption = "已生成 · 待验证" if hive.get("sql") or st.get("check_sql") else "体检通过"
        self.links[3].setEnabled(bool(st.get("sheet_msg","").startswith("已写入") and self.settings["write_sheet"] and not self.batch and len(self.selected())==1))
        self.links[3].setToolTip("仅本次已写回问题表时可用，双击体检结果可复制位置")
        self.badge.setText(caption)
        self.badge.setToolTip(data.get("error", ""))
        theme.style(self.badge, f"color:{color};background:#15{color[1:]};padding:4px 9px;border-radius:6px;")
        done = [(data.get("model") or {}).get("status")=="ok", bool(naming),
                st.get("passed"),
                bool(st.get("check_sql")), hive.get("status") == "sql"]
        for i, marker in enumerate(self.steps):
            symbol, bg, fg = str(i + 1), "#e8eef6", MUTED
            if done[i]:
                symbol, bg, fg = "✓", GREEN, "white"
            if i == 1 and (naming.get("todo") or naming.get("conflicts")):
                symbol, bg, fg = "!", ORANGE, "white"
            if data.get("step") == i and status in ("running", "blocked", "error"):
                symbol, bg, fg = ("…", BLUE, "white") if status == "running" else ("!", RED, "white")
            if (i == 4 and hive.get("status") == "draft") or (i == 3 and data.get("expansion") and not done[i]):
                symbol, bg, fg = "!", ORANGE, "white"
            marker.setText(symbol)
            if fg == "white":
                fg = "#10151e" if theme.is_dark() and bg!=BLUE else "#ffffff"
            theme.style(marker, f"background:{bg};color:{fg};font-weight:bold;border-radius:12px;")
        self.names.update_summary(naming, st)
        message = data.get("error") or ("体检通过，未发现问题" if st.get("passed") else
                                       "正在处理…" if status == "running" else
                                       "尚未体检，点击上方操作按钮开始处理")
        self.issues.update_rows([(row["level"], row["where"], row["what"], row["fix"])
                                 for row in st.get("issues", [])], message, reset)
        self.tabs.setTabText(0, "体检结果" + (f" · {len(st['issues'])} 项" if st.get("issues") else ""))
        self.names.load(naming, data.get("error"), reset, self.mode.currentData()=="audit")
        note_ai = data.get("ai_note","")
        self.handoff.setText("AI 助手")
        self.handoff.setToolTip(note_ai or "将当前 FS 和检查结果带到对话页")
        hint = "尚未生成，请在「单步执行」中运行对应步骤"
        if st and not st["passed"]:
            hint = "结构体检未通过，已阻止 SQL 生成。请先处理体检问题。"
        if data.get("error"):
            hint = data["error"]
        for page, text in ((self.check_sql, st.get("check_sql")), (self.hive_sql, hive.get("sql"))):
            sql = text if st.get("passed") and status != "error" else ""
            note = hint
            if sql:
                note = "仅保存在内存中，导出后才写入文件"
                if page == self.hive_sql and hive["status"] == "draft":
                    note = "草稿 · 未通过校验，禁止直接上线"
            elif page == self.check_sql and st.get("check_notes"):
                note = "\n".join(st["check_notes"])
            elif page == self.hive_sql and hive.get("msg"):
                note = hive["msg"]
            page.draft = page == self.hive_sql and hive.get("status") == "draft"
            page.show_result(self.path, sql or "", (note_ai + "  " +note).strip())
            page.edit_btn.setEnabled(bool(sql))

    def open_sheet(self, sheet):
        if not self.path or self.batch:
            return
        try:
            if sheet and self.expire(self.path):
                self.feedback("文件已变化，请重新加工")
                return
            if sheet and WB.find_busy_files([self.path]):
                W.QMessageBox.information(self, "文件被占用", "请先保存并关闭该 FS，再定位工作表。")
                return
            if sheet and not activate_sheet(self.path, sheet):
                W.QMessageBox.information(self, "无法定位工作表", f"请确认文件中已生成「{sheet}」工作表。")
                return
            if sheet and self.files[self.path].get("version"):
                self.files[self.path]["version"] = fs_changes.digest(Path(self.path))
            os.startfile(self.path)
        except OSError as exc:
            W.QMessageBox.warning(self, "打开失败", str(exc))

    def run_or_stop(self):
        if self.batch:
            self.batch.requestInterruption()
            self.run_btn.setEnabled(False)
            self.feedback("已请求停止，等待当前步骤完成")
        else:
            self.start(self.mode.currentData())

    def remember_rule(self):
        if self.assistant.busy():
            return
        if not fs_ai.have_key():
            W.QMessageBox.information(self, "先填 API Key", "请在右上角「设置」里填入 AI API Key。")
            return
        text, ok = W.QInputDialog.getText(
            self, "记一条命名规则",
            "用一句中文说明一条规则（例：售达以后都用 sold_to_no / 仓位是业务实体，要问编号还是名称 / 仓位表名用 bin）")
        text = (text or "").strip()
        if not ok or not text:
            return
        try:
            res = fs_ai.parse_rule(text)
        except Exception as exc:
            W.QMessageBox.warning(self, "AI 解析失败", str(exc))
            return
        self.assistant.confirm(res)

    def gen_model_name(self):
        if self.assistant.busy():
            return
        paths = self.selected()
        if self.assistant.busy() or not paths:
            return
        domain = self.domain_box.currentData() or ""
        suffix = self.suffix_box.currentData() or "_df"
        if not domain:
            W.QMessageBox.information(self, "先选主题域", "请在「主题域」下拉里选择一个主题域。")
            return
        busy = WB.find_busy_files(paths)
        if busy:
            self.feedback(f"已阻止整批加工，{len(busy)} 份文件被占用或无法访问")
            W.QMessageBox.warning(self, "文件被占用", "请先保存并关闭以下 FS，再执行整批加工。\n" +
                                  "\n".join(p for p, _ in busy))
            return
        previews, fails = [], []
        for p in paths:
            cn = self.files[p].get("model_cn")
            if cn is None:
                cn = self.default_model_cn(p)
            try:
                r = FMN.auto_name(p, domain, suffix, reload=True, cn_override=cn)
            except Exception as exc:
                r = dict(ok=False, error=str(exc))
            if r.get("ok"):
                previews.append((p, cn, r))
            else:
                fails.append((p, r.get("error", "生成失败")))
        if not previews:
            W.QMessageBox.warning(self, "无法生成正式表名",
                                  "\n".join("%s：%s" % (os.path.basename(p), e) for p, e in fails))
            return
        lines = []
        for p, cn, r in previews:
            lines.append("%s\n  中文：%s → %s\n  英文：%s → %s" % (
                os.path.basename(p), r.get("old_cn") or "(空)", cn,
                r.get("old") or "(空)", r["table"]))
        if fails:
            lines.append("")
            lines.append("以下文件跳过：")
            for p, e in fails:
                lines.append("%s：%s" % (os.path.basename(p), e))
        lines.append("")
        lines.append("确认写入「模型逻辑概述-英文表名」与「中文表名」？（中台表名里误填的旧正式表名会清空）")
        ans = W.QMessageBox.question(self, "确认生成正式表名", "\n".join(lines))
        if ans != W.QMessageBox.Yes:
            return
        ok = 0
        for p, cn, r in previews:
            try:
                res = WB.run_model_name(p, domain, suffix, log=self.feedback, cn_override=cn)
                if res.get("status") == "ok":
                    ok += 1
                    self.invalidate(p)
                    self.change(p, dict(status="ok",error="",model=res,version=fs_changes.digest(Path(p))))
                    self.files[p]["model_cn"] = cn
                    self.files[p]["step"] = 0
            except (SystemExit, Exception) as exc:
                self.feedback("%s：%s" % (os.path.basename(p), exc))
        self.feedback(f"模型英文命名：写入 {ok} 份" + (f"，跳过 {len(fails)} 份" if fails else ""))
        self.selection()

    def start(self, action, paths=None):
        paths = self.selected() if paths is None else paths
        if self.mode.currentData()=="audit" and action!="audit":
            self.feedback("当前为只读审查，请先切换模式")
            return
        if self.batch or not paths:
            return
        busy = WB.find_busy_files(paths)
        if busy:
            self.feedback(f"已阻止整批加工，{len(busy)} 份文件被占用或无法访问")
            W.QMessageBox.warning(self, "文件被占用", "请先保存并关闭以下 FS，再执行整批加工。\n" +
                                  "\n".join(p for p, _ in busy))
            return
        for p in paths:
            self.expire(p)
        self.tabs.setCurrentIndex({"naming": 1, "expansion": 2, "hive": 3}.get(action, 0))
        settings = self.settings.copy()
        settings["domain"] = self.domain_box.currentData() or ""
        settings["suffix"] = self.suffix_box.currentData() or "_df"
        settings["model_cn"] = {}
        for p in paths if action in ("model","full") and settings["domain"] else ():
            cn = self.files[p].get("model_cn")
            settings["model_cn"][p] = self.default_model_cn(p) if cn is None else cn
        if action=="audit":
            settings.update(write_sheet=False, ai=False, review=False, logic=False)
        self.batch = Batch(paths, action, settings)
        self.batch.log.connect(self.feedback)
        self.batch.changed.connect(self.change)
        self.batch.finished.connect(self.finish)
        self.run_btn.setText("停止")
        self.run_btn.setIcon(icon("info", "white"))
        for w in [self.add, self.folder, self.single, self.clear, self.config, self.search,
                  self.model_cn_edit, self.model_btn, self.domain_box, self.suffix_box, *self.links]:
            w.setEnabled(False)
        for item in (self.mode, self.summary, self.resolve, self.rule_btn, self.attach_old, self.compare_fs_btn, self.handoff):
            item.setEnabled(False)
        self.batch.start()

    def change(self, path, updates):
        data = self.files[path]
        data.update(updates)
        self.update_progress()
        caption, color = STATUS[data["status"]]
        theme.style(data["dot"], f"color:{color};font-size:13px;")
        data["item"].setToolTip(path + "\n" + caption + "\n" + data.get("error", ""))
        if path == self.path:
            self.display(reset=data["status"] == "running")
            if data["status"] in ("blocked", "error") and not data.get("hive"):
                self.tabs.setCurrentIndex(0)

    def finish(self):
        batch = self.batch
        self.batch = None
        for w in [self.add, self.folder, self.config, self.search,
                  self.model_cn_edit, self.model_btn, self.domain_box, self.suffix_box, *self.links]:
            w.setEnabled(True)
        self.mode.setEnabled(True)
        self.run_btn.setIcon(icon("play", "white"))
        self.selection()
        states = [self.files[path]["status"] for path in batch.paths[:batch.done]]
        caption = "已停止" if "stopped" in states or batch.done < len(batch.paths) else "处理结束"
        self.feedback(f"{caption}    共 {len(batch.paths)} 份    已处理 {batch.done} 份    "
                      f"需关注 {states.count('warn')} 份    未通过 {states.count('blocked')} 份    失败 {states.count('error')} 份")
        ignored_count = 0
        for path in batch.paths[:batch.done]:
            names = (self.files[path].get("structure") or {}).get("skipped", [])
            if names:
                ignored_count += len(names)
                self.feedback(f"{os.path.basename(path)}  暂不处理，已忽略 {len(names)} 个字段，未取值：{'、'.join(names)}")
        if ignored_count and batch.done > 1:
            self.feedback(f"本批共忽略 {ignored_count} 个暂不处理字段，明细见上方日志")
        if ("error" in states or ignored_count) and self.log.isHidden():
            self.toggle_log()
        batch.deleteLater()
        if batch.action=="audit" and len(batch.paths)>1:
            self.feedback(self.status.text()+"    查看左侧「审查汇总 / 导出」")

    def closeEvent(self, event):
        if self.studio.stop_tasks():
            event.ignore()
            self.feedback('正在停止 SQL 任务，请稍后关闭')
        elif self.assistant.job:
            self.assistant.job.cancelled = True
            self.assistant.job.requestInterruption()
            event.ignore()
            self.feedback("正在停止 AI 请求，完成后可关闭")
        elif self.batch:
            event.ignore()
            self.feedback("加工中，请先停止，待当前步骤结束后关闭窗口。")
        elif self.studio.workspace.close():
            event.accept()
        else:
            event.ignore()


if __name__ == "__main__":
    app = W.QApplication(sys.argv)
    window = ToolApp()
    if len(sys.argv) > 1:
        window.route_files(sys.argv[1:])
    window.show()
    sys.exit(app.exec())
