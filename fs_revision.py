"""存量改造。模型只读，勾选后才能预览，确认后只更新编辑器。"""
from collections import Counter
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


def validate_inputs(host, old, new, doc):
    if host.batch:
        raise ValueError('请先等待 FS 加工结束。')
    if doc is None or not doc.toPlainText().strip():
        raise ValueError('已完成只读对比。选择原 SQL 后可逐项采纳。')
    if doc.job or doc.proposal:
        raise ValueError('当前脚本有进行中的任务或未处理的建议，请先处理。')
    if doc.context and Path(doc.context[0]).resolve() not in (old.path,new.path):
        raise ValueError('脚本已关联其他 FS，请先核对并选择对应的原 SQL。')
    if doc.path and (not doc.path.is_file() or doc.path.read_bytes()!=doc.disk):
        raise ValueError('原 SQL 文件已被外部修改或移动，请在工作区重新打开。')
    if fs_workbench.find_busy_files([str(old.path)]) or fs_changes.digest(old.path)!=old.version:
        raise ValueError('旧版 FS 被占用或已变化，请关闭 Excel 后重新对比。')
    try:
        host.studio.verify_fs(str(new.path),new.version)
    except ValueError as exc:
        raise ValueError('请在 FS 工作台复核新版 FS。'+str(exc)) from exc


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
    def __init__(self,host,new_path=None,doc=None):
        super().__init__(host)
        self.host = host
        self.studio = host.studio
        self.doc = doc
        self.files = [getattr(doc,'old_fs',None),Path(new_path).resolve() if new_path else None]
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
        head.addWidget(label('只读比较 FS    /    逐项选择    /    核对并应用到编辑器',12,MUTED))
        head.addStretch()
        self.compare_btn = button('重新对比',self.compare,'grid')
        head.addWidget(self.compare_btn)

        source = W.QFrame()
        source.setObjectName('source')
        outer.addWidget(source)
        inputs = box(source,margins=(10,8,10,8),gap=10)
        self.inputs = []
        for i,title in enumerate(('旧版 FS','新版 FS','原 SQL · 编辑器内容','最新 DDL')):
            column = box(None,True,gap=4)
            inputs.addLayout(column,1)
            column.addWidget(label(title,12,MUTED,True))
            pick = button('',symbol=('file','file','terminal','book')[i])
            pick.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Fixed)
            if i<3:
                pick.clicked.connect(lambda _,k=i:self.choose(k))
            else:
                menu = W.QMenu(pick)
                menu.addAction('选择 DDL 文件',lambda:self.choose(3))
                menu.addAction('粘贴或编辑 DDL',self.edit_ddl)
                pick.setMenu(menu)
            column.addWidget(pick)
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
        self.filter.addItems(['全部','新增','删除','修改','改名','调序','待核对','需人工','待选择','已采纳','已跳过','已处理'])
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
        titles = [str(p or '') for p in self.files]
        titles += [str(self.doc.path or self.doc.title) if self.doc and self.doc.toPlainText().strip() else '',
                   '已提供 · 查看或更换' if self.ddl.strip() else '']
        for i,(btn,path) in enumerate(zip(self.inputs,titles)):
            text = (Path(path).name if i<3 else path) if path else (
                '选择旧版 Excel','选择新版 Excel','选择原 SQL','选择或粘贴 DDL')[i]
            btn.setToolTip(path or text)
            btn.setText(btn.fontMetrics().elidedText(text,Qt.ElideMiddle,max(108,btn.width()-62)))
        self.compare_btn.setEnabled(all(self.files))

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.update_inputs()

    def choose(self,index):
        if index==3:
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
        title = ('选择旧版 FS','选择新版 FS','选择原 SQL')[index]
        path,_ = W.QFileDialog.getOpenFileName(self,title,'','Excel (*.xlsx)' if index<2 else 'SQL (*.sql *.hql)')
        if not path:
            return
        path = Path(path).resolve()
        if index<2:
            self.files[index] = path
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

    def edit_ddl(self):
        text,ok = W.QInputDialog.getMultiLineText(self,'核对最新 DDL',
            '粘贴 CREATE TABLE，可包含来源表。应用成功后同步到当前标签的临时 DDL。',self.ddl)
        if ok:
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
        self.summary.setText('选择同一目标模型的旧版和新版 FS')
        self.detail.setPlainText('只对比模型时选择两份 Excel 即可。\n\n需要修改 SQL 时，再选择原脚本和最新目标 DDL。')
        self.tabs.setCurrentIndex(0)
        self.block = ''
        self.reset_preview()
        self.show_item()
        if not all(self.files):
            self.say('支持 .xlsx 格式。两份工作簿均不会被写入。')
            return
        try:
            if self.files[0]==self.files[1]:
                raise ValueError('新旧 FS 不能是同一份文件。')
            self.old,self.new = [fs_delta.read_model(p) for p in self.files]
            self.changes = fs_delta.compare(self.old,self.new)
        except (Exception,SystemExit) as exc:
            self.detail.setPlainText(str(exc))
            self.say('无法对比 · '+str(exc),RED)
            return
        self.original = self.inputs_state()
        if self.changes:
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
            fs_reports.add_row(self.grid,[change.kind,title,''])
            row = self.grid.rowCount()-1
            self.grid.item(row,0).setForeground(QColor(theme.color(
                {'删除':RED,'新增':GREEN,'待核对':ORANGE}.get(change.kind,BLUE))))
        self.snapshot = (self.old.path,self.old.version,self.new.path,self.new.version,self.doc,self.original)
        if self.snapshot==previous:
            self.picks = {k:v for k,v in picks.items() if not v or (not self.block and k not in self.reasons)}
        counts = Counter(c.kind for c in self.changes)
        self.summary.setText(f'{self.new.table}    ·    {len(self.changes)} 项差异      '+
                             '      '.join(f'{k} {n}' for k,n in counts.items()))
        self.reset_preview()
        if self.changes:
            self.grid.setCurrentCell(0,1)
            self.show_item()
            self.say(self.block or '逐项采纳或跳过。预览会核对各写入分支，跳过的改动不会自动补齐。',ORANGE if self.block else MUTED)
        else:
            self.detail.setPlainText('两份 FS 未发现字段或模型规则差异。')
            self.say('没有需要处理的项目。',GREEN)

    def args(self):
        return self.original[0],self.ddl,self.original[2],self.old,self.new,self.changes

    def validate(self):
        if self.inputs_state()!=self.original:
            raise ValueError('脚本、关联或 DDL 已变化，请重新对比。')
        for path,data in self.ddl_files.items():
            if not path.is_file() or path.read_bytes()!=data:
                raise ValueError('DDL 文件已变动或移走，请重新选择 · '+path.name)
        validate_inputs(self.host,self.old,self.new,self.doc)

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
            match = category in ('全部',c.kind,self.state(c))
            if term and term not in f'{c.reason} {c.old} {c.new}'.casefold():
                match = False
            self.grid.setRowHidden(i,not match)
        if self.grid.currentRow()<0 or self.grid.isRowHidden(self.grid.currentRow()):
            self.grid.setCurrentCell(next((i for i in range(len(self.changes)) if not self.grid.isRowHidden(i)),-1),1)
            self.show_item()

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
        reason = self.reasons.get(c.key)
        if reason:
            parts.append(f'<p style="color:{theme.color(ORANGE)}">{escape(reason)}</p>')
        if c.old or c.new:
            parts.append('<table width="100%" cellspacing="1" cellpadding="6"><tr>'
                         '<th>属性</th><th>旧版 FS</th><th>新版 FS</th></tr>')
            for key,title in [('row','Excel 行'),('cn','字段名称'),('tgt','英文名称'),('dtype','数据类型'),
                              ('physical','来源表'),('src_col','来源字段'),('getway','获取方式'),('pk','主键'),
                              ('calc','计算逻辑'),('biz','业务逻辑'),('on','关联条件'),('note','备注')]:
                a,b = value(c.old,key),value(c.new,key)
                if a==b=='—':
                    continue
                bg = theme.color('#f6f9fe' if a==b else '#fff5e3')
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
            self.tabs.setCurrentIndex(2 if errors else 1)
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
        d.context = (str(self.new.path),self.new.version)
        d.old_fs = self.old.path
        self.studio.context_label.setText('关联 FS · '+self.new.path.name)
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
