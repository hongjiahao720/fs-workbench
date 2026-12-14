# -*- coding: utf-8 -*-
"""兼容 Excel/旧版本保存为 UTF-8 或 GBK/GB18030 的 CSV。"""
import csv


def read_dict_rows(path):
    """返回 DictReader 行；优先 UTF-8-BOM，失败后按 GB18030 解码。"""
    last_error = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            with open(path, encoding=encoding, newline="") as handle:
                return list(csv.DictReader(handle))
        except UnicodeDecodeError as exc:
            last_error = exc
    raise last_error
