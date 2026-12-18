"""仅对明确确认的命名规则写入，按批保存修改前镜像。"""
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
import fs_ai
import fs_entity
import fspaths
from csv_utils import read_dict_rows

FILES = dict(development=fs_ai.DEV_RULE_FILE,term='20-术语表.csv',manual='22-人工裁决.csv',root='23-补充词根.csv',
             entity=fs_entity.FILE,rule=fs_entity.FILE,table_exception='26-模型表名例外.csv')


def database():
    folder = Path(fs_ai.config_path()).parent
    folder.mkdir(parents=True,exist_ok=True)
    db = sqlite3.connect(folder/'assistant.sqlite')
    db.execute("CREATE TABLE IF NOT EXISTS chats(id INTEGER PRIMARY KEY,title TEXT,path TEXT,history TEXT,updated TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS changes(id INTEGER PRIMARY KEY,home TEXT,preview TEXT,created TEXT,undone INTEGER DEFAULT 0)")
    db.execute("CREATE TABLE IF NOT EXISTS backups(batch INTEGER,name TEXT,original BLOB,after_hash TEXT)")
    return db


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def preview(actions):
    home = Path(fspaths.ensure())
    result, hashes = [], {}
    topics = set()
    for a in actions:
        kind = a['target']
        p = home/FILES[kind]
        if p.resolve().parent != home.resolve():
            raise ValueError('词库路径异常')
        hashes[p.name] = digest(p)
        key = a.get('cn') or a.get('word') or a.get('abbr')
        if kind=='development':
            if fs_ai.dev_key(a) in topics:
                raise ValueError('同一范围的主题重复，请合并后再预览：'+a['topic'])
            topics.add(fs_ai.dev_key(a))
            old = fs_ai.dev_row(a,read_dict_rows(p)) if p.exists() else None
            result.append(('更新' if old else '新增')+'  '+fs_ai.describe_action(a)+
                          '\n原值  '+(old['内容'] if old else '无')+'\n新值  '+a['content'])
            continue
        if kind=='entity':
            old = next((row for row in fs_entity._rows() if row[0]==key),None)
        elif kind=='rule':
            old = next((row for row in fs_entity._rule_rows() if row['word']==key),None)
        else:
            column = dict(term='缩写',manual='中文名',root='中文词根',table_exception='中文表名')[kind]
            old = next((r for r in read_dict_rows(str(p)) if r[column].strip().casefold()==key.casefold()),None) if p.exists() else None
        result.append(('更新' if old else '新增')+'  '+fs_ai.describe_action(a)+
                      '\n原值  '+(str(old) if old else '无')+'\n新值  '+json.dumps(a,ensure_ascii=False))
    return '\n\n'.join(result), hashes


def restore(p, data):
    if data is None:
        p.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name,p)


def apply(db, actions, expected):
    home = Path(fspaths.ensure())
    if preview(actions)!=expected:
        raise ValueError('文件已变化，请重新生成预览')
    before = {home/k:(home/k).read_bytes() if h else None for k,h in expected[1].items()}
    try:
        with db:
            batch = db.execute("INSERT INTO changes(home,preview,created) VALUES(?,?,datetime('now','localtime'))",
                               (str(home),expected[0])).lastrowid
            result = fs_ai.apply_actions(actions)
            if len(result)!=len(actions) or not all(ok for ok,_ in result):
                raise ValueError(str(result))
            for p, data in before.items():
                db.execute('INSERT INTO backups VALUES(?,?,?,?)',(batch,p.name,data,digest(p)))
    except Exception:
        for p,data in before.items():
            if digest(p)!=expected[1][p.name]:
                restore(p,data)
        raise
    fs_entity.reload()
    return result


def undo(db, batch):
    home = Path(fspaths.ensure())
    rows = db.execute('SELECT name,original,after_hash FROM backups JOIN changes ON batch=id WHERE id=? AND home=? AND undone=0',
                      (batch,str(home))).fetchall()
    if not rows or any(n not in FILES.values() or digest(home/n)!=h for n,_,h in rows):
        raise ValueError('文件已有后续修改，不能覆盖。请先撤销后续操作。')
    current = {home/n:(home/n).read_bytes() for n,_,_ in rows}
    try:
        with db:
            for n,data,_ in rows:
                restore(home/n,data)
            db.execute('UPDATE changes SET undone=1 WHERE id=?',(batch,))
    except Exception:
        for p,data in current.items():
            if not p.exists() or p.read_bytes()!=data:
                restore(p,data)
        raise
    fs_entity.reload()
