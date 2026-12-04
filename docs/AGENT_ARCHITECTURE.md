# TripWeave 目标技术栈与 Agent 架构

2026-11-28 按 `e0f8f01` 核对。TripWeave 展示 Agent 应用工程能力，SW 展示 Java 后端能力。

LangGraph 用节点和条件边协调排程、按需研究和独立校验三个 Agent。校验在硬检查后提出具体意见，排程逐项修改或解释。程序重新检查修订后的全程，复核仍有分歧时交给用户。初始选景排序、分组和推荐摘要由独立的 HTTP 流程处理。 [核心链路](CORE_FLOW.md) · [校验合同](REVIEW_NEGOTIATION.md)

## 当前技术栈

| 层 | 技术与状态 | 在 TripWeave 中的职责 |
| --- | --- | --- |
| API与业务合同 | Python 3.14、FastAPI、Pydantic，已使用 | 读取需求快照，约束地点、多个可选日期窗口与固定预约，返回行程、资料缺口或明确处理结果。 |
| Agent 编排 | LangGraph | `StateGraph` 执行预检、骨架提案、证据收集、排程与修订、独立初审及复核。地图、资料获取和硬校验由程序控制。 |
| 模型与三个角色 | DeepSeek、OpenAI 兼容 SDK、Pydantic AI Slim | 排程提出草稿和查询清单，研究从来源提取事实，校验只读审查完整方案。程序按结构化合同交接角色和证据。 |
| 地图与约束检查 | 高德 Web API、HTTPX2、Python 规则 | 地图提供地点和路线耗时。程序检查必去、固定预约、日期覆盖、交通是否赶得上、重复体验与酒店收尾等硬约束，并提示游玩时长、交通总量等目标偏离。模型决定体验取舍与灵活站点调整。 |
| 业务持久化 | SQLAlchemy Core＋SQLite，已验证；PostgreSQL已有适配 | 保存需求、选择及证据、候选、失败草稿、定向研究事实、接受版本和历史。真实PostgreSQL集成测试仍待环境。 |
| Web | 原生HTML/CSS/JS，已使用 | 分步需求、时间要求、选景、分类结果、历史与协商意见；未接受草稿可对照查看，不能作为可接受行程。 |
| 工程验证 | uv、pytest、Ruff、HTTP MockTransport、Node状态测试，已使用 | 用固定工具响应和脚本化模型输出检查角色交接、来源绑定、图路由、版本和接受门禁。模拟验证与真实供应商效果分开记录。 |

依赖锁定版本记录在 `uv.lock`。2026-11-10 的调研核对过当时环境中的 LangGraph 1.2.20。 [Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api) · [调研时的发行页](https://pypi.org/project/langgraph/1.2.20/)

## 当前角色和合同

- **排程 Agent** 读取需求、选景快照、最新草稿和必要事实。完整草稿使用 `DraftProposal`，按日修订使用 `ScopedRevision`。程序执行结构化查询、合并日期并重查全程。
- **按需研究 Agent** 从定向搜索资料中提取已知地点及指定日期的开放、最晚入场、预约入口和是否必约等字段。`ResearchReport` 引用实际取得的来源和片段，证据不足时保留未知。
- **独立校验 Agent** 读取多天草稿、需求和精简证据，输出带具体位置及依据的 `ReviewReport`。排程以 `PlannerReviewResponse` 逐项回应，复核仍有异议则展示规划分歧。最多一轮协商。
- **程序节点** 负责合同、地点身份、约束、证据绑定、预算边界和图状态。API 负责事务保存及接受门禁。

`visit_constraints`支持最多10条显式必去时间要求，每条有唯一约束ID、明确地点、至少停留时长和一个或多个日期窗口。多个窗口表示任选其一，整段停留须落在所选窗口内；`fixed=true`表示单个精确预约时段。原有单预约字段继续兼容。页面能编辑同一时段的多个可选日期，复杂已有窗口完整只读保留，不静默改写。

研究结果的`web_reported`表示来源与引用绑定检查通过，不是对现实营业、预约可得性或官方身份的保证。可用的时间字段参与候选检查；仅凭模型提取或未查到资料，不能宣布用户要求无解。初始选景仍只提供简介、人群和照片，不对所有候选逐个展开预约核验。

## 当前图的执行方式

预检通过后准备地点与路线证据，排程提交草稿和查询清单。程序执行清单，按资料是否影响当前安排决定回排程修订或继续硬校验。校验后的模型协商也复用全程检查。 [当前控制流](MULTI_AGENT_PLAN.md#已实现控制流)

纯结构化预检在地图和模型调用前发现可直接证明的矛盾，例如精确预约超过每日边界；地点解析后再次核对身份与固定安排的交通必要条件。只有已知要求确实互斥才返回用户取舍，不因为两个景点都21点入场就忽略它们可能分两天安排。

现有错误定位包含日期、站序、地点和期望/实际值。局部修订保留其他天及仍正确的安排，禁止模型超范围提交；新事实可能影响多天时提供完整最新草稿，修订后仍全量检查。程序不直接搬动或顺延灵活景点来替代模型的体验判断。

## 结果、状态与持久化

| outcome | 含义与处理 |
| --- | --- |
| `ready` | 通过当前已知合同、事实和业务检查，且新版校验认同；仍需核对未验证事项，不是订房或预约成功。 |
| `needs_information` | 当前草稿仍依赖未确认的关键事实。页面显示具体缺口，用户可在候选仍有效时补充结构化资料续跑。 |
| `needs_user_decision` | `hard_conflict` 表示已证实硬要求互斥。`review_disagreement` 表示复核仍有异议，前端展示双方意见及待处理草稿。 |
| `incomplete` | 有限尝试、共享请求预算、时限等导致本次未完成；不等于需求无解。 |
| `service_error` | 已捕获的供应商连接、权限或响应异常；和旅行要求冲突分开显示。 |

为兼容旧记录，`status`继续保留`ready/conflict`，新页面使用`outcome`及问题类别区分原因。只有真正`ready`且需求/接受版本有效的候选可接受；有新`review`字段时还须`approved`，不回填旧历史的校验结论。

图内维护草稿、问题、研究请求和事实、查询进度与协商状态。API 随规划过程保存草稿快照，终态将候选、生成事件和运行状态一起提交。用户可回看终态及其中的 `draft`、`research_facts` 和 `review`。补资料续跑从符合条件的候选读取草稿与证据，新建一次修订运行。崩溃后从任意图节点自动恢复仍待实现。

## 现有边界与后续顺序

三个角色默认 `high`，单次规划共享 600 秒。模型请求数、单次输出和候选检查次数可选设限。定向研究可按新缺口再次进入，每次进入最多一次恢复和 8 次网页搜索。同一地点、日期、字段最多实际搜索两次。 [用量与预算](USAGE_OBSERVABILITY.md) · [定向研究](RESEARCH_RECOVERY.md)

初始选景、换批和排程分别发起请求，用量快照按单次排程统计。后续优先消除无证据的交通说明，再用统一用例比较延迟、接受情况与费用。部署和中间件候选记录在项目规划中。 [项目进度与待办](PROJECT_PLAN.md)

## 当前验证范围

发布前离线回归为 519 项 Python 和 59 项前端测试通过，4 项 PostgreSQL 集成测试因缺少环境跳过。两轮真实续跑通过独立校验。其后的单轮真实续跑通过硬校验，复核对原草稿无依据的地铁耗时保持异议。现有证据覆盖固定用例，其他城市及全新行程仍需验证。 [QA 记录](evaluations/V02_QA.md)

## 开源参考（2026-11-10调研快照）


以下为2026-11-10原调研快照；Star、第三方依赖和更新记录均不是本轮重新核查的最新事实。样本覆盖高关注产品、接近本项目的 Agent 实现和规划评测，未运行第三方项目或复用其代码。

| 项目 | 技术栈与架构 | 可借鉴的设计 |
| --- | --- | --- |
| **TREK，约 15.5k Stars** | Node.js workspace 按 client、server、shared 分层。React/Vite 客户端、NestJS 服务端，MikroORM 接入 SQLite 并提供 PostgreSQL 相关依赖。行程可编辑，AI 助手和 MCP 可按部署开关。 | 行程和编辑历史由业务层持有。生成只是入口，用户可继续查看、修改和确认。适合作为产品与数据边界参考。 [仓库](https://github.com/liketrek/TREK) · [前端依赖](https://github.com/liketrek/TREK/blob/main/client/package.json) · [后端依赖](https://github.com/liketrek/TREK/blob/main/server/package.json) |
| **FloatTrip，77 Stars** | FastAPI、LangGraph、SQLite checkpoint、高德、OR-Tools CP-SAT。项目文档区分默认新规划子图与修改子图，默认运行时通过 SSE 发送进度。 | 同样面向高德地点的场景，可重点参考模型补充候选语义、程序排程与独立质量检查的职责分配。checkpoint 和事件回放的边界单独设计。 [仓库](https://github.com/shouzhuoshouzhuo/FloatTrip) · [后端依赖](https://github.com/shouzhuoshouzhuo/FloatTrip/blob/main/requirements.txt) · [运行时设计](https://github.com/shouzhuoshouzhuo/FloatTrip/blob/main/docs/agent-runtime.md) |
| **Yuntu，54 Stars** | 2026-11-10调研时观察到2026年11月有更新记录。Python/FastAPI、PostgreSQL、高德和 React/Vite。项目文档把已验证 POI 检索、空间聚类、路线可行性、文案生成和发布门禁分开。本地种子数据聚焦重庆。 | 先用真实地点和程序计算构造可执行结构，再让模型补充解释。发布前独立验证路线、地点和价格声明。 [仓库](https://github.com/Trunks820/Yuntu) · [后端依赖](https://github.com/Trunks820/Yuntu/blob/main/requirements.txt) |
| **OSU TravelPlanner，569 Stars** | ICML 2024 的评测项目。Python 仓库区分 agent、工具、数据库、输出后处理与评估。 | 固定输入和工具证据，分别测格式、业务约束和整份行程通过率。TripWeave 可用自建的中文、高德风格样本覆盖实际失败。 [仓库](https://github.com/OSU-NLP-Group/TravelPlanner) · [评估目录](https://github.com/OSU-NLP-Group/TravelPlanner/tree/main/evaluation) |



## 2026-11-14 真实验证更新

此前“未做真实双角色联调”是2026-11-13状态，现已被一次真实回流样本补充：首次因服务沙箱网络10013失败、模型0；修正启动环境后，经用户另行授权再试，同输入24.706秒、6模型/17地图/1搜索，研究返回官网常规开放等3字段，排程生成草稿，但9项业务错误未通过且额度耗尽未完成修订，outcome=incomplete。两条记录保存，均未接受。证明实际研究交接发生，不证明最终规划可行或效果稳定。细节与截图见[evaluations/V02_QA.md](evaluations/V02_QA.md)，本轮未改业务代码、未再发第三次规划。


2026-11-15补充：旧活动上限已替换为四项每日节奏指标，同景点当天分段计1、游玩分钟累计，比例分母固定；程序同步检查并返回具体日期/实际/上限，由排程Agent局部修订。每日统计随候选入SQLite。具体口径见[PROMPTS_CURRENT](PROMPTS_CURRENT.md#2026-11-15-每日节奏指标替代旧活动计数)。本次没有新增真实供应商测试。


2026-11-15 加入逐字段诊断、宽容引用匹配和单次进入研究的按因恢复。 [资料核检与恢复](RESEARCH_RECOVERY.md)


2026-11-16经用户确认：默认实验预算调整为180秒、8轮，思考强度和单次输出上限不变。轮次按SDK已进入历史的模型响应计数，工具执行本身不占模型轮次；读取工具结果继续推理会产生下一轮。HTTP尝试另行记录，不能把轮次限额当绝对费用上限。旧候选保留当时6轮/90秒快照。


2026-11-17：首稿即时落盘、清单执行/重复检测和阶段日志已接入，研究预取来源后一次提取；详见[DRAFT_FIRST_FLOW](DRAFT_FIRST_FLOW.md)。
