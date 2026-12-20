# -*- coding: utf-8 -*-
"""词库解析。明确指定的目录和已有词库必须完整，仅首次启动时向空白默认目录写入演示数据。"""
import filecmp
import os
import shutil
import sys
import tempfile
from pathlib import Path

SEEDS = (
    "01-词根词典.csv",
    "05-例外清单.csv",
    "09-字段标准.csv",
    "10-历史字段名索引.csv",
    "20-术语表.csv",
    "24-实体表.xlsx",
    "25-主题域.csv",
    "26-模型表名例外.csv",
)

# 这两个是程序运行时自己写的，发行版里带上反而会误导（别人的裁决不该混进来）
WRITABLE = ("22-人工裁决.csv", "23-补充词根.csv")

KB_DIR = r"E:\知识库\20-命名"


def base_dir():
    """程序自身所在目录：打包成 exe 后是 exe 所在目录，否则是脚本目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def bundle_dir():
    """PyInstaller 解压出的临时目录（种子文件在里面）。非打包时就是 demo/ 目录。"""
    return getattr(sys, "_MEIPASS", os.path.join(base_dir(), "demo"))


def _writable(d):
    try:
        os.makedirs(d, exist_ok=True)
        with tempfile.TemporaryFile(dir=d):
            return True
    except OSError:
        return False


def data_dir():
    home = os.environ.get("FS_NAMER_HOME")
    if home:
        return os.path.abspath(home)
    root = os.environ.get("FS_KB_ROOT")
    if root:
        return os.path.abspath(os.path.join(root, "20-命名"))
    beside = os.path.join(base_dir(), "data")
    for folder in (beside, KB_DIR):
        if any(os.path.isfile(os.path.join(folder, name)) for name in SEEDS):
            return folder
    if _writable(beside):
        return beside
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                        "FS字段命名工具", "data")


def knowledge_root():
    root = os.environ.get("FS_KB_ROOT")
    if root:
        path = Path(root).resolve()
        if not path.is_dir():
            raise FileNotFoundError(f"找不到 FS_KB_ROOT 指向的知识库目录 {path}")
        return path
    home = Path(ensure()).resolve()
    if home == Path(KB_DIR) or (home.name == "20-命名" and (home.parent / "INDEX.md").is_file()):
        return home.parent
    return home


def is_demo(folder):
    """对照随附的演示词根词典，避免将已复制的示例误当作业务词库。"""
    sample = Path(bundle_dir()) / SEEDS[0]
    target = Path(folder) / SEEDS[0]
    return sample.is_file() and target.is_file() and filecmp.cmp(sample, target, shallow=False)


def seed(target=None):
    """只向默认的空目录释放演示文件。"""
    if os.environ.get("FS_NAMER_HOME") or os.environ.get("FS_KB_ROOT"):
        return 0
    default = Path(data_dir())
    target = Path(target or default)
    if target != default or target == Path(KB_DIR):
        return 0
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        return 0
    for name in SEEDS:
        shutil.copy(Path(bundle_dir()) / name, target / name)
    return len(SEEDS)


def ensure():
    d = data_dir()
    if not os.path.isfile(os.path.join(d, SEEDS[0])):
        seed(d)
    missing = [name for name in SEEDS if not os.path.isfile(os.path.join(d, name))]
    if missing:
        raise FileNotFoundError(f"词库目录 {d} 缺少 {'、'.join(missing)}。请核对 FS_NAMER_HOME 或 FS_KB_ROOT。")
    return d


def writable(name):
    return os.path.join(ensure(), name)
