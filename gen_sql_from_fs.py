# -*- coding: utf-8 -*-
"""
gen_sql_from_fs.py — 直接读「公司标准 FS」生成 Hive ETL SQL

适配的是现有的《模型设计》xlsx（描述型 FS），不需要改 FS 格式。
解析/体检/join 规划全部复用 fs_check.py（同目录），本文件只负责字段翻译与拼 SQL。

用法：
    python gen_sql_from_fs.py "DWD模型-HR-员工离职历史.xlsx"
    python gen_sql_from_fs.py "xxx.xlsx" -o out.sql
    python gen_sql_from_fs.py                # 不传参：自动在桌面/脚本目录找

分开跑（推荐顺序）：
    python fs_check.py "xxx.xlsx"            # 先体检 + 拿膨胀检查 SQL
    python gen_sql_from_fs.py "xxx.xlsx"     # 体检通过才生成

设计原则：
  1. 能确定的直接生成；不能确定的**不猜**，输出 ★UNRESOLVED 并列入体检报告
  2. 应用已确认的全局口径（如 dim_dept_info.dept_no 带 'D' 前缀）时，**显式报告「已自动修正」**
  3. 生成后自动跑机械校验（括号/分号/别名双向引用/列数）
  4. 生成**前**先做 FS 准入体检：FS 漏洞过大就拒绝生成，逐条列出哪一行哪一列写错了
     （评分 = 阻断100 / 严重30 / 警告5，默认阈值 60；`--no-fs-gate` 仅用于只想看代码）
"""
import sys, os, re, argparse, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import openpyxl
except ImportError:
    sys.exit('缺少依赖 openpyxl。\n'
             '在 PyCharm 底部 Terminal 里执行：\n'
             '    pip install openpyxl\n'
             '或指定解释器：\n'
             '    python -m pip install openpyxl')

import fs_check
from fs_check import (
    DT_VAR, SYS_CN, DEFAULT_FS, DEFAULT_OUT, DEFAULT_AUTHOR, DEFAULT_GATE_THRESHOLD,
    LEVEL_BLOCK, LEVEL_MAJOR, LEVEL_WARN, LEVEL_WEIGHT,
    s, norm, find_sheet, locate_blocks, read_header, detect_physical_col, get,
    parse_sources, parse_overview, parse_fields,
    issue, audit_fs_structure, audit_fs_semantics, print_fs_audit, fs_gate, gate_message,
    on_conditions, normalize_on, plan_joins,
    physical_name, pick_fs, load_fs, FsParseError,
    FS_IN_DIR, SQL_OUT_DIR, fs_stem, list_fs_files, ensure_dir,
)



_IDENT = r'[A-Za-z_][A-Za-z_0-9]*'
_LITERAL = r"'[^'\\\r\n]*'"


def _concat_part(expr):
    return "COALESCE(CAST(%s AS STRING), '')" % expr


def string_expr(rule, source, alias_for, display_name=False):
    """中文拼接按完整参数解析，单引号中的加号和逗号保留。"""
    m = re.fullmatch(r'(分隔)?拼接\s*[:：]\s*(.+)', rule)
    if m:
        sep, body = m.groups()
        token = rf"{_LITERAL}|(?:{_IDENT}\.)?{_IDENT}"
        delim = r'[,，]' if sep else r'\+'
        if not re.fullmatch(rf'(?:{token})(?:\s*{delim}\s*(?:{token}))+', body):
            raise ValueError("拼接参数错误，示例：拼接：A.X+'-'+A.Y")
        args = re.findall(token, body)
        if sep and (not args[0].startswith("'") or len(args) < 3):
            raise ValueError("分隔拼接需要单引号分隔符和至少两个参数")
        parts = []
        for arg in args:
            if arg.startswith("'"):
                parts.append(arg)
            else:
                table, _, col = arg.rpartition('.')
                part = _concat_part(alias_for(table) + '.' + col)
                parts.append('TRIM(%s)' % part if display_name else part)
        expr = ('CONCAT_WS' if sep else 'CONCAT') + '(' + ', '.join(parts) + ')'
        if display_name:
            # 所有字段都空时只剩分隔符及固定字面量，显示名仍返回 NULL。
            separator = args[0][1:-1] if sep else ''
            values = args[1:] if sep else args
            empty = separator.join(arg[1:-1] if arg.startswith("'") else '' for arg in values)
            return "NULLIF(%s, '%s')" % (expr, empty)
        return expr
    if re.fullmatch(r'去除?前导[零0]', rule):
        return "regexp_replace(CAST(%s AS STRING), '^0+(?=.)', '')" % source()
    forms = {'大写': 'upper({})', '转大写': 'upper({})', '小写': 'lower({})', '转小写': 'lower({})',
             '去空格': 'trim({})', '去首尾空格': 'trim({})', '去左空格': 'ltrim({})',
             '去右空格': 'rtrim({})', '去除所有空格': "replace({}, ' ', '')"}
    if rule in forms:
        return forms[rule].format(source())
    m = re.fullmatch(r'(?:截取|取)?([前后左右])([1-9]\d*)位', rule)
    if m:
        side, n = m.groups()
        return f'substr({source()}, 1, {n})' if side in '前左' else f'substr({source()}, -{n})'
    m = re.fullmatch(r'取?第([1-9]\d*)[到至-]([1-9]\d*)位', rule)
    if m:
        start, end = map(int, m.groups())
        if end < start:
            raise ValueError('截取结束位置不能小于开始位置')
        return f'substr({source()}, {start}, {end-start+1})'
    m = re.fullmatch(r'从第([1-9]\d*)位起取([1-9]\d*)位', rule)
    if m:
        return f'substr({source()}, {m[1]}, {m[2]})'
    raise ValueError('无法识别计算逻辑或业务逻辑：' + rule)


def resolve_field(f, ctx, report):
    """返回 (expr, kind, warn_msg or None)"""
    tgt, calc = f['tgt'], f['calc']
    src_table, src_col = f['src_table'], f['src_col']
    # FS 里「计算逻辑」和「业务逻辑」两列常混用（前缀/日期格式多写在业务逻辑），合并检索
    rule = (calc + ' ' + f.get('biz', '')).strip()
    main_alias = ctx['main_alias']
    tbl2raw = ctx['tbl2raw']
    inst = ctx['inst']

    # 1 系统字段
    if norm(tgt) == 'INS_DT':
        return 'current_timestamp', 'sys', None
    if norm(tgt) == 'DT':
        return DT_VAR, 'sys', None
    if norm(tgt) == 'INTGRAID':
        pk = [p for p in ctx['fields'] if norm(p.get('pk')) in ('Y', '是')]
        if not pk:
            report['unresolved'].append('%s: intgraid 无主键字段可推导' % tgt)
            return '★UNRESOLVED_intgraid', 'unresolved', '找不到主键'
        cols = []
        for p in pk:
            a = main_alias
            c = p['src_col'] or p['tgt']
            cols.append('%s.%s' % (a, c))
        if len(cols) == 1:
            return cols[0], 'sys', None
        return "concat_ws('^', %s)" % ', '.join(_concat_part(c) for c in cols), 'sys', None

    if f.get('_skip'):
        return "''", 'skip', None

    def alias_for(table=''):
        key = table or src_table
        if not key:
            raise ValueError('缺来源表，请填写来源表或在拼接参数中写明别名')
        return _pick_alias(key, f, main_alias, tbl2raw, inst, report, tgt)

    def source():
        if not src_col:
            raise ValueError('缺来源字段，不能推断列名')
        if not re.fullmatch(_IDENT, src_col):
            raise ValueError('来源字段请填写单个字段名')
        return alias_for() + '.' + src_col

    try:
        if not rule:
            return source(), 'direct', None
        m = re.fullmatch(r"""字母\s*["“”']?\s*([A-Za-z])\s*["“”']?\s*\+\s*(\w+)""", rule)
        if m:
            return "CONCAT('%s', %s.%s)" % (m[1], alias_for(), m[2]), 'prefix', None
        m = re.fullmatch(r'(?:格式\s*[:：]\s*)?YYYY-MM-DD(\s*HH:?MM:?SS)?', rule, re.I)
        if m:
            return 'substr(%s,1,%d)' % (source(), 19 if m[1] else 10), 'date', None
        m = re.fullmatch(r'(?:\w+的值进行)?对应\s*[:：]?\s*(.+)', rule)
        if m:
            col = source()
            whens = []
            for pair in re.split(r'[|｜,，、]', m[1]):
                item = re.fullmatch(r'\s*(\d+)\s*[-=]\s*([^\'\\\r\n]+)', pair)
                if not item or not item[2].strip():
                    raise ValueError('枚举请完整填写，例如 对应：0-否|1-是')
                whens.append("WHEN %s = '%s' THEN '%s'" % (col, item[1], item[2].strip()))
            return 'CASE\n         %s\n      END' % ('\n         '.join(whens)), 'case', None
        if calc and re.match(r'^(?:SELECT\b|CASE\s+WHEN\b|(?:COALESCE|IFNULL|ROW_NUMBER)\s*\()', calc, re.I):
            report['custom'].append('%s: SQL 片段需人工确认' % tgt)
            return calc, 'custom', None
        return string_expr(rule, source, alias_for, norm(tgt).endswith('_NAME')), 'string', None
    except ValueError as exc:
        report['unresolved'].append('第%d行 %s: %s' % (f['row'], tgt, exc))
        return '★UNRESOLVED_' + tgt, 'unresolved', str(exc)


def _pick_alias(src_table, field, main_alias, tbl2raw, inst, report, tgt):
    """按 来源表 + 关联关系 + side 定位具体别名实例"""
    raw = tbl2raw.get(norm(src_table))
    if raw is None:
        raw = next((v for v in tbl2raw.values() if norm(v) == norm(src_table)), None)
    if raw is None:
        report['unresolved'].append('%s: 来源表「%s」在数据来源表里找不到' % (tgt, src_table))
        return '★NOTABLE_' + norm(src_table)
    if raw == main_alias:
        return main_alias
    real = inst.get(field.get('_join_keys', {}).get(raw))
    if real:
        return real
    # ★不猜：非主表且 FS 没给可用的『关联关系』时，不能复用同表的其它实例
    #   （典型：dim_employee_info 既用于"直接上级"又用于"本人性别"，复用会取错人的属性）
    # 但该表在整张图里只有一个实例时不存在歧义，直接用它
    #   （典型：MVKE 只 join 一次，字段的关联关系却写在 MAKT 那一行 E.MATNR=B.MATNR）
    has = sorted({v for (r, o, s), v in inst.items() if r == raw})
    if len(has) == 1:
        return has[0]
    report['unresolved'].append(
        '%s: 来源表「%s」的『关联关系』为空或无法定位 join 实例，无法确定 join 键%s'
        % (tgt, src_table,
           '（该表已有实例 %s，但语义可能是另一条记录，不能复用）' % has if has else ''))
    return '★AMBIG_' + raw


# ---------------------------------------------------------------- 生成

def build_sql(ws_name, ovw, sources, fields, main_alias, joins, exprs, report, args):
    lines = []
    lines.append('--********************************************************************--')
    lines.append('--author: %s' % args.author)
    lines.append('--create time: %s' % datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    lines.append('--********************************************************************--')
    if ovw.get('cn'):
        lines.append('-- 目标表: %s  %s' % (ovw.get('table', ''), ovw.get('cn')))
    lines.append('-- 来源: FS「%s」' % ws_name)
    if report['fixed']:
        lines.append('-- 本脚本对 FS 做了 %d 处自动修正，见文件末尾体检报告' % len(report['fixed']))
    lines.append('')

    layer = fs_check.target_layer(ovw['table'])
    lines.append('INSERT OVERWRITE TABLE ${%s}.%s PARTITION (dt)' % (layer, ovw['table']))
    lines.append('SELECT')

    first = True
    for f in fields:
        e = exprs[f['tgt']]
        col = f['tgt']
        comment = f['cn'] or SYS_CN.get(norm(f['tgt']), '')
        if f['note']:
            comment += '（%s）' % f['note']
        if e['kind'] == 'skip':
            comment += '（FS 标注暂不处理）'
        body = e['expr']
        segs = body.split('\n')
        pre = '' if first else ', '     # 逗号放行首，和手写风格一致
        first = False
        if len(segs) == 1:
            lines.append('    %s%-62s AS %-32s-- %s' % (pre, segs[0], col, comment))
        else:
            # 多行表达式（CASE/窗口等）：AS 必须挂在最后一行，逗号挂在第一行
            lines.append('    %s%s' % (pre, segs[0]))
            for s2 in segs[1:-1]:
                lines.append('    ' + s2)
            lines.append('    %-62s AS %-32s-- %s' % (segs[-1], col, comment))
    # dt 不是第一列，也要带行首逗号
    lines.append('    , %-62s AS %-32s-- 按日分区' % (DT_VAR, 'dt'))
    # 主表
    main_src = None
    for sc in sources:
        if sc['alias'] == main_alias:
            main_src = sc
    if not main_src:
        sys.exit('找不到主表（alias=%s）的数据来源表行' % main_alias)
    main_name = physical_name(main_src)
    lines.append('')
    lines.append('FROM %s %s' % (main_name, main_alias))

    # joins
    for j in joins:
        sc = None
        for x in sources:
            if x['alias'] == j['raw']:
                sc = x
        name = physical_name(sc) if sc else '★NOTABLE'
        cols = COL_SELECT.get(j['alias'])
        if not cols:
            cols = auto_cols(j, fields, sources, main_alias)
        dt_filter = fs_check.source_where(sc, name, DT_VAR, filters=j['filters'])
        lines.append('LEFT JOIN (SELECT %s FROM %s%s) %s ON %s'
                     % (cols, name, dt_filter, j['alias'], j['on_text']))

    lines.append('')
    main_where = fs_check.source_where(main_src, main_name, DT_VAR, main_alias)
    if main_where:
        lines.append(main_where.strip())
    lines.append(';')
    return '\n'.join(lines)


def audit_footer(issues, score, threshold, ws_name):
    """把体检结果作为行注释追加到 SQL 末尾（规范禁用块注释，全用 --）"""
    if not issues:
        return []
    order = [LEVEL_BLOCK, LEVEL_MAJOR, LEVEL_WARN]
    grouped = {k: [i for i in issues if i['level'] == k] for k in order}
    out = ['', '-- ----------------------------------------------------------------',
           '-- FS 体检报告：%s（评分 %d，阈值 %d）' % (ws_name, score, threshold),
           '-- 阻断 %d / 严重 %d / 警告 %d —— 逐条见下，上线前请逐项确认或修 FS'
           % (len(grouped[LEVEL_BLOCK]), len(grouped[LEVEL_MAJOR]), len(grouped[LEVEL_WARN])),
           '-- ----------------------------------------------------------------']
    n = 0
    for lv in order:
        for it in grouped[lv]:
            n += 1
            out.append('-- [%s] %d. %s' % (lv, n, it['where']))
            out.append('--        问题：%s' % it['what'])
            out.append('--        改法：%s' % it['fix'])
    return out


COL_SELECT = {}   # 可留空 → 自动推导


def auto_cols(j, fields, sources, main_alias):
    """从字段映射推导该 join 需要哪些列（含 ON 里用到的列）"""
    need = []
    # ON 可能有多条（A.X=E.X AND A.Y=E.Y AND A.Z=E.Z），右侧列要逐个取，只取第一个会漏
    for l, r in on_conditions(j['on_text']):
        m = re.search(r'%s\.([A-Za-z_][A-Za-z0-9_]*)' % re.escape(j['alias']), r)
        if not m:
            m = re.search(r'%s\.([A-Za-z_][A-Za-z0-9_]*)' % re.escape(j['alias']), l)
        if m:
            need.append(m.group(1))
    for f in fields:
        need.extend(col for alias, col in f.get('_refs', []) if alias == j['alias'])
    seen, out = set(), []
    for c in need:
        k = norm(c)
        if k and k not in seen:
            seen.add(k)
            out.append(c)
    return ', '.join(out) if out else '*'


# ---------------------------------------------------------------- 校验

def check_prefix_siblings(fields, exprs, report):
    """同族字段前缀一致性检查。

    场景：comp_no 由 FS 写了 字母"C"+CPID → CONCAT('C', A.CPID)；
    secondment_comp_no 的来源字段是 partcpid，FS 没写前缀 → 工具会生成 A.partcpid（漏前缀）。
    这里用「来源字段互为包含关系」找出疑似漏写，只告警、不自动改（避免过度推断）。
    """
    prefixed = []   # (prefix, src_col)
    for f in fields:
        e = exprs.get(f['tgt'], {}).get('expr', '')
        m = re.match(r"CONCAT\('([A-Za-z])',\s*[A-Za-z_][A-Za-z0-9_]*\.([A-Za-z0-9_]+)\)", e)
        if m:
            prefixed.append((m.group(1), m.group(2)))

    def core(x):
        """去掉借调侧的 part 前缀，用于判断是否同族（partcpid / cpid）"""
        x = x.lower()
        return x[4:] if x.startswith('part') else x

    for f in fields:
        e = exprs.get(f['tgt'], {}).get('expr', '')
        if e.startswith('CONCAT(') or e.startswith('★'):
            continue
        src = f['src_col'] or ''
        if len(src) < 4:
            continue
        for prefix, pcol in prefixed:
            if core(src) == core(pcol) and core(src) != '' and src.lower() != pcol.lower():
                report['prefix_risk'].append(
                    '%s: 来源字段 %s 与 %s 同族（后者带了 \'%s\' 前缀），'
                    '但 FS 没写前缀规则 → 生成了 %s，请确认是否应为 CONCAT(\'%s\', %s)'
                    % (f['tgt'], f['src_col'], pcol, prefix, e, prefix, e))
                break


def validate(sql, fields, joins, main_alias):
    errs = []
    depth = 0
    for i, ln in enumerate(sql.split('\n'), 1):
        code = ln.split('--')[0]
        depth += code.count('(') - code.count(')')
        if depth < 0:
            errs.append('第 %d 行括号提前闭合' % i)
            break
    if depth != 0:
        errs.append('括号不平衡，depth=%d' % depth)
    semis = [i for i, ln in enumerate(sql.split('\n'), 1) if ln.strip() == ';']
    if len(semis) != 1:
        errs.append('独立分号应为 1 个，实际 %d' % len(semis))
    if '★' in sql:
        n = sql.count('★')
        errs.append('SQL 里有 %d 处 ★ 占位（未解析），不能直接上线' % n)
    # select 列间逗号：N 个字段 + dt = N+1 项 → 应有 N 个行首逗号
    sel = sql.split('\nFROM ')[0]
    comma_lines = [ln for ln in sel.split('\n') if ln.strip().startswith(',')]
    if len(comma_lines) != len(fields):
        errs.append('select 列间逗号数量不符：应有 %d 个，实际 %d 个'
                    % (len(fields), len(comma_lines)))
    # 简单 CASE 与搜索 CASE 不能混：CASE 后带操作数、WHEN 里又写布尔条件 = 语法错
    if re.search(r'CASE\s+[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*\s*\n\s*WHEN\s+', sql):
        errs.append('CASE 写法混用：CASE 后面跟了操作数，但 WHEN 里是布尔条件 → 必须写成裸 CASE')
    return errs


# ---------------------------------------------------------------- main

def translate_fields(fs):
    fields, report, joins = fs['fields'], fs['report'], fs['joins']
    main_alias, tbl2raw, inst = fs['main_alias'], fs['tbl2raw'], fs['inst']
    ctx = {'main_alias': main_alias, 'tbl2raw': tbl2raw, 'inst': inst,
           'fields': fields}
    exprs = {}
    for f in fields:
        expr, kind, warn = resolve_field(f, ctx, report)
        exprs[f['tgt']] = {'expr': expr, 'kind': kind}
        code = re.sub(_LITERAL, '', expr)
        f['_refs'] = re.findall(rf'\b({_IDENT})\.({_IDENT})\b', code)

    check_prefix_siblings(fields, exprs, report)

    # ---- 阶段二体检：口径层（翻译完才知道哪些字段落成了 ★ / 空串）
    fs['issues'] += audit_fs_semantics(fields, exprs, report, joins)
    fs['passed'], fs['score'] = fs_gate(fs['issues'], fs['threshold'])
    return exprs


def gen_one(fs_path, a, verbose=True, write_file=True):
    """单个 FS：体检 → 翻译 → 机械校验 → 写到 代码输出/<FS名>-开发sql.sql

    返回 dict（status: sql / draft / blocked / error），批量模式由调用方汇总。
    """
    res = {'path': fs_path, 'name': os.path.basename(fs_path),
           'status': 'error', 'msg': '', 'out': '', 'sql': ''}

    try:
        fs = load_fs(fs_path, a.fs_threshold, layer=a.layer)
    except FsParseError as e:
        res['msg'] = str(e)
        res['status'] = 'parse_error'
        if verbose:
            print(str(e))
        return res

    ws = fs['ws']

    def finish(result):
        try:
            ws.parent.close()
        except Exception:
            pass
        return result

    ovw, sources, fields = fs['ovw'], fs['sources'], fs['fields']
    report, issues = fs['report'], fs['issues']
    main_alias = fs['main_alias']
    joins = fs['joins']

    if not fs['passed']:
        # 结构层就挂了：直接报完整清单并退出，不必再跑翻译（翻译只会产出半成品）
        if verbose:
            print_fs_audit(issues, fs['score'], a.fs_threshold, ws.title, fs_path)
        res['status'] = 'blocked'
        res['msg'] = 'FS 体检未通过：评分 %d（阈值 %d）' % (fs['score'], a.fs_threshold)
        if verbose:
            print(gate_message(issues, fs['score'], a.fs_threshold))
        return finish(res)
    # 缺少必要区块时不能继续翻译。
    if not fields or not sources or not ovw.get('table'):
        if verbose:
            print_fs_audit(issues, fs['score'], a.fs_threshold, ws.title, fs_path)
        res['status'] = 'blocked'
        res['msg'] = 'FS 缺少必要区块（目标表 / 字段清单 / 数据来源表），无法生成 SQL'
        return finish(res)

    if not main_alias or not any(x['alias'] == main_alias for x in sources):
        if verbose:
            print_fs_audit(issues, fs['score'], a.fs_threshold, ws.title, fs_path)
        res['status'] = 'blocked'
        res['msg'] = '无法确定主表别名（关联关系列里没有可用的 ON 条件）'
        return finish(res)

    exprs = translate_fields(fs)
    passed, score = fs['passed'], fs['score']
    if verbose:
        print_fs_audit(issues, score, a.fs_threshold, ws.title, fs_path)

    if not passed:
        res['status'] = 'blocked'
        res['msg'] = 'FS 体检未通过：评分 %d（阈值 %d）' % (score, a.fs_threshold)
        if verbose:
            print(gate_message(issues, score, a.fs_threshold))
        return finish(res)

    sql = build_sql(ws.title, ovw, sources, fields, main_alias, joins, exprs, report, a)
    errs = validate(sql, fields, joins, main_alias)
    # 体检报告落到文件末尾：评审/上线前能看到 FS 还有哪些坑，不必翻控制台
    sql += '\n' + '\n'.join(audit_footer(issues, score, a.fs_threshold, ws.title))
    if report['skipped']:
        sql += '\n-- 已忽略 %d 个字段，未取值：%s' % (len(report['skipped']), '、'.join(report['skipped']))
    soft = bool(report['prefix_risk'])
    res['sql'] = sql

    # GUI 模式只返回内存中的 SQL，不写桌面或任何输出目录。
    if not write_file:
        res['status'] = 'draft' if (errs or soft) else 'sql'
        if errs:
            res['msg'] = '机械校验失败：%s' % errs[0]
        return finish(res)

    # 输出命名：<FS名>-开发sql.sql，落到 代码输出 目录
    if a.out:
        base = a.out
    elif DEFAULT_OUT:
        base = DEFAULT_OUT
    else:
        base = os.path.join(ensure_dir(a.outdir), '%s-开发sql.sql' % fs_stem(fs_path))

    # 有 ★ 未解析 / 校验失败 / 前缀疑似漏写 → 只写 .draft.sql，避免被当成可上线文件
    out = os.path.splitext(base)[0] + '.draft.sql' if (errs or soft) else base
    ensure_dir(os.path.dirname(os.path.abspath(out)))
    with open(out, 'w', encoding='utf-8') as fp:
        fp.write(sql + '\n')

    res['out'] = out
    res['status'] = 'draft' if (errs or soft) else 'sql'

    if verbose:
        print('FS      : %s' % fs_path)
        print('sheet   : %s' % ws.title)
        print('目标表  : %s' % ovw.get('table', ''))
        print('主表    : %s (%s)' % (main_alias, [x['en_name'] for x in sources if x['alias'] == main_alias]))
        print('字段    : %d 列 + dt' % len(fields))
        print('JOIN    : %d 个' % len(joins))
        print('输出    : %s' % out)

        def sec(title, items):
            if not items:
                return
            print('\n[%s] %d 项' % (title, len(items)))
            for it in items:
                print('  - ' + it)

        sec('已自动修正（应用知识库确认口径）', report['fixed'])
        sec('前缀疑似漏写（需你确认）', report['prefix_risk'])
        sec('物理表名推断（需确认）', report['guess'])
        sec('未解析（★，必须补 FS）', report['unresolved'])
        sec('FS 标「暂不处理」，已置空', report['skipped'])
        sec('原样嵌入，需人工确认', report['custom'])

        print('\n[机械校验]')
        if errs:
            for e in errs:
                print('  X ' + e)
        else:
            print('  括号平衡 / 分号 1 个 / 列数 %d+dt  → 通过' % len(fields))

    if errs:
        res['msg'] = '机械校验失败：%s' % errs[0]
    return finish(res)


def run_batch(a):
    """批量：目录下每个 FS 各生成一份 <FS名>-开发sql.sql"""
    src = a.fs or a.indir
    if not os.path.isdir(src):
        sys.exit('批量模式需要目录，但不存在：%s' % src)
    files = list_fs_files(src)
    if not files:
        sys.exit('目录里没有 .xlsx：%s' % src)

    ensure_dir(a.outdir)
    a.out = None   # 批量下每个文件各自命名，忽略全局 -o
    print('=' * 78)
    print('批量生成 ETL SQL：%s' % src)
    print('  找到 %d 个 FS；输出到 %s' % (len(files), a.outdir))
    print('=' * 78)

    results = []
    for i, path in enumerate(files, 1):
        print('')
        print('-' * 78)
        print('[%d/%d] %s' % (i, len(files), os.path.basename(path)))
        print('-' * 78)
        try:
            results.append(gen_one(path, a, verbose=not a.quiet))
        except Exception as e:
            print('  异常：%s: %s' % (type(e).__name__, e))
            results.append({'path': path, 'name': os.path.basename(path),
                            'status': 'error', 'msg': '%s: %s' % (type(e).__name__, e),
                            'out': ''})

    print('')
    print('=' * 78)
    print('汇总（%d 个）' % len(results))
    print('=' * 78)
    for label, key in (('已生成（可上线）', 'sql'), ('已生成草稿 .draft.sql', 'draft'),
                       ('体检未通过，未生成', 'blocked'), ('解析失败，未生成', 'parse_error'),
                       ('处理异常', 'error')):
        items = [r for r in results if r['status'] == key]
        if not items:
            continue
        print('  %s : %d' % (label, len(items)))
        for r in items:
            tail = os.path.basename(r['out']) if r['out'] else r['msg'].split('\n')[0]
            print('     %s  →  %s' % (r['name'], tail))
    print('')
    return 1 if any(r['status'] in ('blocked', 'parse_error', 'error') for r in results) else 0


def main():
    # Windows 控制台编码（cmd=GBK / PowerShell 可能=UTF-8）：保持系统默认，只加容错，
    # 避免个别字符（★、⚠）在 GBK 下抛 UnicodeEncodeError 把整个程序打断
    try:
        sys.stdout.reconfigure(errors='replace')
        sys.stderr.reconfigure(errors='replace')
    except Exception:
        pass

    ap = argparse.ArgumentParser(description='由公司标准 FS(模型设计 xlsx) 生成 Hive ETL SQL')
    ap.add_argument('fs', nargs='?', default=None,
                    help='FS 的 xlsx 路径，或一个目录（目录=批量模式）；不填则自动找')
    ap.add_argument('-o', '--out', default=None, help='输出文件；不填按 FS 名自动命名')
    ap.add_argument('--batch', action='store_true',
                    help='批量模式：处理 %s 下所有 xlsx' % FS_IN_DIR)
    ap.add_argument('--indir', default=FS_IN_DIR, help='批量输入目录（默认 %s）' % FS_IN_DIR)
    ap.add_argument('--outdir', default=SQL_OUT_DIR, help='SQL 输出目录（默认 %s）' % SQL_OUT_DIR)
    ap.add_argument('--quiet', action='store_true', help='批量时不打每个 FS 的体检明细')
    ap.add_argument('--author', default=DEFAULT_AUTHOR)
    ap.add_argument('--layer', default='', help='dwd/dws/ads，默认按目标表名前缀判断')
    ap.add_argument('--fs-threshold', type=int, default=DEFAULT_GATE_THRESHOLD,
                    help='FS 体检评分阈值，达到即拒绝生成（默认 %d）' % DEFAULT_GATE_THRESHOLD)
    a = ap.parse_args()

    # 无参数（PyCharm 直接点运行）→ 批量处理 FS输入 目录；传文件路径 → 只跑那一个
    if a.batch or (a.fs and os.path.isdir(a.fs)) or (not a.fs and list_fs_files(a.indir)):
        sys.exit(run_batch(a))

    a.fs = pick_fs(a.fs)
    if not os.path.exists(a.fs):
        sys.exit('FS 文件不存在：%s' % a.fs)

    r = gen_one(a.fs, a, verbose=True)
    if r['status'] == 'error':
        sys.exit(r['msg'])
    if r['status'] == 'blocked':
        sys.exit('\n>>> ' + r['msg'])
    if r['status'] == 'draft':
        sys.exit(1)


if __name__ == '__main__':
    main()
