# 在 Windows 上运行 DataAgent

参考环境为 PowerShell 7、Git、uv、Bun 1.4.4 和 Docker Desktop 的 Linux 容器引擎。命令都从仓库根目录执行。首次启动需要访问 GitHub、Python 包源、Bun 包源及镜像仓库。

## 1. 准备依赖

使用 Git 获取子模块。GitHub 的源码 ZIP 不包含 DeerFlow 工作树。

~~~powershell
git submodule update --init --recursive
git -C DeerFlow rev-parse HEAD
docker --context desktop-linux version
.\gateway\run-gateway.ps1 -Mode Setup -Repo .\DeerFlow
~~~

应显示 DeerFlow 提交 `58fc5bd5b8e6ea46538e9481ba06ca2a46e14e2a`。Setup 校验上游锁文件并在 `gateway/.runtime/venv` 安装 Python 3.12.14 环境。FastAPI 使用 Dockerfile 中的 Python 3.14.7 与 [uv.lock](../FastAPI/uv.lock)。

## 2. 初始化离线演示

~~~powershell
.\demo.ps1 Init
.\demo.ps1 Config
.\demo.ps1 Build
~~~

- `Init` 为数据库、应用和 Gateway 生成本机随机凭据，并初始化独立的 Redis ACL。重复运行保留已有凭据。
- `Config` 只校验 Compose 配置，成功时可以没有输出。不要分享展开后的环境变量或 Compose 完整配置。
- `Build` 顺次构建解析、清洗、分析、Office 四层 AIO 镜像，再构建后端并按锁文件安装前端依赖。初次构建需要较长时间。更新相应代码后重新构建。

演示使用 `dataagent-showcase` Compose 项目、`showcase` Redis 命名空间和 `p4-showcase` Gateway 状态目录。建议从干净的 PowerShell 窗口运行，避免环境中已有的同名变量覆盖本机配置。不要与其他使用相同端口的部署同时运行。

## 3. 启动工作台

在第一个 PowerShell 窗口运行并保留 Gateway 进程。

~~~powershell
.\demo.ps1 Gateway
~~~

在第二个窗口启动 MySQL、Redis、业务 API、Publisher 以及两个单槽 Worker。启动任务会运行 Alembic 迁移。检查状态后启动前端预览。

~~~powershell
.\demo.ps1 Up
.\demo.ps1 Status
.\demo.ps1 UI
~~~

浏览器打开 [本地工作台](http://127.0.0.1:5173)，注册普通测试账号并登录。若首次拉取 MySQL 或 Redis 镜像较慢，请等待容器就绪。API 就绪检查位于 [readiness](http://127.0.0.1:18005/api/v1/utils/readiness/)，它不能替代完整的文档分析测试。

## 试用工作台

### 单项问题

1. 在「资料工作流」上传 [ops.csv](../examples/ops.csv)，选择「只回答问题」。
2. 输入“三条生产线停机时间合计多少分钟？”。
3. 核对 A、B、C 三条生产线分别为 17、30、11 分钟，合计 58 分钟。可在执行中刷新页面，查看同一工作流的进度。

这个样例与 [Chromium 用例 G](../FastAPI/frontend/tests/dataagent-p5.spec.ts) 采用相同数据。要观察补充需求流程，先用“自动判断”提交“分析一下”，再补全问题。

### 按模板交付

1. 用 Word 新建空白文档，插入一级标题 `Summary` 和二级标题 `Details`，另存为 `blank.docx`。这与[测试模板](../FastAPI/tests_redis/test_p5_browser.py)的最小布局一致。
2. 单独上传并确认模板，再将 [transactions.csv](../examples/transactions.csv) 作为数据源上传。选择「按模板生成报告」。
3. 使用用例 F 的原始需求“请按模板生成 total 报告”。检查报告是否可预览、下载、修订和采纳。两行净额之和为 203.63。

离线模型对特定用例提供预设响应，适合检查队列、沙箱和交付流程。任意行业、任意提问的语义判断需要真实模型。另有 [72 行合成零售数据](../agent/operations/fixtures/retail.csv)，用于自行探索。

## 停止与恢复

等待正在执行的工作单完成或取消，在前端窗口按 Ctrl+C，然后执行以下命令，最后在 Gateway 窗口按 Ctrl+C。

~~~powershell
.\demo.ps1 Down
~~~

普通停止保留命名卷和本地配置。再次启动只需执行第 3 步。不要删除 `FastAPI/.dataagent/`、`agent/.runtime/` 或数据卷来排查普通连接问题。它们分别包含服务凭据、运行记录或用户文件。

## 真实模型边界

[演示脚本](../demo.ps1) 固定使用离线模式。真实 DeepSeek 调用由 [Gateway 启动器](../agent/reporting/launch.py) 显式控制，需配套的私有服务凭据、模型配置、初始化过的费用账本以及付费开关。仓库不包含原作者的密钥、账本、数据库或真实业务资料。全新克隆不能仅靠填入 API Key 就运行历史付费验收。

分析阶段默认不按累计 Token 截断。调用次数、执行时间、防空转与沙箱资源限制仍然生效。仅在取得资料使用许可并明确费用约束后启用外部模型。

## 排查顺序

| 现象 | 建议检查 |
| --- | --- |
| 提示基线或锁文件不匹配 | 核对子模块提交和 `DeerFlow/backend/uv.lock`，确认使用 Git 克隆且未转换锁文件行尾 |
| Docker 无法连接 | 确认 Docker Desktop 已切换 Linux 容器，`desktop-linux` 上下文可用 |
| 工作流未受理 | 检查 `Status` 中 backend、publisher、worker、db、redis 的状态，确认使用本仓库的 Compose 配置 |
| Agent 无法连接 | 确认 18088 端口由本次 Gateway 使用，业务容器通过固定的 `host.docker.internal:18088` 访问 |
| 任务要求补充说明 | 查看当前业务问题，确认模板和需求。不要重复提交相同的远端请求 |
| 页面没有更新 | 前端预览使用构建产物。修改源码后停止预览并重新运行 `UI` |
