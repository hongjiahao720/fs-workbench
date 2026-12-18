# FS Workbench · FS 加工处理工具

用于 Excel 模型文档的字段命名、结构体检、膨胀检查 SQL 和 Hive SQL 生成。

## Windows 用户

下载 Windows 压缩包并完整解压到个人可写目录，运行 FS-Workbench.exe。请先用副本试跑，关闭 Excel 或 WPS 中的目标文件。字段命名会写回原文件。结构体检失败会阻止 SQL 生成，点击导出后才会写出 SQL 文件。

**默认只有图书演示词库，不能用于正式命名。** 首次运行会在本地 data 目录补齐示例文件。正式使用前关闭程序，将团队授权的八份词库文件一起放入 exe 旁的 data 目录，文件名见 demo。也可将 FS_NAMER_HOME 设为包含完整词库的个人可写目录，环境变量优先。请勿多人共用同一个可写目录。

左侧文件列表支持搜索、Ctrl 或 Shift 多选和 Ctrl+A 全选。一次加入多份文件时默认选中这一批，请在加工前核对份数。右侧可筛选体检问题和命名结果，体检扣分越低越好。SQL 页支持 Ctrl+F 查找、Ctrl+滚轮缩放及自动换行。重跑前请先导出要保留的 SQL。

在「★待确认」和「缺词根」中填写后保存、关闭并再次加工。22-人工裁决.csv 和 23-补充词根.csv 保存在当前词库目录，更新时请保留。不要上传真实 FS、个人裁决、正式词库或生成的 SQL。

## 外观与 AI 助手

打开「设置 → 界面主题」选择浅色或深色，确定后立即生效并在本机记住选择。SQL 工作区和 AI 助手都支持独立复制代码块、查看处理过程、调整回答详略和思考强度。Enter 发送，Shift + Enter 换行。

基础规则和 SQL 静态检查可离线使用。AI 功能需在设置中配置自己的 API Key，默认使用 DeepSeek。请求可能包含当前 SQL、关联的 FS、对话与本地知识库内容（包括 E:\知识库 和当前词库目录）。仅在有权向所选服务发送相关数据时使用。密钥和对话存放在本机用户目录，请勿分享配置或提交到仓库。公开包不含个人密钥或正式知识库。

## 源码运行

需要 Python 3.15 和 PySide6。解压源码后在项目目录打开 PowerShell。

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install "sqlglot==28.10.1" "openpyxl>=3.1.5" "PySide6-Essentials>=6.12.1"
.\.venv\Scripts\python.exe fs_tool_gui.py
~~~

## Windows 打包

~~~powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller FS-Workbench.spec
~~~

产物位于 dist。打包时会嵌入 demo 目录中的八份词库，请只保留示例数据。协作开发请在独立分支修改，提交前检查变更文件并使用测试副本验证重复加工结果。

## 自动发布

日常推送分支不会发布。确认 main 上的代码已通过测试、demo 只含示例数据后，在干净的 main 分支执行以下命令。请将示例版本号替换为本次新版本。

~~~powershell
git pull --ff-only
git tag v0.2.1
git push origin refs/tags/v0.2.1
~~~

推送匹配 v*.*.* 的标签会触发 Windows release。工作流检查界面初始化和词库，生成并检查 Windows 包，再上传到 Releases。可在 Actions 查看运行结果。请勿重复使用已发布的标签。
