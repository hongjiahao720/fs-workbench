"""R5 只改目标 INSERT 的投影。AST 用于定位和复核，写回只拼接原文字段。"""
from collections import Counter
from dataclasses import dataclass
import re

import sqlglot
from sqlglot import exp

import fs_catalog
import fs_delta
from studio_review import table_name


def _parse(text, dialect):
    # 参数只替换解析副本，长度不变，保证词元偏移仍指向原稿。
    masked = re.sub(r'\$\{([A-Za-z_]\w*)\}(?=\s*\.)', lambda m: m[1].rjust(len(m[0])), text)
    try:
        return sqlglot.parse(masked, read=dialect), sqlglot.tokenize(masked, read=dialect)
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError('请先修正 SQL 或 DDL 解析错误 · '+str(exc)[:200]) from exc


def _matches(actual, expected):
    actual = actual.removeprefix('hive_catalog_hms.')
    expected = expected.lower().replace('`','').removeprefix('hive_catalog_hms.')
    return actual == expected or '.' not in expected and actual.split('.')[-1] == expected


def _schema(schemas, table):
    matches = [v for k,v in schemas if _matches(table,k)]
    if len(matches)>1:
        raise ValueError('存在多份 DDL，无法确定最新结构 · '+table)
    return matches[0] if matches else None


def _branches(node,readonly=False):
    if node is None:
        raise ValueError('未找到目标 SELECT')
    if not readonly and any(node.args.get(k) for k in ('order','sort','cluster','distribute')):
        raise ValueError('排序、分发可能依赖列位或别名，请人工核对')
    if (readonly and isinstance(node,exp.SetOperation) or
            isinstance(node,exp.Union) and node.args.get('distinct') is False and not node.args.get('by_name')):
        yield from _branches(node.left,readonly)
        yield from _branches(node.right,readonly)
    elif isinstance(node,exp.Subquery):
        yield from _branches(node.this,readonly)
    elif isinstance(node,exp.Select):
        if not readonly and (not node.args.get('from_') or any(node.args.get(k) for k in
                ('group','distinct','having','qualify','laterals','into')) or
                any(x.find(exp.Query,exp.AggFunc,exp.Window) for x in node.expressions)):
            raise ValueError('含聚合、去重、窗口、子查询或无来源的投影，请人工核对粒度')
        yield node
    else:
        raise ValueError('只支持明确的 SELECT 或 UNION ALL 目标投影')


@dataclass
class _Branch:
    select: exp.Select
    names: list
    spans: list
    tables: list
    aliases: list


def _direct_tables(tables,ctes):
    for relation in tables:
        table = relation
        exposed = None
        if isinstance(relation,exp.Subquery) and isinstance(relation.this,exp.Select):
            # 工具生成的 JOIN 常先在子查询过滤。只认已经原名透传的列，不扩写子查询。
            inner = relation.this
            if (not inner.args.get('from_') or any(inner.args.get(k) for k in
                    ('joins','laterals','group','having','qualify','distinct'))):
                continue
            table = inner.args['from_'].this
            exposed = {x.alias_or_name.lower() for x in inner.expressions
                       if isinstance(x.unalias(),exp.Column)
                       and x.alias_or_name.lower()==x.unalias().name.lower()}
            if len(exposed)!=len(inner.expressions):
                continue
        if (isinstance(table,exp.Table) and (table.db or table.name.lower() not in ctes)
                and not relation.alias_column_names and not table.alias_column_names):
            yield table_name(table),relation.alias_or_name,exposed


def _branch(select, tokens, ends, ctes, readonly=False):
    """输出名须为列本身或显式别名，用其词元末尾定位，避免错误切分函数内的逗号。"""
    names, spans = [], []
    for expr in select.expressions:
        if readonly:
            names.append(expr.output_name.lower() if isinstance(expr,(exp.Alias,exp.Column)) else '')
            continue
        if not isinstance(expr,(exp.Alias,exp.Column)) or expr.is_star:
            raise ValueError('存在星号或无别名表达式，请明确每一列的输出名')
        label = expr.args.get('alias') or expr.this
        name = label.name.lower()
        end = ends.get(label.meta.get('end'))
        if not name or name in names or end is None or end+1>=len(tokens):
            raise ValueError('输出名重复或无法定位 · '+name)
        if not spans:
            start = next((i+1 for i in range(end,-1,-1) if tokens[i].token_type.name=='SELECT'),None)
            if start is None:
                raise ValueError('无法定位目标 SELECT')
            while start<end and tokens[start].token_type.name in ('HINT','ALL'):
                start += 1
        expected = 'FROM' if len(names)+1==len(select.expressions) else 'COMMA'
        if start>end or tokens[end+1].token_type.name!=expected:
            raise ValueError('存在特殊投影语法，请人工核对 · '+name)
        names.append(name)
        spans.append((tokens[start].start,tokens[end].end+1,tokens[end+1].start))
        start = end+2

    tables = [select.args['from_'].this] if select.args.get('from_') else []
    tables.extend(j.this for j in select.args.get('joins',[]))
    aliases = [t.alias_or_name.lower() for t in tables]
    if not readonly and len(set(aliases))!=len(aliases):
        raise ValueError('来源别名重复，无法唯一定位')
    return _Branch(select,names,spans,list(_direct_tables(tables,ctes)),aliases)


@dataclass
class _Plan:
    sql: str
    statements: list
    branches: list
    schemas: list
    columns: list
    partitions: list
    dynamic: list


def _inspect(sql, ddl, dialect, current, readonly=False):
    if not current.table:
        raise ValueError('请先核对当前 FS 的目标表')
    statements,tokens = _parse(sql,dialect)
    targets = []
    for stmt in statements:
        if isinstance(stmt,exp.Insert):
            target = stmt.this.this if isinstance(stmt.this,exp.Schema) else stmt.this
            if isinstance(target,exp.Table) and _matches(table_name(target),current.table):
                targets.append(stmt)
    if len(targets)!=1:
        raise ValueError('请保留唯一一处写入 FS 目标表的 INSERT · '+current.table)
    stmt = targets[0]
    if not readonly and (isinstance(stmt.this,exp.Schema) or stmt.args.get('by_name')):
        raise ValueError('INSERT 指定写入列，请人工同步列清单与投影')
    schemas = []
    for q in _parse(ddl,dialect)[0]:
        if not isinstance(q,exp.Create) or q.kind!='TABLE' or not isinstance(q.this,exp.Schema):
            continue
        if any(isinstance(x,exp.Identifier) for x in q.this.expressions):
            raise ValueError('DDL 含未指定类型的列，请补全字段定义')
        schema = fs_catalog.schema(q)
        if schema:
            schemas.append(schema)
    target = stmt.this.this if isinstance(stmt.this,exp.Schema) else stmt.this
    schema = _schema(schemas,table_name(target))
    columns,parts = schema[:2] if schema else ([],[])
    partition = target.args.get('partition')
    specified, dynamic = [], []
    if partition:
        for part in partition.expressions:
            if isinstance(part,exp.EQ) and not dynamic:
                specified.append(part.left.name.lower())
            elif isinstance(part,exp.Column):
                specified.append(part.name.lower())
                dynamic.append(part.name.lower())
            else:
                raise ValueError('静态分区须在动态分区之前，请核对 PARTITION')
        if schema and specified!=parts:
            raise ValueError('PARTITION 与目标 DDL 分区列或顺序不一致')
    else:
        dynamic = parts
    if len(set(columns+parts))!=len(columns+parts):
        raise ValueError('目标 DDL 存在重复列或重复分区列')
    ends = {t.end:i for i,t in enumerate(tokens)}
    ctes = {c.alias.lower() for c in stmt.find_all(exp.CTE)}
    branches = [_branch(s,tokens,ends,ctes,readonly) for s in _branches(stmt.expression,readonly)]
    if readonly:
        return _Plan(sql,statements,branches,schemas,columns,parts or specified,dynamic)
    for b in branches:
        if dynamic and b.names[-len(dynamic):]!=dynamic:
            raise ValueError('请先将动态分区列按顺序放在末尾 · '+', '.join(dynamic))
        if (set(specified)-set(dynamic)) & set(b.names):
            raise ValueError('静态分区列出现在投影，请人工核对')
    return _Plan(sql,statements,branches,schemas,columns,parts or specified,dynamic)


def _source(branch, field, schemas):
    # 同表多次关联必须由 FS 别名区分，禁止沿用另一分支的别名。
    matches = [t for t in branch.tables if _matches(t[0],field['physical'])]
    if len(matches)>1 or field.get('self_join') or field['alias'].lower() in branch.aliases:
        matches = [t for t in matches if t[1].lower()==field['alias'].lower()]
    if len(matches)!=1:
        raise ValueError('找不到唯一的直接来源表及别名 · '+field['physical'])
    table,alias,exposed = matches[0]
    column = field['src_col'].lower()
    if exposed is not None and column not in exposed:
        raise ValueError('来源子查询未直接输出 · '+column)
    if not all(re.fullmatch('[A-Za-z_][A-Za-z_0-9]*',s) for s in (column,alias,field['tgt'])):
        raise ValueError('字段或表别名需人工转义')
    schema = _schema(schemas,table)
    if schema and column not in schema[0]+schema[1]:
        raise ValueError('来源 DDL 缺少字段 · '+column)
    return alias,column


def _same(branch,name,src):
    if name not in branch.names:
        return False
    col = branch.select.expressions[branch.names.index(name)].unalias()
    return (isinstance(col,exp.Column) and not col.db and col.name.lower()==src[1] and
            (col.table.lower()==src[0].lower() or not col.table and not branch.select.args.get('joins')))


def _name(field):
    return field['tgt'].lower() if field else ''


def _in_order(plan,b,name):
    common = [n for n in b.names if n in plan.columns]
    before = set(common[:common.index(name)])
    wanted = set(plan.columns[:plan.columns.index(name)]) & set(common)
    return before==wanted


def _check(plan,b,c):
    old,new = _name(c.old),_name(c.new)
    if {old,new} & set(plan.partitions):
        raise ValueError('分区列需人工处理')
    if c.kind=='删除' and old not in b.names:
        return True
    if c.kind=='调序':
        if new not in plan.columns or new not in b.names:
            raise ValueError('调序需要目标 DDL 和已存在的输出列')
        if _in_order(plan,b,new):
            return True
    src = _source(b,c.new,plan.schemas) if c.new else None
    if new and new in b.names and c.kind!='调序':
        if _same(b,new,src) and (old==new or old not in b.names):
            return True
        if new!=old:
            raise ValueError('新输出名已存在，请核对来源 · '+new)
    if old:
        if not _same(b,old,_source(b,c.old,[])):
            raise ValueError('原 SQL 来源与对比时不符，或该列为计算表达式 · '+old)
        i = b.names.index(old)
        start,end,_ = b.spans[i]
        if '--' in plan.sql[start:end] or '/*' in plan.sql[start:end]:
            raise ValueError('字段表达式中有内嵌注释，请人工保留')
    labels = {old,new}-{''}
    for name,expr in zip(b.names,b.select.expressions):
        if name!=old and any(not col.table and col.name.lower() in labels for col in expr.find_all(exp.Column)):
            raise ValueError('其他表达式可能引用此列，请核对依赖')
    return False


def _review(plan,changes):
    reasons = {}
    for c in changes:
        if c.manual or c.kind not in ('新增','修改','删除','改名','调序'):
            reasons[c.key] = c.reason
            continue
        try:
            done = [_check(plan,b,c) for b in plan.branches]
            if all(done):
                reasons[c.key] = '已处理 · 所有分支均已符合该项，仍需核对完整列序'
            elif any(done):
                reasons[c.key] = '仅部分 UNION ALL 分支已处理，请逐支核对'
        except ValueError as exc:
            reasons[c.key] = str(exc)
    return reasons


def review(sql,ddl,dialect,current,changes):
    """返回不可自动勾选的项目及原因。"""
    try:
        plan = _inspect(sql,ddl,dialect,current)
    except ValueError as exc:
        return {c.key:str(exc) for c in changes}
    return _review(plan,changes)


def _projection(branch,name,dialect):
    """只记录原 SQL 能证明的输出名、表达式和直接来源，不伪造 Excel 行或旧模型。"""
    row = {'tgt':name}
    if branch.names.count(name)!=1:
        return row,'输出名重复或分支缺列'
    expr = branch.select.expressions[branch.names.index(name)].unalias()
    if not isinstance(expr,exp.Column) or expr.is_star or expr.db:
        row['calc'] = expr.sql(dialect=dialect)
        return row,'原 SQL 为计算表达式或复杂来源'
    row['src_col'] = expr.name
    sources = branch.tables
    if expr.table:
        sources = [t for t in sources if t[1].lower()==expr.table.lower()]
    elif len(branch.aliases)!=1:
        return row,'多表查询未明确指定来源别名'
    if len(sources)!=1:
        return row,'原 SQL 的来源无法唯一定位'
    table,alias,columns = sources[0]
    row.update(physical=table,alias=alias)
    if columns is not None and expr.name.lower() not in columns:
        return row,'来源子查询未直接输出该列'
    if sum(t[0]==table for t in branch.tables)>1:
        return row,'同一来源表在 SQL 中对应多个别名'
    return row,''


def compare_current(sql,ddl,dialect,current):
    """同一份 FS 被原地更新时，与目标 SQL 的实际投影对照。SQL 独有列绝不推断删除。"""
    readonly = ''
    try:
        plan = _inspect(sql,ddl,dialect,current)
    except ValueError as exc:
        readonly = str(exc)
        plan = _inspect(sql,'',dialect,current,readonly=True)
    result = []
    def add(kind,old,new,reason):
        key = f'当前:{len(result)}:{_name(new or old)}'
        if readonly and kind!='待核对':
            kind,reason = '待核对',reason+'。'+readonly
        result.append(fs_delta.Change(key,kind,old,new,reason,kind=='待核对'))

    if readonly:
        add('待核对',None,None,'仅按可识别的输出名核对 · '+readonly)
    counts = Counter(_name(f) for f in current.fields)
    actual = {}
    for name in dict.fromkeys(n for b in plan.branches for n in b.names if n and n!='*'):
        evidence = [_projection(b,name,dialect) for b in plan.branches]
        row,issue = evidence[0]
        if any(e!=evidence[0] for e in evidence[1:]):
            row,issue = {'tgt':name},'各写入分支的来源、表达式或列名不一致'
        actual[name] = row,issue

    extras = {}
    for name,(row,issue) in actual.items():
        if name in counts or name in plan.dynamic or name in ('ins_dt','intgraid','dt'):
            continue
        extras[name] = row,issue
        add('待核对',row,None,'仅 SQL 输出此列，请确认是否应保留，工具不会删除'+('。'+issue if issue else ''))

    for field in current.fields:
        name = _name(field)
        row,issue = actual.get(name,(None,''))
        if not fs_delta._IDENT.fullmatch(name) or counts[name]>1:
            add('待核对',row,field,'当前 FS 英文名为空、无效或重复，请先核对')
            continue
        if issue:
            add('待核对',row,field,issue)
            continue
        moved = row and name in plan.columns and any(not _in_order(plan,b,name) for b in plan.branches)
        details = {'pk':'','calc':'','biz':'','filters':[],'note':'','getway':'',**field}
        # 仅在不改 SQL、来源与列位一致时跳过主键变更警告，仍核对计算和业务规则。
        if (row and not moved and _matches(row['physical'],field['physical'])
                and row['src_col'].lower()==field['src_col'].lower()):
            details['pk'] = ''
        risk = fs_delta._risk(details)
        if field.get('on'):
            risk = '当前 FS 存在关联条件，请核对原 SQL 的关联关系'
        if field.get('self_join') or any(sum(_matches(t[0],field['physical']) for t in b.tables)>1
                                         for b in plan.branches):
            risk = '来源表存在多个别名，请核对关联角色'
        if not risk:
            try:
                for b in plan.branches:
                    _source(b,field,plan.schemas)
            except ValueError as exc:
                risk = str(exc)
        if not row:
            possible = [n for n,(r,w) in extras.items() if w or
                        (_matches(r.get('physical',''),field['physical']) and
                         r.get('src_col','').lower()==field['src_col'].lower())]
            if possible:
                risk = '请排除改名或未确认来源 · '+', '.join(possible)
            add('待核对' if risk else '新增',None,field,risk or '当前 FS 有此列，原 SQL 未输出。按目标 DDL 确定列位')
            continue
        if not _matches(row['physical'],field['physical']):
            risk = '原 SQL 与当前 FS 的来源表不一致，请核对关联关系'
        if row['src_col'].lower()!=field['src_col'].lower():
            add('待核对' if risk else '修改',row,field,
                risk or f"来源字段 {row['src_col']} → {field['src_col']}")
            continue
        if field.get('marks') and _matches(row['physical'],field['physical']):
            note = '来源一致，请核实标记意图'
            if moved:
                note += f'。按目标 DDL 应在第 {plan.columns.index(name)+1} 列'
            add('待核对',row,field,note+('。'+risk if risk else ''))
        elif moved:
            add('待核对' if risk else '调序',row,field,risk or f'按目标 DDL 放到第 {plan.columns.index(name)+1} 列')
        elif risk:
            add('待核对',row,field,risk)
    order = {name:i for i,name in enumerate(plan.columns)}
    return sorted(result,key=lambda c:order.get(_name(c.new or c.old),len(order)))


def _rewrite(plan,b,selected):
    """按原稿槽位替换字段，只给选中的新增、调序项分配新位置。"""
    edits = {_name(c.old):c for c in selected if c.old}
    order = plan.columns+plan.dynamic
    rank = {n:i for i,n in enumerate(order)}
    slots, fixed, moving = [], [], []
    spans = []
    # 行首逗号风格下，同行 -- 说明属于左侧字段，随该字段一起移动。
    for start,end,comma in b.spans:
        comment = re.match(r'[ \t]*--[^\r\n]*',plan.sql[end:comma])
        spans.append((start,end+(comment.end() if comment else 0),comma))
    if any(c.kind=='调序' for c in selected):
        for i,(_,end,_) in enumerate(spans[:-1]):
            gap = plan.sql[end:spans[i+1][0]]
            if '--' in gap or '/*' in gap:
                raise ValueError('列间注释无法确定归属，请人工调序')
    remove = []
    for i,name in enumerate(b.names):
        start,end,_ = spans[i]
        raw = plan.sql[start:end]
        change = edits.get(name)
        if change and change.kind=='删除':
            remove.append(i)
            continue
        slots.append(i)
        if change and change.kind!='调序':
            field = change.new
            name = _name(field)
            alias,col = _source(b,field,plan.schemas)
            expr = b.select.expressions[i]
            if expr.alias:
                old_end = expr.unalias().this.meta['end']+1
                label = expr.args['alias'].meta
                if change.kind=='改名':
                    raw = plan.sql[start:label['start']]+name+plan.sql[label['end']+1:end]
                else:
                    raw = f'{alias}.{col}'+plan.sql[old_end:end]
            else:
                raw = f'{alias}.{col} AS {name}'+plan.sql[b.spans[i][1]:end]
        if change and change.kind=='调序':
            moving.append((name,raw))
        else:
            fixed.append((name,raw))
    for c in selected:
        if c.kind=='新增':
            alias,col = _source(b,c.new,plan.schemas)
            name = _name(c.new)
            moving.append((name,f'{alias}.{col} AS {name}'))
    if not slots:
        raise ValueError('不能移除全部原投影，请人工改写')
    # 未选中的既有列保持相对顺序，不替用户全表排序。
    result = fixed[:]
    for name,raw in sorted(moving,key=lambda p:rank.get(p[0],len(rank))):
        pos = next((i for i,(other,_) in enumerate(result)
                    if other in plan.dynamic or
                    name in rank and other in rank and rank[other]>rank[name]),len(result))
        result.insert(pos,(name,raw))

    # 新增列紧贴右侧已有列插入（末尾紧贴左侧），原稿的注释、空白与参数不重新格式化。
    additions = {_name(c.new) for c in selected if c.kind=='新增'}
    first,last = spans[0][0],spans[-1][1]
    body = plan.sql[first:last]
    separator = ', '
    if '\n' in body or '--' in body:
        newline = '\r\n' if '\r\n' in body else '\n'
        indent = re.match(r'[ \t]*',plan.sql[:first].split('\n')[-1])[0]
        if re.search(r'\n[ \t]*,',body) or '--' in body and ',' not in body:
            separator = newline+indent+', '
        else:
            separator = ','+newline+(indent or '    ')
    replacements, pending = [], []
    for name,raw in result:
        pending.append(raw)
        if name not in additions:
            i = slots[len(replacements)]
            start,end,_ = spans[i]
            replacements.append((start,end,separator.join(pending)))
            pending.clear()
    if pending:
        start,end,raw = replacements[-1]
        replacements[-1] = (start,end,separator.join([raw]+pending))
    for i in remove:
        start,end,_ = spans[i]
        if i<slots[0]:
            comma = b.spans[i][2]
            stop = b.spans[i+1][0]
            stop = comma+1 if plan.sql[comma+1:stop].strip() else stop
            left = end if not plan.sql[end:comma].strip() else comma
            replacements.extend([(start,end,''),(left,stop,'')])
        else:
            comma = b.spans[i-1][2]
            stop = comma+1 if plan.sql[comma+1:start].strip() else start
            prev = spans[i-1][1]
            left = prev if not plan.sql[prev:comma].strip() else comma
            replacements.extend([(start,end,''),(left,stop,'')])
    return replacements,[name for name,_ in result]


def _order_errors(plan):
    if not plan.columns:
        return ['请补充带列定义和分区信息的目标表 CREATE TABLE DDL，再核对并应用']
    expected = plan.columns+plan.dynamic
    errors = []
    for i,b in enumerate(plan.branches,1):
        if b.names!=expected:
            idx = next((j for j,(a,x) in enumerate(zip(b.names,expected)) if a!=x),
                       min(len(b.names),len(expected)))
            actual = b.names[idx] if idx<len(b.names) else '缺列'
            wanted = expected[idx] if idx<len(expected) else '无此列'
            errors.append(f'分支 {i} 第 {idx+1} 列 · SQL 为 {actual}，DDL 要求 {wanted}，请核对勾选项或人工调整')
    return errors


def preview(sql,ddl,dialect,current,changes,selected):
    """返回候选原文、检查说明、禁止应用的原因。任何环节都不执行 SQL。"""
    picks = [c for c in changes if c.key in selected]
    if not picks or len(picks)!=len(selected):
        raise ValueError('请重新选择有效的变更项')
    plan = _inspect(sql,ddl,dialect,current)
    reasons = _review(plan,picks)
    if reasons:
        raise ValueError(next(iter(reasons.values())))
    replacements,expected = [],[]
    for b in plan.branches:
        edits,names = _rewrite(plan,b,picks)
        replacements.extend(edits)
        expected.append(names)
    pieces,offset = [],0
    for start,end,replacement in sorted(replacements):
        if start<offset:
            raise ValueError('目标范围重叠，请人工核对')
        pieces.extend((sql[offset:start],replacement))
        offset = end
    candidate = ''.join(pieces)+sql[offset:]
    if candidate==sql:
        raise ValueError('当前勾选项未改变 SQL，请核对目标 DDL 或选择关联的调序项')
    check = _inspect(candidate,ddl,dialect,current)
    if [b.names for b in check.branches]!=expected:
        raise ValueError('修改后输出列与所选项不一致，已停止')
    selected_old = {_name(c.old) for c in picks if c.kind!='调序'}
    for before,b in zip(plan.branches,check.branches):
        outputs = dict(zip(b.names,b.select.expressions))
        for name,expr in zip(before.names,before.select.expressions):
            if name not in selected_old and outputs.get(name)!=expr:
                raise ValueError('发现未选字段的表达式变化 · '+name)
        for c in picks:
            if c.new and not _same(b,_name(c.new),_source(b,c.new,plan.schemas)):
                raise ValueError('修改后来源与当前 FS 不一致 · '+_name(c.new))
    # 仅在解析副本清除目标投影，比较完整脚本，涵盖 CTE、JOIN、WHERE、分区及其他语句。
    for b in plan.branches+check.branches:
        b.select.set('expressions',[])
    if plan.statements!=check.statements:
        raise ValueError('发现目标投影以外的结构变化，已停止')
    blockers = _order_errors(check)
    notes = [f'已核对 {len(check.branches)} 个写入分支，仅改目标投影，其他语句、JOIN、WHERE 和分区定义保持原样']
    if not blockers:
        notes.append(f'目标 DDL 逐位一致 · 非分区列 {len(plan.columns)}，动态分区列 {len(plan.dynamic)}')
    notes.append('仅做本地静态核对，仍需验证字段类型、数据粒度、行数和金额。删除或移动字段后请复查原注释')
    return candidate,notes,blockers


def build(sql,ddl,dialect,current,changes,selected):
    candidate,notes,blockers = preview(sql,ddl,dialect,current,changes,selected)
    if blockers:
        raise ValueError('\n'.join(blockers))
    return candidate,notes
