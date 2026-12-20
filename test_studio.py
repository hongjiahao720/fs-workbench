"""本地回归，使用模拟文件和临时配置，不请求模型。"""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import studio_validation


class TestValidation(unittest.TestCase):
    def test_metrics(self):
        self.assertIn('放大',studio_validation.analyze('base_rows\tjoined_rows\tfanout\n50000\t50001\t1.000'))
        self.assertIn('差值 -12.35',studio_validation.analyze('old_amount,new_amount\n15.45,3.10'))
        self.assertIn('需核实',studio_validation.analyze('duplicate_count\n2'))
        self.assertIn('重复键 0',studio_validation.analyze('dup_key_cnt\n0'))
        self.assertIn('匹配率 78.00%',studio_validation.analyze('match_rate\n0.78'))
        for raw in ['','a,b\n1,2','old_rows\n23','fanout\nNULL','base_rows\n-2','match_rate\n90','duplicate_count']:
            with self.assertRaises(ValueError):
                studio_validation.analyze(raw)


class TestStudio(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        shutil.copytree(Path(__file__).parent/'demo', cls.root/'data')
        env = patch.dict(os.environ, FS_NAMER_HOME=str(cls.root/'data'),
                         FS_AI_CONFIG=str(cls.root/'disabled.json'),QT_QPA_PLATFORM='offscreen')
        env.start()
        cls.addClassCleanup(env.stop)
        import fs_agent,fs_tool_gui,studio_sql
        from PySide6.QtWidgets import QApplication
        kb = patch.object(fs_agent,'ROOT',cls.root)
        kb.start()
        cls.addClassCleanup(kb.stop)
        cls.app = QApplication.instance() or QApplication([])
        cls.window = fs_tool_gui.ToolApp()
        cls.addClassCleanup(cls.window.assistant.db.close)
        cls.studio = cls.window.studio
        cls.sql = studio_sql

    def test_baseline(self):
        path = self.root/'original.sql'
        path.write_text("SELECT a.id FROM ods.demo a WHERE a.flag='1'",encoding='utf8')
        s = self.studio
        s.open_paths([path])
        d = s.doc()
        d.setPlainText('SELECT a.id FROM ods.demo a')
        self.assertTrue(s.save())
        s.inspect()
        self.assertTrue(any('WHERE' in x for x in d.check_report.changes))
        s.show_diff()
        self.assertIn('WHERE',s.diff.toPlainText())
        s.validation_input.setPlainText('old_rows,new_rows\n1,2')
        s.analyze_validation()
        self.assertIn('差值 +1',s.validation_note.toPlainText())
        s.add()
        self.assertFalse(s.validation_note.toPlainText())
        s.tabs.setCurrentWidget(d)
        self.assertIn('差值 +1',s.validation_note.toPlainText())
        d.insertPlainText(' ')
        self.assertNotIn('差值 +1',s.validation_note.toPlainText())

    def test_completion(self):
        ddl = "CREATE TABLE ods.foo (id int, name string COMMENT '名称') PARTITIONED BY (dt string)"
        source = 'SELECT a. FROM ods.foo a'
        found = self.sql.complete_columns(source,len('SELECT a.'),ddl,'hive')
        self.assertEqual([x.split()[0] for x in found],['id','name','dt'])
        self.assertIn('名称',found[1])
        self.assertEqual(self.sql.complete_columns(source,len('SELECT a.'),'','hive'),[])
        source = 'SELECT a. FROM (SELECT x as xx FROM abc) a'
        self.assertEqual(self.sql.complete_columns(source,len('SELECT a.'),'','hive'),['xx'])

    def test_bind(self):
        import fs_workbench
        fs = self.root/'test.xlsx'
        fs.write_bytes(b'mock')
        path = self.root/'linked.sql'
        path.write_text('SELECT 1',encoding='utf8')
        s = self.studio
        with patch.object(fs_workbench,'run_structure',return_value={'passed':False}):
            self.assertIsNone(s.open_existing(fs,path))
        with patch.object(fs_workbench,'run_structure',return_value={'passed':True}):
            d = s.open_existing(fs,path)
            self.assertEqual(Path(d.context[0]),fs.resolve())
            d.setPlainText('SELECT 2')
            self.assertIs(s.open_existing(fs,path),d)
            self.assertEqual(d.toPlainText(),'SELECT 2')

    def test_edit(self):
        s = self.studio
        raw = "select a.id, a.x -- 保留\nfrom "+"$"+"{ods}.demo a left join ods.demo b on a.id=b.id where a.x='a,b';"
        d = s.add(raw)
        s.format_sql()
        self.assertIn('\n    , a.x -- 保留',d.toPlainText())
        self.assertIn('\nleft join',d.toPlainText())
        self.assertIn('$'+'{ods}.demo',d.toPlainText())
        self.assertIn("'a,b'",d.toPlainText())
        d.undo()
        self.assertEqual(d.toPlainText(),raw)
        d.selectAll()
        d.toggle_comments()
        self.assertTrue(d.toPlainText().startswith('-- select'))
        d.toggle_comments()
        self.assertEqual(d.toPlainText(),raw)
        s.find.setText(r'a\.id\b')
        s.regex.setChecked(True)
        s.replace.setText('a.user_id')
        s.replace_all()
        self.assertEqual(d.toPlainText(),raw.replace('a.id','a.user_id'))
        d.undo()
        self.assertEqual(d.toPlainText(),raw)
        d.setPlainText('SELECT a. FROM ods.demo a')
        d.ddl = 'create table ods.demo (ident int, xx STRING)'
        c = d.textCursor()
        c.setPosition(len('SELECT a.'))
        d.setTextCursor(c)
        d.complete()
        self.assertTrue(d.field_popup)
        d.insert_word(d.words.stringList()[0])
        self.assertEqual(d.toPlainText(),'SELECT a.ident FROM ods.demo a')
        d.auto.popup().hide()

    def test_assistant_only_previews(self):
        s = self.studio
        assistant = self.window.assistant
        d = s.add('SELECT 10')
        assistant.attach_sql()
        assistant.inputs = d.toPlainText(),d.ddl,d.dialect
        assistant.code = 'SELECT 11'
        assistant.review = self.sql.check(assistant.code)
        assistant.edit_sql()
        self.assertIs(s.doc(),d)
        self.assertEqual(s.results.currentIndex(),3)
        self.assertEqual(d.toPlainText(),'SELECT 10')
        self.assertIn('SELECT 11',s.diff.toPlainText())
        s.apply()
        self.assertEqual(d.toPlainText(),'SELECT 11')
        d.undo()
        self.assertEqual(d.toPlainText(),'SELECT 10')


if __name__=='__main__':
    unittest.main()
