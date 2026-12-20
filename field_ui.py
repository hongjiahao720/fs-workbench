"""FS 工作台的模式选择、结果筛选与字段详情。"""
from html import escape
from pathlib import Path
import re

from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt
from PySide6.QtGui import QShortcut

import fs_theme as theme
from fs_ui import BLUE, GREEN, INK, MUTED, ORANGE, PURPLE, RED, Results, box, button, label


class ModeBar(W.QTabBar):
    def __init__(self):
        super().__init__()
        self.setDrawBase(False)
        self.setExpanding(False)
        for title,key,tip in (("新建模型","full","补空并体检，通过后生成 SQL"),
                              ("存量改造","modify","保留原表名和英文名，关联旧脚本"),
                              ("批量审查","audit","只读检查，不写入原件，不调用 AI")):
            i=self.addTab(title)
            self.setTabData(i,key)
            self.setTabToolTip(i,tip)
        theme.style(self,"""
            QTabBar {background:#edf1f7;border-radius:7px;}
            QTabBar::tab {padding:6px 15px;margin:3px;border:none;border-radius:5px;color:#475569;
                font-size:14px;font-weight:500;}
            QTabBar::tab:hover {background:#f7faff;}
            QTabBar::tab:selected {background:white;color:#2563eb;font-weight:bold;}
        """)

    def currentData(self):
        return self.tabData(self.currentIndex())

    def itemText(self,index):
        return self.tabText(index)


class FieldResults(Results):
    def __init__(self, host):
        super().__init__(("状态","序号","字段名称","英文名称","来源字段","依据 / 原因","AI 候选"),
                         [("全部",BLUE,"#edf5ff"),("已生成",GREEN,"#e6f8ef"),("建议",BLUE,"#edf5ff"),
                          ("已保留",BLUE,"#edf5ff"),("冲突",ORANGE,"#fff5e3"),("待确认",PURPLE,"#f3eeff"),
                          ("缺词根",RED,"#fff0f1")], [84,60,0,0,0,0,0])
        self.host = host
        self.cards = W.QFrame()
        self.cards.setObjectName("summary")
        self.cards.setFixedHeight(66)
        theme.style(self.cards,"""
            QFrame#summary {border:1px solid #dee6f2;border-radius:9px;background:white;}
            QPushButton {background:transparent;border:none;border-radius:6px;min-height:60px;
                border-bottom:2px solid transparent;padding:0;}
            QPushButton:hover {background:#f6f9fe;}
            QPushButton:checked {background:#f6f9fe;border-bottom:2px solid #2563eb;}
        """)
        line = box(self.cards,margins=(1,1,1,1),gap=2)
        self.stats = {}
        for key,title,color in (("全部","全部字段",BLUE),("已保留","已保留",INK),("已生成","本次新增",GREEN),
                                ("冲突","命名冲突",ORANGE),("待确认","待确认",PURPLE),("体检","体检扣分",MUTED)):
            card = button("",lambda _,k=key:self.filter_stat(k))
            card.setCheckable(True)
            card.setFixedHeight(62)
            group = box(card,True,(9,4,3,4),gap=0)
            caption = label(title,12,MUTED)
            value = label("—",21,color,True)
            for item in (caption,value):
                item.setAttribute(Qt.WA_TransparentForMouseEvents)
                group.addWidget(item)
            line.addWidget(card,1)
            self.stats[key]=(card,caption,value)
        self.stats["待确认"][0].setToolTip("包括缺词根，可在字段明细中单独筛选")
        self.stats["体检"][0].setToolTip("越低越好。存在阻断项或扣分达到阈值时不生成 SQL")
        for key,(btn,_,_) in self.buttons.items():
            if key!="缺词根":
                btn.hide()
        self.filter_label = label("",13,BLUE,True)
        self.bar.insertWidget(0,self.filter_label)
        self.search = W.QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("查找字段名、来源或依据")
        self.search.setMaximumWidth(280)
        self.bar.addWidget(self.search,1)
        QShortcut("Ctrl+F",self,context=Qt.WidgetWithChildrenShortcut,activated=self.search.setFocus)
        self.search.textChanged.connect(lambda:self.select(self.active))
        self.detail_button = button(" 字段详情",self.toggle_detail,"panel")
        self.bar.addWidget(self.detail_button)
        self.layout().setContentsMargins(0,6,0,0)
        self.layout().setSpacing(6)
        self.table.horizontalHeader().setMinimumSectionSize(55)
        self.table.setToolTip("单击查看字段详情，方向键切换字段")
        self.table.setSelectionMode(W.QAbstractItemView.SingleSelection)
        theme.style(self.table,"QTableWidget::item:selected {background:#e9f1ff;color:#144fba;border:0;}")
        self.table.cellClicked.connect(self.open_row)
        self.table.currentCellChanged.connect(self.refresh_detail)
        self.table.cellActivated.connect(self.open_row)
        self.detail = W.QFrame()
        self.detail.setObjectName("fields")
        theme.style(self.detail,"QFrame#fields {background:white;border:1px solid #dee6f2;border-radius:7px;}")
        self.detail.setMinimumWidth(215)
        self.detail.setMaximumWidth(380)
        panel = box(self.detail,True,(10,4,10,9),gap=4)
        head = box(None)
        head.addWidget(label("字段详情",14,INK,True))
        head.addStretch()
        close = button("",self.close_detail,"close",True)
        close.setToolTip("收起字段详情")
        head.addWidget(close)
        panel.addLayout(head)
        self.info = W.QTextBrowser()
        self.info.setReadOnly(True)
        self.info.setMinimumWidth(0)
        self.info.setOpenLinks(False)
        self.info.setMinimumHeight(40)
        panel.addWidget(self.info,1)
        self.goto = button("在关联 SQL 中定位",self.locate,"terminal")
        panel.addWidget(self.goto)
        nav = box(None,gap=4)
        for title,offset in (("上一项",-1),("下一项",1)):
            nav.addWidget(button(title,lambda _,d=offset:self.step(d),flat=True))
        panel.addLayout(nav)
        self.close_detail()

    def update_summary(self,naming,st):
        details = naming.get("details",[])
        self.new_key = "建议" if naming and not naming.get("out_path") else "已生成"
        self.stats["已生成"][1].setText("命名建议" if self.new_key=="建议" else "本次新增")
        counts = {"全部":naming.get("n",st.get("field_count")), "体检":st.get("score")}
        for key in ("已保留","已生成","冲突","待确认"):
            counts[key] = sum(self.matches(r,self.new_key if key=="已生成" else key)
                              for r in details) if naming else None
        for key,(card,caption,value) in self.stats.items():
            value.setText(str(counts[key]) if counts[key] is not None else "—")
            card.setAccessibleName(caption.text()+" "+value.text())
        color = GREEN if st.get("passed") else RED if st else MUTED
        theme.style(self.stats["体检"][2],f"font-size:21px;font-weight:bold;color:{color};")

    def tab_changed(self):
        tab = self.host.tabs.currentWidget()
        if tab is not self:
            self.close_detail()
        for key,(card,_,_) in self.stats.items():
            active = "已生成" if self.active=="建议" else "待确认" if self.active=="缺词根" else self.active
            card.setChecked((tab is self and key==active) or (tab is self.host.issues and key=="体检"))

    def filter_stat(self,key):
        if key=="体检":
            self.host.tabs.setCurrentWidget(self.host.issues)
            self.host.issues.select("全部")
        else:
            self.host.tabs.setCurrentWidget(self)
            self.search.clear()
            self.select(self.new_key if key=="已生成" else key)
        self.tab_changed()

    def load(self,naming,error,reset,audit):
        rows = []
        for detail,info in zip(naming.get("details",[]),naming.get("field_info",[]),strict=True):
            source = ".".join(str(v) for v in (info["src"],info["srcf"]) if v)
            rows.append((*detail[:4],source,*detail[4:],info))
        if reset:
            self.search.clear()
        self.buttons["缺词根"][0].setVisible(any(r[0]=="缺词根" for r in rows))
        self.update_rows(rows,error or ("请先运行只读审查，预览命名结果" if audit else
                                       "尚未执行字段命名。可在「单步执行」中选择字段命名。"),reset)

    @staticmethod
    def matches(row,key):
        return key=="全部" or row[0]==key or (key=="待确认" and row[0]=="缺词根")

    def filtered(self,key):
        query = self.search.text().strip().casefold()
        self.metadata = []
        displayed = []
        for row in self.rows:
            if self.matches(row,key) and (not query or any(query in str(x).casefold() for x in row[:-1])):
                self.metadata.append(row[-1])
                displayed.append(row[:-1])
        return displayed

    def select(self,key):
        self.close_detail()
        super().select(key)
        self.detail_button.setEnabled(bool(self.visible_rows))
        self.filter_label.setText(f"{key}  ·  {len(self.visible_rows)} 个字段")
        self.tab_changed()

    def toggle_detail(self):
        if self.detail.isHidden():
            self.open_row(max(0,self.table.currentRow()))
        else:
            self.close_detail()

    def close_detail(self):
        self.detail.hide()
        self.table.setColumnHidden(5,False)
        self.adapt_columns()
        self.detail_button.setText(" 字段详情")

    def open_row(self,row):
        if 0<=row<len(self.visible_rows):
            self.table.setCurrentCell(row,0)
            self.table.setColumnHidden(5,True)
            self.detail.show()
            self.adapt_columns()
            self.detail_button.setText(" 收起详情")
            self.refresh_detail()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.adapt_columns()

    def adapt_columns(self):
        compact = not self.detail.isHidden() and self.width()<555
        self.table.setColumnHidden(4,compact)
        self.table.setColumnHidden(6,compact or not any(r[6] for r in self.rows))

    def step(self,offset):
        self.open_row((self.table.currentRow()+offset)%len(self.visible_rows))

    def refresh_detail(self):
        i=self.table.currentRow()
        if i<0 or self.detail.isHidden():
            return
        status,no,cn,en,_,reason,ai = self.visible_rows[i]
        info = self.metadata[i]
        fg = theme.color(self.buttons[status][1])
        bg = theme.color(self.buttons[status][2])
        muted = theme.color(MUTED)
        def safe(value):
            return escape(str(value or "—")).replace("\n","<br>")
        def section(title,value):
            return f'<p style="color:{muted};margin-bottom:4px">{title}</p><div>{safe(value)}</div>'
        reason_title = "冲突原因 · 已保留原名" if status=="冲突" else "命名依据"
        self.info.setHtml(
            f'<div style="font-size:16px;font-weight:600">{safe(cn)}</div>'
            f'<p style="color:{fg};margin:4px 0">{status}　{safe(en)}</p>'
            f'<p style="color:{muted}">Excel 第 {info["xl_row"]} 行　·　序号 {safe(no)}</p>'
            f'<table width="100%" bgcolor="{bg}" cellpadding="8" cellspacing="0"><tr><td>'
            f'<b style="color:{fg}">{reason_title}</b><br>{safe(reason)}</td></tr></table>'
            + section("数据类型",info["dtype"] or info["type"])
            + section("来源表",info["src"]) + section("来源字段",info["srcf"])
            + (section("AI 候选",ai) if ai else ""))
        self.goto.setEnabled(bool(en) and self.host.mode.currentData()!="audit")

    def locate(self):
        path = self.host.path
        if self.host.batch or not path or self.host.mode.currentData()=="audit":
            return
        if not self.host.current_result():
            return
        row=self.table.currentRow()
        if row<0 or self.detail.isHidden():
            return
        name = self.visible_rows[row][3]
        studio = self.host.studio
        version = self.host.files[path].get("version")
        target = Path(path).resolve()
        for i in sorted(range(studio.tabs.count()),key=lambda i:i!=studio.tabs.currentIndex()):
            doc=studio.tabs.widget(i)
            if not doc or not doc.context or Path(doc.context[0]).resolve()!=target or doc.context[1]!=version:
                continue
            m = re.search(r"(?<!\w)"+re.escape(name)+r"(?!\w)",doc.toPlainText(),re.I)
            if m:
                studio.tabs.setCurrentWidget(doc)
                self.host.pages.setCurrentWidget(studio)
                studio.locate(doc.toPlainText().count("\n",0,m.start())+1)
                return
        self.host.feedback("未在同版本关联脚本中找到该英文名。请先关联原 SQL，或将生成的 SQL 送到工作区。")
