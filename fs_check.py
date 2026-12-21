# -*- coding: utf-8 -*-
"""
fs_check.py — FS(模型设计 xlsx) 解析 + 准入体检 + StarRocks 膨胀检查 SQL 生成

职责边界（拆分后）：
    * 本文件负责：读 FS → 解析三区块 → 关联关系换算 → 结构体检 → join 规划 → 生成「取数前先跑」的膨胀检查 SQL
    * gen_sql_from_fs.py 负责：字段翻译 + 拼 HiveSQL（import 本文件复用解析结果，不复制两份）

用法：
    python fs_check.py "DWD模型-HR-员工借调信息.xlsx"                # 只体检 + 打印检查 SQL
    python fs_check.py "xxx.xlsx" -o check.sql                     # 把检查 SQL 写文件
    python fs_check.py "xxx.xlsx" --dt 2026-12-08 --quick           # 指定分区 / 只查右表键重复度
    python fs_check.py "xxx.xlsx" --sql-only                        # 只输出 SQL，不打印体检明细

检查 SQL 输出位置：不传 -o 时直接打印到 stdout（管道重定向/复制到 StarRocks 客户端均可）。

fs_check.py 与 gen_sql_from_fs.py 已合并的硬性规则：
    1. 中台表名缺失 = 阻断（本工具不猜物理表名）
    2. _df 全量表必须带 dt；dt 写成运行时算出的字面量（默认昨天，--dt 覆盖）
    3. 关联关系支持「别名.列=别名.列」和「表名-列=表名-列」两种写法，后者按『数据来源表』换算
    4. 膨胀检查两档：默认真跑 LEFT JOIN 算 fanout/match_rate；--quick 只查右表键重复度
"""
import sys, os, re, argparse, datetime

try:
    import openpyxl
except ImportError:
    sys.exit('缺少依赖 openpyxl。\n'
             '在 PyCharm 底部 Terminal 里执行：\n'
             '    pip install openpyxl')

DT_VAR = "'${g_biz_date}'"

# ==================== 常用默认值（改了这里就能直接在 PyCharm 点运行）====================
DEFAULT_FS = r''                      # 留空 = 自动在 SEARCH_DIRS 里找 .xlsx
DEFAULT_OUT = r''                     # 留空 = 只打印到 stdout

DEFAULT_AUTHOR = os.environ.get('FS_AUTHOR') or os.environ.get('USERNAME') or 'unknown'

SEARCH_DIRS = [
    os.path.join(os.path.expanduser('~'), 'Desktop'),
]

# 批量模式的默认输入/输出目录
FS_IN_DIR = os.path.join(os.path.expanduser('~'), 'Desktop', 'FS输入')
SQL_OUT_DIR = os.path.join(os.path.expanduser('~'), 'Desktop', '代码输出')
ISSUE_SHEET = '存在问题'
# =====================================================================================

# 系统字段中文名兜底（FS 里 intgraid / ins_dt 常不写中文名）
SYS_CN = {'INTGRAID': '唯一id', 'INS_DT': '插入时间', 'DT': '按日分区'}

# 已确认的全局口径（见 E:\知识库\00-规范\01-数仓开发规范.md）
PREFIX_TABLES = ('dim_dept_info',)   # 该表 join 键存带 'D' 前缀的值
DEFAULT_DT_MODE = 'df'


# ---------------------------------------------------------------- 工具

def s(v):
    if v is None:
        return ''
    if isinstance(v, float) and v == int(v):
        v = int(v)
    return str(v).strip()


def norm(x):
    return re.sub(r'\s+', '', s(x)).upper()


FIELD_NAMES = ('字段名称', '标准中文名称', '字段标准中文')


def find_sheet(wb):
    """命名、写回、体检共用表头定位。说明页的名称不作为选表依据。"""
    auxiliary = {ISSUE_SHEET, '★待确认', '缺词根', '命名结果', 'FS体检'}
    sheets = [ws for ws in wb.worksheets if ws.title not in auxiliary]
    if len(sheets) == 1:
        return sheets[0]
    candidates = []
    for ws in sheets:
        for row in ws.iter_rows(values_only=True):
            headers = {norm(v) for v in row if v}
            if headers.intersection(FIELD_NAMES) and headers.intersection(
                    ('英文名称', '标准英文字段名称', '字段标准', '标准字段名称', '来源字段')):
                candidates.append(ws)
                break
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        raise FsParseError('发现多个模型工作表（%s），请按模型拆分后再加工。'
                           % '、'.join(ws.title for ws in candidates))
    raise FsParseError('未找到模型工作表，请检查字段明细表头。工作表：' + '、'.join(wb.sheetnames))


def overview_header(vals):
    """概述表头仅凭列名也可识别，排除来源表和明细表头。"""
    return ('序号' in vals and '英文表名' in vals
            and any(k in vals for k in ('应用场景', '数据密级', '中文表名', '中文含义'))
            and not any(k in vals for k in ('来源系统', '表别名', *FIELD_NAMES)))


def locate_blocks(ws):
    """返回 (sources_header_row, overview_header_row, fields_header_row)"""
    src = ovw = fld = None
    for r in range(1, ws.max_row + 1):
        vals = [norm(ws.cell(row=r, column=c).value) for c in range(1, ws.max_column + 1)]
        joined = '|'.join(vals)
        if src is None and '来源系统' in joined:
            src = r
        if fld is None and any(k in vals for k in FIELD_NAMES) and '序号' in vals:
            fld = r
        if ovw is None and overview_header(vals):
            ovw = r
        if src and ovw and fld:
            break
    return src, ovw, fld


def read_header(ws, row):
    """返回 {norm(header): col_index}；表头缺标签时按值特征补识别"""
    h = {}
    for c in range(1, ws.max_column + 1):
        v = norm(ws.cell(row=row, column=c).value)
        if v and v not in h:
            h[v] = c
    return h


def detect_physical_col(ws, hdr_row, header):
    """FS 缺陷兼容：『中台表名』列头有时是空的，靠值特征识别（ods_/dwd_/dws_ 开头）"""
    if '中台表名' in header:
        return header['中台表名']
    best, best_hits = None, 0
    for c in range(1, ws.max_column + 1):
        if c in header.values():
            continue
        hits = 0
        for r in range(hdr_row + 1, min(hdr_row + 30, ws.max_row + 1)):
            v = s(ws.cell(row=r, column=c).value)
            if re.match(r'^(ods|dwd|dws|tmp|dev)_', v, re.I) or re.match(r'^(ods|dwd|dws)\.', v, re.I):
                hits += 1
        if hits > best_hits:
            best, best_hits = c, hits
    return best if best_hits >= 2 else None


def get(row_vals, header, *names):
    for n in names:
        key = norm(n)
        if key in header:
            v = row_vals.get(header[key], '')
            if v:
                return v
    return ''


# ---------------------------------------------------------------- 解析

FILTER_HEADERS = ('过滤条件', '筛选条件', '取数条件', '业务过滤', '业务过滤条件', 'WHERE')


def filter_entries(vals, header):
    return [(key, vals[header[key]]) for key in FILTER_HEADERS if key in header and vals[header[key]]]

def parse_sources(ws, hdr_row):
    h = read_header(ws, hdr_row)
    phys_col = detect_physical_col(ws, hdr_row, h)
    out = []
    r = hdr_row + 1
    while r <= ws.max_row:
        vals = {c: s(ws.cell(row=r, column=c).value) for c in range(1, ws.max_column + 1)}
        alias = get(vals, h, '表别名')
        en = get(vals, h, '英文表名')
        if not alias and not en:
            break
        zh = vals.get(phys_col, '') if phys_col else get(vals, h, '中台表名')
        out.append({
            'row': r,
            'alias': alias,
            'en_name': en,
            'zh_name': zh,
            'cn': get(vals, h, '中文含义'),
            'sys': get(vals, h, '来源系统'),
            'note': get(vals, h, '备注'),
            'filters': filter_entries(vals, h),
            'load': get(vals, h, '入湖方式'),
        })
        r += 1
    return out


def parse_overview(ws, hdr_row):
    h = read_header(ws, hdr_row)
    r = hdr_row + 1
    while r <= ws.max_row:
        vals = {c: s(ws.cell(row=r, column=c).value) for c in range(1, ws.max_column + 1)}
        # 区块在「模型逻辑详情」表头处结束；不截断会把下一块的表头当成目标表名
        blob = '|'.join(norm(v) for v in vals.values() if v)
        if any(k in vals.values() for k in FIELD_NAMES) or '来源系统' in blob:
            break
        en = get(vals, h, '英文表名')
        if en:
            return {
                'row': r,
                'table': en,
                'cn': get(vals, h, '中文表名', '中文含义'),
                'scene': get(vals, h, '应用场景'),
                'note': get(vals, h, '备注'),
                'filters': filter_entries(vals, h),
                'freq': get(vals, h, '时效性要求'),
            }
        r += 1
    return {}


def detect_english_col(ws, hdr_row, header):
    """字段区的英文名列：优先按表头名，其次按值特征。

    FS 模板各版本叫法不一：『英文名称』『标准英文字段名称』『字段标准』。
    前两者是明确叫法；『字段标准』多数模板里放的就是目标列英文名，但也可能
    是空列（借调 FS 就是空着、英文写在『英文名称』），所以按值特征确认。
    """
    for name in ('英文名称', '标准英文字段名称'):
        if name in header:
            return header[name], name
    cand = header.get('字段标准') or header.get('标准字段名称')
    if cand:
        vals = [s(ws.cell(row=r, column=cand).value)
                for r in range(hdr_row + 1, min(hdr_row + 40, ws.max_row + 1))]
        vals = [v for v in vals if v]
        if vals:
            snake = sum(1 for v in vals if re.match(r'^[a-z][a-z0-9_]*$', v))
            if snake * 2 >= len(vals):
                return cand, '字段标准'
    return None, None


def parse_fields(ws, hdr_row):
    h = read_header(ws, hdr_row)
    en_col, en_hdr = detect_english_col(ws, hdr_row, h)
    out = []
    r = hdr_row + 1
    while r <= ws.max_row:
        vals = {c: s(ws.cell(row=r, column=c).value) for c in range(1, ws.max_column + 1)}
        # 区块结束：整行空，或撞上下一块的表头（如『数据来源表』）
        blob = '|'.join(norm(v) for v in vals.values() if v)
        if '来源系统' in blob or ('表别名' in blob and '字段名称' not in blob):
            break
        col = vals.get(en_col, '') if en_col else get(vals, h, '英文名称', '标准英文字段名称')
        row_has = any(vals.get(h.get(k)) for k in ('序号', *FIELD_NAMES, '来源表', '来源字段'))
        if not col and not row_has:
            break
        out.append({
            'row': r,
            'seq': get(vals, h, '序号'),
            'cn': get(vals, h, *FIELD_NAMES),
            'tgt': col,
            'pk': get(vals, h, '主键'),
            'getway': get(vals, h, '获取方式'),
            'src_table': get(vals, h, '来源表'),
            'src_col': get(vals, h, '来源字段'),
            'calc': get(vals, h, '计算逻辑'),
            'biz': get(vals, h, '业务逻辑'),
            'on': get(vals, h, '关联关系'),
            'note': get(vals, h, '备注'),
            'filters': filter_entries(vals, h),
        })
        r += 1
    return out


# ---------------------------------------------------------------- FS 准入体检

# 级别与权重：阻断项出现即拒绝；严重项累计到阈值也拒绝
LEVEL_BLOCK, LEVEL_MAJOR, LEVEL_WARN = '阻断', '严重', '警告'
LEVEL_WEIGHT = {LEVEL_BLOCK: 100, LEVEL_MAJOR: 30, LEVEL_WARN: 5}
DEFAULT_GATE_THRESHOLD = 60


def issue(issues, level, where, what, fix):
    """登记一条 FS 缺陷。where=「第N行 列名/字段名」，fix=怎么改"""
    issues.append({'level': level, 'where': where, 'what': what, 'fix': fix})


_CONDITION = re.compile(
    r'过滤|筛选|[只仅](?:取|保留|选|含)|排除|剔除|去重|取最新|取第一|取最大|取最小|分组汇总|汇总计算|聚合|'
    r'等于|大于|小于|非空|不为空|[=＝<>≤≥≠]|\b(?:where|having|distinct|row_number|group\s+by|is\s+null|is\s+not\s+null|in\s*\(|like\b)',
    re.I)
_SOURCE_EQUALITY = re.compile(
    r"(?:(?:过滤(?:条件)?|筛选(?:条件)?|仅保留|只保留|仅取|只取|WHERE)\s*[:：]?\s*)?"
    r"(?:([A-Za-z_][A-Za-z_0-9]*)\.)?([A-Za-z_][A-Za-z_0-9]*)\s*=\s*(?:'([\w .:/+-]*)'|([+-]?[0-9]+(?:\.[0-9]+)?))", re.I)


def _string_predicate(match):
    return "%s = '%s'" % (match[2], match[3] if match[3] is not None else match[4])


def audit_filters(sources, ovw, fields, main_alias, joins, issues):
    """只下推明确绑定在来源表行、主表直连右表上的等值条件。"""
    aliases = {main_alias, *(j['raw'] for j in joins)}
    filtered = {j['raw'] for j in joins if j['filters']}
    fix = "在对应「数据来源表」行的备注填写单个等值条件，如 过滤：ACTIVE='1'。复杂条件需人工核实。"
    for source in sources:
        entries = list(source['filters'])
        if _CONDITION.search(source['note']):
            entries.append(('备注', source['note']))
        for label, text in entries:
            alias = source['alias']
            m = _SOURCE_EQUALITY.fullmatch(text)
            if (not m or (m[1] and norm(m[1]) != norm(alias)) or norm(m[2]) == 'DT'
                    or alias not in aliases or len(entries) != 1):
                issue(issues, LEVEL_BLOCK, '第%d行 来源表 %s %s' % (source['row'], alias, label),
                      '无法将该条件安全应用到本行取数和膨胀检查：' + text[:80], fix)
                continue
            source['predicate'] = _string_predicate(m)

    for item in [ovw, *fields]:
        if not item:
            continue
        left = {l.partition('.')[0] for l, _ in on_conditions(item.get('on'))}
        if left & filtered or (item.get('_right_filters') and (left != {main_alias} or not item.get('_join_keys'))):
            issue(issues, LEVEL_BLOCK, '第%d行 %s 关联关系' % (item['row'], item['tgt']),
                  '含右表过滤的关联必须从主表直接连接，无法确定多级关联的取数范围', fix)
        entries = list(item['filters'])
        for key, label in (('note', '备注'), ('scene', '应用场景'), ('freq', '时效性要求'), ('getway', '获取方式')):
            if _CONDITION.search(item.get(key, '')):
                entries.append((label, item[key]))
        for label, text in entries:
            issue(issues, LEVEL_BLOCK, '第%d行 %s %s' % (item['row'], item.get('tgt', '模型概述'), label),
                  '该处的业务条件无法自动应用：' + text[:80], fix)


def target_layer(table):
    prefix = table.lower().partition('_')[0]
    return {'dwd': 'dwd', 'dws': 'dws', 'ads': 'ads', 'dim': 'dwd'}.get(prefix)


def audit_fs_structure(ws, ws_name, sources, fields, ovw, threshold,
                       src_hdr_row=None, fld_hdr_row=None, layer=None):
    """阶段一：解析完就查——这些错误会导致生成的 SQL 必然错或必然跑不了"""
    issues = []

    # ---- 『数据来源表』表头缺「中台表名」整列
    # 和"某几行没填"是两回事：整列不存在时逐行报 N 条会把其它问题淹掉，用户也看不出根因是缺列
    src_hdr = read_header(ws, src_hdr_row) if src_hdr_row else {}
    phys_col = detect_physical_col(ws, src_hdr_row, src_hdr) if src_hdr_row else None
    has_phys_col = bool(phys_col) or ('中台表名' in src_hdr)
    if sources and not has_phys_col:
        issue(issues, LEVEL_BLOCK, '『数据来源表』区块 第%s行表头' % (src_hdr_row or '?'),
              '整块没有「中台表名」列：%d 张来源表（%s）只写了英文表名，'
              '工具无法定位物理表，所有取数字段都会落成 ★NOTABLE'
              % (len(sources), ','.join(sc['en_name'] or sc['alias'] or '?' for sc in sources)),
              '在『数据来源表』表头加一列「中台表名」，逐行填物理表名（ods_/dwd_ 开头，如 ods_hr_x_df）；'
              '本工具不猜表名')

    # ---- 目标表
    tgt = (ovw.get('table') or '').strip()
    if not tgt:
        issue(issues, LEVEL_BLOCK, '『模型逻辑概述』区块',
              '目标表名为空，无法生成 INSERT 目标表', '在该区块的「英文表名」里填目标表名，如 dwd_xxx_df')
    elif not target_layer(tgt) or not re.fullmatch(r'[a-z]+_[a-z0-9_]+', tgt, re.I):
        issue(issues, LEVEL_BLOCK, '目标表 %s' % tgt, '无法确定目标表和写入库',
              '填写以 dwd_、dws_、ads_ 或 dim_ 开头的英文表名，不带库名')
    elif layer and layer.lower() != target_layer(tgt):
        issue(issues, LEVEL_BLOCK, '目标表 %s' % tgt, '指定库 %s 与目标层不一致' % layer,
              '使用目标库 %s 或取消手工指定' % target_layer(tgt))
    elif tgt.lower().startswith('dws_') and tgt.lower().endswith('_mi'):
        issue(issues, LEVEL_BLOCK, '目标表 %s' % tgt, '月表不适用按日 dt 分区的生成模板',
              '核对目标表 DDL 与月度写入范围，按真实分区单独开发')
    elif not tgt.lower().startswith('dim_'):
        try:
            import fs_model_name as _FMN
            _codes = {d['code'].lower() for d in _FMN.load_domains()}
        except Exception:
            _codes = {'sal', 'prd', 'pur', 'fac', 'qty', 'fin', 'inv', 'hrm', 'gen', 'stat'}
        _seg = tgt.lower().split('_')
        if len(_seg) < 4 or _seg[1] not in _codes or not re.search(r'_(df|di|wi|wf|mi|mf|rt)$', tgt.lower()):
            issue(issues, LEVEL_WARN, '目标表 %s' % tgt,
                  '不符合 07 表命名规范：应为 层_主题域_定义表名_增全量标识（如 dwd_inv_hu_pack_journal_df），'
                  '当前不含主题域简称或增全量标识（可能带业务系统名）',
                  '在「模型英文命名」里选主题域、增全量后重新生成')

    # ---- 中台表名：填的是正式表名（dwd_/dws_/ads_/dim_ 开头）说明填错了列
    for sc in sources or []:
        zh = (sc.get('zh_name') or '').strip()
        if re.match(r'^(dwd|dws|ads|dim)_[a-z0-9_]+$', zh, re.I):
            issue(issues, LEVEL_WARN, '第%s行 %s（别名 %s）' % (sc.get('row'), sc.get('en_name'), sc.get('alias')),
                  '「中台表名」填的是正式表名 %s；这列应填 ods_ 物理表名，正式表名只填在『模型逻辑概述』的「英文表名」' % zh,
                  '删除或改成对应的 ods_ 表名；正式表名用「模型英文命名」生成')

    # ---- 字段清单
    # 报错文案要报 FS 里真实存在的列名：模板各版本叫「英文名称」/「字段标准」，报错说错列名会让人找不到地方改
    fld_hdr = read_header(ws, fld_hdr_row) if fld_hdr_row else {}
    _, en_label = detect_english_col(ws, fld_hdr_row, fld_hdr) if fld_hdr_row else (None, None)
    en_txt = '「%s」' % (en_label or '英文名称')

    if not fields:
        issue(issues, LEVEL_BLOCK, '『模型逻辑详情』区块',
              '一个字段都没解析到', '确认该区块的表头含「序号」「字段名称」和英文名列（如「英文名称」/「字段标准」）')

    seen_tgt = {}
    seen_seq = {}
    for f in fields:
        loc = '第%d行 %s' % (f['row'], f['tgt'] or '(%s为空)' % (en_label or '英文名称'))
        # 英文名称
        if not f['tgt']:
            issue(issues, LEVEL_BLOCK, '第%d行' % f['row'],
                  '字段%s为空（中文名 %s），生成时该列会消失，导致目标表列位错位'
                  % (en_txt, f['cn'] or '?'), '补%s；若该字段本期不产出，从 FS 里删掉这一行' % en_txt)
            continue
        if f['tgt'] in seen_tgt:
            issue(issues, LEVEL_BLOCK, loc,
                  '%s与第%d行重复，目标表会出现同名列' % (en_txt, seen_tgt[f['tgt']]),
                  '两者只保留一个；若是不同含义请改名区分')
        seen_tgt[f['tgt']] = f['row']
        # 序号
        if f['seq']:
            if f['seq'] in seen_seq:
                issue(issues, LEVEL_MAJOR, loc,
                      '序号与第%d行重复（都是 %s），行序即目标表列序，重复说明复制粘贴没改'
                      % (seen_seq[f['seq']], f['seq']), '重排序号，保证 1..N 连续')
            seen_seq[f['seq']] = f['row']
        # 中文名
        if not f['cn'] and norm(f['tgt']) not in SYS_CN:
            issue(issues, LEVEL_WARN, loc, '缺少中文名称，生成的注释会是空的',
                  '补「字段名称」（中文），便于后期维护')
        # 取数信息完整度（系统字段除外）
        if norm(f['tgt']) == 'DT':
            issue(issues, LEVEL_BLOCK, loc, '工作台会自动在末列生成分区列 dt，重复写入将导致列错位',
                  '按目标表 DDL 核实分区，模型明细仅填写非分区列')
            continue
        if norm(f['tgt']) in ('INS_DT', 'INTGRAID'):
            continue
        if f['getway'] == '暂不处理':
            if f['src_table'] or f['src_col'] or f['calc'] or f['biz'] or norm(f['pk']) in ('Y', '是'):
                issue(issues, LEVEL_BLOCK, loc, '暂不处理与来源、计算逻辑或主键冲突',
                      '确认是否取数，暂不处理的非主键字段只在备注写原因')
            else:
                f['_skip'] = True
            continue
        rule = (f['calc'] + ' ' + f.get('biz', '')).strip()
        if not f['src_col'] and (not rule or re.match(
                r'^(?:对应|\w+的值进行对应|(?:格式\s*[:：]\s*)?YYYY-MM-DD|取|截取|[左右前后第去]|从第|转?[大小]写)', rule, re.I)):
            issue(issues, LEVEL_BLOCK, loc, '缺来源字段，无法取值',
                  '填写「来源表」和「来源字段」，无需取值的字段在「获取方式」写暂不处理')
        # 来源表悬空
        if f['src_table'] and sources:
            known = set()
            for sc in sources:
                for k in (sc['en_name'], sc['alias']):
                    if k:
                        known.add(norm(k))
            if norm(f['src_table']) not in known:
                issue(issues, LEVEL_BLOCK, loc,
                      '来源表「%s」不在『数据来源表』里，关联不上，该列必出 ★' % f['src_table'],
                      '把这张表补进『数据来源表』，或把来源表改成已列出的那个')

    # ---- 序号连续性
    seqs = []
    for f in fields:
        try:
            seqs.append(int(float(f['seq'])))
        except (TypeError, ValueError):
            continue
    if seqs:
        miss = [n for n in range(1, max(seqs) + 1) if n not in seqs]
        if miss:
            issue(issues, LEVEL_WARN, '字段区 序号列',
                  '序号不连续，缺 %s（共 %d 个字段）'
                  % (','.join(str(m) for m in miss[:10]) + ('…' if len(miss) > 10 else ''), len(seqs)),
                  '补齐序号；断号处常见于删了字段但没删干净')

    # ---- 来源表
    if not sources:
        issue(issues, LEVEL_BLOCK, '『数据来源表』区块',
              '一张来源表都没解析到', '确认表头含「来源系统」「英文表名」「表别名」')

    seen_alias = {}
    for sc in sources:
        loc = '第%d行 表别名 %s' % (sc['row'], sc['alias'] or '(空)')
        if not sc['alias']:
            issue(issues, LEVEL_BLOCK, '第%d行 %s' % (sc['row'], sc['en_name'] or '(无名表)'),
                  '缺少「表别名」，无法在关联关系里引用', '补一个字母别名，如 A / B / C')
            continue
        if not re.match(r'^[A-Za-z][A-Za-z0-9_]*$', sc['alias']):
            issue(issues, LEVEL_BLOCK, loc,
                  '表别名不是合法标识符（含空格/中文/符号），生成的 SQL 会语法错',
                  '改成纯字母开头、只含字母数字下划线的别名')
        if norm(sc['alias']) in seen_alias:
            issue(issues, LEVEL_BLOCK,
                  '第%d行 %s（别名 %s）' % (sc['row'], sc['en_name'] or '(无名表)', sc['alias']),
                  '表别名与第%d行重复，两张表抢同一个别名，join 会串行' % seen_alias[norm(sc['alias'])],
                  '改成不同别名；同表用两次时要写 C1/C2 这种区分')
        seen_alias[norm(sc['alias'])] = sc['row']
        if not sc['en_name']:
            issue(issues, LEVEL_MAJOR, '第%d行 别名 %s' % (sc['row'], sc['alias']),
                  '缺「英文表名」，字段的「来源表」无法指向它', '补英文表名')
    # 中台表名：整列缺失已在上方单独报过一次，这里只报"列在但个别行没填"
    if has_phys_col:
        blanks = [sc for sc in sources if not (sc['zh_name'] or '').strip()]
        for sc in blanks:
            issue(issues, LEVEL_BLOCK, '第%d行 %s（别名 %s）' % (sc['row'], sc['en_name'], sc['alias']),
                  '「中台表名」为空，不知道去哪取数（本工具不猜表名）',
                  '填中台物理表名（ods_/dwd_ 开头，如 ods_hr_x_df）；该表若没用就删掉这一行')
        if len(blanks) > 1:
            issue(issues, LEVEL_WARN, '『数据来源表』中台表名列',
                  '另有 %d 张表同样没填中台表名（%s），多半是整列没填'
                  % (len(blanks) - 1, ','.join(x['en_name'] or x['alias'] for x in blanks[1:])),
                  '同第一条改法，整列补一遍')

    # ---- 别名被引用情况（join 空转 / 悬空引用）
    legal = set()      # 只有合法别名才算"已定义"，非法别名本身已单独报错
    for sc in sources:
        if sc['alias'] and re.match(r'^[A-Za-z][A-Za-z0-9_]*$', sc['alias']):
            legal.add(sc['alias'])
    if sources:
        on_blob = ' '.join(f['on'] for f in fields if f['on'])
        for sc in sources:
            if not sc['alias'] or sc['alias'] not in legal:
                continue
            used = re.search(r'\b%s\s*\.' % re.escape(sc['alias']), on_blob)
            has_field = any(norm(f['src_table']) in (norm(sc['en_name']), norm(sc['alias']))
                            for f in fields if f['src_table'])
            if not used and not has_field:
                issue(issues, LEVEL_WARN,
                      '第%d行 别名 %s（%s）' % (sc['row'], sc['alias'], sc['en_name']),
                      '列在『数据来源表』里，但没有任何字段用它，也没出现在关联关系里',
                      '若确实不用，从 FS 删掉可减少干扰（保留不报错，工具不会 join 它）')

    # ---- 关联关系格式
    # 整列没写 = 所有 join 键都要靠猜，比个别行写错严重得多，先单独拦一次
    fld_hdr = read_header(ws, fld_hdr_row) if fld_hdr_row else {}
    has_on_col = '关联关系' in fld_hdr
    if sources and len(sources) > 1 and fields and not has_on_col:
        issue(issues, LEVEL_BLOCK, '『模型逻辑详情』区块 第%s行表头' % (fld_hdr_row or '?'),
              '整块没有「关联关系」列：%d 张来源表之间的 join 键完全没写，'
              '多表关联的 SQL 无法生成' % len(sources),
              '在字段区表头加「关联关系」列，按 A.VKORG=J.VKORG 这种两端带别名和列名的形式填写')
    elif sources and len(sources) > 1 and fields and not any(f['on'] for f in fields):
        issue(issues, LEVEL_BLOCK, '『模型逻辑详情』区块 关联关系列',
              '「关联关系」列整列为空：%d 张来源表（%s）之间的 join 键一个都没写'
              % (len(sources), ','.join(sc['en_name'] or sc['alias'] for sc in sources)),
              '给需要 join 的来源表补 ON 条件，写成 A.VKORG=J.VKORG；单表取数时不用写')

    en2alias = {norm(sc['en_name']): sc['alias'] for sc in sources if sc['en_name']}

    def suggest_on(on):
        """把 KNMT-VKORG=MVKE-VKORG 这类写法换算成 A.VKORG=E.VKORG，让改法能直接抄"""
        out = []
        for ln in on.split('\n'):
            ln = ln.strip()
            if not ln or '=' not in ln:
                continue
            left, _, right = ln.partition('=')
            pair = []
            for side in (left, right):
                side = side.strip()
                m = re.match(r'^([A-Za-z_][A-Za-z0-9_]*)\s*[-.]\s*([A-Za-z_][A-Za-z0-9_]*)$', side)
                if m and norm(m.group(1)) in en2alias:
                    pair.append('%s.%s' % (en2alias[norm(m.group(1))], m.group(2)))
                else:
                    pair.append(None)
            if pair[0] and pair[1]:
                out.append('%s=%s' % (pair[0], pair[1]))
        return out

    bad_on = []
    ref_aliases = set()
    for f in fields:
        on = f['on']
        if not on:
            continue
        found = re.findall(r'([A-Za-z_][A-Za-z0-9_]*)\s*\.', on)
        ref_aliases |= set(found)
        if '=' not in on:
            bad_on.append((f['row'], f['tgt'], on, '缺少等号，无法拆成 ON 条件', None))
        elif not re.search(r'[A-Za-z_][A-Za-z0-9_]*\s*\.\s*[A-Za-z_]\w*\s*=\s*[A-Za-z_][A-Za-z0-9_]*\s*\.', on):
            bad_on.append((f['row'], f['tgt'], on, '不是「别名.列=别名.列」的形式', suggest_on(on)))
    for row, col, on, why, sug in bad_on[:12]:
        hint = ('按『数据来源表』里的别名换算成：%s' % ' AND '.join(sug)) if sug else \
               '写成 A.EZID=E.ID 这种两端都带别名和列名的形式'
        issue(issues, LEVEL_MAJOR, '第%d行 %s 关联关系' % (row, col),
              '「%s」%s，生成 join 时会被跳过，该列多半变成 ★'
              % (re.sub(r'\s*\n\s*', ' / ', on)[:40], why), hint)
    if len(bad_on) > 12:
        issue(issues, LEVEL_MAJOR, '关联关系列',
              '另有 %d 处格式不规范的关联关系未逐条列出' % (len(bad_on) - 12), '同上')
    # 同一种错法写满整列时，逐条列 12 条不如直接说"整列改一遍"
    styles = {}
    for row, col, on, why, sug in bad_on:
        if not sug:
            continue
        key = tuple(sug)
        styles.setdefault(key, []).append(row)
    for key, rows in styles.items():
        if len(rows) >= 3:
            issue(issues, LEVEL_MAJOR, '关联关系列',
                  '%d 行用了同一种写法（%s），整列改一遍即可' % (len(rows), ' / '.join('第%d行' % r for r in rows[:6])),
                  '统一换成：%s' % ' AND '.join(key))

    # 换算不了的条件（右侧是「上方的工厂」这类另一个字段/中文描述）已被 normalize_on 剔出 join，
    # 这一条不报就等于静默少一个 join 键，取出来的行是错的
    for f in fields:
        rest = f.get('_on_rest') or []
        if not rest:
            continue
        issue(issues, LEVEL_BLOCK, '第%d行 %s 关联关系' % (f['row'], f['tgt']),
              '无法安全应用关联条件「%s」' % re.sub(r'\s*\n\s*', ' / ', ' ; '.join(rest))[:60],
              "写成 A.ID=B.ID AND B.LANG='1'。单表过滤请移到对应来源表的备注，如 过滤：ACTIVE='1'")

    if sources:
        unknown = sorted(a for a in ref_aliases if a not in legal)
        if unknown:
            issue(issues, LEVEL_BLOCK, '关联关系列',
                  '引用了不存在的表别名 %s（『数据来源表』里合法别名：%s）'
                  % (','.join(unknown), ','.join(sorted(legal)) or '无'),
                  '把关联关系里的别名改成『数据来源表』里已定义的；或把该表补进来源表')

    return issues


def audit_fs_semantics(fields, exprs, report, joins):
    """阶段二：字段翻译完再查——FS 写得"能跑但会出错"的那类问题"""
    issues = []

    # ★ 未解析：每处都是硬伤，说明 FS 缺信息
    for msg in report['unresolved']:
        issue(issues, LEVEL_BLOCK, msg.split(':')[0] if ':' in msg else '字段',
              '该列无法确定取数方式：%s' % (msg.split(':', 1)[-1].strip()),
              '补全该字段的「来源表 / 来源字段 / 关联关系」')

    # 前缀同族漏写：会静默生成错数据
    for msg in report['prefix_risk']:
        m = re.search(r"CONCAT\('([A-Za-z])',\s*[A-Za-z_][A-Za-z0-9_]*\.([A-Za-z0-9_]+)\)", msg)
        if m:
            fix = '在「业务逻辑」列补前缀规则，照已确认口径写成：字母"%s"+%s' % (m.group(1), m.group(2))
        else:
            fix = '在「业务逻辑」列补前缀规则，写法：字母"C"+CPID'
        issue(issues, LEVEL_MAJOR, msg.split(':')[0] if ':' in msg else '字段',
              msg.split(':', 1)[-1].strip(), fix)

    # 原样嵌入 SQL 片段
    for msg in report['custom']:
        issue(issues, LEVEL_WARN, msg.split(':')[0] if ':' in msg else '字段',
              '计算逻辑里直接写了 SQL 片段，已原样嵌入，正确性无法自动校验',
              '确认口径无误；复杂逻辑建议在 FS 里写成「来源字段 + 计算逻辑」两句')

    # join 空转：定义了 join 却没有字段引用它的列
    used = set()
    for f in fields:
        used.update(a for a, col in f.get('_refs', []))
    for j in joins:
        if j['alias'] not in used:
            issue(issues, LEVEL_WARN, 'join 别名 %s（%s）' % (j['alias'], j['raw']),
                  '这个 join 生成了但没有任何字段取它的列，属于空转 join',
                  '去掉该字段的关联关系，或补一个取它的字段')

    return issues


def print_fs_audit(issues, score, threshold, ws_name, fs_path):
    """把体检结果按「阻断 → 严重 → 警告」分组打印，每条给出位置和改法"""
    order = [LEVEL_BLOCK, LEVEL_MAJOR, LEVEL_WARN]
    grouped = {k: [i for i in issues if i['level'] == k] for k in order}
    total = len(issues)

    print('')
    print('=' * 78)
    print('FS 准入体检：%s' % os.path.basename(fs_path))
    print('  sheet : %s' % ws_name)
    print('  评分  : %d 分（阈值 %d）  缺陷 %d 项 = 阻断 %d / 严重 %d / 警告 %d'
          % (score, threshold, total, len(grouped[LEVEL_BLOCK]),
             len(grouped[LEVEL_MAJOR]), len(grouped[LEVEL_WARN])))
    print('=' * 78)

    if not total:
        print('  未发现缺陷，FS 质量合格。')
        return

    n = 0
    for lv in order:
        items = grouped[lv]
        if not items:
            continue
        print('')
        print('[%s] %d 项' % (lv, len(items)))
        for it in items:
            n += 1
            print('  %2d. %s' % (n, it['where']))
            print('      问题：%s' % it['what'])
            print('      改法：%s' % it['fix'])


def fs_gate(issues, threshold):
    """返回 (是否放行, 评分)。有阻断项或超阈值 → 不放行"""
    score = sum(LEVEL_WEIGHT[i['level']] for i in issues)
    blocked = any(i['level'] == LEVEL_BLOCK for i in issues) or score >= threshold
    return (not blocked), score


def gate_message(issues, score, threshold):
    n_block = len([i for i in issues if i['level'] == LEVEL_BLOCK])
    n_major = len([i for i in issues if i['level'] == LEVEL_MAJOR])
    return ('\n>>> FS 体检未通过：评分 %d（阈值 %d；阻断 %d 项、严重 %d 项）。\n'
            '    已拒绝生成 SQL —— 继续生成只会产出错代码，改 FS 比改代码省事。\n'
            '    请按上面每条「改法」补齐后重跑。\n'
            '    仅想先看代码结构可加 --no-fs-gate，产物会是 .draft.sql 且不可上线。'
            % (score, threshold, n_block, n_major))


# ---------------------------------------------------------------- 别名/join 规划

def field_side(f):
    """字段属于『原单位(main)』还是『借调(part)』语义。

    依据：目标列名 / 中文名 / 来源字段里出现 part 或「借调」。
    同一张维表在两个语义下必须各有自己的 join，否则借调侧会静默取到原单位的值。
    """
    blob = ' '.join([f.get('tgt', ''), f.get('cn', ''), f.get('on', ''), f.get('src_col', '')]).lower()
    return 'part' if ('part' in blob or '借调' in blob) else 'main'


ALIAS_COL_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*$')
TABLE_COL_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*-\s*([A-Za-z_][A-Za-z0-9_]*)$')


def on_conditions(on):
    """『关联关系』单元格 → [(左, 右), ...]，支持换行 / AND / 分号分隔多条件"""
    out = []
    for seg in re.split(r'[\n;]|\s+AND\s+', on or '', flags=re.I):
        seg = seg.strip()
        if not seg or '=' not in seg:
            continue
        l, _, r = seg.partition('=')
        out.append((l.strip(), r.strip()))
    return out


def normalize_on(fields, sources):
    """把 KNMT-VKORG / dim_x-material_no 这类「表名-列」写法换算成「别名.列」

    FS 各版本写法不统一：有的写 A.VKORG，有的写 KNMT-VKORG。后者信息完整（表名+列名），
    按『数据来源表』里的别名换算即可，不必退回让用户改 FS。
    换算不了的条件（如 MARC-WERKS=上方的工厂，右侧引用另一个计算字段）留在 _on_rest，
    由体检逐条报出，绝不静默丢弃。
    """
    tbl2alias = {}
    for sc in sources:
        keys = [sc['en_name'], sc['alias']]
        if sc['zh_name']:
            keys.append(sc['zh_name'].split('.')[-1])
        for k in keys:
            if k:
                tbl2alias.setdefault(norm(k), sc['alias'])

    fixed, leftover, unknown = [], [], []
    for f in fields:
        on = f['on']
        if not on:
            continue
        conds, rest, changed = [], [], False
        filters = []
        for seg in re.split(r'[\n;]|\s+AND\s+', on, flags=re.I):
            seg = seg.strip()
            if not seg:
                continue
            if '=' not in seg:
                rest.append(seg)
                continue
            l, _, r = seg.partition('=')
            sides = []
            for side in (l.strip(), r.strip()):
                m = TABLE_COL_RE.match(side)
                if m:
                    if norm(m.group(1)) in tbl2alias:
                        sides.append('%s.%s' % (tbl2alias[norm(m.group(1))], m.group(2)))
                        changed = True
                    else:
                        unknown.append((f['row'], f['tgt'], m.group(1)))
                        f.setdefault('_on_unknown', []).append(m.group(1))
                        sides.append(side)
                else:
                    sides.append(side)
            if ALIAS_COL_RE.match(sides[0]) and ALIAS_COL_RE.match(sides[1]):
                conds.append('%s=%s' % (sides[0], sides[1]))
            else:
                m = _SOURCE_EQUALITY.fullmatch('='.join(sides))
                if m and ALIAS_COL_RE.fullmatch(sides[0]) and norm(m[2]) != 'DT':
                    filters.append((seg, m))
                else:
                    rest.append(seg)
        if filters:
            # 只下推到同一格关联键所指向的右表，不能把常量当成键或套到其他实例。
            right = {c.split('=')[1].split('.')[0] for c in conds}
            if len(right) == 1 and all(m[1] in right for _, m in filters):
                f['_right_filters'] = tuple(sorted({_string_predicate(m) for _, m in filters}))
                changed = True
            else:
                rest.extend(seg for seg, _ in filters)
        if not changed:
            if rest:
                f['_on_rest'] = rest
            continue
        f['on'] = ' AND '.join(conds)
        if rest:
            f['_on_rest'] = rest
            leftover.append((f['row'], f['tgt'], rest))
        detail = f['on'] or '（无可换算条件）'
        if f.get('_right_filters'):
            detail += '，右表预过滤 ' + ' AND '.join(f['_right_filters'])
        fixed.append('第%d行 %s: 「%s」→「%s」' % (
            f['row'], f['tgt'], re.sub(r'\s*\n\s*', ' / ', on)[:60], detail))
    return fixed, leftover, unknown


def plan_joins(fields, sources, report):
    """从字段的『关联关系』列推出真实 join 清单，并处理同名表多次使用 → C1/C2"""
    # 来源表名 → 原始别名
    tbl2raw = {}
    for sc in sources:
        for k in (sc['en_name'], sc['zh_name'].split('.')[-1] if sc['zh_name'] else ''):
            if k:
                tbl2raw[norm(k)] = sc['alias']

    def alias_of(side):
        m = re.match(r'^([A-Za-z_][A-Za-z0-9_]*)\.', side or '')
        return m.group(1) if m else None

    # 主表 = 从不出现在 ON 右侧的别名
    right_aliases = set()
    left_count = {}
    for f in fields:
        for l, r in on_conditions(f['on']):
            ra, la = alias_of(r), alias_of(l)
            if ra:
                right_aliases.add(ra)
            if la:
                left_count[la] = left_count.get(la, 0) + 1
    main_alias = None
    for a, _ in sorted(left_count.items(), key=lambda x: -x[1]):
        if a not in right_aliases:
            main_alias = a
            break
    if main_alias is None:
        main_alias = sources[0]['alias'] if sources else 'A'

    # 收集 (raw_alias, (on_norm, filters), side) 去重、保持字段出现顺序
    #   side：原单位(main) / 借调(part)。同一张表在两个语义下各要一个 join，
    #   否则「借调职类名称」会复用「职类名称」的 join，静默取错值。
    #   一个单元格里的多个条件按「右侧是哪张表」分组，同表的合并成一条 ON ... AND ...
    seen = {}
    order = []
    for f in fields:
        conds = on_conditions(f['on'])
        if not conds:
            continue
        side = field_side(f)
        per = {}
        for l, r in conds:
            ra = alias_of(r)
            if not ra or ra == main_alias:
                continue
            per.setdefault(ra, []).append('%s=%s' % (l, r))
        for ra, cs in per.items():
            # 条件值保留原始大小写和空格。同一组键按不同语言取数需要各自的关联实例。
            key = (ra, (norm(' '.join(cs)), f.get('_right_filters', ())), side)
            f.setdefault('_join_keys', {})[ra] = key
            if key not in seen:
                seen[key] = cs
                order.append(key)

    # raw alias 用了几次 → 决定是否编号
    cnt = {}
    for a, _, _ in order:
        cnt[a] = cnt.get(a, 0) + 1

    inst = {}
    used = {}
    joins = []
    for a, onn, side in order:
        used[a] = used.get(a, 0) + 1
        real = '%s%d' % (a, used[a]) if cnt[a] > 1 else a
        inst[(a, onn, side)] = real
        joins.append({'raw': a, 'alias': real, 'on': onn[0], 'filters': onn[1], 'key': (a, onn, side),
                      'side': side, 'conds': list(seen[(a, onn, side)]),
                      'on_text': ' AND '.join(seen[(a, onn, side)])})

    # ON 修正：组织类表 dept_no 需带 D 前缀
    for j in joins:
        table = None
        for sc in sources:
            if sc['alias'] == j['raw']:
                table = norm(sc['en_name'])
        if not (table and any(norm(t) == table for t in PREFIX_TABLES)):
            continue
        new = []
        for c in j['conds']:
            l, _, r = c.partition('=')
            if 'dept_no' in r.lower() and 'CONCAT' not in l.upper():
                new.append("CONCAT('D', %s) = %s" % (l.strip(), r.strip()))
                j['fixed'] = '组织表 join 补 CONCAT(\'D\', …) 前缀'
                report['fixed'].append("%s: ON 改为 %s" % (j['alias'], ' AND '.join(new)))
            else:
                new.append(c)
        j['conds'] = new
        j['on_text'] = ' AND '.join(new)

    # 别名改写：同一张表被多次 join 时（D→D1..D7、B→B1/B2、G→G1/G2），
    # ON 里出现的**所有** raw 别名都必须换成该 side 对应的编号实例，否则别名悬空
    by_raw = {}
    for j in joins:
        by_raw.setdefault(j['raw'], []).append(j)
    for j in joins:
        txt = j['on_text']
        for raw, cands in by_raw.items():
            if len(cands) == 1 and cands[0]['alias'] == raw:
                continue
            pick = j if raw == j['raw'] else next((c for c in cands if c['side'] == j['side']), cands[0])
            txt = re.sub(r'\b%s\.' % re.escape(raw), pick['alias'] + '.', txt)
        j['on_text'] = txt

    return main_alias, tbl2raw, inst, joins


def physical_name(sc, args=None, report=None):
    """中台表名 → ods.xxx / dwd.xxx

    FS 规定「中台表名」为必填项，缺失一律报错（见主流程 assert_physical_names）。
    这里只做拼接，不做任何推断。
    """
    if sc is None:
        return '★NOTABLE'
    zh = sc['zh_name']
    if zh and '.' in zh:
        return zh
    if zh:
        sysname = norm(sc['sys'])
        prefix = 'dwd' if sysname == 'DIM' else 'ods'
        return '%s.%s' % (prefix, zh)
    return '★NOTABLE'


# ---------------------------------------------------------------- main

def pick_fs(cli_fs):
    """没传参数时自动找 FS：DEFAULT_FS → SEARCH_DIRS 里唯一的 xlsx → 多个则让用户选"""
    if cli_fs:
        return cli_fs
    if DEFAULT_FS and os.path.exists(DEFAULT_FS):
        return DEFAULT_FS
    cands = []
    seen = set()
    for d in SEARCH_DIRS + [os.path.dirname(os.path.abspath(__file__)), os.getcwd()]:
        if not d or not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            if not f.lower().endswith(('.xlsx', '.xlsm')):
                continue
            if f.startswith('~$') or 'FS模板' in f:
                continue
            p = os.path.join(d, f)
            if p in seen:
                continue
            seen.add(p)
            cands.append((os.path.getmtime(p), p))

    if not cands:
        print('没有找到 FS 文件。三种用法任选一种：')
        print('  1) 命令行传路径： python gen_sql_from_fs.py "D:\\路径\\DWD模型-XXX.xlsx"')
        print('  2) PyCharm：Run → Edit Configurations → Parameters 里填 FS 路径')
        print('  3) 直接改本文件顶部的 DEFAULT_FS，然后点运行')
        print('需要解析的目录：%s' % SEARCH_DIRS)
        sys.exit(2)

    if len(cands) == 1:
        print('自动选中 FS：%s' % cands[0][1])
        return cands[0][1]

    cands.sort(reverse=True)   # 最近修改的排前面
    # 给每个候选探一下 sheet 名，DWD/DWS 模型排前面、并标注
    compat, other = [], []
    for mt, p in cands:
        try:
            names = openpyxl.load_workbook(p, read_only=True).sheetnames
        except Exception:
            names = []
        ok = any(re.match(r'^(dwd|dws)[-_]', n, re.I) for n in names)
        (compat if ok else other).append((mt, p, names))
    ordered = compat + other

    print('找到 %d 个 xlsx，请选择：' % len(ordered))
    for i, (_, p, names) in enumerate(ordered, 1):
        tag = '  ' if any(re.match(r'^(dwd|dws)[-_]', n, re.I) for n in names) else '  [非 DWD/DWS，可能不支持]'
        print('  %d) %s%s' % (i, p, tag))
    try:
        k = input('输入序号（直接回车 = 1）: ').strip() or '1'
        idx = int(k) - 1
        if 0 <= idx < len(ordered):
            return ordered[idx][1]
    except (ValueError, EOFError):
        pass
    print('用第一个：%s' % ordered[0][1])
    return ordered[0][1]


# ---------------------------------------------------------------- 膨胀检查 SQL

def _yesterday():
    return (datetime.date.today() - datetime.timedelta(days=1)).strftime('%Y-%m-%d')


class CheckCfg(object):
    """检查 SQL 的生成参数"""

    def __init__(self, dt=None, quick=False, catalog='hive_catalog_hms', layer=None):
        self.dt = dt or _yesterday()
        self.quick = quick
        self.catalog = catalog
        self.layer = layer

    @property
    def dt_lit(self):
        return "'%s'" % self.dt


def _full_name(sc, cfg, fs):
    """中台表名 → hive_catalog_hms.<schema>.<table>

    与 gen 侧 physical_name 同口径：带库前缀的原样用；否则按来源系统推 ods/dwd。
    缺中台表名时返回 None（调用方据此跳过该段，FS 体检已按阻断报过）。
    """
    name = physical_name(sc)
    if not name or name.startswith('★'):
        return None
    if '.' in name:
        return '%s.%s' % (cfg.catalog, name)
    prefix = cfg.layer or ('dwd' if norm(sc.get('sys')) == 'DIM' else 'ods')
    return '%s.%s.%s' % (cfg.catalog, prefix, name)


def _right_keys(join):
    """从 ON 文本里取右侧（右表）用到的列，按出现顺序去重"""
    seen, out = set(), []
    for l, r in on_conditions(join['on_text']):
        for side in (r, l):
            m = re.search(r'\b%s\.([A-Za-z_][A-Za-z0-9_]*)\b' % re.escape(join['alias']), side)
            if m:
                k = norm(m.group(1))
                if k not in seen:
                    seen.add(k)
                    out.append(m.group(1))
                break
    return out


def _left_keys(join):
    """ON 左侧用到的「别名.列」，用于 §0 主表键空值统计（只统计主表别名）"""
    seen, out = set(), []
    for l, r in on_conditions(join['on_text']):
        for side in (l, r):
            m = re.match(r'^([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)$', side.strip())
            if m and m.group(1) != join['alias']:
                key = (m.group(1), m.group(2))
                if key not in seen:
                    seen.add(key)
                    out.append(key)
                break
    return out


def _needs_dt(full_name):
    """只有 _di 天增表不带 dt；_df / dim_ 等其他表都按 dt 分区取"""
    tbl = full_name.rsplit('.', 1)[-1].lower()
    return not tbl.endswith('_di')


def source_where(source, full_name, dt, alias='', filters=()):
    """Hive 与膨胀检查共用同一组筛选条件。派生表和基线 CTE 不带外层别名。"""
    parts = ['dt = %s' % dt] if _needs_dt(full_name) else []
    if source.get('predicate'):
        parts.append(source['predicate'])
    parts.extend(filters)
    prefix = alias + '.' if alias else ''
    return ' WHERE ' + ' AND '.join(prefix + p for p in parts) if parts else ''


def build_check_sql(fs, cfg):
    """生成 StarRocks 膨胀检查 SQL；返回 (sql_text, notes)

    三类问题都在这里前置暴露，避免"SQL 跑出 30 万行才发现是维表一对多"：
        §0 主表基线与主表 join 键空值率（空键 join 不到任何行，字段会静默为 NULL）
        §1 逐 join 的 fanout（joined_rows / base_rows）与 match_rate（matched_rows / joined_rows）
        §2 右表 join 键重复度（HAVING COUNT(*) > 1），定位到底是哪张表放大了行数
    """
    notes = []
    sources, fields = fs['sources'], fs['fields']
    joins, main_alias = fs['joins'], fs['main_alias']
    ovw = fs['ovw']

    by_alias = {sc['alias']: sc for sc in sources}
    main_src = by_alias.get(main_alias)
    main_name = _full_name(main_src, cfg, fs) if main_src else None
    if not main_name:
        return None, ['主表（别名 %s）没有可用的中台表名，无法生成检查 SQL' % main_alias]

    head = [
        '--********************************************************************--',
        '--author: %s' % DEFAULT_AUTHOR,
        '--create time: %s' % datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        '--********************************************************************--',
        '-- FS 取数前检查：%s' % os.path.basename(fs['path']),
        '-- 目标表: %s  %s' % (ovw.get('table', ''), ovw.get('cn', '')),
        '-- 分区  : dt = %s' % cfg.dt,
        '-- 引擎  : StarRocks（库名统一带 %s. 前缀）' % cfg.catalog,
        '-- 用法  : %s' % ('逐段执行；§2 有重复键说明该维表会让 join 放大行数'
                           if cfg.quick else
                           '逐段执行；§1 的 fanout > 1 或 match_rate 明显偏低都要先查清再写代码'),
        '--********************************************************************--',
        '',
    ]

    # ---- §0 主表基线 + 主表 join 键空值率
    key_cols = []
    seen_key = set()
    for j in joins:
        for a, c in _left_keys(j):
            if (a, c) not in seen_key:
                seen_key.add((a, c))
                key_cols.append((a, c))

    sec0 = ['-- ============================================================',
            '-- §0 主表基线：行数 + 每个 join 键的空值率（空键 = join 不到，字段会静默为 NULL）',
            '-- ============================================================',
            'SELECT COUNT(*) AS base_rows']
    if key_cols:
        for a, c in key_cols:
            sec0.append("       , SUM(IF(%s.%s IS NULL OR TRIM(CAST(%s.%s AS STRING)) = '', 1, 0)) AS %s_%s_null_rows"
                        % (a, c, a, c, a, c))
    sec0.append('FROM %s %s' % (main_name, main_alias))
    main_where = source_where(main_src, main_name, cfg.dt_lit, main_alias).strip()
    if main_where:
        sec0.append(main_where)
    sec0.append(';')
    sec0.append('')

    if not joins:
        notes.append('FS 只有一张来源表（无 join），检查 SQL 只含 §0 基线')
        return '\n'.join(head + sec0), notes

    usable = []
    for j in joins:
        sc = by_alias.get(j['raw'])
        name = _full_name(sc, cfg, fs) if sc else None
        if not name:
            notes.append('join %s（%s）缺中台表名，已跳过其 §1/§2 检查' % (j['alias'], j['raw']))
            continue
        rk = _right_keys(j)
        if not rk:
            notes.append('join %s 的 ON 里取不到右表列（%s），已跳过 §1/§2'
                         % (j['alias'], j['on_text']))
            continue
        usable.append((j, name, rk, source_where(sc, name, cfg.dt_lit, filters=j['filters'])))

    # ---- §1 fanout / match_rate（默认档）
    if not cfg.quick and usable:
        body = []
        for j, name, rk, right_where in usable:
            cols = ', '.join(rk)
            match_cond = ' AND '.join('%s.%s IS NOT NULL' % (j['alias'], c) for c in rk)
            body.append(
                "SELECT '%s' AS join_alias, '%s' AS on_text,\n"
                "       base.n AS base_rows, COUNT(*) AS joined_rows,\n"
                "       ROUND(COUNT(*) * 1.0 / NULLIF(base.n, 0), 3) AS fanout,\n"
                "       SUM(IF(%s, 1, 0)) AS matched_rows,\n"
                "       ROUND(SUM(IF(%s, 1, 0)) * 1.0 / NULLIF(COUNT(*), 0), 3) AS match_rate\n"
                "FROM %s %s\n"
                "CROSS JOIN base\n"
                "LEFT JOIN (SELECT %s FROM %s%s) %s\n"
                "       ON %s\n"
                "%s\n"
                "GROUP BY base.n"
                % (j['alias'], j['on_text'].replace("'", "''"), match_cond, match_cond,
                   main_name, main_alias, cols, name, right_where,
                   j['alias'], j['on_text'],
                   main_where or 'WHERE 1 = 1'))
        sec1 = ['-- ============================================================',
                '-- §1 逐 join 膨胀与命中率',
                '--    fanout     = joined_rows / base_rows   >1 说明这个 join 放大了行数',
                '--    match_rate = matched_rows / joined_rows  偏低说明关联条件或取值格式对不上',
                '-- ============================================================',
                'WITH base AS (',
                '    SELECT COUNT(*) AS n FROM %s%s' % (main_name, source_where(main_src, main_name, cfg.dt_lit)),
                ')']
        sec1.append('\nUNION ALL\n'.join(body))
        sec1.append(';')
        sec1.append('')
    else:
        sec1 = []

    # ---- §2 右表键重复度
    seen_dup = {}
    for j, name, rk, right_where in usable:
        k = (name, tuple(norm(c) for c in rk), right_where)
        if k not in seen_dup:
            seen_dup[k] = (j, name, rk, right_where)
    sec2 = []
    if seen_dup:
        sec2 = ['-- ============================================================',
                '-- §2 右表 join 键重复度：只列重复的键（空结果 = 该键唯一，join 不会放大）',
                '-- ============================================================']
        blocks = []
        for j, name, rk, right_where in seen_dup.values():
            cols = ', '.join(rk)
            blocks.append(
                "SELECT '%s' AS join_alias, '%s' AS key_cols,\n"
                "       COUNT(*) AS dup_key_cnt, SUM(t.cnt) AS dup_rows\n"
                "FROM (\n"
                "    SELECT %s, COUNT(*) AS cnt\n"
                "    FROM %s\n"
                "%s"
                "    GROUP BY %s\n"
                "    HAVING COUNT(*) > 1\n"
                ") t"
                % (j['alias'], cols, cols, name,
                   ('   %s\n' % right_where) if right_where else '',
                   cols))
        sec2.append('\nUNION ALL\n'.join(blocks))
        sec2.append(';')
        sec2.append('')

    tail_notes = [
        '',
        '-- ----------------------------------------------------------------',
        '-- 判读标准',
        '--   fanout ≈ 1    正常（1:1 或 N:1）',
        '--   fanout > 1    该维表键不唯一，join 后行数放大——回 §2 看重复键数，或在子查询里先聚合',
        '--   match_rate < 0.8  关联条件或取值格式不一致（如字段少一个前导字符、编码被转成数字）',
        '--   §0 空值 > 0  该键为空的行永远 join 不到，对应字段会是 NULL',
        '-- ----------------------------------------------------------------',
    ]
    sql = '\n'.join(head + sec0 + sec1 + sec2 + tail_notes)
    return sql, notes


# ---------------------------------------------------------------- 统一入口

def load_fs(path, threshold=None, dt=None, quick=False, catalog='hive_catalog_hms', layer=None):
    """读 FS 并完成解析 + 关联关系换算 + 结构体检；返回一个 dict 供两个 CLI 复用"""
    threshold = DEFAULT_GATE_THRESHOLD if threshold is None else threshold
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = find_sheet(wb)
    sr, ovr, fr = locate_blocks(ws)
    if not (sr and fr):
        miss = []
        if not sr:
            miss.append('『数据来源表』表头（需要某一行含「来源系统」）')
        if not fr:
            miss.append('『模型标准』表头（需要某一行同时含「序号」和「字段名称」）')
        dump = []
        for r in range(1, min(ws.max_row, 25) + 1):
            vals = []
            for c in range(1, min(ws.max_column, 8) + 1):
                v = s(ws.cell(row=r, column=c).value)
                if v:
                    vals.append('%s=%s' % (chr(64 + c), v[:16]))
            if vals:
                dump.append('    r%-3d %s' % (r, ' | '.join(vals)))
        raise FsParseError(
            '解析失败：缺少 %s\n'
            '  文件   : %s\n'
            '  选中sheet: %s （该文件共 %d 个 sheet：%s）\n'
            '  该 sheet 前 25 行实际内容：\n%s\n'
            '排查：\n'
            '  ① 上面「文件」是不是你想跑的那一个？\n'
            '  ② 选中的工作表是否包含完整的模型明细？\n'
            '  ③ 表头文字有没有被改动/加空格（必须是「来源系统」「序号」「字段名称」）'
            % ('  和 '.join(miss), path, ws.title, len(wb.sheetnames),
               wb.sheetnames, '\n'.join(dump)))

    sources = parse_sources(ws, sr)
    ovw = parse_overview(ws, ovr) if ovr else {}
    fields = parse_fields(ws, fr)

    report = {'fixed': [], 'guess': [], 'unresolved': [], 'skipped': [], 'custom': [],
              'prefix_risk': []}

    # FS 常见写法是「表名-列」（KNMT-VKORG=MVKE-VKORG）而不是 A.VKORG=E.VKORG。
    # 信息是全的，按『数据来源表』把表名换成别名即可，不必退回让用户改 FS。
    on_fixed, on_left, on_unknown = normalize_on(fields, sources)
    report['fixed'] += on_fixed
    for row, tgt, tbl in on_unknown:
        report['unresolved'].append(
            '第%d行 %s: 关联关系里的「%s」不在『数据来源表』中，无法换算成别名' % (row, tgt, tbl))

    issues = audit_fs_structure(ws, ws.title, sources, fields, ovw, threshold, sr, fr, layer)
    report['skipped'] = [f["cn"] or f["tgt"] for f in fields if f.get("_skip")]
    main_alias, tbl2raw, inst, joins = None, {}, {}, []
    # 结构层挂了也照常算 join 规划：检查 SQL 只依赖关联关系，不依赖字段能否翻译，
    # 早一点把「哪张维表会放大行数」暴露出来更有用
    if sources and fields:
        try:
            main_alias, tbl2raw, inst, joins = plan_joins(fields, sources, report)
        except Exception as e:
            report['unresolved'].append('join 规划失败：%s' % e)

    audit_filters(sources, ovw, fields, main_alias, joins, issues)
    passed, score = fs_gate(issues, threshold)
    return {
        'path': path,
        'ws': ws,
        'ws_name': ws.title,
        'sources': sources,
        'ovw': ovw,
        'fields': fields,
        'report': report,
        'issues': issues,
        'passed': passed,
        'score': score,
        'threshold': threshold,
        'main_alias': main_alias,
        'tbl2raw': tbl2raw,
        'inst': inst,
        'joins': joins,
        'cfg': CheckCfg(dt=dt, quick=quick, catalog=catalog, layer=layer),
    }


class FsParseError(ValueError):
    pass


# ---------------------------------------------------------------- 批量：问题回写 sheet / 产出命名

def fs_stem(path):
    """FS 文件名（去扩展名）——产物命名用它，如 DWD模型-HR-员工借调信息-检验sql.sql"""
    return os.path.splitext(os.path.basename(path))[0]


def list_fs_files(directory):
    """目录下所有 .xlsx/.xlsm，跳过 Excel 临时文件（~$ 开头）与模板"""
    if not os.path.isdir(directory):
        return []
    out = []
    for f in sorted(os.listdir(directory)):
        if not f.lower().endswith(('.xlsx', '.xlsm')):
            continue
        if f.startswith('~$') or 'FS模板' in f:
            continue
        out.append(os.path.join(directory, f))
    return out


def _issue_rows(fs):
    """把体检缺陷 + 翻译阶段的遗留项汇总成一张表：[(级别, 位置, 问题, 改法)]"""
    rows = []
    for it in fs['issues']:
        rows.append((it['level'], it['where'], it['what'], it['fix']))

    rep = fs['report']
    for txt in rep.get('unresolved', []):
        rows.append(('未解析', '字段/关联关系', txt, '按提示补 FS：字段补来源表+来源列，或关联关系补成 表名-列'))
    for txt in rep.get('prefix_risk', []):
        rows.append(('需确认', '字段', txt, '确认是否需要 CONCAT 前缀；若需要，check_prefix_siblings 会自动提示具体写法'))
    for txt in rep.get('guess', []):
        rows.append(('需确认', '物理表名', txt, '在『数据来源表』的「中台表名」列写准确表名，别让工具推断'))
    for txt in rep.get('custom', []):
        rows.append(('需确认', '计算公式', txt, '该格是人工写的表达式，未经校验，上线前逐句核对'))
    return rows


def write_issue_sheet(fs_path, fs):
    """把体检结果写回 FS 文件里名为「存在问题」的 sheet（已存在则整表覆盖）。

    返回 (是否写出, 说明)。写不进去（文件被 Excel 打开占用）时返回 False，不抛异常，
    免得一张表写失败把整个批量的其它文件也带挂。
    """
    rows = _issue_rows(fs)
    try:
        wb = openpyxl.load_workbook(fs_path)
    except PermissionError:
        return False, '文件被占用（Excel 里开着？），无法写入「%s」sheet' % ISSUE_SHEET
    except Exception as e:
        return False, '打开失败：%s' % e

    if ISSUE_SHEET in wb.sheetnames:
        del wb[ISSUE_SHEET]
    ws = wb.create_sheet(ISSUE_SHEET)

    ws.append(['序号', '级别', '位置', '问题', '改法'])
    for i, (lv, where, what, fix) in enumerate(rows, 1):
        ws.append([i, lv, where, what, fix])

    if not rows:
        ws.append(['', '通过', '', '未发现缺陷，FS 质量合格。', ''])

    colors = {LEVEL_BLOCK: 'FFC7CE', LEVEL_MAJOR: 'FFEB9C', LEVEL_WARN: 'DDEBF7',
              '未解析': 'F8CBAD', '需确认': 'E2EFDA', '通过': 'C6EFCE'}
    head_fill = openpyxl.styles.PatternFill('solid', fgColor='D9D9D9')
    for c in range(1, 6):
        cell = ws.cell(row=1, column=c)
        cell.fill = head_fill
        cell.font = openpyxl.styles.Font(bold=True)
        cell.alignment = openpyxl.styles.Alignment(horizontal='center', vertical='center')

    for r in range(2, ws.max_row + 1):
        lv = s(ws.cell(row=r, column=2).value)
        fill = colors.get(lv)
        if fill:
            ws.cell(row=r, column=2).fill = openpyxl.styles.PatternFill('solid', fgColor=fill)
        for c in (3, 4, 5):
            ws.cell(row=r, column=c).alignment = openpyxl.styles.Alignment(
                vertical='top', wrap_text=True)

    for col, width in (('A', 6), ('B', 9), ('C', 30), ('D', 62), ('E', 52)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = 'A2'

    # 体检结论放在最上方之外再给一行汇总，避免用户只看明细不知道总分
    summary = '评分 %d 分（阈值 %d）｜阻断 %d / 严重 %d / 警告 %d｜%s' % (
        fs['score'], fs['threshold'],
        len([i for i in fs['issues'] if i['level'] == LEVEL_BLOCK]),
        len([i for i in fs['issues'] if i['level'] == LEVEL_MAJOR]),
        len([i for i in fs['issues'] if i['level'] == LEVEL_WARN]),
        '通过' if fs['passed'] else '未通过')
    ws.cell(row=1, column=7).value = summary
    ws.cell(row=1, column=7).font = openpyxl.styles.Font(bold=True)

    try:
        wb.save(fs_path)
    except PermissionError:
        return False, '文件被占用（Excel 里开着？），无法保存「%s」sheet' % ISSUE_SHEET
    except Exception as e:
        return False, '保存失败：%s' % e
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return True, '已写入 sheet「%s」（%d 条）' % (ISSUE_SHEET, len(rows))


def write_parse_error_sheet(fs_path, err_text):
    """FS 解析不进来时也留一条痕迹，免得批量跑完不知道这个文件为什么被跳过"""
    try:
        wb = openpyxl.load_workbook(fs_path)
        if ISSUE_SHEET in wb.sheetnames:
            del wb[ISSUE_SHEET]
        ws = wb.create_sheet(ISSUE_SHEET)
        ws.append(['序号', '级别', '位置', '问题', '改法'])
        ws.append([1, '解析失败', '整个文件', err_text, '按提示补『数据来源表』/『模型标准』区块后重跑'])
        ws.append(['', '', '', '（上面是解析器的原始报错，含该 sheet 前 25 行实际内容）', ''])
        for c in range(1, 6):
            ws.column_dimensions[chr(64 + c)].width = (6, 10, 14, 90, 40)[c - 1]
        ws.freeze_panes = 'A2'
        wb.save(fs_path)
        return True, '已写入 sheet「%s」（解析失败）' % ISSUE_SHEET
    except PermissionError:
        return False, '文件被占用（Excel 里开着？），无法写入「%s」sheet' % ISSUE_SHEET
    except Exception as e:
        return False, '写入失败：%s' % e


def ensure_dir(d):
    if d and not os.path.isdir(d):
        os.makedirs(d)
    return d


def check_one(fs_path, args, verbose=True):
    """单个 FS：体检 → 问题写回 FS 的「存在问题」sheet → 通过则产出检查 SQL。

    返回 dict（status: sql / blocked / error），批量模式下由调用方汇总。
    """
    res = {'path': fs_path, 'name': os.path.basename(fs_path),
           'status': 'error', 'msg': '', 'sql_out': '', 'sheet_msg': ''}
    try:
        fs = load_fs(fs_path, args.fs_threshold, args.dt, args.quick,
                     args.catalog, args.layer)
    except FsParseError as e:
        res['msg'] = str(e)
        res['status'] = 'parse_error'
        ok, msg = write_parse_error_sheet(fs_path, str(e))
        res['sheet_msg'] = msg if ok else '!! ' + msg
        if verbose:
            print(str(e))
            print('回写    : %s' % res['sheet_msg'])
        return res

    ok, msg = write_issue_sheet(fs_path, fs)
    res['sheet_msg'] = msg if ok else '!! ' + msg

    if verbose:
        if not args.sql_only:
            print_fs_audit(fs['issues'], fs['score'], args.fs_threshold, fs['ws_name'], fs_path)
            print('')
            print('FS      : %s' % fs_path)
            print('目标表  : %s' % fs['ovw'].get('table', ''))
            print('主表    : %s' % fs['main_alias'])
            print('字段    : %d 列' % len(fs['fields']))
            print('JOIN    : %d 个' % len(fs['joins']))
            print('分区    : dt = %s' % fs['cfg'].dt)
            print('检查档  : %s' % ('quick（只查右表键重复）'
                                   if fs['cfg'].quick else '完整（含 fanout/match_rate）'))
        print('回写    : %s' % res['sheet_msg'])

    # 体检不通过 → 仍把问题写进 sheet，但不产出 SQL（用户要的是「通过才输出代码」）
    if not fs['passed']:
        res['status'] = 'blocked'
        res['msg'] = '体检未通过：评分 %d（阈值 %d，阻断 %d 项）' % (
            fs['score'], args.fs_threshold,
            len([i for i in fs['issues'] if i['level'] == LEVEL_BLOCK]))
        return res

    sql, notes = build_check_sql(fs, fs['cfg'])
    if verbose and notes:
        print('')
        print('[检查 SQL 说明]')
        for n in notes:
            print('  - ' + n)

    if not sql:
        res['status'] = 'blocked'
        res['msg'] = '体检通过但缺中台表名，无法生成检查 SQL'
        return res

    out = args.out or os.path.join(ensure_dir(args.outdir),
                                   '%s-检验sql.sql' % fs_stem(fs_path))
    parent = os.path.dirname(os.path.abspath(out))
    ensure_dir(parent)
    with open(out, 'w', encoding='utf-8') as fp:
        fp.write(sql + '\n')
    res['status'] = 'sql'
    res['sql_out'] = out
    if verbose:
        print('输出    : %s' % out)
    return res


def run_batch(args):
    """批量：目录下每个 FS 都体检，问题写回各自的「存在问题」sheet，通过的产出检验 SQL"""
    src = args.fs or args.indir
    if not os.path.isdir(src):
        sys.exit('批量模式需要目录，但不存在：%s' % src)
    files = list_fs_files(src)
    if not files:
        sys.exit('目录里没有 .xlsx：%s' % src)

    ensure_dir(args.outdir)
    args.out = None   # 批量下每个文件各自命名，忽略全局 -o
    print('=' * 78)
    print('批量 FS 体检：%s' % src)
    print('  找到 %d 个 FS；通过者输出到 %s' % (len(files), args.outdir))
    print('=' * 78)

    results = []
    for i, path in enumerate(files, 1):
        print('')
        print('-' * 78)
        print('[%d/%d] %s' % (i, len(files), os.path.basename(path)))
        print('-' * 78)
        try:
            r = check_one(path, args, verbose=not args.sql_only)
        except Exception as e:
            r = {'path': path, 'name': os.path.basename(path), 'status': 'error',
                 'msg': '%s: %s' % (type(e).__name__, e), 'sql_out': '', 'sheet_msg': ''}
            print('  异常：%s' % r['msg'])
        results.append(r)

    print('')
    print('=' * 78)
    print('汇总（%d 个）' % len(results))
    print('=' * 78)
    ok = [r for r in results if r['status'] == 'sql']
    blk = [r for r in results if r['status'] == 'blocked']
    perr = [r for r in results if r['status'] == 'parse_error']
    err = [r for r in results if r['status'] == 'error']
    print('  已产出检验 SQL : %d' % len(ok))
    for r in ok:
        print('     %s  →  %s' % (r['name'], os.path.basename(r['sql_out'])))
    print('  体检未通过     : %d  （问题已写回各自 FS 的「%s」sheet）' % (len(blk), ISSUE_SHEET))
    for r in blk:
        print('     %s  ——  %s' % (r['name'], r['msg']))
    if perr:
        print('  解析失败       : %d  （已把报错写回「%s」sheet）' % (len(perr), ISSUE_SHEET))
        for r in perr:
            print('     %s  ——  %s' % (r['name'], r['msg'].split('\n')[0]))
    if err:
        print('  处理异常       : %d' % len(err))
        for r in err:
            print('     %s  ——  %s' % (r['name'], r['msg'].split('\n')[0]))
    bad = [r for r in results if r['sheet_msg'].startswith('!!')]
    if bad:
        print('')
        print('  以下文件的问题清单没能写回（多为 Excel 里开着该文件）：')
        for r in bad:
            print('     %s  ——  %s' % (r['name'], r['sheet_msg'][3:]))
    print('')
    return 1 if (blk or perr or err) else 0


def main():
    try:
        sys.stdout.reconfigure(errors='replace')
        sys.stderr.reconfigure(errors='replace')
    except Exception:
        pass

    ap = argparse.ArgumentParser(description='FS 准入体检 + 生成 StarRocks 膨胀检查 SQL')
    ap.add_argument('fs', nargs='?', default=None,
                    help='FS 的 xlsx 路径，或一个目录（目录=批量模式）；不填则自动找')
    ap.add_argument('-o', '--out', default=None, help='检查 SQL 输出文件；不填按 FS 名自动命名')
    ap.add_argument('--batch', action='store_true',
                    help='批量模式：处理 %s 下所有 xlsx' % FS_IN_DIR)
    ap.add_argument('--indir', default=FS_IN_DIR, help='批量输入目录（默认 %s）' % FS_IN_DIR)
    ap.add_argument('--outdir', default=SQL_OUT_DIR, help='SQL 输出目录（默认 %s）' % SQL_OUT_DIR)
    ap.add_argument('--dt', default=None, help='检查用的分区，默认昨天（YYYY-MM-DD）')
    ap.add_argument('--quick', action='store_true', help='只查右表键重复度，不跑 LEFT JOIN 膨胀')
    ap.add_argument('--layer', default=None, help='无库前缀时的 schema：dwd/dws/ads/ods')
    ap.add_argument('--catalog', default='hive_catalog_hms', help='StarRocks catalog 前缀')
    ap.add_argument('--fs-threshold', type=int, default=DEFAULT_GATE_THRESHOLD,
                    help='体检评分阈值（默认 %d）' % DEFAULT_GATE_THRESHOLD)
    ap.add_argument('--sql-only', action='store_true', help='只输出检查 SQL/汇总，不打体检明细')
    ap.add_argument('--no-sheet', action='store_true', help='不把问题写回 FS 的「存在问题」sheet')
    a = ap.parse_args()

    if a.no_sheet:
        global write_issue_sheet
        write_issue_sheet = lambda p, f: (True, '已跳过（--no-sheet）')

    # 无参数（PyCharm 直接点运行）→ 批量处理 FS输入 目录；传文件路径 → 只跑那一个
    if a.batch or (a.fs and os.path.isdir(a.fs)) or (not a.fs and list_fs_files(a.indir)):
        sys.exit(run_batch(a))

    a.fs = pick_fs(a.fs)
    if not os.path.exists(a.fs):
        sys.exit('FS 文件不存在：%s' % a.fs)

    r = check_one(a.fs, a, verbose=True)
    if r['status'] == 'error':
        sys.exit(r['msg'])
    if r['status'] == 'blocked':
        sys.exit('\n>>> ' + r['msg'])


if __name__ == '__main__':
    main()
