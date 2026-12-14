# -*- coding: utf-8 -*-
"""上下文规则：同一个中文片段，在不同位置/不同邻居下用不同的英文。

为什么需要（2026-12-02 位置对齐实测）：
  含税 在「集团货币/本位币/业务货币」前面 → 生产 94% 写 tax
       在「金额/单价/价格/费」前面      → tax 与 taxed 各半
  单独用一个值必然错一半。词典是「中文→英文」的一对一映射，
  装不下这种位置依赖，必须在词典之上加一层上下文规则。

规则格式（按优先级自上而下匹配，先命中先用）：
  (中文片段, 位置条件, 后继片段集合, 取值)
  位置条件 ∈ 任意 / 首段 / 中段 / 末段；后继片段集合为空表示不限。

本模块只提供判定，不写死任何业务；数据来自实测（见 15-词根校准v2 与 pos_fact.py）。
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 顺序敏感：越是具体越靠前
CTX_RULES = [
    # —— 含税 ——
    # 实测：含税 + 集团货币/本位币/业务货币 → tax（46:15、48:7、25:6）
    ("含税", "任意", ("集团货币", "本位币", "业务货币", "本币", "人民币"), "tax"),
    # 实测：含税 + 金额/单价/价格/费 → 各半，取产出更规范的 taxed（B 表裁决也用 taxed）
    ("含税", "任意", ("金额", "单价", "价", "价格", "费", "总额", "额"), "taxed"),
    # 末段「含税」本身（合同金额含税）→ tax
    ("含税", "末段", (), "tax"),
    # —— 时间 / 日期 ——
    # 实测：插入时间/插入日期时间/数据插入时间 → ins_dt（253+148+39 列），属例外清单固定写法
    ("时间", "任意", ("插入",), "dt"),
    # 「时间」作末段且前面是入司/申请/结束等业务时点 → tm（end_tm 8、appl_tm 6）
    ("时间", "末段", (), "tm"),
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
