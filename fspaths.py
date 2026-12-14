"""优先用 FS_NAMER_HOME 或本地 data，首次运行从 demo 初始化。"""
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
)

# 这两个是程序运行时自己写的，发行版里带上反而会误导（别人的裁决不该混进来）
WRITABLE = ("22-人工裁决.csv", "23-补充词根.csv")




def base_dir():
    """程序自身所在目录：打包成 exe 后是 exe 所在目录，否则是脚本目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def bundle_dir():
    """PyInstaller 解压出的临时目录（种子文件在里面）。非打包时就是脚本目录。"""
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

