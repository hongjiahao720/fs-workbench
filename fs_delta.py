"""只读比较两版 FS。明细行序用于提示，SQL 写入顺序以目标 DDL 为准。"""
from collections import Counter, defaultdict
from dataclasses import dataclass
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
                raise ValueError('模型概述存在多个目标表，请拆分后比较')
        for i in range(fields[-1]['row']+1,ws.max_row+1):
            seq = fs.s(ws.cell(i,header['序号']).value)
            if seq=='序号' or seq.isdigit():
                raise ValueError(f'第 {i} 行疑似另一模型或明细被空行截断，请核对')
        for f in fields:
            row = f['row']
            if f['seq']=='序号':
                raise ValueError(f'第 {row} 行重复出现明细表头，请拆分后比较')
            vals = {c:fs.s(ws.cell(row,c).value) for c in header.values()}
            f.update(dtype=fs.get(vals,header,'数据类型','字段类型'),
                     length=fs.get(vals,header,'字段长度','数据长度','长度'),
                     scale=fs.get(vals,header,'小数点','小数位数','小数位'),
                     required=fs.get(vals,header,'非空','是否非空'))
        notes = _sources(sources,overview,fields)
        return Model(path,sha256(raw).hexdigest(),overview['table'],fields,notes)
    finally:
        book.close()


_LABELS = dict(cn='中文名',src_table='来源表',physical='中台表',alias='别名',src_col='来源字段',
               dtype='数据类型',length='长度',scale='小数位',required='非空',pk='主键',
               getway='获取方式',calc='计算逻辑',biz='业务逻辑',on='关联关系',
               filters='过滤条件',note='备注')
_IDENT = re.compile(r'[a-zA-Z_][a-zA-Z_0-9]*')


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


def _signature(f):
    return tuple(f[k].lower() for k in ('cn','physical','alias','src_col'))


def compare(old,new):
    if not old.table or old.table.lower()!=new.table.lower():
        raise ValueError(f'目标表不一致，旧版 {old.table}，新版 {new.table}。请核对模型')
    result = []
    def add(kind,a,b,reason,manual=False):
        key = f'{kind}:{a["row"] if a else "-"}:{b["row"] if b else "-"}'
        result.append(Change(key,kind,a,b,reason,manual))

    before,after = Counter(old.notes),Counter(new.notes)
    if before!=after:
        lines = ['移除 · '+v for v in (before-after).elements()]
        lines.extend('新增 · '+v for v in (after-before).elements())
        add('待核对',None,None,'\n'.join(lines),True)

    counts = [Counter(f['tgt'].lower() for f in rows) for rows in (old.fields,new.fields)]
    ambiguous = {name for c in counts for name,n in c.items() if n>1 or not _IDENT.fullmatch(name)}
    def index(fields,side):
        valid = {}
        for f in fields:
            name = f['tgt'].lower()
            if name in ambiguous:
                add('待核对',f if side=='旧' else None,f if side=='新' else None,
                    f'{side}版第 {f["row"]} 行 · 英文名为空、无效或重复，不能自动匹配',True)
            else:
                valid[name] = f
        return valid

    left,right = index(old.fields,'旧'),index(new.fields,'新')
    # 只有中文名、表和来源字段完全一致且两版均唯一，才识别为改名。
    signs = [Counter(map(_signature,rows)) for rows in (old.fields,new.fields)]
    candidates = {_signature(f):name for name,f in left.items() if name not in right}
    pairs = {}
    for name,f in right.items():
        if name in left:
            pairs[name] = name
        else:
            sig = _signature(f)
            if all(sig) and sig in candidates and all(c[sig]==1 for c in signs):
                pairs[name] = candidates[sig]
    retained = set(pairs.values())
    ranks = {k:i for i,k in enumerate(k for k in left if k in retained)}
    new_order = {v:i for i,v in enumerate(pairs.values())}

    def identities(fields):
        return ({f['cn'] for f in fields if f['cn']},
                {_signature(f)[1:] for f in fields if f['src_col']})

    def unmatched(f,added,others):
        names,sources = others
        doubt = bool(ambiguous or f['cn'] in names or _signature(f)[1:] in sources)
        risk = '新旧字段无法唯一匹配，请排除改名或漏填' if doubt else _risk(f)
        kind = '待核对' if doubt else '新增' if added else '删除'
        reason = risk or ('仅新版存在，核对目标列位' if added else '仅旧版存在，确认目标 DDL 已移除该列')
        add(kind,None if added else f,f if added else None,reason,bool(risk))

    removed = [f for k,f in left.items() if k not in retained]
    removed_ids = identities(removed)
    added_ids = identities([f for k,f in right.items() if k not in pairs])
    for name,b in right.items():
        if name not in pairs:
            unmatched(b,True,removed_ids)
            continue
        prev = pairs[name]
        a = left[prev]
        keys = [key for key in _LABELS if a.get(key)!=b.get(key)]
        changes = [f'{_LABELS[k]} {a.get(k) or "—"} → {b.get(k) or "—"}' for k in keys]
        if name!=prev:
            changes.insert(0,f'英文名 {a["tgt"]} → {b["tgt"]}')
        if ranks[prev]!=new_order[prev]:
            changes.append(f'相对顺序变化，FS 序号 {a["seq"]} → {b["seq"]}。以目标 DDL 为准')
        if not changes:
            continue
        kind = '改名' if name!=prev else '修改' if keys else '调序'
        risk = _risk(a) or _risk(b)
        if risk:
            changes.append(risk)
        manual = bool(risk or set(keys)-{'src_table','physical','alias','src_col'})
        add(kind,a,b,'；'.join(changes),manual)
    for a in removed:
        unmatched(a,False,added_ids)
    return result
