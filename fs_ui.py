"""工作台的样式、图标和只读结果控件。"""
import re

import fs_theme as theme
from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt, QSize, QRect
from PySide6.QtGui import QColor, QIcon, QPixmap, QPainter, QSyntaxHighlighter, QShortcut
from PySide6.QtSvg import QSvgRenderer

BLUE = "#2563eb"
INK = "#17233c"
MUTED = "#64748b"
RED = "#d63245"
GREEN = "#079768"
ORANGE = "#b96708"
PURPLE = "#7944dc"

STYLE = """
QWidget {font: 14px "Microsoft YaHei UI"; color:#17233c;}
QMainWindow, QDialog, QMenu, QTabWidget::pane {background:white;}
QFrame#sidebar {background:#f2f6fc;border-right:1px solid #dee6f2;}
QFrame#top {background:#fbfcff;border-bottom:1px solid #dfe6ef;}
QFrame#bottom {background:#f8fafc;border-top:1px solid #dfe6ef;}
QPushButton, QToolButton, QLineEdit, QSpinBox {
 background:white; border:1px solid #d4dfed; border-radius:7px; padding:6px 12px;
}
QPushButton {font-weight:500; min-height:21px;}
QPushButton[flat="true"] {background:transparent;border:1px solid transparent;padding:5px;}
QPushButton:hover, QToolButton:hover, QMenu::item:selected {background:#e9f1ff;color:#1654d1;}
QPushButton#primary {background:#2563eb;color:white;border:none;font-weight:bold;padding:9px 18px;}
QPushButton#primary:hover {background:#164dc6;}
QPushButton:disabled, QPushButton#primary:disabled {color:#92a1b7;background:#edf1f7;border-color:#e6ebf3;}
QLineEdit:focus, QSpinBox:focus {border-color:#518afa;}
QMenu {border:1px solid #dde4ec;padding:5px;}
QMenu::item {padding:7px 20px;}
QListWidget {background:transparent;border:0;outline:0;}
QListWidget::item {padding:8px 10px;border-radius:7px;margin:2px 0;}
QListWidget::item:hover {background:#e7eef9;}
QListWidget::item:selected {background:#dbeafe;color:#144fba;}
QTabWidget::pane {border:0;border-top:1px solid #dee6f0;}
QTabBar::tab {padding:10px 14px;color:#475569;border-bottom:3px solid transparent;
 font-size:15px;font-weight:600;margin-right:10px;}
QTabBar::tab:hover {color:#2563eb;}
QTabBar::tab:selected {color:#215dea;border-bottom:3px solid #2563eb;}
QTableWidget {border:1px solid #dee5ee;background:white;selection-background-color:#eef5ff;
 selection-color:#17233c;outline:0;}
QTableWidget::item {border-bottom:1px solid #edf1f6;padding:5px 8px;}
QHeaderView::section {background:#f2f6fb;color:#334155;padding:8px;border:0;font-weight:bold;}
QTableCornerButton::section {background:#f2f6fb;border:0;}
QPlainTextEdit {background:#162035;color:#dae5f8;font:14px "Consolas","Microsoft YaHei UI";
 border:0;border-radius:6px;padding:9px;selection-background-color:#355286;}
QScrollBar:vertical {background:#f5f8fc;width:10px;margin:0;}
QScrollBar::handle:vertical {background:#bbc9db;min-height:22px;border-radius:4px;}
QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {height:0;}
QSplitter::handle {background:#e1e8f1;}
"""

PATHS = {
    "layers": "M2 7 12 2 22 7 12 12Z M2 12 12 17 22 12 M2 17 12 22 22 17",
    "add": "M12 3V21M3 12H21",
    "folder": "M2 6Q2 4 4 4H9L12 7H20Q22 7 22 9V18Q22 20 20 20H4Q2 20 2 18Z",
    "play": "M6 3 21 12 6 21Z",
    "gear": "M9 2H15L16 5 19 6 22 10 20 12 22 15 19 19 16 19 15 22H9L8 19 5 19 2 15 4 12 2 9 5 5 8 5Z M16 12A4 4 0 1 1 8 12A4 4 0 1 1 16 12",
    "score": "M5 3H3V9A5 5 0 0 0 13 9V3H11M8 14V16A6 6 0 0 0 20 16V13M22 11A2 2 0 1 1 18 11A2 2 0 1 1 22 11",
    "book": "M12 6Q7 3 2 5V20Q7 18 12 21Q17 18 22 20V5Q17 3 12 6V21",
    "warn": "M12 3 23 21H1Z M12 10V14M12 17V17.3",
    "info": "M22 12A10 10 0 1 1 2 12A10 10 0 1 1 22 12 M12 6.5V13 M12 17V17.3",
    "trash": "M3 6H21M9 5V3H15V5M5 6L6 21H18L19 6M10 10V17M14 10V17",
    "search": "M17 10A7 7 0 1 1 3 10A7 7 0 1 1 17 10 M15 15L21 21",
    "open": "M13 3H21V11M21 3L10 14M9 5H4V21H19V15",
    "file": "M5 2H14L20 8V22H5Z M14 2V8H20M9 12L15 18M15 12L9 18",
}


def icon(key, color=INK):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{PATHS[key]}" fill="none" stroke="{color}" stroke-width="1.8" '
           'stroke-linejoin="round" stroke-linecap="round"/></svg>')
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    return QIcon(pix)


def label(text, size=14, color=INK, bold=False):
    w = W.QLabel(text)
    w.setTextFormat(Qt.PlainText)
    theme.style(w, f"font-size:{size}px;color:{color};font-weight:{600 if bold else 400};")
    return w


def button(text, callback=None, symbol=None, flat=False, color=INK):
    btn = W.QPushButton(text)
    btn.setFlat(flat)
    btn.setCursor(Qt.PointingHandCursor)
    if symbol:
        btn.theme_icon = lambda: icon(symbol, theme.color(color) if color!="white" else color)
        btn.setIcon(btn.theme_icon())
        btn.setIconSize(QSize(18, 18))
    if callback:
        btn.clicked.connect(callback)
    return btn


def box(parent, vertical=False, margins=(0, 0, 0, 0), gap=10):
    layout = W.QVBoxLayout(parent) if vertical else W.QHBoxLayout(parent)
    layout.setContentsMargins(*margins)
    layout.setSpacing(gap)
    return layout


class StatusBadge(W.QStyledItemDelegate):
    def paint(self, painter, option, index):
        text = index.data()
        width = min(option.rect.width() - 8, option.fontMetrics.horizontalAdvance(text) + 20)
        rect = QRect(0, 0, width, 26)
        rect.moveCenter(option.rect.center())
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(theme.color(index.data(Qt.BackgroundRole).color().name())))
        painter.drawRoundedRect(rect, 6, 6)
        painter.setPen(QColor(theme.color(index.data(Qt.ForegroundRole).color().name())))
        painter.drawText(rect, Qt.AlignCenter, text)
        painter.restore()


class Results(W.QWidget):
    """按级别或命名状态筛选。正文支持换行和选中复制。"""
    def __init__(self, headers, filters, widths):
        super().__init__()
        layout = box(self, True, (0, 12, 0, 0))
        bar = box(None)
        layout.addLayout(bar)
        self.buttons = {}
        self.active = "全部"
        self.rows = []
        for key, color, bg in filters:
            btn = button(key, lambda _, k=key: self.select(k))
            btn.setCheckable(True)
            theme.style(btn, f"""
                QPushButton {{background:{bg};color:{color};border:1px solid transparent;}}
                QPushButton:checked, QPushButton:hover {{border:1px solid {color};}}
            """)
            bar.addWidget(btn)
            self.buttons[key] = (btn, color, bg)
        bar.addStretch()
        table = self.table = W.QTableWidget(0, len(headers))
        table.setItemDelegateForColumn(0, StatusBadge(table))
        table.setHorizontalHeaderLabels(headers)
        table.setShowGrid(False)
        table.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        table.verticalHeader().hide()
        table.verticalHeader().setMinimumSectionSize(43)
        table.verticalHeader().setSectionResizeMode(W.QHeaderView.ResizeToContents)
        table.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for i, width in enumerate(widths):
            if width:
                table.setColumnWidth(i, width)
            else:
                table.horizontalHeader().setSectionResizeMode(i, W.QHeaderView.Stretch)
        table.setVerticalScrollMode(W.QAbstractItemView.ScrollPerPixel)
        layout.addWidget(table)
        self.empty = label("", 15, MUTED)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty, 1)

    def update_rows(self, rows, message, reset=False):
        self.rows = rows
        self.message = message
        for key, (btn, _, _) in self.buttons.items():
            count = len(rows) if key == "全部" else sum(row[0] == key for row in rows)
            btn.setText(f"{key}  {count}")
        self.select("全部" if reset else self.active)

    def select(self, key):
        self.active = key
        for name, (btn, _, _) in self.buttons.items():
            btn.setChecked(name == key)
        rows = [r for r in self.rows if key == "全部" or r[0] == key]
        table = self.table
        table.setUpdatesEnabled(False)
        table.clearContents()
        table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, text in enumerate(row):
                item = W.QTableWidgetItem("—" if text in (None, "") else str(text))
                item.setToolTip(item.text())
                if j == 0 and text in self.buttons:
                    _, fg, bg = self.buttons[text]
                    item.setForeground(QColor(fg))
                    item.setBackground(QColor(bg))
                    item.setTextAlignment(Qt.AlignCenter)
                table.setItem(i, j, item)
        table.setUpdatesEnabled(True)
        table.setVisible(bool(rows))
        self.empty.setVisible(not rows)
        self.empty.setText(self.message if not self.rows else "没有符合筛选条件的记录")


class SqlColors(QSyntaxHighlighter):
    pattern = re.compile(
        r"(--.*|/\*.*?\*/)|('(?:''|[^'])*'|\"[^\"]*\")|"
        r"\b(SELECT|INSERT|OVERWRITE|TABLE|PARTITION|FROM|LEFT|RIGHT|INNER|JOIN|ON|WHERE|"
        r"GROUP|BY|ORDER|HAVING|AS|WITH|UNION|ALL|CASE|WHEN|THEN|ELSE|END|AND|OR|NULL|"
        r"COUNT|SUM|AVG|MIN|MAX|CONCAT|SUBSTR|COALESCE|DISTINCT)\b", re.I)

    def highlightBlock(self, text):
        for m in self.pattern.finditer(text):
            color = ("#87aa95", "#ffd290", "#84c9ff")[m.lastindex - 1]
            self.setFormat(m.start(), len(m[0]), QColor(color))


class LineNumbers(W.QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        editor.updateRequest.connect(lambda *_: self.update())

    def paintEvent(self, event):
        view = self.editor
        painter = QPainter(self)
        painter.setPen(QColor("#869bb6"))
        painter.setFont(view.font())
        block = view.firstVisibleBlock()
        while block.isValid():
            y = view.blockBoundingGeometry(block).translated(view.contentOffset()).top()
            if y > self.height():
                break
            painter.drawText(0, round(y), self.width() - 9, view.fontMetrics().height(),
                             Qt.AlignRight | Qt.AlignVCenter, str(block.blockNumber() + 1))
            block = block.next()


class SqlEditor(W.QPlainTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setLineWrapMode(W.QPlainTextEdit.NoWrap)
        self.numbers = LineNumbers(self)
        self.blockCountChanged.connect(self.layout_numbers)
        self.layout_numbers()

    def layout_numbers(self):
        width = self.fontMetrics().horizontalAdvance("0") * max(3, len(str(self.blockCount()))) + 15
        self.setViewportMargins(width, 0, 0, 0)
        self.numbers.setGeometry(self.viewport().x() - width, self.viewport().y(),
                                 width, self.viewport().height())
        self.numbers.setVisible(not self.document().isEmpty())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.layout_numbers()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            size = self.font().pixelSize() + (1 if event.angleDelta().y() > 0 else -1)
            theme.style(self, f"font-size:{max(10, min(30, size))}px;")
            self.layout_numbers()
            event.accept()
        else:
            super().wheelEvent(event)


class SqlPage(W.QWidget):
    def __init__(self, title, feedback):
        super().__init__()
        self.title = title
        self.feedback = feedback
        layout = box(self, True, (0, 10, 0, 0))
        bar = box(None)
        layout.addLayout(bar)
        self.note = label("", 13, MUTED)
        bar.addWidget(self.note, 1)
        self.search = W.QLineEdit()
        self.search.setPlaceholderText("查找  Ctrl+F")
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(175)
        self.search.returnPressed.connect(self.find)
        bar.addWidget(self.search)
        short = QShortcut("Ctrl+F", self)
        short.setContext(Qt.WidgetWithChildrenShortcut)
        short.activated.connect(self.search.setFocus)
        self.copy_btn = button("复制 SQL", self.copy)
        self.export_btn = button("导出 SQL", self.export)
        bar.addWidget(self.copy_btn)
        bar.addWidget(self.export_btn)
        self.view = SqlEditor()
        wrap = W.QCheckBox("自动换行")
        wrap.toggled.connect(lambda on: self.view.setLineWrapMode(
            W.QPlainTextEdit.WidgetWidth if on else W.QPlainTextEdit.NoWrap))
        bar.insertWidget(2, wrap)
        self.colors = SqlColors(self.view.document())
        layout.addWidget(self.view)

    def show_result(self, path, sql, hint):
        self.path, self.sql = path, sql
        self.note.setText(hint)
        self.note.setToolTip(hint)
        self.note.setMinimumWidth(0)
        self.note.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        theme.style(self.note, "color:#bf5210;" if "草稿" in hint else "color:#64748b;")
        self.view.setPlaceholderText(hint)
        if self.view.toPlainText() != sql:
            self.view.setPlainText(sql)
        for w in (self.search, self.copy_btn, self.export_btn):
            w.setEnabled(bool(sql))

    def find(self):
        query = self.search.text()
        if query and not self.view.find(query):
            self.view.moveCursor(self.view.textCursor().MoveOperation.Start)
            if not self.view.find(query):
                self.feedback("未找到匹配内容")

    def copy(self):
        W.QApplication.clipboard().setText(self.sql)
        self.feedback("已复制 " + self.title)

    def export(self):
        default = self.path.rsplit(".", 1)[0] + "-" + self.title.replace(" ", "") + ".sql"
        path, _ = W.QFileDialog.getSaveFileName(self, "导出 SQL", default, "SQL 文件 (*.sql)")
        if path:
            from fs_workbench import save_text
            try:
                save_text(path, self.sql)
                self.feedback("已导出 " + path)
            except OSError as exc:
                W.QMessageBox.warning(self, "导出失败", str(exc))
