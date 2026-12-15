# DataAgent

**上传业务资料，用自然语言提问，或按已有模板生成 Word 和 Excel 报告。**

DataAgent 将多份 CSV、Excel、Word 和文字 PDF 纳入同一次分析。模型按需查阅原文、确定关联方式、编写 Python 脚本。系统在隔离容器中执行代码，将结果绑定到本次数据版本，并在交付前回读生成的 Office 文件。

[本地运行](docs/RUNNING.md) · [示例任务](docs/RUNNING.md#试用工作台) · [实测数据和局限](docs/EVALUATION.md) · [工作台源码](FastAPI/frontend/src/components/DataAgent/)

## 质检表和证书表如何关联？

一份质检表用 `D-7` 标记仪器，另一份校准表用 `D7`。同一台仪器有多张证书，直接按编号合并会重复计算。若只取最新证书，又可能把八月的校准结果用到六月的检测上。

在[合成质检案例](docs/EVALUATION.md#合成质检案例)中，Agent 读取两张表和制度文件，统一设备编码，为每次检测选择当日或之前最近生效的证书。7 笔检测里有 1 笔没有适用证书，单列待核查。其余 6 笔中，5 笔合格，合格率为 **83.3%**。

| 本地实验 | 观测结果 | 适用范围 |
| --- | --- | --- |
| DeepSeek 质检分析 | 请求数 25 → 18，费用下降约 25.1% | 同一组合成资料，调整前后各一次 |
| 多源资料解析 | 8 份原件，8 张表共 10,848 行，12 段正文 | 离线流程，未衡量模型分析准确率 |
| 单槽与双槽调度 | 双槽吞吐量约为单槽的 1.88 倍 | v1.1 固定延迟 Mock，16 并发提交，5 轮 |

## 从需求到报告

~~~mermaid
flowchart TD
    A["上传资料并说明需求"] --> B["确认交付意图"]
    T["可选的 Word 或 Excel 模板"] --> C["解析模板并由用户确认"]
    C --> B
    B --> D["保存原始表格、正文和来源位置"]
    D --> E["规划模型用 CLI 查阅资料，写出 Markdown 方案"]
    E --> F{"方案审查"}
    F -->|需修订| E
    F -->|口径不明确| G["用户补充说明"]
    G --> E
    F -->|通过| H["编写和调试 Python，在新沙箱正式执行"]
    H --> I["保存本次结果及执行证据"]
    I -->|单项问题| J["在工作台查看结果"]
    I -->|模板报告| K["按模板撰写 Office 文件"]
    K --> L{"文件回读与报告审查"}
    L -->|退回修订| K
    L -->|通过| M["发布、下载和用户验收"]
~~~

- **按需读取资料。** 默认保留各表原始粒度及页码、工作表、行列位置。模型根据问题通过受限 CLI 查证规则、决定跨表关系。需要显式映射或数据清洗时，可先预览并确认。
- **按角色组织上下文。** 规划、审查、执行和撰写共享任务进度和版本索引，各自读取需要的资料。方案与修改意见一一对应，出现关键歧义时暂停并保留原件。
- **隔离代码执行。** 调试工作区与正式执行分开。AIO 沙箱只读挂载输入，限制网络、CPU、内存和运行时间。模型密钥留在 Gateway。
- **回读最终文件。** 审查模型读取生成的报告，核对需求、分析结果和表格。相同内容重复出现或修订超限时停止。关键业务数字仍需使用者复核。

## 系统架构

~~~mermaid
flowchart LR
    UI["React 工作台"] <-->|HTTP / SSE| API["FastAPI"]
    API <-->|工作流与业务快照| DB[("MySQL")]
    DB -->|Outbox| PUB["Publisher"]
    PUB --> BROKER["Redis Broker"]
    BROKER --> W["Celery Workers × 2"]
    W <-->|租约、状态与结果| DB
    W --> STREAM["Redis Streams"] --> API
    W <-->|内部 HTTP| GW["DeerFlow Gateway"]
    GW <--> CK[("SQLite Checkpoint")]
    GW <--> LLM["DeepSeek 或离线替身"]
    GW <--> BOX["Docker AIO Sandbox"]
~~~

一个 **Workflow** 表示用户的完整需求，包含多个阶段性的 **WorkflowJob**。Worker 领取工作单后才执行，涉及自主分析时通过 Gateway 发起 LangGraph **Run**。发布器和执行进程可以独立重启。运行状态不确定时先核对已有 Run，避免盲目重复提交。浏览器断线后可按事件 ID 续传，缺口由 MySQL 快照补充。

## 目录导航

~~~text
DataAgent/
├── FastAPI/                业务 API、React 工作台、数据库迁移与异步任务
├── gateway/                Gateway 启动与 Python 运行环境
├── agent/
│   ├── documents/          多格式解析、语义提取与来源定位
│   ├── cleaning/           清洗、预览与质量检查
│   ├── analysis/           分析规划、方案审查与代码执行
│   ├── reporting/          模板理解、报告撰写和回读
│   ├── sandbox_runtime/    沙箱管理与表格读取
│   ├── analysis_core/      执行预算与历史分析组件
│   ├── model_client/       模型接入、用量与请求恢复
│   ├── integration/        服务间集成与联调
│   └── operations/         进度、运行管理与评估
├── DeerFlow/               固定上游子模块
├── examples/               合成样例
└── docs/                   运行说明和评测记录
~~~

## 从哪里读代码

| 想了解的问题 | 源码入口 |
| --- | --- |
| 怎样从上传资料进入分析和报告？ | [工作流 API](FastAPI/backend/app/api/routes/workflows.py) · [交付衔接](FastAPI/backend/app/services/delivery_flow.py) |
| 怎样避免多次消费同一工作单？ | [Outbox](FastAPI/backend/app/services/outbox.py) · [工作单领取](FastAPI/backend/app/services/workflow_queue.py) · [执行租约](FastAPI/backend/app/services/execution_lease.py) |
| 模型能看到哪些数据？ | [多源快照](FastAPI/backend/app/services/source_snapshot.py) · [角色上下文](agent/business_context.py) · [版本与任务状态](agent/analysis/context_board.py) |
| 怎样从方案走到代码执行？ | [方案](agent/analysis/markdown_plan.py) · [审查](agent/analysis/direct_review.py) · [工具](agent/analysis/agent_tools.py) · [执行器](agent/analysis/runner.py) |
| 报告如何生成和修订？ | [文档工作区](agent/reporting/authored.py) · [交付流程](FastAPI/backend/app/services/report_author.py) |
| 进度如何从 Worker 到达浏览器？ | [业务事件](FastAPI/backend/app/services/workflow_progress.py) · [SSE](FastAPI/backend/app/services/progress_sse.py) · [前端重连](FastAPI/frontend/src/components/DataAgent/progress.ts) |

## 获取项目

~~~powershell
git clone --recurse-submodules https://github.com/zntj12312/DataAgent.git
Set-Location DataAgent
~~~

本仓库提供 Windows + Docker Desktop 下的[离线启动说明](docs/RUNNING.md)。离线模式用脚本化模型响应验证工程流程，不会产生模型费用。真实 DeepSeek 模式需要单独的服务端配置和费用账本。请先使用合成数据。

## 版本与来源

这是 v1.2 开发分支的公开源码快照。业务服务使用 Python 3.14，Gateway 使用 Python 3.12。部署上限按两个执行槽、一个 Gateway 和 SQLite 设计。当前工作流入口为 `POST /api/v1/workflows`。旧版固定分析任务入口已退役。

- [FastAPI](FastAPI/) 基于 [Full Stack FastAPI Template](https://github.com/fastapi/full-stack-fastapi-template) 开发，保留[上游 MIT 许可](FastAPI/LICENSE)。
- [Gateway 启动环境](gateway/) 提供独立的 Gateway 启动环境。[Agent 扩展](agent/) 包含 DataAgent 的文档解析、清洗、规划、分析执行和报告扩展。
- [DeerFlow v2.2.0](https://github.com/bytedance/deer-flow/tree/58fc5bd5b8e6ea46538e9481ba06ca2a46e14e2a) 以固定提交的 Git 子模块引入，保留其原仓库和许可证。

[运行与排障](docs/RUNNING.md) · [验证方法与已知限制](docs/EVALUATION.md)
