# 验证方法与适用范围

这里区分三类证据。公开副本的检查验证打包完整性，开发时的真实模型案例反映一次具体业务表现，历史调度实验只衡量固定负载下的系统行为。

## 合成质检案例

输入由检测表、校准证书表和质检制度组成。检测表中一行代表一笔检测，同一张证书可以用于多笔检测。模型需要依据制度确定时间约束，处理设备编码格式差异，并区分未匹配记录与不合格记录。

| 检测单 | 仪器 | 检测日 | 原始读数 | 适用证书 | 修正读数 | 判定 |
| --- | --- | --- | ---: | --- | ---: | --- |
| X01 | D-7 | 2026-06-02 | 101 | C01 | 100 | 合格 |
| X02 | D-7 | 2026-06-09 | 109 | C01 | 108 | 不合格 |
| X03 | D-7 | 2026-06-18 | 107 | C02 | 103 | 合格 |
| X04 | D-8 | 2026-06-05 | 103 | C03 | 105 | 合格 |
| X05 | D-8 | 2026-06-10 | 95 | C03 | 97 | 合格 |
| X06 | D-9 | 2026-06-08 | 100 | 无 | — | 待核查 |
| X07 | D-8 | 2026-06-24 | 104 | C04 | 99 | 合格 |

每次检测使用当日或之前最近生效的证书。修正读数为原始读数减去证书偏差，95 至 105 含两端为合格。X06 的首张证书在 6 月 12 日生效，因此不能用于 6 月 8 日的检测。无适用证书的记录不纳入合格率分母。

| 同一任务，前后各一次 | 调整前 | 调整后 |
| --- | ---: | ---: |
| DeepSeek 请求数 | 25 | 18 |
| 已确认费用（元） | 0.261303 | 0.195698 |

调整后由规划模型通过 CLI 按需要查阅证据，省去独立的行业识别与全量关系提案。事后测试对照显示 7 笔逐条结果一致。模型摘要把 6 笔有证书的检测写成了证书数，实际只涉及 4 张不同证书。这个差异说明表头、统计对象和分母也需要复核。

这是单个合成案例。不同模型版本、缓存命中和业务资料都会影响费用。上述对照在测试侧完成，正式产品没有对所有结论进行独立复算的保证。原始费用账本、模型会话和运行目录未公开。

## 多源资料与工作流

历史离线集成使用 8 份合成办公资料，覆盖 8 张表、10,848 行和 12 段正文。测试检查了自动建立资料版本、刷新后继续查看任务、异常回收和 5 项篡改拒绝。此处的行数统计所有表。为兼容 CSV 存储，工作台的数据集行数仅代表首张非空表。

- [多源样例与核对脚本](../FastAPI/tests_redis/enterprise_retail/)包含开发时的生成器和专项工具。部分脚本需要单独准备的本机测试环境、容器或历史回执。
- [浏览器流程](../FastAPI/frontend/tests/dataagent-p5.spec.ts)覆盖上传、模板确认、重新连接、补充需求与下载。两份最小输入见[试用工作台](RUNNING.md#试用工作台)。

## 历史调度对照

v1.1 的 MockAgent 使用固定延迟。在相同资源配置下，每轮同时提交 16 个任务，各做 5 轮。两组各受理并完成 80 项，未把被拒绝的请求重试为成功。

| 执行槽 | 成功 / 提交 | 吞吐量（任务/秒） | 排队时间中位数 | 端到端中位数 |
| --- | ---: | ---: | ---: | ---: |
| 单槽 | 80 / 80 | 0.96 | 6.798 秒 | 8.758 秒 |
| 双槽 | 80 / 80 | 1.81 | 2.910 秒 | 4.870 秒 |

执行槽数限制真实活动任务，提交并发数描述同时到达的请求数。两者不能互换。这次对照没有衡量 DeepSeek 的推理速度，也没有验证 v1.2 在生产流量下的吞吐量。[历史实验代码](../FastAPI/tests_redis/test_r6_benchmark.py)需要当时的固定任务接口，当前工作流已改用 `/workflows`。

## 公开副本检查

使用本机已有的 Python 3.14 和 3.12 环境，针对整理后的源码运行以下测试。FastAPI 通过 52 项，Agent 通过 4 项，另有 1 项需要真实 AIO 镜像的测试跳过。新演示配置已校验，发布时 Docker Desktop 未运行，没有重建全部镜像或重跑浏览器与付费模型。

以下命令从仓库根目录在独立 PowerShell 窗口执行。先完成[Gateway 环境准备](RUNNING.md)。测试使用临时配置和不可连接的数据库地址。

~~~powershell
$env:DATAAGENT_TEST_CLI_IMAGE = $null
$env:DATAAGENT_P3_DEEPSEEK = '0'
$env:PYTHONPATH = "$PWD\DeerFlow\backend;$PWD\gateway"
Push-Location agent
..\gateway\.runtime\venv\Scripts\python.exe -B -m unittest documents.tests.test_discovery analysis.tests.test_source_planning
Pop-Location

Push-Location FastAPI
uv sync --locked --package app --python 3.14.7 --group dev
$env:PYTHONPATH = (Resolve-Path backend).Path
$env:PROJECT_NAME = 'Offline'
$env:SECRET_KEY = [guid]::NewGuid().ToString('N')
$env:FIRST_SUPERUSER = 'test@example.org'
$env:FIRST_SUPERUSER_PASSWORD = [guid]::NewGuid().ToString('N')
$env:DATABASE_URL = 'mysql+pymysql://offline:nodb@127.0.0.1:1/offline'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests_redis/test_source_discovery.py tests_redis/test_report_coverage.py tests_redis/test_report_sources.py
Pop-Location
~~~

## 版本和限制

| 组成 | 整理前的提交 |
| --- | --- |
| FastAPI | `9e0d31c9418a6f030cc93c09854c66a57ccb7271` |
| agent | `f6039413cf67d858c1b742de883b906b72b6f900` |
| DeerFlow | `58fc5bd5b8e6ea46538e9481ba06ca2a46e14e2a` |

这里的提交号用于标明来源。公开仓库有独立提交历史，保留业务代码、测试和依赖锁，调整了本机路径与演示入口。没有迁移私有运行数据、旧版发布标签、内部笔记或上游模板的自动发布流程。

- 支持文字 PDF。扫描件需要另行 OCR，复杂 Office 排版仍需人工核查。
- 只推荐单 Gateway、SQLite、两个执行槽。四槽实验曾遇到 AIO 回收失败。Redis 是单实例。
- 旧版固定分析工具与测试仍有历史代码，当前自主分析入口不使用这些工具。旧版 Redis 速率限制未接入新版工作流提交入口。
- 已部署的工作流支持资料版本和执行记录关联，尚未为每个数字提供到原始行的自动追溯。模板审查通过不等于所有业务结论都正确。
