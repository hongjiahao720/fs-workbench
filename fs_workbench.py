# -*- coding: utf-8 -*-
"""FS 加工处理工具的集成服务层。

GUI 只通过这里调用命名、结构体检、膨胀检查和 Hive SQL 生成。
SQL 生成结果保存在内存中，不自动写桌面或输出目录。
"""
import contextlib
import ctypes
import os
import re
from types import SimpleNamespace

import fs_ai
import fs_check
import fs_model_name as FMN
import fs_namer
import gen_sql_from_fs


SKIP_PREFIX = ("~$", "~bak-")


class _LineWriter:
    def __init__(self, callback=None):
        self.callback = callback
        self.buf = ""

    def write(self, text):
        if not text:
            return 0
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if self.callback and line.strip():
                self.callback(line.strip())
        return len(text)

    def flush(self):
        if self.buf and self.callback:
            self.callback(self.buf.strip())
        self.buf = ""


def expand_paths(paths):
    """展开文件/文件夹；文件夹只处理当前层，不递归。"""
    out = []
    for raw in paths:
        path = str(raw or "").strip().strip('"')
        if not path:
            continue
        if os.path.isdir(path):
            for name in sorted(os.listdir(path)):
                if (name.lower().endswith(".xlsx")
                        and not name.startswith(SKIP_PREFIX)
                        and "FS模板" not in name):
                    out.append(os.path.join(path, name))
        elif os.path.isfile(path) and path.lower().endswith(".xlsx"):
            out.append(path)
    return list(dict.fromkeys(os.path.abspath(p) for p in out))


def _exclusive_open_error(path):
    """Windows 下以不共享方式试开文件，检测 WPS/Excel 是否仍占用。"""
    if os.name != "nt":
        try:
            with open(path, "r+b"):
                return None
        except OSError as exc:
            return str(exc)

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(path),
        0x80000000 | 0x40000000,
        0,
        None,
        3,
        0x80,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle == invalid:
        return "Windows错误码 %d" % kernel32.GetLastError()
    kernel32.CloseHandle(ctypes.c_void_p(handle))
    return None


def find_busy_files(paths):
    """返回 [(路径, 错误说明)]；空列表表示所选文件全部可独占打开。"""
    busy = []
    for path in paths:
        err = _exclusive_open_error(path)
        if err:
            busy.append((path, err))
    return busy


def run_model_name(path, domain, suffix="_df", log=None, cn_override=None):
    r = FMN.auto_name(path, domain, suffix or "_df", cn_override=cn_override)
    if not r.get("ok"):
        if log:
            log("模型英文命名：跳过（%s）" % r.get("error", ""))
        return dict(status="blocked", table="", cn=r.get("cn", ""), error=r.get("error", ""),
                    old=r.get("table", ""), cleared=0)
    res = FMN.apply_table(path, r["table"], r["cn"])
    if not res["ok"]:
        return dict(status="blocked", error=res["error"])
    if log:
        log("模型英文命名：%s → %s%s" % (r["table"], r["cn"],
                                         "；清掉中台表名里误填的 %s" % res["old"] if res.get("cleared") else ""))
    return dict(status="ok", table=r["table"], cn=r["cn"], old=res.get("old", ""),
                cleared=res.get("cleared", 0), def_name=r.get("def_name", ""),
                source=r.get("source", ""))


def run_naming(path, log=None, ai=False, *, preview=False):
    writer = _LineWriter(log)
    with contextlib.redirect_stdout(writer):
        result = fs_namer.run(path, "new", ai_flag=bool(ai), preview=preview)
    writer.flush()
    result["status"] = "ok"
    return result


def run_structure(path, settings, write_sheet=False, log=None,
                  include_check_sql=True, on_expansion=None):
    """执行结构体检；通过时同时在内存中生成膨胀检查 SQL。"""
    fs = fs_check.load_fs(
        path,
        settings.get("threshold", fs_check.DEFAULT_GATE_THRESHOLD),
        settings.get("dt") or None,
        bool(settings.get("quick")),
        settings.get("catalog") or "hive_catalog_hms",
        settings.get("layer") or None,
    )
    try:
        if fs['passed']:
            gen_sql_from_fs.translate_fields(fs)
        issues = [dict(item) for item in fs.get("issues", [])]
        sheet_msg = ""
        if write_sheet:
            _ok, sheet_msg = fs_check.write_issue_sheet(path, fs)
        sql, notes = "", []
        if fs["passed"] and include_check_sql:
            if on_expansion:
                on_expansion()
            sql, notes = fs_check.build_check_sql(fs, fs["cfg"])
        if log:
            counts = {}
            for item in issues:
                counts[item["level"]] = counts.get(item["level"], 0) + 1
            log("结构体检：%s，%d 分，问题 %d 条" % (
                "通过" if fs["passed"] else "未通过", fs["score"], len(issues)))
            if counts:
                log("问题分布：" + "，".join(
                    "%s %d" % (k, v) for k, v in counts.items()))
            if sheet_msg:
                log("问题清单：" + sheet_msg)
        return {
            "status": "ok" if fs["passed"] else "blocked",
            "passed": bool(fs["passed"]),
            "score": fs["score"],
            "field_count": len(fs["fields"]),
            "threshold": fs["threshold"],
            "sheet": fs.get("ws_name", ""),
            "issues": issues,
            "skipped": fs["report"]["skipped"],
            "check_sql": sql,
            "check_notes": notes,
            "sheet_msg": sheet_msg,
        }
    finally:
        try:
            fs["ws"].parent.close()
        except Exception:
            pass


def run_hive_sql(path, settings, log=None):
    """调用现有 SQL 引擎，但只在内存返回 SQL，不创建 .sql/.draft.sql 文件。"""
    options = SimpleNamespace(
        fs_threshold=settings.get("threshold", fs_check.DEFAULT_GATE_THRESHOLD),
        layer=settings.get("layer") or "",
        no_fs_gate=False,
        out=None,
        outdir="",
        author=settings.get("author") or fs_check.DEFAULT_AUTHOR,
        quiet=True,
    )
    result = gen_sql_from_fs.gen_one(
        path, options, verbose=False, write_file=False)
    if log:
        if result["status"] == "sql":
            log("Hive SQL：生成成功，等待导出")
        elif result["status"] == "draft":
            log("Hive SQL：已生成但未通过机械校验，禁止直接上线")
        else:
            log("Hive SQL：" + (result.get("msg") or "未生成"))
    return result


def save_text(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(str(text or ""))


def validate_sql_name(value):
    return bool(re.fullmatch(r"[a-z][a-z0-9_]*", str(value or "")))
