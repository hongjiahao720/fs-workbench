"""R5 工作簿比较回归，仅使用临时生成的模拟数据。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import openpyxl

from fs_delta import compare, read_model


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

    def changes(self,old,new,**edits):
        a = read_model(self.workbook('old.xlsx',old))
        b = read_model(self.workbook('new.xlsx',new,**edits))
        changes = compare(a,b)
        self.assertEqual(len(set(c.key for c in changes)),len(changes))
        return changes

    def test_snapshot_is_read_only(self):
        path = self.workbook('sample.xlsx',[ID,NAME,CODE])
        original = path.read_bytes()
        a = read_model(path)
        self.assertEqual(a.path,path.resolve())
        self.assertEqual(a.table,'dwd_sample_item_df')
        self.assertEqual(a.fields[1]['physical'],'ods_item_df')
        self.assertEqual(a.fields[2]['alias'],'A')
        self.assertEqual(a.fields[0]['dtype'],'STRING')
        self.assertEqual(compare(a,read_model(path)),[])
        self.assertEqual(original,path.read_bytes())
        self.workbook('sample.xlsx',[ID,NAME])
        self.assertNotEqual(a.version,read_model(path).version)

    def test_direct_changes_and_rename(self):
        rows = [ID,NAME,CODE]
        for addr,value,kind in [('E10','name_text','修改'),('C10','label','改名')]:
            with self.subTest(addr=addr):
                change, = self.changes(rows,rows,**{addr:value})
                self.assertEqual(change.kind,kind)
                self.assertIn(value,change.reason)
                self.assertFalse(change.manual)
        changes = self.changes([NAME,CODE],[ID,NAME])
        self.assertEqual([c.kind for c in changes],['新增','删除'])
        self.assertTrue(changes[0].manual)
        self.assertFalse(changes[1].manual)

    def test_reorder_only_relative_to_retained_columns(self):
        changes = self.changes([ID,NAME,CODE],[ID,CODE,NAME])
        self.assertEqual([c.kind for c in changes],['调序','调序'])
        self.assertTrue(all(not c.manual and 'DDL' in c.reason for c in changes))
        change, = self.changes([ID,NAME],[CODE,ID,NAME])
        self.assertEqual(change.kind,'新增')

    def test_manual_metadata(self):
        for addr,value in [('G9','DOUBLE'),('F9','Y'),('H9','upper(A.name)'),
                           ('J9','忽略大小写'),('L9',16),('M9',2)]:
            with self.subTest(addr=addr):
                change, = self.changes([NAME],[NAME],**{addr:value})
                self.assertTrue(change.manual)
                self.assertIn(str(value),change.reason)

    def test_global_review(self):
        changes = self.changes([NAME],[NAME],D3='ods_item_v2_df',E3=None,I9='A.id=B.id')
        review = changes[0]
        self.assertIsNone(review.old)
        self.assertIsNone(review.new)
        self.assertTrue(review.manual)
        for value in ('ods_item_df','ods_item_v2_df',"A.is_valid='1'",'A.id=B.id'):
            self.assertIn(value,review.reason)

    def test_uncertain_changes_never_delete(self):
        for edits in [dict(C10=None),dict(C10='ITEM_ID'),dict(C10='new_name',E10='new_col'),
                      dict(C10='new_name',B10='新名称')]:
            with self.subTest(edits=edits):
                changes = self.changes([ID,NAME],[ID,NAME],**edits)
                self.assertTrue(changes)
                self.assertTrue(all(c.kind=='待核对' and c.manual for c in changes))

    def test_reject_incomplete_or_different_model(self):
        with self.assertRaisesRegex(ValueError,'目标表不一致'):
            self.changes([ID],[ID],B6='dwd_another_df')
        with self.assertRaisesRegex(ValueError,'空行'):
            self.changes([ID,NAME],[ID,[],NAME])
        with self.assertRaisesRegex(ValueError,'多个目标表'):
            self.changes([ID],[ID],B7='dwd_other_df')
        with self.assertRaisesRegex(ValueError,'重复出现明细表头'):
            self.changes([ID],[ID,NAME],A10='序号',B10='字段名称',C10='英文名称')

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
        changes = self.changes(rows,rows,**edits)
        self.assertTrue(all(c.manual for c in changes))
        self.assertIn('来源无法唯一定位',changes[-1].reason)

    def test_self_join_needs_exact_sql_alias(self):
        edits = dict(A4='DEMO',B4='ITEM',C4='B',D4='ods_item_df',D10='B')
        changes = self.changes([CODE],[CODE,NAME],**edits)
        field = changes[-1].new
        self.assertTrue(field['self_join'])
        self.assertEqual(field['alias'],'B')


if __name__ == '__main__':
    unittest.main()
