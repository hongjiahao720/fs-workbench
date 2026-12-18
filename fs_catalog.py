"""按表名读取本地结构。仅消费显式 DDL、已确认的有序清单和数据架构快照。"""
import csv
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from sqlglot import exp, parse


def mentions(text):
    names = set(re.findall(r'(?<![a-z0-9_])(?:[a-z0-9_]+\.){0,2}(?:ods|dwd|dim|dws|dwt|ads)_[a-z0-9_]+',text.lower().replace('`','')))
    qualified = {n.split('.')[-1] for n in names if '.' in n}
    return names - qualified


def schema(item):
    if isinstance(item,exp.Create) and isinstance(item.this,exp.Schema) and isinstance(item.this.this,exp.Table):
        defs = [c for c in item.this.expressions if isinstance(c,exp.ColumnDef)]
        prop = item.find(exp.PartitionedByProperty)
        parts = prop.this.expressions if prop and isinstance(prop.this,exp.Schema) else []
        cols = [c.name.lower() for c in defs]
        if cols:
            return ('.'.join(p.name.lower() for p in item.this.this.parts),
                    (cols,[p.name.lower() for p in parts], [c.sql(dialect='hive') for c in defs]))


def confirmed(text):
    """仅收录明确声明完整列数、物理序号连续且有分区定义的章节。"""
    title = re.search(r'^# .*?((?:dwd|ods|ads|dws|dim)_\w+)',text,re.I)
    for section in re.split(r'(?m)^## ',text)[1:]:
        name = re.search(r'(?:\w+\.)?(?:dwd|ods|ads|dws|dim)_\w+',section.splitlines()[0],re.I)
        if not name and title and '目标表 DDL' in section[:60]:
            name = title
        if not name or '已确认' not in section:
            continue
        count = re.search(r'(?:共\s*|非分区列\s*\**|^)(\d+)\**\s*(?:个非分区列|(?:列\s*)?\+)',section,re.M)
        part = re.search(r'(?i)PARTITIONED BY\s*\(\s*`?(\w+)|`(\w+)`\s*分区',section)
        block = next((b for b in section.split('\n\n') if re.search(r'(?m)^\|\s*1\s*\|',b)), '')
        rows = re.findall(r'(?m)^\|\s*(\d+)\s*\|\s*[`*]*(\w+)[`*]*\s*\|([^\n]*)',block)
        if count and part and [int(n) for n,_,_ in rows]==list(range(1,int(count[1])+1)):
            cols = [c.lower() for _,c,_ in rows]
            if len(set(cols))==len(cols):
                yield name[1 if name is title else 0].lower(), (cols,[(part[1] or part[2]).lower()],
                      [c+' '+v.split('|')[0].strip() for _,c,v in rows])


def files(root):
    folder = root/'10-表结构'
    paths = [root/'21-元数据'/n for n in ('01-表目录.csv','02-字段清单.csv')]
    paths.extend(folder.glob('*.md'))
    paths.extend(p for p in (folder/'ddl').rglob('*') if p.suffix.lower() in ('.sql','.ddl'))
    return tuple((p,p.stat().st_mtime_ns,p.stat().st_size) for p in paths if p.is_file())


@lru_cache(maxsize=2)
def index(version):
    catalog,fields = defaultdict(list),defaultdict(list)
    known = defaultdict(list)
    for p,_,_ in version:
        if p.suffix=='.csv':
            with p.open(encoding='utf-8-sig',newline='') as f:
                for row in csv.DictReader(f):
                    (catalog if p.name.startswith('01-') else fields)[row['表名'].lower()].append(row)
            continue
        raw = p.read_text(encoding='utf-8-sig')
        if p.suffix.lower()=='.md':
            for name,info in confirmed(raw):
                known[name.split('.')[-1]].append((name,info,p.name,2))
        else:
            try:
                for stmt in parse(raw,read='hive'):
                    result = schema(stmt)
                    if result:
                        name,info = result
                        known[name.split('.')[-1]].append((name,info,p.name,3))
            except Exception:
                known[p.stem.lower()].append((p.stem.lower(),None,p.name+' 解析失败',3))
    for name,entries in catalog.items():
        info = None
        rows = fields[name]
        source = '21-元数据快照'
        try:
            seq = [int(r['序号']) if r['序号'].isdigit() else 0 for r in rows]
            if sorted(seq)==list(range(1,len(rows)+1)):
                rows.sort(key=lambda r:int(r['序号']))
            else:
                source += '（列序待核实）'
            parts = [s.strip().lower() for s in entries[0]['分区字段'].split(',') if s.strip()]
            parts.extend(r['字段英文名'].lower() for r in rows if r['是否分区字段'].upper()=='Y')
            parts = list(dict.fromkeys(parts))
            cols = [r['字段英文名'].lower() for r in rows if r['字段英文名'].lower() not in parts]
            if (len(entries)==1 and cols and len(set(cols))==len(cols) and '' not in cols
                    and len(rows)==int(entries[0]['字段数'])):
                info = (cols,parts,[' '.join([r['字段英文名'],r['类型'],r['字段中文名']]).strip() for r in rows])
        except (KeyError,ValueError,TypeError,AttributeError):
            pass
        known[name].append((name,info,source,1))
    return known


def lookup(root,names,provided=()):
    found,missing = {},{}
    if not names:
        return found,missing
    try:
        catalog = index(files(Path(root)))
    except (OSError,UnicodeError,KeyError,csv.Error) as exc:
        return {},{n:'知识库读取失败 '+str(exc) for n in names}
    groups = defaultdict(set)
    for name in names:
        groups[name.split('.')[-1]].add(name)
    for name in sorted(names):
        if name in provided:
            continue
        base = name.split('.')[-1]
        options = catalog.get(base,[])
        if not options:
            missing[name]='知识库未收录'
            continue
        exact = [o for o in options if o[0]==name or name.endswith('.'+o[0]) and '.' in o[0]]
        if not exact and (len(groups[base])>1 or len({x[0] for x in options if '.' in x[0]})>1):
            missing[name]='同名表涉及多个库，请确认'
            continue
        choices = exact if exact and '.' in name else options
        best = max(x[3] for x in choices)
        top = [x for x in choices if x[3]==best]
        table,info,origin,_ = top[0]
        if not info or any(not x[1] or x[1][:2]!=info[:2] for x in top):
            missing[name]='结构不完整或有冲突 · '+origin
            continue
        cols,parts,detail = info
        if table!=name.removeprefix('hive_catalog_hms.'):
            origin+='（按表名匹配 '+table+'，请核对环境）'
        if any(x[1] and x[1][:2]!=info[:2] for x in options if x[3]<best):
            origin+=' · 与低优先级资料不一致，已优先使用已确认结构'
        found[name]=dict(来源=origin,列=cols,分区=parts,字段详情=detail,可核对列序='列序待核实' not in origin)
    return found,missing
