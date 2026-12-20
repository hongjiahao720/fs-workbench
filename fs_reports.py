"""批量体检汇总与工作区的 FS / SQL / DDL 对照，只读源文件。"""
from pathlib import Path

import openpyxl
from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt, QItemSelectionModel
from PySide6.QtGui import QColor
from fs_changes import digest
import fs_check
from fs_ui import box, button, label, MUTED


def table(headers):
    grid = W.QTableWidget(0, len(headers))
    grid.setHorizontalHeaderLabels(headers)
    grid.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
    grid.setSelectionBehavior(W.QAbstractItemView.SelectRows)
    grid.setSelectionMode(W.QAbstractItemView.SingleSelection)
    grid.verticalHeader().hide()
    grid.horizontalHeader().setStretchLastSection(True)
    grid.setAlternatingRowColors(True)
    return grid


def add_row(grid, row, warning=False):
    n = grid.rowCount()
    grid.insertRow(n)
    for k, v in enumerate(row):
        item = W.QTableWidgetItem(str(v))
        item.setToolTip(str(v))
        if warning:
            item.setBackground(QColor(230, 148, 46, 55))
        grid.setItem(n, k, item)


def report_rows(files):
    for path, data in files.items():
        st, naming = data.get('structure') or {}, data.get('naming') or {}
        issues = [(i['level'], i['where'], i['what'], i['fix']) for i in st.get('issues', [])]
        for status, seq, name, en, reason, _ in naming.get('details', []):
            if status in ('待确认', '缺词根', '冲突', '建议'):
                issues.append((status, f'序号 {seq} · {name}', reason, en or '请填写待确认表'))
        if data.get('error'):
            issues.append(('异常', '', data['error'], '检查文件后重试'))
        if (data.get('hive') or {}).get('status') == 'draft':
            issues.append(('草稿', 'Hive SQL', '未通过 SQL 校验', '请到 SQL 工作区复核'))
        counts = [sum(x[0] == s for x in issues) for s in ('阻断', '严重', '警告')]
        state = {'blocked':'未通过','error':'失败','warn':'需关注','stopped':'已停止',
                 'stale':'已失效','waiting':'未处理'}.get(data['status'])
        if not st and state in (None, '需关注'):
            state = '未体检'
        elif not state:
            state = '体检通过' if st.get('passed') else '未体检'
        yield path, (Path(path).name, state, st.get('field_count', naming.get('n', '—')),
                     *counts, naming.get('todo','—'), naming.get('conflicts','—'), path), issues


def save_report(path, headers, rows):
    wb = openpyxl.Workbook()
    wb.active.title = '审查汇总'
    detail = wb.create_sheet('问题明细')
    for sheet, head, values in [
        (wb.active, headers, (r for _, r, _ in rows)),
        (detail, ('文件','级别','位置','问题','建议或原值','路径'),
         ((r[0], *issue, path) for path, r, issues in rows for issue in issues))]:
        sheet.append(head)
        for row in values:
            sheet.append(row)
            for c in sheet[sheet.max_row]:
                if c.data_type == 'f':
                    c.data_type = 's'
        sheet.freeze_panes = 'B2'
        sheet.auto_filter.ref = sheet.dimensions
        for c in sheet[1]:
            sheet.column_dimensions[c.column_letter].width = 40 if c.value in ('文件','位置','问题','建议或原值','路径') else 13
    wb.save(path)
    wb.close()


def batch_report(host):
    dlg = W.QDialog(host)
    dlg.setWindowTitle('批量审查 · 双击文件返回工作台')
    dlg.resize(1000, 580)
    layout = box(dlg, True, (14,14,14,14))
    headers = ('文件','状态','字段数','阻断','严重','警告','待确认','冲突','路径')
    rows = list(report_rows(host.files))
    shown = []
    top = box(None)
    layout.addLayout(top)
    filters = W.QComboBox()
    filters.addItems(['全部文件','未通过和失败','有问题的文件','未体检或已失效'])
    top.addWidget(filters)
    total = label('')
    top.addWidget(total)
    top.addStretch()
    grid = table(headers)
    layout.addWidget(grid, 2)
    detail = table(['级别','位置','问题','建议或原值'])
    layout.addWidget(detail, 1)
    for t, widths in ((grid,[200,90,64,55,55,55,70,55]),(detail,[80,190,375])):
        for k, width in enumerate(widths):
            t.setColumnWidth(k, width)

    def refresh(i):
        shown.clear()
        grid.setRowCount(0)
        detail.setRowCount(0)
        for path, row, issues in rows:
            if (True, row[1] in ('未通过','失败'), bool(issues),
                    row[1] in ('未体检','已失效','未处理','已停止'))[i]:
                add_row(grid, row, bool(issues))
                shown.append((path, row, issues))
        total.setText(f'显示 {len(shown)} / {len(rows)} 份')
        if shown:
            grid.selectRow(0)

    def selected():
        detail.setRowCount(0)
        if grid.currentRow() >= 0:
            for issue in shown[grid.currentRow()][2]:
                add_row(detail, issue)

    def jump(i, _):
        host.search.clear()
        host.list.setCurrentItem(host.files[shown[i][0]]['item'], QItemSelectionModel.ClearAndSelect)
        host.tabs.setCurrentIndex(0)
        dlg.accept()

    def copy_issues():
        text = '\n'.join('\t'.join(map(str, (row[0], *issue))) for _,row,issues in shown for issue in issues)
        if text:
            W.QApplication.clipboard().setText(text)
        total.setText('已复制筛选结果的问题' if text else '筛选结果无问题记录')

    def export():
        path, _ = W.QFileDialog.getSaveFileName(dlg, '导出筛选结果', 'FS审查汇总.xlsx', 'Excel (*.xlsx)')
        if path:
            try:
                if any(Path(path).resolve()==Path(p).resolve() for p in host.files):
                    raise ValueError('不能覆盖已载入的 FS')
                save_report(path, headers, shown)
                total.setText(f'已导出 {len(shown)} 份')
            except Exception as exc:
                W.QMessageBox.warning(dlg,'导出失败',str(exc))

    def rerun():
        failed = [p for p,r,_ in shown if r[1] in ('未通过','失败','已失效')]
        if not failed:
            total.setText('筛选结果中没有需要复检的文件')
            return
        dlg.accept()
        host.start('audit', failed)

    filters.currentIndexChanged.connect(refresh)
    grid.itemSelectionChanged.connect(selected)
    grid.cellDoubleClicked.connect(jump)
    for name, fn in [('复制问题',copy_issues),('导出汇总',export),('只读复检失败项',rerun)]:
        top.addWidget(button(name, fn))
    refresh(0)
    dlg.exec()


class Mapping(W.QWidget):
    """按字段名核对 FS 与输出，按位置核对输出与目标，避免按 FS 行号猜物理列序。"""
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        layout = box(self, True, gap=4)
        self.hint = label('', 12, MUTED)
        layout.addWidget(self.hint)
        self.grid = table(['FS 行','中文字段','FS 英文名','SQL 分支','列位','SQL 输出','目标列','核对结果'])
        layout.addWidget(self.grid)
        self.grid.cellDoubleClicked.connect(self.locate)
        self.grid.horizontalHeader().setStretchLastSection(False)
        self.grid.horizontalHeader().setSectionResizeMode(W.QHeaderView.ResizeToContents)
        self.grid.horizontalHeader().setMinimumSectionSize(48)
        self.lines = []
        studio.results.addTab(self, 'FS 对照')
        studio.tabs.currentChanged.connect(self.refresh)
        studio.results.currentChanged.connect(self.refresh)

    def locate(self, row, column):
        if row < len(self.lines):
            self.studio.locate(self.lines[row])

    def refresh(self, *_):
        if self.studio.results.currentWidget() != self:
            return
        self.lines.clear()
        self.grid.setRowCount(0)
        d = self.studio.doc()
        if not d or not d.context:
            self.hint.setText('请从 FS 工作台关联原 SQL，或点击生成结果的「去编辑」。')
            return
        if not d.check_report:
            self.hint.setText('请先按 Ctrl+Enter 静态检查，再查看 FS 对照。')
            return
        path, version = d.context
        try:
            if not version or digest(Path(path)) != version:
                self.hint.setText('FS 已变化，请重新关联。')
                return
            book = openpyxl.load_workbook(path, data_only=True)
            try:
                sheet = fs_check.find_sheet(book)
                _, _, header = fs_check.locate_blocks(sheet)
                fields = fs_check.parse_fields(sheet,header)
            finally:
                book.close()
        except Exception as exc:
            self.hint.setText('读取 FS 失败 · '+str(exc))
            return
        expected = {f['tgt'].lower(): f for f in fields if f['tgt']}
        seen = set()
        for i, (branch,pos,name,target,_) in enumerate(d.check_report.columns):
            key = name.lower()
            f = expected.get(key,{})
            seen.add(key)
            notes = []
            if not f and key!='dt':
                notes.append('SQL 独有')
            if target == '—':
                notes.append('目标列待核')
            elif target.lower()!=key:
                notes.append('列位需核对')
            add_row(self.grid,[f.get('row','—'),f.get('cn','—'),f.get('tgt','—'),branch,pos,name,target,
                               ' / '.join(notes) or '同名'],bool(notes))
            self.lines.append(d.check_report.lines[i])
        for key, f in expected.items():
            if key not in seen:
                add_row(self.grid,[f['row'],f['cn'],f['tgt'],'—','—','—','—','未见同名输出'],True)
                self.lines.append(0)
        self.hint.setText('按名称对照所有输出，含中间语句。双击定位 SQL，目标列请以最新 DDL 为准。')
