"""只读提取当前 FS 的字段、规则和标记。SQL 写入顺序以目标 DDL 为准。"""
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re

import openpyxl

import fs_check as fs


@dataclass
class Model:
    path: Path
    version: str
    table: str
    fields: list[dict]
    notes: list[str]


@dataclass
class Change:
    key: str
    kind: str
    old: dict | None
    new: dict | None
    reason: str
    manual: bool


def _color(color):
    """只读显式色值，忽略自动色和普通黑白，不推断颜色的业务含义。"""
    if not color or color.type=='auto':
        return ''
    if color.type=='rgb':
        code = color.rgb[-6:].upper()
        if not color.tint and code in ('000000','FFFFFF'):
            return ''
        label = '#'+code
    elif color.type=='indexed':
        if color.indexed in (0,1,8,9,64,65):
            return ''
        label = f'索引 {color.indexed}'
    else:
        if color.theme in (0,1) and not color.tint:
            return ''
        label = f'主题 {color.theme}'
    return label + (f' {color.tint:+.2f}' if color.tint else '')


def _marks(ws,fields,columns):
    """同列的通用配色、交替底纹属于模板。批注、备注和删除线始终保留。"""
    def short(value):
        text = ' '.join(value.split())
        return text[:80]+'…' if len(text)>80 else text

    for f in fields:
        f['marks'] = ['备注 · '+short(f['note'])] if f['note'] else []
    for col in sorted(columns):
        styles = defaultdict(list)
        for i,f in enumerate(fields):
            cell = ws.cell(f['row'],col)
            marks = f['marks']
            if cell.comment:
                marks.append(f'批注 {cell.coordinate} · {short(cell.comment.text)}')
            if not cell.has_style:
                continue
            if cell.font.strike and '删除线' not in marks:
                marks.append('删除线')
            fill = cell.fill
            if getattr(fill,'patternType',None):
                value = _color(fill.fgColor)
                if value:
                    styles['填充 '+value].append(i)
            value = _color(cell.font.color)
            if value:
                styles['字体色 '+value].append(i)
        for label,indices in styles.items():
            if len(fields)>1 and len(indices)*2>len(fields):
                continue
            if len(indices)>=2 and indices==list(range(indices[0]%2,len(fields),2)):
                continue
            for i in indices:
                if label not in fields[i]['marks']:
                    fields[i]['marks'].append(label)


def _sources(sources, overview, fields):
    names = defaultdict(list)
    physical_counts = Counter(src['zh_name'].lower() for src in sources)
    notes = []
    for pos,src in enumerate(sources,1):
        alias, physical = src['alias'], src['zh_name']
        for token in {s.lower() for s in (alias, src['en_name'], physical, physical.split('.')[-1]) if s}:
            names[token].append(src)
        notes.append(f"来源表 {pos} · {alias} · {src['sys']} / {src['en_name']} → {physical} {src['load']} {src['cn']}".strip())
        if src['note']:
            notes.append(f"来源备注 / 过滤 {alias} · {src['note']}")
        notes.extend(f'来源过滤 {alias} · {k} {v}' for k,v in src['filters'])
    notes.extend(f'模型过滤 · {k} {v}' for k,v in overview['filters'])
    for key,title in [('cn','模型中文名'),('scene','应用场景'),('freq','时效'),('note','模型备注')]:
        if overview[key]:
            notes.append(f'{title} · {overview[key]}')
    joins = set()
    for f in fields:
        matches = names[f['src_table'].lower()]
        src = matches[0] if len(matches)==1 else {}
        physical = src.get('zh_name','')
        f.update(physical=physical,alias=src.get('alias',''),
                 self_join=bool(physical and physical_counts[physical.lower()]>1))
        if f['on']:
            joins.add(f"关联关系 · {f['on']}")
    return notes + sorted(joins)


def read_model(path):
    """从同一份字节快照解析和计算版本，避免比较期间外部保存造成混合版本。"""
    path = Path(path).resolve()
    raw = path.read_bytes()
    book = openpyxl.load_workbook(BytesIO(raw), data_only=False)
    try:
        ws = fs.find_sheet(book)
        sr, ov, fr = fs.locate_blocks(ws)
        if not all((sr, ov, fr)):
            raise ValueError('请检查来源表、模型概述和字段明细表头')
        sources = fs.parse_sources(ws,sr)
        overview = fs.parse_overview(ws,ov)
        fields = fs.parse_fields(ws,fr)
        if not sources or not overview or not fields:
            raise ValueError('未读到来源表、目标表名或字段明细，无法安全比对')
        header = fs.read_header(ws,fr)
        overview_header = fs.read_header(ws,ov)
        for i in range(overview['row']+1,fr):
            name = fs.s(ws.cell(i,overview_header['英文表名']).value)
            seq = fs.s(ws.cell(i,overview_header['序号']).value)
            if name and (seq.isdigit() or name.lower()==overview['table'].lower()
                         or re.fullmatch(r'(?:dwd|dws|ads|dim)_[a-z0-9_]+',name,re.I)):
                raise ValueError('模型概述存在多个目标表，请拆分后再核对')
        # 只查已载入的单元格，避免空白尾行或超宽模板膨胀；表头外的批注仍需保留。
        columns = set(header.values())
        for (i,c),cell in ws._cells.items():
            if cell.comment and fields[0]['row']<=i<=fields[-1]['row']:
                columns.add(c)
            if i<=fields[-1]['row'] or c!=header['序号']:
                continue
            seq = fs.s(cell.value)
            if seq=='序号' or seq.isdigit():
                raise ValueError(f'第 {i} 行疑似另一模型或明细被空行截断，请核对')
        for f in fields:
            row = f['row']
            if f['seq']=='序号':
                raise ValueError(f'第 {row} 行重复出现明细表头，请拆分后再核对')
            vals = {c:fs.s(ws.cell(row,c).value) for c in header.values()}
            f.update(dtype=fs.get(vals,header,'数据类型','字段类型'),
                     length=fs.get(vals,header,'字段长度','数据长度','长度'),
                     scale=fs.get(vals,header,'小数点','小数位数','小数位'),
                     required=fs.get(vals,header,'非空','是否非空'))
        _marks(ws,fields,columns)
        notes = _sources(sources,overview,fields)
        return Model(path,sha256(raw).hexdigest(),overview['table'],fields,notes)
    finally:
        book.close()


_IDENT = re.compile(r'[a-zA-Z_][a-zA-Z_0-9]*')


def mark_changes(current,changes):
    """按 FS 行合并标记与 SQL 差异。标记仅作核对依据，不能据此自动增删。"""
    names = Counter(f['tgt'].lower() for f in current.fields)
    pending = {}
    for f in current.fields:
        marks = f.get('marks',[])
        reasons = []
        invalid = not _IDENT.fullmatch(f['tgt']) or names[f['tgt'].lower()]>1
        if invalid:
            reasons.append('英文名为空、无效或重复，请核对命名')
        if '删除线' in marks:
            reasons.append('字段有删除线，请人工确认是否保留')
        if marks or reasons:
            pending[f['row']] = (f,'。'.join(reasons))

    result = []
    seen = set()
    for change in changes:
        row = (change.new or {}).get('row')
        if row not in pending:
            result.append(change)
            continue
        seen.add(row)
        f,reason = pending[row]
        extra = reason if reason and ('删除线' in reason or not change.manual) else ''
        result.append(replace(change,new=f,reason='\n'.join(filter(None,[extra,change.reason])),
                              manual=change.manual or bool(reason)))
    for row,(f,reason) in pending.items():
        if row not in seen:
            reason = reason or '请核对 FS 标记的具体要求，仅凭标记无法确定 SQL 改动'
            result.append(Change(f'mark:{row}','待核对',None,f,reason,True))
    return sorted(result,key=lambda c:not (c.new or {}).get('marks'))


def _risk(f):
    if f['pk'].upper() not in ('','N','否','0','NO'):
        return '涉及主键，请核对粒度和关联'
    if f['tgt'].lower() in ('dt','intgraid','ins_dt'):
        return '系统字段需人工处理'
    if f['calc'] or f['biz'] or f['filters'] or f['note'] or f['getway'] not in ('','直接获取','直接取值','直接','直接取数'):
        return '存在计算、业务规则、过滤或备注'
    if not f['physical'] or not f['alias'] or not _IDENT.fullmatch(f['src_col']):
        return '来源无法唯一定位'
    return ''
