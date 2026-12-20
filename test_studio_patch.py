"""离线投影补丁回归。样例仅使用虚构字段和表。"""
from pathlib import Path
import unittest

from fs_delta import Change, Model
import studio_patch as patch


def field(name,src=None,physical='ods_sample',alias='a'):
    return dict(tgt=name,src_col=src or name,physical=physical,alias=alias)


def change(kind,a,b):
    return Change(kind+':'+(b or a)['tgt'],kind,a,b,'',False)


ADD = change('新增',None,field('amount','amt'))
DROP = change('删除',field('unused'),None)
RENAME = change('改名',field('title'),field('label','title'))
EDIT = change('修改',field('code'),field('code','new_code'))
MOVE = change('调序',field('code'),field('code'))
MODEL = Model(Path('sample.xlsx'),'sample','dwd_demo',[],[])
HEAD = "INSERT OVERWRITE TABLE ${dwd}.dwd_demo PARTITION(dt) SELECT "
TAIL = ", '${g_biz_date}' AS dt FROM ${ods}.ods_sample a WHERE a.dt='${g_biz_date}';"


def ddl(names,partition=True):
    return ('CREATE TABLE dwd.dwd_demo ('+', '.join(n+' STRING' for n in names.split())+')'
            +(' PARTITIONED BY(dt STRING)' if partition else '')+';')


def args(sql,definition,*changes):
    return sql,definition,'hive',MODEL,MODEL,changes


def apply(sql,definition,*changes):
    return patch.build(*args(sql,definition,*changes),{c.key for c in changes})[0]


class PatchTests(unittest.TestCase):
    def test_mixed_preserves_script(self):
        prefix = '-- 中文与前置步骤\ncreate table tmp.keep as select 1 as x;\n'
        suffix = '\nselect 1 as unrelated;'
        sql = prefix+HEAD+'a.id, -- 原注释\n  a.title, a.code, a.unused'+TAIL+suffix
        definition = ddl('id label amount code')
        out = apply(sql,definition,ADD,DROP,EDIT,RENAME)
        self.assertTrue(out.startswith(prefix+HEAD+'a.id, -- 原注释\n'))
        self.assertTrue(out.endswith(TAIL+suffix))
        self.assertIn('a.title AS label',out)
        self.assertIn('a.amt AS amount',out)
        self.assertIn('a.new_code AS code',out)
        self.assertNotIn('unused',out)
        reasons = patch.review(*args(out,definition,ADD,DROP,EDIT,RENAME))
        self.assertEqual(len(reasons),4)
        self.assertTrue(all(s.startswith('已处理') for s in reasons.values()))

    def test_partial(self):
        sql = HEAD+'a.code, a.title'+TAIL
        values = args(sql,ddl('code title'),EDIT,RENAME)
        out,_ = patch.build(*values,{EDIT.key})
        self.assertEqual(out,HEAD+'a.new_code AS code, a.title'+TAIL)
        self.assertRaises(ValueError,patch.build,*values,set())
        self.assertRaises(ValueError,patch.build,*values,{'invalid'})

    def test_ddl_required_to_apply(self):
        sql = HEAD+'a.id'+TAIL
        for definition in ('',ddl('id'),ddl('other amount'),ddl('id amount other')):
            values = args(sql,definition,ADD)
            out,_,errors = patch.preview(*values,{ADD.key})
            self.assertTrue(errors)
            self.assertIn('a.amt AS amount',out)
            self.assertRaises(ValueError,patch.build,*values,{ADD.key})

    def test_static_partition(self):
        sql = HEAD.replace('(dt)',"(dt='${g_biz_date}')")+'a.id FROM ods.ods_sample a'
        self.assertEqual(apply(sql,ddl('id amount'),ADD),
                         sql.replace('a.id','a.id, a.amt AS amount'))

    def test_partition_conflict(self):
        sql = HEAD+'a.id'+TAIL
        self.assertRaises(ValueError,apply,sql.replace('PARTITION(dt)','PARTITION(ds)'),ddl('id amount'),ADD)
        self.assertRaises(ValueError,apply,sql.replace(' AS dt',' AS ds'),ddl('id amount'),ADD)

    def test_union_bound_per_branch(self):
        sql = HEAD+'a.code'+TAIL[:-1]+' UNION ALL SELECT b.code'+TAIL.replace(' a WHERE a.',' b WHERE b.')
        out = apply(sql,ddl('code'),EDIT)
        self.assertEqual(out,sql.replace('.code','.new_code AS code'))
        mixed = sql.replace('ods_sample b','other_table b')
        self.assertRaises(ValueError,apply,mixed,ddl('code'),EDIT)
        self.assertRaises(ValueError,apply,sql.replace('UNION ALL','UNION'),ddl('code'),EDIT)
        self.assertRaises(ValueError,apply,sql.replace('b.code','b.new_code AS code'),ddl('code'),EDIT)

    def test_order_by_ddl_only(self):
        sql = HEAD+'a.code, a.id'+TAIL
        self.assertEqual(apply(sql,ddl('id code'),MOVE),HEAD+'a.id, a.code'+TAIL)
        reasons = patch.review(*args(sql,ddl('code id'),MOVE))
        self.assertTrue(reasons[MOVE.key].startswith('已处理'))
        self.assertRaises(ValueError,apply,sql,ddl('id code amount'),ADD)
        self.assertRaises(ValueError,apply,sql,'',MOVE)

    def test_source_schema(self):
        sql = HEAD+'a.id'+TAIL
        definition = ddl('id amount')+'CREATE TABLE ods.ods_sample (id int);'
        self.assertRaises(ValueError,apply,sql,definition,ADD)

    def test_protect_existing_logic(self):
        for expr in ('upper(a.code) as code','a.other AS code','a.code,a.code',
                     'a.*','a.code, concat(code, code) AS label','distinct a.code',
                     'a.code /* keep */ AS code'):
            sql = HEAD+expr+TAIL
            self.assertIn(EDIT.key,patch.review(*args(sql,ddl('code'),EDIT)))
            self.assertRaises(ValueError,apply,sql,ddl('code'),EDIT)
        sql = HEAD+'a.id, amount*2 AS total'+TAIL
        self.assertRaises(ValueError,apply,sql,ddl('id amount total'),ADD)

    def test_keep_nested_commas_and_join(self):
        sql = (HEAD+"concat(a.id, ',', b.id) AS id, a.code"+TAIL).replace(
            ' WHERE',' LEFT JOIN ods.more b ON a.id=b.id WHERE')
        self.assertEqual(apply(sql,ddl('id code'),EDIT),sql.replace('a.code','a.new_code AS code'))

    def test_reject_ambiguous(self):
        sql = HEAD+'a.code'+TAIL
        for text in (sql+sql,sql.replace('dwd_demo','dwd_other'),
                     sql.replace('ods_sample a','(select code,dt from src) a'),
                     sql.replace('dwd_demo ','dwd_demo(code) ')):
            self.assertRaises(ValueError,apply,text,ddl('code'),EDIT)
        self.assertRaises(ValueError,apply,sql,ddl('code')*2,EDIT)

    def test_generator_layout(self):
        head = HEAD.rstrip()+'\r\n    '
        tail = "\r\n    , '${g_biz_date}' AS dt -- 日期\r\nFROM ods.ods_sample a;"
        first = 'a.id  AS id   -- 编号'
        second = 'a.code   AS code    -- 编码'
        sep = '\r\n    , '
        sql = head+first+sep+second+tail
        self.assertEqual(apply(sql,ddl('code id'),MOVE),head+second+sep+first+tail)
        out = apply(sql,ddl('id amount code'),EDIT,ADD)
        self.assertEqual(out,head+first+sep+'a.amt AS amount'+sep+second.replace('a.code','a.new_code')+tail)
        delete = change('删除',field('code'),None)
        self.assertEqual(apply(sql,ddl('id'),delete),head+first+tail)

    def test_self_join(self):
        sql = HEAD+'a.id'+TAIL
        new = dict(field('amount','amt',alias='b'),self_join=True)
        add = change('新增',None,new)
        self.assertRaises(ValueError,apply,sql,ddl('id amount'),add)
        sql = sql.replace(' WHERE',' LEFT JOIN ods.ods_sample b ON a.id=b.id WHERE')
        self.assertIn('b.amt AS amount',apply(sql,ddl('id amount'),add))

    def test_direct_filtered_subquery(self):
        sql = (HEAD+'a.id'+TAIL).replace(' WHERE',
            ' LEFT JOIN (SELECT id, amt FROM ods.more WHERE enabled=1) b ON a.id=b.id WHERE')
        add = change('新增',None,field('amount','amt','more','b'))
        self.assertEqual(apply(sql,ddl('id amount'),add),sql.replace('a.id,','a.id, b.amt AS amount,'))
        for source in ('id','id, total AS amt','id, sum(amt) AS amt'):
            self.assertRaises(ValueError,apply,sql.replace('id, amt',source),ddl('id amount'),add)

    def test_multiple_deletions(self):
        sql = HEAD+'a.x, a.y, a.id, a.z'+TAIL
        changes = [change('删除',field(k),None) for k in ('x','y','z')]
        self.assertEqual(apply(sql,ddl('id'),*changes),HEAD+'a.id'+TAIL)

    def test_combined_static_and_dynamic_partitions(self):
        sql = (HEAD+'a.id'+TAIL).replace('(dt)',"(region='demo',dt)")
        definition = ddl('id amount').replace('(dt STRING)','(region STRING,dt STRING)')
        self.assertEqual(apply(sql,definition,ADD),sql.replace('a.id,','a.id, a.amt AS amount,'))
        self.assertRaises(ValueError,apply,sql.replace("region='demo',dt","dt,region='demo'"),definition,ADD)

    def test_unpartitioned_and_incomplete_ddl(self):
        sql = 'INSERT INTO dwd.dwd_demo SELECT a.code FROM ods.ods_sample AS a;'
        self.assertEqual(apply(sql,ddl('code',False),EDIT),sql.replace('a.code','a.new_code AS code'))
        self.assertRaises(ValueError,apply,sql,'CREATE TABLE dwd.dwd_demo(id, code STRING);',EDIT)

    def test_known_alias_collision(self):
        sql = (HEAD+'a.id'+TAIL).replace(' WHERE',' LEFT JOIN ods.more b ON a.id=b.id WHERE')
        add = change('新增',None,field('amount','amt',alias='b'))
        self.assertRaises(ValueError,apply,sql,ddl('id amount'),add)

    def test_preserve_quoted_source_and_alias(self):
        sql = HEAD+'a.`title` as old_label, a.code as `CODE`'+TAIL
        rename = change('改名',field('old_label','title'),field('new_label','title'))
        expected = sql.replace('old_label','new_label').replace('a.code','a.new_code')
        self.assertEqual(apply(sql,ddl('new_label code'),rename,EDIT),expected)

    def test_change_existing_join_source(self):
        sql = (HEAD+'a.code'+TAIL).replace(' WHERE',' LEFT JOIN ods.more b ON a.id=b.id WHERE')
        edit = change('修改',field('code'),field('code','new_code','more','b'))
        self.assertEqual(apply(sql,ddl('code'),edit),sql.replace('a.code','b.new_code AS code'))

    def test_manual(self):
        manual = Change('manual','待核对',None,None,'人工核对',True)
        sql = HEAD+'a.id'+TAIL
        self.assertEqual(patch.review(*args(sql,ddl('id'),manual)),{'manual':'人工核对'})
        self.assertRaises(ValueError,apply,sql,ddl('id'),manual)


if __name__=='__main__':
    unittest.main()
