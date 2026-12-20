"""模拟工作簿和离线编辑器的存量改造流程。"""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import openpyxl
from PySide6 import QtWidgets as W


SQL = """INSERT OVERWRITE TABLE dwd.dwd_sal_test_df PARTITION (dt)
SELECT
    a.id AS account_id
    , a.name AS account_name
    , a.dt AS dt
FROM ods.ods_cust_df a
WHERE a.dt = '${g_biz_date}' AND a.is_active = '1';"""
TARGET = """CREATE TABLE dwd.dwd_sal_test_df (
    account_id STRING,
    region STRING,
    account_name STRING
) PARTITIONED BY (dt STRING);"""
DDL = TARGET + """
CREATE TABLE ods.ods_cust_df (
    id STRING, name STRING, new_name STRING, region STRING, is_active STRING
) PARTITIONED BY (dt STRING);"""


def workbook(path):
    book=openpyxl.Workbook()
    sheet=book.active
    sheet.title='示例明细'
    sheet.append(['数据来源表'])
    sheet.append(['来源系统','英文表名','表别名','中台表名','备注'])
    sheet.append(['DEMO','CUST','A','ods_cust_df'])
    sheet.append(['模型逻辑概述'])
    sheet.append(['序号','英文表名','应用场景','中文含义'])
    sheet.append([1,'dwd_sal_test_df','测试','示例模型'])
    sheet.append(['模型逻辑详情'])
    sheet.append(['序号','字段名称','英文名称','主键','来源表','来源字段','数据类型'])
    sheet.append([1,'编号','account_id','Y','CUST','id','STRING'])
    sheet.append([2,'名称','account_name','','CUST','new_name','STRING'])
    sheet['F10'].fill=openpyxl.styles.PatternFill('solid',fgColor='FFFF00')
    sheet['F10'].comment=openpyxl.comments.Comment('改用新的名称列','ITBP')
    sheet.append([3,'区域','region','','CUST','region','STRING'])
    book.save(path)
    book.close()


class RevisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=W.QApplication.instance() or W.QApplication([])

    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        shutil.copytree(Path(__file__).parent/'demo',self.root/'data')
        env=patch.dict(os.environ,FS_NAMER_HOME=str(self.root/'data'),
                       FS_AI_CONFIG=str(self.root/'local.json'))
        env.start()
        self.addCleanup(env.stop)
        import fs_agent
        kb=patch.object(fs_agent,'ROOT',self.root)
        kb.start()
        self.addCleanup(kb.stop)
        import fs_tool_gui
        self.w=fs_tool_gui.ToolApp()
        self.addCleanup(self.w.assistant.db.close)
        self.addCleanup(self.w.hide)
        self.sql=self.root/'示例.sql'
        self.sql.write_text(SQL,'utf8')
        self.fs=self.root/'客户明细.xlsx'
        workbook(self.fs)
        self.files=[self.fs,self.sql]
        self.original=[p.read_bytes() for p in self.files]
        self.s=self.w.studio
        self.s.open_paths([self.sql])
        self.doc=self.s.doc()
        self.s.ddl.setPlainText(DDL)

    def dialog(self):
        from fs_revision import RevisionDialog
        d=RevisionDialog(self.w,self.fs,self.doc)
        self.addCleanup(d.hide)
        self.assertEqual(sorted(c.kind for c in d.changes),['修改','新增'],d.note.text())
        return d

    def pick(self,d,kind,accept=True):
        d.grid.setCurrentCell(next(i for i,c in enumerate(d.changes) if c.kind==kind),1)
        button=d.take if accept else d.skip
        self.assertTrue(button.isEnabled(),(d.note.text(),d.reasons))
        button.click()

    def ready(self):
        d=self.dialog()
        self.pick(d,'新增')
        self.pick(d,'修改')
        d.preview_btn.click()
        self.assertTrue(d.apply_btn.isEnabled(),(d.note.text(),d.report.toPlainText()))
        return d

    def test_apply_and_undo(self):
        d=self.ready()
        d.apply_btn.click()
        self.assertEqual(d.result(),W.QDialog.Accepted)
        self.assertIs(self.w.pages.currentWidget(),self.s)
        sql=self.doc.toPlainText()
        self.assertTrue(sql.index('account_id')<sql.index('region')<sql.index('account_name'))
        self.assertIn('a.new_name',sql)
        self.assertTrue(sql.endswith(SQL[SQL.index('FROM'):]))
        self.assertEqual(self.original,[p.read_bytes() for p in self.files])
        self.doc.undo()
        self.assertEqual(self.doc.toPlainText(),SQL)

    def test_skip_and_reselect(self):
        d=self.dialog()
        self.pick(d,'新增')
        self.pick(d,'修改',False)
        d.preview_btn.click()
        self.assertTrue(d.apply_btn.isEnabled(),d.note.text())
        self.assertIn('a.name AS account_name',d.candidate)
        self.assertIn('已跳过 · 修改',d.report.toPlainText())
        self.pick(d,'修改')
        self.assertFalse(d.apply_btn.isEnabled())
        self.assertIsNone(d.candidate)
        self.pick(d,'新增',False)
        d.preview_btn.click()
        self.assertFalse(d.apply_btn.isEnabled())
        self.assertEqual(self.doc.toPlainText(),SQL)

    def test_require_ddl_and_keep_choices(self):
        self.s.ddl.clear()
        d=self.dialog()
        self.pick(d,'新增')
        d.preview_btn.click()
        self.assertFalse(d.apply_btn.isEnabled())
        d.ddl=DDL
        d.compare()
        self.assertEqual(len(d.selected()),1)
        d.preview_btn.click()
        self.assertTrue(d.apply_btn.isEnabled(),d.note.text())
        d.reject()
        self.assertEqual(self.doc.ddl,'')
        self.assertEqual(self.doc.toPlainText(),SQL)

    def test_external_change_stops_apply(self):
        for path,content in zip(self.files,self.original):
            with self.subTest(path=path.name):
                d=self.ready()
                path.write_bytes(content+b' ')
                d.apply_btn.click()
                self.assertFalse(d.apply_btn.isEnabled())
                self.assertEqual(self.doc.toPlainText(),SQL)
                path.write_bytes(content)

    def test_ddl_file_change_stops_apply(self):
        path=self.root/'目标表.ddl'
        path.write_text(DDL,'utf8')
        d=self.dialog()
        with patch.object(W.QFileDialog,'getOpenFileNames',return_value=([str(path)],'')):
            d.choose(2)
        self.pick(d,'新增')
        d.preview_btn.click()
        self.assertTrue(d.apply_btn.isEnabled(),d.note.text())
        path.write_text('','utf8')
        d.apply_btn.click()
        self.assertIn('DDL 文件已变动',d.note.text())
        self.assertEqual(self.doc.toPlainText(),SQL)

    def test_union_preserves_joins_and_filters(self):
        body=SQL[SQL.index('SELECT'):].rstrip(';').replace(
            'WHERE','LEFT JOIN ods.flags f ON f.id = a.id\nWHERE')
        sql=SQL[:SQL.index('SELECT')]+body+'\nUNION ALL\n'+body.replace("= '1'","= '2'")+';'
        self.doc.setPlainText(sql)
        self.s.ddl.setPlainText(DDL+'\nCREATE TABLE ods.flags (id STRING);')
        d=self.ready()
        self.assertEqual(d.candidate.count('a.region'),2)
        self.assertEqual(d.candidate.count('a.new_name'),2)
        self.assertEqual(d.candidate.count('LEFT JOIN ods.flags f ON f.id = a.id'),2)
        self.assertEqual(d.candidate.count('a.is_active'),2)
        self.assertTrue(d.candidate.endswith("a.is_active = '2';"))
        d.tabs.setCurrentWidget(d.rules)
        self.assertIn('ods_cust_df',d.rules.toPlainText())
        self.assertIn('JOIN ods.flags',d.rules.toPlainText())
        self.assertIn('is_active',d.rules.toPlainText())

    def test_editor_change_stops_apply(self):
        d=self.ready()
        self.doc.setPlainText('-- changed\n'+SQL)
        d.apply_btn.click()
        self.assertFalse(d.apply_btn.isEnabled())
        self.assertEqual(self.doc.toPlainText(),'-- changed\n'+SQL)

    def test_marked_and_unmarked(self):
        d=self.dialog()
        self.assertEqual(d.changes[0].kind,'修改')
        self.assertIn('改用新的名称列',d.detail.toPlainText())
        d.filter.setCurrentText('无标记')
        self.assertTrue(d.grid.isRowHidden(0))
        self.assertEqual(d.grid.currentRow(),1)
        d.filter.setCurrentText('有标记')
        self.assertTrue(d.grid.isRowHidden(1))
        self.assertEqual(d.grid.currentRow(),0)

    def test_paste_platform_sql_then_ddl(self):
        from fs_revision import RevisionDialog
        d=RevisionDialog(self.w,self.fs)
        self.addCleanup(d.hide)
        with patch.object(d,'input_text',side_effect=[SQL,DDL]):
            d.paste_sql()
            self.assertIsNot(d.doc,self.doc)
            self.assertIsNone(d.doc.path)
            self.pick(d,'新增')
            self.pick(d,'修改')
            d.preview_btn.click()
            self.assertFalse(d.apply_btn.isEnabled())
            self.assertIsNotNone(d.diff)
            d.edit_ddl()
        self.assertEqual(len(d.selected()),2)
        d.preview_btn.click()
        self.assertTrue(d.apply_btn.isEnabled(),d.note.text())
        d.apply_btn.click()
        self.assertEqual(d.doc.ddl,DDL)
        self.assertIn('a.new_name',d.doc.toPlainText())
        self.assertEqual(self.doc.toPlainText(),SQL)
        self.assertEqual(self.original,[p.read_bytes() for p in self.files])

    def test_reopen_after_apply(self):
        from fs_revision import RevisionDialog
        d=self.ready()
        d.apply_btn.click()
        after=RevisionDialog(self.w,self.fs,self.doc)
        self.addCleanup(after.hide)
        self.assertEqual([c.kind for c in after.changes],['待核对'])
        self.assertIn('来源一致',after.detail.toPlainText())
        self.assertFalse(after.take.isEnabled())

    def test_read_only_and_both_entries(self):
        from fs_revision import RevisionDialog
        self.w.mode.setCurrentIndex(1)
        opened=[]
        with patch.object(RevisionDialog,'exec',lambda dialog:opened.append(dialog)):
            self.w.compare_fs_btn.click()
            d=opened[-1]
            self.assertEqual(len(d.inputs),3)
            d.fs_path=self.fs
            d.compare()
            self.assertEqual(len(d.changes),1)
            self.assertIn('改用新的名称列',d.detail.toPlainText())
            self.assertFalse(d.take.isEnabled())
            self.s.revision_btn.click()
            self.assertIs(opened[-1].doc,self.doc)
        self.assertEqual(self.original,[p.read_bytes() for p in self.files])


if __name__=='__main__':
    unittest.main()
