"""本地 SQL 工作区，所有编辑和 AI 提案先留在内存。"""
from difflib import unified_diff
from pathlib import Path
from html import escape
import csv
import re

import fs_theme as theme
from PySide6 import QtWidgets as W
from PySide6.QtCore import QSaveFile, QIODevice, Qt, QStringListModel, QRegularExpression
from PySide6.QtGui import QShortcut, QTextCursor, QColor

import fs_agent
import studio_sql
import studio_validation
from fs_assistant_ui import Task
from agent_panel import AgentPanel
from studio_resources import Resources
from studio_hover import SqlHover
from studio_workspace import Workspace
from fs_ui import SqlEditor, SqlColors, box, label, button, icon, BLUE, INK, MUTED


def read_file(path):
    data = path.read_bytes()
    for encoding in ('utf-8-sig','gb18030'):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            if encoding=='gb18030':
                raise ValueError('文件编码无法识别')
    if encoding=='utf-8-sig' and not data.startswith(b'\xef\xbb\xbf'):
        encoding = 'utf-8'
    return data,text.replace('\r\n','\n'),encoding,'\r\n' if '\r\n' in text else '\n'


class Document(SqlEditor):
    def __init__(self,title,text,metadata):
        super().__init__()
        self.title = title
        self.base = text
        self.path = None
        self.disk = None
        self.encoding,self.eol = 'utf-8','\n'
        self.ddl = ''
        self.dialect = 'hive'
        self.job = None
        self.check_report = None
        self.result_tab = 0
        self.validation_input = ''
        self.validation_note = ''
        self.report_scroll = 0
        self.history = []
        self.messages = []
        self.activity = {}
        self.log = ''
        self.prompt = ''
        self.proposal = None
        self.changes = []
        self.review_label = '待确认'
        self.context = metadata
        self.setReadOnly(False)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(' ')*4)
        self.colors = SqlColors(self.document())
        self.setPlaceholderText('输入表别名和点号补全字段，Ctrl + Space 补全词汇，Ctrl + Enter 静态检查。')
        self.setPlainText(text)
        self.auto = W.QCompleter(self)
        self.words = QStringListModel(self)
        self.auto.setModel(self.words)
        self.auto.setWidget(self)
        self.auto.setCaseSensitivity(Qt.CaseInsensitive)
        self.auto.activated[str].connect(self.insert_word)
        self.enable_folding()
        self.hover = SqlHover(self)

    def insert_word(self,word):
        c = self.textCursor()
        if self.field_popup:
            c.movePosition(QTextCursor.Left,QTextCursor.KeepAnchor,len(self.auto.completionPrefix()))
            c.insertText(word.split('    ',1)[0])
        else:
            c.select(QTextCursor.WordUnderCursor)
            c.insertText(word)
        self.setTextCursor(c)

    def complete(self,manual=False):
        c = self.textCursor()
        before = QTextCursor(c)
        before.movePosition(QTextCursor.Start,QTextCursor.KeepAnchor)
        text = before.selectedText().replace('\u2029','\n')
        match = re.search(r'\b[a-zA-Z_]\w*\.(\w*)$',text)
        words = []
        if match:
            try:
                words = studio_sql.complete_columns(self.toPlainText(),match.start(1),self.ddl,self.dialect)
            except (ValueError,studio_sql.sqlglot.errors.SqlglotError):
                # 尚未键入完整语句时不猜测表结构。
                pass
        self.field_popup = bool(words)
        if words:
            prefix = match[1]
        elif manual:
            c.select(QTextCursor.WordUnderCursor)
            prefix = c.selectedText()
            words = set(re.findall(r'[a-zA-Z_]\w*', self.ddl+' '+self.toPlainText()))
            words.update(['SELECT','INSERT OVERWRITE TABLE','FROM','LEFT JOIN','INNER JOIN','GROUP BY',
                          'WHERE','PARTITION BY','CASE WHEN','ROW_NUMBER() OVER ()','ORDER BY','UNION ALL','COALESCE'])
            words = sorted(words)
        else:
            self.auto.popup().hide()
            return
        self.words.setStringList(words)
        self.auto.setCompletionPrefix(prefix)
        rect = self.cursorRect()
        rect.setWidth(min(470,self.viewport().width()))
        self.auto.complete(rect)

    def keyPressEvent(self,event):
        if event.key()==Qt.Key_Slash and event.modifiers() & Qt.ControlModifier:
            self.toggle_comments()
            return
        if self.auto.popup().isVisible() and event.key() in (Qt.Key_Tab,Qt.Key_Return,Qt.Key_Enter,Qt.Key_Escape):
            event.ignore()
            return
        if event.key()==Qt.Key_Space and event.modifiers() & Qt.ControlModifier:
            self.complete(True)
            return
        popup = self.auto.popup().isVisible()
        super().keyPressEvent(event)
        if event.text()=='.':
            self.complete()
        elif popup:
            if re.match(r'\w',event.text()) or event.key()==Qt.Key_Backspace:
                self.complete(not self.field_popup)
            else:
                self.auto.popup().hide()

    def toggle_comments(self):
        cursor = self.textCursor()
        first = self.document().findBlock(cursor.selectionStart())
        end = cursor.selectionEnd()-int(cursor.hasSelection())
        last = self.document().findBlock(end)
        cursor.setPosition(first.position())
        cursor.setPosition(last.position()+last.length()-1,QTextCursor.KeepAnchor)
        lines = cursor.selectedText().split('\u2029')
        remove = all(x.lstrip().startswith('--') for x in lines if x.strip())
        start = cursor.selectionStart()
        rows = [re.sub(r'^(\s*)-- ?',r'\1',line) if remove else re.sub(r'^(\s*)(?=\S)',r'\1-- ',line)
                for line in lines]
        cursor.insertText('\n'.join(rows))
        cursor.setPosition(start,QTextCursor.KeepAnchor)
        self.setTextCursor(cursor)


class Studio(W.QWidget,AgentPanel):
    def __init__(self,host):
        super().__init__()
        self.host = host
        self.shown_doc = None
        self.workspace = Workspace(self)
        self.count = 0
        theme.style(self, """
            QFrame#tools, QFrame#findbar {background:#f6f9fe;border-bottom:1px solid #dce5f0;}
            QPushButton {padding:3px 7px;font-size:13px;}
            QPushButton[flat="true"] {padding:3px 6px;}
            QPushButton#primary {padding:5px 11px;font-size:13px;}
            QPushButton:checked {background:#deebff;color:#1654d1;}
            QComboBox {color:#1c54ac;background:#e9f1ff;border-radius:5px;padding:4px 7px;font-size:13px;}
            QFrame#editorShell, QTabBar, QTabBar::tab {background:#f6f9fe;}
            QTabBar QToolButton {padding:0;border:0;border-radius:0;}
            QTabBar::tab {padding:7px 9px;font-size:13px;margin-right:0;font-weight:500;}
            QTabBar::tab:selected {background:#edf5ff;color:#144fba;}
            QTabWidget::pane {border-radius:0;}
            QPlainTextEdit[light="true"] {background:white;color:#20344f;border:1px solid #dbe5f3;
               font:14px "Microsoft YaHei UI";border-radius:5px;padding:7px;}
        """)
        outer = box(self,True,gap=0)
        tools = W.QFrame()
        tools.setObjectName('tools')
        outer.addWidget(tools)
        top = box(tools,margins=(9,5,9,5),gap=3)
        self.project_toggle = button('项目',symbol='folder',flat=True)
        self.project_toggle.setCheckable(True)
        self.project_toggle.setChecked(True)
        top.addWidget(self.project_toggle)
        for title,fn,symbol in [('新建',lambda:self.add(),'add'),('打开',self.open_files,'open'),
                                ('保存',self.save,None),('格式化',self.format_sql,None),
                                ('对比原稿',lambda:self.show_result(3),None),('补充 DDL',self.load_ddl,'book')]:
            top.addWidget(button(title,fn,symbol,True))
        self.find_btn = button('查找',symbol='search',flat=True)
        self.find_btn.setCheckable(True)
        top.addWidget(self.find_btn)
        edits = button('更多  ',flat=True)
        menu = W.QMenu(edits)
        menu.addMenu(self.workspace.recent_menu(menu))
        folds = menu.addMenu('代码折叠')
        folds.addAction('折叠当前块    Ctrl+Shift+[',lambda:self.doc().folding.fold())
        folds.addAction('展开当前块    Ctrl+Shift+]',lambda:self.doc().folding.unfold())
        folds.addAction('全部折叠',lambda:self.doc().folding.fold_all())
        folds.addAction('全部展开',lambda:self.doc().folding.unfold_all())
        menu.addAction('匹配括号    Ctrl+Shift+\\',lambda:self.doc().folding.jump())
        menu.addSeparator()
        menu.addAction('另存为    Ctrl+Shift+S',lambda:self.save(True))
        menu.addAction('撤销    Ctrl+Z',lambda:self.doc().undo())
        menu.addAction('格式化选区或全文    Ctrl+Alt+L',self.format_sql)
        menu.addAction('切换行注释    Ctrl+/',lambda:self.doc().toggle_comments())
        menu.addAction('跳到行    Ctrl+G',self.go_to)
        menu.addAction('检查选中语句',self.inspect_selection)
        menu.addAction('粘贴验证结果',lambda:self.show_result(6))
        edits.setMenu(menu)
        top.addWidget(edits)
        top.addStretch()
        self.dialect = W.QComboBox()
        self.dialect.addItems(['Hive','StarRocks'])
        self.dialect.setToolTip('切换当前脚本的 SQL 方言')
        self.dialect.currentTextChanged.connect(self.switch_language)
        top.addWidget(self.dialect)
        check = button('静态检查',self.inspect,'play',color='white')
        check.setObjectName('primary')
        check.setToolTip('Ctrl + Enter  仅离线检查，不执行 SQL')
        top.addWidget(check)
        toggle = self.toggle = button('开发助手',symbol='star',flat=True)
        toggle.setCheckable(True)
        top.addWidget(toggle)

        findbar = W.QFrame()
        findbar.setObjectName('findbar')
        outer.addWidget(findbar)
        findbar.hide()
        self.find_btn.toggled.connect(findbar.setVisible)
        self.find_btn.toggled.connect(lambda on:self.find.setFocus() if on else self.doc().setFocus())
        QShortcut('Esc',findbar,context=Qt.WidgetWithChildrenShortcut,activated=lambda:self.find_btn.setChecked(False))
        bar = box(findbar,margins=(9,4,9,4),gap=4)
        self.find = W.QLineEdit()
        self.find.setPlaceholderText('查找   Ctrl + F')
        self.find.returnPressed.connect(self.find_next)
        bar.addWidget(self.find,1)
        self.regex = button('.*',flat=True)
        self.regex.setCheckable(True)
        theme.style(self.regex,'QPushButton:checked {background:#e9f1ff;color:#1654d1;border:1px solid #518afa;}')
        self.regex.setToolTip('正则查找 · 替换内容按原文插入')
        bar.addWidget(self.regex)
        bar.addWidget(button('下一个',self.find_next,flat=True))
        self.replace = W.QLineEdit()
        self.replace.setPlaceholderText('替换为')
        bar.addWidget(self.replace,1)
        bar.addWidget(button('替换',self.replace_once,flat=True))
        bar.addWidget(button('全部替换',self.replace_all,flat=True))
        bar.addWidget(button('×',lambda:self.find_btn.setChecked(False),flat=True))
        split = self.split = W.QSplitter()
        split.setChildrenCollapsible(False)
        split.setHandleWidth(3)
        outer.addWidget(split,1)
        self.resources = Resources(self)
        split.addWidget(self.resources)
        self.project_toggle.toggled.connect(self.resources.setVisible)
        main = W.QFrame()
        main.setObjectName('editorShell')
        split.addWidget(main)
        left = box(main,True,gap=0)
        stack = self.stack = W.QSplitter(Qt.Vertical)
        stack.setChildrenCollapsible(False)
        stack.setHandleWidth(4)
        left.addWidget(stack,1)
        self.tabs = W.QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.ElideNone)
        self.tabs.setMinimumHeight(110)
        stack.addWidget(self.tabs)
        self.results = W.QTabWidget()
        self.results.setMinimumHeight(145)
        self.results.setUsesScrollButtons(True)
        stack.addWidget(self.results)
        foot = box(None,margins=(6,1,9,1),gap=5)
        left.addLayout(foot)
        self.results_toggle = button('结果面板',flat=True,symbol='panel')
        self.results_toggle.setCheckable(True)
        self.results_toggle.setToolTip('展开或收起检查、表结构、变更和验证结果')
        self.results_toggle.toggled.connect(self.results.setVisible)
        self.results.hide()
        foot.addWidget(self.results_toggle)
        self.revision_btn = button('存量改造',lambda:host.open_revision(),'grid',True)
        self.revision_btn.setToolTip('用当前 FS 核对中台 SQL，逐项确认字段变化')
        foot.addWidget(self.revision_btn)
        foot.addWidget(button('粘贴验证结果',lambda:self.show_result(6),flat=True))
        self.summary = label('离线静态检查',12,MUTED)
        self.summary.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Preferred)
        foot.addWidget(self.summary,1)
        self.position = label('',12,MUTED)
        foot.addWidget(self.position)
        self.report = W.QTextBrowser()
        self.report.setOpenLinks(False)
        theme.style(self.report, 'background:white;color:#31435c;border:1px solid #d9e4f5;border-radius:7px;padding:7px;')
        self.report.anchorClicked.connect(self.review_action)
        self.results.addTab(self.report,'检查结果')
        self.columns = W.QTableWidget(0,5)
        self.columns.setHorizontalHeaderLabels(['语句.分支','位置','输出列','目标列','字段血缘 · 输出 ← 来源'])
        self.columns.cellClicked.connect(lambda i,_:self.locate(self.field_lines[i]))
        for i,width in enumerate((80,50,155,155)):
            self.columns.setColumnWidth(i,width)
        self.columns.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.columns.verticalHeader().hide()
        self.columns.horizontalHeader().setStretchLastSection(True)
        self.results.addTab(self.columns,'字段对照')
        self.ddl = SqlEditor()
        self.ddl.setReadOnly(False)
        self.ddl.setPlaceholderText('静态检查和开发助手会自动检索知识库。仅在缺失或需要覆盖时粘贴 CREATE TABLE，多条用分号隔开。')
        self.ddl_colors = SqlColors(self.ddl.document())
        # 更新高亮也会触发 textChanged。只有实际修改文本时才使检查结果失效。
        self.ddl.document().contentsChange.connect(self.ddl_changed)
        self.results.addTab(self.ddl,'表结构 DDL')
        diff_page = W.QWidget()
        diff = box(diff_page,True,gap=3)
        buttons = box(None)
        diff.addLayout(buttons)
        self.diff_hint = label('对比本次打开的原稿',12,MUTED)
        self.diff_hint.setWordWrap(True)
        buttons.addWidget(self.diff_hint,1)
        self.reset_base = button('以当前内容为基准',self.set_base)
        self.reset_base.setToolTip('仅重设本标签页的比较基准，保存文件不会重设。')
        buttons.addWidget(self.reset_base)
        self.accept = button('应用到编辑器',self.apply)
        self.reject = button('丢弃建议',self.reject_edit)
        buttons.addWidget(self.accept)
        buttons.addWidget(self.reject)
        self.diff = W.QTextEdit()
        self.diff.setReadOnly(True)
        theme.style(self.diff, 'background:white;color:#20344f;border:0;font:14px Consolas,"Microsoft YaHei UI";')
        diff.addWidget(self.diff)
        self.results.addTab(diff_page,'变更对比')
        self.catalog = self.plain()
        self.catalog.setPlaceholderText('按 Ctrl + Enter 自动查找脚本涉及的表结构。')
        self.results.addTab(self.catalog,'知识库表结构')
        checks = self.probe_page = W.QWidget()
        checks_box = box(checks,True,gap=3)
        toolbar = box(None)
        checks_box.addLayout(toolbar)
        note = label('StarRocks · 核对库名和日期参数后再执行',12,MUTED)
        note.setWordWrap(True)
        toolbar.addWidget(note,1)
        toolbar.addWidget(button('复制全部',lambda:W.QApplication.clipboard().setText(self.probes.toPlainText())))
        toolbar.addWidget(button('粘贴结果',lambda:self.results.setCurrentWidget(self.validation)))
        self.probes = self.plain()
        self.probes.setPlaceholderText('检查后显示可独立验证的右表重复键查询。')
        checks_box.addWidget(self.probes)
        self.results.addTab(checks,'验证 SQL')
        self.validation = W.QWidget()
        validation = box(self.validation,True,gap=4)
        actions = box(None,gap=6)
        validation.addLayout(actions)
        hint = label('从中台复制含表头的结果 · 每次一张表 · 仅本地分析',12,MUTED)
        hint.setWordWrap(True)
        actions.addWidget(hint,1)
        actions.addWidget(button('分析结果',self.analyze_validation))
        actions.addWidget(button('清空',lambda:self.validation_input.clear()))
        panes = W.QSplitter()
        self.validation_input = self.plain(False)
        self.validation_input.setPlaceholderText('在此粘贴制表符或 CSV 数据，支持膨胀检查、右表重复键结果。\n新旧对比请将相应列命名为\nold_rows、new_rows\nold_amount、new_amount\nold_keys、new_keys')
        self.validation_input.textChanged.connect(self.validation_changed)
        self.validation_note = self.plain()
        self.validation_note.setPlaceholderText('显示关联倍数、匹配率、重复键、行数与金额差异。')
        panes.addWidget(self.validation_input)
        panes.addWidget(self.validation_note)
        validation.addWidget(panes,1)
        self.results.addTab(self.validation,'验证结果')
        self.results.currentChanged.connect(self.changed_result)
        stack.setSizes([540,200])
        stack.setStretchFactor(0,1)
        panel = W.QFrame()
        panel.setMinimumWidth(316)
        self.style_panel(panel)
        split.addWidget(panel)
        split.setSizes([234,760,346])
        split.setStretchFactor(1,1)
        panel.hide()
        toggle.toggled.connect(panel.setVisible)
        right = box(panel,True,(16,13,14,14),9)
        head = box(None,gap=7)
        right.addLayout(head)
        mark = label('')
        mark.setPixmap(icon('star','#518afa').pixmap(20,20))
        head.addWidget(mark)
        head.addWidget(label('开发助手',16,'#202124',True))
        head.addStretch()
        self.records = button('任务记录',flat=True)
        self.records.setCheckable(True)
        head.addWidget(self.records)
        head.addWidget(button('×',lambda:self.toggle.setChecked(False),flat=True))
        self.context_label = label('',12,'#717783')
        self.context_label.setWordWrap(True)
        right.addWidget(self.context_label)
        self.views = W.QStackedWidget()
        right.addWidget(self.views,1)
        self.chat = W.QScrollArea()
        self.chat.setWidgetResizable(True)
        self.chat.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        theme.style(self.chat, 'QScrollArea {border:none;background:white;}')
        self.views.addWidget(self.chat)
        self.events = self.plain()
        self.events.setPlaceholderText('这里会保留当前文件的任务进度、检索来源与复核结果。')
        self.views.addWidget(self.events)
        self.records.toggled.connect(self.toggle_records)
        self.proposal_btn = button('查看待确认的修改  →',lambda:self.show_result(3))
        theme.style(self.proposal_btn, 'QPushButton {background:#ebf3ff;color:#1850ab;padding:7px;}')
        right.addWidget(self.proposal_btn)
        quick = box(None,gap=6)
        right.addLayout(quick)
        for title,prompt in [('解释','概括这段 SQL 的业务用途、数据粒度和关键风险。'),('排查','对照规范排查关联膨胀、字段遗漏和分区问题。'),('修复','修复静态检查发现的问题，保持业务口径，先展示变更。')]:
            btn = button(title,lambda _,p=prompt:self.suggest(p))
            btn.setToolTip('可先选中代码限定关注行。点击只填问题，发送时仍会附当前完整脚本。')
            btn.setObjectName('quick')
            quick.addWidget(btn)
        quick.addStretch()
        self.composer(right,host.assistant.preferences,host.assistant.thinking.currentText(),self.run,self.remember_prompt)
        self.tabs.currentChanged.connect(self.switch)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        for key,fn in [('Ctrl+N',lambda:self.add()),('Ctrl+O',self.open_files),('Ctrl+S',self.save),
                       ('Ctrl+F',self.focus_find),('Ctrl+Shift+S',lambda:self.save(True)),('Ctrl+Return',self.inspect),('F3',self.find_next),
                       ('Ctrl+H',lambda:self.focus_find(True)),('Ctrl+Alt+L',self.format_sql),('Ctrl+G',self.go_to)]:
            QShortcut(key,self,context=Qt.WidgetWithChildrenShortcut,activated=fn)
        self.add()

    def focus_find(self,replace=False):
        self.find_btn.setChecked(True)
        field = self.replace if replace else self.find
        field.setFocus()
        field.selectAll()

    def show_result(self,index):
        self.results_toggle.setChecked(True)
        self.results.setCurrentIndex(index)

    def suggest(self,prompt):
        d = self.doc()
        cursor = d.textCursor()
        if cursor.hasSelection():
            first = d.document().findBlock(cursor.selectionStart()).blockNumber()+1
            last = d.document().findBlock(cursor.selectionEnd()-1).blockNumber()+1
            prompt = f'仅针对第 {first} 至 {last} 行，保留其他行原文。'+prompt
        self.input.setPlainText(prompt)
        self.input.setFocus()
        self.input.moveCursor(QTextCursor.End)

    def toggle_records(self,on):
        self.records.setText('返回对话' if on else '任务记录')
        self.views.setCurrentIndex(int(on))

    def show_chat(self):
        d = self.doc()
        self.proposal_btn.setVisible(d.proposal is not None)
        self.proposal_btn.setText(d.review_label+'    查看差异  →')
        self.draw_thread(d.messages,d.activity,d.job,'我会结合当前脚本、表结构和开发规范回答')

    def plain(self,readonly=True):
        view = W.QPlainTextEdit()
        view.setProperty('light',True)
        view.setReadOnly(readonly)
        return view

    @property
    def job(self):
        d = self.doc()
        return d.job if d is not None else None

    def stop_tasks(self):
        jobs = [self.tabs.widget(i).job for i in range(self.tabs.count())]
        for task in jobs:
            if task:
                task.cancelled = True
                task.requestInterruption()
        return any(jobs)

    def doc(self):
        return self.tabs.currentWidget()

    def add(self,text='',title='',path=None,context=None,dialect='hive'):
        self.count += 1
        d = Document(title or '未命名 %d.sql'%self.count,text,context)
        d.dialect = dialect
        d.path = path
        d.cursorPositionChanged.connect(self.cursor)
        d.document().contentsChange.connect(lambda *_:self.modified(d))
        d.modificationChanged.connect(lambda changed:self.tabs.setTabText(
            self.tabs.indexOf(d),('●  ' if changed else '')+d.title))
        ix = self.tabs.addTab(d,d.title)
        self.tabs.setTabToolTip(ix,str(path or d.title))
        self.tabs.setCurrentIndex(ix)
        if text and not path:
            d.document().setModified(True)
            self.modified(d)
        d.setFocus()
        return d

    def cursor(self):
        if self.doc():
            c = self.doc().textCursor()
            self.position.setText(f'{c.blockNumber()+1} 行  {c.positionInBlock()+1} 列')

    def modified(self,d):
        if self.doc()==d:
            self.invalidate()
        else:
            d.check_report = None

    def invalidate(self):
        if self.doc().check_report:
            self.resources.schedule()
        self.doc().check_report = None
        if hasattr(self.host,'mapping'):
            self.host.mapping.refresh()
        if self.doc().validation_note:
            self.doc().validation_note = '脚本或结构已变化，请重新执行验证并粘贴最新数据。'
            self.validation_note.setPlainText(self.doc().validation_note)
        self.clear_report('内容已变化，请重新检查。Ctrl + Enter 运行本地检查，不执行 SQL。')
        if self.results.currentIndex()==3:
            self.show_diff()

    def clear_report(self,message):
        self.summary.setText('离线静态检查  ·  Ctrl + Enter')
        self.findings = []
        self.field_lines = []
        self.catalog.clear()
        self.probes.clear()
        self.columns.setRowCount(0)
        self.report_html = ''
        self.report.setPlainText(message)

    def switch(self,index):
        if index<0:
            self.shown_doc = None
            return
        if self.shown_doc is not None:
            self.shown_doc.report_scroll = self.report.verticalScrollBar().value()
        d = self.shown_doc = self.doc()
        self.validation_input.blockSignals(True)
        self.validation_input.setPlainText(d.validation_input)
        self.validation_input.blockSignals(False)
        self.validation_note.setPlainText(d.validation_note)
        self.ddl.blockSignals(True)
        self.ddl.setPlainText(d.ddl)
        self.ddl.blockSignals(False)
        self.dialect.setCurrentText(d.dialect.capitalize() if d.dialect=='hive' else 'StarRocks')
        self.go.setText('发送' if not d.job else '停止中…' if d.job.cancelled else '停止')
        self.records.setChecked(False)
        self.events.setPlainText(d.log)
        self.show_chat()
        self.context_label.setText('关联 FS · '+Path(d.context[0]).name if d.context else '当前脚本  ·  '+d.title)
        self.input.setPlainText(d.prompt)
        self.results.setCurrentIndex(d.result_tab)
        if d.check_report is None:
            self.clear_report('Ctrl + Enter 静态检查    ·    Ctrl + Space 词汇补全    ·    Ctrl + S 保存')
        else:
            self.display_report(d.check_report)
            self.report.verticalScrollBar().setValue(d.report_scroll)
        self.cursor()
        self.show_diff()
        self.resources.refresh()
        if d.proposal:
            self.show_result(3)

    def validation_changed(self):
        d = self.doc()
        d.validation_input = self.validation_input.toPlainText()
        d.validation_note = ''
        self.validation_note.clear()

    def analyze_validation(self):
        d = self.doc()
        try:
            d.validation_note = studio_validation.analyze(d.validation_input)
        except (csv.Error,ValueError) as exc:
            d.validation_note = '待核对 · '+str(exc)
        self.validation_note.setPlainText(d.validation_note)

    def remember_prompt(self):
        if self.doc():
            self.doc().prompt = self.input.toPlainText()

    def switch_language(self,name):
        if self.doc() and self.doc().dialect!=name.lower():
            self.doc().dialect = name.lower()
            self.resources.schedule()
            self.invalidate()

    def ddl_changed(self):
        if self.doc() and not self.ddl.signalsBlocked():
            self.doc().ddl = self.ddl.toPlainText()
            self.resources.schedule()
            self.invalidate()

    def open_files(self):
        paths,_ = W.QFileDialog.getOpenFileNames(self,'打开 SQL','','SQL (*.sql *.hql)')
        self.open_paths(paths)

    def open_existing(self,fs_path,sql_path,ddl_path=None):
        """按当前 FS 内容复核后再关联，重复打开保留编辑器中的改动。"""
        import fs_changes
        fs,sql = Path(fs_path).resolve(),Path(sql_path).resolve()
        try:
            version = fs_changes.digest(fs)
            self.verify_fs(str(fs),version)
            ddl = read_file(Path(ddl_path))[1] if ddl_path else ''
            d = next((self.tabs.widget(i) for i in range(self.tabs.count())
                      if self.tabs.widget(i).path==sql),None)
            if d:
                if d.job or d.proposal:
                    raise ValueError('请先完成该脚本的任务并处理待确认建议')
                if d.context and Path(d.context[0]).resolve()!=fs:
                    raise ValueError('该脚本已关联其他 FS，请先另存或关闭')
                if ddl and d.ddl.strip() and d.ddl!=ddl:
                    raise ValueError('编辑器内已有不同 DDL，请在「表结构 DDL」页核对')
                if sql.read_bytes()!=d.disk:
                    raise ValueError('磁盘脚本已变化，请先保留现有修改再重新打开')
            else:
                data,text,enc,eol = read_file(sql)
                d = self.add(text,sql.name,sql)
                d.disk,d.encoding,d.eol = data,enc,eol
        except (Exception,SystemExit) as exc:
            self.host.feedback('关联失败 · '+str(exc))
            return None
        d.context = (str(fs),version)
        self.tabs.setCurrentWidget(d)
        self.workspace.remember(sql)
        self.context_label.setText('关联 FS · '+fs.name)
        if ddl:
            self.ddl.setPlainText(ddl)
        self.host.pages.setCurrentWidget(self)
        self.inspect()
        return d

    def open_paths(self,paths):
        for name in paths:
            p = Path(name).resolve()
            for i in range(self.tabs.count()):
                if self.tabs.widget(i).path==p:
                    self.tabs.setCurrentIndex(i)
                    self.workspace.remember(p)
                    break
            else:
                try:
                    data,text,enc,eol = read_file(p)
                    d = self.add(text,p.name,p)
                    d.disk,d.encoding,d.eol = data,enc,eol
                    self.workspace.remember(p)
                except Exception as exc:
                    W.QMessageBox.warning(self,'打开失败',str(exc))

    def load_ddl(self):
        paths,_ = W.QFileDialog.getOpenFileNames(self,'载入表结构','','DDL (*.sql *.ddl *.txt)')
        if paths:
            try:
                ddl = '\n;\n'.join(read_file(Path(x))[1] for x in paths)
                self.ddl.appendPlainText(ddl)
                self.show_result(2)
            except Exception as exc:
                W.QMessageBox.warning(self,'读取失败',str(exc))

    def save(self,as_new=False):
        d = self.doc()
        path = d.path
        if as_new or not path:
            name,_ = W.QFileDialog.getSaveFileName(self,'保存脚本',str(path or d.title),'SQL (*.sql *.hql)')
            if not name:
                return False
            path = Path(name).resolve()
        try:
            if path.suffix.lower() not in ('.sql','.hql'):
                raise ValueError('只能保存 SQL 或 HQL 文件')
            if any(self.tabs.widget(i)!=d and self.tabs.widget(i).path==path for i in range(self.tabs.count())):
                raise ValueError('该文件已在其他标签页打开')
            if path==d.path and (not path.exists() or path.read_bytes()!=d.disk):
                raise ValueError('文件被外部修改，请另存为或重新打开')
            text = d.toPlainText()
            data = text.replace('\n',d.eol).encode(d.encoding)
            out = QSaveFile(str(path))
            if not out.open(QIODevice.WriteOnly) or out.write(data)!=len(data) or not out.commit():
                raise OSError(out.errorString())
            d.disk,d.path,d.title = data,path,path.name
            d.document().setModified(False)
            self.tabs.setTabToolTip(self.tabs.currentIndex(),str(path))
            self.tabs.setTabText(self.tabs.currentIndex(),d.title)
            if not d.context:
                self.context_label.setText('当前脚本  ·  '+d.title)
            self.resources.refresh()
            self.workspace.remember(path)
            self.host.feedback('已保存 '+str(path))
            return True
        except Exception as exc:
            W.QMessageBox.warning(self,'保存失败',str(exc))
            return False

    def can_close(self,d,keep=None):
        if d.document().isModified() or d.proposal:
            self.tabs.setCurrentWidget(d)
            self.host.pages.setCurrentWidget(self)
            if keep is not None:
                box = W.QMessageBox(self)
                box.setWindowTitle('关闭工作区')
                box.setText(f'{d.title} 有未保存内容。如何处理？')
                box.setInformativeText('保存仅写入 SQL 正文。保留草稿会将编辑器正文与临时 DDL 存在本机，下次启动恢复。未应用的 AI 建议会丢弃。')
                box.setStandardButtons(W.QMessageBox.Save|W.QMessageBox.Discard|W.QMessageBox.Cancel)
                box.setDefaultButton(W.QMessageBox.Cancel)
                box.button(W.QMessageBox.Save).setText('保存')
                box.button(W.QMessageBox.Cancel).setText('取消')
                box.button(W.QMessageBox.Discard).setText('放弃')
                draft = box.addButton('保留本地草稿', W.QMessageBox.ActionRole)
                box.exec()
                if box.clickedButton() is draft:
                    keep.add(d)
                    return True
                answer = box.standardButton(box.clickedButton())
                return answer==W.QMessageBox.Discard or answer==W.QMessageBox.Save and self.save()
            result = W.QMessageBox.question(self,'关闭脚本',d.title+' 有未保存内容。保存仅包含编辑器正文，不含未应用的建议及临时 DDL。',
                                            W.QMessageBox.Save|W.QMessageBox.Discard|W.QMessageBox.Cancel,W.QMessageBox.Cancel)
            return result==W.QMessageBox.Discard or result==W.QMessageBox.Save and self.save()
        return True

    def close_tab(self,i):
        d = self.tabs.widget(i)
        if d.job:
            self.host.feedback('请先停止该文件的任务')
            return
        if self.can_close(d):
            self.tabs.removeTab(i)
            d.deleteLater()
            if not self.tabs.count():
                self.add()
            else:
                self.resources.refresh()

    def go_to(self):
        d = self.doc()
        n,ok = W.QInputDialog.getInt(self,'跳到行','行号',d.textCursor().blockNumber()+1,1,d.blockCount())
        if ok:
            self.locate(n)

    def format_sql(self):
        d = self.doc()
        cursor = d.textCursor()
        if not cursor.hasSelection():
            cursor.select(QTextCursor.Document)
        old = cursor.selectedText().replace('\u2029','\n')
        try:
            new = studio_sql.format_sql(old,d.dialect)
        except (ValueError,studio_sql.sqlglot.errors.SqlglotError) as exc:
            self.host.feedback('无法格式化 · '+str(exc)[:200])
            return
        if old!=new:
            cursor.insertText(new)
            self.host.feedback('仅调整了 SQL 空白，可按 Ctrl+Z 撤销')

    def inspect_selection(self):
        d = self.doc()
        cursor = d.textCursor()
        if not cursor.hasSelection():
            self.host.feedback('请先选择需要检查的完整语句')
            return
        try:
            report = studio_sql.check(cursor.selectedText().replace('\u2029','\n'),d.ddl,d.dialect)
        except Exception as exc:
            self.host.feedback('选区检查未完成 · '+str(exc))
            return
        dlg = W.QDialog(self)
        dlg.setWindowTitle('选区静态检查 · 行号从选区首行开始')
        dlg.resize(730,390)
        view = self.plain()
        view.setPlainText(report.summary())
        box(dlg,True).addWidget(view)
        dlg.exec()

    def search_query(self):
        q = self.find.text()
        if not q:
            self.focus_find()
            return None
        if self.regex.isChecked():
            q = QRegularExpression(q)
            if not q.isValid() or q.match('').hasMatch():
                self.host.feedback('请使用有效且不会匹配空串的正则表达式')
                return None
        return q

    def find_next(self):
        q = self.search_query()
        if q is not None and not self.doc().find(q):
            self.doc().moveCursor(QTextCursor.Start)
            if not self.doc().find(q):
                self.host.feedback('未找到 '+self.find.text())

    def replace_once(self):
        cursor = self.doc().textCursor()
        q = self.search_query()
        if q is None:
            return
        if cursor.hasSelection():
            match = self.doc().document().find(q,cursor.selectionStart())
            if (match.selectionStart(),match.selectionEnd())==(cursor.selectionStart(),cursor.selectionEnd()):
                cursor.insertText(self.replace.text())
                self.doc().setTextCursor(cursor)
        self.find_next()

    def replace_all(self):
        q = self.search_query()
        if q is None:
            return
        doc = self.doc().document()
        cursor = QTextCursor(doc)
        replacement = self.replace.text()
        matches = []
        while True:
            cursor = doc.find(q,cursor)
            if not cursor.hasSelection():
                break
            matches.append((cursor.selectionStart(),cursor.selectionEnd()))
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        for start,end in reversed(matches):
            cursor.setPosition(start)
            cursor.setPosition(end,QTextCursor.KeepAnchor)
            cursor.insertText(replacement)
        cursor.endEditBlock()
        self.host.feedback(f'替换了 {len(matches)} 处，可按 Ctrl+Z 撤销')

    def inspect(self):
        d = self.doc()
        try:
            old = studio_sql.check(d.base,d.ddl,d.dialect) if d.base!=d.toPlainText() else None
            d.check_report = studio_sql.check(d.toPlainText(),d.ddl,d.dialect,old)
            self.display_report(d.check_report)
        except Exception as exc:
            d.check_report = None
            self.clear_report('检查未完成：'+str(exc))
        self.resources.refresh()
        self.show_result(0)

    def locate(self,n):
        if n>0:
            d = self.doc()
            block = d.document().findBlockByNumber(n-1)
            if block.isValid():
                cursor = QTextCursor(block)
                cursor.select(QTextCursor.BlockUnderCursor)
                d.setTextCursor(cursor)
                d.centerCursor()
                d.setFocus()

    def review_action(self,url):
        action,index = url.toString().split(':')
        n,text = self.findings[int(index)]
        if action=='probe':
            self.results.setCurrentWidget(self.probe_page)
            self.probes.moveCursor(QTextCursor.Start)
            self.probes.find('-- '+text.split(' · ')[-1]+' ·')
        elif action=='fix':
            self.toggle.setChecked(True)
            self.input.setPlainText(f'只处理第 {n} 行的问题：{text}。保持其他逻辑，口径不明先问我。')
            self.input.setFocus()
        else:
            self.locate(n)

    def refresh_report_colors(self):
        if self.doc() and self.results.currentIndex()==3:
            self.show_diff()
        if getattr(self,'report_html',''):
            scroll = self.report.verticalScrollBar()
            pos = scroll.value()
            self.report.setHtml(re.sub(r'(?<=style="color:)#[0-9a-f]{6}',lambda m:theme.color(m[0]),self.report_html))
            scroll.setValue(pos)

    def display_report(self,r):
        self.findings = []
        self.summary.setText(f'离线检查  ·  {len(r.errors)} 项错误    {len(r.notes)} 项提示')
        self.field_lines = r.lines
        self.probes.setPlainText('\n\n'.join(r.probes))
        rows = [f'<b>{len(r.errors)} 项错误　{len(r.notes)} 项提示</b>　结构匹配 {len(r.structures)} 张 · 待核实 {len(r.missing)} 张']
        for i,msg in enumerate(r.errors+r.notes):
            match = re.match(r'L(\d+)  (.*)',msg,re.S)
            n,text = (int(match[1]),match[2]) if match else (0,msg)
            self.findings.append((n,text))
            badge = '<b style="color:#ba3547">错误</b>' if i<len(r.errors) else '<b style="color:#a35b0b">提示</b>'
            value = escape(text)
            if n:
                value = f'<a style="color:#225bb7;text-decoration:none" href="line:{i}"><b>L{n}</b></a>　<a style="color:#243754;text-decoration:none" href="line:{i}">{value}</a>'
                if ' · 验证 #' in text:
                    value += f'　<a href="probe:{i}">查看查询</a>'
                else:
                    value += f'　<a href="fix:{i}">请 AI 处理</a>'
            rows.append(badge+'　'+value)
        rows.extend(escape(x) for x in r.summary().splitlines() if x.startswith(('待补充','结构','静态检查')))
        self.report_html = ''.join('<p style="margin:5px 0">'+v+'</p>' for v in rows)
        self.refresh_report_colors()
        detail = [name+' · '+why for name,why in r.missing.items()]
        for name,meta in r.structures.items():
            detail.append(name+'  ·  '+meta['来源']+'\n分区字段  '+(', '.join(meta['分区']) or '未登记')+'\n'+'\n'.join(meta['字段详情']))
        self.catalog.setPlainText('\n\n'.join(detail) or '未自动加载其他结构。当前 DDL 和脚本内建表定义优先。')
        self.columns.setRowCount(len(r.columns))
        for i,row in enumerate(r.columns):
            for j,value in enumerate(row):
                item = W.QTableWidgetItem(value)
                item.setToolTip(value)
                if j in (2,3) and row[3]!='—' and row[2]!=row[3]:
                    item.setBackground(QColor(235,156,43,70))
                self.columns.setItem(i,j,item)

    def changed_result(self,i):
        if self.doc():
            self.doc().result_tab = i
        if i==3 and self.doc():
            if self.doc().proposal:
                self.stack.setSizes([340,340])
            self.show_diff()

    def set_base(self):
        d = self.doc()
        if d.proposal or d.base==d.toPlainText():
            return
        if W.QMessageBox.question(self,'重设比较基准','本标签页将改用当前内容对比，原基准会被替换。继续吗？')==W.QMessageBox.Yes:
            d.base = d.toPlainText()
            self.invalidate()
            self.host.feedback('已重设比较基准，保存不会改变它。')

    def show_diff(self):
        d = self.doc()
        if not d:
            return
        text = d.toPlainText()
        old,new = d.base,text
        pending = d.proposal is not None
        stale = False
        if pending:
            old,new,ddl,lang = d.proposal
            stale = (old,ddl,lang)!=(text,d.ddl,d.dialect)
        self.accept.setVisible(pending)
        self.accept.setEnabled(not stale)
        self.reject.setVisible(pending)
        self.reset_base.setVisible(not pending)
        self.reset_base.setEnabled(text!=d.base)
        self.diff_hint.setText('编辑器已变化，建议失效' if stale else 'AI 建议 · 尚未应用' if pending else '对比本页原稿 · 保存不重置')
        self.diff.clear()
        if pending and d.changes:
            self.diff.setTextColor(QColor(theme.color('#a35b0b')))
            self.diff.insertPlainText(f'请确认以下 {len(d.changes)} 项变化符合要求\n'+'\n'.join(d.changes)+'\n\n')
        for line in unified_diff(old.splitlines(),new.splitlines(),fromfile='原稿',tofile='建议' if pending else '编辑器',lineterm=''):
            self.diff.setTextColor(QColor(theme.color({'+':'#08774c','-':'#ba3547','@':'#1654d1'}.get(line[:1],'#20344f'))))
            self.diff.insertPlainText(line+'\n')
        self.diff.moveCursor(QTextCursor.Start)

    def apply(self):
        d = self.doc()
        old,new,ddl,lang = d.proposal
        if (old,ddl,lang)!=(d.toPlainText(),d.ddl,d.dialect):
            return
        if d.context:
            try:
                self.verify_fs(*d.context)
            except (Exception,SystemExit) as exc:
                self.host.feedback('未应用建议 · '+str(exc))
                return
        d.proposal = None
        self.proposal_btn.hide()
        cursor = d.textCursor()
        cursor.select(QTextCursor.Document)
        cursor.insertText(new)
        self.inspect()
        self.host.feedback('已应用到编辑器，可撤销。尚未写入文件。')

    def reject_edit(self):
        self.doc().proposal = None
        self.proposal_btn.hide()
        self.show_diff()
        self.inspect()

    def run(self):
        if self.job:
            self.job.cancelled = True
            self.job.stage = '正在停止任务'
            self.status.setText(self.job.stage)
            self.job.requestInterruption()
            self.go.setText('停止中…')
            return
        d = self.doc()
        q = self.input.toPlainText().strip()
        if not q or self.host.assistant.busy():
            return
        self.inspect()
        if d.proposal:
            self.show_result(3)
            self.host.feedback('请先应用或丢弃上次建议')
            return
        source,ddl,lang,effort = d.toPlainText(),d.ddl,d.dialect,self.effort.currentText()
        fs_text = ''
        if d.context:
            try:
                fs_text = self.fs_context(*d.context)
            except (Exception,SystemExit) as exc:
                W.QMessageBox.warning(self,'FS 需要重新检查',str(exc))
                return
        style = self.mode.currentText()
        args = {'fs_name':d.context[0]} if d.context else {}
        task = d.job = Task(lambda t:studio_sql.run(t,source,ddl,lang,q,effort,d.history,fs_text,style,**args))
        task.cancelled = False
        task.fold = style=='简洁'
        task.stage = '正在准备任务'
        task.index = len(d.messages)
        d.activity[task.index] = []
        d.messages.append(('你',q,False))
        self.records.setChecked(False)
        task.doc,task.inputs,task.question = d,(source,ddl,lang),q
        self.show_chat()
        task.progress.connect(self.log)
        task.error.connect(self.failed)
        task.result.connect(self.completed)
        task.finished.connect(self.finished)
        self.record(d,'你  ·  '+q)
        self.input.clear()
        self.go.setText('停止')
        task.start()

    def verify_fs(self,path,version):
        import fs_changes
        import fs_workbench
        if not version or fs_workbench.find_busy_files([path]) or fs_changes.digest(Path(path))!=version:
            raise ValueError('关联的 FS 已变化或被占用，请重新加工后导入')
        if not fs_workbench.run_structure(path,self.host.settings,include_check_sql=False)['passed']:
            raise ValueError('未通过体检，已停止任务')
        if fs_changes.digest(Path(path))!=version:
            raise ValueError('复检期间关联 FS 已变化，请重新加工后导入')

    def fs_context(self,path,version):
        self.verify_fs(path,version)
        return '\n'.join(fs_agent.workbook_lines(path))

    def log(self,text):
        task = self.sender()
        d = task.doc
        self.record(d,text)
        if task.cancelled or text.startswith('待补充 /'):
            return
        steps = d.activity[task.index]
        if not text.startswith('正在'):
            steps.append(text)
        task.stage = text[:80]
        if self.doc()==d:
            self.live_details.setText('\n'.join(steps))
            self.status.setText('◌  '+task.stage)

    def record(self,d,text):
        d.log += text+'\n\n'
        if self.doc()==d:
            self.events.appendPlainText(text+'\n')

    def failed(self,message):
        task = self.sender()
        if task.cancelled:
            return
        d = task.doc
        self.record(d,'未完成 · '+message)
        d.messages.append(('未完成',message,False))
        if not d.prompt:
            d.prompt = task.question
            if self.doc()==d:
                self.input.setPlainText(d.prompt)

    def completed(self,result):
        task = self.sender()
        if task.cancelled:
            return
        message,code,refs = result
        d = task.doc
        self.record(d,'助手  ·  '+message)
        self.record(d,'检索资料  ·  '+'、'.join(refs[:6]))
        d.history.append((task.question,message))
        d.messages.append(('开发助手',message or '已处理当前请求。',task.fold))
        if code is None:
            return
        source,ddl,lang = task.inputs
        if code==source:
            d.messages.append(('未产生变更','建议与原稿一致。',False))
            self.record(d,'未产生变更')
            return
        review = getattr(task,'review_report',None) or studio_sql.check(code,ddl,lang,studio_sql.check(source,ddl,lang))
        self.offer(d,task.inputs,code,review)

    def offer(self,d,inputs,code,review):
        source,ddl,lang = inputs
        d.proposal = (source,code,ddl,lang)
        d.result_tab = 3
        d.changes = review.changes
        self.record(d,review.summary())
        d.review_label = f'待确认 · {len(review.notes)} 项提示' if review.notes else '待确认'
        if self.doc()==d:
            self.show_diff()
            self.show_result(3)
        self.host.feedback(d.title+' 有待确认的 AI 建议')

    def finished(self):
        task = self.sender()
        d = task.doc
        if task.cancelled:
            d.messages.append(('已停止','本轮任务已停止。',False))
            self.record(d,'任务已停止')
        d.job = None
        task.deleteLater()
        if self.doc()==d:
            self.show_chat()
            self.go.setText('发送')
