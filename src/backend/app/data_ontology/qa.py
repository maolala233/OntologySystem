# SPDX-License-Identifier: Apache-2.0
"""结构化数据本体的问答链路（对齐 auto-ontology 的取数流程）。

步骤与 auto-ontology 一致：
1. **解析业务术语**：把问题映射到已编译的 Term / 属性 / 指标（向量召回 + 关键词 + LLM 选表）；
2. **拼接连接路径**：在 `sem_relationships` 的关系图上求连接候选表的生成树，产出 JOIN 骨架；
3. **生成 SQL**：LLM 按术语、物理列、JOIN 骨架写一条只读 SQL；
4. **校验过滤值**：把 SQL 里的文本字面量拿去数据里核对，能纠正的自动纠正（大小写/片段）；
5. **执行查询**：只读连接器执行，行数上限兜底；
6. **组织答案**：按提问语言成文，并回写查询历史（这就是 `source=history` 指标的来源）。

整条链路不改动文档本体（非结构化）的任何代码路径。
"""

from __future__ import annotations

import dataclasses
import logging
import re
import time
from typing import Any

from app.data_ontology import prompts
from app.data_ontology.llm import invoke_json
from app.data_ontology.models import DataCatalogColumn, DataCatalogTable, SemTableTerm
from app.data_ontology.service import DataOntologyError, DataOntologyService

logger = logging.getLogger(__name__)

#: 只允许只读语句
_WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|grant|revoke|truncate|copy|call|do|merge|vacuum|attach|detach)\b",
    re.IGNORECASE,
)
_FORBIDDEN_ANYWHERE = re.compile(
    r"\b(insert\s+into|update\s+\w+\s+set|delete\s+from|drop\s+(table|schema|database))\b",
    re.IGNORECASE,
)
_LITERAL = re.compile(r"'([^']{1,200})'")
_COLUMN_LITERAL = re.compile(
    r'(?:(?P<alias>[A-Za-z_]\w*)\s*\.\s*)?["`\[]?(?P<col>[A-Za-z_\u4e00-\u9fff][\w\u4e00-\u9fff]*)["`\]]?'
    r"\s*(?P<op>=|LIKE|ILIKE|IN)\s*\(?\s*'(?P<value>[^']{1,200})'",
    re.IGNORECASE,
)
_CJK = re.compile(r"[\u4e00-\u9fff]")

#: 行数上限
DEFAULT_MAX_ROWS = 200

#: 目录表数不超过它就不额外调一次 LLM 选表：召回结果已足够，省一跳 8–20 秒
PLAN_LLM_MIN_TABLES = 12


class QAError(DataOntologyError):
    """问答链路可预期的失败（问题本身无法回答、SQL 不合法等）。"""


@dataclasses.dataclass
class Step:
    name: str
    status: str
    detail: str = ""
    data: dict[str, Any] | None = None
    ms: float | None = None

    def as_dict(self) -> dict[str, Any]:
        out = {"name": self.name, "status": self.status, "detail": self.detail}
        if self.ms is not None:
            out["ms"] = round(self.ms, 1)
        if self.data:
            out["data"] = self.data
        return out


def validate_readonly_sql(sql: str) -> str:
    """静态校验：单条只读 SELECT；返回去掉代码围栏/尾分号的 SQL。"""
    text = (sql or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"```\s*$", "", text).strip()
    # 去掉行注释与块注释后再看语句体
    body = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    body = re.sub(r"--[^\n]*", " ", body)
    body = body.strip().rstrip(";").strip()
    if not body:
        raise QAError("模型没有给出 SQL")
    if not re.match(r"^(select|with)\b", body, re.IGNORECASE):
        raise QAError("只允许 SELECT / WITH 查询")
    # 字符串字面量里可能出现 deleted / update 这类业务词（status='deleted'），
    # 先把字面量抹成空串再做关键字与分号扫描，避免误杀合法查询。
    masked = re.sub(r"'(?:[^']|'')*'", "''", body)
    if ";" in masked:
        raise QAError("只允许单条语句")
    if _FORBIDDEN_ANYWHERE.search(masked) or _WRITE_KEYWORDS.search(masked):
        raise QAError("查询里出现了写操作关键字")
    return body


def detect_language(text: str) -> str:
    return "zh" if _CJK.search(text or "") else "en"


class StructuredQA:
    """结构化数据本体的问答编排器。"""

    def __init__(
        self,
        service: DataOntologyService,
        project_id: int,
        source_id: int | None = None,
        llm: Any | None = None,
        sql_llm: Any | None = None,
    ):
        self.service = service
        self.project_id = project_id
        self.llm = llm if llm is not None else service.llm
        # SQL 生成用"会思考"的模型：关闭思考后 SQL 更快，但多条件/多跳问题会丢条件
        # 或选错连接路径（2026-12-11 实测 WWI：588.80 → 空结果 / 2294 万）。
        # 选表与成文两跳可以关思考（简单判定 + 纯文字组织），省 3–10 秒。
        self.sql_llm = sql_llm if sql_llm is not None else self.llm
        self.source, self.warnings = self._pick_source(source_id)
        self.connector = service._connector_for(self.source)  # noqa: SLF001 — 同包内部协作
        self.dialect = getattr(self.connector, "dialect", self.source.dialect)
        self._terms = service.list_terms(project_id, self.source.id)
        self._tables = self._load_tables()
        self._relationships = [
            rel
            for rel in service.list_relationships(project_id, self.source.id)
            if rel.get("source_table") and rel.get("target_table")
        ]
        self._metrics = service.list_metrics(project_id, self.source.id)

    # -- 初始化 ---------------------------------------------------------
    def _pick_source(self, source_id: int | None):
        warnings: list[str] = []
        if source_id is not None:
            return self.service.get_source(source_id), warnings
        compiled: list[tuple[int, Any]] = []
        for src in self.service.list_sources(self.project_id):
            if self.service.list_terms(self.project_id, src.id):
                compiled.append((len(self.service.list_terms(self.project_id, src.id)), src))
        if not compiled:
            raise QAError("项目里还没有编译好的结构化本体，请先完成构建")
        compiled.sort(key=lambda item: item[0], reverse=True)
        if len(compiled) > 1:
            warnings.append(
                f"项目有 {len(compiled)} 个已编译数据源，默认使用 {compiled[0][1].name}"
            )
        return compiled[0][1], warnings

    def _load_tables(self) -> dict[str, dict[str, Any]]:
        tables = (
            self.service.db.query(DataCatalogTable)
            .filter(DataCatalogTable.source_id == self.source.id)
            .order_by(DataCatalogTable.id)
            .all()
        )
        table_ids = [t.id for t in tables]
        columns = (
            self.service.db.query(DataCatalogColumn)
            .filter(DataCatalogColumn.table_id.in_(table_ids or [-1]))
            .order_by(DataCatalogColumn.ordinal)
            .all()
        )
        columns_by_table: dict[int, list[DataCatalogColumn]] = {}
        for col in columns:
            columns_by_table.setdefault(col.table_id, []).append(col)
        links = (
            self.service.db.query(SemTableTerm)
            .filter(SemTableTerm.table_id.in_(table_ids or [-1]))
            .all()
        )
        term_by_table = {link.table_id: link.term_id for link in links}
        term_by_id = {term["id"]: term for term in self._terms}
        out: dict[str, dict[str, Any]] = {}
        for table in tables:
            term = term_by_id.get(term_by_table.get(table.id, ""))
            pk_columns = {str(name) for name in (table.pk or [])}
            out[table.table_name] = {
                "id": table.id,
                "schema": table.schema_name,
                "name": table.table_name,
                "row_count": table.row_count,
                "term_name": (term or {}).get("name"),
                "description": (term or {}).get("description"),
                "columns": [
                    {
                        "name": col.column_name,
                        "data_type": col.data_type,
                        "is_pk": col.column_name in pk_columns,
                        "fk": (
                            f"{col.fk_target_table}.{col.fk_target_column}"
                            if col.fk_target_table
                            else None
                        ),
                        "business_name": self._business_name(term, col.column_name),
                        "description": col.description,
                    }
                    for col in columns_by_table.get(table.id, [])
                ],
            }
        return out

    @staticmethod
    def _business_name(term: dict[str, Any] | None, column: str) -> str | None:
        if not term:
            return None
        for attr in term.get("attributes", []):
            if attr.get("source_column") == column:
                return attr.get("display_name") or attr.get("name")
        return None

    # -- 关系图 ---------------------------------------------------------
    def _fk_rank(self, rel: dict[str, Any]) -> tuple[int, str]:
        """同一对表有多条外键时的偏好：FK 列名与目标主键同名（CustomerID→CustomerID）
        优先于带前缀的变体（BillToCustomerID→CustomerID）。WWI 里 Invoices 同时声明了
        CustomerID 和 BillToCustomerID 两条外键，取错一条客户归属就变了，答案会差 4 倍。
        """
        source_col = str(rel.get("source_column") or "")
        target_col = str(rel.get("target_column") or "")
        if source_col and source_col == target_col:
            return (0, source_col)
        if target_col and source_col.endswith(target_col):
            return (1, source_col)
        return (2, source_col)

    def _declared_fk_edges(self) -> list[dict[str, Any]]:
        """目录里声明的外键（DDL 里真实存在的那批）。

        语义关系同一对表只保留一条（编译期的 default join），WWI 这种
        `Invoices.CustomerID` 与 `Invoices.BillToCustomerID` 都指向 Customers 的表，
        留下的可能是带前缀那条；问答要用目录里全部 FK 做候选，再按 `_fk_rank` 挑。
        """
        edges: list[dict[str, Any]] = []
        for name, meta in self._tables.items():
            for col in meta.get("columns", []):
                fk = col.get("fk")
                if not fk or "." not in str(fk):
                    continue
                target_table, _, target_column = str(fk).partition(".")
                if target_table not in self._tables:
                    continue
                edges.append(
                    {
                        "source_table": name,
                        "source_column": col["name"],
                        "target_table": target_table,
                        "target_column": target_column,
                        "method": "declared",
                        "use_in_join_paths": True,
                    }
                )
        return edges

    def _relationship_graph(self) -> dict[str, list[dict[str, Any]]]:
        graph: dict[str, list[dict[str, Any]]] = {}
        merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for rel in [*self._declared_fk_edges(), *self._relationships]:
            if rel.get("use_in_join_paths") is False:
                continue
            left, right = rel["source_table"], rel["target_table"]
            if left not in self._tables or right not in self._tables:
                continue
            key = (left, str(rel["source_column"]), right, str(rel["target_column"]))
            merged.setdefault(key, rel)
        ordered = sorted(merged.values(), key=self._fk_rank)
        for rel in ordered:
            left, right = rel["source_table"], rel["target_table"]
            graph.setdefault(left, []).append(
                {
                    "to": right,
                    "join": (
                        rel["source_table"],
                        rel["source_column"],
                        rel["target_table"],
                        rel["target_column"],
                    ),
                    "method": rel.get("method"),
                }
            )
            graph.setdefault(right, []).append(
                {
                    "to": left,
                    "join": (
                        rel["source_table"],
                        rel["source_column"],
                        rel["target_table"],
                        rel["target_column"],
                    ),
                    "method": rel.get("method"),
                }
            )
        return graph

    def _steiner_tree(
        self, required: list[str], graph: dict[str, list[dict[str, Any]]]
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """把必选表连成一棵树：贪心多源 BFS，缺表时加最短路上的中间表。"""
        required = [name for name in required if name in self._tables]
        if not required:
            return [], []
        # 以行数最大（事实表嫌疑最大）的必选表为根
        seed = max(required, key=lambda name: self._tables[name].get("row_count") or 0)
        nodes = [seed]
        edges: list[dict[str, Any]] = []
        pending = [name for name in required if name != seed]
        while pending:
            target = pending[0]
            if target in nodes:
                pending.pop(0)
                continue
            path = self._bfs_path(set(nodes), target, graph)
            if not path:
                self.warnings.append(f"表 {target} 无法通过已确认关系连到主表，已忽略")
                pending.pop(0)
                continue
            for hop in path:
                edge = hop["edge"]
                if hop["node"] in nodes:
                    continue
                nodes.append(hop["node"])
                edges.append(edge)
            pending = [name for name in pending if name not in nodes]
        return nodes, edges

    @staticmethod
    def _bfs_path(
        sources: set[str], target: str, graph: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """多源 BFS：从 sources 集合出发找到 target，返回沿途 hop 列表。"""
        if target in sources:
            return []
        queue: list[tuple[str, list[dict[str, Any]]]] = [(node, []) for node in sources]
        seen = set(sources)
        while queue:
            node, hops = queue.pop(0)
            for link in graph.get(node, []):
                if link["to"] in seen:
                    continue
                next_hops = hops + [
                    {"node": link["to"], "edge": {"from": node, "to": link["to"], "join": link["join"]}}
                ]
                if link["to"] == target:
                    return next_hops
                seen.add(link["to"])
                queue.append((link["to"], next_hops))
        return []

    def _build_skeleton(
        self, table_names: list[str], graph: dict[str, list[dict[str, Any]]]
    ) -> tuple[list[str], list[dict[str, Any]], str]:
        nodes, edges = self._steiner_tree(table_names, graph)
        aliases = {name: f"t{index + 1}" for index, name in enumerate(nodes)}
        lines: list[str] = []
        if nodes:
            lines.append(f"FROM {self._qualified(nodes[0])} AS {aliases[nodes[0]]}")
        for edge in edges:
            left, right = edge["from"], edge["to"]
            left_col, right_col = edge["join"][1], edge["join"][3]
            if edge["join"][0] != left:  # 关系方向与遍历方向相反时交换列
                left_col, right_col = right_col, left_col
            lines.append(
                f"JOIN {self._qualified(right)} AS {aliases[right]} "
                f"ON {aliases[right]}.{self.connector.quote_column(right_col)} = "
                f"{aliases[left]}.{self.connector.quote_column(left_col)}"
            )
        return nodes, edges, "\n".join(lines)

    def _qualified(self, table_name: str) -> str:
        meta = self._tables[table_name]
        return self.connector.qualify(meta.get("schema"), table_name)

    # -- 选表 -----------------------------------------------------------
    def _keyword_tables(self, question: str) -> dict[str, float]:
        """把问题文本与 Term/属性名做包含匹配，作为向量召回的补充。"""
        lowered = (question or "").casefold()
        scores: dict[str, float] = {}
        if len(lowered) < 2:
            return scores
        for name, meta in self._tables.items():
            hit = 0.0
            for label in (meta.get("term_name"), name):
                if label and str(label).casefold() in lowered:
                    hit = max(hit, 1.0)
            for col in meta.get("columns", []):
                for label in (col.get("business_name"), col.get("name"), col.get("description")):
                    if label and len(str(label)) >= 2 and str(label).casefold() in lowered:
                        hit = max(hit, 0.6)
                        break
                if hit >= 1.0:
                    break
            if hit:
                scores[name] = hit
        return scores

    def _vector_tables(self, question: str, top_k: int = 12) -> dict[str, float]:
        if not self.service.vector:
            return {}
        try:
            hits = self.service.vector.search(
                self.project_id, question, top_k=top_k, kinds={"Term", "ColumnAttribute", "Metric"}
            )
        except Exception as exc:  # noqa: BLE001 — 向量服务不可用不影响问答
            logger.warning("[data-ontology] 向量召回失败: %s", exc)
            return {}
        term_name_by_id = {term["id"]: term.get("name") for term in self._terms}
        table_by_term_name = {
            meta["term_name"]: name
            for name, meta in self._tables.items()
            if meta.get("term_name")
        }
        attr_table: dict[str, str] = {}
        for term in self._terms:
            table = table_by_term_name.get(term.get("name") or "")
            for attr in term.get("attributes", []):
                if table:
                    attr_table[attr["id"]] = table
        scores: dict[str, float] = {}
        for hit in hits:
            if hit.get("source_id") != self.source.id:
                continue
            label = hit.get("label")
            score = float(hit.get("score") or 0.0)
            table = None
            if label == "Term":
                table = table_by_term_name.get(term_name_by_id.get(hit.get("id")) or "")
            elif label == "ColumnAttribute":
                table = attr_table.get(hit.get("id"))
            if table:
                scores[table] = max(scores.get(table, 0.0), score)
        return scores

    def _select_tables(self, question: str) -> tuple[list[str], Step]:
        started = time.perf_counter()
        keyword = self._keyword_tables(question)
        # 小目录本来就会「全给」，向量召回那一跳（~2 秒）省掉
        vector = {} if len(self._tables) <= PLAN_LLM_MIN_TABLES else self._vector_tables(question)
        combined: dict[str, float] = {}
        for name, score in keyword.items():
            combined[name] = max(combined.get(name, 0.0), score * 2.0)
        for name, score in vector.items():
            combined[name] = max(combined.get(name, 0.0), score)
        ranked = sorted(combined.items(), key=lambda item: item[1], reverse=True)
        shortlist = [name for name, _ in ranked[:14]] or list(self._tables)
        if len(self._tables) <= 24:
            shortlist = list(self._tables)

        shortlist_set = set(shortlist)
        catalogue: list[dict] = []
        for name in self._tables:
            brief = self._table_brief(name)
            if name not in shortlist_set:
                # 长尾表：只报列名，保证模型知道「库里还有什么」，又不撑爆提示词
                brief["columns"] = [col["name"] for col in brief["columns"]]
            else:
                # 选表只需要知道"有哪些属性"，列类型/说明留给生成 SQL 那一步；
                # 提示词小一半，这一跳在 WWI（31 张表）上能省下约 5–8 秒
                brief["columns"] = [
                    (col.get("display_name") or col["name"]) for col in brief["columns"]
                ]
            catalogue.append(brief)
        picked: list[str] = []
        reason = ""
        # 小目录（≤ PLAN_LLM_MIN_TABLES 张表）不值得为"选表"多花一次 LLM：
        # 关键词/向量召回已经把范围缩到很近，直接把召回表交给 SQL 生成，
        # 省掉 8–20 秒的一跳（2026-12-11 实测中文库 4 张表、整链 3 跳里最长的一跳就是它）
        if self.llm is not None and len(self._tables) > PLAN_LLM_MIN_TABLES:
            payload = invoke_json(
                self.llm,
                prompts.QA_PLAN_SYSTEM,
                prompts.qa_plan_user_prompt(question, catalogue),
                prompts.QA_PLAN_JSON_SCHEMA,
            )
            if payload:
                if payload.get("answerable") is False:
                    raise QAError(
                        "当前本体无法回答这个问题："
                        + str(payload.get("reason") or "缺少相关业务术语")
                    )
                for name in payload.get("tables") or []:
                    clean = str(name).strip().strip('"')
                    if clean in self._tables and clean not in picked:
                        picked.append(clean)
                    else:
                        for alias, meta in self._tables.items():
                            if (meta.get("term_name") or "") == clean and alias not in picked:
                                picked.append(alias)
                                break
                reason = str(payload.get("reason") or "")
                measure = str(payload.get("measure") or "").strip()
                if measure:
                    reason = (reason + f"（度量：{measure}）").strip("（）") if reason else f"度量：{measure}"
        else:
            # 目录小：给全量。表少时"全给"比"只给召回命中的"更准——
            # 2026-12-11 实测：中文库 4 张表问「某地某品类的订单数」，召回只命中
            # 订单表，城市/品类在客户表与商品表上，模型于是把这两个条件丢掉了
            picked = list(self._tables)
            reason = f"目录较小（{len(self._tables)} 张表），整体交给 SQL 生成以保证维度表可用"
        if not picked:
            picked = shortlist[:6]
            reason = reason or "无 LLM，按关键词/向量召回取前几张表"
        step = Step(
            name="解析业务术语",
            status="ok",
            detail="、".join(
                (self._tables[name].get("term_name") or name) for name in picked
            ),
            data={
                "tables": picked,
                "reason": reason,
                "recall": {
                    "keyword": sorted(keyword),
                    "vector": sorted(vector),
                },
            },
            ms=(time.perf_counter() - started) * 1000,
        )
        return picked, step

    def _table_brief(self, name: str) -> dict[str, Any]:
        meta = self._tables[name]
        return {
            "name": name,
            "term_name": meta.get("term_name"),
            "description": meta.get("description"),
            "columns": meta.get("columns", []),
        }

    def _expand_related(
        self, tables: list[str], graph: dict[str, list[dict[str, Any]]]
    ) -> list[str]:
        """把已选表的一跳邻居补进来（只对小目录生效）。

        业务问句里的维度条件（城市、品类、客户等级）常常挂在事实表的维表上：
        只给事实表，模型要么丢掉条件、要么自己编 JOIN。表少时补一跳既保证骨架里
        有这些维表，又不撑大提示词。

        大目录（> PLAN_LLM_MIN_TABLES）不补：那里的表由选表 LLM 决定，机器补出来的
        一跳邻居会把另一张事实表（WWI 的 warehouse_stockitemtransactions）拉进来，
        反而把 SQL 带偏（2026-12-11 实测：金额从 588.8 变成 2294 万）。
        """
        if len(self._tables) > PLAN_LLM_MIN_TABLES or len(self._tables) <= len(tables):
            return tables
        picked = list(tables)
        picked_set = set(picked)
        for name in list(tables):
            for link in graph.get(name, []):
                neighbor = link["to"]
                if neighbor in picked_set or neighbor not in self._tables:
                    continue
                picked.append(neighbor)
                picked_set.add(neighbor)
        return picked

    # -- SQL -----------------------------------------------------------
    def _generate_sql(
        self, question: str, tables: list[str], skeleton: str, aliases: dict[str, str]
    ) -> tuple[str, str, list[dict[str, Any]], list[str]]:
        payload_tables = []
        for name in tables:
            meta = self._tables[name]
            payload_tables.append(
                {
                    "name": name,
                    "alias": aliases.get(name),
                    "term_name": meta.get("term_name"),
                    "row_count": meta.get("row_count"),
                    "columns": meta.get("columns", []),
                }
            )
        metrics = [
            {"name": metric["name"], "expression": metric["expression"]}
            for metric in self._metrics[:12]
        ]
        if self.sql_llm is None:
            raise QAError("未配置 LLM，无法生成 SQL（可先用「指标」页的现成口径）")
        # 小目录（≤ PLAN_LLM_MIN_TABLES 张表）整库都给到了模型，SQL 只是照着写，
        # 关掉思考既准又快（中文库 4 张表：11–17 秒 → 3–4 秒，答案一致）；
        # 大目录要多跳选表选路径，必须保留思考，否则会丢条件/走错连接（WWI 实测）。
        sql_llm = self.sql_llm if len(self._tables) > PLAN_LLM_MIN_TABLES else (self.llm or self.sql_llm)
        payload = invoke_json(
            sql_llm,
            prompts.QA_SQL_SYSTEM,
            prompts.qa_sql_user_prompt(
                question, self.dialect, payload_tables, skeleton, metrics
            ),
            prompts.QA_SQL_JSON_SCHEMA,
        )
        if not payload or not payload.get("sql"):
            raise QAError("模型没有返回 SQL")
        filters = [f for f in (payload.get("filters") or []) if isinstance(f, dict)]
        unmapped = [str(u) for u in (payload.get("unmapped") or []) if str(u).strip()]
        return str(payload["sql"]), str(payload.get("explanation") or ""), filters, unmapped

    @staticmethod
    def _missing_filter_columns(sql: str, filters: list[dict[str, Any]]) -> list[str]:
        """模型说它用了某列筛选，但 SQL 里根本没出现该列 → 条件被丢了。

        关闭思考模式后模型明显变快，但也更容易"少加一个 WHERE"。这里用模型自己
        报的 filters 做确定性核对：说得出来的列必须在 SQL 文本里出现，
        否则触发一次带反馈的重写。
        """
        text = (sql or "").lower()
        missing: list[str] = []
        for item in filters:
            column = str(item.get("column") or "").strip()
            condition = str(item.get("condition") or "").strip()
            if not column:
                if condition:
                    missing.append(condition)
                continue
            if column.lower() not in text:
                missing.append(condition or column)
        return missing

    def _generate_sql_with_repair(
        self, question: str, tables: list[str], skeleton: str, aliases: dict[str, str]
    ) -> tuple[str, str, list[str]]:
        notes: list[str] = []
        sql, explanation, filters, unmapped = self._generate_sql(
            question, tables, skeleton, aliases
        )
        missing = self._missing_filter_columns(sql, filters)
        if missing:
            notes.append("补条件重写：" + "、".join(missing[:4]))
            retry_question = (
                question
                + "\n\n注意：上一次生成的 SQL 漏掉了问题里的这些限定条件："
                + "、".join(missing)
                + "。必须为每个条件都加上 WHERE/HAVING 谓词，写在 filters 里，不要省略。"
            )
            sql2, explanation2, filters2, _ = self._generate_sql(
                retry_question, tables, skeleton, aliases
            )
            # 重写后仍漏条件就保留原 SQL（至少有结果），把缺的条件记在 notes 里
            if not self._missing_filter_columns(sql2, filters2):
                sql, explanation = sql2, explanation2
        try:
            return validate_readonly_sql(sql), explanation, notes
        except QAError as exc:
            notes.append(f"首次生成的 SQL 被拒（{exc}），已重试")
            sql, explanation, _filters, _unmapped = self._generate_sql(
                question + f"\n\n注意：上一次生成的 SQL 被校验拒绝（{exc}），请只给一条只读 SELECT。",
                tables,
                skeleton,
                aliases,
            )
            return validate_readonly_sql(sql), explanation, notes

    # -- 过滤值校验 -----------------------------------------------------
    def _alias_map(self, aliases: dict[str, str]) -> dict[str, str]:
        return {alias: name for name, alias in aliases.items()}

    def _validate_literals(
        self, sql: str, aliases: dict[str, str]
    ) -> tuple[str, Step]:
        alias_to_table = self._alias_map(aliases)
        corrections: list[dict[str, str]] = []
        missing: list[dict[str, str]] = []
        for match in _COLUMN_LITERAL.finditer(sql):
            alias = match.group("alias")
            column = match.group("col")
            value = match.group("value")
            table = alias_to_table.get(alias) if alias else None
            if table is None:
                table = self._guess_table_for_column(column, list(alias_to_table.values()))
            if table is None or not value.strip():
                continue
            real = self._lookup_value(table, column, value)
            if real is None:
                missing.append({"table": table, "column": column, "value": value})
                continue
            if real != value:
                sql = sql.replace(f"'{value}'", f"'{real}'", 1)
                corrections.append({"value": value, "replaced_by": real, "column": column})
        status = "warn" if missing else "ok"
        detail_parts = []
        if corrections:
            detail_parts.append(
                "修正过滤值：" + "、".join(f"{c['value']}→{c['replaced_by']}" for c in corrections[:4])
            )
        if missing:
            detail_parts.append(
                "数据里没找到：" + "、".join(f"{m['value']}" for m in missing[:4])
            )
        if not detail_parts:
            detail_parts.append("过滤值均在数据中核对通过" if _LITERAL.search(sql) else "无需核对过滤值")
        return sql, Step(
            name="校验过滤值",
            status=status,
            detail="；".join(detail_parts),
            data={"corrections": corrections, "missing": missing},
        )

    def _guess_table_for_column(self, column: str, tables: list[str]) -> str | None:
        hits = [
            name
            for name in tables
            if any(
                col["name"].casefold() == column.casefold()
                for col in self._tables.get(name, {}).get("columns", [])
            )
        ]
        return hits[0] if len(hits) == 1 else None

    def _lookup_value(self, table: str, column: str, value: str) -> str | None:
        """在真实数据里找这个文本（片段匹配也算命中），返回库里实际存储的写法。"""
        meta = self._tables.get(table)
        if not meta:
            return None
        if not any(col["name"].casefold() == column.casefold() for col in meta.get("columns", [])):
            return None
        qualified = self._qualified(table)
        quoted = self.connector.quote_column(column)
        sql = (
            f"SELECT DISTINCT {quoted} AS v FROM {qualified} "
            f"WHERE CAST({quoted} AS TEXT) LIKE '%{value.replace('%', '')}%' LIMIT 5"
        )
        try:
            frame = self.connector.query_df(sql)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[data-ontology] 过滤值核对失败 %s.%s: %s", table, column, exc)
            return None
        values = [str(v) for v in frame["v"].tolist() if v is not None]
        if not values:
            return None
        for candidate in values:
            if candidate.casefold() == value.casefold():
                return candidate
        return values[0] if len(values) == 1 else value

    # -- 执行 -----------------------------------------------------------
    def _execute(self, sql: str, max_rows: int) -> tuple[list[str], list[list], float]:
        statement = sql
        if not re.search(r"\blimit\b", statement, re.IGNORECASE):
            statement = f"{statement}\nLIMIT {int(max_rows)}"
        started = time.perf_counter()
        if hasattr(self.connector, "execute_readonly"):
            columns, rows = self.connector.execute_readonly(statement, max_rows=max_rows)
        else:
            frame = self.connector.query_df(statement)
            columns = [str(c) for c in frame.columns]
            rows = frame.head(max_rows).values.tolist()
        elapsed = (time.perf_counter() - started) * 1000
        return columns, rows, elapsed

    # -- 答案 -----------------------------------------------------------
    def _compose_answer(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[list],
        notes: list[str],
    ) -> str:
        if self.llm is not None and rows:
            payload = invoke_json(
                self.llm,
                prompts.QA_ANSWER_SYSTEM,
                prompts.qa_answer_user_prompt(question, sql, columns, rows, notes),
                prompts.QA_ANSWER_JSON_SCHEMA,
            )
            if payload and payload.get("answer"):
                return str(payload["answer"]).strip()
        return self._fallback_answer(question, columns, rows, notes)

    def _fallback_answer(
        self, question: str, columns: list[str], rows: list[list], notes: list[str]
    ) -> str:
        zh = detect_language(question) == "zh"
        if not rows:
            return "查询没有返回数据。" if zh else "The query returned no rows."
        if len(rows) == 1 and len(columns) == 1:
            value = rows[0][0]
            head = f"{columns[0]}：{value}" if zh else f"{columns[0]}: {value}"
            return "；".join([head] + notes) if zh else "; ".join([head] + notes)
        if len(rows) == 1:
            pairs = [
                f"{col}={row[i]}"
                for i, col in enumerate(columns)
                for row in [rows[0]]
                if row[i] is not None
            ]
            body = "；".join(pairs)
            return (f"查询结果：{body}" if zh else f"Result: {body}")
        head = (
            f"共 {len(rows)} 行，前 3 行："
            if zh
            else f"{len(rows)} rows, first 3:"
        )
        preview = " | ".join(
            ", ".join(f"{col}={row[i]}" for i, col in enumerate(columns))
            for row in rows[:3]
        )
        return f"{head}\n{preview}"

    # -- 主流程 ---------------------------------------------------------
    def ask(
        self,
        question: str,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
        on_step: Any | None = None,
    ) -> dict[str, Any]:
        """同步问答。on_step(step_dict, all_steps) 用于把进度实时推给前端。"""
        question = (question or "").strip()
        if not question:
            raise QAError("问题不能为空")
        started = time.perf_counter()
        steps: list[Step] = []

        def emit(step: Step) -> None:
            steps.append(step)
            if on_step is not None:
                try:
                    on_step(step.as_dict(), [s.as_dict() for s in steps])
                except Exception as exc:  # noqa: BLE001 — 进度回调不能影响问答本身
                    logger.warning("[data-ontology][qa] 进度回调失败：%s", exc)

        language = detect_language(question)
        if self.warnings:
            emit(Step(name="选择数据源", status="warn", detail="；".join(self.warnings)))
        else:
            emit(
                Step(
                    name="选择数据源",
                    status="ok",
                    detail=f"{self.source.name}（{self.dialect}，{len(self._tables)} 张表 / "
                    f"{len(self._terms)} 个 Term）",
                )
            )

        tables, plan_step = self._select_tables(question)
        emit(plan_step)

        graph = self._relationship_graph()
        # 补一跳维表：问句里的城市/品类等条件就在这些表上（骨架里没有就只能丢条件）
        expanded = self._expand_related(tables, graph)
        if len(expanded) > len(tables):
            plan_step.detail = f"{plan_step.detail}（关联维表：{'、'.join(expanded[len(tables):])}）"
            tables = expanded
        nodes, edges, skeleton = self._build_skeleton(tables, graph)
        aliases = {name: f"t{index + 1}" for index, name in enumerate(nodes)}
        if edges:
            # 按连接树的节点顺序展示路径（edges 里的 from 会重复，直接用树节点更准）
            path_text = " → ".join(
                (self._tables[name].get("term_name") or name) for name in nodes
            )
        else:
            path_text = "单表查询，无需连接"
        emit(
            Step(
                name="拼接连接路径",
                status="ok" if nodes else "warn",
                detail=path_text,
                data={"tables": nodes, "joins": [e["join"] for e in edges], "skeleton": skeleton},
            )
        )
        if not nodes:
            raise QAError("问题涉及的表没有可用连接路径")

        mark = time.perf_counter()
        sql, explanation, repair_notes = self._generate_sql_with_repair(
            question, tables, skeleton, aliases
        )
        sql_ms = (time.perf_counter() - mark) * 1000
        emit(
            Step(
                name="生成 SQL",
                status="ok",
                detail=explanation or "已按术语与连接路径生成只读查询",
                data={"sql": sql, "notes": repair_notes},
                ms=sql_ms,
            )
        )

        mark = time.perf_counter()
        sql, literal_step = self._validate_literals(sql, aliases)
        literal_step.ms = (time.perf_counter() - mark) * 1000
        emit(literal_step)

        try:
            columns, rows, elapsed_ms = self._execute(sql, max_rows)
        except Exception as exc:  # noqa: BLE001 — 执行失败要把 SQL 交回给调用方排查
            emit(Step(name="执行查询", status="error", detail=str(exc)[:300]))
            raise QAError(f"SQL 执行失败：{exc}") from exc
        emit(
            Step(
                name="执行查询",
                status="ok",
                detail=f"返回 {len(rows)} 行，耗时 {elapsed_ms:.0f} ms",
                data={"row_count": len(rows)},
                ms=elapsed_ms,
            )
        )

        notes = [s.detail for s in steps if s.status == "warn" and s.detail]
        mark = time.perf_counter()
        answer = self._compose_answer(question, sql, columns, rows, notes)
        answer_ms = (time.perf_counter() - mark) * 1000
        emit(Step(name="组织答案", status="ok", detail=answer[:200], ms=answer_ms))

        try:
            self.service.record_query_history(self.source.id, sql, question)
            emit(
                Step(name="记录查询历史", status="ok", detail="已写入，可用于沉淀 SQL 指标")
            )
        except Exception as exc:  # noqa: BLE001
            emit(Step(name="记录查询历史", status="warn", detail=str(exc)[:200]))

        total_ms = round((time.perf_counter() - started) * 1000, 1)
        logger.info(
            "[data-ontology][qa] source=%s 表=%d 术语解析=%.0fms SQL=%.0fms 过滤值=%.0fms "
            "执行=%.0fms 成文=%.0fms 合计=%.0fms",
            self.source.id,
            len(self._tables),
            plan_step.ms or 0,
            sql_ms,
            literal_step.ms or 0,
            elapsed_ms,
            answer_ms,
            total_ms,
        )
        return {
            "question": question,
            "answer": answer,
            "language": language,
            "sql": sql,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "elapsed_ms": total_ms,
            "timings": {
                "plan_ms": round(plan_step.ms or 0, 1),
                "sql_ms": round(sql_ms, 1),
                "validate_ms": round(literal_step.ms or 0, 1),
                "exec_ms": round(elapsed_ms, 1),
                "answer_ms": round(answer_ms, 1),
                "total_ms": total_ms,
            },
            "dialect": self.dialect,
            "source": {"id": self.source.id, "name": self.source.name},
            "project_id": self.project_id,
            "terms": [
                {
                    "table": name,
                    "term": self._tables[name].get("term_name"),
                }
                for name in nodes
            ],
            "steps": [step.as_dict() for step in steps],
        }


def answer_question(
    service: DataOntologyService,
    project_id: int,
    question: str,
    *,
    source_id: int | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    llm: Any | None = None,
    sql_llm: Any | None = None,
    on_step: Any | None = None,
) -> dict[str, Any]:
    """供 API 层调用的入口。on_step 用于把进度实时推给前端（见 qa_jobs）。

    ``llm`` 负责选表与成文（可关闭思考换速度），``sql_llm`` 负责写 SQL（保留思考保精度）。
    """
    qa = StructuredQA(service, project_id, source_id=source_id, llm=llm, sql_llm=sql_llm)
    return qa.ask(question, max_rows=max_rows, on_step=on_step)
