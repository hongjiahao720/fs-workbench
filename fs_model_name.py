# -*- coding: utf-8 -*-
"""模型英文命名：按主题域 + 增全量生成正式表名，写回 FS 的「模型逻辑概述」区块。

规则见 E:\\知识库\\00-规范\\07-数据模型管理规范.md §2：
    dwd_主题域_定义表名_增全量标识    例：dwd_inv_hu_pack_journal_df
    维度表 dim_定义表名
主题域与英文简称来自 E:\\知识库\\20-命名\\25-主题域.csv（数据驱动，改表不改代码）。
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import openpyxl

import fspaths
from fs_check import find_sheet, norm, overview_header
from csv_utils import read_dict_rows

DOMAIN_CSV = "25-主题域.csv"
TABLE_EX_CSV = "26-模型表名例外.csv"

SUFFIXES = (
    ("每日全量", "_df"), ("每日增量", "_di"),
    ("每周增量", "_wi"), ("每周全量", "_wf"),
    ("每月增量", "_mi"), ("每月全量", "_mf"),
    ("实时", "_rt"),
)
SUFFIX_CODES = tuple(code for _, code in SUFFIXES)


def _s(v):
    return "" if v is None else str(v).strip()


def load_domains(path=None):
    path = path or os.path.join(fspaths.ensure(), DOMAIN_CSV)
    if not os.path.isfile(path):
        return []
    out = []
    for r in read_dict_rows(path):
        cn = _s(r.get("主题域中文名"))
        code = _s(r.get("英文简称")).upper()
        if cn and code:
            out.append(dict(cn=cn, code=code, note=_s(r.get("说明"))))
    return out


def resolve_domain(text, domains=None):
    t = _s(text)
    if not t:
        return None
    domains = domains if domains is not None else load_domains()
    for d in domains:
        if t == d["cn"] or t.upper() == d["code"]:
            return d
    cands = [d for d in domains if t in d["cn"] or d["cn"] in t]
    return cands[0] if len(cands) == 1 else None


def clean_cn(raw):
    """FS 里的中文名可能夹着换行英文（如「仓库任务\\nWarehouse Tasks Open」）。"""
    txt = _s(raw)
    if not txt:
        return ""
    lines = [x.strip() for x in re.split(r"[\r\n]+", txt) if x.strip()]
    zh = [x for x in lines if re.search(r"[\u4e00-\u9fa5]", x)]
    if zh:
        txt = "".join(zh)
    txt = re.sub(r"[\s　]+", "", txt)
    return txt


def load_table_exceptions(path=None):
    """中文表名 → 定义表名 的手工例外（26-模型表名例外.csv）。"""
    path = path or os.path.join(fspaths.ensure(), TABLE_EX_CSV)
    if not os.path.isfile(path):
        return {}
    out = {}
    for r in read_dict_rows(path):
        cn = _s(r.get("中文表名"))
        dn = _s(r.get("定义表名"))
        if cn and dn:
            out[clean_cn(cn)] = dn
    return out


def suggest_def_name(cn, reload=False):
    """中文名 → 定义表名（用字段命名引擎）。返回 (name, source, flags)。"""
    ex = load_table_exceptions()
    hit = ex.get(clean_cn(cn))
    if hit:
        return hit, "表名例外", []
    import naming_v5 as N
    if reload:
        N.reload()
    r = N.suggest(cn, mode="new") if cn else {}
    name = (r.get("name") or "").strip()
    flags = list(r.get("flags") or [])
    source = r.get("source") or ""
    if source.startswith("★"):
        flags = flags or [source]
    return name, source, flags


def build_table_name(domain_cn, def_name, suffix="_df"):
    d = resolve_domain(domain_cn)
    dn = _s(def_name).strip("_")
    if not d or not dn:
        return ""
    if d["code"].upper() == "DIM":
        return "dim_" + dn
    return "dwd_%s_%s%s" % (d["code"].lower(), dn, suffix or "_df")


def validate_table_name(name):
    n = _s(name)
    probs = []
    if not n:
        return ["表名为空"]
    if not re.fullmatch(r"[a-z][a-z0-9_]*", n):
        probs.append("只能用小写字母、数字、下划线")
    if n.startswith("dim_"):
        return probs
    if not re.match(r"^(dwd|dws|ads)_", n):
        probs.append("必须以 dwd_ / dws_ / ads_ / dim_ 开头")
        return probs
    codes = {d["code"].lower() for d in load_domains()}
    seg = n.split("_")
    if len(seg) < 4 or seg[1] not in codes:
        probs.append("第二段「%s」不是 25-主题域.csv 里的主题域简称" % (seg[1] if len(seg) > 1 else "?"))
    if not n.endswith(SUFFIX_CODES):
        probs.append("缺少增全量标识（_df/_di/_wi/_wf/_mi/_mf/_rt）")
    return probs


def _top_rows(ws, n=80):
    return [list(r) for r in ws.iter_rows(min_row=1, max_row=min(ws.max_row, n), values_only=True)]


def scan_rows(rows):
    """定位「模型逻辑概述」「数据来源表」两个区块的表头行与数据行。"""
    info = dict(ov=None, src=None)
    start = None
    for j, row in enumerate(rows):
        head = {norm(v): k for k, v in enumerate(row) if _s(v)}
        if any(v.startswith("模型逻辑概述") for v in head):
            start = j
            continue
        titled = (start is not None and j <= start + 4 and "英文表名" in head
                  and any(v in head for v in ("序号", "中文表名", "中文含义")))
        if not titled and not overview_header(head):
            continue
        ov = dict(hdr=j, head=head, data=None)
        for k in range(j + 1, min(j + 5, len(rows))):
            if any(_s(v).startswith("模型逻辑详情") for v in rows[k]):
                break
            if any(_s(v) for v in rows[k]):
                ov["data"] = k
                break
        info["ov"] = ov
        break
    for i, r in enumerate(rows):
        first = _s(r[0]) if r else ""
        if not first.startswith("数据来源表"):
            continue
        for j in range(i + 1, min(i + 5, len(rows))):
            head = {_s(v): k for k, v in enumerate(rows[j]) if _s(v)}
            if "来源系统" in head or "英文表名" in head:
                data = []
                k = j + 1
                while k < len(rows):
                    if not any(_s(v) for v in rows[k]):
                        break
                    data.append(k)
                    k += 1
                info["src"] = dict(hdr=j, head=head, data=data)
                break
        break
    return info


def read_info(path):
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        rows = _top_rows(find_sheet(wb))
    finally:
        wb.close()
    sc = scan_rows(rows)
    ov = sc.get("ov")
    out = dict(tbl_en="", cn_raw="", cn="", has_cn_col=False, has_row=False, has_src_phys=False)
    if ov and ov["data"] is not None:
        head, vals = ov["head"], rows[ov["data"]]

        def gv(name):
            k = head.get(name)
            return _s(vals[k]) if k is not None and k < len(vals) else ""

        out["tbl_en"] = gv("英文表名")
        out["has_cn_col"] = "中文表名" in head
        out["cn_raw"] = gv("中文表名") or gv("中文含义")
        out["cn"] = clean_cn(out["cn_raw"])
        out["has_row"] = True
    src = sc.get("src")
    if src:
        out["has_src_phys"] = "中台表名" in src["head"]
    return out


def apply_table(path, table_name, cn=""):
    """写回：英文表名（模型逻辑概述）+ 中文表名（有该列才写）+ 清掉中台表名里误填的旧表名。"""
    wb = openpyxl.load_workbook(path)
    ws = find_sheet(wb)
    rows = _top_rows(ws)
    sc = scan_rows(rows)
    ov = sc.get("ov")
    if not ov or ov["data"] is None or "英文表名" not in ov["head"]:
        wb.close()
        return dict(ok=False, error="没找到「模型逻辑概述」区块的「英文表名」列")
    head = ov["head"]
    r = ov["data"] + 1
    col_en = head["英文表名"] + 1
    old = _s(ws.cell(row=r, column=col_en).value)
    ws.cell(row=r, column=col_en).value = table_name
    if cn and "中文表名" in head:
        ws.cell(row=r, column=head["中文表名"] + 1).value = cn
    cleared = 0
    if old:
        src = sc.get("src")
        if src and "中台表名" in src["head"]:
            c = src["head"]["中台表名"] + 1
            for k in src["data"]:
                cell = ws.cell(row=k + 1, column=c)
                if _s(cell.value).lower() == old.lower():
                    cell.value = None
                    cleared += 1
    try:
        wb.save(path)
    except PermissionError:
        wb.close()
        raise SystemExit("原文件被别的程序占用（多半是 WPS/Excel 开着），关掉再重跑")
    wb.close()
    return dict(ok=True, path=path, old=old, table=table_name, cn=cn, cleared=cleared)


def auto_name(path, domain_cn, suffix="_df", reload=True, cn_override=None):
    """读 FS 中文名 → 生成正式表名。返回 dict(ok, cn, old_cn, def_name, table, error)。

    cn_override=None 用 FS「模型逻辑概述」里的中文名；传字符串（可空）则以它为准。
    """
    info = read_info(path)
    old_cn = info["cn"]
    if cn_override is None:
        cn = old_cn
        if not cn:
            return dict(ok=False, cn="", old_cn=old_cn, table=info["tbl_en"],
                        error="FS「模型逻辑概述」里没有中文名（中文表名/中文含义都为空）")
    else:
        cn = clean_cn(cn_override)
        if not cn:
            return dict(ok=False, cn="", old_cn=old_cn, table=info["tbl_en"], error="中文表名为空")
    name, source, flags = suggest_def_name(cn, reload=reload)
    if flags or not name:
        return dict(ok=False, cn=cn, old_cn=old_cn, def_name=name, table=info["tbl_en"],
                    error="中文名「%s」翻不出干净的定义名（%s）；先在「字段命名」里补词根/裁决" % (
                        cn, "、".join(flags) or source))
    table = build_table_name(domain_cn, name, suffix)
    if not table:
        return dict(ok=False, cn=cn, old_cn=old_cn, def_name=name, table=info["tbl_en"],
                    error="主题域「%s」不在 25-主题域.csv 里" % domain_cn)
    probs = validate_table_name(table)
    if probs:
        return dict(ok=False, cn=cn, old_cn=old_cn, def_name=name, table=table, error="；".join(probs))
    return dict(ok=True, cn=cn, old_cn=old_cn, def_name=name, source=source, table=table,
                old=info["tbl_en"])
