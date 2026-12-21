# -*- coding: utf-8 -*-
"""FS 中文名规范化 + 语义类型推断（解决「ITBP 写来不规范 FS」的前置层）。

两块能力：

1. normalize(cn) —— 把不规范中文改成规范中文写法，并列出问题
   已覆盖：中文夹空格、括号语序（重量单位（箱）→ 箱重量单位）、
           中英混写、纯英文中文名、疑似笔误

2. infer_semantic(dtype, length) —— 用 FS 自带的「数据类型 + 字段长度」判定语义
   RAW(16) = 16 字节 GUID → 一定是 _gid，不可能是布尔 flag
   UNIT    = SAP 计量单位   → _unit
   DATS    = SAP 日期       → _date
   TIMS    = SAP 时间       → _tm
   CHAR(1) 既可能是布尔也可能是单字符代码，只作提示不下结论。
"""
import os
import re

from csv_utils import read_dict_rows
import fs_entity
import fspaths

TERM_CSV = os.path.join(fspaths.ensure(), "20-术语表.csv")

# 括号后缀能前移的「中心词」：这些词放句尾时，括号里是定语
HEAD_NOUNS = (
    "重量单位", "数量", "金额", "单价", "单位", "编号", "代码", "名称", "描述",
    "日期", "时间", "标识", "毛重", "净重", "重量", "尺寸", "类型", "状态",
    "标志", "值", "号", "码",
)


def load_terms():
    """缩写/业务术语表：{大写缩写: 行dict}。"""
    d = {}
    if not os.path.exists(TERM_CSV):
        return d
    for r in read_dict_rows(TERM_CSV):
        k = (r.get("缩写") or "").strip().upper()
        if k:
            d[k] = r
    return d


TERMS = load_terms()


def reload():
    """重新读 20-术语表.csv 和 24-实体表.xlsx。

    GUI 是常驻进程，这两份只在 import 时载入一次。用户改完 Excel
    不重开程序就看不到新内容，所以每份 FS 开始前重读。
    """
    global TERMS
    TERMS = load_terms()
    fs_entity.reload()


def normalize(cn):
    """返回 (规范中文名, [(问题类型, 说明)])。"""
    issues = []
    orig = str(cn or "").strip()
    x = orig
    if not x:
        return x, issues

    if re.search(r"[\s　]", x):
        issues.append(("中文夹空格",
                       "「%s」含空格，规范写法数字/缩写紧贴中文" % orig))

    # 证据硬的笔误先改正，再做括号语序——否则「重量单位（包围）」
    # 会先被判成「包围重量单位」，改完笔误又变成「盖重量单位」，提示前后矛盾。
    for wrong, (right, why) in SUSPECT_FIX.items():
        if wrong in x:
            x = x.replace(wrong, right)
            issues.append(("已按证据改正", "「%s」判为「%s」的笔误：%s" % (wrong, right, why)))

    # 括号语序：「重量单位（箱）」→「箱重量单位」
    m = re.match(r"^(.*?)[（(]([^）)]*)[）)]\s*$", x)
    if m:
        head, tail = m.group(1).strip(), m.group(2).strip()
        if tail and any(head.endswith(h) for h in HEAD_NOUNS):
            x = tail + head
            issues.append(("括号语序",
                           "「%s」应为「%s」（中文定语在前）" % (orig, x)))
        elif tail:
            x = head + tail
            issues.append(("括号语序", "「%s」括号内容并入正文" % orig))
        else:
            x = head

    x = re.sub(r"[（(]\s*[）)]", "", x)
    x = x.replace("（", "(").replace("）", ")")
    x = re.sub(r"[\s　]+", "", x)

    # 纯英文中文名：不能把空格也删掉，否则 Print Special Label 会粘成一个词，
    # 生成出 printspeciallabel。保留单词分隔，交给 segment 按空格切。
    if not re.search(r"[\u4e00-\u9fa5]", x):
        if issues and issues[0][0] == "中文夹空格":
            issues.pop(0)          # 英文单词之间的空格是正常分隔，不是不规范
        x = " ".join(w for w in str(orig).split() if w)
        issues.append(("中文字段名是英文",
                       "「%s」整个字段名是英文，中文列不该填英文（多为业务方从 SAP 直接复制）"
                       % orig))
        return x, issues

    # 中英混写：KLT箱数 / 托盘HU。
    # 含义未经业务确认时不写出来 —— 替业务翻译缩写就是把猜测带进模型，
    # 这里只报「含哪个缩写、确认状态如何」，含义交给 ★待确认 让人填。
    for a in re.findall(r"[A-Za-z]{2,}", x):
        u = a.upper()
        t = TERMS.get(u)
        if t and "待" not in (t.get("置信度") or ""):
            issues.append(("含英文缩写", "「%s」含 %s（含义已确认）" % (orig, u)))
        elif t:
            issues.append(("含英文缩写", "「%s」含 %s，含义待业务确认" % (orig, u)))
        else:
            issues.append(("含英文缩写", "「%s」含未登记缩写 %s" % (orig, u)))
    for a in re.findall(r"\d+", x):
        if len(a) >= 3:
            issues.append(("含数字", "「%s」含数字 %s，确认是版本号/序号而非名称一部分" % (orig, a)))
    return x, issues


def infer_semantic(dtype, length):
    """返回 (后缀, 证据)。只对无歧义的类型下结论。"""
    t = str(dtype or "").strip().upper()
    try:
        L = int(float(str(length).strip()))
    except (TypeError, ValueError):
        L = None
    if t == "RAW" and L == 16:
        return "gid", "RAW(16) = 16 字节 GUID，只能是全局唯一标识"
    if t == "UNIT":
        return "unit", "UNIT = SAP 计量单位"
    if t == "DATS":
        return "date", "DATS = SAP 日期(YYYYMMDD)"
    if t == "TIMS":
        return "tm", "TIMS = SAP 时间(HHMMSS)"
    return None, ""


BOOL_WORDS = ("标识", "标志", "是否")
CODE_HINT = ("编号", "代码", "类别", "类型", "状态", "单位")


def check_semantic(cn, dtype, length):
    """中文名语义 vs 数据类型的矛盾检查。返回 [(类型, 说明, 建议)]。"""
    out = []
    t = str(dtype or "").strip().upper()
    L = str(length or "").strip()

    if any(w in cn for w in BOOL_WORDS):
        if t == "RAW" and L == "16":
            out.append(("标识类型",
                        "中文写「%s」，数据类型 RAW(16)" % cn,
                        "RAW(16) 是 16 字节 GUID，应落 _gid 而不是布尔 _flag；"
                        "中文建议改为「…GUID」"))
        elif t == "CHAR" and L == "1":
            out.append(("标识类型",
                        "中文写「%s」，数据类型 CHAR(1)" % cn,
                        "CHAR(1) 只能是单字符/0-1，落 _flag 合理，但仍建议中文写「是否…」"))
    if any(w in cn for w in ("数量", "数")) and t not in ("QUAN", "INT4", "NUMC", "DEC", "CURR"):
        out.append(("数量类型", "中文写「%s」，数据类型 %s(%s)" % (cn, t, L),
                    "不是数值类型，可能不是数量"))
    if any(w in cn for w in ("金额", "单价", "毛重", "净重", "重量")) and t in ("CHAR", "DATS"):
        out.append(("金额类型", "中文写「%s」，数据类型 %s(%s)" % (cn, t, L),
                    "看起来是数值，但类型是字符/日期"))
    if any(cn.endswith(w) for w in CODE_HINT) and t == "RAW":
        out.append(("编号类型", "中文写「%s」，数据类型 RAW(%s)" % (cn, L),
                    "RAW 是字节串，编号/代码一般是 CHAR/NUMC"))
    return out


def hint_from_srcf(srcf, short):
    """用来源字段反查：GBEWEI_COVER 这类英文名里含 cover，可提示「包围」可能是「盖」。"""
    en2cn = {}
    for k, v in short.items():
        for tok in str(v).split("_"):
            if len(tok) >= 3:
                en2cn.setdefault(tok, []).append(k)
    up = str(srcf or "").upper()
    hits = []
    for tok, cns in en2cn.items():
        if re.search(r"(?<![A-Z])" + re.escape(tok.upper()) + r"(?![A-Z])", up):
            hits.append("%s≈%s" % (tok.upper(), "/".join(cns[:3])))
    return hits[:4]


# 缺语义中心词时落 _no/_cd/_name/_desc 说不清、生僻业务词、占位词，
# 统一由 24-实体表.xlsx 的「规则」sheet 维护（用户自己加行即可，不用改代码）。
# 这里只留「中文里带着英文缩写、且中文本身也有歧义的组合」：两件事都要问清，
# 引擎能拼出 klt_box_num 这种名字，但「KLT 是什么、箱是哪种箱」它不知道。
COMPOUND_Q = {
    # 键 1 是完整中文组合，键 2 是里面那个缩写的术语键：
    # 「托盘HU」问过之后，「HU类型」不该再问一遍 HU 是什么。
    "托盘HU": ("托盘是指搬运单元还是托盘本身？", "HU"),
}


def blockers(cn, dtype="", length=""):
    """这个字段有哪些必须由 ITBP 回答、答了才会改变英文名的问题。

    返回 [(问题, 依据)]，每格一句话。空列表 = 可以不问、直接生成英文名。
    只判「答案会改变英文名」的：中文夹空格、括号语序、同组笔误这类
    规范化能自动定死的，不进这里（只进 FS 体检）。
    """
    out = []
    x = str(cn or "").strip()
    if not x:
        return out

    # 整个字段名是英文：中文列不该填英文，谁也不知道该叫什么
    if not re.search(r"[\u4e00-\u9fa5]", x):
        return [("字段名是英文，请填中文名", "中文字段名是英文", "ENGLISH")]

    covered = set()
    for k, (q, term) in COMPOUND_Q.items():
        if k in x:
            if TERMS.get(term, {}).get("置信度") == "已确认":
                out.append((q, "中文指代不明确", "RULE:" + k))
            else:
                out.append((term + "是什么意思？" + q, "缩写和中文都有歧义", "TERM:" + term))
            covered.update(a.upper() for a in re.findall(r"[A-Za-z]{2,}", k))

    m = re.search(r"\d+", x)
    if m:
        out.append(("中文字段含有数字「%s」" % m.group(0),
                    "数字是序号还是名称的一部分说不清",
                    "DIGIT:" + m.group(0)))

    for a in re.findall(r"[A-Za-z]{2,}", x):
        if a.upper() in covered:
            continue          # 已在组合问句里问过，不再重复
        t = TERMS.get(a.upper())
        if t and "待" in (t.get("置信度") or ""):
            out.append(("%s是什么意思？" % a.upper(),
                        "术语表 20-术语表.csv 标了待确认", "TERM:" + a.upper()))
        elif not t:
            out.append(("%s是什么意思？" % a.upper(), "未登记缩写", "TERM:" + a.upper()))

    # 「规则」sheet：识别/类别/类型/标记/付款条件/包材/字段… 命中即问
    ent = fs_entity.ask_rule(x)
    if ent:
        out.append(ent)
    # 业务实体（公司/客户/物料/方/单位…）该问编号还是名称，由「实体」sheet 决定。
    # 命中即阻断：裸「客户」不能直接落 customer。只取第一条，避免同一字段被问两次。
    ent = fs_entity.judge(x)
    if ent:
        out.append(ent)

    return _dedupe(out)


def _dedupe(items):
    """按「谁的信息量更大」去重：短问句被长问句包含时丢掉短的。"""
    out = []
    for it in items:
        q = it[0]
        if any(q == o[0] or q in o[0] for o in out):
            continue
        out = [o for o in out if o[0] not in q]
        out.append(it)
    return out


# 证据已经硬到不用问的笔误：直接按正确写法生成，但在两列里都写明「我是这么判的」。
# 只放「同一份 FS 里同组字段自证」的，不放靠语感猜的。
SUSPECT_FIX = {
    "包围": ("盖", "同组来源字段 PMAT_COVER=托盘盖子包材、BRGEW_COVER=托盘盖毛重，COVER=盖"),
}
