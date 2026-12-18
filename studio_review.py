"""SQL 工作区静态审查。只分析 SQLGlot 的解析副本。"""
from collections import Counter
import re

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope


def line(node):
    return min((n.meta['line'] for n in node.walk() if 'line' in n.meta),default=0)


def table_name(t):
    return '.'.join(p.name.lower() for p in t.parts)


def predicates(node):
    if isinstance(node,exp.And):
        yield from predicates(node.left)
        yield from predicates(node.right)
    elif isinstance(node,exp.Paren):
        yield from predicates(node.this)
    elif node is not None:
        yield node


def duplicate_query(join,alias,dialect):
    """只为可分离的等值键生成预检，保留右表自己的筛选条件。"""
    using = join.args.get('using') or []
    keys = [exp.column(col.copy(),table=join.this.alias_or_name) for col in using]
    filters = []
    for test in predicates(join.args.get('on')):
        cols = list(test.find_all(exp.Column))
        if not cols or test.find(exp.Query) or any(not c.table for c in cols):
            return
        if all(c.table.lower()==alias for c in cols):
            filters.append(test.copy())
        elif isinstance(test,exp.EQ):
            for a,b in [(test.left,test.right),(test.right,test.left)]:
                if isinstance(a,exp.Column) and a.table.lower()==alias and all(
                        c.table.lower()!=alias for c in b.find_all(exp.Column)):
                    keys.append(a.copy())
                    break
            else:
                return
        elif any(c.table.lower()==alias for c in cols):
            return
    if not keys or join.this.find(exp.Lateral):
        return
    query = exp.select(*keys,'COUNT(*) AS duplicate_count').from_(join.this.copy())
    for key in keys:
        filters.append(key.copy().is_(exp.Null()).not_())
    query = query.where(*filters).group_by(*keys).having('COUNT(*) > 1').limit(100)
    parent = join.parent
    while parent:
        if parent.args.get('with_'):
            needed = {t.name.lower() for t in query.find_all(exp.Table) if not t.db}
            ctes = []
            for cte in reversed(parent.args['with_'].expressions):
                if cte.alias.lower() in needed:
                    ctes.insert(0,cte.copy())
                    needed.update(t.name.lower() for t in cte.find_all(exp.Table) if not t.db)
            if not ctes:
                parent = parent.parent
                continue
            if query.args.get('with_'):
                return
            query.set('with_',exp.With(expressions=ctes))
        parent = parent.parent
    if query.find(exp.DML,exp.DDL,exp.Command):
        return
    for scope in traverse_scope(query):
        for src in scope.sources.values():
            if isinstance(src,exp.Table):
                if not src.db or src.db.lower()=='tmp':
                    return
                if dialect=='hive' and not src.catalog:
                    src.set('catalog',exp.to_identifier('hive_catalog_hms'))
    try:
        sql = query.sql(dialect='starrocks',pretty=True,comments=False)
        parse_one(sql,read='starrocks')
    except SqlglotError:
        return
    return keys,sql+';'


def review_select(report,sel,sources,dialect,dates):
    def warn(node,msg):
        report.notes.append(f'L{line(node)}  '+msg)

    where = sel.args.get('where')
    where = where.this if where else None
    joins = sel.args.get('joins',[])
    for join in joins:
        alias = join.this.alias_or_name.lower()
        if not alias or join.kind in ('SEMI','ANTI'):
            continue
        if join.side=='LEFT':
            if isinstance(sources.get(alias),exp.Table):
                warn(join.this,f'{alias} 直接 LEFT JOIN 物理表，按 01b §3.1 先在子查询筛选')
            for p in predicates(where):
                if isinstance(p,exp.Not) and isinstance(p.this,exp.Is) and isinstance(p.this.this,exp.Column):
                    if p.this.this.table.lower()==alias:
                        warn(p,f'WHERE 要求右表 {alias} 非空，可能丢失 LEFT JOIN 未匹配行')
                if isinstance(p,(exp.EQ,exp.NEQ,exp.GT,exp.GTE,exp.LT,exp.LTE,exp.In,exp.Like,exp.Between)):
                    if any(isinstance(c,exp.Column) and c.table.lower()==alias for c in (p.this,p.expression)):
                        warn(p,f'WHERE 限制右表 {alias}，可能丢失 LEFT JOIN 未匹配行')
        if join.kind=='CROSS' or not (join.args.get('on') or join.args.get('using')):
            warn(join.this,'无关联条件，核对笛卡尔积')
            continue
        probe = duplicate_query(join,alias,dialect)
        if probe:
            keys,sql = probe
            key_names = {k.name.lower() for k in keys}
            right = getattr(sources.get(alias),'expression',None)
            risk = '唯一性待核实，可能放大行数'
            if isinstance(right,exp.Select) and right.args.get('group'):
                group = right.args['group']
                if all(isinstance(x,exp.Column) for x in group.expressions) and not any(
                        group.args.get(k) for k in ('rollup','cube','grouping_sets')):
                    mapping = {x.unalias().sql().lower():x.output_name.lower() for x in right.expressions
                               if isinstance(x.unalias(),exp.Column)}
                    grain = {mapping.get(x.sql().lower(),x.sql()) for x in group.expressions}
                    if grain and grain<=key_names:
                        risk = '已按关联键聚合，可复核唯一性'
                    elif grain-key_names:
                        risk = '右表另按 '+', '.join(sorted(grain-key_names))+' 分组，核对关联粒度'
            labels = ', '.join(k.sql() for k in keys)
            warn(join.this,f'{labels} {risk} · 验证 #{len(report.probes)+1}')
            report.probes.append(f'-- 验证 #{len(report.probes)+1} · L{line(join.this)} 关联前右表重复键预检，不含外层 WHERE，返回记录不等于实际膨胀\n'+sql)
        else:
            warn(join.this,f'{alias} 关联范围或键较复杂，请手工验证右表唯一性')
    for alias,src in sources.items():
        if not isinstance(src,exp.Table):
            continue
        name = src.name.lower()
        conditions = [where]+[j.args.get('on') for j in joins if j.this.alias_or_name.lower()==alias]
        found = False
        for condition in conditions:
            for p in predicates(condition):
                if not isinstance(p,exp.EQ):
                    continue
                for c,value in [(p.left,p.right),(p.right,p.left)]:
                    if not isinstance(c,exp.Column) or c.name.lower()!='dt':
                        continue
                    if c.table.lower()!=alias and (c.table or len(sources)!=1):
                        continue
                    if isinstance(value,exp.Column):
                        continue
                    found = True
                    if name.endswith('_di'):
                        warn(c,f'{name} 天增表单日 dt 限制可能漏历史数据 · 01a §2.1')
                    if isinstance(value,exp.Literal):
                        if re.fullmatch(r'\d{4}-?\d{2}-?\d{2}',value.this):
                            warn(c,f'{name} 分区日期写死为 {value.this}，核对重跑日期')
                        if re.fullmatch(r'\d{4}-?\d{2}-?\d{2}|\$\{\w+\}',value.this):
                            dates.setdefault(value.this,c)
        snapshot = name.endswith('_df') or (src.db.lower()=='dwd' and name.startswith('dim_'))
        max_dt = len(sel.expressions)==1 and isinstance(sel.expressions[0].unalias(),exp.Max) and \
                 sel.expressions[0].unalias().this.name.lower()=='dt'
        if snapshot and not found and not max_dt:
            warn(src,f'{name} 本层未识别单日 dt 过滤，核对快照范围 · 01a §2.2')
    group = sel.args.get('group')
    if group:
        keys = {x.sql().lower() for x in group.expressions}
        for expr in sel.expressions:
            c = expr.unalias()
            if isinstance(c,exp.Column) and c.sql().lower() not in keys and c.name.lower() not in keys and \
                    not any(k.isdigit() for k in keys):
                warn(c,f'{c.sql()} 未列入 GROUP BY，核对聚合粒度')


def merged(rows):
    """UNION 按位置合并各分支来源。"""
    if not rows or any(len(x)!=len(rows[0]) for x in rows):
        return []
    return [(cols[0][0], ' | '.join(dict.fromkeys(v for _,v in cols))) for cols in zip(*rows)]


def analyze(report,stmt,scopes,dialect,schemas,stored,dates):
    outputs = {}
    paths = {}
    for scope in scopes:
        sel = scope.expression
        if isinstance(sel,exp.SetOperation):
            outputs[id(scope)] = merged([outputs.get(id(s),[]) for s in scope.union_scopes])
            continue
        if not isinstance(sel,exp.Select):
            continue
        sources = {k.lower():v for k,(_,v) in scope.selected_sources.items()}
        review_select(report,sel,sources,dialect,dates)
        inputs = {}
        for alias,src in sources.items():
            if isinstance(src,exp.Table):
                name = table_name(src)
                inputs[alias] = (name,stored.get(name))
            else:
                source_name = src.expression.parent
                label = source_name.alias if isinstance(source_name,exp.CTE) else alias
                inputs[alias] = (label,outputs.get(id(src),[]))
        def trace(c):
            key = c.name.lower()
            alias = c.table.lower()
            if not alias and len(inputs)==1:
                alias = next(iter(inputs))
            if alias not in inputs or c.is_star:
                return c.sql()+'（待核实）'
            name,rows = inputs[alias]
            prefix = name+'.'+key
            if rows is None:
                return prefix
            matches = [v for k,v in rows if k==key]
            if len(matches)!=1:
                return prefix+'（待核实）'
            return prefix+' ← '+matches[0]
        for c in scope.columns:
            alias = c.table.lower()
            if not alias and len(inputs)==1:
                alias = next(iter(inputs))
            if alias and alias not in inputs and not scope.can_be_correlated and not sel.args.get('laterals'):
                report.notes.append(f'L{line(c)}  {c.sql()} 在本层没有对应表别名，核对引用')
            if alias and alias in inputs and not c.is_star:
                name,rows = inputs[alias]
                if not c.table and c.name.lower() in sel.named_selects and c.find_ancestor(exp.Order,exp.Group,exp.Having):
                    continue
                if rows and all(k and k!=c.name.lower() for k,_ in rows):
                    report.errors.append(f'L{line(c)}  {name} 未输出 {c.name}')
        rows = []
        for i,col in enumerate(sel.expressions):
            if col.is_star:
                rows = []
                break
            key = col.output_name.lower()
            if i<len(scope.outer_columns):
                key = scope.outer_columns[i].lower()
            path = '；'.join(dict.fromkeys(trace(c) for c in col.find_all(exp.Column))) or '表达式 / 常量'
            if col.find(exp.Subquery):
                path = '标量子查询（待核实）'
            if len(path)>4096:
                path = path[:4096]+'…'
            rows.append((key,path))
            paths[id(col)] = path
        outputs[id(scope)] = rows
    target = stmt.this if isinstance(stmt,(exp.Insert,exp.Create,exp.Drop)) else None
    explicit = []
    if isinstance(target,exp.Schema):
        explicit = [x.name.lower() for x in target.expressions]
        target = target.this
    if isinstance(target,exp.Table):
        name = table_name(target)
        partition = target.args.get('partition')
        if partition:
            for part in partition.expressions:
                if isinstance(part,exp.EQ) and part.left.name.lower()=='dt' and isinstance(part.right,exp.Literal):
                    dates.setdefault(part.right.this,part)
                    if re.fullmatch(r'\d{4}-?\d{2}-?\d{2}',part.right.this):
                        report.notes.append(f'L{line(part)}  写入分区日期写死为 {part.right.this}，核对覆盖范围')
        if isinstance(stmt,exp.Drop):
            stored.pop(name,None)
        if isinstance(stmt,exp.Insert) and dialect=='hive' and not stmt.args.get('overwrite'):
            report.notes.append(f'L{line(target)}  INSERT INTO 追加写入，核对重跑幂等性 · 01c §10.2')
        if isinstance(stmt,(exp.Insert,exp.Create)) and scopes:
            rows = outputs.get(id(scopes[-1]),[])
            if isinstance(stmt,exp.Insert):
                cols,parts = schemas.get(name,([],[]))
                dynamic = [p.name.lower() for p in partition.expressions if not isinstance(p,exp.EQ)] if partition else parts
                labels = explicit or cols+dynamic
                if len(labels)==len(rows):
                    rows = [(k,v) for k,(_,v) in zip(labels,rows)]
                else:
                    rows = []
                if not stmt.args.get('overwrite') or not report.structures.get(name,{}).get('可核对列序',True) and not explicit:
                    rows = []
            elif explicit and len(explicit)==len(rows):
                rows = [(k,v) for k,(_,v) in zip(explicit,rows)]
            stored[name] = rows
            if rows and isinstance(stmt,exp.Create):
                report.missing.pop(name,None)
    return paths


def fingerprint(report,stmt,dialect):
    for node in stmt.walk():
        if isinstance(node,exp.From):
            if isinstance(node.this,exp.Table):
                report.steps[('主表',node.this.sql(dialect=dialect,comments=False))] += 1
        if isinstance(node,exp.Select):
            for i,c in enumerate(node.expressions,1):
                report.steps[('投影',f'第 {i} 列 '+c.sql(dialect=dialect,comments=False))] += 1
            if node.args.get('distinct'):
                report.steps[('去重','DISTINCT')] += 1
        elif isinstance(node,(exp.CTE,exp.SetOperation,exp.Window,exp.Order)):
            if isinstance(node,exp.SetOperation):
                text = node.key.upper()+(' DISTINCT' if node.args.get('distinct') else ' ALL')
            else:
                text = node.alias if isinstance(node,exp.CTE) else node.sql(dialect=dialect,comments=False)
            report.steps[('加工',text)] += 1
    if isinstance(stmt,(exp.Insert,exp.Create,exp.Drop)):
        report.steps[('步骤',stmt.key.upper()+(' OVERWRITE' if stmt.args.get('overwrite') else '')+
                      ' '+stmt.this.sql(dialect=dialect,comments=False))] += 1


def compare(report,previous):
    for kind,detail in previous.steps-report.steps:
        report.changes.append(f'{kind}已变化或移除 · '+detail[:200])
    for lost in previous.clauses-report.clauses:
        report.changes.append('原有条件或目标已更改 / 移除：'+lost[:320])
    for lost in set(previous.tables)-set(report.tables):
        report.changes.append('原来源表不再出现：'+lost)
    old = Counter(row[2] for row in previous.columns)
    new = Counter(row[2] for row in report.columns)
    for lost in old-new:
        report.changes.append('原输出列已移除或改名：'+lost)
    report.notes.extend(report.changes)
