"""工作台共享的外观设置。保留原始 QSS，切换时不重建窗口或对话。"""
import re
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

# 同一语义的浅色值在深色下共用一个色阶。SQL 编辑器本身已有独立深色配色。
_GROUPS = {
    '151c29': 'fcfdff',
    '859ab7': '76869c',
    'c7a5ff': '753ba6',
    '99d5a4': '11734b',
    '10151e': 'f2f6fc f7f8fa f6f9fe fbfcff f8fafc f5f8fc',
    '191f2b': 'white f7faff',
    '232d3c': 'f4f5f7 f5f6f8 f2f6fb edf1f7 e8eef6 edf1f6',
    '303c50': 'e1e8f1 e5e7eb dee6f2 dfe6ef dde4ec dce5f0 dee5ee dee6f0 d9e4f5 e6ebf3 dce4ef dbe5f3',
    '42526b': 'ccd2da d4dfed d6dfed c0d5fa',
    '53637a': 'bbc9db d4d7db',
    '243b5e': 'f1f2f4 f1f3f5 e6e9ee e7eef9 e8ebef e9f1ff ebf3ff edf5ff eef5ff dbeafe deebff',
    'e6ecf6': '17233c 17191e 191b20 1e314c 202124 20344f 243754 25272b 253550 26272b 31435c 334155 343942',
    'aab8ce': '64748b 475569 58616f 60656e 717783',
    '8ab8ff': '144fba 1654d1 1850ab 1857b9 1c54ac 215dea 225bb7 2359bd 2563eb',
    '67dfba': '079768 08774c',
    '163b34': 'e6f8ef eff8f3 cbe8d7',
    'ffc072': '926200 a2571b a35b0b b96708 bf5210 c15816',
    '443222': 'fff2e8 fff5e3 fff7e9 fff8df',
    'ff92a4': 'd63245 ba3547',
    '482533': 'fff0f1 fff1f3',
    'c8abff': '7944dc',
    '332955': 'f3eeff f4efff',
}
_COLORS = {('#'+v if v!='white' else v): '#'+dark for dark,values in _GROUPS.items() for v in values.split()}
_dark = False


def is_dark():
    return _dark


def color(value):
    return _COLORS.get(value,value) if _dark else value


def style(widget,source):
    widget.theme_source = source
    if _dark:
        source = source.replace('background:#2563eb','background:#285fd8').replace('color:white','color:#ffffff')
        source = re.sub(r'#[0-9a-f]{6}\b|\bwhite\b',lambda m:color(m[0]),source)
    widget.setStyleSheet(source)


def apply_theme(root,dark):
    global _dark
    _dark = dark
    QApplication.styleHints().setColorScheme(Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light)
    for w in [root,*root.findChildren(QWidget)]:
        if hasattr(w,'theme_source'):
            style(w,w.theme_source)
        if hasattr(w,'theme_icon'):
            w.setIcon(w.theme_icon())
