"""分析中台返回的单份带表头结果，不执行查询。"""
import csv
from decimal import Decimal, InvalidOperation
from io import StringIO


def analyze(text):
    text = text.lstrip('\ufeff').strip('\r\n')
    if not text.strip():
        raise ValueError('请连同列名一起粘贴结果。空白内容无法证明查询已运行。')
    rows = csv.reader(StringIO(text),delimiter='\t' if '\t' in text.splitlines()[0] else ',',strict=True)
    headers = [v.strip().lower() for v in next(rows)]
    if not all(headers) or len(set(headers))!=len(headers):
        raise ValueError('列名重复或为空，请保留唯一的表头。')
    output = []
    for i,values in enumerate(rows,2):
        if not values:
            continue
        if len(values)!=len(headers):
            raise ValueError(f'第 {i} 行列数与表头不一致，请用制表符或 CSV。')
        row = dict(zip(headers,values))
        notes = []

        def number(key,kind='count'):
            raw = row[key].strip()
            try:
                n = Decimal(raw)
                if not n.is_finite() or abs(n.adjusted())>100:
                    raise InvalidOperation
                if kind=='count' and (n<0 or n!=int(n)):
                    raise InvalidOperation
                if kind=='ratio' and n<0:
                    raise InvalidOperation
                return n
            except InvalidOperation:
                raise ValueError(f'第 {i} 行 {key} 为 {raw or "空"}，请核对数值和取数范围。') from None

        for key in row:
            if key in ('dup_key_cnt','duplicate_count') or key.endswith('_null_rows'):
                n = number(key)
                if key.endswith('_null_rows'):
                    notes.append(f'{key} 空值 {n}')
                elif key=='duplicate_count':
                    notes.append(f'此键出现 {n} 次'+('，需核实右表唯一性' if n>1 else ''))
                else:
                    notes.append(f'重复键 {n} 组'+('，需核实实际关联' if n else ''))
        if 'base_rows' in row:
            base = number('base_rows')
            notes.append(f'基线 {base} 行')
            if 'joined_rows' in row:
                joined = number('joined_rows')
                if base:
                    change = '放大' if joined>base else '减少' if joined<base else '持平'
                    notes.append(f'关联后 {joined} 行，{change}（{joined/base:.5f} 倍）')
                else:
                    notes.append('基线为零，无法判定放大倍数')
        if 'fanout' in row and not {'base_rows','joined_rows'}<=row.keys():
            factor = number('fanout','ratio')
            notes.append(f'关联倍数 {factor}，'+('放大' if factor>1 else '减少' if factor<1 else '按展示精度持平'))
        if 'match_rate' in row:
            rate = number('match_rate','ratio')
            if rate>1:
                raise ValueError(f'第 {i} 行 match_rate 应为 0 到 1 的小数。')
            notes.append(f'匹配率 {rate:.2%}，请结合预期判断')
        for name,label in [('rows','行数'),('amount','金额'),('keys','主键数')]:
            a,b = 'old_'+name,'new_'+name
            if a in row or b in row:
                if a not in row or b not in row:
                    raise ValueError(f'请同时提供 {a} 和 {b}。')
                kind = 'amount' if name=='amount' else 'count'
                old,new = number(a,kind),number(b,kind)
                notes.append(f'{label} {old} → {new}，'+(f'差值 {new-old:+f}' if old!=new else '一致'))
        if not notes:
            raise ValueError('未识别验证列。请检查表头，或使用 old_rows、new_rows 等对应列名。')
        output.append((row.get('join_alias') or f'第 {i} 行')+'  ·  '+'；'.join(notes))
    if not output:
        raise ValueError('仅有表头。请核对执行状态和查询范围，不能据此判断唯一性。')
    return '\n'.join(output)+'\n\n本次仅分析粘贴值。请核对日期、粒度和金额单位，重复键不等于实际膨胀。'
