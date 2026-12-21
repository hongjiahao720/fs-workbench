"""离线计算生成的表达式。用 SQLite TEXT 代替 Hive STRING，模拟 CONCAT_WS 跳过 NULL。"""
import re
import sqlite3
import unittest

from gen_sql_from_fs import resolve_field


class SqlPolicyTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.create_function('concat_ws', -1, lambda sep, *parts: sep.join(x for x in parts if x is not None))
        self.db.create_function('regexp_replace', 3, lambda s, pat, repl: re.sub(pat, repl, s) if s is not None else None)

    def value(self, target, calc, values):
        fields = [dict(pk='Y', src_col=c, tgt=c.lower(), src_table='MAIN', calc='') for c in 'XYZW']
        ctx = dict(main_alias='A', tbl2raw={'MAIN': 'A'}, inst={}, fields=fields)
        field = dict(fields[0], tgt=target, calc=calc, row=10, pk='')
        expr, _, error = resolve_field(field, ctx, dict(unresolved=[], custom=[]))
        self.assertIsNone(error)
        expr = expr.replace(' AS STRING)', ' AS TEXT)')
        return self.db.execute(f'SELECT {expr} FROM (SELECT ? X, ? Y, ? Z, ? W) A', values).fetchone()[0]

    def test_positions(self):
        rule = "分隔拼接：'^',A.X,A.Y,A.Z,A.W"
        for empty in (None, ''):
            values = ('cv', 'gn', empty, 'sdg')
            for target, calc in [('intgraid', ''), ('item_code', rule), ('item_name', rule)]:
                self.assertEqual(self.value(target, calc, values), 'cv^gn^^sdg')
        self.assertEqual(self.value('item_name', rule, (' cv ', 'gn ', ' ', ' sdg')), 'cv^gn^^sdg')
        self.assertIsNone(self.value('item_name', rule, (None, '', ' ', None)))
        self.assertEqual(self.value('intgraid', '', (None, '', None, '')), '^^^')

    def test_explicit_zero_removal(self):
        for rule in ('去前导0', '去除前导0', '去前导零', '去除前导零'):
            for raw, expected in [('000', '0'), ('00012A', '12A'), ('', ''), (None, None)]:
                self.assertEqual(self.value('item_no', rule, (raw, None, None, None)), expected)
        self.assertEqual(self.value('item_no', '', ('00012A', None, None, None)), '00012A')

    def test_custom_sql_keeps_numeric_comparison(self):
        raw = "CASE WHEN A.X = 1 THEN 'hit' END"
        self.assertEqual(self.value('item_type', raw, (1, None, None, None)), 'hit')
