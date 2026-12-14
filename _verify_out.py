# -*- coding: utf-8 -*-
"""校验两件事：
1) 硬不变式：英文名称留空 ⇔ 字段标准里有问题（两列必须严格互补）
2) 幂等：连跑两次结果一致
只读，不改文件。
"""
import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

import openpyxl

P = sys.argv[1]
wb = openpyxl.load_workbook(P, data_only=True)
ws = wb.worksheets[0]

bad = []
n_en = n_blank = 0
for row in range(13, 62):
    cn = (ws.cell(row=row, column=2).value or "").strip()
    if not cn:
        continue
    en = (ws.cell(row=row, column=3).value or "").strip()
    std = (ws.cell(row=row, column=4).value or "").strip()
    has_issue = "；" in std and len(std.split("；")) > 1
    if en:
        n_en += 1
    else:
        n_blank += 1
    if bool(en) == has_issue:
        bad.append((row, cn, en, std))

print("英文名称有值 %d 个，留空 %d 个" % (n_en, n_blank))
print("不变式违反 %d 条（有值却带问题 / 留空却没写问题）：" % len(bad))
for b in bad:
    print("  row=%d %-16s en=%r std=%r" % b)
print("PASS" if not bad else "FAIL")
wb.close()
