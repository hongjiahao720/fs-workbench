# -*- coding: utf-8 -*-
"""命名引擎 v5：双模式 + 历史索引 + 逐段溯源。

两种模式解决两个不同问题，绝不能混：
  MODE=old（老表/回归）  目标：复现生产已用的名字，衡量「读不读得懂现状」
    老表沿用原字段写法
  MODE=new（新表/新FS）  目标：产出规范化名字，衡量「能不能干活」
    人工裁决 → 适用例外 → 字段标准 → 有条件的历史复用 → 词根生成 → ★

依据：Q2「A 只管新增，老表一个不动」+ Q9「老表不动、新表严格」
"""
import os
import re
import ctx_rules as CTX
from csv_utils import read_dict_rows
import fspaths
import fs_entity

# 词库目录：优先 FS_NAMER_HOME，其次 exe 同目录 data\，最后 E:\知识库\20-命名。
# 详见 fspaths.py —— 这样发给别人时不用绑我这台机器的路径。
D20 = fspaths.ensure()

NOISE = set("的含（）、及与和等中上下内共—–/／:：-　 ")
LATIN = re.compile(r"[a-z0-9+]+")
LEV_IN_CN = re.compile(r"(?<![十零一二三四五六七八九0-9])([一二三四五1-5])级")
LEV_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "1": 1, "2": 2, "3": 3, "4": 4, "5": 5}
INSERT_TIMES = ("插入时间", "插入日期时间", "数据插入时间")
POLICY_ROOTS = {word: val for word, pos, neighbors, val in CTX.CTX_RULES
                if pos == "任意" and not neighbors}
POLICY_ROOTS.update({k + "级": "lev%d" % n for k, n in LEV_NUM.items()})
POLICY_MX = max(map(len, POLICY_ROOTS))

SUFFIX_CLASSES = {
    "amt": ("金额", "税额", "款", "成本", "费用", "损失", "收益", "利润", "毛利",
            "收入", "支出", "产值", "净值"),
    "qty": ("数量", "件数", "箱数", "层数", "台数", "只数", "人数", "次数", "天数"),
    "no": ("编号", "编码", "号码", "序号", "单号", "流水号", "账号", "帐号", "行号"),
    "cd": ("代码", "代号", "码值"),
    "name": ("名称", "姓名", "简称", "全称"),
    "desc": ("描述", "说明"),
}
# 后缀等价族：已以这些 token 收尾即视为满足语义，不再重复追加
SUFFIX_EQUIV = {
    "no": ("no", "number", "num", "lineno", "id", "code", "cd", "seq", "sn", "gid"),
    "cd": ("cd", "code", "no", "number", "type", "flag"),
    "name": ("name", "nme", "abb", "abbr", "fullname", "title"),
    "desc": ("desc", "description", "remark", "remarks", "note", "notes", "text"),
    "amt": ("amt", "amount", "value", "price", "money", "fee", "cost"),
    # days/times/nofp/months 是生产对「天数/次数/人数/月份数」的既有落法，
    # 缺了它们会补出 days_qty、times_qty 这种重复语义（实测 天数 22/25→days、次数 3/3→times、人数 50/52→nofp）。
    "qty": ("qty", "quantity", "num", "number", "count", "cnt",
            "days", "times", "nofp", "months"),
}
STRONG_AMT = ("金额", "税额", "费用", "成本", "损失", "收益", "利润", "毛利")
# 人的字段要分清工号还是姓名；哪些词算「人」、哪些词必须细分（售达方/付款条件…）
# 都由 24-实体表.xlsx 的「规则」sheet 维护，用户加一行即生效。
SPLIT_WORDS = ()        # 启动时从 fs_entity.split_words() 取
PERSON_WORDS = ()       # 启动时从 fs_entity.person_words() 取


def norm_cn(x):
    return re.sub(r"[\s　]+", "", str(x or "")).lower()


# ---------------------------------------------------------------- 载入
EXTRA_CSV = os.path.join(D20, "23-补充词根.csv")


def load_roots(path=None):
    path = path or os.path.join(D20, "01-词根词典.csv")
    short = {}
    for r in read_dict_rows(path):
        if r["状态"] in ("停用", "例外-照抄"):
            continue
        cn = norm_cn(r["中文词根"])
        if not cn or cn.startswith("#"):
            continue
        s = (r["英文简称"] or "").strip().lower()
        if s and cn not in short:
            short[cn] = s
    # 你在「缺词根」sheet 里补的词根：单独一个文件，免得污染要回灌平台的词典
    if os.path.exists(EXTRA_CSV):
        for r in read_dict_rows(EXTRA_CSV):
            cn = norm_cn(r.get("中文词根", ""))
            s = (r.get("英文简称") or "").strip().lower()
            if cn and s and re.fullmatch(r"[a-z][a-z0-9_]*", s):
                short.setdefault(cn, s)
    return short, max(len(k) for k in short)


def load_std(path=None):
    path = path or os.path.join(D20, "09-字段标准.csv")
    std, pri = {}, {}
    for r in read_dict_rows(path):
        if r["状态"] == "停用":
            continue
        cn = norm_cn(r["字段中文名"])
        if not cn:
            continue
        p = 2 if r["来源"] == "用户裁决(B表)" else 1
        if cn not in std or p >= pri[cn]:
            std[cn] = (r["字段英文名"] or "").strip()
            pri[cn] = p
    return std


def load_exceptions(include_old=True, path=None):
    path = path or os.path.join(D20, "05-例外清单.csv")
    if not os.path.exists(path):
        return {}
    ex = {}
    for r in read_dict_rows(path):
        cn = norm_cn(r.get("中文名", ""))
        en = (r.get("英文名") or "").strip()
        if not cn or not en:
            continue
        if not include_old and r.get("是否参与生成") != "Y":
            continue
        ex[cn] = en
    return ex


def load_history(path=None):
    """历史字段名索引：中文 → dict(name, status, ratio, n)。只收 参与生成=Y 的。"""
    path = path or os.path.join(D20, "10-历史字段名索引.csv")
    h = {}
    if not os.path.exists(path):
        return h
    for r in read_dict_rows(path):
        if r.get("参与生成") != "Y":
            continue
        h[norm_cn(r["字段中文名"])] = dict(
            name=r["推荐英文名"], status=r["状态"],
            conf=r["置信度"], ratio=float(r["首选占比"]), n=int(r["出现次数"]))
    return h


MANUAL_CSV = os.path.join(D20, "22-人工裁决.csv")


def load_manual(path=None):
    """人工裁决：返回 (中文名→英文名, 原中文名→ITBP规范中文名)。

    第二个映射让「只改规范中文名」的答复也能跨轮稳定保存，主表字段名称
    不需要被改动，下一轮仍能恢复 ITBP 填写的规范中文名和对应英文名。
    """
    path = path or MANUAL_CSV
    m, cn_alias = {}, {}
    if not os.path.exists(path):
        return m, cn_alias
    for r in read_dict_rows(path):
        cn = norm_cn(r.get("中文名", ""))
        en = (r.get("英文名") or "").strip().lower()
        if cn and en and re.fullmatch(r"[a-z][a-z0-9_]*", en):
            m[cn] = en
            target = norm_cn(r.get("规范中文名", ""))
            if target and target != cn:
                cn_alias[cn] = target
    return m, cn_alias


# ---------------------------------------------------------------- 分词
def segment(cn, short, mx):
    """返回 [(中文片段, 英文token, 类型)]。类型 ∈ 词根/字面/噪声/未知。"""
    raw = str(cn or "")
    # 纯英文的字段名（如 FS 里直接写 "Print Special Label"）：按空格切词。
    # norm_cn 会把空格全删掉，整句就变成一个 token（printspeciallabel），
    # 所以这一支必须在 norm_cn 之前走。
    if raw and not re.search(r"[\u4e00-\u9fa5]", raw):
        ws = [w.strip().lower() for w in re.split(r"[\s　]+", raw) if w.strip()]
        if len(ws) > 1:
            return [(w, w, "字面") for w in ws]
    cn = norm_cn(cn)
    if cn in INSERT_TIMES:
        return [(cn, "ins_dt", "词根")]
    out, i, buf = [], 0, ""
    while i < len(cn):
        hit = None
        for k in range(min(len(cn), i + max(mx, POLICY_MX)), i, -1):
            word = cn[i:k]
            if word in POLICY_ROOTS and (not word.endswith("级") or LEV_IN_CN.match(cn, i)):
                hit = (word, POLICY_ROOTS[word], k)
                break
            if word in short:
                # 单字词根不能把上一个未知词切开：「托盘盖子」不能拆成 托盘盖+子，
                # 否则「子→sub」会冒充「盖子」的翻译。数字/字母不受限（识别2 → 识别+two）。
                if len(cn[i:k]) == 1 and buf and re.match(r"[\u4e00-\u9fa5]", cn[i]):
                    continue
                hit = (cn[i:k], short[cn[i:k]], k)
                break
        if not hit and not buf and cn[i:] == "数":
            hit = ("数", "qty", i + 1)
        if hit:
            if buf:
                out.append((buf, "", "未知"))
                buf = ""
            out.append((hit[0], hit[1], "词根"))
            i = hit[2]
            continue
        m = LATIN.match(cn, i)
        if m:
            if buf:
                out.append((buf, "", "未知"))
                buf = ""
            out.append((m.group(0), m.group(0), "字面"))
            i = m.end()
            continue
        if cn[i] in NOISE:
            if buf:
                out.append((buf, "", "未知"))
                buf = ""
            out.append((cn[i], "", "噪声"))
            i += 1
            continue
        buf += cn[i]
        i += 1
    if buf:
        out.append((buf, "", "未知"))
    return out


# ---------------------------------------------------------------- 规则
def expected_suffix(cn):
    core = cn.replace("（万元）", "").replace("(万元)", "").replace("（%）", "").replace("(%)", "")
    # 「条款」「款项」等是对象名不是金额 → 排除，避免 贸易条款→trade_clause_amt
    for w in ("条款", "款项", "字段", "款号"):
        if w in core:
            core = core.replace(w, "")
    for suf in ("amt", "qty", "no", "cd", "name", "desc"):
        for w in SUFFIX_CLASSES[suf]:
            if core.endswith(w):
                return suf, w
    # 用户明确要求：字段中文名以「数」结尾时统一按数量处理，
    # 不再为每个新数量后缀单独维护名单。
    if core.endswith("数"):
        return "qty", "数"
    return None, None


def apply_flag_rule(cn, toks):
    # 「X GUID」「X ID」已自带唯一标识语义，再加 _flag 就是另一回事了
    # （事实库：箱GUID→guid、客户标识→customer_gid 共 40+ 条）。
    if set(toks) & {"guid", "gid", "intgraid"}:
        return toks, ""
    if not any(m in cn for m in ("是否", "标识", "标志")):
        return toks, ""
    toks = [t for t in toks if t not in ("is", "flag", "has", "be")]
    if not toks:
        return toks, ""
    if toks[-1] != "flag":
        toks.append("flag")
    return toks, "是否/标识 → X_flag（E1）"


def dedup_adjacent(toks):
    """去相邻重复 + 去「被后一个 token 完全包含」的冗余词。

    2026-12-02 补第二条：只去相邻完全相等不够。
    「外审审核结果」→ 外审=ext_apprv、审核=apprv → [ext_apprv, apprv, result]，
    前一个词已经把后一个词吞掉了（ext_apprv 内含 apprv），生成 ext_apprv_apprv_result，
    实际人工名是 ext_apprv_result。规则：若 toks[i] 是 toks[i+1] 的下划线片段之一，
    且 toks[i] 不是单段（避免 customer 被 cust 吞），丢掉 toks[i+1]。
    """
    out = []
    for t in toks:
        if out and out[-1] == t:
            continue
        out.append(t)
    res = []
    i = 0
    while i < len(out):
        cur = out[i]
        if i + 1 < len(out) and "_" in cur:
            nxt = out[i + 1]
            if nxt in cur.split("_"):
                res.append(cur)
                i += 2
                continue
        res.append(cur)
        i += 1
    # 末位清理：被前一个 token 完全包含的尾巴（如 ..._apprv + apprv）
    if len(res) >= 2 and "_" in res[-2] and res[-1] in res[-2].split("_"):
        res.pop()
    return res


def need_split(cn):
    core = norm_cn(cn)
    for w in SPLIT_WORDS:
        if w in core:
            suf, _ = expected_suffix(core)
            if suf in ("no", "name", "cd", "desc"):
                return None
            return w
    return None


def person_unsplit(cn):
    core = norm_cn(cn)
    if any(k in core for k in ("工号", "名称", "姓名", "编号")):
        return None
    for w in PERSON_WORDS:
        if core.endswith(w):
            return w
    return None


# ---------------------------------------------------------------- 生成
def unknown_frags(cn):
    seen, out = set(), []
    for p, t, k in segment(cn, _SHORT, _MX):
        if k == "未知" and p not in seen:
            seen.add(p)
            out.append(p)
    return out


# 金额词序：企业标准 Q/FVF 3051—2025 §4
#   「业务场景 + [含税/未税] + [集团货币/业务货币] + 金额」
# 中文写反时，把含税/未税提到币种前。
AMOUNT_TAX_FRAGS = ("含税", "未税", "不含税")
AMOUNT_CURR_FRAGS = ("集团货币", "业务货币", "本位币", "本币", "人民币", "外币", "原币", "货币", "币种")


def _curr_start(frags):
    """币种短语的起始下标：「业务货币」在词典里是 业务+货币 两段，要整段算。"""
    for j, (q, _t, _k) in enumerate(frags):
        if q in AMOUNT_CURR_FRAGS:
            if q == "货币" and j > 0 and frags[j - 1][0] in ("业务", "集团", "本位", "人民", "外币", "原币"):
                return j - 1
            return j
    return -1


def reorder_amount(frags, toks, notes):
    """把税别移到币种之前，保留已裁定的词根。"""
    ti = [i for i, (p, t, k) in enumerate(frags) if p in AMOUNT_TAX_FRAGS]
    cs = _curr_start(frags)
    if not ti or cs < 0:
        return frags, toks
    for i in sorted(ti, reverse=True):
        if i > cs:
            frag = frags.pop(i)
            token = toks.pop(i)
            c = _curr_start(frags)
            frags.insert(c, frag)
            toks.insert(c, token)
            notes.append("金额词序：%s 提到币种之前" % frag[0])
    return frags, toks


def _new_name(cn, name):
    """新字段复用标准或历史候选时，同样遵守明确的词根裁决。"""
    if cn in INSERT_TIMES:
        return "ins_dt"
    if not name:
        return name
    if cn.endswith("时间") and not cn.endswith("日期时间"):
        name = re.sub(r"(^|_)(time|dt|date)$", r"\1tm", name)
    if "含税" in cn and "不含税" not in cn:
        parts = name.split("_")
        if "taxed" not in parts:
            for i in reversed(range(len(parts))):
                if parts[i] in ("tax", "inctaxed"):
                    parts[i] = "taxed"
                    break
            else:
                parts.insert(-1, "taxed")
        pos = parts.index("taxed")
        for i, word in enumerate(parts[:pos]):
            if word in ("curr", "locurr", "currency") or (
                    word in ("group", "buss") and "curr" in parts[i+1:]):
                parts.insert(i, parts.pop(pos))
                break
        name = "_".join(parts)
    level = LEV_IN_CN.search(cn) or re.search(r"(?:^|_)l(?:ev)?([1-5])(?=_|$)", name)
    if level:
        n = LEV_NUM[level[1]]
        name = re.sub(r"(^|_)(?:(?:one|two|three|tree|four|five)_(?:level|lv)|l(?:ev)?[1-5])(?=_|$)", "", name)
        name = (name.strip("_") + "_lev%d" % n).lstrip("_")
    return name


def generate(cn, ph=None):
    """返回 dict(name, notes, flags, trace)。

    ph: 未知片段 → 占位 token 的函数，形如 lambda frag: "tbd1"。
        缺词根时不能留空（用户 2026-12-08 要求英文名称列必须有值），
        但也不能静默丢掉那一段（「托盘毛重」→ gweit 会让人以为是另一层语义）。
        所以插一个可识别的占位符，编号在★待确认表里对应到具体中文。
    """
    notes, flags = [], []
    trace = segment(cn, _SHORT, _MX)
    unknown = [p for p, t, k in trace if k == "未知"]
    if unknown:
        flags.append("缺词根:" + ",".join(unknown))
        notes.append("占位符见★待确认：" + "、".join(
            "%s=%s" % (ph(p) if ph else "tbd", p) for p in unknown))
    # 上下文规则：同一中文片段在不同位置/不同后继下用不同英文（见 20-命名/17-上下文规则.md）。
    toks = []
    frags = [(p, t, k) for p, t, k in trace if k in ("词根", "字面", "未知") and p]
    for i, (p, t, k) in enumerate(frags):
        nxt = frags[i + 1][0] if i + 1 < len(frags) else ""
        if k == "未知":
            toks.append(ph(p) if ph else "tbd")
            continue
        r = CTX.resolve(p, i, len(frags), nxt, t)
        if r != t:
            notes.append("上下文规则：%s→%s（后继=%s）" % (p, r, nxt or "无"))
        toks.append(r)
    if not toks:
        return dict(name="", notes=notes, flags=flags + ["无可翻译中文"], trace=trace)

    frags, toks = reorder_amount(frags, toks, notes)

    suf, tail = expected_suffix(cn)
    # 「箱数」被切成 箱(box)+数(num)，num 落在 qty 等价族里，于是 qty 被抑制成 klt_box_num。
    # 但 num 只是单字「数」的泛译，而 tail 是明确的复合数量词，tail 才是硬证据。
    # 实测：中文以「箱数」结尾的字段落 cnt/qty，落 num 的 0 条。
    if suf == "qty" and toks[-1] in ("num", "number"):
        notes.append("末位 %s 是「数」的泛译，按「%s」改为 qty" % (toks[-1], tail))
        toks[-1] = "qty"
    # 只在「整串里还没有等价 token」时补后缀，且按 token 的下划线片段比。
    # 「数量字段」= 数量(qty)+字段(col)，末位是 col 就补出来 qty_col_qty；
    # 「托盘序号」= 托盘(pallet)+序号(seq_no)，seq_no 里已有 no，不该再补一次。
    atoms = set()
    for t in toks:
        atoms.update(t.split("_"))
    if suf and not atoms & set(SUFFIX_EQUIV.get(suf, ())):
        toks.append(suf)
        notes.append("补后缀 _%s（中文以「%s」结尾）" % (suf, tail))

    toks, n1 = apply_flag_rule(norm_cn(cn), toks)
    if n1:
        notes.append(n1)
    d = dedup_adjacent(toks)
    if d != toks:
        notes.append("去相邻重复词")
        toks = d

    name = _new_name(norm_cn(cn), re.sub(r"_+", "_", "_".join(toks).lower()).strip("_"))
    if len(name) > 30:
        flags.append("超30字符(%d)" % len(name))
    # E2 只管「实体型字段」：中文以 客户/供应商/物料 这类实体结尾、英文却没落到 name/desc/cd/no。
    # 但「是否集团客户」「是否主单」这类布尔字段，实体只是判断对象，落 flag 本身就完整 → 不报 E2。
    # 2026-12-02 修：之前「是否集团客户」被误报「中文缺名称/描述」，是漏了这条排除。
    is_bool = bool(toks) and toks[-1] == "flag"
    if not is_bool and suf not in ("name", "desc", "cd", "no", "amt", "qty"):
        _w, _e = fs_entity.match(norm_cn(cn))
        if _w and toks[-1] not in ("name", "desc"):
            flags.append("中文缺「名称/描述/编号/代码」（E2 不自动补）")
    if any(w in norm_cn(cn) for w in STRONG_AMT) and toks[-1] not in SUFFIX_EQUIV["amt"]:
        flags.append("中文含强金额词但后缀不是 amt")
    prod = len([1 for p, t, k in trace if k in ("词根", "字面") and t])
    if len(toks) - prod > 1:
        flags.append("溯源不符:多出 %d 个 token 无中文来源" % (len(toks) - prod))
    return dict(name=name, notes=notes, flags=flags, trace=trace)


_SHORT, _MX = load_roots()
_STD = load_std()
_EX_ALL = load_exceptions(include_old=False)
_EX_OLD = {k: v for k, v in load_exceptions(include_old=True).items() if k not in _EX_ALL}
_HIST = load_history()
_MAN, _MAN_CN = load_manual()


def _load_rule_words():
    """细分词/人的词来自「规则」sheet，随实体表一起刷新。"""
    global SPLIT_WORDS, PERSON_WORDS
    SPLIT_WORDS = tuple(fs_entity.split_words())
    PERSON_WORDS = tuple(fs_entity.person_words())


_load_rule_words()


def reload():
    """重新读磁盘上的词库/字段标准/例外/历史/人工裁决。

    GUI 是常驻进程，上面这几个只在 import 时载入一次。用户在 Excel 或
    csv 里改完、不重开程序就看不到新内容（2026-12-11 用户反馈：改了
    24-实体表.xlsx 的问句，跑出来还是旧问句）。所以每份 FS 开始前重读。
    """
    global _SHORT, _MX, _STD, _EX_ALL, _EX_OLD, _HIST, _MAN, _MAN_CN
    _SHORT, _MX = load_roots()
    _STD = load_std()
    _EX_ALL = load_exceptions(include_old=False)
    _EX_OLD = {k: v for k, v in load_exceptions(include_old=True).items()
               if k not in _EX_ALL}
    _HIST = load_history()
    _MAN, _MAN_CN = load_manual()
    _load_rule_words()


def apply_extra(roots):
    """把用户在「缺词根」sheet 里现填的词根装进本进程的词典（只影响这一次运行）。

    不直接写 01-词根词典.csv：那份是回灌平台的正式词根，得先人工确认。
    """
    global _MX
    n = 0
    for k, v in (roots or {}).items():
        k = norm_cn(k)
        v = (v or "").strip().lower()
        if not k or not v or not re.fullmatch(r"[a-z][a-z0-9_]*", v):
            continue
        _SHORT[k] = v
        n += 1
    _MX = max(len(k) for k in _SHORT)
    return n


def suggest(cn, mode="new"):
    """mode ∈ new / old。
    返回 dict(name, source, flags, notes, trace, hint)

    核心设计（2026-12-02 修正）：历史索引不是「老表专用」，而是两模式共用的一致性锚。
    理由：规范化的目的是同义同名。生产上已跑多年的同一个中文名，若新表另起一个
          「更规范」的名字，等于人为制造同义异名，正好违背目标。
    优先级：例外 > 字段标准 > 历史索引(强/中置信) > 词根生成 > ★
    老表模式额外多一层「例外(仅老表)」。
    """
    key = norm_cn(cn)
    if key in _MAN:
        return dict(name=_MAN[key], source="人工裁决", flags=[], notes=["你已裁决，见 22-人工裁决.csv"],
                    trace=[], hint="")
    if key in _EX_ALL:
        return dict(name=_EX_ALL[key], source="例外照抄", flags=[], notes=["已裁决统一写法"],
                    trace=[], hint="")
    if key in _STD:
        name = _new_name(key, _STD[key]) if mode == "new" else _STD[key]
        return dict(name=name, source="字段标准", flags=[], notes=["整字段命中"],
                    trace=[], hint="")

    if mode == "new" and re.fullmatch(r"[\u4e00-\u9fff]", key) and not expected_suffix(key)[0]:
        return dict(name="", source="★待确认", flags=[], notes=[], trace=[],
                    hint="「%s」单字含义不明确，请补充完整业务含义或指定英文名" % key)

    h = _HIST.get(key)
    if h and h["conf"] in ("强(唯一且复现)", "中(唯一)", "强(多数派)"):
        # 守卫：生产的名字可能带着该表特有的业务前缀，不能当通用名复用。
        # 本例「含税单价」生产是 issue_tax_group_curr_price（5 个 token），
        # 而中文只拆出 2 个片段（含税+单价）——issue/group_curr 是那张表的上下文，
        # 直接复用会把「含税单价」在别的表里也变成「发出集团货币含税单价」（踩过）。
        seg = segment(cn, _SHORT, _MX)
        nfrag = len([1 for p, t, k in seg if k in ("词根", "字面") and t])
        ntok = len(h["name"].split("_"))
        if ntok <= nfrag + 1:
            name = _new_name(key, h["name"]) if mode == "new" else h["name"]
            return dict(name=name, source="历史索引", flags=[], trace=[],
                        notes=["生产已用 %d 次（%s），一致性复用" % (h["n"], h["conf"])], hint="")
        hist_hint = ("生产已用 %s(%d次)，但多出 %d 个 token 疑带业务前缀，不复用" %
                     (h["name"], h["n"], ntok - nfrag))
    else:
        hist_hint = ""

    if mode == "old" and key in _EX_OLD:
        return dict(name=_EX_OLD[key], source="例外照抄(老表)", flags=[], trace=[],
                    notes=["老表已上线列名，照抄不改"], hint="")

    w = need_split(cn)
    if w:
        return dict(name="", source="★需细分", flags=["需细分:" + w],
                    notes=["中文未区分编号/名称或代码/描述"], trace=[], hint="")
    p = person_unsplit(cn)
    if p:
        return dict(name="", source="★需细分", flags=["人的字段需细分工号/名称:" + p],
                    notes=["请补「工号」或「名称」"], trace=[], hint="")

    r = generate(cn)
    r["source"] = "★待确认" if r["flags"] else "词根生成"
    r["hint"] = hist_hint
    if h and h["name"] != (r["name"] or ""):
        r["hint"] = "生产已用 %s(%d次/%s)，本次按规则生成不同名，需人裁" % (
            h["name"], h["n"], h["conf"])
    return r


if __name__ == "__main__":
    for cn in ["公司简称", "计划行号", "税金", "贸易条款", "销售组织代码", "物料组描述",
               "创建时间", "5M1E类型", "员工工号", "产品专项1级"]:
        for mode in ("new", "old"):
            r = suggest(cn, mode)
            print("%-12s [%-3s] %-34s [%s] %s %s"
                  % (cn, mode, r["name"] or "-", r["source"],
                     ";".join(r["notes"] + r["flags"]), r["hint"]))
        print()
