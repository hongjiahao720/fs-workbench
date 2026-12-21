"""独立验证新增字段与已有物理列的命名边界。"""
import unittest
from unittest.mock import patch

import fs_norm
import naming_v5 as names


class NamingPolicyTests(unittest.TestCase):
    def setUp(self):
        roots = {"含税": "tax", "不": "not", "未税": "untaxed", "金额": "amt",
                 "业务": "buss", "货币": "curr", "集团货币": "group_curr",
                 "销售订单": "sale_order", "销售": "sales", "订单": "doc",
                 "时间": "time", "申请": "apply", "插入": "ins", "数据": "data",
                 "人": "person", "箱": "box", "数": "num", "部门": "dept",
                 "一级": "lev1", "名称": "name"}
        self.enterContext(patch.multiple(names, _SHORT=roots, _MX=max(map(len, roots)),
                                        _STD={}, _HIST={}, _MAN={}, _EX_ALL={}, _EX_OLD={},
                                        PERSON_WORDS=(), SPLIT_WORDS=()))

    def test_tax_and_currency(self):
        for cn, expected in [
                ("含税集团货币金额", "taxed_group_curr_amt"),
                ("业务货币含税金额", "taxed_buss_curr_amt"),
                ("含税金额", "taxed_amt"), ("金额含税", "amt_taxed"),
                ("不含税业务货币金额", "untaxed_buss_curr_amt"),
                ("未税金额", "untaxed_amt")]:
            with self.subTest(cn=cn):
                self.assertEqual(names.suggest(cn)["name"], expected)

    def test_reuse(self):
        cn = "含税业务货币金额"
        old = "tax_buss_curr_amt"
        names._HIST[cn] = dict(name=old, conf="中(唯一)", n=1)
        self.assertEqual(names.suggest(cn)["name"], "taxed_buss_curr_amt")
        self.assertEqual(names.suggest(cn, "old")["name"], old)
        names._STD[cn] = "buss_curr_tax_amt"
        self.assertEqual(names.suggest(cn)["name"], "taxed_buss_curr_amt")
        self.assertEqual(names.suggest(cn, "old")["name"], "buss_curr_tax_amt")
        names._MAN[cn] = "manual_name"
        self.assertEqual(names.suggest(cn)["name"], "manual_name")
        names._STD["不含税金额"] = "untax_amt"
        self.assertEqual(names.suggest("不含税金额")["name"], "untax_amt")

    def test_level_time_and_compounds(self):
        self.assertEqual(names.suggest("一级部门名称")["name"], "dept_name_lev1")
        names._STD["二级部门名称"] = "two_level_dept_name"
        names._STD["三级部门名称"] = "dept_lev3_name"
        self.assertEqual(names.suggest("二级部门名称")["name"], "dept_name_lev2")
        self.assertEqual(names.suggest("三级部门名称")["name"], "dept_name_lev3")
        self.assertEqual(names.suggest("四级部门名称")["name"], "dept_name_lev4")
        self.assertEqual(names.suggest("5级部门名称")["name"], "dept_name_lev5")
        self.assertEqual(names.suggest("申请时间")["name"], "apply_tm")
        names._HIST["申请时间"] = dict(name="appl_time", conf="中(唯一)", n=1)
        self.assertEqual(names.suggest("申请时间")["name"], "appl_tm")
        for cn in ("插入时间", "插入日期时间", "数据插入时间"):
            self.assertEqual(names.suggest(cn)["name"], "ins_dt")
            self.assertFalse(names.suggest(cn)["flags"])
        self.assertEqual(names.suggest("销售订单")["name"], "sale_order")

    def test_weak_roots(self):
        for cn in "单人件月年产费量期":
            self.assertEqual(names.suggest(cn)["name"], "")
            self.assertEqual(names.suggest(cn)["source"], "★待确认")
        self.assertEqual(names.suggest("箱数")["name"], "box_qty")
        self.assertEqual(names.suggest("数")["name"], "qty")
        names._MAN["人"] = "staff"
        self.assertEqual(names.suggest("人")["name"], "staff")

    def test_hu(self):
        with patch.object(fs_norm, "TERMS", {"HU": {"置信度": "已确认"}}):
            prompts = [x[0] for x in fs_norm.blockers("托盘HU")]
            self.assertTrue(any("托盘" in x for x in prompts))
            self.assertFalse(any("HU是什么意思" in x for x in prompts))


if __name__ == "__main__":
    unittest.main()
