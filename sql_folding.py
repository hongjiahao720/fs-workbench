"""SQL 编辑器的括号与折叠索引。只改变文本块可见性，不改动脚本。"""
import re

from PySide6 import QtWidgets as W
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QShortcut, QTextCursor

import fs_theme as theme


# 按顺序跳过整段注释、字符串和带引号的标识符。允许正在输入的内容未闭合。
_TOKEN = re.compile(
    r"""--[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"""
    r"""'(?:''|\\[\s\S]|[^'\\])*+'?|"(?:""|\\[\s\S]|[^"\\])*+"?|"""
    r"""`(?:``|\\[\s\S]|[^`\\])*+`?|[()[\]{};]|\b(?:SELECT|FROM|UNION|CASE|END)\b""",re.I)
_CLOSE = {')':'(',']':'[','}':'{'}


def scan(text):
    """返回 UTF-16 括号偏移和 0 起始的块范围，折叠时保留首尾行。"""
    text = re.sub(r'[\U00010000-\U0010ffff]','  ',text)
    pairs, ranges = {}, {}
    stack, cases, selects = [], [], {}
    line = start = 0

    def region(first,last):
        if last > first+1:
            ranges[first] = max(last,ranges.get(first,0))

    for token in _TOKEN.finditer(text):
        pos = token.start()
        line += text.count('\n',start,pos)
        start = pos
        value = token[0]
        if value.startswith('/*'):
            if value.endswith('*/'):
                region(line,line+value.count('\n'))
            continue
        if value[0] in "'\"`-":
            continue
        key = value.upper()
        level = len(stack)
        if key in '([{':
            pairs[pos] = None
            stack.append((key,pos,line))
        elif key in _CLOSE:
            pairs[pos] = None
            selects.pop(level,None)
            if stack and stack[-1][0]==_CLOSE[key]:
                _,other,first = stack.pop()
                pairs[pos],pairs[other] = other,pos
                region(first,line)
            else:
                stack.clear()
                selects.clear()
        elif key=='CASE':
            cases.append(line)
        elif key=='END' and cases:
            region(cases.pop(),line)
        elif key=='SELECT':
            selects[level] = line
        elif key in ('FROM','UNION') and level in selects:
            region(selects.pop(level),line)
        elif key==';':
            stack.clear()
            selects.clear()
            cases.clear()
    return pairs,ranges


class Folding:
    def __init__(self,editor):
        self.editor = editor
        self.doc = editor.document()
        self.collapsed = set()
        self.anchors = []
        self.hidden = {}
        self.timer = QTimer(editor,singleShot=True,interval=120)
        self.timer.timeout.connect(self.refresh)
        self.doc.contentsChange.connect(self.changed)
        self.refresh()
        for key, fn in [('Ctrl+Shift+[',self.fold),('Ctrl+Shift+]',self.unfold),
                        ('Ctrl+Shift+\\',self.jump)]:
            QShortcut(key,editor,context=Qt.WidgetShortcut,activated=fn)

    def changed(self,*_):
        self.pairs = {}
        self.timer.start()

    def refresh(self):
        self.timer.stop()
        self.pairs,self.ranges = scan(self.editor.toPlainText())
        if self.collapsed:
            # QTextCursor 随编辑移动，保留其他位置的折叠，避免编辑行被隐藏。
            current = self.editor.textCursor().blockNumber()
            lines = {c.blockNumber() for c in self.anchors}
            self._apply({n for n in lines if n in self.ranges and not n<current<self.ranges[n]},True)
        self.editor.numbers.update()
        self.editor.highlight_line()

    def _sync(self):
        if self.timer.isActive():
            self.refresh()

    def _apply(self,lines,reset=False):
        if lines==self.collapsed and not reset:
            return
        self.collapsed = lines
        old = self.hidden
        self.hidden = {}
        self.anchors = []
        end = -1
        for n in sorted(lines):
            self.anchors.append(QTextCursor(self.doc.findBlockByNumber(n)))
            if n>=end:
                end = self.ranges[n]
                self.hidden[n] = end
        if reset:
            first,last = 0,self.doc.blockCount()
        else:
            changed = set(old.items()) ^ set(self.hidden.items())
            if not changed:
                return
            first,last = min(changed)[0],max(b for _,b in changed)
        block = self.doc.findBlockByNumber(first)
        position = block.position()
        end = -1
        for n in range(first,last):
            visible = n>=end
            if block.isVisible()!=visible:
                block.setVisible(visible)
                block.setLineCount(int(visible))
            end = self.hidden.get(n,end)
            block = block.next()
        stop = block.position() if block.isValid() else self.doc.characterCount()
        self.doc.markContentsDirty(position,stop-position)
        layout = self.doc.documentLayout()
        layout.documentSizeChanged.emit(layout.documentSize())
        self.editor.viewport().update()
        self.editor.numbers.update()
        row = self.editor.textCursor().blockNumber()
        for n,end in self.hidden.items():
            if n<row<end:
                self.editor.setTextCursor(QTextCursor(self.doc.findBlockByNumber(n)))
                break

    def restore(self,lines):
        self._sync()
        self._apply(self.ranges.keys() & set(lines))

    def toggle(self,line):
        self._sync()
        if line in self.ranges:
            self._apply(self.collapsed ^ {line})

    def fold(self):
        self._sync()
        row = self.editor.textCursor().blockNumber()
        n = max((n for n,end in self.ranges.items() if n<=row<end and n not in self.collapsed),default=None)
        if n is not None:
            self.toggle(n)

    def unfold(self):
        self._sync()
        row = self.editor.textCursor().blockNumber()
        if row in self.collapsed:
            self.toggle(row)

    def fold_all(self):
        self._sync()
        self._apply(set(self.ranges))

    def unfold_all(self):
        self._sync()
        self._apply(set())

    def reveal_cursor(self):
        if not self.hidden:
            return
        cursor = self.editor.textCursor()
        if not cursor.hasSelection() and cursor.block().isVisible():
            return
        # 移动或扩选进入隐藏行时先显示整个选区，避免替换看不见的内容。
        self._sync()
        first = self.doc.findBlock(cursor.selectionStart()).blockNumber()
        last = self.doc.findBlock(cursor.selectionEnd()).blockNumber()
        self._apply({n for n in self.collapsed if n>=last or self.ranges[n]<=first})

    def adjacent(self):
        pos = self.editor.textCursor().position()
        for i in (pos,pos-1):
            if i in self.pairs:
                return i

    def highlights(self):
        i = self.adjacent()
        if i is None:
            return []
        other = self.pairs[i]
        matched = other is not None
        marks = []
        for pos in ([i,other] if matched else [i]):
            mark = W.QTextEdit.ExtraSelection()
            mark.cursor = QTextCursor(self.doc)
            mark.cursor.setPosition(pos)
            mark.cursor.setPosition(pos+1,QTextCursor.KeepAnchor)
            mark.format.setForeground(QColor(theme.color('#08774c' if matched else '#ba3547')))
            mark.format.setBackground(QColor(theme.color('#cbe8d7' if matched else '#fff0f1')))
            mark.format.setFontUnderline(True)
            marks.append(mark)
        return marks

    def jump(self):
        self._sync()
        other = self.pairs.get(self.adjacent())
        if other is not None:
            cursor = self.editor.textCursor()
            cursor.setPosition(other)
            self.editor.setTextCursor(cursor)
            self.editor.centerCursor()
            self.editor.setFocus()
