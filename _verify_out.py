# -*- coding: utf-8 -*-
"""只读核对本次命名的空白英文名与待确认问题，幂等另由 selftest 对比。"""
from collections import Counter
import io
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

import openpyxl
from fs_namer import parse_fs, SH_TODO, s

P = sys.argv[1]
info = parse_fs(P)
wb = openpyxl.load_workbook(P)
ws = wb[info["sheet"]]
pending = Counter((s(r[0]), s(r[1])) for r in wb[SH_TODO].iter_rows(min_row=2, values_only=True)
                  if s(r[5]))

bad = []
n_en = n_blank = 0
for field in info["fields"]:
    row, cn, en = field["xl_row"], field["cn"], field["fs_en"]
    if en:
        n_en += 1
        continue
    n_blank += 1
    key = field["no"], cn
    if pending[key] > 0:
        pending[key] -= 1
    else:
        bad.append((row, cn, en, "缺待确认问题"))
    std = s(ws.cell(row, info["i_std"] + 1).value) if info["i_std"] is not None else None
    if std is not None and "；" not in std:
        bad.append((row, cn, en, std))
for no, cn in pending.elements():
    bad.append((0, cn, no, "多余待确认问题"))

print("英文名称有值 %d 个，留空 %d 个" % (n_en, n_blank))
print("留空与待确认问题不一致 %d 条" % len(bad))
for b in bad:
    print("  row=%d %-16s en=%r std=%r" % b)
print("PASS" if not bad else "FAIL")
wb.close()
sys.exit(bool(bad))
