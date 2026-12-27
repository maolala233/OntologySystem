---
name: ontology-platform-retrieval
description: 通过只读 MCP 任务入口查询项目本体：概念定义、对象解析、对象筛选计数、关系/共享/路径、原文证据与结果解释。所有结果是同一图谱快照下的确定性输出，支持签名游标分页。
---

# 本体图谱检索 Skill（topology-read）

模型负责选任务与解释；脚本负责游标翻页、去重、计数闭包和输出证据。禁止只数当前页、截断 JSON 或把候选匹配说成实体同一/直接调用。

## 先决条件

智能体环境注入（不要把令牌写进回答或代码）：

```text
MCP_ENDPOINT  例如 http://127.0.0.1:3001/mcp
MCP_TOKEN     sk-mcp-*（只读令牌；绑定用户 + 项目）
```

先做连通性检查：

```bash
python scripts/check.py
```

## 六个任务入口（优先使用）

所有入口只读；`.items/.routes` 为完整记录分页，`next_cursor` 必须原样回传。游标绑定调用身份、项目、查询摘要、快照与有效期（10 分钟）；伪造、换账号、换项目、快照变化或过期都会要求重新查询。`total`、`complete`、`routes_complete`、`truncated_reason` 必须一并引用。

1. `describe_concept` — 查概念定义
   ```bash
   python scripts/retrieve.py describe --concept 数据库
   ```
   返回概念类型、定义、别名、父类/属性、关系与计数；找不到或歧义时按返回候选处理。

2. `resolve_objects` — 名称/编号解析为候选对象
   ```bash
   python scripts/retrieve.py resolve --query DB-A --kind 数据库
   ```
   同名多候选返回 `ambiguous=true` 和候选列表，不要猜；确认后用 `id`/`uri`。

3. `query_objects` — 筛选与计数
   ```bash
   python scripts/retrieve.py objects --kind 数据库 --limit 20
   ```
   按 `kind/class_label/label_contains/properties` 过滤，返回 `total` 与游标；属性默认省略，需要时加 `--properties`。

4. `query_relationships` — 关系、共享、路径
   ```bash
   python scripts/retrieve.py relationships --anchor DB-A --mode shared --resource-type 宿主机 --target-type 数据库
   python scripts/retrieve.py relationships --anchor 系统甲 --mode paths --target GROUP-1 --max-hops 4
   ```
   结构化输入（推荐）：`anchor_ids`、`target_ids`、`target_types`、`predicate`/`predicate_id`、`direction`、`shared_condition`、`hops`、`budget_ms`；可省略自然语言问题。
   统一返回 `status/intent/scope/targets/target_ids/total/coverage/routes/inferences/complete/next_cursor`；`edges` 保持原文方向，共享候选只证明共同关联，不证明直接调用/同一实物。`coverage.targets_total/targets_listed/routes_total/routes_returned/route_semantics` 区分全部目标集合与每目标代表路径。

5. `get_evidence` — 原文定位
   ```bash
   python scripts/retrieve.py evidence --object-id 123
   python scripts/retrieve.py evidence --document-id 1 --chunk-index 0
   ```
   返回来源文件、切片、字符范围、定位器与短摘录；超长记录只返回摘要 + `ref_id`，可继续翻页或按位置读取。

6. `explain_result` — 解释一次问答或规则
   ```bash
   python scripts/retrieve.py explain --history-id 42
   python scripts/retrieve.py explain --rule-id 3
   ```
   返回结果状态、快照、覆盖边界、工具轨迹与规则前提，不返回模型私有推理。

## 回答规则

1. 先给结论和总数；再给分组/路径/对象；最后给证据定位。
2. 只能引用本轮工具实际返回的对象/路径/证据 ID；不得用语义相似补造关系。
3. 共享关系按 `basis` 区分同一实例与字段匹配候选；未命中要说明“当前范围未记录”，不得说成绝对不存在。
4. 分页必须跟随 `next_cursor` 取到 `complete=true`，游标报错就重新查询，不得拼接旧结果。
5. 计数/分组以 `total` 和工具分页汇总为准；未完整覆盖时明确写出 `complete=false` 与 `truncated_reason`。
6. 权限由服务端强制；跨项目、跨账号、撤销令牌或伪造参数都会被拒绝。只读令牌不能调用写工具。

## 兼容旧工具

旧客户端仍可调用 `graph_schema_get`、`entity_find`、`neighbors_get`、`paths_find`、`query_facts` 等只读别名；新集成统一使用上面六个任务入口。写入工具仅对 `can_write` 令牌暴露且不能用于已发布项目。
