"""SQL 工作区的本地文件和结构导航，只读取当前标签及其检查结果。"""
from pathlib import Path

from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QTextCursor, QTextDocument

import fs_catalog
import fs_theme as theme
import studio_sql
from fs_ui import box, label, button, icon, MUTED, INK, BLUE


class Resources(W.QFrame):
    def __init__(self,studio):
        super().__init__()
        self.studio = studio
        self.setObjectName('resources')
        self.setMinimumWidth(162)
        self.setMaximumWidth(540)
        theme.style(self, """
            QFrame#resources {background:#f6f9fe;}
            QTreeWidget {border:0;background:transparent;outline:0;}
            QTreeWidget::item {height:29px;padding:0 3px;border-radius:4px;}
            QTreeWidget::item:selected {color:#144fba;background:#dbeafe;}
            QTreeWidget::item:hover {background:#e9f1ff;color:#1654d1;}
            QTreeWidget#schema {font:13px Consolas,"Microsoft YaHei UI";}
            QLineEdit {font-size:13px;padding:5px;}
        """)
        layout = box(self,True,(10,6,8,8),6)
        header = box(None,gap=2)
        layout.addLayout(header)
        header.addWidget(label('项目资源',14,INK,True),1)
        for key,title,fn in [('folder','打开 SQL',studio.open_files),('add','新建 SQL',lambda:studio.add())]:
            btn = button('',fn,key,True,MUTED)
            btn.setToolTip(title)
            btn.setAccessibleName(title)
            header.addWidget(btn)
        self.search = W.QLineEdit()
        self.search.setPlaceholderText('搜索文件、表或字段')
        self.search.addAction(icon('search',MUTED),W.QLineEdit.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.recent = button('最近打开  ',flat=True)
        self.recent.setMenu(studio.workspace.recent_menu(self.recent))
        layout.addWidget(self.recent)
        panes = W.QSplitter(Qt.Vertical)
        panes.setChildrenCollapsible(False)
        panes.setHandleWidth(3)
        layout.addWidget(panes,1)
        self.files = W.QTreeWidget()
        panes.addWidget(self.files)
        bottom = W.QWidget()
        panes.addWidget(bottom)
        lower = box(bottom,True,(0,6,0,0),4)
        structure = box(None,gap=2)
        lower.addLayout(structure)
        structure.addWidget(label('表结构',14,INK,True),1)
        structure.addWidget(button('查看 DDL',lambda:studio.show_result(2),flat=True,color=BLUE))
        self.schema = W.QTreeWidget()
        self.schema.setObjectName('schema')
        lower.addWidget(self.schema,1)
        self.hint = label('',12,MUTED)
        self.hint.setWordWrap(True)
        lower.addWidget(self.hint)
        panes.setSizes([180,420])
        for tree in self.files,self.schema:
            tree.setHeaderHidden(True)
            tree.setIndentation(14)
            tree.setUniformRowHeights(True)
            tree.setExpandsOnDoubleClick(False)
            tree.itemClicked.connect(self.navigate)
            tree.itemActivated.connect(self.navigate)
        self.timer = QTimer(self,singleShot=True,interval=350)
        self.timer.timeout.connect(self.refresh)
        self.search.textChanged.connect(self.filter)

    def item(self,parent,name,target,tip='',symbol=None):
        node = W.QTreeWidgetItem(parent,[name])
        node.setData(0,Qt.UserRole,target)
        node.setToolTip(0,tip or name)
        if symbol:
            node.setIcon(0,icon(symbol,theme.color(BLUE)))
        return node

    def schedule(self):
        self.schema.clear()
        self.timer.start()

    def refresh(self):
        self.timer.stop()
        s = self.studio
        d = s.doc()
        self.files.clear()
        self.schema.clear()
        if d is None:
            return
        for i in range(s.tabs.count()):
            doc = s.tabs.widget(i)
            node = self.item(self.files,doc.title,('editor',i),str(doc.path or doc.title),'terminal')
            if doc.context:
                path = doc.context[0]
                self.item(node,Path(path).name,('fs',i),str(path),'file')
            if doc.ddl.strip():
                self.item(node,'表结构 DDL',('ddl',i),'查看此脚本的 DDL','book')
            if doc==d:
                node.setExpanded(True)
                self.files.setCurrentItem(node)

        # 导入的 DDL 和脚本内建表定义沿用检查器的解析方式，不从 SQL 列名猜测类型。
        hints = []
        for kind,text in [('ddl',d.ddl),('editor',d.toPlainText() if d.check_report else '')]:
            if not text.strip():
                continue
            try:
                statements = studio_sql.parse(text,d.dialect)
            except (ValueError,studio_sql.sqlglot.errors.SqlglotError):
                hints.append(('DDL' if kind=='ddl' else 'SQL')+' 解析未通过')
                continue
            for stmt in statements:
                info = fs_catalog.schema(stmt)
                if info:
                    name,(cols,parts,detail) = info
                    self.table(name,cols,parts,detail,kind,studio_sql.line(stmt),'表结构 DDL' if kind=='ddl' else '当前 SQL')
        if d.check_report:
            for name,meta in d.check_report.structures.items():
                self.table(name,meta['列'],meta['分区'],meta['字段详情'],'catalog',0,meta['来源'])
            for name,why in d.check_report.missing.items():
                self.item(self.schema,name+'  ·  缺结构',('source',name),name+' · '+why,'info')
        if not self.schema.topLevelItemCount() and not hints:
            hints.append('补充 DDL 或按 Ctrl + Enter 检查当前脚本后查看表和字段。')
        self.hint.setText(' · '.join(hints))
        self.hint.setVisible(bool(hints))
        self.filter()

    def table(self,name,cols,parts,detail,kind,line,source):
        node = self.item(self.schema,name,(kind,line,name,''),name+' · '+source,'book')
        details = {s.split()[0].strip('\x60').lower():s for s in detail if s.strip()}
        for field in cols+parts:
            text = details.get(field,field)
            description = text.split(maxsplit=1)
            suffix = '分区' if field in parts else description[1].split()[0].lower() if len(description)>1 else ''
            self.item(node,field+'   '+suffix,(kind,line,name,field),text)
        node.setExpanded(self.schema.topLevelItemCount()==1)

    def filter(self):
        q = self.search.text().strip().casefold()
        for tree in self.files,self.schema:
            for i in range(tree.topLevelItemCount()):
                node = tree.topLevelItem(i)
                match = q in node.text(0).casefold()
                child_match = False
                for j in range(node.childCount()):
                    child = node.child(j)
                    visible = match or q in child.text(0).casefold()
                    child.setHidden(not visible)
                    child_match |= visible
                node.setHidden(not (match or child_match))
                if q and child_match:
                    node.setExpanded(True)

    def navigate(self,item,column):
        s = self.studio
        kind,*target = item.data(0,Qt.UserRole)
        if len(target)==1:
            if kind=='source':
                self.seek(s.doc(),target[0].split('.')[-1])
                return
            doc = s.tabs.widget(target[0])
            s.tabs.setCurrentWidget(doc)
            if kind=='fs':
                if s.host.batch:
                    s.host.feedback('请等待当前加工完成后再切换文件')
                elif not Path(doc.context[0]).is_file():
                    s.host.feedback('关联的 FS 文件已移动或删除')
                else:
                    s.host.add_paths([doc.context[0]])
                    s.host.pages.setCurrentIndex(0)
            elif kind=='ddl':
                s.show_result(2)
                s.ddl.setFocus()
            else:
                doc.setFocus()
            return
        line,name,field = target
        if kind=='catalog':
            s.show_result(4)
            view = s.catalog
        elif kind=='ddl':
            s.show_result(2)
            view = s.ddl
        else:
            view = s.doc()
        view.moveCursor(QTextCursor.Start)
        if line:
            view.setTextCursor(QTextCursor(view.document().findBlockByNumber(line-1)))
        self.seek(view,name if kind=='catalog' else name.split('.')[-1])
        if field:
            self.seek(view,field)

    def seek(self,view,token):
        if not view.find(token,QTextDocument.FindWholeWords):
            view.moveCursor(QTextCursor.Start)
            if not view.find(token,QTextDocument.FindWholeWords):
                self.studio.host.feedback('未找到 '+token)
                return
        view.centerCursor()
        view.setFocus()
