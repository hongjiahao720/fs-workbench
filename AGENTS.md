# FS Workbench 跨电脑更新与自检

本仓库提供通用源码及演示词库。公司电脑的知识库、正式词库、个人裁决、业务文件和 AI 配置保留在本机。更新前先保存脚本并正常退出旧版。

## 给 Codex 的更新流程

1. 确认目标为 `https://github.com/hongjiahao720/fs-workbench.git` 的 `main` 分支。首次使用可在可写目录执行以下命令。如果已有其他版本或本地改动，请选一个空闲的新目录并排检出，保留原目录。

~~~powershell
git clone --branch main https://github.com/hongjiahao720/fs-workbench.git fs-workbench
Set-Location fs-workbench
~~~

2. 后续在已检出的仓库先运行 `git status --short --branch` 和 `git remote get-url origin`。确认仓库、分支正确且工作树干净后再快进。遇到分叉、冲突或远端地址不一致时，保留已有改动，说明差异。不要用强制重置或清空目录的方式更新。

~~~powershell
git fetch origin main
git merge --ff-only origin/main
git rev-parse HEAD
git rev-parse origin/main
~~~

3. 核对以上提交号一致。在仓库根目录使用 Python 3.15 和项目虚拟环境。已有满足要求的环境可直接复用。首次创建或依赖发生变化时，按 `pyproject.toml` 从公司允许的软件源安装依赖。

~~~powershell
py -3.15 -m venv .venv
.\.venv\Scripts\python.exe -m pip install "sqlglot==28.10.1" "openpyxl>=3.1.5" "PySide6-Essentials>=6.12.1"
.\.venv\Scripts\python.exe -B -X utf8 check_workspace.py
~~~

4. 自检默认仅使用临时演示词库、配置和隐藏窗口，核对四个页面、三种模式和单份 FS 存量改造入口。正式使用前另行核对本机资料。以下示例在当前 PowerShell 会话生效。已有有效设置时沿用原值，勿把示例路径写进系统配置。

~~~powershell
$env:FS_KB_ROOT = 'D:\团队资料\知识库'
.\.venv\Scripts\python.exe -B -X utf8 check_workspace.py --local
~~~

- `FS_KB_ROOT` 指向含 `INDEX.md` 的知识库根目录。默认使用其中 `20-命名` 的八份词库。若词库单独存放，在同一会话另外设置 `$env:FS_NAMER_HOME` 指向完整的词库目录。该变量优先级最高。指定目录缺文件时，自检会报错，不会写入演示文件。
- 未指定以上变量时，程序沿用本机 `data` 与原 `E:\知识库\20-命名` 的查找顺序。无现成词库时，只在默认空目录初始化演示文件。有多份资料时显式指定路径，避免误用旧版演示数据。
- `--local` 使用临时应用配置，只读检查显式选择的本机资料。通过表示目录及关键文件可读取，具体业务口径仍需核对。若正式词库尚未就绪，可先在独立环境体验演示版，勿加工真实文件。

5. 存量改造只需 ECM 下载的当前 FS、中台现有 SQL 和手动提供的 DDL。不要索要旧版 FS。通过源码自检后，在同一会话从最新源码启动，旧的 EXE 和桌面快捷方式不会随 Git 自动更新。需要重新打包时参照 [README](README.md)，不要把公司资料加入安装包。

~~~powershell
.\.venv\Scripts\pythonw.exe .\fs_tool_gui.py
~~~

6. 报告当前分支、提交号、自检结果、实际启动入口与资料模式。例行更新无需推送、打标签、调用远端 AI 或访问业务平台。回归测试使用临时样例，测试文件独立运行。不要上传本机配置、草稿、知识库、真实 FS 或 SQL。
