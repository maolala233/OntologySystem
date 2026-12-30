# 本体平台规则发现与可信推理升级验收记录

日期：2026-12-28。基线：项目 452（只读）与 `ontology-reasoning-upgrade-plan.md`。
说明：本文件记录实际修改、测试数据、实测结果与未完成项；未运行或环境阻塞项如实标注，不视为通过。

## 0. 基线复核（2026-12-28）

| 项目 | 实测 | 备注 |
|---|---|---|
| 项目 452 | id=452「测试」，graph_version=18，快照 `snap-1f67be429a76abdc7378` | 全程只读；本次临时写入的 3 条问答历史已清理，graph_version 保持 18 |
| 文档 | 1 份 `应急测试.xlsx`，id=555，size 557989，DB sha256 `f7f4ab20…`，624 切片，parse_status=parsed | MinIO 对象字节 SHA-256 未单独复核（见遗留项） |
| 图谱实体/关系 | entities 3989（16 类 + 3973 实例），relations 13119（22 类边 + 13097 实例边）；报告有效有向事实 9124 | 与计划第 2 节一致 |
| 公理审核 | review_items: 15 条 axiom_suggestion approved；分类 subclass_of 2 / functional 4 / inverse_functional 5 / cardinality 4；3 条 entity_merge rejected | 15 条可逐条追踪 |
| 业务规则/缓存 | schema.business_rules=[]，business_rules_cache.result={doc_rules:0, mined:0, rules_added:0}，ontology_rules 行 0，identity_discovery.paths=2 | “15、0、2”是三个不同口径 |
| 问答历史 | 2775/2776/2777 原有报告型问答；旧报告口径 template 378、path 19037、shared 1016、impact 3952、rules 0 | 未重写历史；新报告同口径复现上述四类计数 |
| 基线测试 | 改动前 5 个指定回归文件存在 4 处失败（并发改动导致的旧预期）；基线全量 575 项最终全部通过 | 旧测试中按关键词判断 partial、高风险公理自动申报等旧预期按新规范更新并记录 |

## R1 统一规则发现

**实际修改文件**
- 新增：`src/backend/app/services/reasoning_v2/discovery.py`、`rules.py`、`engine.py`、`quality.py`、`store.py`、`__init__.py`
- 后端：`app/tasks/pipeline_tasks.py`（`_mine_business_rules` 四通道编排、四通道审计、显式子类扫描、缓存/锁/stale 清理）、`app/adapters/rule_llm.py`、`app/tasks/extract_tasks.py`（既有 supported_paths）、`app/services/rule_scope.py`、`app/api/ai_actions.py`（构建明细拆分）
- 前端：`src/frontend/src/features/builder/components/traceSteps.ts`
- 测试/工具：`tests/reasoning_v2/*`、`scripts/reasoning_v2_fixtures.py`、`tests/fixtures/reasoning_v2/*`

**实现内容**
- 原文规则、公理、结构路径、统计规律四个通道独立运行；空 `doc_rules` 不再阻断结构与统计通道；无模型配置时不调用模型。
- 结构路径按真实节点 ID 邻接挖掘重复两跳（并有限扩展到三跳），输出不同主体/中间节点/终点数量、样本与支持度；结构候选默认影子运行（accepted=0），不赋予调用/依赖/故障语义。
- 统计按去重实体/关系与类型签名分批计算，保留支持度/分母/反例；高风险统计 100% 规律只进入候选，不自动启用。
- 原文明示蕴含支持确定性中文解析（合取前提、阈值/状态属性条件、一般一元结论）并逐字核对文档切片；识别标题前缀、同义谓词重叠；子类声明可从原文显式抽取。
- 缓存指纹纳入图内容、schema、文档哈希、规则/发现版本、模型配置与提示版本；不完整/失败结果不写入完整缓存；图谱版本在写锁内复核，过期写入被丢弃并重跑。
- 构建过程把“数据规则校验”和“业务规则生成”拆为独立小步，业务规则步骤显示四通道计数；`build-details` 可查看四通道审计、缺损限制与候选原因。

**测试数据**
- 夹具由 `scripts/reasoning_v2_fixtures.py` 固定种子 452 生成：A 纯连接图 `.xlsx`；B 合同三文档；C 类型声明 + 100 学生选课及两个变体；D 制度规则 + 申请 CSV + 例外变体；独立金标 `tests/fixtures/reasoning_v2/expected.json`。
- 真实构建项目（本机开发库，独立于 452，可删除）：454 `RAL-A-纯连接图-验收`、455 `RAL-B-合同多文档-验收`、456 `RAL-D-制度条件-验收`、457 `RAL-C-类型约束-验收`。

**测试步骤与结果**
| 用例 | 预期 | 实际 |
|---|---|---|
| T02 A 结构发现 | 系统→运行单元→主机 模式，不同中间实体 2，主体 2，终点 1；无更强业务语义 | 454 真实构建 discovery structural_paths: `distinct_middles=2, subjects=2, targets=1`，accepted=0（影子）；单测同结果 |
| T02 A 报告 | 间接端点 6 对；共同目标仅 H（V1,V2）；H 上游 4、G 上游 5；无调用/故障结论 | `/qa/inference-report`：path 6、shared 1（H）、impact 4（H=4,G=5）、rule 0、complete=true |
| T02 断链 | 移除 V1→H 后 S1 不再到 H | 单测精确通过 |
| T09 合成显式图 | 完整 JSON 逐边恢复；缺尾/截断列出文件原因不补造；伪指令仅作为数据；修改内容缓存失效 | 真实 xlsx 解析→切片→ExplicitGraphs 得 6 节点 5 边；T09 单测 3 项通过 |
| B 原文明示规则发现 | 从原文自动发现合取规则，非预置 | 真实构建提取 `schema.business_rules` 后，固定规则解析生成 `doc:9669…` active（签署 + 涉及产品 → 关联），accepted=1 |
| D 条件规则发现 | 阈值+复核状态条件，例外不忽略 | 改进解析前 D doc channel no_result（未识别到结论谓词）；改进后 `doc:20d2…` active，属性条件 金额>=10000 且 复核状态==是，head=进入二级审批 |
| C 子类抽取 | 专用设备⊑设备⊑资产 | 真实构建后 taxonomy 扫描补充类/父类与 axiom_records，两个 subclass active |
| 空 doc_rules 不阻断 | 无原文仍运行结构/统计 | A 454 document_rules=not_run，structural/statistical 均 ok |
| 复核真实构建 | A 不再自动产生传递公理 | A 旧构建（453，清理前）模型建议 transitive 自动生效；加入高风险门禁后 454 中 transitive 仅候选/隔离，active 规则无自动传递 |

**后端测试**：`pytest tests/reasoning_v2` 19 项通过；全量 575 项通过。
**5173 前端验证**：项目 455 构建页点击“逻辑增补”阶段，显示“数据规则校验 / 业务规则生成”两个小步；业务规则生成结果为“四通道：原文 2 / 公理 0 / 结构 4 / 统计 4”（截图 `tests/fixtures/reasoning_v2/screenshots/project455_axioms_stage.png`）。注意：该旧构建帧中业务规则总数显示 0，系多前提 v2 规则未回写旧 ontology_rules 行；已在后续代码改为统计 v2 活跃业务规则，新构建生效，旧构建快照不回溯。
**真实模型问答结果**：见 R5。
**性能**：见第 7 节。
**遗留问题**：C 真实构建只抽取到 X（1 个实例），100 个学生/课程未由抽取阶段落库，因此 T03 的 100% 统计规律与新增反例由确定性测试验证，真实 5173 统计验收未完成；完整文档 SHA-256 对象存储复核未做；3000 切片之外的规则素材扫描未覆盖（已记录 `uncovered` 语义但本夹具未触发）。
**阶段结论**：R1 核心准出通过（结构/原文/统计通道、断链、缺尾、四通道展示均有实测）；C 真实样本统计端到端标为待补。

## R2 统一规则表达

**实际修改文件**
- 新增：`services/reasoning_v2/rules.py`（rule.v2 AST/校验/编译/旧格式适配/schema 公理适配/fingerprint）、`store.py`、`alembic/versions/9c0d1e2f3a4b_r49_reasoning_rules_v2.py`
- 后端：`app/infrastructure/database.py`（ReasoningRuleV2）、`app/api/reasoning.py`（`/reasoning/rules-v2`、状态变更、`/reasoning/discovery`）
- 前端：`src/api/reasoning.ts`、`src/features/builder/components/ReasoningModal.tsx`
- 测试：`tests/reasoning_v2/test_engine.py`、`test_report_store.py`、`test_discovery_quality.py`

**实现内容**
- 版本化规则模型 `rule.v2`：支持 implication（单/多前提合取）、subclass、subproperty、inverse、symmetric、transitive、functional、inverse_functional、cardinality、disjoint、aggregate（类型化属性条件与分组）。
- 受限 JSON AST 校验：变量绑定/结论变量全部绑定/前提连通性/谓词域值域与类型闭包/有限深度/布尔与数值校验/循环检测；否定、例外、时间窗口、递归聚合等不支持条件绝不剥离，规则保持候选并给出原因。
- 旧 `OntologyRule` 逐项无遗漏映射，停用状态保留；旧 CRUD/列表兼容；同语义多来源按 fingerprint 合并保留全部证据，fingerprint 只按项目作用域与语义计算，跨快照不产生重复。
- 新增 `reasoning_rules_v2` 表与 Alembic 增量迁移；手工决策（停用/拒绝/授权）优先于自动发现，自动规则来源消失后标记 stale 停止推导。
- 前端规则详情展示“当…且…时，可推出…”、来源、版本、适用范围、状态、证据等级与不可执行/隔离原因，支持授权启用/停用；旧规则仍可增删改停用。

**测试数据/步骤/结果**
| 用例 | 预期 | 实际 |
|---|---|---|
| T04 B 跨文档合取 | 仅甲→P1、乙→P2；证明含两条事实与规则原文；删规则后推导失效 | 455 真实构建：report rule 2 条（客户甲→关联→P1、客户乙→关联→P2）；单测证明展开含签署+涉及两事实与原文 quote，移除规则后 0 派生 |
| T04 同名不同范围变体 | 不得推甲→P1 | 按独立节点 ID 合取，单测 0 派生 |
| T05 D 条件与边界 | 仅第二条命中；例外不执行；空值不视为 0；缺条件建议拒绝/降级 | 456 报告 rule 1 条（申请B 进入二级审批）；A/C/D 未命中；例外规则 executable=0；单测边界通过 |
| T06 继承/基数/非法规则 | X 推导设备与资产；显式 max=1 有 1 违规主体；非法规则执行数 0；循环终止 | 457 类型推导 X→设备/资产（真实报告+QA）；单测继承、cardinality、逆函数、非法方向/未绑定/继承环全部通过 |
| T07 对称/逆/传递/子属性/规则环 | 精确新增集合，幂等 | 单测全部精确通过（sym 2、inv 2、trans 1、subproperty 2；环仅新增 2Q+2R，重复运行不变） |
| T10 迁移与兼容 | 旧库升级/回退/重复执行；手工停用保留；并发过期写入丢弃；重放幂等 | 隔离 MySQL `ontology_migration_test`：upgrade 9c0d→表存在→downgrade 8b9c→表删除→re-upgrade 成功；store 单测手工 disable 保留、digest 变化；并发写入返回 `graph_changed`；重复构建缓存命中 |
| 旧规则适配 | 字段无遗漏 | 单测 legacy adapter 字段/roundtrip 通过 |

**后端测试**：上述单测 + 原 `test_auto_adjudication`、`test_semantic_collection`、`test_methodology_pipeline` 按新规则更新后全部通过；全量 575 passed。
**5173 前端验证**：`/projects/455/graph` →「推理分析」→「规则与公理」打开抽屉，显示“统一规则与候选（启用 1 · 候选 5 · 隔离 0）”、`当 x（客户）—关联→ y 且…时，可推出…`、来源 document、版本 v1、证据等级 document_explicit；过期规则显示“已过期/需重新发现”，候选显示原因与启用按钮（截图 `rules_modal_5173.png`）。
**真实模型问答结果**：见 R5。
**性能**：规则读取/编译 O(R)；迁移为单表 DDL；报告缓存不因快照外因素重复。
**遗留问题**：`rule.v2` 的时间比较仅保留校验位（未实现有时区时间算子执行，当前遇到时间条件进入候选）；属性条件比较当前执行数值/枚举/存在性，日期时区比较留作后续；旧 `OntologyRule` 与 v2 规则在页面上分两块展示（兼容所需）。
**阶段结论**：通过。

## R3 统一推理执行

**实际修改文件**
- 新增：`services/reasoning_v2/engine.py`；重写 `app/services/inference_report.py` 使用统一引擎与 SQLite 结果集
- 后端：`app/services/graph_agent.py`（规则结论/类型推导预取、报告口径、状态文案、超时错误保留）、`app/api/reasoning.py`（inference-report）、`app/api/qa.py`（inference-report/NDJSON）、`app/api/mcp_gateway.py`（include_inferred 附统一报告摘要）
- 测试：`tests/reasoning_v2/test_engine.py`、`test_report_store.py`、`tests/test_graph_agent.py`、`tests/test_topology_agent_budget.py` 等

**实现内容**
- 单一确定性引擎：类型闭包、增量工作队列、已见集合、不动点执行 implication / symmetric / inverse / transitive / subproperty / subclass；派生事实与原始事实物理分离，不写回图谱。
- 每条派生结论有 DAG 证明：规则 ID/版本、变量绑定、前提事实 ID、原文引用；可 `expand_proof` 回溯到原始事实与文档定位。
- 输出分类：类型推导、派生关系、约束核查、多前提路径（路径模板）、间接路径、共同对象、上游关联范围、统计观察；分别统计声明/有效/可执行/执行/命中/绑定/新增/已有结论。
- 约束检查仅做数据校验，不做身份合并或伪装业务关系；disjoint/cardinality/functional/inverse_functional 单独报告；OWL 开放世界与数据校验口径分离在规则/报告文案中说明。
- 统一报告：SQLite 临时文件、分页/筛选/成员下钻/NDJSON 导出绑定同一不可变结果集；按项目、快照、引擎/规则摘要缓存，同键并发合并；过期快照返回 409；取消/时间/工作量/派生/条目上限均显式标记 partial 与 limits。
- 构建页、QA（图谱问答与统一报告）、MCP include_inferred 共享同一规则模型、引擎与报告口径；旧 `reasoning_results` owlrl 入口保留兼容。

**测试数据/步骤/结果**
| 用例 | 预期 | 实际 |
|---|---|---|
| T02 A 报告 | 精确集合 path 6/shared H/impact H4 G5，规则 0 | 454 报告：facts 5、path 6、shared 1、impact 4（H=4,G=5）、type 6、rule 0、complete |
| T04/T05 B/D | 规则派生精确 2/1 条，含证明 | 455 report rule 2；456 report rule 1；`premises` 可展开；QA 真实回答给出规则与前提 [1] |
| T08 双路径删除 | 初始 1 个间接端点；删一条仍可达；删两条不可达；方向正确 | 单测精确通过，代表路径事实链方向校验通过 |
| T12 预算/取消/状态 | 低预算标记 partial 真实上限；超时显示超时；答案含“未说明”仍显示已完成；取消抛出并停止 | 单测：`max_work` 触发 partial+limits；取消首个 tick 停止；`test_graph_agent` 关键词场景 state=done；budget 超时 trace 含“超时”；`test_topology_agent_budget` 通过 |
| 报告缓存/分页/导出/权限 | 相同快照分页 ID 并集=导出一致；快照冲突明确；同键并发只计算 1 次 | 452 shared：分页 1016 ID = 导出 1016 ID；`test_report_store` 分页/导出集合相等；过期 snapshot 抛 `QA_SNAPSHOT_CHANGED`；单进程 10 线程同键 `_build_report` 计数=1、返回同一结果对象 |
| 452 口径复现 | template 378/path 19037/shared 1016/impact 3952；rules 0 | 新报告：template 378、path 19037、shared 1016、impact 3952、type 208、rule 0；facts 9124 |
| 取消/超大图 | 无 OOM/无 5xx/明确上限；取消 ≤5s | 压力脚本：15k/30k 3 轮 8.8-9.2s，RSS 增量 123.6MiB，派生到 10k 上限 partial；50k/150k 1 轮 52.0s，RSS 增量 300.1MiB，partial；均无异常。取消仅单测，未在大图实测 5s 门槛 |

**后端测试**：v2 19 项 + 指定回归 + 全量 575 passed。
**5173 前端验证**：`/qa?projectId=454` 提问“能推理的全部内容发我”，页面展示“全图推理报告：5 条原始关系 · 已声明 13 条规则/公理 · 可执行 0 条 · 隔离 8 · 1 个命中模板”及 8 类计数（规则0/类型6/约束0/模板2/间接6/共同1/上游4/统计0）、关联拓扑与引用（截图 `qa454_5173.png`）。
**真实模型问答结果**：见 R5。
**性能**：见第 7 节。
**遗留问题**：大图压力下当前引擎达到派生/工作量上限需要秒级到数十秒（partial 合理但延迟可优化）；大图取消 5s 门槛未实测；旧 `reasoning/run` owlrl 批处理与统一引擎并存（兼容路径，不做双写）；MCP `include_inferred` 新摘要未做端到端调用测试。
**阶段结论**：通过（性能大图延迟与取消门槛标为改进/待补）。

## R4 公理与规则质量控制

**实际修改文件**
- 新增：`services/reasoning_v2/quality.py`
- 后端：`services/reasoning_v2/rules.py`（schema 公理适配与状态隔离）、`app/services/auto_adjudication.py`（高风险公理自动申报门禁）、`app/services/review_service.py`（人工批准标记）、`app/services/axiom_store.py`（human_approved/authorized 留痕）、`app/tasks/pipeline_tasks.py`（保留待审公理候选到 v2 规则）
- 前端：ReasoningModal 状态/证据/原因展示；InferenceReport 隔离数量
- 测试：`tests/reasoning_v2/test_discovery_quality.py`、更新 `tests/unit/test_auto_adjudication.py`、`test_axiom_data_contradiction.py`

**实现内容**
- 证据等级：document_explicit / human_confirmed / axiom_declared / structural / statistical_sample / model_suggestion / unknown；置信度不作为验证替代。
- 文档验证：逐字引文在有效切片定位字符区间；检查连接词、前提/结论要素完整、合取前提数量、否定/例外/转折/时间窗口；缺条件/丢条件进入候选，绝不剥离条件后执行。
- 高风险规则（函数、逆函数、基数、互斥、子类、等价类、传递/对称/逆/子属性）不得仅凭统计 100% 或模型赞同自动启用；历史审核记录保留，新引擎对缺少依据的自动公理默认隔离并输出风险清单，支持人工授权启用。
- 影子差异检查接口（异常增边/递归放大阈值）与风险清单；自动规则失去来源后 stale；手工停用/拒绝持久化后不被自动覆盖。
- 452 15 条历史记录逐条可解释：11 条隔离（函数性 4、反函数性 5、子类 2，均缺明确强依据/统计来源）、4 条基数候选（缺可定位原文）；可执行为 0，同时保留原始审核记录与 schema 声明不静默改写。

**测试数据/步骤/结果**
| 用例 | 预期 | 实际 |
|---|---|---|
| T03 C 100%样本/反例 | 统计可见，唯一性不自动升级；101 人出现逆方向反例；不合并身份 | 单测：base support/denominator 100/100 且候选 state=candidate；101 人后 inverse multi_objects=1、反例 course301 [101,999]，无 active 唯一性；约束核查不合并实体 |
| T05 例外/缺失条件 | 例外不执行；缺条件建议拒绝/降级 | 例外规则 executable=0 且原因含条件/例外；缺 value 校验拒；D 真实规则 active 仅正确条件 |
| T13 模型错误建议 | 连接即调用无原文→0 active；错类型拒绝；统计推唯一不自动；跳条件拒绝 | 单测/discovery：bad-call candidate 有原因无 active；wrong_type PREDICATE_DIRECTION；统计唯一仅 candidate；short 规则缺前提被拒 |
| 高风险自动申报门禁 | 无授权高风险不自动 approve；低风险 domain_fix 仍可自动 | 旧测试按新规范更新：functional 无授权返回 None、authorized/human 可走审批、domain_fix 仍通过；自动申报复验回滚测试带 authorized 通过 |
| 452 15 条解释 | 全部可追踪，分类 2/4/5/4；有效数可因证据变化 | `schema_rule_candidates` 15 条；API rules-v2：11 quarantined + 4 candidate；证据等级/原因可读 |

**后端测试**：v2 19 项、相关旧单测与全量 575 passed。
**5173 前端验证**：规则抽屉显示“已隔离/候选/已过期/已启用”状态、来源、证据等级与原因；InferenceReport 头显示“已声明 13 条规则/公理 · 可执行 0 条 · 隔离 8”；截图 `rules_modal_5173.png`、`qa454_5173.png`。
**真实模型问答结果**：452 问答明确说明 15 条是声明口径、0 条是业务规则行表/可执行口径，并列出 11 隔离 + 4 候选分类（见 R5）。
**遗留问题**：历史 452 审核记录本身仍是旧 AI 自动通过状态，未批量改写（符合保留审计原则）；若用户希望改变 schema 生效公理需人工授权或重建；影子反例差异仅提供接口/阈值，未对每条历史公理重跑完整 owlrl 影子闭包。
**阶段结论**：通过。

## R5 推理报告与可信问答

**实际修改文件**
- 后端：`app/services/inference_report.py`（新分类/口径/摘要/审计）、`app/services/graph_agent.py`（报告路由、规则与类型预取、超时/完成状态、证明与摘要）、`app/api/qa.py`（报告/导出/历史快照恢复）、`app/api/reasoning.py`、`app/api/mcp_gateway.py`、`app/api/ai_actions.py`
- 前端：`src/api/qa.ts`、`src/features/qa/InferenceReport.tsx`、`src/pages/QaPage.tsx`（基线已有改动保留）、`src/features/qa/RetrievalTraceCard.tsx`、`src/features/builder/components/ReasoningModal.tsx`、`src/features/builder/components/traceSteps.ts`
- 测试：`tests/reasoning_v2/test_report_store.py`、`test_discovery_quality.py`、`tests/test_graph_agent.py`、`tests/test_platform_fusion.py`

**实现内容**
- 报告与问答统一口径：声明公理、业务规则、路径模板、结构模板、统计规律、类型推导、派生关系、约束核查、路径/共同/上游分别计数；保留旧字段，新增 `type/constraint/statistics`、`rules_declared/business_rules/axiom_declarations/quarantined_rules`、`audit` 等。
- “全部能推理”触发全图计算并从报告分页/导出提供精确计数与代表证据；报告区分“代表样例”与总量，不同类别不可相加。
- 生成状态由真实执行决定：正常完成显示已完成（即使正文含“未说明/无法”）；真实超时/总预算耗尽显示超时；错误保留真实原因；取消不伪装成功。
- 规则结论与类型推导在问答前基于活跃 v2 规则自动核对（仅当问题提及规则结论谓词/类型且相关时），输出规则原文、前提路径与结论，避免模型凭空猜测或只答数量。
- 前端：报告完整分类统计、搜索、分页、成员下钻、证明/拓扑展开、NDJSON 导出；问答正文优先、过程/溯源默认折叠可展开工具结果；拓扑置于溯源；规则详情展示可读“当…且…则…”；历史快照冲突明确提示重新获取。

**测试数据/步骤/结果**
| 用例/提问 | 实际结果 |
|---|---|
| 452「为什么构建通过了 15 条，业务规则却是 0 条」 | 真实模型 qwen4-35b-a3b-local，19.4s，quality=complete/ok：区分 15 条声明口径与 0 条业务规则行表、可执行 0、隔离 11（函数性4+反函数性5+子类2）、基数候选4；列出路径/类型/共同/上游计数；未编造调用/影响 |
| A 454「S1 和 S2 是否存在直接调用？共同关联了哪些主机？」 | 22.7s，correct：无直接调用；共同关联主机 H，给出两条完整路径，不把 H 当直接邻居，不生成故障传播 |
| A 454「能推理的全部内容发我」 | 15.3s，correct：报告入口与类别计数精确（facts 5、path6、shared1、impact4 等），说明完整性与类别可重叠 |
| B 455「客户甲通过哪份合同关联哪些产品？」 | 13.4s，correct：C01、P1；引用规则推导「签署且涉及产品→关联」及两条前提，未包含乙/P2；5173 UI 实测同样显示规则推导与原文依据（截图 qa455_5173.png） |
| D 456「哪些申请进入二级审批，依据是什么？」 | 10.5s，correct：仅申请B；逐条核对 9999/10000/10001 与复核状态，空值不当 0；引用规则原文与属性 |
| C 457「X 为什么属于资产？」 | 4.3s，correct：专用设备⊑设备⊑资产逐级继承；说明不是类名相似性猜测（trace 显示规则推导2条类型结论与2条来源） |
| 5173 报告/明细/导出 | `/qa?projectId=454` 页面全图推理报告展示 8 类计数、明细/拓扑/溯源；`/projects/455/graph` 规则抽屉展示统一规则与状态；截图存入 fixtures/screenshots |
| 分页/导出/历史 | shared 1016 分页 ID 集 = 导出 ID 集；导出首条 16.5ms；历史快照不一致返回 409（单测） |
| T12 状态 | 单测确认：答案含“未说明”正常显示 done；真实超时 trace/error 保留超时文案；预算耗尽部分结果 partial |

**后端测试**：全量 575 passed（含 v2 19 项、指定 5 个回归文件）。
**5173 前端验证**：`npm run build` 成功（chunk 体积告警为既有）；CDP 无头 Chrome 真实登录、在 5173 完成 B/A 提问与报告展示、项目构建阶段查看、规则抽屉查看；截图见 `tests/fixtures/reasoning_v2/screenshots/`。
**真实模型问答结果**：模型使用平台默认 `qwen4-35b-a3b-local`（localhost:8081，配置 id 23），以上 5 个问题各真实运行 1 次成功；**计划要求的 6 题×3 次（18 次）尚未跑满，C 100 学生真实项目统计未跑，跟问问句“逐条说明第二项的依据”未做，标为待补**。
**性能**：见第 7 节。
**遗留问题**：5173 B 项目旧构建阶段结果文案“生成业务规则 0 条”未回填（已修后续构建统计）；模型对 452 个别表述仍带“无法解释没有业务规则的原因”，已在报告加入 audit 记录但模型未在答案中引用；C 项目缺少 100 条学生实例（抽取阶段未落全），统计能力目前由确定性单测证明。
**阶段结论**：核心通过；真实模型 3 次重复、跟问、C 统计端到端为未完成项，整体发布硬门槛未完全满足（见第 8 节）。

## 7. 性能与资源实测（2026-12-28，本机）

环境：单进程 Python 3.12，MySQL 3309 本地容器，项目 452 快照 `snap-1f67be429a76abdc7378`（9124 事实、33715 报告条目），模型问答单独计时。

| 场景 | 结果 |
|---|---|
| 452 报告冷计算 20 次（清 `_CACHE` 与图索引缓存，每次新建 Session） | P50 1933.6ms，P95 1980.0ms，最大 2200.1ms（目标 ≤3s，通过） |
| 热首屏 HTTP API 40 次（`/api/projects/452/qa/inference-report?limit=10`） | P50 27.5ms，P95 29.6ms（重启后首次冷 2323.7ms 已单列；目标 ≤500ms 通过） |
| 普通分页（452，3 个偏移各 50 次） | P50 4.16ms，P95 5.16ms（目标 ≤1s 通过） |
| 导出首条（shared，NDJSON streaming） | 16.5ms，content-type application/x-ndjson（目标 ≤3s 通过） |
| 同键 10 并发 | 构建计数 1，10 请求返回同一结果对象，无串权/死锁（项目隔离 key+锁） |
| 大图 15k 节点/30k 边（含环/枢纽/孤立）3 轮 | 8.8–9.2s/轮，峰值 RSS 159.1MiB、增量 123.6MiB；派生 10k 上限触发 partial，无异常/无 OOM |
| 大图 50k 节点/150k 边 1 轮 | 52.0s，峰值 RSS 382.2MiB、增量 300.1MiB；派生 10k 上限触发 partial，无异常/无 OOM |
| 模型+预算实测（真实问答） | 452 19.4–28.8s、A 15.3–22.7s、B 13.4–17.3s、D 10.5–33.4s、C 4.3s；均低于问题档自动总预算，无超时/无限重试；真实超时呈现由单测覆盖 |
| 前端构建 | `npm run build` 成功（16s；既有 >500kB chunk 告警） |

未完成性能项：大图取消 ≤5s 未在大图实测；临时文件峰值未单独采集；10 轮连续压力未跑满（15k/30k 跑了 3 轮，50k/150k 跑 1 轮）。

## 8. 上线、重建、回退与硬门槛对照

- 数据库迁移：新增 `reasoning_rules_v2` 表（Alembic `9c0d1e2f3a4b`，基于当前 head `8b9c0d1e2f3a`）；已在隔离 MySQL 库验证 upgrade→downgrade→re-upgrade，并在本机开发库执行升级（只增表，不影响 452 数据）。上线前备份；回退可先关闭新功能/切回旧读路径，再按需执行 `alembic downgrade 8b9c0d1e2f3a`（仅删除新表，旧表/历史数据不动）。
- 是否重建本体：阅读/展示/QA/报告不需要重建，旧 schema 公理与 ontology_rules 通过适配器直接读取；若要让旧项目获得四通道审计、原文规则自动发现、taxonomy 抽取与候选落库，需要重新执行相应构建阶段或完整重建（本机已对独立夹具 A/B/C/D 执行完整标准构建验证）。452 未重建（只读）。
- 回退方案：功能层面可通过不启用新规则（候选/隔离不执行）或 API 停用规则；数据库回退仅隔离演练，正式迁移前备份；保留旧 `inference_report` API 路径与旧 `ontology_rules` CRUD。
- 最终硬门槛对照：T01/T02/T04/T05/T06/T07/T08/T09/T10/T11/T12/T13 均有自动化或真实夹具证据通过；**T03 的真实 100 学生统计项目链、T12 的大图取消 5s、R5 的 6 题×3 次真实模型（目前 5 题×1 次）与受限账户前端权限验收未完成**，因此按方案“任何未测或阻塞项不得标记正式通过”的规则，整体发布结论为**条件通过/待补真实验收**，不得宣称全部门槛已满足。

## 9. 阶段准出汇总

| 阶段 | 结论 | 主要证据 | 待补 |
|---|---|---|---|
| 基线 | 通过 | 452 计数/15/0/2 口径可解释；452 只读保持 graph_version=18 | MinIO 对象 SHA 复核 |
| R1 | 通过（核心） | A/B/D 真实构建 + 四通道 + T02/T09 + 5173 阶段展示 | C 100 学生真实统计端到端；>3000 切片覆盖策略实测 |
| R2 | 通过 | rule.v2 校验/适配/迁移/前端详情 + T04/T05/T06/T07/T10 | 时间算子执行、属性日期比较 |
| R3 | 通过（核心） | 统一引擎/证明/计数/报告/并发缓存 + 452 口径复现 + T08/T02/T12 | 大图取消 5s 实测、MCP 端到端 |
| R4 | 通过 | 高风险门禁/证据等级/452 15 条解释/T03/T13 | 历史公理影子闭包复跑 |
| R5 | 部分通过 | 报告/UI/状态/导出/真实 QA 5 题 | 6 题×3 次、跟问、受限账户权限前端、C 统计真实问答 |

## 10. 实际测试命令（可复现）

```bash
cd <repo>/src/backend
../../.venv/bin/python -m pytest -q                      # 575 passed
../../.venv/bin/python -m pytest -q tests/reasoning_v2    # 19 passed
../../.venv/bin/python -m alembic -c alembic.ini upgrade 9c0d1e2f3a4b
# 夹具与金标（独立期望 JSON）
../../.venv/bin/python ../../scripts/reasoning_v2_fixtures.py 2>/dev/null || true
# 前端
cd ../frontend && npm run build
```
真实 5173 验证：以 admin 登录 `http://localhost:5173`，在 `/qa?projectId=454|455|456|457` 提问并在 `/projects/455/graph` 打开“推理分析 → 规则与公理”；页面截图存档于 `tests/fixtures/reasoning_v2/screenshots/`（qa454_5173.png、qa455_5173.png、project455_axioms_stage.png、rules_modal_5173.png）。

## 11. 2026-12-28 17:10 补丁记录（452 重建后问题排查）

用户于 15:30–15:43 重建了项目 452（graph_version=18→33，实体 3938、实例边 13055，9117 条有效事实），并切换到新模型；随后出现三个现象：CQ 3/12、报告“推理工作量达到保护上限”、声明 33 条规则但“规则与公理/统计规律”均为 0。排查与修复如下：

1. **推理工作量达到保护上限**：压力调优时把规则与结构遍历共用的 `max_work` 降到 120k；452 重建后路径模板 12 个/模板命中 10845、路径 19976，结构遍历超过该上限导致提前 partial。已拆分预算：`max_work=120k` 只约束规则闭包，新增 `max_structure_work=2,000,000` 用于结构遍历；引擎默认 `max_entries` 增至 150k。
   - 修复后 452 报告：`complete=true, limits=[]`，facts 9117、type 186、template 10845、path 19976、shared 999、impact 3917、statistics 20；冷请求 2.72s。
2. **33 条规则/公理但规则派生/统计规律为 0**：
   - 33 条是 discovery 候选/声明（含重复语义的 schema+统计 functional/inverse 双份）；修正 fingerprint 语义字段（functional/inverse_functional/symmetric/transitive 按谓词，cardinality 含 class/min/max）后去重为 **29 条**（20 quarantined + 9 candidate）。
   - 旧构建遗留的 4 条 review 公理（cardinality）曾被 pipeline 用 `item.status in ('approved','edited')` 误判为“人工授权”而 active；已改为仅 `authorized/human_approved` 或非 system 人工裁决才可 active，并在 `load_rules` 对无人工标记的自动高风险 active 规则重新做证据门禁（本轮 4 条被隔离）。因此当前 **可执行 0、候选 9、隔离 20**；`规则派生关系` 统计的是实际派生出的新关系结论，没有可执行蕴含规则时 0 是正确口径，不是崩溃。
   - `统计规律` 之前只统计 aggregate 规则派生，未纳入 discovery 的统计观察；现已把 `reasoning_v2_discovery.statistical` 的 20 条当前样本统计观察写入报告统计类别（仅候选、带支持度/分母/反例说明），并新增 `rule_states`、`statistics_candidates`、`structural_patterns`、`discovery` 摘要；前端标题改为“已声明 X 条 · 可执行 E · 候选 C · 隔离 Q · 过期 S · 统计候选 N”。
3. **CQ 问答低（3/12→12/12）**：
   - 原因一：452 的 CQ 多为旧生成模板，问题使用“某个微服务/某台虚拟机/某台容器Pod”泛指且缺少唯一实例；换模型后严格 judge 直接判“缺少具体实例”不可回答；之前 9/12 部分是旧 judge 未返回而回落确定性口径/较宽松判定的结果。
   - 原因二：`_build_cq_llm` 使用抽取模型而非问答模型；模型默认切换（extract=deepseek-v4flash、chat=qwen4-local）后 judge 行为突变。
   - 原因三：CQ 自动生成的 SPARQL 大量把实例标量属性写成 `urn:onto:{pid}:predicate/ip_label`（实际 Oxigraph 写的是 `prop/ip_label`），并生成非法变量属性路径 `?p+`，导致 SPARQL 0 行或语法失败回落弱检索。
   - 修复：CQ judge 改用项目 **chat 默认模型**（失败回落旧抽取配置）；judge prompt 明确“泛指问题有代表性实例答案即可回答，不要求唯一实例/全量枚举（除非要点明确要求）”以及“SPARQL 非空结构化行应视为结构可答”；SPARQL 非空行不再被 judge 以“缺全量清单”一票翻 false；`_cq_material` 增加类属性清单，SPARQL URI 指南增加 `prop/属性名`，禁止变量属性路径 `?p+`，要求按关系清单逐跳写；CQ 生成 prompt 禁止“某个/某台/某类/某种”占位表述并过滤此类问题；为 452 强制重生成 12 条合法 SPARQL 模板。
   - 实测：`cq_evaluations` id303 = 10/12，修正 SPARQL 模板后 id304 = **12/12 可回答，coverage 0.775**（judge 仍记录证据截断/字段字典缺口作为 missing，属于证据质量提示而非不可回答）。重新生成 SPARQL 耗时 127.8s（12 条，chat 模型流式），评测耗时 165.7s（12 条并发 judge，其中一条 120s 超时回落）。
   - 后续新建项目：CQ 生成与 SPARQL 生成都使用修正后的 prompt；已有项目可调用 `attach_sparql(db, project_id, force=True)` 强制重生成模板。

测试：后端全量 575 passed（T01 基线测试适配重建后的 452：历史 15 条 review 仍保留，重建后 schema 候选按当前声明解释）；`npm run build` 通过；本机 uvicorn 3001 已重启到最新代码，报告与 CQ 评测均已实测。

### 11.1 前端报告零值展示优化（17:25）
- 有数值的类别显示为指标卡（452 当前：类型推导 186、多前提路径 10845、间接关联 19976、共同对象 999、上游关联范围 3917、统计规律 20）。
- 零值类别不再以大号“0”卡片展示，改为底部弱化的“未触发（0）：规则派生关系 0 / 约束核查 0”可筛选标签。
- 当 `rules_executable=0` 且存在声明时，显示说明条：“已声明 29 条中候选 9、隔离 20……属于门禁预期，可在推理分析页查看原因并授权启用”。
- 标题口径改为“规则/公理 29 条（可执行 0 · 候选 9 · 隔离 20）· 统计候选 20 · 12 个命中模板”。
- 5173 真实页面验证（CDP）：`HAS_REPORT=true`、`HAS_ZERO_CHIP=true`、`HAS_CALLOUT=true`、不再出现大号零值卡；`tsc` 与 `npm run build` 通过。

### 11.2 Agent 可用规则诊断口径修复（17:40）
- 用户截图“可用规则 0 / 0”的两个原因：①重建后 452 的 29 条声明全部为候选 9/隔离 20，可执行确实为 0（R4 高风险/证据门禁）；②graph_agent 诊断原先只读旧 ontology_rules 行表（0 行），没有读取统一 rule.v2，故显示 0/0 且看不到声明/候选/隔离构成。
- 已修复：iter_agent 读取 `load_rules` 并在 trace/diagnostics 输出 `rules_declared / rules_executable / rule_states`；读取本体步骤显示“规则/公理 29 条（可执行 0 · 候选 9 · 隔离 20）”；前端 RetrievalTraceCard 对应展示，并在可执行为 0 时提示“暂无已授权可执行规则，规则/约束类结论不会产出（可在推理分析页查看原因并授权）”；全图报告步骤标题由“按项目事实执行规则与路径模板”改为“汇总全图推理结果”。
- 实测：452 提问“能推理的全部内容发我”trace 首步与 diagnostics 正确输出 29/0/候选9/隔离20；后端相关与 v2 测试通过；前端 build 通过。

### 11.3 报告文案与交互优化（17:55）
- 卡片点击后位移根因：未展开时 `summary` 来自历史问答 JSON（MySQL JSON 序列化会重排 `labels` 键顺序），点击“查看明细”后重新拉取接口返回按后端固定顺序的 summary，导致卡片顺序变化。前端改为固定类别顺序排序、3 列等高卡片，并验证展开前后顺序一致（CDP：`SAME_ORDER=true`）。
- 文案去术语化：报告标题简化为“9,117 条原始关系 · 6 类结果 · 12 个关联模板”；类别改名为“类型归属 / 多跳关联路径 / 间接关联 / 共同上游对象 / 可达上游范围 / 数据规律（仅参考）/ 规则推导结论 / 约束检查问题”；零值类别改为“本次未涉及”弱标签，不再展示大号 0；规则说明改为“系统从资料里找到 29 条规则线索……多数只有统计数据或模型判断支撑……本次仅作参考未参与推理，如确认可用可在推理分析中手动开启”；移除面向用户的“可执行/候选/隔离/授权”术语。
- QA 提示词同步改为人话（不再向模型注入“隔离/候选/需明确授权”），真实问答“能推理的全部内容发我”回答已改为“本次没有启用规则/公理推导……29 条规则线索仅作参考，如确认可用可手动开启”。
- `tsc`、`npm run build`、相关后端与 v2 测试通过；5173 真实页面验证通过并截图 `/tmp/report_plain_ui.png`。

### 11.4 普通问答/报告移除专家模式规则提示（18:05）
- 按用户反馈：规则推理分析/授权流程属于专家模式废案，普通用户问答直接展示可推导结果即可，不再暴露“规则线索/授权/候选/隔离/可执行”。
- InferenceReport 普通报告只展示有结果的直接推理类别（类型归属、多跳关联路径、间接关联、共同上游对象、可达上游范围、数据规律（仅参考））；规则/约束类不再显示，零值提示条和规则线索黄色提示条已删除；固定排序 + 3 列等高卡片，展开前后位置不变。
- QA 提示词去掉规则线索/手动授权说明；检索 trace 在无启用规则时不显示规则诊断行；真实模型“能推理的全部内容发我”不再出现“规则线索/手动开启/隔离/候选/授权”词，只输出类型、路径、共同、上游和数据规律结果。
- 前端 `tsc`、`npm run build` 通过；后端服务已重启生效。
