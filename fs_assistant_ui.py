"""AI 助手与知识库页面。网络和检索在工作线程中运行。"""
from difflib import SequenceMatcher
import json
import os
import re
import fs_theme as theme
from PySide6 import QtWidgets as W
from PySide6.QtCore import QThread, Signal, Qt, QSettings, QSize
from PySide6.QtGui import QColor, QTextCursor, QTextFormat
from agent_panel import AgentPanel
from library_ui import Library
import studio_sql
import fs_ai
import fs_agent as agent
import fs_changes as changes
import fs_workbench as WB
from fs_ui import icon, box, button, label, BLUE, INK, MUTED


class Task(QThread):
    progress = Signal(str)
    result = Signal(object)
    error = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            value = self.fn(self)
            if not self.isInterruptionRequested():
                self.result.emit(value)
        except Exception as exc:
            self.error.emit(str(exc))


def ask(task, messages, path, settings, extra, snapshot=None):
    source,ddl,dialect = snapshot or ('','','hive')
    question = messages[-1]['content']
    fs_text = ''
    blocked = False
    if path:
        task.progress.emit('读取关联 FS 并检查结构')
        if WB.find_busy_files([path]):
            raise ValueError('请先关闭 Excel / WPS 中的 FS')
        raw = '\n'.join(agent.workbook_lines(path))
        if len(raw)>85000:
            raise ValueError('FS 超出当前单次分析上限，请按模型拆分后重试。')
        try:
            st = WB.run_structure(path,settings,include_check_sql=False)
            if st['passed'] and not source.strip():
                source = WB.run_hive_sql(path,settings).get('sql','')
        except Exception as exc:
            st = dict(passed=False,issues=[str(exc)])
        blocked = not st.get('passed')
        if blocked:
            source = ''
            task.progress.emit('FS 体检未通过，仅分析问题')
        template = ''
        if snapshot is None and re.search(r'生成|编写|输出|给出|写一',question) and re.search(r'sql|脚本|代码',question,re.I):
            template,source = source,''
        fs_text = json.dumps(dict(FS原文=raw,规则SQL=template,体检结果=st.get('issues',[]),
                                  忽略字段=st.get('skipped',[]),工作台信息=extra),ensure_ascii=False)
    style = settings.get('reply_style','简洁')
    _,single = agent.chat_style(style,question)
    history = [{k:m[k] for k in ('role','content')} for m in messages[:-1]]
    task.inputs = source,ddl,dialect
    result = studio_sql.run(task,source,ddl,dialect,question,settings.get('thinking','快速'),
                            history,fs_text,style,assistant=True,blocked=blocked,fs_name=path)
    if task.isInterruptionRequested():
        return
    answer,code,refs = result
    if blocked and re.search(r'```|\b(select|insert|update|delete|create|drop|merge|alter|with)\s+\w',answer,re.I):
        answer = '体检未通过，已拦截代码。请先解决以下问题：\n'+str(st['issues'])
    if single and not code:
        lines = [line.strip(' #*`\\\t') for line in answer.strip().splitlines() if line.strip()]
        if lines and not re.search(r'不确定|无法|需确认|待确认|如果|若|假设',lines[0]):
            for line in lines[:2]:
                if re.fullmatch(r'[a-z][a-z0-9_]*',line) and '_' in line:
                    answer = line if len(line) <= 30 else f"候选 {line} 共 {len(line)} 字符，请缩短到 30 字符以内。"
                    break
    return answer,refs,blocked,code


def pane(layout,width=0):
    w = W.QFrame()
    if width:
        w.setFixedWidth(width)
        w.setObjectName('sidebar')
    layout.addWidget(w,0 if width else 1)
    return box(w,True,(14,16,14,16),10)


class SqlComparison(W.QWidget):
    """并排列出对齐后的脚本行，只读预览，原稿不经此控件写回。"""
    def __init__(self, old, new):
        super().__init__()
        a, b = old.splitlines(), new.splitlines()
        rows = [[], []]
        changes = [[], []]
        for kind, i, j, k, l in SequenceMatcher(None,a,b).get_opcodes():
            for offset in range(max(j-i,l-k)):
                for col, (lines,start,end,sign) in enumerate(((a,i,j,'−'),(b,k,l,'+'))):
                    pos = start+offset
                    marker = ' '
                    if kind!='equal' and pos<end:
                        changes[col].append(len(rows[col]))
                        marker = sign
                    rows[col].append(f'{pos+1:>3} {marker} {lines[pos]}' if pos<end else '')
        self.added, self.removed = len(changes[1]), len(changes[0])
        split = box(self,gap=1)
        bars = []
        for col, (name, color) in enumerate((('当前版本','#d63245'),('建议版本','#079768'))):
            panel = box(None,True,gap=2)
            split.addLayout(panel,1)
            panel.addWidget(label(name,12,MUTED))
            view = W.QPlainTextEdit()
            view.setReadOnly(True)
            view.setLineWrapMode(W.QPlainTextEdit.NoWrap)
            view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
            theme.style(view,'QPlainTextEdit {background:white;color:#17233c;font:13px Consolas,"Microsoft YaHei UI";border:1px solid #e1e8f1;padding:2px;border-radius:4px;} QScrollBar::handle:horizontal:disabled {background:transparent;}')
            view.setPlainText('\n'.join(rows[col]))
            marks = []
            tint = QColor(color)
            tint.setAlpha(36)
            for row in changes[col]:
                mark = W.QTextEdit.ExtraSelection()
                mark.cursor = QTextCursor(view.document().findBlockByNumber(row))
                mark.format.setBackground(tint)
                mark.format.setProperty(QTextFormat.FullWidthSelection,True)
                marks.append(mark)
            view.setExtraSelections(marks)
            panel.addWidget(view,1)
            bars.append(view.verticalScrollBar())
        bars[0].valueChanged.connect(bars[1].setValue)
        bars[1].valueChanged.connect(bars[0].setValue)
        self.scroll = bars[0]
        self.first = max(0,min((group[0] for group in changes if group),default=0)-2)

    def showEvent(self,event):
        super().showEvent(event)
        self.scroll.setValue(self.first)


class Assistant(W.QWidget,AgentPanel):
    def __init__(self, host):
        super().__init__()
        self.host = host
        theme.style(self, 'QPlainTextEdit {background:white;color:#17233c;border:1px solid #d6dfed;border-radius:9px;padding:10px;font:14px "Microsoft YaHei UI";}')
        self.db = changes.database()
        self.job = None
        self.chat_id = None
        self.path = ''
        self.history = []
        self.extra = ''
        self.reset_context()
        layout = box(self,gap=0)
        side = pane(layout,218)
        theme.style(side.parentWidget(), 'QFrame#sidebar {background:#f6f9fe;border-right:1px solid #dee6f2;} QListWidget::item:selected {background:#deebff;color:#1850ab;} QPushButton#primary {background:#2563eb;color:white;border-radius:7px;}')
        new = button('＋ 新建对话',self.new)
        new.setObjectName('primary')
        side.addWidget(new)
        self.filter = W.QLineEdit()
        self.filter.addAction(icon('search',MUTED),W.QLineEdit.LeadingPosition)
        self.filter.setClearButtonEnabled(True)
        self.filter.setPlaceholderText('搜索对话或文件')
        side.addWidget(self.filter)
        side.addWidget(label('最近对话',12,MUTED,True))
        self.list = W.QListWidget()
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.ElideRight)
        side.addWidget(self.list,1)
        self.list.itemClicked.connect(self.open_chat)
        self.filter.textChanged.connect(self.refresh)
        self.delete_button = button('删除当前对话',self.delete,'trash',True)
        side.addWidget(self.delete_button)
        center = W.QFrame()
        layout.addWidget(center,1)
        self.style_panel(center)
        outer = box(center,True,(16,13,16,16),10)
        head = box(None,gap=8)
        outer.addLayout(head)
        mark = label('')
        mark.setPixmap(icon('star','#518afa').pixmap(20,20))
        head.addWidget(mark)
        self.title = label('AI 助手',16,'#202124',True)
        self.title.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Preferred)
        head.addWidget(self.title,1)
        head.addWidget(button('返回 SQL 工作区',self.go_studio,'open',True))
        toggle = button('上下文',symbol='panel',flat=True)
        theme.style(toggle,'QPushButton:checked {background:#edf5ff;color:#1850ab;}')
        toggle.setCheckable(True)
        head.addWidget(toggle)
        column = W.QWidget()
        column.setMaximumWidth(930)
        column.setSizePolicy(W.QSizePolicy.Expanding,W.QSizePolicy.Expanding)
        centered = box(None,gap=0)
        centered.addStretch()
        centered.addWidget(column,100)
        centered.addStretch()
        outer.addLayout(centered,1)
        mid = box(column,True,gap=9)
        self.chat = W.QScrollArea()
        self.chat.setWidgetResizable(True)
        theme.style(self.chat, 'QScrollArea {border:none;background:white;}')
        self.chat.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        mid.addWidget(self.chat,1)
        self.draft = button('查看 SQL 草稿  →',self.edit_sql)
        theme.style(self.draft, 'QPushButton {background:#ebf3ff;color:#1850ab;padding:7px;}')
        mid.addWidget(self.draft)
        quick = box(None,gap=6)
        mid.addLayout(quick)
        self.shortcuts = []
        for i in range(3):
            btn = button('',lambda _,idx=i:self.fill(self.prompts[idx][1]))
            btn.setObjectName('quick')
            quick.addWidget(btn)
            self.shortcuts.append(btn)
        quick.addStretch()
        attach_menu = button('关联',symbol='add',flat=True)
        menu = W.QMenu(attach_menu)
        menu.addAction('关联 FS',self.attach)
        menu.addAction('关联当前 SQL',self.attach_sql)
        attach_menu.setMenu(menu)
        quick.addWidget(attach_menu)
        self.preferences = QSettings(os.path.join(os.path.dirname(fs_ai.config_path()),'chat.ini'),QSettings.IniFormat)
        self.composer(mid,self.preferences,self.preferences.value('thinking','快速'),self.send)
        self.attachment = W.QFrame()
        self.attachment.setObjectName('fsAttachment')
        theme.style(self.attachment, 'QFrame#fsAttachment {background:#eff8f3;border:1px solid #cbe8d7;border-radius:10px;}')
        attach = box(self.attachment,False,(10,5,7,5),8)
        self.badge = label('XLSX',12,'#08774c',True)
        attach.addWidget(self.badge)
        self.attachment_name = label('',13,INK,True)
        self.attachment_name.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Preferred)
        attach.addWidget(self.attachment_name,1)
        attach.addWidget(label('已关联',12,'#08774c'))
        remove = button('×',self.detach,flat=True)
        remove.setToolTip('取消关联并新建对话')
        attach.addWidget(remove)
        self.compose_layout.insertWidget(0,self.attachment)
        self.thinking = self.effort
        self.thinking.currentTextChanged.connect(lambda v:self.preferences.setValue('thinking',v))
        self.input.setPlaceholderText('询问知识库、分析 FS，或输入「记住：具体规则」生成预览')
        right = pane(layout,262)
        right.setSpacing(7)
        self.panel = right.parentWidget()
        self.panel.setObjectName('contextPanel')
        theme.style(self.panel, """
            QFrame#contextPanel {background:#f8fafc;border-left:1px solid #dee6f2;}
            QListWidget#files::item {background:white;border:1px solid #dfe6ef;border-radius:7px;padding:7px;}
            QTabBar::tab {font-size:13px;padding:7px 8px;margin-right:3px;}
            QTabWidget::pane {border:0;background:transparent;}
            QPlainTextEdit {background:transparent;font-size:13px;padding:4px;border:none;}
            QPushButton {font-size:13px;padding:4px 7px;}
        """)
        toggle.toggled.connect(self.panel.setVisible)
        self.toggle = toggle
        toggle.setChecked(True)
        top = box(None,gap=2)
        right.addLayout(top)
        top.addWidget(label('本次上下文',16,INK,True),1)
        self.unlink = button('取消关联',self.detach,flat=True)
        self.unlink.setToolTip('取消所有关联并新建对话，保留输入内容')
        top.addWidget(self.unlink)
        self.file = label('',13,MUTED,True)
        right.addWidget(self.file)
        self.files = W.QListWidget()
        self.files.setObjectName('files')
        self.files.setIconSize(QSize(18,18))
        self.files.setSelectionMode(W.QAbstractItemView.NoSelection)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.files.setTextElideMode(Qt.ElideMiddle)
        right.addWidget(self.files)
        self.no_files = label('关联工作台中的 FS 或 SQL 后，可在这里核对文件。',13,MUTED)
        self.no_files.setWordWrap(True)
        right.addWidget(self.no_files)
        links = box(None,gap=6)
        right.addLayout(links)
        for title,slot in (('关联 FS',self.attach),('关联当前 SQL',self.attach_sql)):
            btn = button(title,slot,'add')
            btn.setToolTip('新建关联对话，保留当前输入。关联 SQL 时一并带入该脚本已有的 FS 和 DDL。')
            links.addWidget(btn,1)
        self.context_tabs = W.QTabWidget()
        right.addWidget(self.context_tabs,1)
        self.references = W.QListWidget()
        self.references.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.references.itemActivated.connect(self.open_reference)
        self.context_tabs.addTab(self.references,'参考依据')
        self.refs = W.QPlainTextEdit()
        self.refs.setReadOnly(True)
        self.context_tabs.addTab(self.refs,'任务记录')
        drafts = box(None,gap=5)
        right.addLayout(drafts)
        self.export = button('导出 SQL 草稿',self.save_sql)
        self.to_workbench = button('带回工作台',self.apply_sql)
        drafts.addWidget(self.export)
        drafts.addWidget(self.to_workbench)
        guard = label('修改前确认\nSQL 建议需确认后才会应用，保存仍由你决定。',13,BLUE)
        guard.setWordWrap(True)
        theme.style(guard,'background:#edf5ff;color:#1850ab;border-radius:8px;padding:10px;font-size:13px;')
        right.addWidget(guard)
        rules = box(None,gap=4)
        right.addLayout(rules)
        rules.addWidget(button('维护规则',self.propose,'gear',True))
        rules.addWidget(button('知识库 / 撤销',lambda:host.pages.setCurrentWidget(self.library),'book',True))
        self.library = Library(self)
        self.refresh()
        self.show_chat()

    def showEvent(self,event):
        super().showEvent(event)
        self.update_files()
        if self.sent_proposal and self.link_alive() and self.linked.proposal is not self.sent_proposal:
            # 工作区已处理该建议。历史对话保留，避免再次显示待确认按钮。
            self.sent_proposal = None
            self.code = ''
            self.show_draft()
            if not self.job:
                self.render_history()

    def go_studio(self):
        if self.linked is not None and self.link_alive():
            self.host.studio.tabs.setCurrentWidget(self.linked)
        self.host.pages.setCurrentWidget(self.host.studio)

    def update_files(self):
        self.files.clear()
        linked = self.linked is not None
        active = linked and self.link_alive()
        def item(name,tip,symbol,color):
            entry = W.QListWidgetItem(icon(symbol,color),name,self.files)
            entry.setToolTip(tip)
        if active:
            d = self.linked
            item(d.title,str(d.path or d.title)+'  ·  '+d.dialect,'terminal',BLUE)
        elif linked:
            item('脚本已关闭，请重新关联','原稿不可用','warn','#b96708')
        if self.path:
            item(os.path.basename(self.path),self.path,'file','#079768')
        if active and d.ddl.strip():
            item('表结构 DDL',f'来自当前脚本，共 {len(d.ddl.splitlines())} 行','grid','#7944dc')
        count = self.files.count()
        self.file.setText(f'关联文件   {count}')
        self.files.ensurePolished()
        self.files.setFixedHeight(sum(self.files.sizeHintForRow(i) for i in range(count)))
        self.files.setVisible(bool(count))
        self.no_files.setVisible(not count)
        self.unlink.setVisible(bool(count))
        title = self.linked.title if active else os.path.basename(self.path)
        self.attachment.setVisible(bool(title))
        self.attachment_name.setText(title)
        self.badge.setText('SQL' if active else os.path.splitext(self.path)[1].lstrip('.').upper())
        self.attachment.setToolTip(self.path or title)
        topic = self.history[0]['content'].partition('\n')[0] if self.history else title or '新对话'
        self.title.setText(self.title.fontMetrics().elidedText(topic,Qt.ElideRight,205))
        self.title.setToolTip(topic)

    def set_references(self,names):
        self.references.clear()
        for name in names:
            path = agent.Path(self.host.home)/name if name==fs_ai.DEV_RULE_FILE else agent.ROOT/name
            local = path in self.library.files
            entry = W.QListWidgetItem(path.name if local else name,self.references)
            if local:
                entry.setData(Qt.UserRole,path)
                entry.setIcon(icon('book',BLUE))
            entry.setToolTip(('双击在知识库中查看\n' if local else '')+name)
        if not names:
            empty = W.QListWidgetItem('检索到的文档将在这里显示',self.references)
            empty.setFlags(Qt.NoItemFlags)
        self.context_tabs.setCurrentIndex(0)

    def open_reference(self,item):
        path = item.data(Qt.UserRole)
        if path and self.library.open_file(path):
            self.host.pages.setCurrentWidget(self.library)

    def refresh(self):
        self.delete_button.setEnabled(self.chat_id is not None)
        self.list.clear()
        like = '%'+self.filter.text()+'%'
        for k,title,path,stamp in self.db.execute('SELECT id,title,path,updated FROM chats WHERE title LIKE ? OR path LIKE ? OR history LIKE ? ORDER BY updated DESC,id DESC',(like,like,like)):
            item = W.QListWidgetItem(title.replace('\n',' ')[:15],self.list)
            item.setIcon(icon('star',MUTED))
            item.setData(Qt.UserRole,k)
            item.setToolTip(stamp+'\n'+title+'\n'+path)
            if k==self.chat_id:
                self.list.setCurrentItem(item)
        self.changes.clear()
        for k,stamp,body,done in self.db.execute('SELECT id,created,preview,undone FROM changes WHERE home=? ORDER BY id DESC',(self.host.home,)):
            item = W.QListWidgetItem(stamp+'   '+('已撤销  ' if done else '')+body.splitlines()[0],self.changes)
            item.setToolTip(body)
            item.setData(Qt.UserRole,k)

    def busy(self):
        if self.job or self.host.batch:
            self.host.feedback('请等待当前任务结束')
            return True
        return False

    def reset_context(self):
        self.linked = None
        self.sent_proposal = None
        self.steps = {}
        self.version = None
        self.code = ''
        self.review = None
        self.inputs = None

    def link_alive(self):
        tabs = self.host.studio.tabs
        return any(tabs.widget(i) is self.linked for i in range(tabs.count()))

    def attach_sql(self):
        if self.busy():
            return
        d = self.host.studio.doc()
        if not d or not d.toPlainText().strip():
            self.host.feedback('请先在 SQL 工作区打开或输入脚本')
            return
        text = self.input.toPlainText()
        self.new(path=d.context[0] if d.context else '')
        self.linked = d
        self.input.setPlainText(text)
        self.show_chat()

    def new(self, checked=False, path='', extra=''):
        if self.busy():
            return
        self.reset_context()
        self.chat_id, self.history, self.path, self.extra = None, [], path, extra
        self.input.clear()
        self.list.clearSelection()
        self.show_chat()

    def attach(self):
        if self.busy():
            return
        path,_ = W.QFileDialog.getOpenFileName(self,'关联 FS','','Excel (*.xlsx *.xlsm)')
        if path:
            text = self.input.toPlainText()
            self.new(path=path)
            self.fill(text)

    def detach(self):
        text = self.input.toPlainText()
        self.new()
        self.fill(text)

    def handoff(self):
        if self.busy() or not self.host.path:
            return
        p = self.host.path
        data = self.host.files[p]
        st = data.get('structure') or {}
        summary = dict(问题=st.get('issues',[]),字段命名=(data.get('naming') or {}).get('details',[]),
                       提示=data.get('error',''),复核=data.get('ai_note',''))
        self.new(path=p,extra=json.dumps(summary,ensure_ascii=False))
        self.input.setPlainText('按开发规范分析这份 FS，逐条核对工作台问题和特殊业务描述。需要确认的口径集中问我，体检通过后再生成 Hive SQL。')
        self.host.pages.setCurrentWidget(self)

    def open_chat(self,item):
        if self.busy():
            return
        if self.chat_id==item.data(Qt.UserRole):
            return
        self.reset_context()
        self.chat_id = item.data(Qt.UserRole)
        self.path,raw = self.db.execute('SELECT path,history FROM chats WHERE id=?',(self.chat_id,)).fetchone()
        self.history, self.extra = json.loads(raw),''
        self.input.clear()
        self.show_chat()

    def delete(self):
        if not self.busy() and self.chat_id and W.QMessageBox.question(self,'删除对话','删除当前对话及本地消息？')==W.QMessageBox.Yes:
            with self.db:
                self.db.execute('DELETE FROM chats WHERE id=?',(self.chat_id,))
            self.new()
            self.refresh()

    def show_chat(self):
        self.update_files()
        self.delete_button.setEnabled(self.chat_id is not None)
        self.set_references([])
        if self.linked is not None or self.code:
            self.prompts = [('解释','概括当前 SQL 的业务用途、粒度和关键风险。'),('排查','检查当前 SQL 的过滤条件和关联风险。'),('修复','只修复静态检查发现的问题，保持其他逻辑。')]
        else:
            self.prompts = [('字段命名','请推荐一个英文名：'),('分析 FS','检查当前 FS 的关联键、过滤和重复风险。'),('查规范','查询数仓开发规范中关于分区过滤的要求。')]
        for btn,(title,prompt) in zip(self.shortcuts,self.prompts):
            btn.setText(title)
            btn.setToolTip(prompt)
        self.show_draft()
        self.render_history()
        self.refs.setPlainText('已关联工作台报告，发送后重新读取 FS。' if self.extra else '发送后检索知识库。对话保存在本机，代码块不会写入历史。')

    def show_draft(self):
        self.draft.setVisible(bool(self.code and not self.linked))
        self.export.setVisible(bool(self.code))
        self.to_workbench.setVisible(bool(self.code and self.path))

    def comparison_card(self):
        card = W.QFrame()
        card.setObjectName('compare')
        theme.style(card, """
            QFrame#compare {background:#f8fafc;border:1px solid #dfe6ef;border-radius:10px;}
            QFrame#compare QPushButton#confirm {background:#2563eb;color:white;padding:5px 10px;}
            QFrame#compare QPushButton#confirm:hover {background:#164dc6;}
        """)
        body = box(card,True,(10,8,10,8),5)
        diff = SqlComparison(self.inputs[0],self.code)
        diff.setFixedHeight(155)
        row = box(None,gap=8)
        body.addLayout(row)
        name = self.linked.title if self.link_alive() else 'SQL 变更'
        title = label(name,13,INK,True)
        title.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Preferred)
        title.setToolTip(name)
        row.addWidget(title,1)
        row.addWidget(label(f'+{diff.added}',13,'#079768',True))
        row.addWidget(label(f'−{diff.removed}',13,'#d63245',True))
        row.addWidget(label('待确认',12,'#b96708',True))
        body.addWidget(diff)
        if self.review and self.review.notes:
            note = label(f'静态检查有 {len(self.review.notes)} 项提示，请先核对任务记录。',12,'#b96708')
            note.setWordWrap(True)
            body.addWidget(note)
        actions = box(None,gap=4)
        body.addLayout(actions)
        actions.addWidget(button('复制建议',lambda:self.copy_text(self.code)))
        actions.addStretch()
        actions.addWidget(button('放弃建议',self.dismiss_draft))
        actions.addWidget(button('查看完整差异',self.edit_sql))
        apply = button('应用到编辑器',lambda:self.edit_sql(apply=True))
        apply.setObjectName('confirm')
        apply.setToolTip('确认接受建议，替换关联编辑器中的内容，可撤销，不保存文件')
        actions.addWidget(apply)
        return card

    def dismiss_draft(self):
        if self.busy():
            return
        if self.sent_proposal and self.link_alive() and self.linked.proposal is self.sent_proposal:
            studio = self.host.studio
            studio.tabs.setCurrentWidget(self.linked)
            studio.reject_edit()
        self.sent_proposal = None
        self.code = ''
        self.show_draft()
        self.render_history()
        self.host.feedback('已放弃建议，原稿未改动')

    def render_history(self,task=None,error=''):
        messages = [('你' if m['role']=='user' else '开发助手',m['content'],m.get('fold',False)) for m in self.history]
        if task:
            messages.append(('你',task.question,False))
        if error:
            messages.append(('未完成',error,False))
        hint = '已关联当前脚本，可以追溯字段、排查问题或修改 SQL' if self.linked is not None else '可以查知识库、分析 FS，或关联工作区的 SQL'
        compare = self.code and self.linked is not None and not task
        if compare and messages and messages[-1][0]=='开发助手':
            role,text,fold = messages[-1]
            messages[-1] = (role,text.removesuffix('\n\n```sql\n'+self.code+'\n```').strip() or '请核对下方的修改建议。',fold)
        self.draw_thread(messages,self.steps,task if not error else None,hint,380,self.fill)
        if compare:
            thread = self.chat.widget().layout()
            thread.insertWidget(thread.count()-1,self.comparison_card())

    def fill(self,text):
        if not self.job:
            self.input.setPlainText(text)
            self.input.setFocus()
            self.input.moveCursor(self.input.textCursor().MoveOperation.End)

    def start(self,fn,callback,question=''):
        if self.busy():
            return
        task = self.job = Task(fn)
        task.question = question
        task.cancelled = False
        if question:
            task.index = len(self.history)
            task.stage = '正在准备任务'
            self.steps[task.index] = []
            self.references.clear()
            self.context_tabs.setCurrentWidget(self.refs)
            self.refs.clear()
            self.render_history(task)
        task.progress.connect(self.progress)
        task.result.connect(callback)
        task.error.connect(self.failed)
        task.finished.connect(self.finish)
        self.go.setText('停止')
        self.input.setEnabled(False)
        task.start()

    def progress(self,text):
        task = self.job
        if not task or task.cancelled:
            return
        self.refs.appendPlainText(text)
        if task.question and not text.startswith('待补充 /'):
            if not text.startswith('正在'):
                self.steps[task.index].append(text)
            self.live_details.setText('\n'.join(self.steps[task.index]))
            self.status.setText('◌  '+text[:80])

    def failed(self,msg):
        if self.job and self.job.cancelled:
            return
        self.refs.appendPlainText('未完成\n'+msg)
        if self.job and self.job.question:
            self.render_history(self.job,msg)
        else:
            W.QMessageBox.warning(self,'未完成',msg)

    def finish(self):
        if self.job.cancelled:
            self.refs.appendPlainText('已停止，未保存本轮结果')
            if self.job.question:
                self.render_history(self.job,'已停止，原稿未改动。')
        self.job.deleteLater()
        self.job = None
        self.go.setText('发送')
        self.input.setEnabled(True)
        self.input.setFocus()

    def send(self):
        if self.job:
            self.job.cancelled = True
            self.job.requestInterruption()
            self.go.setText('停止中…')
            return
        text = self.input.toPlainText().strip()
        if self.busy() or not text:
            return
        if re.match(r'^(?:请|帮我)?(?:记住|记规则|维护规则|保存规则|写入知识库|记入知识库)\s*[：:]',text):
            self.propose()
            return
        snapshot = None
        version = changes.digest(agent.Path(self.path)) if self.path and os.path.isfile(self.path) else None
        if self.linked is not None:
            if not self.link_alive():
                self.host.feedback('关联的 SQL 已关闭，请重新关联')
                return
            d = self.linked
            if d.context and version!=d.context[1]:
                self.host.feedback('关联 FS 已变化，请重新加工后导入')
                return
            snapshot = d.toPlainText(),d.ddl,d.dialect
            if self.inputs and self.inputs!=snapshot:
                self.code = ''
                self.show_draft()
        elif self.code and self.version==version:
            snapshot = self.code,self.inputs[1],self.inputs[2]
        if self.version!=version:
            self.code = ''
            self.show_draft()
        self.version = version
        settings = dict(self.host.settings,reply_style=self.mode.currentText(),thinking=self.thinking.currentText())
        messages = self.history+[dict(role='user',content=text)]
        if snapshot is None:
            blocks = re.findall(r'```(?:sql|hive|hql|starrocks)\s*\n(.*?)```',text,re.S|re.I)
            if len(blocks)==1 and not self.path:
                snapshot = blocks[0],'','starrocks' if '```starrocks' in text.lower() else 'hive'
        self.start(lambda t:ask(t,messages,self.path,settings,self.extra,snapshot),self.received,text)

    def received(self,result):
        task = self.job
        if task.cancelled or not result:
            return
        answer,refs,blocked,code = result
        if blocked:
            self.code = ''
        if code and not blocked:
            self.code = code
            self.sent_proposal = None
            self.inputs = task.inputs
            self.review = task.review_report
            if self.path:
                import fs_check
                import gen_sql_from_fs
                try:
                    fs = fs_check.load_fs(self.path)
                    try:
                        errors = gen_sql_from_fs.validate(code,fs['fields'],fs['joins'],fs['main_alias'])
                    finally:
                        fs['ws'].parent.close()
                except Exception as exc:
                    self.code = ''
                    self.failed(str(exc))
                    self.show_draft()
                    return
                if errors:
                    self.refs.appendPlainText('FS 复核提示\n'+'\n'.join(errors))
            self.refs.appendPlainText(self.review.summary())
            answer += '\n\n```sql\n'+code+'\n```'
        self.history.extend([dict(role='user',content=task.question),
                             dict(role='assistant',content=answer,fold=bool(code) or self.mode.currentText()=='简洁')])
        self.input.clear()
        log = self.refs.toPlainText()
        self.show_chat()
        self.set_references(refs)
        self.refs.setPlainText(log+'\n\n检索依据\n'+'\n'.join(refs))
        saved = [dict(m,content=re.sub(r'```.*?```','[代码块未落盘]',m['content'],flags=re.S)) for m in self.history]
        with self.db:
            self.chat_id = self.db.execute("INSERT OR REPLACE INTO chats VALUES(?,?,?,?,datetime('now','localtime'))",
                (self.chat_id,saved[0]['content'][:60],self.path,json.dumps(saved,ensure_ascii=False))).lastrowid
        self.refresh()

    def recheck(self):
        if WB.find_busy_files([self.path]) or changes.digest(agent.Path(self.path))!=self.version:
            raise ValueError('FS 已变化或被占用，请关闭文件并重新分析')
        st = WB.run_structure(self.path,self.host.settings,include_check_sql=False)
        if not st['passed']:
            raise ValueError('当前 FS 未通过体检')
        return st

    def edit_sql(self,*,apply=False):
        if not self.code or self.busy():
            return
        try:
            if self.path:
                self.recheck()
            studio = self.host.studio
            if self.linked is not None:
                d = self.linked
                if not self.link_alive() or (d.toPlainText(),d.ddl,d.dialect)!=self.inputs:
                    self.host.feedback('原稿已变化或关闭，请重新分析')
                    return
                if d.job or d.proposal and d.proposal!=(self.inputs[0],self.code,*self.inputs[1:]):
                    self.host.feedback('请先处理工作区中已有的任务或建议')
                    return
                studio.tabs.setCurrentWidget(d)
                if not d.proposal:
                    studio.offer(d,self.inputs,self.code,self.review)
                    studio.show_chat()
                self.sent_proposal = d.proposal
                studio.show_result(3)
                if apply:
                    studio.apply()
                    if d.proposal is None:
                        self.sent_proposal = None
                        self.code = ''
                        self.show_draft()
                        self.render_history()
            else:
                studio.add(self.code,'AI 草稿.draft.sql',dialect=self.inputs[2],context=(self.path,self.version) if self.path else None)
            self.host.pages.setCurrentWidget(self.host.studio)
        except Exception as exc:
            self.failed(str(exc))

    def apply_sql(self):
        if self.busy() or not self.code or not self.path:
            return
        try:
            st = self.recheck()
            if self.path not in self.host.files:
                self.host.add_paths([self.path])
            self.host.list.clearSelection()
            self.host.list.setCurrentItem(self.host.files[self.path]['item'])
            self.host.files[self.path]['item'].setSelected(True)
            self.host.change(self.path,dict(structure=st,version=self.version,hive=dict(status='draft',sql=self.code),
                status='warn',error='',step=4,ai_note='AI 草稿，需人工复核',expansion=False))
            self.host.pages.setCurrentIndex(0)
            self.host.tabs.setCurrentIndex(3)
        except Exception as exc:
            self.failed(str(exc))

    def save_sql(self):
        if not self.code or self.busy():
            return
        try:
            if self.path:
                self.recheck()
            p,_ = W.QFileDialog.getSaveFileName(self,'导出 AI 草稿（需人工核对）','AI-Hive.draft.sql','SQL (*.sql)')
            if p and p.lower().endswith('.sql'):
                WB.save_text(p,'-- AI 草稿，未经复核\n'+self.code)
        except Exception as exc:
            self.failed(str(exc))

    def search(self):
        q = self.query.text().strip()
        if q:
            history = self.history_search.isChecked()
            self.start(lambda t:agent.search(q,include_scoped=history,history=history),self.found)

    def open_source(self):
        p = self.sources.currentData()
        if p and p.is_file():
            os.startfile(p)

    def show_rules(self):
        from csv_utils import read_dict_rows
        p = agent.Path(self.host.home)/fs_ai.DEV_RULE_FILE
        self.sources.clear()
        self.sources.addItem(p.name,p)
        try:
            parts = ['开发规则供 AI 参考。登记规则不会自动修改本地生成器。']
            for r in read_dict_rows(p):
                state = '暂不加载' if r['范围']=='待裁决' else '按范围加载'
                parts.append(f"【{r['范围']} · {state}】 {r['主题']}\n{r['内容']}")
            self.hits.setPlainText('\n\n'.join(parts))
        except (OSError,KeyError) as exc:
            self.hits.setPlainText(str(exc))

    def found(self,result):
        self.sources.clear()
        for name in result[1]:
            p = (agent.ROOT/name).resolve()
            if p.is_relative_to(agent.ROOT.resolve()) and p.is_file() and p.suffix.lower() in {'.md','.csv','.xlsx','.docx','.sql','.txt'}:
                self.sources.addItem(name,p)
        self.hits.setPlainText(result[0] or '无匹配记录')

    def propose(self):
        if self.busy():
            return
        text = self.input.toPlainText().strip()
        if not text:
            text = next((m['content'] for m in reversed(self.history) if m['role']=='user'),'')
        dialog = W.QDialog(self)
        dialog.setWindowTitle('维护知识库规则')
        dialog.resize(580,350)
        layout = box(dialog,True,(18,16,18,16))
        layout.addWidget(label('用自己的话描述要保存的规则',16,INK,True))
        layout.addWidget(label('支持字段命名、取值口径、过滤、拼接和来源映射。只保存你确认的内容。',13,MUTED))
        editor = W.QPlainTextEdit()
        editor.setPlaceholderText('例如：客户编号保留字符串类型，只去掉开头的零。')
        editor.setPlainText(text)
        layout.addWidget(editor,1)
        row = box(None)
        layout.addLayout(row)
        row.addWidget(label('开发规则范围'))
        scope = W.QComboBox()
        if self.path:
            scope.addItem('仅当前 FS · '+os.path.basename(self.path),str(agent.Path(self.path).resolve()))
        scope.addItem('待裁决 · 暂不加载','待裁决')
        scope.addItem('指定表','表:')
        scope.addItem('通用','通用')
        table = W.QLineEdit()
        table.setPlaceholderText('库名.表名')
        table.hide()
        scope.currentIndexChanged.connect(lambda *_:table.setVisible(scope.currentData()=='表:'))
        row.addWidget(scope,1)
        row.addWidget(table,1)
        layout.addWidget(label('命名类规则仍写入共享命名表。开发规则供 AI 参考，不改变 Python 体检。',12,MUTED))
        buttons = box(None)
        layout.addLayout(buttons)
        buttons.addStretch()
        buttons.addWidget(button('取消',dialog.reject))
        buttons.addWidget(button('生成修改预览',dialog.accept))
        if not dialog.exec() or not editor.toPlainText().strip():
            return
        request = editor.toPlainText().strip()
        target = scope.currentData()
        if target=='表:':
            name = table.text().strip().lower()
            if not re.fullmatch(r'[a-z_]\w*\.[a-z_]\w*',name,re.ASCII):
                W.QMessageBox.warning(self,'请核对规则范围','指定表必须填写库名.表名。')
                return
            target += name
        history = [dict(role=m['role'],content=re.sub(r'```.*?```','',m['content'],flags=re.S)[:2000])
                   for m in self.history[-6:]]
        context = dict(最近对话=history,已有开发规则=agent.development_rules(self.path if target==self.path else '',target.removeprefix('表:'))[:80])
        self.toggle.setChecked(True)
        self.context_tabs.setCurrentWidget(self.refs)
        self.refs.setPlainText('正在整理规则，尚未写入…')
        self.start(lambda t:fs_ai.parse_rule(request,scope=target,context=context),self.confirm)

    def confirm(self,res):
        if self.job and (self.job.cancelled or self.job.isInterruptionRequested()):
            return
        actions = res.get('actions')
        if not actions or res.get('need_confirm'):
            self.refs.setPlainText(res.get('need_confirm') or '未识别到可写入的规则')
            W.QMessageBox.information(self,'需要补充',self.refs.toPlainText())
            return
        try:
            preview = changes.preview(actions)
            self.refs.setPlainText('待确认，尚未写入\n'+preview[0])
            dialog = W.QDialog(self)
            dialog.setWindowTitle('确认写入知识库')
            dialog.resize(660,470)
            layout = box(dialog,True,(18,16,18,16))
            layout.addWidget(label(f'核对 {len(actions)} 条规则',16,INK,True))
            view = W.QPlainTextEdit()
            view.setReadOnly(True)
            view.setPlainText(preview[0])
            layout.addWidget(view,1)
            layout.addWidget(label('确认后保存，可在知识库页撤销。开发规则仅供 AI 分析和生成建议。',13,MUTED))
            buttons = box(None)
            layout.addLayout(buttons)
            buttons.addStretch()
            buttons.addWidget(button('取消',dialog.reject))
            buttons.addWidget(button('确认写入',dialog.accept))
            if dialog.exec():
                changes.apply(self.db,actions,preview)
                self.refresh()
                self.refs.setPlainText('已写入，下次对话可读取。\n'+preview[0])
                if self.job and self.input.toPlainText().strip().startswith(('记住：','记住:','维护规则：','记规则：')):
                    self.input.clear()
                self.host.feedback('已更新知识库，可在知识库页撤销')
            else:
                self.refs.setPlainText('已取消，未写入。')
        except Exception as exc:
            self.failed(str(exc))

    def undo(self):
        item = self.changes.currentItem()
        if item and not self.busy() and W.QMessageBox.question(self,'撤销本批修改',item.toolTip())==W.QMessageBox.Yes:
            try:
                changes.undo(self.db,item.data(Qt.UserRole))
                self.refresh()
                self.hits.setPlainText('已恢复修改前的版本')
            except Exception as exc:
                self.failed(str(exc))
