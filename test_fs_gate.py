"""结构与生成回归。只创建临时 FS，使用临时演示词库。"""
import os
import re
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import openpyxl
import sqlglot


class GateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        shutil.copytree(Path(__file__).parent / "demo", cls.root / "data")
        env = patch.dict(os.environ, FS_NAMER_HOME=str(cls.root / "data"),
                         FS_AI_CONFIG=str(cls.root / "disabled.json"))
        env.start()
        cls.addClassCleanup(env.stop)
        import fs_workbench
        cls.wb = fs_workbench

    def setUp(self):
        self.path = self.root / "sample.xlsx"
        self.book = openpyxl.Workbook()
        self.addCleanup(self.book.close)
        s = self.sheet = self.book.active
        s.title = "客户明细"
        s.append(["数据来源表"])
        s.append(["来源系统", "英文表名", "表别名", "中台表名", "备注"])
        s.append(["DEMO", "MAIN", "A", "ods_a_df"])
        s.append(["DEMO", "DETAIL", "B", "ods_b_df"])
        s.append(["模型逻辑概述"])
        s.append(["序号", "英文表名", "中文含义", "应用场景", "备注"])
        s.append([1, "dwd_sal_test_df", "示例模型", "测试"])
        s.append(["模型逻辑详情"])
        s.append(["序号", "字段名称", "字段标准", "主键", "来源表", "来源字段", "关联关系", "计算逻辑", "备注"])
        s.append([1, "客户编号", "customer_no", "Y", "MAIN", "ID"])
        s.append([2, "名称", "customer_name", "", "DETAIL", "NAME", "A.ID=B.ID"])

    def process(self, ok=True, **settings):
        self.book.save(self.path)
        original = self.path.read_bytes()
        s = self.wb.run_structure(str(self.path), settings)
        h = self.wb.run_hive_sql(str(self.path), settings)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.root.rglob("*.sql")), [])
        self.assertEqual(s["passed"], ok, s["issues"])
        self.assertEqual(h["status"], "sql" if ok else "blocked", h)
        self.assertEqual(bool(s["check_sql"]), ok)
        self.assertEqual(bool(h["sql"]), ok)
        if not ok:
            return " ".join(i["where"] for i in s["issues"] if i["level"] == "阻断")
        self.assertTrue(sqlglot.parse(s["check_sql"], read="starrocks"))
        self.assertTrue(sqlglot.parse(re.sub(r'\$\{(dwd|dws|ads)\}', r'\1', h["sql"]), read="hive"))
        return s["check_sql"], h["sql"]

    def test_sheet(self):
        import fs_model_name
        intro = self.book.create_sheet("DWD-说明", 0)
        intro.append(["数据来源表"])
        self.process()
        self.assertEqual(fs_model_name.read_info(self.path)["cn"], "示例模型")
        fs_model_name.apply_table(self.path, "dwd_sal_example_df")
        self.assertEqual(fs_model_name.read_info(self.path)["tbl_en"], "dwd_sal_example_df")
        self.book.copy_worksheet(self.sheet).title = "另一份模型"
        self.book.save(self.path)
        with self.assertRaisesRegex(ValueError, "客户明细.*另一份模型"):
            fs_model_name.apply_table(self.path, "dwd_sal_other_df")
        with self.assertRaisesRegex(ValueError, "拆分"):
            self.wb.run_structure(self.path, {})

    def test_nonstandard_headers(self):
        import fs_model_name
        self.book.create_sheet("说明", 0)
        self.sheet["A5"] = "表信息"
        self.sheet["B9"] = "字段标准中文"
        self.sheet["C9"] = "标准英文字段名称"
        self.process()
        self.assertEqual(fs_model_name.read_info(self.path)["tbl_en"], "dwd_sal_test_df")

    def test_filters(self):
        self.sheet["E3"] = "仅保留 A.ACTIVE = '1'"
        self.sheet["F2"] = "过滤条件"
        self.sheet["F4"] = "LANG='01'"
        self.sheet["G11"] = "MAIN-ID=DETAIL-ID"
        c, h = self.process()
        self.assertIn("A.dt = '${g_biz_date}' AND A.ACTIVE = '1'", h)
        self.assertIn("WHERE dt = '${g_biz_date}' AND LANG = '01') B", h)
        self.assertEqual(c.count("A.ACTIVE = '1'"), 2)
        self.assertEqual(c.count("ACTIVE = '1'"), 3)
        self.assertEqual(c.count("LANG = '01'"), 2)
        self.assertNotIn("B.LANG", c)
        self.sheet["D3"] = "ods_a_di"
        self.sheet["D4"] = "ods_b_di"
        c, h = self.process(quick=True)
        self.assertIn("WHERE A.ACTIVE = '1'", h)
        self.assertIn("WHERE LANG = '01'", c)
        self.assertNotIn("WHERE dt =", c + h)
        self.assertNotIn("A.dt =", c + h)

    def test_no_silent_loss(self):
        for addr, text in [("E3", "按时间去重，仅取最新"), ("E4", "只保留有效行"),
                           ("E3", "过滤条件：B.X=2"), ("E3", "过滤：X=1 OR X=2"),
                           ("E4", "STATUS='1';DROP TABLE xx"), ("E7", "只取有效记录"),
                           ("E4", "dt='2026-01-01'"), ("E4", "A.FLAG=1"),
                           ("I11", "WHERE FLAG='1'"), ("G11", "A.ID=B.ID AND B.LANG=1 OR B.LANG=2"),
                           ("G11", "A.ID=B.ID AND A.LANG=1"), ("G11", "A.ID=B.ID AND C.LANG=1"),
                           ("G11", "A.ID=B.ID AND B.dt=1"), ("G11", "B.LANG=1"),
                           ("G11", "A.ID=B.ID AND B.X=B.Y AND B.LANG=1")]:
            with self.subTest(addr=addr, text=text):
                original = self.sheet[addr].value
                self.sheet[addr] = text
                self.assertIn("第" + addr[1:] + "行", self.process(False, threshold=9999))
                self.sheet[addr] = original

    def test_join_filters(self):
        self.sheet["E3"] = "ACTIVE=01"
        self.sheet["E4"] = "VALID='Y'"
        self.sheet["G11"] = "MAIN-ID=DETAIL-ID AND B.SPRAS=1 AND A.KEY2=B.KEY2"
        self.sheet["H11"] = "对应：01-是|0-否"
        c, h = self.process()
        self.assertIn("A.dt = '${g_biz_date}' AND A.ACTIVE = '01'", h)
        self.assertIn("WHERE dt = '${g_biz_date}' AND VALID = 'Y' AND SPRAS = '1') B ON A.ID=B.ID AND A.KEY2=B.KEY2", h)
        self.assertEqual(c.count("VALID = 'Y' AND SPRAS = '1'"), 2)
        self.assertIn("GROUP BY ID, KEY2", c)
        self.assertIn("WHEN B.NAME = '01' THEN '是'", h)
        self.assertIn("WHEN B.NAME = '0' THEN '否'", h)
        self.assertNotIn("ELSE", h)

    def test_join_instances(self):
        self.sheet["D4"] = "ods_b_di"
        self.sheet["G11"] = "A.ID=B.ID AND B.LANG='de'"
        self.sheet.append([3, "另一个名称", "other_name", "", "DETAIL", "NAME", "B.LANG='DE' AND A.ID=B.ID"])
        c, h = self.process()
        for index, lang, target in [(1, "de", "customer_name"), (2, "DE", "other_name")]:
            self.assertIn(f"WHERE LANG = '{lang}') B{index} ON A.ID=B{index}.ID", h)
            self.assertEqual(c.count(f"WHERE LANG = '{lang}'"), 2)
            self.assertRegex(h, rf"B{index}\.NAME\s+AS {target}\b")

    def test_concat(self):
        self.sheet["H11"] = "分隔拼接：'^',B.PART_A,B.PART_B"
        self.sheet.append([3, "组织", "org_no", "Y", "MAIN", "ORG"])
        self.sheet.append([4, "唯一键", "intgraid"])
        _, h = self.process()
        self.assertIn("COALESCE(CAST(A.ORG AS STRING), '')", h)
        for part in ('PART_A', 'PART_B'):
            self.assertIn(f"COALESCE(CAST(B.{part} AS STRING), '')", h)
        self.assertIn("SELECT ID, PART_A, PART_B FROM", h)

    def test_single(self):
        self.sheet["B4"] = self.sheet["C4"] = None
        self.sheet["E11"], self.sheet["G11"] = "MAIN", None
        self.sheet["E3"] = "全量同步"
        self.assertNotIn("LEFT JOIN", self.process()[1])
        self.sheet["D3"] = None
        self.process(False)

    def test_target_layer(self):
        for prefix, layer in (("dwd", "dwd"), ("dws", "dws"), ("ads", "ads"), ("dim", "dwd")):
            self.sheet["B7"] = prefix + "_sal_test_df"
            _, h = self.process()
            self.assertIn("INSERT OVERWRITE TABLE ${%s}.%s_sal_test_df PARTITION (dt)" % (layer, prefix), h)
            self.assertEqual(h.count(" AS dt "), 1)
            self.assertIn("FROM ods.ods_a_df A", h)
        self.process(False, layer="ads")
        self.sheet["B7"] = "dws_sal_test_mi"
        self.process(False)
        self.sheet["B7"] = "tmp_x"
        self.process(False, threshold=9999)
        self.sheet["B7"] = "dwd_sal_test_df"
        self.sheet.append([3, "按日分区", "dt"])
        self.process(False)


if __name__ == "__main__":
    unittest.main()
