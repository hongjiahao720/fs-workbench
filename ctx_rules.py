# -*- coding: utf-8 -*-
"""上下文规则：同一个中文片段，在不同位置/不同邻居下用不同的英文。

规则格式（按优先级自上而下匹配，先命中先用）：
  (中文片段, 位置条件, 后继片段集合, 取值)
  位置条件 ∈ 任意 / 首段 / 中段 / 末段；后继片段集合为空表示不限。

本模块只提供判定，不写死任何业务；数据来自实测（见 15-词根校准v2 与 pos_fact.py）。
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 顺序敏感：越是具体越靠前
CTX_RULES = [
    ("含税", "任意", (), "taxed"),
    ("不含税", "任意", (), "untaxed"),
    ("时间", "任意", (), "tm"),
    # —— 级别 ——
    # B25 已裁 lev1 置尾；生产 one_level 更多但那是历史混乱，新表按 lev
    ("一级", "任意", (), "lev1"),
    ("二级", "任意", (), "lev2"),
    ("三级", "任意", (), "lev3"),
    # —— 行项目 ——
    # 实测：sale_order_lineno / material_voucher_lineno（SAP 语义）用 lineno；
    #      compnt_row_proj_no / voucher_row_proj_no（BOM 展开类）用 row_proj
    ("行项目", "任意", ("组件",), "row_proj"),
    ("行项目", "任意", ("凭证", "订单"), "lineno"),
]


def resolve(frag, idx, n, next_frag, default):
    """返回该片段在当前上下文下应使用的英文；无规则命中返回 default。"""
    for rule_frag, where, neighbors, val in CTX_RULES:
        if rule_frag != frag:
            continue
        if where == "首段" and idx != 0:
            continue
        if where == "末段" and idx != n - 1:
            continue
        if where == "中段" and (idx == 0 or idx == n - 1):
            continue
        if neighbors and next_frag not in neighbors:
            continue
        return val
    return default


if __name__ == "__main__":
    for f, w, nb, v in CTX_RULES:
        print("%-6s %-4s 后继=%-24s → %s" % (f, w, "/".join(nb) or "(不限)", v))
