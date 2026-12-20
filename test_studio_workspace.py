"""工作区恢复、丢弃和外部修改的离线回归。"""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6 import QtWidgets as W


class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=W.QApplication.instance() or W.QApplication([])

    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        shutil.copytree(Path(__file__).parent/'demo', self.root/'data')
        env=patch.dict(os.environ,FS_NAMER_HOME=str(self.root/'data'),
                       FS_AI_CONFIG=str(self.root/'local.json'))
        env.start()
        self.addCleanup(env.stop)
        import fs_agent
        kb=patch.object(fs_agent,'ROOT',self.root)
        kb.start()
        self.addCleanup(kb.stop)
        self.file=self.root/'示例.sql'
        self.file.write_text("SELECT (\n  42\n) AS sample;\n",encoding='utf8')
        self.w=self.window()
        self.s=self.w.studio
        self.s.open_paths([self.file])

    def window(self):
        import fs_tool_gui
        w=fs_tool_gui.ToolApp()
        self.addCleanup(w.assistant.db.close)
        self.addCleanup(w.hide)
        w.show()
        self.app.processEvents()
        return w

    def choose(self,caption):
        def click():
            box=W.QApplication.activeModalWidget()
            button=next((b for b in box.buttons() if b.text()==caption),None)
            if button:
                button.click()
            else:
                box.reject()
        QTimer.singleShot(0,click)

    def test_restore(self):
        s=self.s
        other=self.root/'second.hql'
        other.write_text('SELECT 100',encoding='utf8')
        s.open_paths([other,self.file])
        self.w.nav[1].click()
        d=s.doc()
        s.dialect.setCurrentText('StarRocks')
        s.project_toggle.click()
        s.show_result(2)
        s.toggle.click()
        s.ddl.setPlainText('CREATE TABLE t (n INT)')
        s.validation_input.setPlainText('private_value')
        d.folding.fold_all()
        cursor=d.textCursor()
        cursor.setPosition(3)
        d.setTextCursor(cursor)
        self.assertTrue(self.w.close())
        raw=s.workspace.path.read_text('utf8')
        self.assertFalse(any(x in raw for x in ['private_value','SELECT 100','CREATE TABLE']))
        w=self.window()
        t=w.studio
        self.assertIs(w.pages.currentWidget(),t)
        self.assertEqual(t.tabs.count(),2)
        self.assertEqual(t.doc().path,self.file)
        self.assertEqual(t.doc().dialect,'starrocks')
        self.assertEqual(t.doc().textCursor().position(),3)
        self.assertFalse(t.doc().document().findBlockByNumber(1).isVisible())
        self.assertEqual(t.workspace.recent(),[str(self.file),str(other)])
        self.assertFalse(t.project_toggle.isChecked())
        self.assertTrue(t.results.isVisible())
        self.assertTrue(t.toggle.isChecked())
        self.assertEqual(t.results.currentIndex(),2)
        self.assertFalse(t.doc().document().isModified())

    def test_cancel_and_discard(self):
        self.s.doc().insertPlainText('temp content')
        self.choose('取消')
        self.assertFalse(self.w.close())
        self.assertFalse(self.s.workspace.path.exists())
        self.choose('放弃')
        self.assertTrue(self.w.close())
        self.assertNotIn('temp content',self.s.workspace.path.read_text('utf8'))
        t=self.window().studio
        self.assertEqual(t.doc().toPlainText(),self.file.read_text('utf8'))

    def test_external_change(self):
        self.s.doc().insertPlainText('-- draft\n')
        self.s.ddl.setPlainText('CREATE TABLE demo (x INT)')
        before=self.file.read_bytes()
        self.choose('保留本地草稿')
        self.assertTrue(self.w.close())
        self.assertEqual(self.file.read_bytes(),before)
        self.file.write_text('SELECT 789',encoding='utf8')
        t=self.window().studio
        self.assertIsNone(t.doc().path)
        self.assertTrue(t.doc().document().isModified())
        self.assertTrue(t.doc().toPlainText().startswith('-- draft'))
        self.assertIn('demo',t.ddl.toPlainText())
        self.assertEqual(self.file.read_text('utf8'),'SELECT 789')

    def test_missing_and_untitled(self):
        self.s.add('SELECT 987','scratch.sql')
        self.choose('保留本地草稿')
        self.assertTrue(self.w.close())
        self.file.unlink()
        t=self.window().studio
        self.assertEqual(t.tabs.count(),1)
        self.assertIsNone(t.doc().path)
        self.assertEqual(t.doc().toPlainText(),'SELECT 987')
        self.assertTrue(t.doc().document().isModified())

    def test_same_file_keeps_baseline(self):
        self.s.doc().insertPlainText('-- draft\n')
        self.choose('保留本地草稿')
        self.assertTrue(self.w.close())
        t=self.window().studio
        self.assertEqual(t.doc().path,self.file)
        self.assertEqual(t.doc().base,self.file.read_text('utf8'))
        self.assertTrue(t.doc().document().isModified())
        self.assertTrue(t.save())
        self.assertTrue(self.file.read_text('utf8').startswith('-- draft'))


if __name__=='__main__':
    os.environ['QT_QPA_PLATFORM']='offscreen'
    unittest.main()
