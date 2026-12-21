# -*- coding: utf-8 -*-
"""FS → 规范英文名 生成器（面向新模型 FS 的入口工具）。

用法：
    python scripts/fs_namer.py "某份FS.xlsx" [--mode new|old]

做的事（2026-12-08 改为闭环形态）：
  1. 读 FS 字段区（自动找表头行，兼容「英/中列填反」的 FS）
  2. 每个字段判一次：能定 → 生成并写进「英文名称」列；判不准 → 这格留空，问题写进「字段标准」
  3. 在 FS 原文件里只新建 2 个 sheet：★待确认 / 缺词根
  5. 下次再跑：先读回你在「★待确认」填的裁决、「缺词根」填的建议英文，
     只补空白英文名，已有英文名与建议不符时单列冲突。

设计原则（见 E:\\知识库\\20-命名\\02-命名规则.md）：
  - 不猜。词根库没有的片段一律进「缺词根」让人定。
  - 每个名字必须能逐段拆回中文，拆不出就标 ★。
"""
import os
import re
import sys
import argparse
import csv
import collections
import datetime
import io

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import openpyxl
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from openpyxl.utils import get_column_letter

from csv_utils import read_dict_rows
import naming_v5 as N
import fs_norm as FZ
import fs_ai
import fs_check

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SH_TODO = "★待确认"
SH_ROOT = "缺词根"
SH_CHECK = "FS体检"
OURS = (SH_TODO, SH_ROOT)

# 旧版本留下的 sheet：用户明确不要了，重跑时顺手删掉，免得同一份文件里越积越多
LEGACY = ("命名结果", "总览", SH_CHECK)

# 已裁决规则的机械检查（用于 FS 体检，不改名，只报）
R_VIOLATIONS = [
    (re.compile(r"work_no$"), "Q3 裁决：员工工号应为 hr_staff_no"),
    (re.compile(r"[A-Z]"), "E3 裁决：字段名必须全小写"),
    (re.compile(r"^no$|_no_no$"), "E4 裁决：单据编号应为 bill_no，不要裸 no"),
    (re.compile(r"tyoe|reson|custmoer|rete$|levle|complet|catagory"),
     "拼写错误（见 05-例外清单）"),
]


def s(v):
    return "" if v is None else str(v).strip()


def find_header(rows):
    """找字段区表头行。返回 (行号, {列名: 列索引})。"""
    for i, r in enumerate(rows):
        vals = [fs_check.norm(x) for x in r]
        if not any(h in vals for h in fs_check.FIELD_NAMES):
            continue
        if any(h in vals for h in ("英文名称", "标准英文字段名称", "字段标准", "标准字段名称")):
            head = {}
            for j, v in enumerate(vals):
                if v and v not in head:
                    head[v] = j
            return i, head
    return None, {}


def parse_fs(path):
    # 读取公式原值。未缓存计算结果的公式不能当作空白英文名单元格。
    wb = openpyxl.load_workbook(path, read_only=True)
    try:
        ws = fs_check.find_sheet(wb)
        rows = [list(r) for r in ws.iter_rows(min_row=1, max_row=3000, max_col=40, values_only=True)]
    finally:
        wb.close()

    hdr, head = find_header(rows)
    if hdr is None:
        raise SystemExit("没找到字段区表头，请核对字段中文名和英文名称列：%s" % path)

    i_cn = next(head[h] for h in fs_check.FIELD_NAMES if h in head)
    i_en = next(head[h] for h in ("英文名称", "标准英文字段名称", "字段标准", "标准字段名称") if h in head)
    i_no = head.get("序号")

    # 列的角色不能靠列名猜：EWM 系列 FS（2026-12）把「字段名称」列填成了英文
    # （Shipment Number），「字段标准」列填成了中文（装运编号），正好反过来。
    # 判据用语言比例，不猜列名。
    if i_en is not None and i_no is not None:
        body = [r for r in rows[hdr + 1:] if s(r[i_cn] if i_cn < len(r) else None)]
        if body:
            def zh_ratio(j):
                vals = [s(r[j]) for r in body if j < len(r) and s(r[j])]
                if not vals:
                    return 0.0
                return sum(1 for v in vals if re.search(r"[\u4e00-\u9fa5]", v)) / len(vals)
            r_cn, r_en = zh_ratio(i_cn), zh_ratio(i_en)
            if r_cn < 0.5 and r_en > 0.5:
                i_cn, i_en = i_en, i_cn   # 两列填反了，换回来

    def col(*names):
        for n in names:
            if n in head:
                return head[n]
        return None

    i_no = col("序号")
    i_src = col("来源表")
    i_srcf = col("来源字段")
    i_srcn = col("来源字段说明")
    i_type = col("字段类型", "数据类型")
    # 这份模板里「字段类型」是空的，「数据类型」+「字段长度」才是有值的那两列。
    # RAW(16) 直接证明是 16 字节 GUID，是判语义最硬的证据，不读它就白瞎了。
    i_dtype = col("数据类型")
    i_len = col("字段长度")
    i_note = col("备注")

    TARGET = re.compile(r"^(dwd|dws|ads|dim)_[a-z0-9_]+$")
    start = 0
    for i, r in enumerate(rows[:hdr]):
        if s(r[0]) == "模型逻辑概述":
            start = i
    tbl_en = tbl_cn = ""
    for pref in ("dwd", "dws", "ads", "dim"):
        for r in rows[start:hdr]:
            for j, cell in enumerate(r):
                v = s(cell)
                if v.startswith(pref + "_") and TARGET.match(v):
                    tbl_en = v
                    for c2 in r:
                        c = s(c2)
                        if c and c != v and re.search(r"[\u4e00-\u9fa5]", c) and "表" not in c[:1]:
                            tbl_cn = c
                            break
                    break
            if tbl_en:
                break
        if tbl_en:
            break

    out = []
    out_rows = []
    for k, r in enumerate(rows[hdr + 1:]):
        r = list(r) + [None] * 40
        cn = s(r[i_cn])
        if not cn or cn in fs_check.FIELD_NAMES:
            continue
        out.append(dict(
            no=s(r[i_no]) if i_no is not None else "",
            cn=cn,
            fs_en=s(r[i_en]) if i_en is not None else "",
            src=s(r[i_src]) if i_src is not None else "",
            srcf=s(r[i_srcf]) if i_srcf is not None else "",
            srcn=s(r[i_srcn]) if i_srcn is not None else "",
            type=s(r[i_type]) if i_type is not None else "",
            dtype=s(r[i_dtype]) if i_dtype is not None else "",
            length=s(r[i_len]) if i_len is not None else "",
            note=s(r[i_note]) if i_note is not None else "",
            ref_cn="",
            xl_row=hdr + 2 + k,     # Excel 行号（1-based），写回时用
        ))
        out_rows.append(r)

    known = set(head.values())
    cand = []
    for j in range(40):
        if j in known or j == i_cn:
            continue
        pairs = [(s(r[i_cn]), s(r[j])) for r in out_rows if s(r[i_cn]) and s(r[j])]
        if len(pairs) < max(3, len(out) * 0.5):
            continue
        zh = [b for a, b in pairs if re.search(r"[\u4e00-\u9fa5]", b)
              and not re.search(r"[A-Za-z0-9]", b)]
        if len(zh) < len(pairs) * 0.6:
            continue
        extend = sum(1 for a, b in pairs if b.startswith(a) and len(b) > len(a))
        cand.append((extend, sum(len(b) for b in zh) / max(1, len(zh)), j))
    if cand and max(cand)[0] >= max(3, len(out) * 0.05):
        j = max(cand)[2]
        for k, r in enumerate(out_rows):
            out[k]["ref_cn"] = s(r[j]) if j < len(r) else ""

    i_std = head.get("字段标准")
    return dict(tbl_en=tbl_en, tbl_cn=tbl_cn, fields=out, sheet=ws.title,
                hdr=hdr, i_cn=i_cn, i_en=i_en, i_std=None if i_std in (i_cn, i_en) else i_std)


CONF = {
    "例外照抄": ("确定", "已裁决统一写法"),
    "例外照抄(老表)": ("确定", "老表已上线列名"),
    "字段标准": ("高", "整字段命中字段标准库"),
    "历史索引": ("高", "生产已复现，一致性复用"),
    "词根生成": ("中", "按词根逐段合成，需人扫一眼"),
    "人工裁决": ("确定", "来自你在★待确认里填的裁决"),
    "★待确认": ("低", "有片段未覆盖或有冲突，必须人定"),
    "★需细分": ("低", "中文没写清编号/名称，无法生成"),
}


def read_loop(path):
    """读回上一轮你在 FS 里填的裁决。

    返回 (decisions, roots)：
      decisions: {原字段名称 或 规范中文名: {"cn": 裁决中文, "en": 裁决英文}}
                 ← 「★待确认」sheet 的两列
      roots:     {中文词根: 英文}   ← 「缺词根」sheet 的「建议英文」列
    """
    decisions, roots = {}, {}
    try:
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except Exception:
        return decisions, roots
    if SH_TODO in wb.sheetnames:
        rows = [list(r) for r in wb[SH_TODO].iter_rows(values_only=True)]
        if rows:
            head = [s(x) for x in rows[0]]
            jk = next((i for i, h in enumerate(head) if "字段名称" in h), 1)
            # 列名是「规范中文名（可改）」和「裁决英文名（填这里）」，
            # 只按「规范中文名」/「裁决英文名」判，别再要求两段都含。
            jc = next((i for i, h in enumerate(head) if "规范中文名" in h), None)
            je = next((i for i, h in enumerate(head) if "裁决英文名" in h), None)
            ja = next((i for i, h in enumerate(head) if "采用AI候选" in h), None)
            jai = next((i for i, h in enumerate(head) if "AI候选英文名" in h), None)
            jcn = next((i for i,h in enumerate(head) if "AI候选中文名" in h), None)
            jac = next((i for i,h in enumerate(head) if "采用AI中文" in h), None)
            if jc is not None or je is not None or ja is not None:
                for r in rows[1:]:
                    r = list(r) + [None] * 16
                    key = s(r[jk])
                    if not key:
                        continue
                    cn = s(r[jc]) if jc is not None else ""
                    if not cn and jac is not None and jcn is not None and s(r[jac]).upper()=="Y":
                        cn = s(r[jcn])
                    en = s(r[je]).lower() if je is not None else ""
                    if (not en and ja is not None and jai is not None
                            and s(r[ja]).upper() in ("Y", "是", "YES", "1")):
                        en = s(r[jai]).lower()
                    if cn or en:
                        decisions[key] = {"cn": cn, "en": en}
    if SH_ROOT in wb.sheetnames:
        rows = [list(r) for r in wb[SH_ROOT].iter_rows(values_only=True)]
        if rows:
            head = [s(x) for x in rows[0]]
            jc = next((i for i, h in enumerate(head) if "待补词根" in h), 0)
            jd = next((i for i, h in enumerate(head) if "建议英文" in h), None)
            if jd is not None:
                for r in rows[1:]:
                    r = list(r) + [None] * (jd + 1)
                    cn, d = s(r[jc]), s(r[jd])
                    if cn and d:
                        roots[cn] = d.lower()
    wb.close()
    return decisions, roots


EXTRA_HEAD = ["中文词根", "英文简称", "来源FS", "补充时间"]


def save_roots(path, roots):
    """把「缺词根」sheet 里填的词根存进 23-补充词根.csv。

    之前只进内存（apply_extra），下次启动就没了 —— 这才是「补了词根还是报缺」的真因。
    """
    if not roots:
        return 0
    old = {}
    if os.path.exists(N.EXTRA_CSV):
        for r in read_dict_rows(N.EXTRA_CSV):
            cn = N.norm_cn(r.get("中文词根", ""))
            if cn:
                old[cn] = r
    n = 0
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for cn, en in roots.items():
        k = N.norm_cn(cn)
        if not k or not en:
            continue
        old[k] = {"中文词根": k, "英文简称": en, "来源FS": os.path.basename(path),
                  "补充时间": stamp}
        n += 1
    tmp = N.EXTRA_CSV + ".tmp"
    with io.open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=EXTRA_HEAD, extrasaction="ignore")
        w.writeheader()
        for k in sorted(old):
            w.writerow({x: old[k].get(x, "") for x in EXTRA_HEAD})
    os.replace(tmp, N.EXTRA_CSV)
    return n


MANUAL_CSV = os.path.join(N.D20, "22-人工裁决.csv")
MANUAL_HEAD = ["中文名", "英文名", "类型", "来源FS", "首次裁决时间", "规范中文名"]


def save_manual(path, decisions):
    """把本轮的裁决追加进 22-人工裁决.csv（已有同中文名则覆盖英文名）。

    decisions: {原字段名: {"cn": 规范中文名, "en": 英文名}}。
    只改中文名时，也会把原中文名和新中文名都映射到重算出的英文名。
    这样下一轮即使主表字段名称不变、★待确认行已经消失，仍能稳定复用。
    返回 (新增条数, 更新条数)。
    """
    if not decisions:
        return 0, 0
    old = {}
    if os.path.exists(MANUAL_CSV):
        for r in read_dict_rows(MANUAL_CSV):
            cn = N.norm_cn(r.get("中文名", ""))
            if cn:
                old[cn] = r
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fsrc = os.path.basename(path)
    add = upd = 0
    for key, dk in decisions.items():
        original = N.norm_cn(key)
        target = N.norm_cn(dk.get("cn") or key)
        en = (dk.get("en") or "").lower()
        if not target or not en or not re.fullmatch(r"[a-z][a-z0-9_]*", en):
            continue
        for cn in sorted({target, original} - {""}):
            if cn in old:
                upd += 1
                first = old[cn].get("首次裁决时间") or stamp
            else:
                add += 1
                first = stamp
            old[cn] = {"中文名": cn, "英文名": en, "类型": "字段整体",
                       "来源FS": fsrc, "首次裁决时间": first,
                       "规范中文名": target}
    tmp = MANUAL_CSV + ".tmp"
    with io.open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=MANUAL_HEAD, extrasaction="ignore")
        w.writeheader()
        for cn in sorted(old):
            w.writerow({k: old[cn].get(k, "") for k in MANUAL_HEAD})
    os.replace(tmp, MANUAL_CSV)
    return add, upd


def check_fs(fields, tbl_en):
    issues = []
    ens = [f["fs_en"] for f in fields if f["fs_en"]]
    bad = [e for e in ens if re.search(r"[A-Z]", e)]
    cols_swapped = len(ens) >= 5 and len(bad) > len(ens) * 0.5
    if cols_swapped:
        issues.append(("英文名列不是模型名",
                       "%d/%d 个英文名含大写，形如「Shipment Number」「Pallet HU」" % (len(bad), len(ens)),
                       "看起来填的是 SAP 字段描述，不是模型字段英文名。命名按中文列重算，不受影响",
                       "确认这列是否该由 ITBP 填模型英文名"))
    seen = collections.Counter(f["cn"] for f in fields)
    for cn, n in seen.items():
        if n > 1:
            issues.append(("重复中文名", cn, "出现 %d 次，模型里会撞列" % n,
                           "必须改名区分，否则生成会撞列"))
    seen_en = collections.Counter(f["fs_en"].lower() for f in fields if f["fs_en"])
    for en, n in seen_en.items():
        if n > 1:
            issues.append(("重复英文名", en, "出现 %d 次" % n, "确认是否同义字段可合并"))
    for f in fields:
        if not f["src"]:
            issues.append(("缺来源表", f["cn"], "FS 没写来源表，无法判断能否取到", ""))
        elif f["src"].lower() in ("计算", "固定值", "常量"):
            pass
        elif not f["srcf"]:
            issues.append(("缺来源字段", f["cn"], "来源表=%s 但没写来源字段" % f["src"], ""))
        if f["fs_en"] and not cols_swapped:
            for pat, why in R_VIOLATIONS:
                if pat.search(f["fs_en"]):
                    issues.append(("英文名违反裁决", "%s = %s" % (f["cn"], f["fs_en"]), why, ""))
                    break

    # 中文名本身不规范：ITBP 最常犯的几类，逐条报出来而不是让人肉眼扫。
    # 这些不一定卡住命名（夹空格、括号语序程序能自动改），所以只进体检不进 ★。
    for f in fields:
        for kind, msg in f.get("cn_issues", []):
            issues.append(("中文名不规范", f["cn"], msg, "建议按「规范中文名」列改 FS"))
        # ★待确认 已经逐条问过的问题不再复制一份到体检表：
        # 同一件事出现两次只会让人以为有两个毛病。

    return issues


THIN = Side(style="thin", color="D9D9D9")
BD = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HDR_FILL = PatternFill("solid", fgColor="2F5597")
WARN_FILL = PatternFill("solid", fgColor="FFF2CC")
BAD_FILL = PatternFill("solid", fgColor="FCE4E4")
EDIT_FILL = PatternFill("solid", fgColor="E2EFDA")


def put_sheet(wb, title, headers, data, widths, fill_rule=None, edit_col=None):
    """写一个 sheet（已存在则先删）。edit_col = 需要用户填写的列号（1-based，浅绿底）。"""
    if title in wb.sheetnames:
        del wb[title]
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = HDR_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BD
    for d in data:
        ws.append(d)
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for r in range(2, len(data) + 2):
        for c in range(1, len(headers) + 1):
            cell = ws.cell(row=r, column=c)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = BD
        if fill_rule:
            fl = fill_rule(r - 2)
            if fl:
                for c in range(1, len(headers) + 1):
                    ws.cell(row=r, column=c).fill = fl
        if edit_col:
            ws.cell(row=r, column=edit_col).fill = EDIT_FILL
    ws.freeze_panes = "C2"
    return ws


ENGINE_FLAG_PLAIN = [
    (r"^中文缺「名称/描述/编号/代码」", "没写清是名称、编号、描述还是代码"),
    (r"^缺词根:", "这个中文名里有词根库没有的词，需补词根"),
    (r"^词根/规则覆盖不到", "这个中文名拆不出对应的英文段"),
]


def _plain(flag):
    """引擎的 flag 是给我自己看的（E2、缺词根…），ITBP 看不懂，换成直白一句。"""
    for pat, txt in ENGINE_FLAG_PLAIN:
        if re.search(pat, flag):
            if pat == "^缺词根:":
                ws = flag.split(":", 1)[1]
                return "词根库缺「%s」，需补词根" % ws.replace(",", "、")
            return txt
    return flag


def _fix_sem(name, sem):
    """把英文名末段换成数据类型能证明的后缀（RAW(16) 只能是 gid）。"""
    if name == "ins_dt":
        return name
    stem, _, level = name.rpartition("_")
    if stem and re.fullmatch(r"lev[1-9]", level):
        return _fix_sem(stem, sem) + "_" + level
    fam = {"gid": ("gid", "guid", "intgraid"), "unit": ("unit",),
           "date": ("date", "dt"), "tm": ("tm", "time")}[sem]
    parts = name.split("_")
    if parts[-1] in fam:
        return name
    if parts[-1] in ("flag", "no", "cd", "name", "desc", "amt", "qty", "col"):
        parts[-1] = sem
    else:
        parts.append(sem)
    return "_".join(parts)


def run(path, mode="new", ai_flag=False, *, preview=False):
    if preview:
        ai_flag = False
    info = parse_fs(path)
    fields = info["fields"]

    # 每份 FS 开始前重读磁盘上的词库/实体表/人工裁决。GUI 是常驻进程，
    # 这些只在 import 时载入一次，用户改完 Excel 不重开程序就看不到。
    N.reload()
    FZ.reload()

    decisions, roots = read_loop(path)
    if roots and not preview:
        n2 = save_roots(path, roots)
        if n2:
            print("补的词根已存进 23-补充词根.csv（%d 条）——以后所有 FS 都认" % n2)
    N.apply_extra(roots)

    rows = []
    missing_roots = collections.Counter()
    asked = {}          # 问句 -> 第一次出现的字段序号（同一术语只问一次）
    resolved_decisions = {}

    for f in fields:
        dtype, length = f["dtype"], f["length"]
        std_cn, cn_issues = FZ.normalize(f["cn"])

        decision_key = f["cn"] if f["cn"] in decisions else (
            std_cn if std_cn in decisions else None)
        dk = decisions.get(decision_key) if decision_key else None
        if dk and dk.get("cn"):
            # 你改了中文名，就按新中文重算，并把中文本身的问题一并重判
            std_cn, cn_issues = FZ.normalize(dk["cn"])
        elif not dk:
            # 上一轮只改了规范中文名时，从 22-人工裁决.csv 恢复它。
            preferred = N._MAN_CN.get(N.norm_cn(std_cn))
            if preferred:
                std_cn, cn_issues = FZ.normalize(preferred)
        # 已落盘的人工裁决优先于本轮 sheet：答过一次就永久生效，
        # 否则下一轮 sheet 重建后答案消失，字段又会被 blockers 拦成空名。
        if not (dk and dk.get("en")):
            _m = N._MAN.get(N.norm_cn(std_cn))
            if _m:
                dk = dict(dk or {}, en=_m)

        name, source, blk = "", "★待确认", []
        long_name, segments = "", ""

        if dk and dk.get("en"):
            # 你直接给了英文名：照抄，不再拿规则重算（Q4）
            name, source = dk["en"].lower(), "人工裁决"
            if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
                blk.append(("英文名应以字母开头，只能含小写字母、数字和下划线", "格式错误", "EN:" + std_cn))
                name, source = "", "★待确认"
        else:
            blk = list(FZ.blockers(std_cn, dtype, length))
            if dk and dk.get("cn") and blk:
                # 已确认的中文名可以保留原规则词，新增歧义、未知缩写和缺词根仍需确认。
                original, _ = FZ.normalize(f["cn"])
                answered = {key for _, _, key in FZ.blockers(original, dtype, length)
                            if key.startswith("RULE:")}
                blk = [b for b in blk if b[2] not in answered]
            r = N.suggest(std_cn, mode=mode)
            cand = (r["name"] or "").lower()
            sem, _ = FZ.infer_semantic(dtype, length)
            if sem and cand:
                # 数据类型比中文名和词根都硬，先按类型纠后缀再判能不能用
                cand = _fix_sem(cand, sem)
            # 引擎内部话术只保留「缺词根」——那是人真的要补的东西；
            # 「E2 不自动补」「拆不出英文段」这类是说给程序听的，问出来只会淹没真问题。
            for x in r["flags"]:
                if x.startswith("缺词根:"):
                    blk.append((_plain(x), "引擎提示", "ROOT:" + x.split(":", 1)[1]))
                elif x:
                    blk.append((_plain(x), "体检", "FLAG:" + x))
            if r["source"] in ("★待确认", "★需细分") and not blk:
                blk.append((r.get("hint") or "这个中文名拆不出对应的英文段", r["source"], "NORULE"))
            blk = FZ._dedupe(blk)
            # 只有「引擎提示」以外的都不要卡命名：体检类提示不影响英文名本身
            hard = [b for b in blk if b[1] != "体检"]
            if not hard and cand:
                name, source = cand, r["source"]
                if len(name) > 30:
                    segments = " / ".join("%s→%s" % (cn, en) for cn, en, _ in r.get("trace", []) if en)

        existing = f["fs_en"]
        conflict = []
        if existing:
            if name and existing != name:
                conflict.append("%s建议 %s" % (source, name))
            if len(existing) > 30:
                conflict.append("原名 %d 字符，超过 30 字符" % len(existing))
            if not re.fullmatch(r"[a-z][a-z0-9_]*", existing):
                conflict.append("原名格式需核对")
            source = "；".join(["保留原英文名"] + conflict)
            name, blk = existing, []
        elif len(name) > 30:
            long_name = name
            blk.append(("候选 %s 共 %d 字符，请缩短至 30 字符以内，填入裁决英文名"
                        % (name, len(name)), "长度超限", "LEN:" + std_cn))
            name, source = "", "★待确认"

        # ★待确认只改中文名也要能永久生效。必须等规则重算完成、
        # 确认已经得到英文名后，再把原中文名和新中文名一起写进人工裁决。
        if decision_key and dk and name and not existing:
            manual_cn = N.norm_cn(dk.get("cn") or std_cn)
            resolved_decisions[decision_key] = {"cn": manual_cn, "en": name}

        for q, why, key in blk:
            if key.startswith("ROOT:"):
                for w in key[5:].split(","):
                    if w:
                        missing_roots[w] += 1

        # 同一术语只问一次：后面再遇到同一件事，让人翻到第一次那行去看。
        # 按术语键（HU / 仓位 / 类别 / DIGIT…）去重，不是按整句，
        # 否则「HU是什么意思？」和「HU是什么意思？托盘…」会被当成两个问题各问一遍。
        qs = []
        for q, why, key in blk:
            if why == "体检":
                continue
            first = asked.get(key)
            if first is None:
                asked[key] = f["no"]
                qs.append(q)
            else:
                qs.append("见上方第 %s 行" % first)

        conf = "低" if blk else CONF.get(source, ("?", ""))[0]
        # 字段标准 = 规范中文名（没有问题就只写名字）。
        # 约定：字段标准里有问题 ⇔ 英文名称留空，这条是可机械校验的硬不变式。
        hard = [q for q, why, _ in blk if why != "体检"]
        std_cell = std_cn if not hard else "；".join([std_cn] + hard)

        f["cn_issues"] = cn_issues
        f["blk"] = blk

        rows.append(dict(
            no=f["no"], cn=f["cn"], std_cn=std_cn, std_cell=std_cell,
            name=name, source=source, conf=conf, existing=existing, conflict=bool(conflict),
            qtext="；".join(qs), blk=blk, cn_issues=cn_issues,
            long_name=long_name, segments=segments,
            src=f["src"], srcf=f["srcf"], type=f["type"],
            dtype=dtype, length=length, xl_row=f["xl_row"],
            answered=bool(dk and (dk.get("cn") or dk.get("en"))),
        ))

    a, u = (0, 0) if preview else save_manual(path, resolved_decisions)
    if a or u:
        print("裁决已存进 22-人工裁决.csv（新增 %d 条，更新 %d 条）——以后所有 FS 都认" % (a, u))

    # 只把「答案会改变英文名」的字段拉进★待确认。「体检」类提示
    # （E2 缺名称、强金额词后缀不对）不卡命名，英文名已经写进 Sheet1 了，
    # 再列进来会变成「有英文名、问题却是空」的行，让人不知道该填什么。
    todo = [r for r in rows if [b for b in r["blk"] if b[1] != "体检"]]

    if preview:
        return _report(path, rows, todo, missing_roots)

    # AI 只给「★待确认」里的字段出候选，写进单独两列，不自动采用。
    # 用户在「采用AI候选」列填 Y，才会在下一轮当成裁决英文名用（并写进 22-人工裁决）。
    ai_cache = fs_ai.load_cache() if ai_flag else {}
    if ai_flag:
        import hashlib
        from fs_agent import documents
        version = sorted((str(p),p.stat().st_mtime_ns) for p in documents())
        version = hashlib.sha256(str((version,fs_ai.load_config()['model'])).encode()).hexdigest()
    ai_items = []
    for r in todo:
        if not ai_flag:
            break
        key = repr((version,N.norm_cn(r["std_cn"]),r["dtype"],r["src"],r["srcf"],r["qtext"]))
        r["cache_key"] = key
        r["ai"] = ai_cache.get(key)
        if not r.get("ai"):
            ai_items.append({"no": r["no"], "cn": r["std_cn"], "dtype": r["dtype"],
                             "src": r["src"], "srcf": r["srcf"], "question": r["qtext"]})
    if ai_flag:
        if ai_items and fs_ai.have_key():
            try:
                got = fs_ai.suggest_fields(ai_items)
                stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                n_ai = 0
                for r in todo:
                    hit = got.get(str(r["no"]))
                    if hit:
                        rec = dict(hit, ts=stamp)
                        ai_cache[r["cache_key"]] = rec
                        r["ai"] = rec
                        n_ai += 1
                fs_ai.save_cache(ai_cache)
                print("AI 候选：%d 个字段（只作参考，不自动采用）" % n_ai)
            except Exception as exc:
                print("AI 调用失败：%s" % exc)
        elif ai_items:
            print("未配置 AI API Key，跳过 AI 候选（右上角「设置」里填）")

    # ---- 直接写回 FS 原文件，不留副本（用户 2026-12-11 明确要求）。
    # 生成结果全部写在这一个文件里，回滚靠云盘的历史版本。
    wb = openpyxl.load_workbook(path)
    for t in LEGACY:
        if t in wb.sheetnames and t != info["sheet"]:
            del wb[t]
    ws = wb[info["sheet"]]
    filled = std_filled = 0
    for r in rows:
        if r["existing"]:
            continue
        row = r["xl_row"]
        # 行错位保护：中文对不上就不写（FS 结构被人动过）
        if s(ws.cell(row=row, column=info["i_cn"] + 1).value) != r["cn"]:
            continue
        cell = ws.cell(row=row, column=info["i_en"] + 1)
        if s(cell.value):
            continue
        if r["name"]:
            cell.value = r["name"]
            filled += 1
        if info.get("i_std") is not None and r["std_cell"]:
            ws.cell(row=row, column=info["i_std"] + 1).value = r["std_cell"]
            std_filled += 1

    put_sheet(wb, SH_TODO,
              ["序号", "FS 字段名称", "来源表", "来源字段", "数据类型", "问题",
               "规范中文名（ITBP填写）", "裁决英文名（可选，指定固定英文时填）",
               "AI候选英文名（参考）", "AI依据", "采用AI候选（填Y）", "状态",
               "超长规则候选（复制到H列缩短）", "词根拆解（参考）","AI候选中文名（参考）","采用AI中文（填Y）"],
              [[r["no"], r["cn"], r["src"], r["srcf"],
                "%s(%s)" % (r["dtype"], r["length"]) if r["dtype"] else "",
                r["qtext"],
                (decisions.get(r["cn"], {}).get("cn")
                 or decisions.get(r["std_cn"], {}).get("cn") or ""),
                (decisions.get(r["cn"], {}).get("en")
                 or decisions.get(r["std_cn"], {}).get("en") or ""),
                (r.get("ai") or {}).get("en", ""),
                (r.get("ai") or {}).get("why", ""),
                "",
                "已有答复，仍需补充" if r["answered"] else "等你回答",
                r["long_name"], r["segments"], (r.get("ai") or {}).get("cn",""), ""]
               for r in todo],
              [5, 26, 20, 24, 12, 62, 26, 30, 26, 40, 14, 22, 56, 64, 30, 15], edit_col=7)
    ws_todo = wb[SH_TODO]
    for c in (8, 11, 16):
        for rr in range(2, len(todo) + 2):
            ws_todo.cell(row=rr, column=c).fill = EDIT_FILL

    put_sheet(wb, SH_ROOT,
              ["待补词根（中文）", "本 FS 出现次数", "建议英文", "状态"],
              [[w, n2, roots.get(w, ""),
                "已填，下次运行生效" if roots.get(w) else "填完保存，再跑一次就生效"]
               for w, n2 in missing_roots.most_common()],
              [26, 14, 26, 34], edit_col=3)

    # 原文件被 WPS/Excel 锁着时仍会抛 PermissionError，这时报错停下，
    # 不去写「-命名.xlsx」——多一份文件就会有人在旧文件上继续填，闭环就断了。
    out_path = path
    try:
        wb.save(path)
    except PermissionError:
        wb.close()
        raise SystemExit("原文件被别的程序占用（多半是 WPS/Excel 开着），"
                         "关掉再重跑；本次不生成任何副本。")
    wb.close()

    print("=" * 78)
    print("FS：%s" % os.path.basename(path))
    print("模型：%s（%s）  字段 %d 个  模式=%s"
          % (info["tbl_en"] or "-", info["tbl_cn"] or "-", len(rows), mode))
    print("-" * 78)
    conflicts = sum(r["conflict"] for r in rows)
    print("新增英文名 %d 个；留空待确认 %d 个；冲突 %d 个（保留原名）"
          % (filled, len(todo), conflicts))
    print("写入「字段标准」：%d 个" % std_filled)
    print("缺词根 %d 个" % len(missing_roots))
    if decisions:
        print("读回你的回答：%d 条" % len(decisions))
    if roots:
        print("读回你补的词根：%d 条" % len(roots))
    print("备份：已关闭（直接改原文件，不留副本）")
    return _report(path, rows, todo, missing_roots, filled, out_path)


def _report(path, rows, todo, missing_roots, filled=0, out_path=None):
    conflicts = sum(r["conflict"] for r in rows)
    def _ai_text(r):
        ai = r.get("ai") or {}
        if ai.get("en"):
            return "%s %s（%s）" % (ai.get("cn",""),ai["en"], ai.get("why") or "")
        if ai.get("still_ask"):
            return "AI 仍不确定：%s" % ai["still_ask"]
        return ""
    return dict(path=path, n=len(rows), todo=len(todo), conflicts=conflicts,
                filled=filled, roots=len(missing_roots), out_path=out_path,
                field_info=[{k: r[k] for k in ("xl_row", "src", "srcf", "type", "dtype")} for r in rows],
                details=[("冲突" if r["conflict"] else "已保留" if r["existing"] else
                          ("已生成" if out_path else "建议") if r["name"] else
                          "缺词根" if any(k.startswith("ROOT:") for _, _, k in r["blk"])
                          else "待确认", r["no"], r["cn"], r["name"],
                          r["source"] if r["name"] else r["qtext"],
                          _ai_text(r)) for r in rows])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fs", nargs="+", help="FS 文件路径（xlsx），可给多个或给一个目录")
    ap.add_argument("--mode", default="new", choices=["new", "old"])
    a = ap.parse_args()

    targets = []
    for p in a.fs:
        if os.path.isdir(p):
            for fn in sorted(os.listdir(p)):
                if fn.lower().endswith(".xlsx") and not fn.startswith("~$") and not fn.startswith("~bak-"):
                    targets.append(os.path.join(p, fn))
        else:
            targets.append(p)

    res = []
    for t in targets:
        try:
            res.append(run(t, a.mode))
        except SystemExit as e:
            print("跳过 %s：%s" % (os.path.basename(t), e))
    if len(res) > 1:
        print("=" * 78)
        print("合计 %d 份 FS" % len(res))
        for r in res:
            print("  %-46s 字段 %3d  ★%2d  缺词根 %2d" % (
                os.path.basename(r["path"])[:44], r["n"], r["todo"], r.get("issues", 0)))


if __name__ == "__main__":
    main()
