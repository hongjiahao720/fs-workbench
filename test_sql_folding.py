"""编辑器折叠与括号匹配的离线回归。"""
import os
import unittest
from unittest.mock import patch

from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt, QPoint
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest

from fs_ui import SqlEditor, SqlColors
from sql_folding import scan


SCRIPT = """WITH base AS (
  SELECT
    id,
    CASE
      WHEN amount > 0 THEN sum(amount)
      ELSE 0
    END AS total
  FROM src
)
SELECT * FROM base"""


class Editing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ,QT_QPA_PLATFORM='offscreen'):
            cls.app = W.QApplication.instance() or W.QApplication([])

    def setUp(self):
        self.view = v = SqlEditor()
        v.setReadOnly(False)
        v.colors = SqlColors(v.document())
        v.setPlainText(SCRIPT)
        v.enable_folding()
        self.fold = v.folding
        self.doc = v.document()
        v.resize(650,350)
        v.show()
        v.setFocus()
        self.app.processEvents()
        self.addCleanup(v.close)

    def visible(self):
        return [i for i in range(self.doc.blockCount()) if self.doc.findBlockByNumber(i).isVisible()]

    def test_lexer(self):
        script = """SELECT '😊(''(', ")", `[`, '(\\'[' -- ]
            /* ) ]
            FROM
            */
            , array[func(2)]
            , ${dt}
        FROM t"""
        pairs,ranges = scan(script)
        self.assertEqual(ranges,{0:6,1:3})
        self.assertEqual(len(pairs),6)
        self.assertNotIn(None,pairs.values())
        self.assertIn(script.index('[',script.index('array'))+1,pairs)
        self.assertEqual(scan('( [ ) ]')[0],{0:None,2:None,4:None,6:None})
        self.assertFalse(scan("SELECT 'unterminated (")[0])

    def test_gutter_and_hidden_find(self):
        self.assertEqual(self.fold.ranges,{0:8,1:7,3:6})
        cursor = QTextCursor(self.doc.findBlockByNumber(1))
        QTest.mouseClick(self.view.numbers,Qt.LeftButton,Qt.NoModifier,
                         QPoint(self.view.numbers.width()-10,self.view.cursorRect(cursor).center().y()))
        self.assertEqual(self.visible(),[0,1,7,8,9])
        self.assertEqual(self.view.toPlainText(),SCRIPT)
        self.assertFalse(self.doc.isModified())
        self.assertTrue(self.view.find('amount'))
        self.assertEqual(self.visible(),list(range(10)))
        self.assertEqual(self.view.textCursor().selectedText(),'amount')

    def test_nested(self):
        self.fold.fold_all()
        self.assertEqual(self.visible(),[0,8,9])
        self.fold.toggle(0)
        self.assertEqual(self.visible(),[0,1,7,8,9])
        self.fold.toggle(1)
        self.assertEqual(self.visible(),[0,1,2,3,6,7,8,9])
        self.fold.unfold_all()
        self.assertEqual(self.visible(),list(range(10)))
        self.fold.restore([0,3,99])
        self.assertEqual(self.fold.collapsed,{0,3})
        self.view.setTextCursor(QTextCursor(self.doc.findBlockByNumber(5)))
        self.assertEqual(self.visible(),list(range(10)))
        self.assertFalse(self.doc.isModified())

    def test_selection_and_replacement(self):
        v = self.view
        self.fold.toggle(1)
        v.setTextCursor(QTextCursor(self.doc.findBlockByNumber(1)))
        QTest.keyClick(v,Qt.Key_Down,Qt.ShiftModifier)
        self.assertIn('amount',v.textCursor().selectedText())
        self.assertFalse(self.fold.collapsed)
        v.moveCursor(QTextCursor.Start)
        self.fold.fold_all()
        QTest.keyClick(v,Qt.Key_A,Qt.ControlModifier)
        self.assertEqual(v.textCursor().selectedText().replace('\u2029','\n'),SCRIPT)
        self.assertFalse(self.fold.collapsed)
        v.insertPlainText('SELECT 1')
        self.assertEqual(v.toPlainText(),'SELECT 1')
        v.undo()
        self.assertEqual(v.toPlainText(),SCRIPT)

    def test_fold_boundary(self):
        v = self.view
        for line,key in [(1,Qt.Key_Delete),(7,Qt.Key_Backspace)]:
            self.fold.toggle(1)
            v.setTextCursor(QTextCursor(self.doc.findBlockByNumber(line)))
            if key==Qt.Key_Delete:
                v.moveCursor(QTextCursor.EndOfLine)
            QTest.keyClick(v,key)
            self.assertFalse(self.fold.collapsed)
            self.assertEqual(v.toPlainText(),SCRIPT)

    def test_shortcuts_and_pairs(self):
        c = self.view.textCursor()
        c.setPosition(SCRIPT.index('('))
        self.view.setTextCursor(c)
        self.assertEqual(len(self.view.extraSelections()),3)
        ctrl_shift = Qt.ControlModifier | Qt.ShiftModifier
        QTest.keyClick(self.view,Qt.Key_BracketLeft,ctrl_shift)
        self.assertEqual(self.visible(),[0,8,9])
        QTest.keyClick(self.view,Qt.Key_BracketRight,ctrl_shift)
        self.assertEqual(self.visible(),list(range(10)))
        QTest.keyClick(self.view,Qt.Key_Backslash,ctrl_shift)
        self.assertEqual(self.view.textCursor().blockNumber(),8)
        self.view.setPlainText('SELECT (')
        self.view.moveCursor(QTextCursor.End)
        QTest.qWait(180)
        self.assertEqual(len(self.view.extraSelections()),2)
        self.fold.jump()
        self.assertEqual(self.view.textCursor().position(),8)

    def test_edit_and_undo(self):
        self.fold.toggle(3)
        self.view.insertPlainText('-- header\n')
        QTest.qWait(180)
        self.assertEqual(self.fold.collapsed,{4})
        self.assertNotIn(5,self.visible())
        self.view.undo()
        QTest.qWait(180)
        self.assertEqual(self.view.toPlainText(),SCRIPT)
        self.assertEqual(self.fold.collapsed,{3})
        self.view.setPlainText('SELECT 1')
        QTest.qWait(180)
        self.assertEqual(self.visible(),[0])
        self.assertFalse(self.fold.collapsed)

    def test_single_line_after_clear(self):
        for _ in range(10):
            self.view.setPlainText('')
            self.app.processEvents()
            self.view.insertPlainText('SELECT (1)')
            self.fold.refresh()
            self.app.processEvents()
            self.assertTrue(self.view.numbers.isVisible())
            self.assertEqual(len(self.view.extraSelections()),3)


if __name__=='__main__':
    unittest.main()
