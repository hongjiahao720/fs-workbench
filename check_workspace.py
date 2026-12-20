"""源码离线自检。默认使用隔离演示环境，--local 检查显式指定的本机资料。"""
import argparse
import os
from pathlib import Path
import shutil
import tempfile

import fspaths


def check(local):
    if local and not (os.environ.get("FS_NAMER_HOME") or os.environ.get("FS_KB_ROOT")):
        raise ValueError("请先显式指定 FS_KB_ROOT 或 FS_NAMER_HOME，再运行 --local")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        os.environ.update(FS_AI_CONFIG=str(root/'empty.json'), QT_QPA_PLATFORM='offscreen')
        if not local:
            shutil.copytree(Path(__file__).parent/'demo', root/'data')
            os.environ.update(FS_NAMER_HOME=str(root/'data'), FS_KB_ROOT=str(root))
            (root/'INDEX.md').write_text('# Offline check\n', 'utf8')
        dictionary = fspaths.ensure()
        kb = fspaths.knowledge_root()
        if local and fspaths.is_demo(dictionary):
            raise ValueError("词根词典与演示数据相同，请核对正式词库位置")
        if local and os.environ.get("FS_KB_ROOT") and not (kb/'INDEX.md').is_file():
            raise ValueError("FS_KB_ROOT 下未找到 INDEX.md，请核对知识库入口")
        import fs_agent
        import fs_entity
        import fs_tool_gui as gui
        from fs_revision import RevisionDialog
        if not fs_entity.ENTITIES or not fs_entity.RULES:
            raise ValueError("未能加载实体或规则，请检查词库")
        app = gui.W.QApplication([])
        window = gui.ToolApp()
        try:
            window.show()
            window.mode.setCurrentIndex(1)
            app.processEvents()
            if (window.pages.count()!=4 or window.mode.count()!=3 or
                    not window.compare_fs_btn.isVisible() or fs_agent.ROOT!=kb or
                    Path(window.home).resolve()!=Path(dictionary).resolve()):
                raise RuntimeError("FS 界面或资料目录校验失败")
            window.pages.setCurrentWidget(window.studio)
            app.processEvents()
            if not window.studio.revision_btn.isVisible():
                raise RuntimeError("SQL 工作区缺少存量改造入口")
            dialog = RevisionDialog(window)
            if len(dialog.inputs)!=3 or dialog.apply_btn.isEnabled() or not dialog.paste_ddl.isEnabled():
                raise RuntimeError("单份 FS 与 SQL 核对界面初始化失败")
            dialog.reject()
            print("PASS · 四个页面、三种模式、单份 FS 与中台 SQL 核对、实体与规则加载正常")
            print("资料模式 · "+("本机指定目录" if local else "临时演示环境"))
            if local:
                print("知识库目录", kb)
                print("命名词库", dictionary)
        finally:
            window.close()
            window.assistant.db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local', action='store_true', help='只读核对指定的本地知识库和词库，仍使用临时配置')
    try:
        check(parser.parse_args().local)
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        raise SystemExit(f'自检失败 · {exc}')
