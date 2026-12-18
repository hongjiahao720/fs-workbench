"""工作区和独立对话共用的消息、代码块、任务过程和输入框。"""
import re
import fs_theme as theme
from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QTextDocument, QTextCursor, QTextCharFormat, QTextBlockFormat, QPainter, QPen, QColor
from fs_ui import SqlColors, icon, box, button, label, MUTED
import fs_agent


class Composer(W.QPlainTextEdit):
    submitted = Signal()
    focusChanged = Signal(bool)

    def focusInEvent(self,event):
        super().focusInEvent(event)
        self.focusChanged.emit(True)

    def focusOutEvent(self,event):
        super().focusOutEvent(event)
        self.focusChanged.emit(False)

    def keyPressEvent(self,event):
        if event.key() in (Qt.Key_Return,Qt.Key_Enter) and event.modifiers() in (Qt.NoModifier,Qt.ControlModifier):
            if not event.isAutoRepeat():
                self.submitted.emit()
            return
        super().keyPressEvent(event)


class Reply(W.QTextBrowser):
    """让消息内容随列宽换行，由外部对话区统一滚动。"""
    def __init__(self):
        super().__init__()
        self.setOpenLinks(False)
        self.setFrameShape(W.QFrame.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        theme.style(self, 'background:transparent;color:#1e314c;font:15px "Microsoft YaHei UI";border:none;')
        self.document().documentLayout().documentSizeChanged.connect(self.fit)

    def loadResource(self,kind,url):
        return None

    def fit(self,*_):
        self.setFixedHeight(int(self.document().size().height())+12)

    def wheelEvent(self,event):
        event.ignore()

    def render_text(self,text):
        if re.fullmatch(r'[a-z][a-z0-9_]{0,39}',text) and '_' in text:
            self.setHtml('<span style="font: bold 18px Consolas">'+text+'</span>')
        else:
            flags = QTextDocument.MarkdownFeature
            self.document().setMarkdown(text,flags.MarkdownDialectGitHub | flags.MarkdownNoHTML)
        self.fit()


class Choice(W.QComboBox):
    def paintEvent(self,event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(theme.color('#60656e')),1.4))
        x,y = self.width()-12,self.height()//2
        painter.drawLine(x-3,y-1,x,y+2)
        painter.drawLine(x,y+2,x+3,y-1)
        painter.end()


class AgentPanel:
    def style_panel(self,panel):
        panel.setObjectName('agentSide')
        theme.style(panel, """
            QFrame#agentSide {background:white;border-left:1px solid #e5e7eb;}
            QFrame#composer {background:white;border:1px solid #ccd2da;border-radius:17px;}
            QFrame#composer[editing="true"] {border-color:#518afa;}
            QFrame#code {background:#101927;border:1px solid #355286;border-radius:12px;}
            QFrame#agentSide QPushButton {background:transparent;border:none;border-radius:7px;
                color:#58616f;font:13px "Microsoft YaHei UI";padding:3px 6px;}
            QFrame#agentSide QPushButton:hover {background:#f1f3f5;color:#17191e;}
            QFrame#agentSide QPushButton#quick {background:#edf5ff;color:#1850ab;border-radius:12px;padding:4px 11px;}
            QFrame#agentSide QPushButton#quick:hover {background:#dbeafe;}
            QFrame#agentSide QPushButton#send {background:#2563eb;color:white;font-weight:bold;
                padding:6px 15px;border-radius:16px;}
            QFrame#agentSide QPushButton#send:hover {background:#164dc6;}
            QFrame#agentSide QComboBox {background:#f5f6f8;border:none;color:#343942;font-size:12px;
                padding:6px 8px;border-radius:9px;min-width:44px;}
            QComboBox::drop-down {border:0;width:16px;}
            QScrollBar:vertical {background:transparent;width:6px;}
            QScrollBar::handle:vertical {background:#d4d7db;border-radius:3px;min-height:24px;}
        """)

    def composer(self,right,prefs,thinking,send,remember=None):
        composer = W.QFrame()
        composer.setObjectName('composer')
        right.addWidget(composer)
        self.compose_layout = compose = box(composer,True,(11,9,10,9),6)
        self.input = Composer()
        self.input.focusChanged.connect(lambda on:self.focus_composer(composer,on))
        theme.style(self.input, 'QPlainTextEdit {color:#202124;background:white;border:none;padding:3px;font:14px "Microsoft YaHei UI";}')
        self.input.submitted.connect(lambda: send() if not self.job else None)
        if remember:
            self.input.textChanged.connect(remember)
        self.input.setFixedHeight(62)
        self.input.blockCountChanged.connect(lambda n:self.input.setFixedHeight(max(62,min(148,n*24+16))))
        self.input.setPlaceholderText('询问这段 SQL，或描述想做的改动')
        self.input.setToolTip('Enter 发送，Shift + Enter 换行。修改须先确认差异。')
        compose.addWidget(self.input)
        action = box(None,gap=5)
        compose.addLayout(action)
        self.mode = Choice()
        self.mode.addItems(list(fs_agent.STYLES))
        self.mode.setCurrentText(prefs.value('studio_reply',prefs.value('reply','简洁')))
        self.mode.currentTextChanged.connect(lambda v:prefs.setValue('studio_reply',v))
        self.mode.setToolTip('回答详略，不影响思考强度或 SQL 完整性')
        self.effort = Choice()
        self.effort.addItems(list(fs_agent.THINKING))
        self.effort.setCurrentText(thinking)
        self.effort.setToolTip('DeepSeek 思考强度')
        action.addWidget(label('回答',12,MUTED))
        action.addWidget(self.mode)
        action.addSpacing(3)
        action.addWidget(label('思考',12,MUTED))
        action.addWidget(self.effort)
        action.addStretch()
        self.go = button('发送',send)
        self.go.setObjectName('send')
        action.addWidget(self.go)

    def focus_composer(self,frame,on):
        frame.setProperty('editing',on)
        frame.style().unpolish(frame)
        frame.style().polish(frame)
        frame.update()

    def render_answer(self,layout,text):
        # 代码块保持原文，独立复制；其他内容沿用禁用 HTML 和外部资源的 Markdown 视图。
        parts = re.split(r'(?ms)^```([^\n]*)\n(.*?)^```[ \t]*$',text)
        for i,part in enumerate(parts):
            if i%3==1 or not part.strip():
                continue
            view = Reply()
            if i%3==2:
                code = part.rstrip('\n')
                frame = W.QFrame()
                frame.setObjectName('code')
                layout.addWidget(frame)
                lines = box(frame,True,(9,5,9,6),2)
                tools = box(None)
                lines.addLayout(tools)
                language = parts[i-1].strip().upper()[:15] or '代码'
                tools.addWidget(label(language,12,'#93c5fd',True))
                tools.addStretch()
                copy = button('复制代码',lambda _,t=code:self.copy_text(t))
                theme.style(copy,'QPushButton {color:#dbe8ff;} QPushButton:hover {background:#355286;}')
                tools.addWidget(copy)
                theme.style(view, 'background:transparent;border:0;color:#dae5f8;font:14px Consolas,"Microsoft YaHei UI";')
                view.setPlainText(code)
                if 'SQL' in language or language=='HIVE':
                    view.highlight = SqlColors(view.document())
                lines.addWidget(view)
            else:
                theme.style(view, 'background:transparent;color:#26272b;font:15px "Microsoft YaHei UI";border:0;')
                view.render_text(part.strip())
                block = view.document().begin()
                while block.isValid():
                    it = block.begin()
                    spans = []
                    while not it.atEnd():
                        frag = it.fragment()
                        if frag.isValid() and frag.charFormat().fontFixedPitch():
                            spans.append((frag.position(),frag.length()))
                        it += 1
                    for pos,size in spans:
                        code_cursor = view.textCursor()
                        code_cursor.setPosition(pos)
                        code_cursor.setPosition(pos+size,QTextCursor.KeepAnchor)
                        inline = QTextCharFormat()
                        inline.setFontFamilies(['Consolas','Microsoft YaHei UI'])
                        inline.setBackground(QColor(100,145,210,38))
                        code_cursor.mergeCharFormat(inline)
                    block = block.next()
                cursor = view.textCursor()
                cursor.select(QTextCursor.Document)
                fmt = QTextBlockFormat()
                fmt.setLineHeight(145,QTextBlockFormat.ProportionalHeight.value)
                fmt.setBottomMargin(6)
                cursor.mergeBlockFormat(fmt)
                layout.addWidget(view)
            view.fit()

    def copy_text(self,text):
        W.QApplication.clipboard().setText(text)
        self.host.feedback('已复制')

    def draw_thread(self,messages,activity,job,hint,bubble_width=216,follow_up=None):
        body = W.QWidget()
        body.setObjectName('conversation')
        theme.style(body, 'QWidget#conversation {background:white;}')
        rows = box(body,True,(0,10,5,5),13)
        if not messages:
            rows.addStretch()
            logo = label('')
            logo.setPixmap(icon('layers','#518afa').pixmap(36,36))
            rows.addWidget(logo,0,Qt.AlignCenter)
            title = '一起看看这段 SQL' if bubble_width==216 else '今天想处理什么？'
            rows.addWidget(label(title,20,'#202124',True),0,Qt.AlignCenter)
            subtitle = label(hint,13,MUTED)
            subtitle.setWordWrap(True)
            subtitle.setAlignment(Qt.AlignCenter)
            rows.addWidget(subtitle)
            rows.addWidget(label('Enter 发送    ·    Shift + Enter 换行',12,MUTED),0,Qt.AlignCenter)
        for index,(role,text,fold) in enumerate(messages):
            card = W.QFrame()
            card.setObjectName('message')
            if role=='你':
                theme.style(card, 'QFrame#message {background:#edf5ff;border-radius:14px;}')
                inner = box(card,True,(13,7,13,3))
                msg = Reply()
                theme.style(msg, 'background:transparent;color:#25272b;font:14px "Microsoft YaHei UI";border:none;')
                msg.setPlainText(text)
                msg.setMinimumWidth(min(bubble_width,max(55,msg.fontMetrics().horizontalAdvance(text)+13)))
                msg.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Fixed)
                msg.fit()
                inner.addWidget(msg)
                rows.addWidget(card,0,Qt.AlignRight)
                steps = activity.get(index,[])
                running = job and job.index==index
                if running:
                    self.status = label('',13,MUTED)
                    self.status.setWordWrap(True)
                    self.status.setText('◌  '+job.stage)
                    rows.addWidget(self.status)
                if running or steps:
                    details = label('\n'.join(steps),12,MUTED)
                    details.setWordWrap(True)
                    details.setTextInteractionFlags(Qt.TextSelectableByMouse)
                    details.hide()
                    if running:
                        self.live_details = details
                    summary = '查看处理过程'
                    if running or any(x.startswith('计划 ·') for x in steps):
                        summary = '查看计划与处理过程'
                    toggle = button('›  '+summary,flat=True)
                    toggle.setCheckable(True)
                    toggle.toggled.connect(details.setVisible)
                    toggle.toggled.connect(lambda on,b=toggle,s=summary:b.setText(('⌄  ' if on else '›  ')+s))
                    rows.addWidget(toggle,0,Qt.AlignLeft)
                    rows.addWidget(details)
                continue
            inner = box(card,True,(0,0,0,0),2)
            heading = box(None,gap=7)
            inner.addLayout(heading)
            if role=='开发助手':
                badge = label('')
                badge.setPixmap(icon('layers','#518afa').pixmap(17,17))
                heading.addWidget(badge)
            heading.addWidget(label(role,13,'#1850ab' if role=='开发助手' else '#a2571b',True))
            heading.addStretch()
            content = W.QWidget()
            inner.addWidget(content)
            self.render_answer(box(content,True,gap=5),text)
            bar = box(None,gap=4)
            inner.addLayout(bar)
            if fold and (len(text)>360 or text.count('\n')>18):
                preview = Reply()
                excerpt = text.split(chr(96)*3)[0].strip()[:200]
                preview.render_text((excerpt or '查看代码')+'…')
                inner.insertWidget(1,preview)
                content.hide()
                expand = button('展开全文',flat=True)
                expand.setCheckable(True)
                expand.toggled.connect(content.setVisible)
                expand.toggled.connect(preview.setHidden)
                expand.toggled.connect(lambda on,b=expand:b.setText('收起' if on else '展开全文'))
                bar.addWidget(expand)
            if role=='开发助手':
                heading.addWidget(button('复制',lambda _,t=text:self.copy_text(t),flat=True))
                if follow_up:
                    bar.addWidget(button('追问依据',lambda _,t=text:follow_up('请解释这个回答的依据：'+t[:90]),flat=True))
            bar.addStretch()
            rows.addWidget(card)
        rows.addStretch()
        self.chat.setWidget(body)
        QTimer.singleShot(0,self.scroll_chat)

    def scroll_chat(self):
        scroll = self.chat.verticalScrollBar()
        cards = self.chat.widget().findChildren(W.QFrame,'message')
        scroll.setValue(max(0,cards[-1].y()-56) if cards else 0)
