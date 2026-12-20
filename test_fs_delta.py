"""R5 单份 FS 解析回归，仅使用临时生成的模拟数据。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import openpyxl
from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill

from fs_delta import Change, _risk, mark_changes, read_model


ID = ['编号','item_id','ITEM','id','Y','STRING']
NAME = ['名称','item_name','ITEM','name','','STRING']
CODE = ['代码','item_code','A','code','','STRING']


class DeltaTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def workbook(self,filename,rows,**edits):
        book = openpyxl.Workbook()
        ws = book.active
        ws.title = '模型示例'
        ws.append(['数据来源表'])
        ws.append(['来源系统','英文表名','表别名','中台表名','过滤条件','备注'])
        ws.append(['DEMO','ITEM','A','ods_item_df',"A.is_valid='1'"])
        ws.append(['模型逻辑概述'])
        ws.append(['序号','英文表名','应用场景','中文含义'])
        ws.append([1,'dwd_sample_item_df','模拟','示例'])
        ws.append(['模型逻辑详情'])
        ws.append(['序号','字段名称','英文名称','来源表','来源字段','主键','数据类型',
                   '计算逻辑','关联关系','业务逻辑','获取方式','字段长度','小数点'])
        for seq,row in enumerate(rows,1):
            ws.append([seq]+row if row else [])
        for cell,value in edits.items():
            ws[cell] = value
        path = self.folder / filename
        book.save(path)
        book.close()
        return path

    def test_snapshot_is_read_only(self):
        path = self.workbook('sample.xlsx',[ID,NAME,CODE])
        original = path.read_bytes()
        a = read_model(path)
        self.assertEqual(a.path,path.resolve())
        self.assertEqual(a.table,'dwd_sample_item_df')
        self.assertEqual(a.fields[1]['physical'],'ods_item_df')
        self.assertEqual(a.fields[2]['alias'],'A')
        self.assertEqual(a.fields[0]['dtype'],'STRING')
        self.assertEqual(a,read_model(path))
        self.assertEqual(original,path.read_bytes())
        self.workbook('sample.xlsx',[ID,NAME])
        self.assertNotEqual(a.version,read_model(path).version)

    def test_field_metadata(self):
        model = read_model(self.workbook('current.xlsx',[NAME],G9='DECIMAL',F9='Y',L9=16,M9=2,
                                         H9='round(A.amount,2)',J9='保留两位小数'))
        f = model.fields[0]
        self.assertEqual((f['dtype'],f['length'],f['scale']),('DECIMAL','16','2'))
        self.assertEqual((f['calc'],f['biz']),('round(A.amount,2)','保留两位小数'))
        self.assertIn('主键',_risk(f))

    def test_model_notes(self):
        model = read_model(self.workbook('current.xlsx',[NAME],I9='A.id=B.id'))
        notes = '\n'.join(model.notes)
        for value in ('ods_item_df',"A.is_valid='1'",'A.id=B.id'):
            self.assertIn(value,notes)

    def test_reject_incomplete_or_ambiguous_model(self):
        with self.assertRaisesRegex(ValueError,'空行'):
            read_model(self.workbook('gap.xlsx',[ID,[],NAME]))
        with self.assertRaisesRegex(ValueError,'多个目标表'):
            read_model(self.workbook('models.xlsx',[ID],B7='dwd_other_df'))
        with self.assertRaisesRegex(ValueError,'重复出现明细表头'):
            read_model(self.workbook('header.xlsx',[ID,NAME],A10='序号',B10='字段名称',C10='英文名称'))

    def test_workbook_with_multiple_model_sheets(self):
        path = self.workbook('multi.xlsx',[ID,NAME])
        book = openpyxl.load_workbook(path)
        book.copy_worksheet(book.active)
        book.save(path)
        book.close()
        with self.assertRaisesRegex(ValueError,'多个模型工作表'):
            read_model(path)

    def test_duplicate_source_is_not_a_direct_mapping(self):
        rows = [ID,NAME]
        edits = dict(A4='DEMO',B4='ITEM',C4='B',D4='ods_item_extra_df',E10='new_name')
        model = read_model(self.workbook('ambiguous.xlsx',rows,**edits))
        self.assertIn('来源无法唯一定位',_risk(model.fields[1]))

    def test_self_join_needs_exact_sql_alias(self):
        edits = dict(A4='DEMO',B4='ITEM',C4='B',D4='ods_item_df',D10='B')
        field = read_model(self.workbook('join.xlsx',[CODE,NAME],**edits)).fields[1]
        self.assertTrue(field['self_join'])
        self.assertEqual(field['alias'],'B')

    def marked_model(self):
        path = self.workbook('current.xlsx',[ID,NAME,CODE],N8='备注',N10='核对口径')
        book = openpyxl.load_workbook(path)
        ws = book.active
        ws['B10'].fill = PatternFill('solid',fgColor='FFFF00')
        ws['C10'].font = Font(color='FF0000',strike=True)
        ws['D10'].comment = Comment('开发核实\n来源字段','ITBP')
        ws['B11'].font = Font(color='0070C0')
        book.save(path)
        book.close()
        original = path.read_bytes()
        model = read_model(path)
        self.assertEqual(original,path.read_bytes())
        return model

    def test_marks_without_sql(self):
        current = self.marked_model()
        self.assertEqual(current.fields[0]['marks'],[])
        self.assertCountEqual(current.fields[1]['marks'],[
            '填充 #FFFF00','字体色 #FF0000','批注 D10 · 开发核实 来源字段','删除线','备注 · 核对口径'])
        pending = mark_changes(current,[])
        self.assertEqual([c.new['row'] for c in pending],[10,11])
        self.assertTrue(all(c.manual and c.kind=='待核对' for c in pending))
        self.assertIn('字体色 #0070C0',pending[1].new['marks'])
        self.assertIn('核对 FS 标记',pending[1].reason)

    def test_marks_merge_with_sql_changes(self):
        current = self.marked_model()
        original = [Change(str(f['row']),'修改',None,f,'来源字段有差异',False)
                    for f in current.fields]
        merged = mark_changes(current,original)
        self.assertEqual([c.key for c in merged],['10','11','9'])
        self.assertEqual([c.manual for c in merged],[True,False,False])
        self.assertIn('来源字段有差异',merged[0].reason)
        self.assertIn('删除线',merged[0].reason)
        self.assertFalse(original[1].manual)

    def test_marks_preserve_missing_and_duplicate_names(self):
        model = read_model(self.workbook('empty.xlsx',[ID,NAME,CODE],C9=None,C10='ITEM_CODE'))
        changes = mark_changes(model,[])
        self.assertEqual([c.new['row'] for c in changes],[9,10,11])
        self.assertTrue(all(c.manual and '英文名' in c.reason for c in changes))

    def test_comments_outside_data_columns(self):
        path = self.workbook('wide.xlsx',[ID,NAME,CODE])
        book = openpyxl.load_workbook(path)
        ws = book.active
        ws['AZ10'].comment = Comment('请核实','ITBP')
        ws['CZ11'].fill = PatternFill('solid',fgColor='FFFF00')
        book.save(path)
        book.close()
        pending, = mark_changes(read_model(path),[])
        self.assertEqual(pending.new['marks'],['批注 AZ10 · 请核实'])

    def test_ignore_template_styles(self):
        path = self.workbook('template.xlsx',[ID,NAME,CODE,['版本','version','ITEM','version']])
        book = openpyxl.load_workbook(path)
        ws = book.active
        for row in range(9,13):
            ws.cell(row,1).fill = PatternFill('solid',fgColor='B0C4DE')
            ws.cell(row,2).font = Font(color='112233')
            if row%2:
                ws.cell(row,3).fill = PatternFill('solid',fgColor='E0EEEE')
        ws['D10'].font = Font(color='000000')
        book.save(path)
        book.close()
        self.assertEqual(mark_changes(read_model(path),[]),[])


if __name__ == '__main__':
    unittest.main()
