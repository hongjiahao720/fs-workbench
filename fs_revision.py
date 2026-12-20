"""存量改造。模型只读，勾选后才能预览，确认后只更新编辑器。"""
from html import escape
from pathlib import Path

from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QTextCursor

import fs_changes
import fs_delta
import fs_reports
import fs_theme as theme
import fs_workbench
import studio_patch
import studio_sql
from fs_assistant_ui import SqlComparison
from fs_ui import BLUE, GREEN, INK, MUTED, ORANGE, RED, box, button, label


def validate_inputs(host, current, doc):
    if host.batch:
        raise ValueError('请先等待 FS 加工结束。')
    if doc is None or not doc.toPlainText().strip():
        raise ValueError('请粘贴中台 SQL 或打开脚本。')
    if doc.job or doc.proposal:
        raise ValueError('当前脚本有进行中的任务或未处理的建议，请先处理。')
    if doc.context and Path(doc.context[0]).resolve()!=current.path:
        raise ValueError('脚本已关联其他 FS，请先核对并选择对应的原 SQL。')
    if doc.path and (not doc.path.is_file() or doc.path.read_bytes()!=doc.disk):
        raise ValueError('原 SQL 文件已被外部修改或移动，请在工作区重新打开。')
    if fs_workbench.find_busy_files([str(current.path)]) or fs_changes.digest(current.path)!=current.version:
        raise ValueError('当前 FS 已变化或被占用，请关闭 Excel 后重新核对。')


def check_candidate(source,candidate,ddl,dialect):
    """与原脚本逐项比较，投影以外的步骤和条件必须保持一致。"""
    before = studio_sql.check(source,ddl,dialect)
    after = studio_sql.check(candidate,ddl,dialect)
    errors = list(after.errors)
    def fixed(report):
        return {k:v for k,v in report.steps.items() if k[0]!='投影'}
    if (before.clauses!=after.clauses or before.tables!=after.tables or fixed(before)!=fixed(after)):
        errors.append('检测到投影以外的关联、条件、来源或加工步骤变化，已停止应用。')
    return after,errors


class RevisionDialog(W.QDialog):
    def __init__(self,host,fs_path=None,doc=None):
        super().__init__(host)
        self.host = host
        self.studio = host.studio
        self.doc = doc
        self.fs_path = Path(fs_path).resolve() if fs_path else None
        self.ddl = doc.ddl if doc else ''
        self.ddl_files = {}
        self.changes = []
        self.picks = {}
        self.reasons = {}
        self.candidate = None
        self.diff = None
        self.setWindowTitle('存量模型改造 · FS Workbench')
        self.setWindowFlags(self.windowFlags() | Qt.WindowMaximizeButtonHint)
        self.setMinimumSize(890,540)
        screen = host.screen().availableGeometry()
        self.resize(min(1260,screen.width()-38),min(785,screen.height()-72))
        theme.style(self, """
            QDialog {background:white;}
            QFrame#source {border:1px solid #dee6f2;background:#f6f9fe;border-radius:9px;}
            QPushButton {font-size:13px;padding:5px 9px;}
            QPushButton#primary {padding:7px 13px;}
            QTableWidget {border:1px solid #dee6f2;alternate-background-color:#f8fafc;}
            QTableWidget::item {font-size:13px;padding:3px 5px;}
            QTableWidget::item:selected {background:#deebff;color:#144fba;}
            QTabBar::tab {font-size:14px;padding:8px 10px;margin-right:2px;}
            QTextBrowser {border:1px solid #dee6f2;background:white;padding:9px;}
        """)
        outer = box(self,True,(17,14,17,14),10)
        head = box(None)
        outer.addLayout(head)
        head.addWidget(label('存量模型改造',19,INK,True))
        head.addWidget(label('读取当前 FS 标记    /    对照中台 SQL    /    按 DDL 核对写入',12,MUTED))
        head.addStretch()
        self.compare_btn = button('重新核对',self.compare,'grid')
        head.addWidget(self.compare_btn)

        source = W.QFrame()
        source.setObjectName('source')
        outer.addWidget(source)
        inputs = box(source,margins=(10,8,10,8),gap=10)
        self.inputs = []
        for i,title in enumerate(('当前 FS · 从 ECM 下载','现有 SQL · 从中台复制或打开文件','目标表 DDL · 应用前手动提供')):
            column = box(None,True,gap=4)
            inputs.addLayout(column,1)
            column.addWidget(label(title,12,MUTED,True))
            row = box(None,gap=5)
            column.addLayout(row)
            pick = button('',symbol=('file','terminal','book')[i])
            pick.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Fixed)
            pick.clicked.connect(lambda _,k=i:self.choose(k))
            row.addWidget(pick,1)
            if i==1:
                row.addWidget(button('粘贴 SQL',self.paste_sql))
            if i==2:
                self.paste_ddl = button('粘贴 DDL',self.edit_ddl)
                row.addWidget(self.paste_ddl)
            self.inputs.append(pick)

        self.summary = label('',13,INK,True)
        outer.addWidget(self.summary)
        split = W.QSplitter()
        split.setChildrenCollapsible(False)
        split.setHandleWidth(4)
        outer.addWidget(split,1)
        group = W.QWidget()
        left = box(group,True,(0,0,7,0),6)
        split.addWidget(group)
        group.setMinimumWidth(305)
        filters = box(None,gap=4)
        left.addLayout(filters)
        self.search = W.QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText('查找字段、来源或原因')
        self.search.textChanged.connect(self.filter_rows)
        filters.addWidget(self.search,1)
        self.filter = W.QComboBox()
        self.filter.addItems(['全部','有标记','无标记','新增','修改','调序','待核对','需人工','待选择','已采纳','已跳过','已处理'])
        self.filter.currentIndexChanged.connect(self.filter_rows)
        filters.addWidget(self.filter)
        self.grid = fs_reports.table(['变更','字段','处理'])
        self.grid.horizontalHeader().setStretchLastSection(False)
        self.grid.horizontalHeader().setSectionResizeMode(1,W.QHeaderView.Stretch)
        self.grid.setColumnWidth(0,76)
        self.grid.setColumnWidth(2,79)
        self.grid.verticalHeader().setDefaultSectionSize(41)
        self.grid.currentCellChanged.connect(self.show_item)
        self.grid.cellDoubleClicked.connect(self.toggle_item)
        left.addWidget(self.grid,1)
        actions = box(None,gap=5)
        left.addLayout(actions)
        self.take = button('采纳此项',lambda:self.pick(True))
        self.take.setObjectName('primary')
        self.skip = button('跳过此项',lambda:self.pick(False))
        self.reset = button('清除选择',self.clear_picks,flat=True)
        for b in (self.take,self.skip,self.reset):
            actions.addWidget(b)
        actions.addStretch()
        self.tabs = W.QTabWidget()
        self.tabs.setMinimumWidth(325)
        split.addWidget(self.tabs)
        self.detail = W.QTextBrowser()
        self.detail.setOpenLinks(False)
        self.tabs.addTab(self.detail,'字段详情')
        self.preview_page = W.QWidget()
        self.diff_layout = box(self.preview_page,True,(0,5,0,0),4)
        self.placeholder = label('采纳需要修改的字段，再点「预览 SQL」。',14,MUTED)
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.placeholder.setWordWrap(True)
        self.diff_layout.addWidget(self.placeholder)
        self.tabs.addTab(self.preview_page,'SQL 差异')
        self.report = W.QTextBrowser()
        self.tabs.addTab(self.report,'写入核对')
        self.rules = W.QTextBrowser()
        self.tabs.addTab(self.rules,'关联与过滤')
        self.tabs.currentChanged.connect(self.show_rules)
        split.setSizes([408,808])
        split.setStretchFactor(1,1)
        self.note = label('',13,MUTED)
        self.note.setTextFormat(Qt.PlainText)
        self.note.setWordWrap(True)
        self.note.setMaximumHeight(52)
        outer.addWidget(self.note)
        bottom = box(None,gap=7)
        outer.addLayout(bottom)
        self.count = label('',13,BLUE,True)
        bottom.addWidget(self.count,1)
        bottom.addWidget(button('关闭',self.reject))
        self.preview_btn = button('预览 SQL',self.preview,'terminal')
        self.apply_btn = button('应用到编辑器',self.apply)
        self.apply_btn.setObjectName('primary')
        for b in (self.preview_btn,self.apply_btn):
            bottom.addWidget(b)
        for b in self.findChildren(W.QPushButton):
            b.setAutoDefault(False)
        self.compare()

    def say(self,text,color=MUTED):
        self.note.setText(text)
        self.note.setToolTip(text)
        theme.style(self.note,f'color:{color};font-size:13px;')

    def update_inputs(self):
        has_sql = self.doc and self.doc.toPlainText().strip()
        titles = [str(self.fs_path or ''),str(self.doc.path or self.doc.title) if has_sql else '',
                  '已提供 · 更换文件' if self.ddl.strip() else '']
        self.paste_ddl.setText('编辑 DDL' if self.ddl.strip() else '粘贴 DDL')
        for i,(btn,path) in enumerate(zip(self.inputs,titles)):
            text = (Path(path).name if i<2 else path) if path else (
                '选择当前 FS','打开 SQL 文件','打开 DDL 文件')[i]
            btn.setToolTip(path or text)
            btn.setText(btn.fontMetrics().elidedText(text,Qt.ElideMiddle,max(108,btn.width()-62)))
        self.compare_btn.setEnabled(bool(self.fs_path))

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.update_inputs()

    def choose(self,index):
        if index==2:
            from studio_ui import read_file
            paths,_ = W.QFileDialog.getOpenFileNames(self,'选择最新目标表和需要核对的来源表 DDL','','DDL (*.sql *.ddl *.txt)')
            if paths:
                try:
                    inputs = {Path(p):read_file(Path(p)) for p in paths}
                    self.ddl = '\n;\n'.join(row[1] for row in inputs.values())
                    self.ddl_files = {p:row[0] for p,row in inputs.items()}
                    self.compare()
                except (OSError,ValueError) as exc:
                    self.say('读取 DDL 失败 · '+str(exc),RED)
            return
        title = ('选择从 ECM 下载的当前 FS','选择中台原 SQL')[index]
        path,_ = W.QFileDialog.getOpenFileName(self,title,'','Excel (*.xlsx)' if index==0 else 'SQL (*.sql *.hql)')
        if not path:
            return
        path = Path(path).resolve()
        if index==0:
            self.fs_path = path
        else:
            self.studio.open_paths([path])
            if self.studio.doc().path!=path:
                return
            if self.doc is not self.studio.doc():
                if not self.ddl.strip() or (self.doc and self.doc.toPlainText().strip()):
                    self.ddl = self.studio.doc().ddl
                    self.ddl_files.clear()
                self.doc = self.studio.doc()
        self.compare()

    def input_text(self,title,hint,initial=''):
        dialog = W.QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(min(self.width()-72,880),min(self.height()-64,550))
        layout = box(dialog,True,(14,14,14,14))
        layout.addWidget(label(hint,13,MUTED))
        editor = W.QPlainTextEdit()
        editor.setPlainText(initial)
        editor.setLineWrapMode(W.QPlainTextEdit.NoWrap)
        editor.setPlaceholderText('在此按 Ctrl+V 粘贴')
        layout.addWidget(editor,1)
        actions = box(None)
        layout.addLayout(actions)
        actions.addStretch()
        actions.addWidget(button('取消',dialog.reject))
        actions.addWidget(button('确认',dialog.accept))
        editor.setFocus()
        text = editor.toPlainText() if dialog.exec()==W.QDialog.Accepted else None
        dialog.deleteLater()
        return text

    def paste_sql(self):
        sql = self.input_text('粘贴中台 SQL','请粘贴完整脚本。确认后会新建未保存的 SQL 标签，不覆盖已有脚本。')
        if sql and sql.strip():
            self.doc = self.studio.add(text=sql)
            self.compare()

    def edit_ddl(self):
        text = self.input_text('粘贴或编辑 DDL','请提供最新目标表 CREATE TABLE，可附来源表。应用成功后同步到当前脚本的临时 DDL。',self.ddl)
        if text is not None:
            self.ddl = text
            self.ddl_files.clear()
            self.compare()

    def inputs_state(self):
        d = self.doc
        return (d.toPlainText(),d.ddl,d.dialect,d.context,d.path) if d else None

    def compare(self):
        self.update_inputs()
        previous = getattr(self,'snapshot',None)
        picks = self.picks.copy()
        self.snapshot = None
        self.picks.clear()
        self.reasons.clear()
        self.changes = []
        self.grid.setRowCount(0)
        self.search.clear()
        self.filter.setCurrentIndex(0)
        self.current = None
        self.original = None
        self.rules.clear()
        self.summary.setText('选择一份当前 FS 即可查看 ITBP 标记')
        self.detail.setPlainText('1. 选择从 ECM 下载的当前 FS，查看标色、删除线、批注和备注。\n\n2. 粘贴中台 SQL，同时核对未标记字段。\n\n3. 手动补充目标 DDL，逐项预览并确认后，只更新编辑器。')
        self.tabs.setCurrentIndex(0)
        self.block = ''
        self.reset_preview()
        self.show_item()
        if not self.fs_path:
            self.say('只读解析本地 .xlsx 文件，不会修改 Excel、ECM 或中台。')
            return
        try:
            self.current = fs_delta.read_model(self.fs_path)
        except (Exception,SystemExit) as exc:
            self.detail.setPlainText(str(exc))
            self.say('无法读取当前 FS · '+str(exc),RED)
            return
        self.original = self.inputs_state()
        has_sql = self.original and self.original[0].strip()
        changes = []
        if has_sql:
            try:
                changes = studio_patch.compare_current(self.original[0],self.ddl,self.original[2],self.current)
            except (Exception,SystemExit) as exc:
                self.block = '仅展示 FS 标记。SQL 未完成核对 · '+str(exc)
        else:
            self.block = '可先查看 FS 标记。粘贴中台 SQL 后会同时核对没有标记的字段。'
        self.changes = fs_delta.mark_changes(self.current,changes)
        if self.changes and not self.block:
            try:
                self.validate()
                self.reasons = studio_patch.review(*self.args())
            except (Exception,SystemExit) as exc:
                self.block = str(exc)
        for change in self.changes:
            if change.manual:
                self.reasons.setdefault(change.key,'需人工核对，保留原脚本。')
            field = change.new or change.old or {}
            title = '  ·  '.join(x for x in (field.get('cn'),field.get('tgt')) if x) or '模型规则'
            if field.get('marks'):
                title = '★ '+title
            fs_reports.add_row(self.grid,[change.kind,title,''])
            row = self.grid.rowCount()-1
            self.grid.item(row,0).setForeground(QColor(theme.color(
                {'删除':RED,'新增':GREEN,'待核对':ORANGE}.get(change.kind,BLUE))))
        self.snapshot = (self.current.path,self.current.version,self.doc,self.original)
        if self.snapshot==previous:
            self.picks = {k:v for k,v in picks.items() if not v or (not self.block and k not in self.reasons)}
        marked = sum(bool((c.new or {}).get('marks')) for c in self.changes)
        self.summary.setText(f'{self.current.table}    ·    {len(self.current.fields)} 个 FS 字段    ·    {len(self.changes)} 项核对    ·    ★ 标记 {marked}')
        self.reset_preview()
        if self.changes:
            self.grid.setCurrentCell(0,1)
            self.show_item()
            self.say(self.block or '★ 表示 FS 有标记，颜色不代表操作。仅 SQL 中存在的列需人工核对，不会自动删除。',ORANGE if self.block else MUTED)
        elif self.block:
            self.detail.setPlainText('没有可单独列出的 FS 标记。\n\n'+self.block)
            self.say(self.block,ORANGE if has_sql else MUTED)
        else:
            self.detail.setPlainText('未发现需要核对的字段差异或标记。仍需人工核对过滤、关联和业务口径。')
            self.say('已对照当前 FS 与中台 SQL。',GREEN)

    def args(self):
        return self.original[0],self.ddl,self.original[2],self.current,self.changes

    def validate(self):
        if self.inputs_state()!=self.original:
            raise ValueError('脚本、关联或 DDL 已变化，请重新对比。')
        for path,data in self.ddl_files.items():
            if not path.is_file() or path.read_bytes()!=data:
                raise ValueError('DDL 文件已变动或移走，请重新选择 · '+path.name)
        validate_inputs(self.host,self.current,self.doc)

    def state(self,c):
        if c.key in self.picks:
            return '已采纳' if self.picks[c.key] else '已跳过'
        if self.reasons.get(c.key,'').startswith('已处理'):
            return '已处理'
        return '需人工' if c.key in self.reasons else '待选择'

    def filter_rows(self):
        term = self.search.text().strip().casefold()
        category = self.filter.currentText()
        for i,c in enumerate(self.changes):
            mark = '有标记' if (c.new or {}).get('marks') else '无标记'
            match = category in ('全部',mark,c.kind,self.state(c))
            if term and term not in f'{c.reason} {c.old} {c.new}'.casefold():
                match = False
            self.grid.setRowHidden(i,not match)
        if self.grid.currentRow()<0 or self.grid.isRowHidden(self.grid.currentRow()):
            self.grid.setCurrentCell(next((i for i in range(len(self.changes)) if not self.grid.isRowHidden(i)),-1),1)
            self.show_item()

    def show_rules(self):
        if self.tabs.currentWidget() is not self.rules or self.rules.toPlainText():
            return
        lines = ['当前 FS · 来源、关联及过滤说明']
        lines.extend(self.current.notes if self.current else ['请先选择当前 FS。'])
        lines.extend(['','中台 SQL · 全部语句中识别到的条件，请人工核对'])
        if self.original and self.original[0].strip():
            try:
                report = studio_sql.check(self.original[0],self.ddl,self.original[2])
                clauses = [c for c in report.clauses.elements() if not c.startswith('写入 ')]
                lines.extend(clauses or ['未提取到条件，请查看原 SQL。'])
                lines.extend(report.errors)
            except Exception as exc:
                lines.append('无法提取，请查看原 SQL。'+str(exc))
        else:
            lines.append('请粘贴中台 SQL 或打开文件。')
        self.rules.setPlainText('\n'.join(lines))

    def show_item(self):
        row = self.grid.currentRow()
        c = self.changes[row] if 0<=row<len(self.changes) else None
        self.take.setEnabled(bool(c and not self.block and c.key not in self.reasons))
        self.skip.setEnabled(c is not None)
        if not c:
            if self.changes:
                self.detail.setPlainText('当前筛选没有匹配项。')
            return
        self.tabs.setCurrentIndex(0)
        self.take.setText('撤销采纳' if self.picks.get(c.key) else '采纳此项')
        self.skip.setText('撤销跳过' if self.picks.get(c.key) is False else '跳过此项')
        def value(field,k):
            return str((field or {}).get(k) or '—')
        parts = [f'<h3>{escape(c.kind)}　{escape(self.grid.item(row,1).text())}</h3>',
                 '<p>'+escape(c.reason).replace('\n','<br>')+'</p>']
        marks = (c.new or {}).get('marks',[])
        if marks:
            parts.append('<p><b>★ FS 标记</b>　'+escape(' · '.join(marks))+'</p>')
        reason = self.reasons.get(c.key)
        if reason and reason!=c.reason:
            parts.append(f'<p style="color:{theme.color(ORANGE)}">{escape(reason)}</p>')
        if c.old or c.new:
            parts.append('<table width="100%" cellspacing="1" cellpadding="6"><tr>'
                         '<th>属性</th><th>中台 SQL</th><th>当前 FS</th></tr>')
            for key,title in [('row','Excel 行'),('cn','字段名称'),('tgt','英文名称'),('dtype','数据类型'),
                              ('physical','来源表'),('alias','别名'),('src_col','来源字段'),('getway','获取方式'),('pk','主键'),
                              ('calc','计算逻辑'),('biz','业务逻辑'),('on','关联条件'),('note','备注')]:
                a,b = value(c.old,key),value(c.new,key)
                if a==b=='—':
                    continue
                changed = '—' not in (a,b) and a.casefold()!=b.casefold()
                if key=='physical' and a.casefold().endswith('.'+b.casefold()):
                    changed = False
                bg = theme.color('#fff5e3' if changed else '#f6f9fe')
                parts.append(f'<tr bgcolor="{bg}"><td>{title}</td><td>{escape(a)}</td><td>{escape(b)}</td></tr>')
            parts.append('</table>')
        self.detail.setHtml(''.join(parts))

    def toggle_item(self):
        if self.take.isEnabled():
            self.pick(True)

    def pick(self,accept):
        row = self.grid.currentRow()
        if row<0 or (accept and not self.take.isEnabled()):
            return
        key = self.changes[row].key
        if self.picks.get(key) is accept:
            del self.picks[key]
        else:
            self.picks[key] = accept
        self.reset_preview()
        self.filter_rows()
        self.show_item()

    def clear_picks(self):
        self.picks.clear()
        self.reset_preview()
        self.filter_rows()
        self.show_item()

    def selected(self):
        return {k for k,v in self.picks.items() if v}

    def reset_preview(self):
        self.candidate = None
        self.apply_btn.setEnabled(False)
        self.report.clear()
        if self.diff:
            self.diff_layout.removeWidget(self.diff)
            self.diff.deleteLater()
            self.diff = None
        self.placeholder.show()
        self.reset.setEnabled(bool(self.picks))
        for i,c in enumerate(self.changes):
            item = self.grid.item(i,2)
            state = self.state(c)
            item.setText(state)
            item.setForeground(QColor(theme.color({'已采纳':GREEN,'需人工':ORANGE}.get(state,MUTED))))
            item.setToolTip(self.reasons.get(c.key,state))
        n = len(self.selected())
        self.count.setText(f'已采纳 {n}    已跳过 {len(self.picks)-n}    未选择 {len(self.changes)-len(self.picks)}')
        self.preview_btn.setEnabled(n>0 and not self.block)
        if self.changes:
            self.say(self.block or '修改选择后请重新预览。仅应用已采纳项，原文件保持不变。')

    def preview(self):
        self.reset_preview()
        try:
            self.validate()
            text,notes,errors = studio_patch.preview(*self.args(),self.selected())
            report,extra = check_candidate(self.original[0],text,self.ddl,self.original[2])
            errors = list(errors)+extra
            if not errors:
                try:
                    self.studio.verify_fs(str(self.current.path),self.current.version)
                except (Exception,SystemExit) as exc:
                    errors.append('请在 FS 工作台复核当前 FS。'+str(exc))
            if text==self.original[0]:
                errors.append('没有可应用的 SQL 变化。')
            self.diff = SqlComparison(self.original[0],text)
            self.placeholder.hide()
            self.diff_layout.addWidget(self.diff)
            lines = ['禁止应用' if errors else '静态检查通过，未执行 SQL',*errors,*notes]
            pending = [f'{self.state(c)} · {c.kind} · {self.grid.item(i,1).text()} · {c.reason}'
                       for i,c in enumerate(self.changes) if not self.picks.get(c.key) and self.state(c)!='已处理']
            if pending:
                lines.extend(['','未应用的变更，请单独核对',*pending])
            lines.extend(['','逐分支输出核对（含中间语句）　·　SQL 输出 → 目标列'])
            lines.extend(f'{branch}   第 {pos} 列    {name} → {expected}' for branch,pos,name,expected,_ in report.columns)
            lines.extend(['',report.summary()])
            self.report.setPlainText('\n'.join(lines))
            self.tabs.setCurrentIndex(2 if errors and self.ddl.strip() else 1)
            if errors:
                self.say('未通过核对 · '+str(errors[0]),RED)
                return
            self.candidate = text
            reminder = f'另有 {len(pending)} 项未应用，请查看「写入核对」。' if pending else ''
            self.say(f'增加 {self.diff.added} 行，移除 {self.diff.removed} 行。{reminder}仅更新编辑器，Ctrl+Z 可撤销，文件需手动保存。',ORANGE if pending else GREEN)
            self.apply_btn.setEnabled(True)
        except (Exception,SystemExit) as exc:
            self.say('无法预览 · '+str(exc),RED)

    def apply(self):
        if self.candidate is None:
            return
        try:
            self.validate()
            self.studio.verify_fs(str(self.current.path),self.current.version)
            text,_ = studio_patch.build(*self.args(),self.selected())
            if text!=self.candidate:
                raise ValueError('预览与本次结果不同，请重新对比。')
            _,errors = check_candidate(self.original[0],text,self.ddl,self.original[2])
            if errors:
                raise ValueError(errors[0])
        except (Exception,SystemExit) as exc:
            self.reset_preview()
            self.say('已停止应用 · '+str(exc),RED)
            return
        d = self.doc
        self.studio.tabs.setCurrentWidget(d)
        self.host.pages.setCurrentWidget(self.studio)
        d.context = (str(self.current.path),self.current.version)
        self.studio.context_label.setText('关联 FS · '+self.current.path.name)
        if self.ddl!=d.ddl:
            self.studio.ddl.setPlainText(self.ddl)
        d.folding.unfold_all()
        cursor = d.textCursor()
        cursor.beginEditBlock()
        cursor.select(QTextCursor.Document)
        cursor.insertText(text)
        cursor.endEditBlock()
        self.studio.inspect()
        self.host.feedback(f'已应用 {len(self.selected())} 项到编辑器，未写入文件。Ctrl+Z 可撤销，保存前请核对最新检查结果。')
        self.accept()
