"""离线知识库阅读、目录与工作区入口。文档只读，收藏保存在本机偏好。"""
import os
import re
from itertools import islice
from pathlib import Path

from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt, QUrl, QPoint
from PySide6.QtGui import (QColor, QShortcut, QTextCursor, QTextDocument,
                           QTextFormat)

import fs_agent as agent
import fs_theme as theme
from fs_ui import BLUE, INK, MUTED, box, button, icon, label


class Reader(W.QTextBrowser):
    def loadResource(self, kind, url):
        # 只展示本地正文，不随文档加载网络图片或其他外部资源。
        return None


class Library(W.QSplitter):
    def __init__(self, assistant):
        super().__init__()
        self.assistant = a = assistant
        self.host = a.host
        self.store = self.host.appearance
        self.root = agent.ROOT.resolve()
        self.setHandleWidth(2)
        self.setChildrenCollapsible(False)
        theme.style(self, """
            QFrame#kbSide {background:#f6f9fe;}
            QFrame#kbCenter,QFrame#kbRight {background:white;}
            QTreeWidget {border:0;background:transparent;outline:0;font-size:13px;}
            QTreeWidget::item {height:32px;padding-left:2px;border-radius:5px;}
            QTreeWidget::item:hover {background:#e9f1ff;}
            QTreeWidget::item:selected,QListWidget::item:selected {background:#dbeafe;color:#144fba;}
            QTextBrowser {background:white;color:#17233c;font:15px "Microsoft YaHei UI";
                          border:0;border-top:1px solid #dee6f2;selection-background-color:#2563eb;selection-color:white;}
            QPushButton {padding:5px 8px;font-size:13px;}
            QTabBar::tab {font-size:14px;padding:10px 6px;margin-right:5px;}
            QListWidget {font-size:13px;}
            QListWidget::item {padding:6px;}
        """)
        left, mid, right = [W.QFrame() for _ in range(3)]
        for pane, name in zip((left,mid,right), ('kbSide','kbCenter','kbRight')):
            pane.setObjectName(name)
            self.addWidget(pane)
        side = box(left, True, (12,11,12,12), 8)
        top = box(None, gap=3)
        side.addLayout(top)
        top.addWidget(label('知识库',17,INK,True),1)
        self.home_button = home = button('', self.home, 'book', True, BLUE)
        home.setToolTip('返回知识库总索引')
        top.addWidget(home)
        more = button('更多', flat=True)
        top.addWidget(more)
        menu = W.QMenu(more)
        more.setMenu(menu)
        menu.addAction('刷新本地目录', self.refresh)
        menu.addAction('打开命名词库', lambda:os.startfile(self.host.home))
        self.index_action = menu.addAction('打开总索引原文', lambda:os.startfile(self.root/'INDEX.md'))
        menu.addSeparator()
        menu.addAction('查看开发规则', self.rules)
        menu.addAction('修改记录与撤销', self.history)
        a.query = W.QLineEdit()
        a.query.addAction(icon('search', MUTED), W.QLineEdit.LeadingPosition)
        a.query.setClearButtonEnabled(True)
        a.query.setPlaceholderText('全文检索   Ctrl+K')
        a.query.setToolTip('输入表名、字段或规范关键词，按 Enter 搜索')
        a.query.returnPressed.connect(self.search)
        QShortcut('Ctrl+K', self, context=Qt.WidgetWithChildrenShortcut, activated=a.query.setFocus)
        side.addWidget(a.query)
        a.history_search = W.QCheckBox('包含归档及待裁决资料')
        a.history_search.setToolTip('历史与未决资料仅限本地查阅，不自动引用')
        side.addWidget(a.history_search)
        links = box(None, gap=4)
        side.addLayout(links)
        for title, key in [('我的收藏','stars'), ('最近阅读','recent')]:
            btn = button(title, flat=True)
            popup = W.QMenu(btn)
            btn.setMenu(popup)
            popup.aboutToShow.connect(lambda p=popup,k=key:self.shortcuts(p,k))
            links.addWidget(btn)
        self.total = label('',13,MUTED)
        side.addWidget(self.total)
        self.tree = W.QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(15)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tree.itemActivated.connect(self.visit)
        self.tree.itemClicked.connect(self.visit)
        side.addWidget(self.tree,1)
        directory = button('打开知识库目录',lambda:os.startfile(self.root),'folder')
        directory.setToolTip(str(self.root))
        side.addWidget(directory)

        center = box(mid,True, gap=0)
        nav = box(None, margins=(14,9,12,9), gap=5)
        center.addLayout(nav)
        self.crumb = label('',13,MUTED)
        self.crumb.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        nav.addWidget(self.crumb,1)
        self.star = button('☆ 收藏', self.bookmark, flat=True)
        nav.addWidget(self.star)
        self.copy_path = button('复制路径', lambda:self.copy(str(self.path)), flat=True)
        nav.addWidget(self.copy_path)
        self.original = button('打开原文',self.external,'open',True)
        nav.addWidget(self.original)
        self.pages = W.QStackedWidget()
        center.addWidget(self.pages,1)
        article = W.QWidget()
        self.pages.addWidget(article)
        page = box(article,True,gap=0)
        self.reader = Reader()
        self.reader.setOpenLinks(False)
        self.reader.setOpenExternalLinks(False)
        self.reader.anchorClicked.connect(self.follow)
        self.reader.document().setDocumentMargin(24)
        self.reader.verticalScrollBar().valueChanged.connect(self.position)
        page.addWidget(self.reader,1)
        self.code_bar = W.QWidget()
        page.addWidget(self.code_bar)
        code = box(self.code_bar, margins=(14,6,14,8),gap=5)
        self.snippets = W.QComboBox()
        self.snippets.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        code.addWidget(self.snippets,1)
        code.addWidget(button('复制 SQL',lambda:self.copy(self.snippets.currentData()),flat=True))
        code.addWidget(button('在 SQL 工作区打开',self.to_sql))

        hits = W.QWidget()
        self.pages.addWidget(hits)
        results = box(hits, True, (12,8,12,12))
        a.hits = W.QTextBrowser()
        results.addWidget(a.hits,1)
        src = box(None,gap=6)
        results.addLayout(src)
        a.sources = W.QComboBox()
        a.sources.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        src.addWidget(a.sources,1)
        src.addWidget(button('阅读来源',self.read_source))
        src.addWidget(button('打开原文',a.open_source))
        results.addWidget(button('返回当前文档',lambda:self.pages.setCurrentIndex(0)))
        changes = W.QWidget()
        self.pages.addWidget(changes)
        history = box(changes, True, (14,10,14,10))
        history.addWidget(label('规则修改记录   ·   双击查看详情',15,INK,True))
        a.changes = W.QListWidget()
        a.changes.itemDoubleClicked.connect(lambda item:W.QMessageBox.information(self,'修改详情',item.toolTip()))
        history.addWidget(a.changes,1)
        history.addWidget(button('撤销选中的修改', a.undo))
        history.addWidget(button('返回当前文档',lambda:self.pages.setCurrentIndex(0)))
        self.pages.currentChanged.connect(self.reading)

        rail = box(right,True,(12,5,12,12),8)
        tabs = W.QTabWidget()
        rail.addWidget(tabs,1)
        self.outline = W.QListWidget()
        self.outline.setWordWrap(True)
        self.outline.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.outline.itemClicked.connect(self.jump)
        self.outline.itemActivated.connect(self.jump)
        tabs.addTab(self.outline,'文档大纲')
        self.refs = W.QListWidget()
        self.refs.itemClicked.connect(self.visit)
        self.refs.itemActivated.connect(self.visit)
        tabs.addTab(self.refs,'相关文档')
        rail.addWidget(label('带着本节提问',15,INK,True))
        note = label('可先选中一段正文。引用仅加入输入框，由你确认发送。',13,MUTED)
        note.setWordWrap(True)
        rail.addWidget(note)
        self.quote_btn = button('引用到 AI 助手', self.quote, 'book', color=BLUE)
        rail.addWidget(self.quote_btn)
        rail.addWidget(button('规则记录与撤销',self.history,flat=True))
        self.setSizes([245,835,240])
        self.setStretchFactor(1,1)
        self.refresh()

    def refresh(self):
        self.tree.clear()
        self.files = {}
        folders = {Path('.'):self.tree.invisibleRootItem()}
        index = self.root/'INDEX.md'
        for path in sorted({p.resolve() for p in agent.documents()}, key=lambda p:(p!=index,p)):
            if not path.is_relative_to(self.root):
                continue
            rel = path.relative_to(self.root)
            for parent in reversed(rel.parents):
                if parent not in folders:
                    item = W.QTreeWidgetItem(folders[parent.parent],[parent.name])
                    item.setIcon(0,icon('folder',BLUE))
                    folders[parent] = item
            name = path.stem if path.suffix=='.md' else path.name
            item = W.QTreeWidgetItem(folders[rel.parent],['知识库总索引' if path==index else name])
            item.setData(0,Qt.UserRole,path)
            item.setToolTip(0,str(rel))
            item.setIcon(0,icon('book',MUTED))
            self.files[path] = item
        self.total.setText(f'文档目录   ·   {len(self.files)}')
        self.home_button.setEnabled(index in self.files)
        self.index_action.setEnabled(index in self.files)
        self.path = self.path if getattr(self,'path',None) in self.files else index
        if self.path in self.files:
            self.open_file(self.path)
        else:
            self.sections, self.links, self.code_rows = [], [], []
            self.outline.clear()
            self.refs.clear()
            self.code_bar.hide()
            self.reader.setPlainText('可在左侧选择本地资料。将 INDEX.md 放入知识库目录并刷新，即可使用总索引。')
            self.reading(self.pages.currentIndex())

    def home(self):
        self.open_file(self.root/'INDEX.md')

    def visit(self,item,column=0):
        path = item.data(0,Qt.UserRole) if isinstance(item,W.QTreeWidgetItem) else item.data(Qt.UserRole)
        if path:
            self.open_file(path)

    def open_file(self,path):
        path = (self.root/path).resolve()
        if path not in self.files or not path.is_file():
            self.host.feedback('仅可在这里阅读当前目录中的有效文档。历史资料请通过检索在本地打开原文。')
            return False
        try:
            lines = list(islice(agent.lines(path),1001))
        except Exception as exc:
            self.host.feedback(f'读取文档失败  {exc}')
            return False
        self.path = path
        rel = path.relative_to(self.root)
        self.crumb.setToolTip(str(path))
        item = self.files[path]
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)
        self.pages.setCurrentIndex(0)
        self.reading(0)
        text = '\n'.join(lines[:1000])
        if len(lines)>1000:
            text += '\n\n仅预览前 1000 行，可打开原文查看全部内容。'
        self.sections = []
        if path.suffix.lower()=='.md':
            self.reader.document().setMarkdown(text, QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML)
        else:
            self.reader.setPlainText(text)
        self.outline.clear()
        self.refs.clear()
        self.snippets.clear()
        self.code_rows = []
        self.links = []
        block = self.reader.document().begin()
        edit = QTextCursor(self.reader.document())
        edit.beginEditBlock()
        while path.suffix.lower()=='.md' and block.isValid():
            fmt = block.blockFormat()
            if fmt.headingLevel():
                self.sections.append(block)
                self.outline.addItem(block.text())
            if fmt.hasProperty(QTextFormat.BlockCodeFence):
                self.code_rows.append(block)
                fmt.setNonBreakableLines(False)
            else:
                fmt.setBottomMargin(7)
                if fmt.headingLevel()>1:
                    fmt.setTopMargin(14)
            QTextCursor(block).setBlockFormat(fmt)
            fragment = block.begin()
            while not fragment.atEnd():
                part = fragment.fragment()
                if part.charFormat().anchorHref():
                    self.links.append(part)
                fragment += 1
            block = block.next()
        edit.endEditBlock()
        self.refresh_theme()
        self.position()
        if path.suffix.lower()=='.md':
            refs = {self.local(QUrl(part.charFormat().anchorHref())) for part in self.links}
            for p in sorted((refs & self.files.keys()) - {path}):
                ref = W.QListWidgetItem(icon('book',BLUE),p.stem,self.refs)
                ref.setData(Qt.UserRole,p)
                ref.setToolTip(str(p.relative_to(self.root)))
            pattern = r'^(`{3,}|~{3,})[ \t]*(sql|hive|starrocks)[ \t]*\n([\s\S]*?)^\1[ \t]*$'
            for i,(_,lang,sql) in enumerate(re.findall(pattern,text,re.I|re.M),1):
                title = ' '.join(sql.split())[:40]
                self.snippets.addItem(f'{lang.upper()} {i}   {title}',sql)
                self.snippets.setItemData(i-1,lang.lower(),Qt.UserRole+1)
        elif path.suffix.lower()=='.sql' and len(lines)<=1000:
            self.snippets.addItem(path.name,text)
        self.code_bar.setVisible(self.snippets.count()>0)
        self.star.setText('★ 已收藏' if str(rel) in self.saved('stars') else '☆ 收藏')
        self.store.setValue('kb/recent',([str(rel)]+[p for p in self.saved('recent') if p!=str(rel)])[:12])
        return True

    def refresh_theme(self):
        selections = []
        for part in self.links:
            sel = W.QTextEdit.ExtraSelection()
            sel.cursor = QTextCursor(self.reader.document())
            sel.cursor.setPosition(part.position())
            sel.cursor.setPosition(part.position()+part.length(),QTextCursor.KeepAnchor)
            sel.format.setForeground(QColor(theme.color(BLUE)))
            selections.append(sel)
        for block in self.code_rows:
            sel = W.QTextEdit.ExtraSelection()
            sel.cursor = QTextCursor(block)
            sel.format.setBackground(QColor(theme.color('#f2f6fb')))
            sel.format.setProperty(QTextFormat.FullWidthSelection,True)
            selections.append(sel)
        self.reader.setExtraSelections(selections)

    def position(self):
        if not getattr(self,'sections',None):
            return
        pos = self.reader.cursorForPosition(QPoint(0,26)).position()
        index = max((i for i,b in enumerate(self.sections) if b.position()<=pos),default=0)
        self.outline.setCurrentRow(index)

    def jump(self,item):
        self.pages.setCurrentIndex(0)
        block = self.sections[self.outline.row(item)]
        top = self.reader.document().documentLayout().blockBoundingRect(block).top()
        self.reader.verticalScrollBar().setValue(round(top)-22)
        self.outline.setCurrentItem(item)

    def local(self,url):
        if url.isRelative() and not url.host() and not Path(url.path()).anchor:
            return (self.path.parent/url.path()).resolve() if url.path() else self.path

    def follow(self,url):
        path = self.local(url)
        if not path:
            self.host.feedback('离线阅读仅支持知识库内的文档链接')
        elif self.open_file(path) and url.fragment():
            for row,block in enumerate(self.sections):
                if url.fragment().casefold() in block.text().casefold().replace(' ','-'):
                    self.jump(self.outline.item(row))
                    break

    def external(self):
        if self.path.is_file():
            os.startfile(self.path)

    def saved(self,key):
        return self.store.value('kb/'+key,[],type=list)

    def bookmark(self):
        stars = self.saved('stars')
        name = str(self.path.relative_to(self.root))
        if name in stars:
            stars.remove(name)
            self.star.setText('☆ 收藏')
        else:
            stars.append(name)
            self.star.setText('★ 已收藏')
        self.store.setValue('kb/stars',stars)

    def shortcuts(self,menu,key):
        menu.clear()
        for name in self.saved(key):
            menu.addAction(name,lambda checked=False,p=name:self.open_file(p))
        if menu.isEmpty():
            menu.addAction('暂无文档').setEnabled(False)

    def copy(self,text):
        W.QApplication.clipboard().setText(text)
        self.host.feedback('已复制到剪贴板')

    def to_sql(self):
        lang = self.snippets.currentData(Qt.UserRole+1)
        self.host.studio.add(self.snippets.currentData(),self.path.stem+'-示例.sql',
                             dialect='starrocks' if lang=='starrocks' else 'hive')
        self.host.pages.setCurrentWidget(self.host.studio)

    def quote(self):
        a = self.assistant
        if a.busy():
            return
        cursor = self.reader.textCursor()
        if not cursor.hasSelection():
            i = self.outline.currentRow()
            cursor.setPosition(self.sections[i].position() if i>=0 else 0)
            end = self.sections[i+1].position() if 0<=i<len(self.sections)-1 else self.reader.document().characterCount()-1
            cursor.setPosition(end,QTextCursor.KeepAnchor)
        excerpt = cursor.selection().toPlainText().strip()
        if not excerpt:
            self.host.feedback('请先选中需要引用的正文')
            return
        if len(excerpt)>4000:
            excerpt = excerpt[:4000]+'\n（仅引用前 4000 字）'
        a.input.moveCursor(QTextCursor.End)
        a.input.insertPlainText(('\n' if a.input.toPlainText() else '')+f'【知识库 · {self.path.relative_to(self.root)}】\n{excerpt}\n')
        self.host.pages.setCurrentWidget(a)
        a.input.setFocus()

    def reading(self,index):
        for w in (self.star,self.copy_path,self.original):
            w.setVisible(index==0 and self.path in self.files)
        self.quote_btn.setEnabled(index==0 and self.path in self.files)
        title = '   ›   '.join(('知识库',*self.path.relative_to(self.root).parts)) if self.path in self.files else '知识库'
        self.crumb.setText((title,
                            '知识库   ›   检索与开发规则','知识库   ›   规则修改记录')[index])

    def search(self):
        a = self.assistant
        if not a.query.text().strip() or a.busy():
            return
        self.pages.setCurrentIndex(1)
        a.sources.clear()
        a.hits.setPlainText('正在检索本地资料…')
        a.search()

    def rules(self):
        self.pages.setCurrentIndex(1)
        self.assistant.show_rules()

    def read_source(self):
        path = self.assistant.sources.currentData()
        if path and self.open_file(path):
            self.reader.find(self.assistant.query.text().strip())

    def history(self):
        self.pages.setCurrentIndex(2)
