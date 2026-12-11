# 结构化数据本体（data_ontology）

独立的 bounded context：从数据库/文件型数据源自动构建「Term（业务概念）→ 属性映射 → 关系（可执行 join）→ 指标」，写入 `data_*` / `sem_*` 表。

## 隔离边界

- 只写 `data_sources`、`data_catalog_*`、`sem_terms`、`sem_column_attributes`、`sem_relationships`、`sem_metrics`、`sem_table_terms`、`data_compile_runs`、`data_review_items`、`data_ontology_versions`、`data_outbox_events`、`data_query_history`；
- 不读写文档本体的 `entities / relations / ontology_versions / publications`；
- 开关 `DATA_ONTOLOGY_ENABLED=true` 才注册可用（默认关闭，关闭时接口 404）；
- 预留结合接缝：`sem_terms.class_id`（恒 NULL）、`concept_uri`、`mapping-bundle.v1`、`data_outbox_events`。

## 使用流程

1. 进入 **工具 → 数据本体**；
2. 点「新建项目」创建数据本体项目（或选择已有项目）；
3. 选择数据源：
   - **接入 SQLite / 文件**：上传 `.sqlite/.db/.sqlite3`（也兼容 CSV/XLSX，内部转 SQLite）；
   - **接入 MySQL（只读）**：填 host/port/user/password/database；
   - **接入 PostgreSQL（只读）**：填 host/port/user/password/database[/schema]（只读事务 + `statement_timeout=60s`）；
4. 自动扫描（目录/画像/PII/列描述）；
5. 点「编译语义层」（异步任务 + 轮询）；
6. 查看 目录 / 语义 / 家族 / 关系 / 指标 / 审核 / 图谱，导出或导入映射包。

### 「我的项目」里的新建分支（2026-12-11）

`/my-projects` → 新建项目 → 构建方式选 **使用结构化数据构建**：填项目名 → 下一步配置数据源
（表格文件 / SQLite，或 MySQL / PostgreSQL）→ 点「开始构建」就地展示**进度条 + 9 个大阶段时间线**
（与项目详情页同一个 `StageProgress`；点开某段能看到该段的子步骤、条数与产出明细，表清单、
术语名单、关系样例、指标名…）；构建完成后可直接
跳到 **查看图谱 / 查看本体 / 去问答**。这条分支只调用 `data_ontology` 的接口，文档本体流程不受影响。

## 问答链路（qa.py，对齐 auto-ontology）

`POST /projects/{id}/ask` → `{question, source_id?, max_rows?}`，返回
`{answer, sql, steps[], columns, rows, row_count, elapsed_ms, timings, dialect, terms[]}`。

**为什么还有一个 `/ask/jobs`**：整条链路要串 2–3 次 LLM 调用（选表 / 写 SQL / 成文），
单次 5–25 秒，同步等就是一个转圈 30 秒。前端因此改走
`POST /projects/{id}/ask/jobs`（立刻返回 `job_id`）+
`GET /projects/{id}/ask/jobs/{job_id}`（轮询 `steps` 与 `elapsed_ms`），
界面上能一边显示已完成步骤与耗时、一边等结果。两个同步接口保留给脚本与 smoke 测试。

1. **解析业务术语**：项目内已编译数据源里做 Term/属性/指标召回（Milvus 向量 + 名字包含匹配），
   再让 LLM 从候选目录里挑出真正需要的 Term；目录很小（≤12 张表）时不调 LLM 选表、
   直接把全量交给下一步（省一跳 8–20 秒，且小库「全给」比「只给召回命中的」更准：
   只给订单表会导致城市/品类条件被丢掉）。目录更大时把所有表列进提示词（长尾表只给列名）；
   选表后再**补一跳邻居维表**（仅小目录），保证问句里的城市/品类等条件能落到表上；
2. **拼接连接路径**：在 `sem_relationships`（`use_in_join_paths=true`）**加上目录里声明的全部外键**上
   求连接必选表的生成树，缺表自动补中间表，产出带别名的 JOIN 骨架
   （`FROM ... AS t1 JOIN ... ON t2."x" = t1."y"`）。同一对表有多条外键时优先「与目标主键同名」的那条
   （`Invoices.CustomerID → Customers.CustomerID` 优先于 `BillToCustomerID`）——选错这条，
   销售额会差 4 倍（WWI 实测 588.80 / 3 行 vs 147.20 / 1 行）；
3. **生成 SQL**：LLM 只能使用骨架里的表/别名/列，方言引用由连接器 `quote_column`/`qualify` 决定；
   提示词要求把问句里的**每个限定条件**都落成谓词，并在 `filters` 里回报它用了哪一列；
   代码再核对一遍「说了的列必须在 SQL 里出现」，漏了就带反馈重写一次。
   输出经静态校验（单条 `SELECT`/`WITH`、无写词、字面量里的业务词不误杀），不合格要求重写一次；
4. **校验过滤值**：把 SQL 里的文本字面量拿去真实数据核对，片段/大小写不匹配时自动改写为库里的写法，
   找不到则记 `warn` 并在答案里说明；
5. **执行查询**：只读连接器执行（PostgreSQL 走 `execute_readonly`），无 `LIMIT` 时补上限；
6. **组织答案**：LLM 按**提问语言**成文（中文问题→中文答案），失败时用确定性兜底文案；
   查询写入 `data_query_history`，成为后续 `source=history` 指标的原料。

### 速度与精度的取舍（2026-12-11 实测）

| 环节 | 做法 | 效果 |
| --- | --- | --- |
| 思考模式 | 选表、成文两跳**关闭思考**（`build_project_llm(fast=True)`）；写 SQL 那跳**保留思考** | 关掉思考 SQL 快 5 倍，但多条件/多跳问题会丢条件或走错连接（WWI 588.80 → 空结果 / 2294 万），所以 SQL 不关 |
| 小目录写 SQL | ≤12 张表时整库进提示词，且写 SQL 也用关思考的模型 | 中文库（4 表）整链 21–47 秒 → **5–6 秒**，答案一致 |
| 选表 LLM | ≤12 张表跳过（召回已足够），只需 0.1 ms | 省一跳 |
| 向量召回 | ≤12 张表跳过（~2 秒的 embedding 调用） | 省一跳 |
| 前端 | 轮询 job 的完成步骤 + 已耗时 | 30 秒的长查询不再像卡死 |

`steps[]` 每一步带 `ms`，响应顶层还有 `timings{plan_ms, sql_ms, validate_ms, exec_ms, answer_ms, total_ms}`，
便于判断"哪一步慢"。`GET /projects/{id}/status` 返回该项目的数据源/术语/关系/指标数量与最近一次构建状态，
`/qa` 用它决定是否显示「问答链路：数据本体 / 文档知识库」切换（没有数据本体时该切换不渲染）。

## 编译流程（对齐 auto-ontology）

1. **目录摄取**：表/列/类型/主键/声明外键/行数；文件型（SQLite）与 **MySQL 只读**两种数据源；
2. **列画像 + PII**（确定性）：1000 行采样、唯一性（≥95%）、distinct 比例、Top-5、日期格式；PII 列（邮箱/电话/证件/银行卡/账号）**不采样、不进 SELECT**；可选 LLM 生成列描述；
3. **单表语义**：LLM 产 Term + 属性（FK 列不进入属性）；复合主键且全列为键的表识别为 junction，不建 Term；
4. **向量索引（Term / 属性 / 表主键）**：写 Milvus 集合 `data_ontology_semantic`，供关系解析做候选召回。**必须在关系解析之前建好**，否则同一次编译召回不到任何候选；Milvus 不可达时自动降级为 no-op；
5. **跨表关系**：声明外键直通；否则名字/表名候选 → 值包含（200 上限时全列复核）→ join 真出行；弱命名外键再由 LLM 选目标（仍须值包含 + join 确认）；向量召回命中并确认的关系记 `method=vector_confirmed` 并留 `vector_distance`；同表对多条关系时选一条默认连接；
6. **家族/扩展表**：同 schema 带前缀的副本按列 Jaccard + 镜像外键边归为 Term 家族（跨家族不互相连边）；`DETAILS/DIM/EXT` 类明细表在语义外键**之前**按值包含 + join 判定为扩展表（`method=extension_key`）；
7. **收尾**：未连上目标的 FK 列挂回 Term；LLM 补齐 ColumnAttribute 描述；
8. **指标**：LLM 按表结构提议（禁 GROUP BY/窗口函数）→ 纯键桥表出结构型指标（`source=bridgeTable`）→ 查询历史出 SQL 指标（`source=history`）；指标重名只丢那一条（SAVEPOINT），不会把整轮编译打成 failed；
9. **指标向量**：指标入库后补写 Milvus（`metric_vectors` 阶段）；
10. **版本/映射包**：生成 `data_ontology_versions` 与 `mapping-bundle.v1`（含 families）。

编译失败时保留已完成阶段与 `stats`，前端能直接看出卡在哪一步。
`stages` 里每个阶段带 `state`：`pending / running / done / skipped`（未开指标的编译把指标阶段标 `skipped`），
所以前端进度条可以「正在跑哪一步」而不是只显示已完成数。每个阶段还带 `finished_at` 与 `ms`
（该段实际用时，上一段结束到这一段结束——阶段严格串行，直接相减即可），前端时间线与
「构建汇总」的每段用时都取这个字段；旧运行没有 `ms`，前端回落成「N 项结果」而不编造耗时。

**数据源副本存放位置**：默认 `<cwd>/data_ontology_store/<project_id>/`（可用 `DATA_ONTOLOGY_STORE_DIR` 覆盖）。
不要放进 `uploads/` 或 `temp/`——`core.config.start_periodic_cleanup` 会按目录大小删最旧文件，
放进去的 SQLite 会在编译中途被当垃圾清掉（2026-12-11 实测）。

## 互操作（interchange.py）

| 方向 | 接口 | 格式 |
|---|---|---|
| 导出 | `GET /projects/{id}/export/model` | `data-ontology-model.v1` YAML：目录 + Term/属性 + 关系 + 指标 + 家族 |
| 导出 | `GET /projects/{id}/export/ossie` | Apache Ossie 风格单文件 YAML：`ontology`（class/data_property/object_property）+ `mapping`（entities/relations） |
| 导出 | `GET /projects/{id}/export/r2rml` | R2RML Turtle：Term→Class，属性→列，关系→RefObjectMap（`joinCondition` 挂在 RefObjectMap 上） |
| 导入 | `POST /projects/{id}/import` | body `{format: model\|ossie\|r2rml, content}`，**只补不删**：按名字/triple 匹配，缺的补上，冲突计数跳过 |

导入返回 `relationships_created / relationships_skipped / metrics_created / metrics_skipped / terms_matched / unmatched_tables / unmatched_targets`。
`model` 与 `ossie` 文档靠 `version` 字段自动识别；`r2rml` 用 rdflib 解析 triples map + joinCondition。

## API（前缀 `/api/data-ontology`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/projects/{id}/sources` | 数据源列表 |
| POST | `/projects/{id}/sources/upload` | 接入 SQLite 文件（也兼容 CSV/XLSX 转换） |
| POST | `/projects/{id}/sources/db` | 接入库型只读源（`dialect=mysql\|postgres`，凭证 AES 加密） |
| GET | `/projects/{id}/status` | 该项目是否已有数据本体（数据源/术语/关系/指标 + 最近构建状态） |
| POST | `/projects/{id}/ask` | 结构化问答（术语→连接→SQL→核对→执行→成文），同步返回 |
| POST | `/projects/{id}/ask/jobs` | 同上，但后台线程跑，立刻返回 `job_id`（前端走这个） |
| GET | `/projects/{id}/ask/jobs/{job_id}` | 问答进度：`running` 时给已完成 `steps`，`done` 时带完整结果 |
| POST | `/sources/{id}/scan` | 目录抽取 + 画像（幂等） |
| GET | `/sources/{id}/catalog` | 目录树（表/列/画像） |
| POST | `/sources/{id}/compile?run_metrics=&async=` | 语义编译（`async=true` 走 Celery） |
| GET | `/runs/{run_id}`、`/sources/{id}/runs/latest` | 编译运行（`stages` / `stats` / `error`） |
| GET | `/tasks/{task_id}` | 异步编译任务状态 |
| POST | `/sources/{id}/reset` | 清空该源语义层（保留目录） |
| DELETE | `/sources/{id}` | 删除数据源，连带清掉它的目录、Term/属性、关系、指标、运行记录、查询历史、家族（不留孤儿） |
| GET | `/projects/{id}/terms?source_id=` | Term + 属性（含 `source_name`，同名 Term 可区分） |
| GET | `/projects/{id}/graph?source_id=` | 语义图谱（table/term/attribute/metric/family 节点 + 边） |
| GET | `/projects/{id}/families?source_id=` | Term 家族（前缀副本） |
| GET | `/projects/{id}/relationships?source_id=` | 关系（含 `method` / `containment` / `vector_distance` / `use_in_join_paths`） |
| GET | `/projects/{id}/metrics?source_id=` | 指标（按 `source_id` 归属，历史/桥表指标也在内） |
| POST | `/sources/{id}/query-history`、GET `/projects/{id}/query-history` | 查询历史（历史 SQL 指标的来源） |
| GET | `/projects/{id}/mapping-bundle?source_id=` | 映射包 |
| GET | `/projects/{id}/versions` | 版本 |
| GET | `/projects/{id}/reviews` | 审核队列（`data_review_items`） |
| POST | `/projects/{id}/reviews/{item_id}/decide` | 通过/拒绝（approve/reject） |
| GET | `/projects/{id}/export/model`、`/export/ossie`、`/export/r2rml` | 三种导出 |
| POST | `/projects/{id}/import` | 三种导入（只补不删） |

## 前端

**项目详情页**（`/projects/:id`）：项目接过结构化数据源时，本页直接展示「数据本体」板块，
版式与文档本体的「本体构建」一致——**上面构建过程，下面构建结果**（2026-12-11 重排）：

- **构建过程**：一行说明（任务号 / 状态 / 完成时间，数据源与方言已在卡片标题上，不再重复），
  然后是**与文档本体同款的构建面板**：百分比 + 进度条 → 「本次构建用时 / 已完成 N/M 个大阶段」
  → **9 个大阶段时间线** → 单一详情区。
  15 个执行阶段按「一件事」聚成 9 个大阶段（`phases.ts` 的 `PHASES`）：

  | 大阶段 | 包含的后端阶段 |
  |---|---|
  | 读取结构 | `catalog` |
  | 识别连接 | `junction`、`extensions` |
  | 生成术语 | `terms` |
  | 语义索引 | `vectors`、`metric_vectors` |
  | 术语家族 | `families` |
  | 推导关系 | `relationships`、`default_joins`、`unmatched_fk` |
  | 生成指标 | `metrics`、`bridge_metrics`、`history_metrics` |
  | 属性说明 | `attribute_descriptions` |
  | 本体存储 | `snapshot` |

  详情区两种形态：默认「构建汇总」——每格一个大阶段，右侧是**该段用时**（`_run_stage` 记录的 `ms`，
  不足 1 秒显示 `<1s`）；旧运行没有 `ms` 时依次回落成「N 项」/「v版本号」/「0 项」，不编造耗时。
  点某个大阶段换成「该阶段明细」（`stageDetails.tsx`）：先一行可读数字（如「数据表 4 张 · 字段 19 列 ·
  数据行 3,273 行」），再列 6 条产出（表名 / 术语 / 关系 / 指标 / 索引条目），超出部分点
  「查看全部 N 条」开带搜索的抽屉。后端 `details` 因此改成结构化、可读的键
  （`tables`/`columns`/`rows`/`samples`/`by_method`/`by_kind`/`by_source`/`found`/`reason`），
  不再把 `row_counts`、`methods` 这类原始键名直接甩给前端；旧运行的旧键名走兜底文本。
  0 结果时给一句原因（「已检查 4 张表，没有发现所有列都是外键的中间表」「这 4 张表上次已经生成过术语，
  本次直接复用」…），而不是让人以为坏了；增量构建产生的 0 不再显示成「0 项」。
- **构建结果**：构建跑完之后出现，四格统计——类（业务术语）/ 属性 / 关系 / 指标，与文档本体的
  「本体构建结果」同源视觉（渐变纸 + 柔光 + 发丝线分列）。点格子开抽屉看完整分页表
  （术语含属性、属性含源字段、关系含方式与 join 验证、指标含口径 SQL）；右上「查看图谱」跳
  `/projects/{id}/result?tab=graph`。
- **图谱页**：`/projects/:id/result?tab=graph` 属于同一个 URL——文档项目走文档图谱，结构化项目走
  `StructuredResultPage`（`BuildResultPage` 先探 `/projects/{id}/status`，`ready` 就切过去）。
  2026-12-11 起与文档图谱**同一套骨架**（此前是独立的一屏筛选器，两边"查看"长得不一样）：
  深色台面 → 左栏 360px 信息面板（项目身份 + 结构概览 类/属性/关系/指标 + 图例点选隐藏 + 怎么读这张图）
  → 右侧 `D3ForceGraph`（深色主题、顶部搜索/节点边计数/节点间距）→ 点节点开 **`节点详情` 抽屉**。
  抽屉复用 `DetailDrawer` 导出的 `DETAIL_CSS`（彩条小标题 + 细线描述表 + 透底表格 + 右上
  「在画布中聚焦 / 邻域展开」），分区按节点类型给：业务术语「基本信息 / 属性 / 指标 / 表间关系」、
  数据表「基本信息 / 关联」。
  大图（>150 节点）默认收起「属性」，表节点标签去掉 `main.` 前缀，全名在详情里给；
  关系边的方法值（`declared` 等）经 `graphLabels.ts` 翻成「外键声明」，画布与抽屉共用一份口径。
- **两页样式只有一份**（2026-12-11）：图谱页外观（台面 `.asset-workspace` / 左栏面板 `.asset-panel` /
  玻璃按钮 `.ap-ghost`·`.ap-tool` / 间距滑杆 `.ap-range` / 画布提示胶囊 `.asset-canvas-hint` /
  列表树）搬到 `features/graph-explorer/assetGraph.css`，`BuildResultPage` 与 `StructuredResultPage`
  各自 import 一次。此前结构化页自己写了一份 `.sr-*`，两边很快就对不上（左栏统计是竖排四行、
  图例是整行按钮、返回按钮压在面板底下、工具条多一颗节点/边胶囊），现在统一成：身份段 →
  结构概览四格（带 `graph` 角标）→ 项目描述 → 图例胶囊 + 一句说明；工具条左「返回项目详情」、
  右「节点间距」；画布左下角玻璃胶囊提示。文档页多出的「展开实例 / 展开列表」在结构化页没有
  （没有实例可展开），结构化页多一个搜索框（31 个类靠搜）。
- **连线可点**：`D3ForceGraph` 的 `onEdgeClick` 原来传的是空实现，结构化图谱上点关系没反应。
  现在点连线开「关系详情」弹窗，与文档图谱页同一个弹窗语言（冷蓝底 + 彩条标题 + 细线行）：
  标签（外键声明 / 扩展表关联…）、join 验证、起点类 / 终点类、判定方式、关联字段
  （`LastEditedBy → PersonID`）、判定说明。边 id 是 `fk:{rel_id}`，回 `relations` 里取实体。
- **画布只画类 + 关系**（2026-12-11 用户要求，和文档图谱页一致）：前端把整张 graph 压成"类图"——
  一个类一个节点（有业务术语的用术语名，没有术语的表用表名），边只留 `fk` 并把 table 侧 id
  映射到对应类（`represents` 边就是这张对照表），属性 / 指标 / 表示 / 家族都不上图。
  属性、指标、字段说明、表间关系点开类在右侧抽屉里看（原来 4 张表 31 个属性全堆在画布上，
  类被挤成背景）。搜索框改成只搜类名，图例只剩「类 · 业务术语 / 类 · 按表名」。
- **项目列表的「类/实例」列**：结构化项目原来读文档本体的 `classes_total`，一直是 0。
  现在逐项目查一次 `/data-ontology/.../status`，类 = 编译源里的业务术语数（没有术语的表也用表数兜底），
  实例显示「源库」——行数据留在业务库里，平台不落地（这是数据本体与文档本体的关键区别，见下）。
  列表里的「数据本体」操作入口已去掉（2026-12-11），统一走「详情」。

纯结构化项目（没有文档本体）会把文档构建的几张面板收起来，只留数据本体，状态位显示
「数据本体已就绪」。编译阶段的展示组件 `StageProgress.tsx` 与新建向导共用；时间统一走
`time.ts`（后端 `*_at` 是 UTC-naive，不补 Z 会慢 8 小时）。

**独立页 `/data-ontology` 已下线**（2026-12-11 用户决定）：结构化构建的入口就是「我的项目 → 结构化构建」
与项目详情里的内联面板，图谱看 `/projects/{id}/result?tab=graph`，不再维护一份 1000 行的独立页面
（`DataOntologyPage.tsx` 与只被它使用的 `StructuredGraphExplorer.tsx` 一并删除；构建完成弹窗的
「查看本体 / 查看图谱」改为跳项目详情与结果页）。原来那条「工具 → 数据本体 → 目录/语义/家族/关系/指标/
映射包」的导航入口不再出现，相关接口与后端能力保持不变。

**问答页**（`/qa`）：选中带数据本体的项目时出现「问答链路：文档知识库 / 数据本体」切换。
走数据本体时，界面用 `StructuredWait` 实时显示已完成的步骤与已耗时（数据来自 `/ask/jobs` 轮询），
长查询不会只剩一个转圈；出结果后换成 `StructuredAnswerCard`（结论 → 步骤 → SQL → 结果表）。

结构化问答不经过 `/qa` 的 SSE，答案原本只落 `data_query_history`，而左侧「历史问答」读的是
`qa_history` → 问完就"消失"（2026-12-11 反馈）。现在答案落地后前端调 `POST /qa/turns`
（`recordQaTurn`，把问题/答案/来源封成一条 `tool_query` 引用、沿用同一个 `conversation_id`）
补一条轮次，并在 `.finally` 里刷新会话列表（写失败也刷新，不让用户以为"又没记录"）；
点开历史能原样看回问答，`/qa/turns` 与文档 SSE 落的是同一张 `qa_history` 表。文档链路行为不变。

同一个反馈里还有两条更硬的原因，一并修掉（2026-12-11）：

- **422 静默丢库**：`/qa/turns` 的 `latency_ms` 原来是 `int`，而前端拿到的是带小数的毫秒
  （`22068.4`），pydantic 直接判 422、`.catch` 吞掉 → 一问到底也进不了历史。现在后端放宽为
  `float` 再取整，前端也 `Math.round`，两边都不再踩这个坑。
- **停止 + 再提问的"反复横跳"**：SSE 回调和结构化轮询原来都写 `turns[length-1]`，且没有取消标志；
  点「停止」后旧的那路仍在跑，回调落到新的一轮上（答案串台、界面来回跳）。现在每一问有
  `runSeq` + 轮次 id：`stop()` / `newConversation()` / 打开历史会话都会让旧回调作废，回调按 id
  改自己那一轮，`busy` 也只由当前这一轮收尾。
- **停止了也要留痕**：文档链路的 `_sse_stream` 在客户端断开时捕获 `GeneratorExit`，按 `stopped`
  写一条部分答案；结构化链路在 `stop()` 里补 `POST /qa/turns {status:'stopped'}`，并
  `POST /ask/jobs/{id}/cancel` 让后台线程在下一个步骤边界退出（`qa_jobs.QACancelled`），
  不再把剩下的模型调用跑完、跟下一问抢额度。新提问也会先取消同项目还在跑的旧任务。
  `qa_history.status` 因此新增 `stopped`（迁移 `5d6e7f8091a2_r45_qa_status_stopped.py`）。
- **回看要能还原答案卡**：结构化结果（步骤 / SQL / 结果表）原来只在内存里，点开历史只剩
  「结论 + 溯源引用」。现在整包存进 `qa_history.structured`（JSON，迁移
  `6e7f8091a2b3_r46_qa_history_structured.py`，结果集只留前 50 行），
  回看时 `StructuredAnswerCard` 按原样渲染；R46 之前的老会话没有这份数据，
  前端用那条 `tool_query` 引用的 SQL 拼一个「只有 SQL」的壳兜底。
历史 SQL 沉淀出的指标名也一并修了（2026-12-11）：这些名字原来取 SQL 的 `AS` 别名，
取不到就拼表达式，于是图谱上长出 `t1`、`COUNT "t1"."订单ID"` 这种节点。现在走
`_readable_metric_name()`——可读别名 > 当时那句提问（截断）> `历史查询 #id` 兜底；
`_sql_alias_name()` 也认中文别名和带引号别名（`"Average Deal Duration (Days)"`）。

编译过程在「构建步骤」里按阶段展开：每步有状态、条数与详情（Term 名单、关系类型分布、家族前缀、扩展表、指标名、失败原因）。

## 开关

| 变量 | 默认 | 说明 |
|---|---|---|
| `DATA_ONTOLOGY_ENABLED` | 关闭 | 关闭时整组接口 404 |
| `DATA_ONTOLOGY_VECTOR_ENABLED` | **开启** | Milvus 不可达时自动降级；显式 `false/0/off` 可关闭（单测用 conftest 强制关闭） |

## 测试

```bash
# 单元测试（独立 SQLite + 假 LLM，向量层由 conftest 强制关闭）
python -m pytest app/data_ontology/tests -q

# 端到端验收（需后端 + celery worker 在跑）：编译 15 阶段 / 指标 / 图谱 / 三导三入
PROJECT_ID=723 SOURCE_ID=4 python scripts/data_ontology_acceptance.py

# 真实数据 smoke（auto-ontology 自带 Chinook SQLite 脚本）
AUTO_ONTOLOGY_SQL=/path/to/auto-ontology/dev_tools/fixtures/sql/chinook.sql \
PROJECT_ID=723 python scripts/data_ontology_chinook_smoke.py

# 无外键声明模式（验证名字候选 + 值包含 + join + LLM 补召回）
SMOKE_MODE=nofk ... python scripts/data_ontology_chinook_smoke.py

# MySQL 真实库 smoke（会重建 ontology_demo 测试库）
MYSQL_HOST=... MYSQL_PASSWORD=... PROJECT_ID=723 \
python scripts/data_ontology_mysql_smoke.py

# 结构化问答对账（调 /ask，再在数据源上执行基准 SQL 比数值）
PROJECT_ID=3833 SOURCE_ID=11 python scripts/structured_qa_smoke.py            # 英文 WWI
PROJECT_ID=3834 SOURCE_ID=12 python scripts/structured_qa_smoke.py --lang zh  # 中文电商
```

## 异步编译 worker

```bash
celery -A app.tasks.celery_app worker \
  -Q data_semantic -n data-semantic@%h --pool=solo --concurrency=1
```

前端点「编译语义层」会调用 `POST /sources/{id}/compile?async=true`，再轮询
`GET /api/data-ontology/tasks/{task_id}`（15 分钟超时）。

## 数据表迁移

| revision | 内容 |
|---|---|
| `c0d1e2f3a4b5` (R40) | `data_ontology` 基础表 |
| `1a2b3c4d5e6f` (R42) | Term 家族 |
| `2b3c4d5e6f70` (R43) | `data_query_history`、`sem_relationships.vector_distance` |
| `3c4d5e6f7081` (R44) | `sem_metrics.source_id`（历史/桥表指标按源过滤） |

## 当前差距（后续迭代）

- 还缺 Oracle/Snowflake/达梦等连接器（已有 SQLite / MySQL / PostgreSQL）；
- Ossie 导出是单文件 YAML 子集（不含 Ossie 的 zip 打包与 ontology/mapping 分文件）；
- R2RML 导入认本平台导出格式与常见 `rr:` 用法，`rr:sqlQuery` 视作表名占位；
- 自定义 SQL 指标（SqlAttribute）尚未建模，历史 SQL 指标只做表达式直存；
- 问答链路依赖 LLM 生成 SQL：模型跑偏时只做一次重写重试，没有多方案自检（auto-ontology 的
  多候选 + 执行反馈循环还没搬过来）；跨 schema 的 PostgreSQL 外键暂不参与关系推导。

## 本地验证数据集（2026-12-11）

| 脚本 | 用途 |
|---|---|
| `scripts/load_wwi_sqlite.py` | 把 auto-ontology-eval 的 WWI（31 张表 / 98 条声明外键 / 145MB）DDL+CSV 灌进 SQLite |
| `scripts/make_chinese_demo_sqlite.py` | 生成中文表名/列名/取值的小型电商库（客户/商品/订单/订单明细），带基准答案 |

```bash
# WWI（英文，覆盖 auto-ontology 参考问题）
python scripts/load_wwi_sqlite.py --src ../auto-ontology-eval/datasets/wideworldimporters --out temp/wwi.sqlite
# 中文问答验证集（4 张表，南京/数码/2015-06 的基准销售额会打印出来）
python scripts/make_chinese_demo_sqlite.py --out temp/中文电商.sqlite
```

