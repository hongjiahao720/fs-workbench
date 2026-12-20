"""仅使用当前 SQL、附加的 DDL 和该标签的静态检查结果生成悬停提示。"""
from collections import Counter, defaultdict
from html import escape
import re

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QToolTip
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

import fs_catalog
import fs_theme as theme
from studio_review import table_name
from studio_sql import parse


def _normalize(name):
    return name.removeprefix('hive_catalog_hms.')


def _definitions(statements,ddl,dialect):
    definitions = {}
    try:
        external = parse(ddl,dialect) if ddl.strip() else []
    except (SqlglotError,ValueError):
        external = []
    for origin,items in (('表结构 DDL',external),('当前脚本',statements)):
        for stmt in items:
            schema = fs_catalog.schema(stmt)
            if not schema:
                continue
            name,(cols,parts,detail) = schema
            partition = stmt.find(exp.PartitionedByProperty)
            if partition and isinstance(partition.this,exp.Schema):
                detail.extend(c.sql(dialect=dialect) for c in partition.this.expressions)
            key = _normalize(name)
            meta = dict(列=cols,分区=parts,字段详情=detail,来源=origin)
            old = definitions.setdefault(key,meta)
            if not old or old['字段详情']!=detail or old['分区']!=parts:
                definitions[key] = None
    return definitions


def _tips(name,meta,reason):
    if not meta:
        return (name,reason,''),{}
    cols,parts = meta['列'],meta['分区']
    details = {s.split()[0].strip('\x60"').lower():s for s in meta['字段详情'] if s.strip()}
    summary = f'{len(cols)} 个字段'
    if parts:
        summary += '   ·   分区  '+', '.join(parts)
    fields = {}
    for key,count in Counter(cols+parts).items():
        kind = '分区字段' if key in parts else '字段'
        desc = details.get(key,kind)
        if count>1:
            desc = '同名字段重复，请核对定义'
        elif key in parts and key in details:
            desc = '分区字段   ·   '+desc
        fields[key] = (name+'.'+key,desc,meta['来源'])
    return (name,summary,meta['来源']),fields


def build_index(text,ddl,dialect,report):
    # 保留参数的原始宽度，让解析器的列号仍对应编辑器内的位置。
    text = re.sub(r'\$\{([A-Za-z_]\w*)\}(?=\s*\.)',lambda m:m[1].rjust(len(m[0])),text)
    statements = parse(text,dialect)
    definitions = _definitions(statements,ddl,dialect)
    names = {_normalize(table_name(t)) for stmt in statements for t in stmt.find_all(exp.Table)}
    counts = Counter(n.split('.')[-1] for n in names)
    cache = {}
    index = defaultdict(list)

    def mark(token,tip):
        if not isinstance(token,exp.Identifier) or 'start' not in token.meta:
            return
        m = token.meta
        start = m['col']-(m['end']-m['start']+1)
        index[m['line']].append((start,m['col'],tip))

    def physical(table):
        name = table_name(table)
        if name not in cache:
            key = _normalize(name)
            base = key.split('.')[-1]
            if key not in definitions and counts[base]==1 and base in definitions:
                key = base
            if key in definitions:
                meta = definitions[key]
                reason = '存在冲突的表定义，请核对 DDL'
            else:
                meta = report.structures.get(name) if report else None
                reason = report.missing.get(name,'请补充 DDL') if report else '补充 DDL 或按 Ctrl + Enter 检查结构'
            cache[name] = _tips(name,meta,reason)
        return cache[name]

    for stmt in statements:
        if isinstance(stmt,(exp.Insert,exp.Create)):
            table = stmt.this.this if isinstance(stmt.this,exp.Schema) else stmt.this
            if isinstance(table,exp.Table):
                title,fields = physical(table)
                mark(table.this,title)
                if isinstance(stmt.this,exp.Schema):
                    for field in stmt.this.expressions:
                        if isinstance(field,exp.ColumnDef) and field.name.lower() in fields:
                            mark(field.this,fields[field.name.lower()])
        projected = {}
        for scope in traverse_scope(stmt):
            if not isinstance(scope.expression,exp.Select):
                continue
            sources = {}
            for alias,(node,source) in scope.selected_sources.items():
                if isinstance(source,exp.Table):
                    title,fields = physical(source)
                else:
                    keys = source.outer_columns or source.expression.named_selects
                    title = (alias,'子查询或公共表表达式','当前脚本')
                    fields = {key.lower():(alias+'.'+key,'查询输出，类型待核对','当前脚本') for key in keys}
                    if not source.outer_columns:
                        fields.update(projected.get(id(source),{}))
                if isinstance(node,exp.Table):
                    mark(node.this,title)
                    if node.args.get('alias'):
                        mark(node.args['alias'].this,title)
                key = alias.lower()
                sources[key] = (title,fields) if key not in sources else None
            if not sources:
                continue
            # 只沿原样透传且输出名唯一的列展示物理定义。表达式与集合运算不推断类型。
            outputs = Counter(k.lower() for k in scope.expression.named_selects)
            projected[id(scope)] = {}
            for col in scope.columns:
                if col.is_star or col.find_ancestor(exp.Select) is not scope.expression:
                    continue
                if not col.table and col.find_ancestor(exp.Order,exp.Having,exp.Group):
                    continue
                ref = sources.get(col.table.lower()) if col.table else (
                    next(iter(sources.values())) if len(sources)==1 else None)
                if ref and col.db:
                    qualified = '.'.join(p.name.lower() for p in col.parts[:-1])
                    if _normalize(qualified)!=_normalize(ref[0][0]):
                        ref = None
                if not ref:
                    mark(col.this,(col.name,'来源待核对，请检查表别名',''))
                    continue
                title,fields = ref
                mark(col.args.get('table'),title)
                tip = fields.get(col.name.lower())
                if not tip:
                    reason = '结构中未找到该字段，请核对' if fields else title[1]
                    tip = (title[0]+'.'+col.name,reason,title[2])
                mark(col.this,tip)
                output = col.parent if isinstance(col.parent,exp.Alias) else col
                if output is not col:
                    mark(output.args.get('alias'),tip)
                name = output.output_name.lower()
                if output.parent is scope.expression and '*' not in outputs and outputs[name]==1:
                    projected[id(scope)][name] = tip
    return index


class SqlHover(QObject):
    def __init__(self,editor):
        super().__init__(editor)
        self.editor = editor
        self.key = None
        self.report = None
        editor.viewport().installEventFilter(self)

    def at(self,line,column):
        d = self.editor
        key = (d.document().revision(),d.ddl,d.dialect)
        if self.key!=key or self.report is not d.check_report:
            try:
                self.index = build_index(d.toPlainText(),d.ddl,d.dialect,d.check_report)
            except (SqlglotError,ValueError,RecursionError):
                self.index = {}
            self.key,self.report = key,d.check_report
        for start,end,tip in self.index.get(line,()):
            if start<=column<end:
                return tip

    def eventFilter(self,view,event):
        if event.type()!=QEvent.ToolTip:
            return False
        d = self.editor
        cursor = d.cursorForPosition(event.pos())
        rect = d.cursorRect(cursor)
        pos = cursor.positionInBlock() - int(event.pos().x()<rect.x())
        block = cursor.block()
        # QTextCursor 使用 UTF-16 位置，SQLGlot 使用 Unicode 字符位置。
        text = block.text()
        col = len(text.encode('utf-16-le')[:2*max(pos,0)].decode('utf-16-le','ignore'))
        tip = None
        if rect.top()<=event.pos().y()<=rect.bottom() and pos>=0 and col<len(text) and not text[col].isspace():
            tip = self.at(block.blockNumber()+1,col)
        if not tip:
            QToolTip.hideText()
            event.ignore()
            return True
        title,detail,origin = [escape(x[:320]) for x in tip]
        html = f'<b style="color:{theme.color("#2563eb")}">{title}</b><br>{detail}'
        if origin:
            html += f'<br><span style="color:{theme.color("#64748b")}">来源　{origin}</span>'
        QToolTip.showText(event.globalPos(),html,view)
        return True
