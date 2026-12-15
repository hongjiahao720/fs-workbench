# -*- coding: utf-8 -*-
"""词库目录解析 —— 让这个工具既能用你的知识库，也能直接发给别人用。

解析顺序（先命中先用）：
  1. 环境变量 FS_NAMER_HOME 指向的目录（显式指定，优先级最高）
  2. exe 同目录下的 data\\ 且里面有 01-词根词典.csv（别人拿到的发行版就是这种形态）
  3. E:\\知识库\\20-命名（你自己机器上的知识库，改 CSV 立即生效）
  4. 都没有 → 用 exe 同目录的 data\\，并把打包进来的种子词库释放过去

为什么本机不走 data\\ 优先：
  你维护词库的地方是 E:\\知识库\\20-命名，那才是唯一真源。
  如果 data\\ 优先，你自己改完知识库却发现程序在读别处，那是最难查的坑。
"""
import os
import shutil
import sys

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


def _has_data(d):
    return bool(d) and os.path.isfile(os.path.join(d, SEEDS[0]))


def _writable(d):
    """目录能否创建文件。exe 放在 Program Files、只读网络盘时这里会是 False。"""
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, ".w_test")
        with open(probe, "w") as f:
            f.write("1")
        os.remove(probe)
        return True
    except OSError:
        return False


def data_dir():
    env = os.environ.get("FS_NAMER_HOME")
    if env:
        return env

    beside = os.path.join(base_dir(), "data")
    if _has_data(beside):
        return beside

    if _has_data(KB_DIR):
        return KB_DIR

    # 落到这里说明既没有自己的词库、也没有 E:\知识库 —— 也就是"别人第一次用"。
    # 先试 exe 同目录；那里不可写（Program Files、只读共享盘）就退到用户目录，
    # 否则会连启动都失败，而且窗口程序崩在 import 阶段是没有任何提示的。
    if _writable(beside):
        return beside
    fallback = os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
        "FS字段命名工具", "data")
    return fallback


def seed(target=None):
    """把打包进来的种子词库释放到目标目录。返回实际释放的文件数。"""
    target = target or data_dir()
    os.makedirs(target, exist_ok=True)
    n = 0
    src_dir = bundle_dir()
    for name in SEEDS:
        dst = os.path.join(target, name)
        if os.path.exists(dst):
            continue
        src = os.path.join(src_dir, name)
        if os.path.isfile(src):
            shutil.copy(src, dst)
            n += 1
    return n


def ensure():
    """确保词库目录可用，缺失的种子文件补齐，返回目录路径。"""
    d = data_dir()
    seed(d)
    return d


def writable(name):
    return os.path.join(ensure(), name)
