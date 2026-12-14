# -*- coding: utf-8 -*-
"""实体表：哪些中文词是「业务对象」，以及它该带编号/名称/代码/描述哪种属性。

数据源是 24-实体表.xlsx（E:\知识库\20-命名 下，或 exe 释放到 data\）。
两个 sheet：
  实体  业务对象（公司/客户/物料/方/单位…），该带编号还是名称
  规则  命中就要问一句的词（类型/类别/识别/付款条件/包材/字段…），
        以及「人的字段要分清工号还是姓名」

这两张表以前都是代码里的常量（OBJECT_TAIL / TAIL_AMBIGUOUS / ODD_WORDS /
PLACEHOLDER / NEED_SPLIT / PERSON_WORDS），加个新词就得改代码、重新打包；
现在用户在 Excel 里加一行就生效。
"""
import os
import re

try:
    import openpyxl
except Exception:                                   # 打包环境必有，源码环境兜底
    openpyxl = None

import fspaths

FILE = "24-实体表.xlsx"

# 已经写清是哪种属性了，就不用再问「是编号还是名称」。
# 注意含「号」：工号/料号/行号 都是具体属性，不该被当成「没说清」。
SEMANTIC_TAILS = ("编号", "代码", "名称", "描述", "号", "码", "标识", "标志")

# 规则 sheet 的匹配方式
MODES = ("结尾", "结尾强制", "整词", "包含")

# 属性名 → 生成问句时的读法
ATTR_READ = {
    "编号": "编号", "代码": "代码", "名称": "名称", "描述": "描述",
    "工号": "工号", "姓名": "姓名", "日期": "日期", "金额": "金额", "类型": "类型",
}


def _rows():
    if openpyxl is None:
        return []
    p = os.path.join(fspaths.ensure(), FILE)
    if not os.path.exists(p):
        return []
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    ws = wb["实体"] if "实体" in wb.sheetnames else wb.worksheets[0]
    out = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        word = str(row[0]).strip()
        if not word or word.startswith("#"):
            continue
        # 列序：实体词 | 英文简称 | 允许的属性 | 排除前缀 | 问句 | 是否阻断 | 依据
        cell = lambda i: row[i] if i < len(row) else None
        en = str(cell(1) or "").strip().lower()
        attrs = [a.strip() for a in str(cell(2) or "").split("|") if a.strip()]
        ex = [a.strip() for a in str(cell(3) or "").split("|") if a.strip()]
        q = str(cell(4) or "").strip()
        block = str(cell(5) or "Y").strip().upper() != "N"
        note = str(cell(6) or "").strip()
        out.append((word, en, attrs, ex, q, block, note))
    wb.close()
    return out


def load(path=None):
    """{实体词: dict(en, attrs, ex, q, block, note)}；同词以先出现的为准。"""
    global ENTITIES, MAXLEN
    d = {}
    for word, en, attrs, ex, q, block, note in _rows():
        if word in d:
            continue
        d[word] = dict(en=en, attrs=attrs, ex=ex, q=q, block=block, note=note)
    ENTITIES = d
    MAXLEN = max([len(w) for w in d] or [1])
    return d


def _rule_rows():
    """读「规则」sheet。列序：规则词|匹配方式|可选属性|问句|是否阻断|依据"""
    if openpyxl is None:
        return []
    p = os.path.join(fspaths.ensure(), FILE)
    if not os.path.exists(p):
        return []
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    if "规则" not in wb.sheetnames:
        wb.close()
        return []
    ws = wb["规则"]
    out = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        word = str(row[0]).strip()
        if not word or word.startswith("#"):
            continue
        cell = lambda i: row[i] if i < len(row) else None
        mode = str(cell(1) or "结尾").strip()
        if mode not in MODES:
            mode = "结尾"
        attrs = [a.strip() for a in str(cell(2) or "").split("|") if a.strip()]
        q = str(cell(3) or "").strip()
        block = str(cell(4) or "Y").strip().upper() != "N"
        note = str(cell(5) or "").strip()
        out.append(dict(word=word, mode=mode, attrs=attrs, q=q, block=block, note=note))
    wb.close()
    return out


def load_rules(path=None):
    """按表内顺序返回规则列表（先出现的先命中，所以长词要写在上面）。"""
    global RULES
    RULES = _rule_rows()
    return RULES


ENTITIES = {}
MAXLEN = 1
RULES = []
load()
load_rules()


def question(name, ent, word):
    """这个中文名该问什么。ent 来自 ENTITIES[word]。"""
    if ent["q"]:
        return ent["q"]
    attrs = [ATTR_READ.get(a, a) for a in ent["attrs"]]
    if not attrs:
        return "%s是指什么？" % word
    if len(attrs) == 1:
        # 只有一种属性时不该用「还是」提问，问成确认式：物料是物料描述吗？
        return "%s是%s%s吗？" % (name, word, attrs[0])
    if len(attrs) == 2:
        return "%s是%s还是%s？" % (name, attrs[0], attrs[1])
    return "%s是%s还是%s？" % (name, "、".join(attrs[:-1]), attrs[-1])


def excluded(cn, word, ent):
    """实体词前面紧挨着「排除前缀」时不按实体判（重量单位 ≠ 单位实体）。"""
    ex = ent.get("ex") or []
    if not ex:
        return False
    head = str(cn or "").strip()[:-len(word)]
    return any(head.endswith(w) for w in ex)


def judge(cn):
    """中文名是否「是个实体却没说是编号还是名称」。

    返回 (问题, 依据, 术语键) 或 None。术语键按实体词归一，
    这样「售达方」「收货方」不会被算成两个不同的问题各问一遍。
    """
    x = str(cn or "").strip()
    word, ent = match(x)
    if not word or not ent["block"]:
        return None
    if excluded(x, word, ent):
        return None
    return (question(x, ent, word), "业务实体未说清属性", "ENT:" + word)


def reload(path=None):
    """重新读 24-实体表.xlsx（实体 + 规则两个 sheet）。

    GUI 是常驻进程，模块级的 load() 只在 import 时跑一次；用户在 Excel 里
    改完问句、不重开程序就还是旧内容（2026-12-11 用户反馈：把「售达」
    的问句改成「售达是售达方吗」，跑出来仍是「售达是编号还是名称？」）。
    所以每份 FS 开始前重读一次。
    """
    load(path)
    return load_rules(path)



def match(cn):
    """中文名结尾命中的实体：返回 (实体词, 条目) 或 (None, None)。

    长词优先（「售达方」压过「方」），且整名正好等于实体词也算命中。
    """
    x = str(cn or "").strip()
    if not x or not ENTITIES:
        return None, None
    for n in range(min(MAXLEN, len(x)), 0, -1):
        w = x[-n:]
        e = ENTITIES.get(w)
        if e:
            return w, e
    return None, None


# 名字已经说到「哪种属性」了，就不该再问「是编号还是名称」。
# 比 SEMANTIC_TAILS 多两个：人的字段写成「工号/姓名」就已经说清了。
DONE_TAILS = SEMANTIC_TAILS + ("姓名", "工号")


def _hit(x, r):
    """一条规则是否命中这个中文名。

    结尾 / 整词：名字已经说到「哪种属性」（编号/名称/代码/描述/工号…）就不再问，
                 否则「模板类别代码」会被当成没说清而重复拦一次。
    结尾强制 / 包含：问的是「这个词本身什么意思」，说到没说属性都照样问。
    """
    w = r["word"]
    mode = r["mode"]
    # 尾词判断先去数字和空格：「外部识别 2」以「2」结尾，
    # 不去掉就永远判不出「识别」是编号还是描述（2026-12-09 踩过）。
    tail = re.sub(r"[\d\s　]+", "", x)
    said_attr = x.endswith(DONE_TAILS) or tail.endswith(DONE_TAILS)

    if mode == "包含":
        return w in x
    if mode == "结尾强制":
        return tail.endswith(w)
    if said_attr:
        return False
    if mode == "整词":
        return w in x
    return tail.endswith(w)


def ask_rule(cn):
    """命中「规则」sheet 的第一条规则，返回 (问题, 依据, 术语键) 或 None。

    只取第一条：表里越上面越具体（「负责人一级部门」在「负责人」之上），
    同一个字段不该被两处各问一次。
    """
    x = str(cn or "").strip()
    if not x:
        return None
    for r in RULES:
        if not r["block"] and not r["q"]:
            continue
        if _hit(x, r):
            # 问句里用去掉数字和空格的写法：「外部识别 2是编号还是描述？」
            # 读起来别扭，用户要去掉的正是那个「2」。
            nm = re.sub(r"[\d\s　]+", "", x) if r["mode"] in ("结尾", "结尾强制") else x
            q = r["q"] or question(nm, {"attrs": r["attrs"], "q": ""}, r["word"])
            return (q, "命中规则表", "RULE:" + r["word"])
    return None


def split_words():
    """「整词」类规则词（原名 NEED_SPLIT）：整名命中就必须细分。"""
    return [r["word"] for r in RULES if r["mode"] == "整词"]


def person_words():
    """要求分清工号还是姓名的词（原名 PERSON_WORDS）。

    只取「结尾」类：整词类（控制者/实际承运人）由 split_words() 管，
    重复取会让同一个字段被两处各判一次。
    """
    return [r["word"] for r in RULES
            if r["mode"] == "结尾" and set(r["attrs"]) & {"工号", "姓名"}]
