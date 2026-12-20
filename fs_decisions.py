"""直接在工作台填写与 Excel 相同的裁决单元格。"""
import os
import re
import tempfile
from pathlib import Path

import openpyxl
from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor

from fs_changes import digest
from fs_namer import SH_ROOT, SH_TODO, s
from fs_workbench import find_busy_files


def _check(path, version):
    if find_busy_files([path]):
        raise ValueError("请先保存并关闭 Excel 或 WPS 中的该文件。")
    if digest(path) != version:
        raise ValueError("编辑期间 FS 已改变，本次未覆盖。请重新打开待确认。")


def _save(path, book, version):
    _check(path, version)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".xlsx", delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        book.save(temp)
        _check(path, version)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def edit_pending(parent, path):
    path = Path(path)
    try:
        version = digest(path)
        _check(path, version)
        book = openpyxl.load_workbook(path)
    except (OSError, ValueError) as exc:
        W.QMessageBox.warning(parent, "无法打开待确认", str(exc))
        return False
    try:
        dialog = W.QDialog(parent)
        dialog.setWindowTitle("填写待确认 · " + path.name)
        dialog.resize(1060, 540)
        layout = W.QVBoxLayout(dialog)
        layout.addWidget(W.QLabel("双击蓝色底纹的单元格填写。保存后重新命名，确认有效的裁决和词根会用于其他 FS。"))
        tabs = W.QTabWidget()
        layout.addWidget(tabs)
        editable = []
        for title, entries in ((SH_TODO, ("规范中文名", "裁决英文名", "采用AI候选", "采用AI中文")),
                               (SH_ROOT, ("建议英文",))):
            if title not in book.sheetnames or book[title].max_row < 2:
                continue
            sheet = book[title]
            headers = [s(cell.value) for cell in sheet[1]]
            table = W.QTableWidget(sheet.max_row - 1, len(headers))
            tabs.addTab(table, f"{title} ({table.rowCount()})")
            table.setHorizontalHeaderLabels(headers)
            table.verticalHeader().hide()
            table.setHorizontalScrollMode(W.QAbstractItemView.ScrollPerPixel)
            for col, header in enumerate(headers):
                key = next((k for k in entries if header.startswith(k)), None)
                width = 300 if header == "问题" else 180 if key else 140
                table.setColumnWidth(col, 64 if header == "序号" else width)
                if key:
                    label = table.horizontalHeaderItem(col)
                    label.setText(key + ("（填Y）" if key.startswith("采用") else "（可填）"))
                for row in range(table.rowCount()):
                    cell = sheet.cell(row + 2, col + 1)
                    item = W.QTableWidgetItem(s(cell.value))
                    item.setToolTip(item.text())
                    if key:
                        item.setBackground(QColor(60, 139, 245, 45))
                        editable.append((cell, item, key))
                    else:
                        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                    table.setItem(row, col, item)
            # 把问题与答案放在字段名旁边，来源和候选仍可横向查看。
            head = table.horizontalHeader()
            for pos, prefix in enumerate(("问题", "规范中文名", "裁决英文名"), 2):
                col = next((i for i, h in enumerate(headers) if h.startswith(prefix)), None)
                if col is not None:
                    head.moveSection(head.visualIndex(col), pos)
            table.resizeRowsToContents()
        if not editable:
            W.QMessageBox.information(parent, "填写待确认", "当前没有可填写的问题，请先执行字段命名。")
            return False
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Save | W.QDialogButtonBox.Cancel)
        buttons.button(W.QDialogButtonBox.Save).setText("保存到 FS 并重新命名")
        buttons.button(W.QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        while dialog.exec() == W.QDialog.Accepted:
            changes = []
            for cell, item, key in editable:
                value = item.text().strip()
                if value == s(cell.value):
                    continue
                if value and key in ("裁决英文名", "建议英文"):
                    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", value):
                        error = "请输入字母开头的英文名，仅限小写字母、数字和下划线，最多 40 字符。"
                        break
                elif value and key.startswith("采用") and value.upper() != "Y":
                    error = "采用候选请填 Y，其他情况留空。"
                    break
                elif value.startswith("="):
                    error = "请填写文字，不能输入公式。"
                    break
                changes.append((cell, value))
            else:
                if not changes:
                    return False
                for cell, value in changes:
                    cell.value = value or None
                try:
                    _save(path, book, version)
                    return True
                except (OSError, ValueError) as exc:
                    W.QMessageBox.warning(parent, "未保存裁决", str(exc))
                    return False
            W.QMessageBox.warning(parent, f"{cell.parent.title} {cell.coordinate}", error)
            tabs.setCurrentWidget(item.tableWidget())
            item.tableWidget().setCurrentItem(item)
        return False
    finally:
        book.close()
