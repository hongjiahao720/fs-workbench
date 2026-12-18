"""AI 助手与知识库页面。网络和检索在工作线程中运行。"""
import json
import os
import re
import fs_theme as theme
from PySide6 import QtWidgets as W
from PySide6.QtCore import QThread, Signal, Qt, QSettings
from agent_panel import AgentPanel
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
                            history,fs_text,style,assistant=True,blocked=blocked,fs_name=os.path.basename(path))
    if task.isInterruptionRequested():
        return
    answer,code,refs = result
    if blocked and re.search(r'```|\b(select|insert|update|delete|create|drop|merge|alter|with)\s+\w',answer,re.I):
        answer = '体检未通过，已拦截代码。请先解决以下问题：\n'+str(st['issues'])
    if single and not code:
        lines = [line.strip(' #*`\\\t') for line in answer.strip().splitlines() if line.strip()]
        if lines and not re.search(r'不确定|无法|需确认|待确认|如果|若|假设',lines[0]):
            for line in lines[:2]:
                if re.fullmatch(r'[a-z][a-z0-9_]{0,39}',line) and '_' in line:
                    answer = line
                    break
    return answer,refs,blocked,code


def pane(layout,width=0):
    w = W.QFrame()
    if width:
        w.setFixedWidth(width)
        w.setObjectName('sidebar')
    layout.addWidget(w,0 if width else 1)
    return box(w,True,(14,16,14,16),10)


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
        side = pane(layout,220)
        theme.style(side.parentWidget(), 'QFrame#sidebar {background:#f7f8fa;border:none;} QListWidget::item:selected {background:#e6e9ee;color:#191b20;} QPushButton#primary {background:#2563eb;color:white;border-radius:13px;}')
        new = button('＋ 新建对话',self.new)
        new.setObjectName('primary')
        side.addWidget(new)
        self.filter = W.QLineEdit()
        self.filter.setPlaceholderText('搜索对话或文件')
        side.addWidget(self.filter)
        side.addWidget(label('最近对话',12,MUTED,True))
        self.list = W.QListWidget()
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.ElideRight)
        side.addWidget(self.list,1)
        self.list.itemClicked.connect(self.open_chat)
        self.filter.textChanged.connect(self.refresh)
        side.addWidget(button('删除当前对话',self.delete))
        center = W.QFrame()
        layout.addWidget(center,1)
        self.style_panel(center)
        outer = box(center,True,(16,13,16,16),10)
        head = box(None,gap=8)
        outer.addLayout(head)
        mark = label('')
        mark.setPixmap(icon('layers','#518afa').pixmap(20,20))
        head.addWidget(mark)
        self.title = label('AI 助手',16,'#202124',True)
        self.title.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Preferred)
        head.addWidget(self.title,1)
        self.unlink = button('取消关联',self.detach,flat=True)
        head.addWidget(self.unlink)
        toggle = button('任务记录',flat=True)
        toggle.setCheckable(True)
        head.addWidget(toggle)
        column = W.QWidget()
        column.setMaximumWidth(840)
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
        quick.addWidget(button('关联 FS',self.attach,'add',True))
        quick.addWidget(button('关联当前 SQL',self.attach_sql,'file',True))
        quick.addWidget(button('维护规则',self.propose,'book',True))
        self.preferences = QSettings(os.path.join(os.path.dirname(fs_ai.config_path()),'chat.ini'),QSettings.IniFormat)
        self.composer(mid,self.preferences,self.preferences.value('thinking','快速'),self.send)
        self.attachment = W.QFrame()
        self.attachment.setObjectName('fsAttachment')
        theme.style(self.attachment, 'QFrame#fsAttachment {background:#eff8f3;border:1px solid #cbe8d7;border-radius:10px;}')
        attach = box(self.attachment,False,(10,5,7,5),8)
        self.badge = label('XLSX',12,'#08774c',True)
        attach.addWidget(self.badge)
        self.attachment_name = label('',13,INK,True)
        self.attachment_name.setWordWrap(True)
        attach.addWidget(self.attachment_name,1)
        attach.addWidget(label('已关联 FS',12,'#08774c'))
        remove = button('×',self.detach,flat=True)
        remove.setToolTip('取消关联并新建对话')
        attach.addWidget(remove)
        self.compose_layout.insertWidget(0,self.attachment)
        self.thinking = self.effort
        self.thinking.currentTextChanged.connect(lambda v:self.preferences.setValue('thinking',v))
        self.input.setPlaceholderText('询问知识库、分析 FS，或输入「记住：具体规则」生成预览')
        right = pane(layout,255)
        self.panel = right.parentWidget()
        toggle.toggled.connect(self.panel.setVisible)
        self.toggle = toggle
        self.panel.hide()
        right.addWidget(label('本次任务',16,INK,True))
        self.file = label('未关联 FS',13,BLUE)
        self.file.setWordWrap(True)
        right.addWidget(self.file)
        self.refs = W.QPlainTextEdit()
        self.refs.setReadOnly(True)
        right.addWidget(self.refs,1)
        self.export = button('导出 AI SQL 草稿',self.save_sql)
        self.to_studio = button('在 SQL 工作区编辑',self.edit_sql)
        right.addWidget(self.to_studio)
        right.addWidget(self.export)
        self.to_workbench = button('将草稿带回工作台',self.apply_sql)
        right.addWidget(self.to_workbench)
        right.addWidget(label('知识库维护',15,INK,True))
        right.addWidget(button('生成修改预览',self.propose))
        right.addWidget(button('查询知识库 / 撤销',lambda:host.pages.setCurrentWidget(self.library)))
        self.library = W.QWidget()
        theme.style(self.library, self.theme_source)
        kb = box(self.library,True,(28,20,28,20))
        kb.addWidget(label('知识库   /   本地检索',18,INK,True))
        kb.addWidget(label(str(agent.ROOT)+'    ·    当前命名库  '+host.home,13,MUTED))
        self.query = W.QLineEdit()
        self.query.setPlaceholderText('输入术语、表名或开发规范关键词，按 Enter 搜索')
        self.query.returnPressed.connect(self.search)
        kb.addWidget(self.query)
        self.hits = W.QPlainTextEdit()
        self.hits.setReadOnly(True)
        kb.addWidget(self.hits,2)
        kb.addWidget(label('规则修改记录    ·    双击查看详情',15,INK,True))
        self.changes = W.QListWidget()
        self.changes.itemDoubleClicked.connect(lambda item:W.QMessageBox.information(self,'修改详情',item.toolTip()))
        kb.addWidget(self.changes,1)
        kb.addWidget(button('撤销选中的修改',self.undo))
        self.refresh()
        self.show_chat()

    def refresh(self):
        self.list.clear()
        like = '%'+self.filter.text()+'%'
        for k,title,path,stamp in self.db.execute('SELECT id,title,path,updated FROM chats WHERE title LIKE ? OR path LIKE ? OR history LIKE ? ORDER BY updated DESC,id DESC',(like,like,like)):
            item = W.QListWidgetItem(title.replace('\n',' ')[:15],self.list)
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
        title = self.linked.title if self.linked is not None and self.link_alive() else os.path.basename(self.path)
        self.attachment.setVisible(bool(self.path))
        self.attachment_name.setText(os.path.basename(self.path))
        self.badge.setText(os.path.splitext(self.path)[1].lstrip('.').upper())
        self.attachment.setToolTip(self.path)
        self.file.setText(title or '独立对话 · 全部知识库')
        self.file.setToolTip(self.path)
        self.title.setText('AI 助手'+('   /   '+title if title else ''))
        self.unlink.setVisible(bool(self.path or self.linked is not None))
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
        self.draft.setVisible(bool(self.code))
        self.draft.setText('查看变更对比  →' if self.linked is not None else '在 SQL 工作区查看草稿  →')
        self.export.setEnabled(bool(self.code))
        self.to_studio.setEnabled(bool(self.code))
        self.to_workbench.setEnabled(bool(self.code and self.path))

    def render_history(self,task=None,error=''):
        messages = [('你' if m['role']=='user' else '开发助手',m['content'],m.get('fold',False)) for m in self.history]
        if task:
            messages.append(('你',task.question,False))
        if error:
            messages.append(('未完成',error,False))
        hint = '已关联当前脚本，可以追溯字段、排查问题或修改 SQL' if self.linked is not None else '可以查知识库、分析 FS，或关联工作区的 SQL'
        self.draw_thread(messages,self.steps,task if not error else None,hint,380,self.fill)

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

    def edit_sql(self):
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
                if d.job or d.proposal and d.proposal[1]!=self.code:
                    self.host.feedback('请先处理工作区中已有的任务或建议')
                    return
                studio.tabs.setCurrentWidget(d)
                if not d.proposal:
                    studio.offer(d,self.inputs,self.code,self.review)
                    studio.show_chat()
                studio.results.setCurrentIndex(3)
            else:
                studio.add(self.code,'AI 草稿.sql',dialect=self.inputs[2],context=(self.path,self.version) if self.path else None)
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
            self.host.change(self.path,dict(structure=st,hive=dict(status='draft',sql=self.code),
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
            p,_ = W.QFileDialog.getSaveFileName(self,'导出 AI 草稿（需人工核对）','AI-Hive.sql','SQL (*.sql)')
            if p and p.lower().endswith('.sql'):
                WB.save_text(p,self.code)
        except Exception as exc:
            self.failed(str(exc))

    def search(self):
        q = self.query.text().strip()
        if q:
            self.start(lambda t:agent.search(q,include_scoped=True),self.found)

    def found(self,result):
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
            scope.addItem('仅当前 FS · '+os.path.basename(self.path),os.path.basename(self.path))
        scope.addItem('通用','通用')
        row.addWidget(scope,1)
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
        history = [dict(role=m['role'],content=re.sub(r'```.*?```','',m['content'],flags=re.S)[:2000])
                   for m in self.history[-6:]]
        context = dict(最近对话=history,已有开发规则=agent.development_rules(target)[:80])
        self.toggle.setChecked(True)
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
