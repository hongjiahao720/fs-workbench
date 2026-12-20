"""SQL 工作区的本机记录。仅在关闭时明确选择保留的草稿中存放正文。"""
import hashlib
import json
from pathlib import Path

from PySide6 import QtWidgets as W
from PySide6.QtCore import QByteArray, QIODevice, QSaveFile, QTimer

import fs_changes


class Workspace:
    def __init__(self, studio):
        self.studio = studio
        self.settings = studio.host.appearance
        self.path = Path(self.settings.fileName()).with_name('sql-workspace.json')

    def recent(self):
        return self.settings.value('sql/recent', [], type=list)

    def remember(self,path):
        recent = [str(path)] + [p for p in self.recent() if Path(p)!=path]
        self.settings.setValue('sql/recent', recent[:12])

    def recent_menu(self,parent):
        menu = W.QMenu('最近打开',parent)
        menu.setToolTipsVisible(True)
        def fill():
            menu.clear()
            for p in self.recent():
                path = Path(p)
                action = menu.addAction(f'{path.name}    ·    {path.parent.name}'.replace('&','&&'),
                                        lambda checked=False,f=path:self.open_recent(f))
                action.setToolTip(str(path))
            if menu.isEmpty():
                menu.addAction('暂无最近脚本').setEnabled(False)
            else:
                menu.addSeparator()
                menu.addAction('清空最近记录',lambda:self.settings.remove('sql/recent'))
        menu.aboutToShow.connect(fill)
        return menu

    def open_recent(self,path):
        if path.is_file():
            self.studio.open_paths([path])
        else:
            self.studio.host.feedback(f'找不到 {path}，请检查文件位置。')

    def close(self):
        s = self.studio
        active = s.doc()
        in_studio = s.host.pages.currentWidget() is s
        keep = set()
        docs = [s.tabs.widget(i) for i in range(s.tabs.count())]
        for d in docs:
            if not s.can_close(d,keep):
                return False
        items = []
        for d in docs:
            if not d.path and d not in keep:
                continue
            item = dict(path=str(d.path or ''),title=d.title,dialect=d.dialect,active=d is active,
                        cursor=d.textCursor().position(),scroll=d.verticalScrollBar().value(),
                        result=d.result_tab,folds=sorted(d.folding.collapsed))
            if d.path:
                item['disk'] = hashlib.sha256(d.disk).hexdigest()
            if d.context:
                item['fs'] = d.context
            if d in keep:
                item.update(draft=d.toPlainText(),ddl=d.ddl)
            elif d.document().isModified():
                item.update(folds=[],cursor=0,scroll=0)
            items.append(item)
        data = dict(tabs=items,sql=in_studio,project=s.project_toggle.isChecked(),
                    results=s.results_toggle.isChecked(),assistant=s.toggle.isChecked(),
                    main=bytes(s.split.saveState().toBase64()).decode('ascii'),
                    bottom=bytes(s.stack.saveState().toBase64()).decode('ascii'))
        raw = json.dumps(data,ensure_ascii=False).encode('utf8')
        out = QSaveFile(str(self.path))
        if not out.open(QIODevice.WriteOnly) or out.write(raw)!=len(raw) or not out.commit():
            W.QMessageBox.warning(s,'工作区未保存','无法写入本地工作区，请先另存脚本。\n'+out.errorString())
            return False
        self.settings.sync()
        return True

    def restore(self,read_file):
        s = self.studio
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text('utf8'))
            items = data['tabs']
            if not isinstance(items,list):
                raise ValueError
        except (OSError,ValueError,KeyError,TypeError):
            s.host.feedback('无法读取上次的 SQL 工作区，请检查 '+str(self.path))
            return
        blank = s.doc()
        active = None
        notes = []
        for item in items:
            try:
                d = self.restore_tab(item,read_file,notes)
            except (OSError,ValueError,KeyError,TypeError):
                notes.append('有脚本无法恢复，请检查最近打开记录')
                continue
            if d is not None and item.get('active'):
                active = d
        if s.tabs.count()>1:
            s.tabs.removeTab(0)
            blank.deleteLater()
        if active:
            s.tabs.setCurrentWidget(active)
        s.switch(s.tabs.currentIndex())
        for splitter,key in ((s.split,'main'),(s.stack,'bottom')):
            if isinstance(data.get(key),str):
                splitter.restoreState(QByteArray.fromBase64(data[key].encode()))
        for toggle,key in ((s.project_toggle,'project'),(s.results_toggle,'results'),(s.toggle,'assistant')):
            toggle.setChecked(bool(data.get(key,toggle.isChecked())))
        if data.get('sql'):
            s.host.pages.setCurrentWidget(s)
        if notes:
            s.host.feedback('  ·  '.join(notes))
        elif s.doc() is not blank:
            s.host.feedback(f'已恢复 {s.tabs.count()} 个 SQL 标签，检查结果需重新验证')

    def restore_tab(self,item,read_file,notes):
        path = Path(item['path']) if item['path'] else None
        keep = 'draft' in item
        original = ''
        same = False
        if path:
            try:
                if path.suffix.lower() not in ('.sql','.hql'):
                    raise ValueError
                disk,original,enc,eol = read_file(path)
                same = hashlib.sha256(disk).hexdigest()==item['disk']
            except (OSError,ValueError):
                if not keep:
                    notes.append(f'{path.name} 已移动或无法读取')
                    return
            if not same:
                if keep:
                    notes.append(f'{path.name} 已变化，草稿已独立恢复，请另存')
                    path = None
                else:
                    notes.append(f'{path.name} 已从磁盘更新')
        context = item.get('fs')
        if context:
            try:
                if not context[1] or fs_changes.digest(Path(context[0]))!=context[1]:
                    context = None
            except OSError:
                context = None
            if not context:
                notes.append('FS 已变化，请重新关联')
        title = path.name if path else '草稿 · '+item['title'].removeprefix('草稿 · ')
        d = self.studio.add(item.get('draft',original),title,path,tuple(context) if context else None,
                            dialect=item['dialect'])
        if path:
            d.disk,d.encoding,d.eol = disk,enc,eol
            d.base = original
        if keep:
            d.ddl = item.get('ddl','')
            d.document().setModified(True)
        d.result_tab = item.get('result',0)
        if same or keep:
            cursor = d.textCursor()
            cursor.setPosition(max(0,min(item['cursor'],d.document().characterCount()-1)))
            d.setTextCursor(cursor)
            d.folding.restore(item.get('folds',[]))
            QTimer.singleShot(0,d,lambda:d.verticalScrollBar().setValue(item['scroll']))
        return d
