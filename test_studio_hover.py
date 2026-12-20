"""使用临时配置和模拟 DDL 验证悬停信息，无须连接外部服务。"""
import os
import tempfile
import unittest
from unittest.mock import patch


class HoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        env = patch.dict(os.environ,FS_NAMER_HOME=temp.name,QT_QPA_PLATFORM='offscreen',
                         FS_AI_CONFIG=os.path.join(temp.name,'empty.json'))
        env.start()
        cls.addClassCleanup(env.stop)
        with patch('fspaths.ensure',return_value=temp.name):
            import studio_hover
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        cls.module = studio_hover

    def setUp(self):
        from PySide6.QtWidgets import QPlainTextEdit
        self.editor = d = QPlainTextEdit()
        d.ddl = "CREATE TABLE ods.demo(id BIGINT COMMENT '编号', name STRING) PARTITIONED BY (dt STRING)"
        d.dialect = 'hive'
        d.check_report = None
        self.hover = self.module.SqlHover(d)
        self.addCleanup(d.close)

    def tip(self,word):
        before = self.editor.toPlainText().split(word,1)[0]
        self.assertTrue(len(before)<len(self.editor.toPlainText()))
        return self.hover.at(before.count('\n')+1,len(before.split('\n')[-1]))

    def test_alias_partition_and_scope(self):
        self.editor.ddl += '; CREATE TABLE dwd.other (id STRING)'
        self.editor.setPlainText('SELECT a.id AS my_id, a.dt, b.id FROM hive_catalog_hms.ods.demo a\n'
                                 'JOIN (SELECT a.id AS id FROM dwd.other a) b ON a.id=b.id')
        self.assertIn("BIGINT COMMENT '编号'",self.tip('my_id')[1])
        self.assertIn('分区字段',self.tip('dt')[1])
        self.assertEqual(self.tip('id AS id')[0],'dwd.other.id')
        self.assertIn('STRING',self.tip('id AS id')[1])
        self.assertEqual(self.tip('id FROM hive')[0],'dwd.other.id')
        self.assertEqual(self.tip('demo')[0],'hive_catalog_hms.ods.demo')

    def test_cte_and_qualifiers(self):
        self.editor.setPlainText('WITH raw AS (SELECT a.id AS keyed, CAST(a.id AS STRING) AS txt FROM ods.demo a) '
                                 'SELECT r.keyed, r.txt FROM raw r')
        self.assertEqual(self.tip('keyed, r.txt')[0],'ods.demo.id')
        self.assertIn('类型待核对',self.tip('txt FROM raw')[1])
        self.editor.setPlainText('SELECT other.demo.id FROM ods.demo')
        self.assertIn('来源待核对',self.tip('id')[1])

    def test_ambiguous_and_missing(self):
        self.editor.setPlainText('SELECT id, a.missing FROM ods.demo a JOIN dwd.other b ON a.id=b.id')
        self.assertIn('来源待核对',self.tip('id')[1])
        self.assertIn('未找到',self.tip('missing')[1])
        self.editor.ddl += '; CREATE TABLE ods.demo(id STRING)'
        self.assertIn('冲突',self.tip('missing')[1])
        self.editor.setPlainText('SELECT a.id FROM (')
        self.assertIsNone(self.tip('id'))

    def test_report_and_cache(self):
        from studio_sql import Report
        self.editor.dialect = 'starrocks'
        self.editor.setPlainText("SELECT 'id', b.id, b.dt FROM ods.other b -- ignored")
        with patch.object(self.module,'build_index',wraps=self.module.build_index) as build:
            self.assertIn('DDL',self.tip('id,')[1])
            self.assertIsNone(self.tip("id'"))
            self.assertIsNone(self.tip('ignored'))
            self.assertEqual(build.call_count,1)
            self.editor.check_report = Report(structures={'ods.other':dict(
                列=['id'],分区=['dt'],字段详情=['id INT 编号'],来源='模拟结构')})
            self.assertEqual(self.tip('id,'),('ods.other.id','id INT 编号','模拟结构'))
            self.assertEqual(build.call_count,2)
            self.editor.ddl = 'CREATE TABLE ods.other(id VARCHAR(32))'
            self.assertEqual(self.tip('id,')[2],'表结构 DDL')
            self.assertEqual(build.call_count,3)

    def test_actual_tooltip(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QHelpEvent
        from PySide6.QtWidgets import QToolTip
        d = self.editor
        d.ddl = "CREATE TABLE ods.demo(id BIGINT COMMENT '<编号>')"
        d.setPlainText("SELECT '😀' FROM "+chr(36)+"{ods}.demo a WHERE a.id=1")
        d.resize(720,160)
        d.show()
        self.app.processEvents()
        self.assertTrue(d.find('id'))
        c = d.textCursor()
        c.setPosition(c.selectionStart())
        pos = d.cursorRect(c).center()
        event = QHelpEvent(QEvent.ToolTip,pos,d.viewport().mapToGlobal(pos))
        with patch.object(QToolTip,'showText') as show:
            self.app.sendEvent(d.viewport(),event)
            self.assertEqual(show.call_count,1)
            self.assertIn('ods.demo.id',show.call_args.args[1])
            self.assertIn('&lt;编号&gt;',show.call_args.args[1])
        self.assertFalse(d.document().isModified())


if __name__=='__main__':
    unittest.main()
