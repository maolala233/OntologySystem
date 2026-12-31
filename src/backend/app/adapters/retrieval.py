# app/adapters/retrieval.py - GraphRAG 检索与问答（docs/design/07 §4）
# M5 实装：向量召回（Milvus，项目/知识域过滤表达式）+ 图扩展（行表 relations BFS）
# + proximity 融合 + 溯源引用（provenance_records evidence/char 定位）
# + LLM 接地答案（非流式 QAResult / 流式 token 生成器）。
# 本模块为 03 §15 新 QA 契约的后端（旧 services/rag_engine.py 已于 O1-B4 删除）。

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.infrastructure.database import Entity, ProvenanceRecord, Project, ReasoningResult, Relation, UploadedDocument
from app.infrastructure.llm_client import LLMClient
from app.infrastructure.vector_client import VectorStoreManager
from app.services.rule_scope import rule_label

logger = logging.getLogger(__name__)

# 单响应引用上限（07 §3.3：防超大响应；问答引用最多 10 条与旧链路一致）
MAX_SOURCES = 10
# 图事实在融合结果中的名额上限：结构化三元组仅作关系类问题的补充，
# 原文切片（向量/关键词）才是内容问答的主要证据来源
MAX_GRAPH_FACTS = 5  # 聚合引用（同主体谓词合并为一条清单）后，5 条足以覆盖枚举问题
# 语义推理引用名额上限：推理结果是推导产物（非已确认事实），只做补充证据，
# 不得挤占事实类引用；引用卡与 LLM 上下文中都带"语义推理"标注。
# 事实满额时为推理保留 2 个名额（事实压缩到 MAX_SOURCES-2）
MAX_INFERRED_SOURCES = 4
MAX_INFERRED_RESERVED = 2
# 已声明公理引用名额：公理是审核通过的结构约束（互斥/传递/函数性等），
# 问题命中相关类/关系名时才注入，属高信任约束证据（与事实同级）
MAX_AXIOM_SOURCES = 4
# FULLTEXT 索引可用性探测（进程内缓存；索引不存在时只 warn 一次并回退扫描）
_FT_INDEX_AVAILABLE: bool | None = None
# 单次请求内的嵌入调用计数（P0：嵌入请求单独统计，不混入聊天生成次数）
_EMBED_STATS: ContextVar[dict | None] = ContextVar("qa_embed_stats", default=None)

# ── 问答意图路由（2026-12-08）──
# 不同问题不需要跑全部通道：计数题靠类清单/属性分布，定义题靠原文，应急题靠
# 影响+步骤原文。按意图裁剪通道和上下文预算，既省时延也减少互相挤占。
_QA_INTENT_EMERGENCY = re.compile(r"(应急|预案|处置|救治|影响|故障|异常|切换|步骤)")
_QA_INTENT_COUNT = re.compile(r"(多少|几个|几项|几条|几种|数量|总数|统计|一共|共计|共多少)")
_QA_INTENT_LIST = re.compile(r"(哪些|哪个|清单|列表|列出|有什么|包含|枚举|所有|全部)")
_QA_INTENT_DEFINITION = re.compile(r"(是什么|指什么|含义|定义|作用|解释|介绍一下)")
_QA_INTENT_RULE = re.compile(r"(规则|约束|必填|不能为空|不得|必须|禁止|上限|下限|阈值|"
                             r"取值范围|枚举|校验|口径|标准|格式要求|多久|频率|周期|"
                             r"执行一次|定时)")
_QA_INTENT_RULE_LIST = re.compile(
    r"((有什么|有哪些|列出|列一下|查看|看看|全部|所有).{0,10}(规则|公理|约束))"
    r"|((规则|公理|约束).{0,8}(清单|列表|有哪些|全部|所有))")

_INTENT_PROFILES: dict[str, dict] = {
    # sources/graph_facts/inventory/axioms/rules: 融合阶段各通道名额
    # expand: 是否跑实体图扩展；prop: 是否跑属性分布；infer: 是否保留推理引用
    # budget: QA 上下文预算（字符）
    "rule_list": {"sources": 8, "graph_facts": 0, "inventory": 0, "axioms": 0,
                  "rules": 4, "expand": False, "prop": False, "infer": False,
                  "budget": 16000},
    "emergency": {"sources": 12, "graph_facts": 3, "inventory": 3, "axioms": 1,
                  "rules": 1, "expand": True, "prop": False, "infer": False,
                  "budget": 12000},
    "rule": {"sources": 8, "graph_facts": 1, "inventory": 2, "axioms": 1,
             "rules": 4, "expand": False, "prop": False, "infer": True,
             "budget": 9000},
    "count": {"sources": 8, "graph_facts": 2, "inventory": 3, "axioms": 0,
              "rules": 1, "expand": True, "prop": True, "infer": False,
              "budget": 7000},
    "list": {"sources": 10, "graph_facts": 5, "inventory": 3, "axioms": 1,
             "rules": 1, "expand": True, "prop": False, "infer": True,
             "budget": 12000},
    "definition": {"sources": 8, "graph_facts": 1, "inventory": 2, "axioms": 2,
                   "rules": 1, "expand": False, "prop": False, "infer": False,
                   "budget": 8000},
    "lookup": {"sources": 10, "graph_facts": 5, "inventory": 3, "axioms": 2,
               "rules": 1, "expand": True, "prop": False, "infer": True,
               "budget": 12000},
}


def _question_intent(question: str) -> str:
    q = question or ""
    if _QA_INTENT_RULE_LIST.search(q) and not _QA_INTENT_EMERGENCY.search(q):
        return "rule_list"
    if _QA_INTENT_RULE.search(q) and not _QA_INTENT_EMERGENCY.search(q):
        return "rule"
    if _QA_INTENT_EMERGENCY.search(q):
        return "emergency"
    if _QA_INTENT_COUNT.search(q):
        return "count"
    if _QA_INTENT_LIST.search(q):
        return "list"
    if _QA_INTENT_DEFINITION.search(q):
        return "definition"
    return "lookup"


def _intent_profile(question: str) -> tuple[str, dict]:
    intent = _question_intent(question)
    return intent, _INTENT_PROFILES[intent]


class RetrievedSource(BaseModel):
    """问答引用（[n] 标注的数据载体，char 定位供前端高亮）。"""

    doc_file: str
    quote: str
    char_start: int | None = None
    char_end: int | None = None
    ref_type: str = "vector_chunk"  # vector_chunk | graph_edge | graph_node | keyword_chunk | inference | axiom
    score: float = 0.0
    source_document_id: int | None = None  # 前端跳文档预览用
    chunk_index: int | None = None
    # 展示层结构化字段（2026-12-02，参考 qOntology 答案卡）：把技术 ref_type 翻译成
    # 业务分层「本体事实/业务规则/语义推理/文档证据」，并给证据卡提供 实体-关系 标题行；
    # 全部可选，检索/排序逻辑不读取这些字段。
    evidence_kind: str | None = None  # fact | rule | inference | document | tool
    subject: str | None = None
    predicate: str | None = None
    object: str | None = None
    object_count: int | None = None  # 聚合关系事实的对象总数
    class_label: str | None = None
    entities: list[str] = Field(default_factory=list)
    context_types: list[str] = Field(default_factory=list)
    context_labels: list[str] = Field(default_factory=list)
    path_details: list[dict] = Field(default_factory=list)
    # 结构化事实包（指南 §5.1，2026-12-16）：共享关系等查询的确定性结论
    # ——目标、共同对象、两侧路径、身份依据。模型组织语言、页面证据树与
    # 答案校验器共用同一份；不参与检索/排序。
    verified_claims: dict | None = None
    topology: dict | None = None
    path_chunks: list[int] = Field(default_factory=list)  # 分段 JSON 的节点和边可分居多个原文切片


class QAResult(BaseModel):
    answer: str
    sources: list[RetrievedSource] = Field(default_factory=list)
    reasoning_path: list[str] = Field(default_factory=list)
    # 检索过程卡片（前端逐步展示"怎么得到这个结果"）：每次查询动态不同
    retrieval_trace: list[dict] = Field(default_factory=list)
    confidence: float = 0.0
    model: str | None = None
    latency_ms: int = 0
    # O3-B15 QA 自修复：失败检测→换策略重试 ≤2 轮；repair_rounds>0 即发生过修复
    repair_rounds: int = 0
    failed: bool = False
    # 检索审计日志（P0）：命中实体、通道、预算、证据 ID、降级原因、生成次数、阶段耗时
    retrieval_log: dict = Field(default_factory=dict)
    # 统一输出契约 topology.v1（流式终态/非流式/历史/MCP 共用）
    result: dict | None = None


class RetrievalQuery(BaseModel):
    ops_view: bool = False
    retrieval_snapshot: str | None = Field(default=None, exclude=True)
    trace_id: str | None = Field(default=None, exclude=True)
    previous_scope: dict | None = Field(default=None, exclude=True)
    # 追问继承的已核验实体集合（P0.3）：跨项目/图谱版本变化/话题切换时清空
    previous_entities: list[dict] | None = Field(default=None, exclude=True)
    project_id: int
    question: str
    top_k: int = 12
    use_graph: bool = True
    use_inferred: bool = True  # 是否注入语义推理引用（来源标注区分，不与事实混排）
    include_candidates: bool = True
    # 兼容参数：未传（None）时由服务端 QA_DEFAULT_MODE 决定，默认 agent；
    # 显式 qa_mode 优先于 graph_agent。
    graph_agent: bool | None = None
    qa_mode: str | None = None  # grounded | agent
    max_expansion_hops: int = 128  # 有向搜索按需逐层扩展，普通邻域仍限两跳
    knowledge_domain: str | None = None  # 向量过滤表达式（权限隔离强制 project_id）
    # 结构化查询输入（锚点 ID、谓词、方向、目标类型、共享条件、深度、预算）；
    # 提供时契约/检索不依赖固定中文句式。Agent 与 MCP 共用同一字段。
    structured_spec: dict | None = Field(default=None, exclude=True)
    # Streaming cancellation event (threading.Event or callable is_set); set by SSE watcher.
    cancel_event: Any = Field(default=None, exclude=True)


def resolve_qa_mode(query: RetrievalQuery) -> str:
    """显式 qa_mode > 兼容 graph_agent > 服务端默认配置（QA_DEFAULT_MODE，缺省 agent）。"""
    mode = str(getattr(query, "qa_mode", None) or "").strip().lower()
    if mode in ("grounded", "agent"):
        return mode
    if getattr(query, "graph_agent", None) is True:
        return "agent"
    if getattr(query, "graph_agent", None) is False:
        return "grounded"
    configured = os.getenv("QA_DEFAULT_MODE", "agent").strip().lower()
    return "grounded" if configured == "grounded" else "agent"


def _milvus_expr(query: RetrievalQuery) -> str:
    """权限过滤表达式：**强制** project_id == 项目（07 §4 权限过滤），可选知识域。"""
    expr = f"project_id == {int(query.project_id)}"
    if query.knowledge_domain:
        # Milvus 表达式字符串只能用双引号；滤掉引号防注入
        domain = str(query.knowledge_domain).replace('"', "").replace("\\", "")
        if domain:
            expr += f' and domain == "{domain}"'
    return expr




def _label_parts(label: str) -> list[str]:
    """实体/类名的可匹配片段：全名 + 括号/连字符/斜杠等分隔出的业务片段。

    "电商管家系统-EMSS（一页纸运维V2.0）" → 电商管家系统 / EMSS / 一页纸运维V2.0。
    跨文档问答常只写系统缩写（EMSS/GTM），整名不在问题里，需要片段级链接。
    """
    raw = str(label or "").strip()
    if not raw:
        return []
    parts = [raw]
    for token in re.split(r"[\s\-_/（）()\[\]【】·:：,，、|]+", raw):
        token = token.strip()
        if len(token) >= 3 and token not in parts:
            parts.append(token)
    return parts


def _match_entities(db: Session, query: RetrievalQuery) -> list[Entity]:
    """问题与候选实体加权匹配（EvoOntology browse 打分思想）：
    label/别名整词命中（5+，长名更特异加分）> 属性值命中（4，编码/编号级锚点）。
    此前无差别子串命中，"PCOPCM 的评级"这类按编码提问永远引不上图谱。"""
    q = query.question.strip()
    if not q:
        return []
    # 完整名称命中时不再用共享前后缀扩展一批无关节点。避免读取整图的长属性。
    from sqlalchemy import func

    # 只按轻量字段排序。MySQL 对整行排序时，单个长 JSON 属性就可能耗尽 sort_buffer。
    candidates = (db.query(Entity.id, Entity.label)
                  .filter(Entity.project_id == query.project_id, Entity.is_class_node.is_(False),
                          Entity.status != "rejected",
                          func.instr(func.lower(q), func.lower(Entity.label)) > 0))
    exact = sorted((r for r in candidates if len(r.label.strip()) >= 2),
                   key=lambda r: (-len(r.label), r.id))[:8]
    if exact:
        matched = {e.id: e for e in db.query(Entity).filter(
            Entity.project_id == query.project_id, Entity.id.in_([r.id for r in exact])).all()}
        return [matched[r.id] for r in exact if r.id in matched]
    ents = (
        db.query(Entity)
        .filter(
            Entity.project_id == query.project_id,
            Entity.is_class_node.is_(False),
            Entity.status != "rejected",
        )
        .all()
    )
    ql = q.lower()
    scored: list[tuple[float, int, Entity]] = []
    for e in ents:
        best = 0.0
        for name in [e.label] + list(e.aliases or []):
            n = (name or "").strip().lower()
            if len(n) >= 2 and n in ql:
                best = max(best, 5.0 + min(len(n), 20) / 20.0)
            else:
                # 整名不命中时按片段链接（EMSS/GTM 这类缩写）
                for part in _label_parts(name):
                    pn = part.lower()
                    if len(pn) >= 3 and pn in ql:
                        best = max(best, 4.5 + min(len(pn), 20) / 40.0)
        if best == 0.0:
            # 属性值锚点：值长 ≥4（排除"已接入"/评级"A"这类低区分度值）
            for k, v in (e.props or {}).items():
                s = str(v).strip().lower()
                threshold = 2 if k in ("name", "label", "id", "key") else 4
                if threshold <= len(s) <= len(ql) and s in ql:
                    best = 4.0
                    break
        if best > 0:
            scored.append((best, len(e.label), e))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [e for _s, _l, e in scored[:8]]


def _match_class_labels(db: Session, query: RetrievalQuery) -> list[str]:
    """类锚定（词法）：问题文本命中 TBox 类节点的 label/别名（≥2 字符）。
    解决"接入的系统有哪些"这类枚举问题——图谱事实路按实体名锚定，永远接不到它。"""
    q = query.question.strip()
    if not q:
        return []
    classes = (
        db.query(Entity)
        .filter(
            Entity.project_id == query.project_id,
            Entity.is_class_node.is_(True),
            Entity.status != "rejected",
        )
        .all()
    )
    ql = q.lower()
    scored: list[tuple[float, str]] = []
    for c in classes:
        for name in [c.label] + list(c.aliases or []):
            n = (name or "").strip().lower()
            if len(n) >= 2 and n in ql:
                scored.append((min(len(n), 20) / 20.0, c.label))
                break
            part_hit = next((part for part in _label_parts(name)
                             if len(part) >= 3 and part.lower() in ql), None)
            if part_hit:
                scored.append((min(len(part_hit), 20) / 30.0, c.label))
                break
    scored.sort(key=lambda t: t[0], reverse=True)
    return [label for _s, label in scored[:2]]


def _cls_doc_dist(gd: dict | None) -> dict[str, dict[str, int]]:
    """graph_data 节点 → {类: {来源文件: 实例数, "__total": 总数}}。
    通用口径：只认实例 source_quote 的文件前缀（认出处，不认业务词）——
    MVP 直落项目行表无溯源，从这里取"每类来自哪些文档各多少"的构成素材，
    供 QA 回答"152 个来自基线、30 个来自梳理"式的人话拆解。"""
    out: dict[str, dict[str, int]] = {}
    for n in (gd or {}).get("nodes") or []:
        d = n.get("data") or {}
        if d.get("type") != "owl:NamedIndividual":
            continue
        cl = str(d.get("class_label") or "").strip()
        if not cl:
            continue
        bucket = out.setdefault(cl, {"__total": 0})
        bucket["__total"] += 1
        sq = str(d.get("source_quote") or "").strip()
        if not sq:
            continue
        fn = re.split(r"[\[：:]", sq, 1)[0].strip()
        if fn.startswith("文件"):
            fn = fn[2:].strip()
        if fn:
            bucket[fn] = bucket.get(fn, 0) + 1
    return out


def _retrieval_trace(sources: list[RetrievedSource], question: str,
                     *, generated: bool = True) -> list[dict]:
    """检索过程卡片数据：按"查什么→拿到什么"分步组织本次引用（每次查询动态不同）。
    步骤按检索阶段划分（通用，认 ref_type 不认业务词）；refs=引用编号（与回答 [n] 一致），
    sample=该步代表内容（截 80 字），前端卡片逐步渲染并可定位引用。"""
    groups: dict[str, list[int]] = {}
    for i, s in enumerate(sources):
        if not s.path_chunks and not s.path_details and s.predicate != "直接关系核对":
            groups.setdefault(s.ref_type, []).append(i + 1)
    step_def = [
        ("tool_query", "查工具 · query_facts",
         "确定性清单/计数查询，返回 total 与翻页游标"),
        ("graph_node", "查图谱 · 类与实例清单", "从本体图谱查到类锚定清单与全图分布概览"),
        ("axiom", "查规则/公理 · 结构约束", "从本体公理查到定义域/值域/互斥等约束"),
        ("graph_edge", "查图谱 · 关系事实", "从图谱关系边查到实例间的关联事实"),
        ("inference", "语义推理 · 公理推导", "从公理/规则推导出的结论"),
        ("vector_chunk", "查向量库 · 原文切片", "语义相似召回的原文切片"),
        ("keyword_chunk", "查关键词索引 · 原文切片", "关键词命中的原文切片"),
    ]
    trace: list[dict] = []
    for ref_type, stage, what in step_def:
        ids = groups.pop(ref_type, [])
        if not ids:
            continue
        # 工具步骤要把 query_facts(...) 的调用参数/总数露出来；普通步骤 80 字够摘要
        sample = str(sources[ids[0] - 1].quote or "")[:160 if ref_type == "tool_query" else 80]
        trace.append({"stage": stage, "what": what, "count": len(ids),
                      "refs": ids, "sample": sample})
    for rt, ids in groups.items():   # 未登记的通道兜底展示（不丢）
        if ids:
            trace.append({"stage": rt, "what": "其它检索通道", "count": len(ids),
                          "refs": ids, "sample": str(sources[ids[0] - 1].quote or "")[:80]})
    checks = [i for i, s in enumerate(sources, 1) if s.predicate == "直接关系核对"]
    if checks:
        trace.append({"stage": "直接关系核对", "what": "已检查两个方向",
                      "count": 0, "refs": checks, "sample": "图谱未记录两者之间的直接关系"})
    stages = {
        "关联路径": ("图谱路径", "沿实际连接返回路径并对目标节点去重", "按原始连接方向展示"),
        "间接路径": ("多跳路径", "沿原始关系追踪中间对象", "保留各段关系的方向"),
        "共享资源候选": ("共同关联", "比对两侧路径与标识", "按共同节点或一致字段分组"),
    }
    path_refs = {}
    for i, s in enumerate(sources, 1):
        if i not in checks and (s.path_chunks or s.path_details):
            key = s.predicate if s.predicate in stages else "关联路径"
            path_refs.setdefault(key, []).append(i)
    for key, refs in path_refs.items():
        stage, what, sample = stages[key]
        if key == "共享资源候选":
            count = sources[refs[0] - 1].object_count
            if count:
                sample = f"共 {count} 组匹配，按共同节点或一致字段分组"
        trace.append({"stage": stage, "what": what, "count": len(refs), "refs": refs, "sample": sample})
    for number, src in enumerate(sources, 1):
        if src.topology:
            t = src.topology
            trace.append({"stage": "端到端拓扑", "what": "按对端汇总，保留原始方向和匹配依据",
                          "count": t["targets_total"], "refs": [number],
                          "sample": f"展示 {len(t['routes'])} 条路线，其中仅有记录匹配的对端 {t['candidate_only']} 个"})
    if generated:
        trace.append({"stage": "大模型综合", "what": "融合全部引用接地生成答案",
                      "count": len(sources), "refs": list(range(1, len(sources) + 1)),
                      "sample": "结论先行 + 构成拆解 + [n] 溯源标注"})
    return trace


def _prop_distribution_sources(db: Session, query: RetrievalQuery) -> list[RetrievedSource]:
    """属性分布聚合引用（349 修复）：计数类问题的决定性证据通道。

    长表（89 行）的切片引用只含前 ~20 行，模型按"可见行数"计数必错
    （349 实测：真值 38 已接入答成 20/15）。本通道对实例数 top 类做
    低基数属性分布聚合（"接入情况：已接入 38、未接入 51"），独立于类锚定——
    问题不含类名（"有多少个系统…"）也能命中。仅问题含计数词时触发。
    """
    if not re.search(r"多少|几个|数量|占比|比例|统计|哪些|哪几|列出|清单|名单",
                      query.question or ""):
        return []
    try:
        top = (db.query(Entity.class_label, func.count(Entity.id))
               .filter(Entity.project_id == query.project_id,
                       Entity.is_class_node.is_(False),
                       Entity.status == "auto",
                       Entity.class_label.isnot(None))
               .group_by(Entity.class_label)
               .order_by(func.count(Entity.id).desc())
               .limit(6).all())
        out: list[RetrievedSource] = []
        for label, n in top:
            if n < 2:
                continue
            insts = (db.query(Entity)
                     .filter(Entity.project_id == query.project_id,
                             Entity.is_class_node.is_(False),
                             Entity.status == "auto",
                             Entity.class_label == label)
                     .all())
            prop_keys: dict[str, dict[str, int]] = {}
            for e in insts:
                for k, v in (e.props or {}).items():
                    v = str(v or "").strip()
                    if v:
                        prop_keys.setdefault(str(k), {})
                        prop_keys[str(k)][v] = prop_keys[str(k)].get(v, 0) + 1
            dist_parts = []
            for k, cnt in sorted(prop_keys.items(),
                                 key=lambda kv: -sum(kv[1].values()))[:12]:
                total = sum(cnt.values())
                distinct = len(cnt)
                if 2 <= distinct <= 20 and total >= max(1, int(0.8 * len(insts))):
                    # 分布 + 成员清单（349）：列举题（"哪些系统未接入"）的全量证据
                    members: dict[str, list[str]] = {}
                    for e in insts:
                        vv2 = str((e.props or {}).get(k) or "").strip()
                        if vv2:
                            members.setdefault(vv2, []).append(e.label)
                    vals = []
                    for vv, cc in sorted(cnt.items(), key=lambda x: -x[1])[:8]:
                        names = "、".join(members.get(vv, [])[:60])
                        more = (f"（共{cc}个，完整清单见图谱）"
                                if cc > len(members.get(vv, [])) else "")
                        vals.append(f"{vv} {cc} 个（{names}{more}）")
                    dist_parts.append(f"「{k}」" + "；".join(vals))
            if dist_parts:
                out.append(RetrievedSource(
                    doc_file="本体图谱",
                    # cap=4000：成员清单与表格枚举同待遇（默认 1500 会截断长名单）
                    quote=_quote_clip(
                        f"「{label}」属性分布：共 {len(insts)} 条实例\n"
                        + "\n".join(f"- {part}" for part in dist_parts[:3]),
                        cap=4000),
                    ref_type="graph_node",
                    score=0.93,
                    evidence_kind="fact",
                    class_label=label,
                ))
        return out[:3]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[retrieval] 属性分布聚合失败：{e}")
        return []


def _class_inventory_sources(db: Session, query: RetrievalQuery,
                             class_labels: list[str]) -> list[RetrievedSource]:
    """类锚定枚举事实（graph_node）：列出该类全部实例（少量带属性摘要，量大只列名）。
    作为一条独立引用参与融合——LLM 拿到它才能回答"有哪些 X"。"""
    out: list[RetrievedSource] = []
    # Aggregate provenance in SQL without materializing the project canvas.
    _doc_dist = {}
    dist = (db.query(Entity.class_label, UploadedDocument.filename, func.count(func.distinct(Entity.id)))
            .select_from(Entity).join(ProvenanceRecord, ProvenanceRecord.target_id == Entity.id)
            .join(UploadedDocument, UploadedDocument.id == ProvenanceRecord.source_document_id)
            .filter(Entity.project_id == query.project_id, Entity.is_class_node.is_(False),
                    Entity.status != "rejected", ProvenanceRecord.target_type == "entity",
                    ProvenanceRecord.project_id == query.project_id, UploadedDocument.project_id == query.project_id,
                    UploadedDocument.deleted_at.is_(None))
            .group_by(Entity.class_label, UploadedDocument.filename))
    for cls, filename, count in dist:
        _doc_dist.setdefault(cls, {})[filename] = count
    for label in class_labels[:2]:
        # ── 类族合并口径（计数题防碎片化）：类名碎片化（"接口"被同轮抽成
        # 前端接口/交互接口/BP接口/查询接口…）时单类计数严重偏少——锚定类的
        # 后缀族（类名以锚定类名结尾，如 BP接口/前端接口 之于 接口）按实例名
        # 去重合并计数，口径构成随引注入。干扰类天然排除：接口输入字段/接口
        # 输出项不以"接口"结尾，不进族。
        try:
            family_rows = (
                db.query(Entity.label)
                .filter(
                    Entity.project_id == query.project_id,
                    Entity.is_class_node.is_(True),
                    Entity.status != "rejected",
                    Entity.label != label,
                    Entity.label.endswith(label),
                )
                .all()
            )
            family_labels = [r[0] for r in family_rows]
        except Exception as e:  # noqa: BLE001
            family_labels = []
            logger.warning(f"[retrieval] 类 {label} 后缀族查询失败：{e}")
        if family_labels:
            try:
                from app.services.class_membership import membership_ids

                family_ids: set[int] = set()
                for _lab in [label] + family_labels:
                    family_ids |= membership_ids(db, query.project_id, _lab)
                fam_insts = (
                    db.query(Entity)
                    .filter(
                        Entity.project_id == query.project_id,
                        Entity.is_class_node.is_(False),
                        Entity.status != "rejected",
                        Entity.id.in_(family_ids or [-1]),
                    )
                    .all()
                )
                from app.adapters.extraction import normalize_label as _nl

                by_key: dict[str, Entity] = {}
                multi_cls = 0
                for e in fam_insts:
                    k = _nl(e.label)
                    if k in by_key:
                        multi_cls += 1
                        continue
                    by_key[k] = e
                distinct = list(by_key.values())
                # 锚定类自身的实例数（用于族增益判断）：族只比单类多零头则不注入
                anchor_only = sum(1 for e in distinct
                                  if _nl(e.class_label) == _nl(label))
                if len(distinct) > anchor_only:
                    fam_cnt = "、".join(
                        f"{lab} {len(membership_ids(db, query.project_id, lab))} 个"
                        for lab in ([label] + family_labels)
                        if membership_ids(db, query.project_id, lab))
                    names = "、".join(e.label for e in distinct[:40])
                    more = (f"（共{len(distinct)}个，完整清单见图谱）"
                            if len(distinct) > 40 else "")
                    multi_part = f"，其中 {multi_cls} 个实例同时挂在多类" if multi_cls else ""
                    out.append(RetrievedSource(
                        doc_file="本体图谱",
                        quote=_quote_clip(
                            f"「{label}」类族去重口径：{fam_cnt}，按实例名去重共 "
                            f"{len(distinct)} 个不同{label}{multi_part}：{names}{more}"),
                        ref_type="graph_node",
                        score=0.96,
                        evidence_kind="fact",
                        class_label=label,
                    ))
            except Exception as e:  # noqa: BLE001 —— 族合并失败回落单类清单
                logger.warning(f"[retrieval] 类 {label} 类族合并失败：{e}")
        try:
            from app.services.class_membership import membership_ids

            _ids = membership_ids(db, query.project_id, label)
            insts = (
                db.query(Entity)
                .filter(
                    Entity.project_id == query.project_id,
                    Entity.is_class_node.is_(False),
                    Entity.status != "rejected",
                    Entity.id.in_(_ids or [-1]),
                )
                .all()
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[retrieval] 类 {label} 实例枚举失败：{e}")
            continue
        if not insts:
            continue
        if len(insts) <= 40:
            items = []
            for e in insts:
                pv = "；".join(f"{k}={v}" for k, v in list((e.props or {}).items())[:3]
                              if v not in (None, ""))
                items.append(e.label + (f"（{pv}）" if pv else ""))
        else:
            items = [e.label for e in insts]
        # 来源文档分布（provenance 有数据才带；MVP 直落项目无溯源则跳过）——
        # 让 LLM 能解释口径构成（"152 来自基线 + 30 来自梳理"）而不只是念总数
        doc_part = ""
        try:
            doc_rows = (
                db.query(UploadedDocument.filename, func.count(ProvenanceRecord.id))
                .join(ProvenanceRecord, ProvenanceRecord.source_document_id == UploadedDocument.id)
                .filter(
                    ProvenanceRecord.project_id == query.project_id,
                    ProvenanceRecord.target_type == "entity",
                    ProvenanceRecord.target_id.in_([e.id for e in insts]),
                )
                .group_by(UploadedDocument.filename)
                .order_by(func.count(ProvenanceRecord.id).desc())
                .limit(4)
                .all()
            )
            if doc_rows:
                doc_part = "（来源：" + "、".join(f"{fn}×{c}" for fn, c in doc_rows) + "）"
            else:
                # 行表溯源缺失（MVP 直落项目）：用 graph_data 逐实例文件前缀聚合兜底
                dd = {k: v for k, v in (_doc_dist.get(label) or {}).items() if k != "__total"}
                if dd:
                    doc_part = "（来源：" + "、".join(f"{fn} {c} 个" for fn, c in
                                                     sorted(dd.items(), key=lambda x: -x[1])[:4]) + "）"
        except Exception as e:  # noqa: BLE001 —— 来源分布失败不影响清单本体
            logger.warning(f"[retrieval] 类 {label} 来源分布查询失败：{e}")
        out.append(RetrievedSource(
            doc_file="本体图谱",
            quote=_quote_clip(
                f"「{label}」实例清单：共 {len(insts)} 条{doc_part}\n"
                + "\n".join(f"- {item}" for item in items)),
            ref_type="graph_node",
            score=0.95,
            evidence_kind="fact",
            class_label=label,
        ))
        # 属性分布聚合引用（349 修复，计数题防"数切片可见行"）：问题含计数词时，
        # 对该类实例的 props 做低基数属性扫描——"多少个系统接入"这类属性分布
        # 计数题的决定性证据（长表 chunk 引用只见前 ~20 行，按可见行数必错）
        if re.search(r"多少|几个|数量|占比|比例|哪些|哪几|列出|清单|名单", query.question or ""):
            try:
                from collections import Counter as _Counter
                prop_keys: dict[str, dict[str, int]] = {}
                for e in insts:
                    for k, v in (e.props or {}).items():
                        v = str(v or "").strip()
                        if v:
                            prop_keys.setdefault(str(k), {})
                            prop_keys[str(k)][v] = prop_keys[str(k)].get(v, 0) + 1
                dist_parts = []
                for k, cnt in sorted(prop_keys.items(),
                                     key=lambda kv: -sum(kv[1].values()))[:12]:
                    total = sum(cnt.values())
                    distinct = len(cnt)
                    if 2 <= distinct <= 20 and total >= max(1, int(0.8 * len(insts))):
                        members: dict[str, list[str]] = {}
                        for e in insts:
                            vv2 = str((e.props or {}).get(k) or "").strip()
                            if vv2:
                                members.setdefault(vv2, []).append(e.label)
                        vals = []
                        for vv, cc in sorted(cnt.items(), key=lambda x: -x[1])[:8]:
                            names = "、".join(members.get(vv, [])[:40])
                            more = (f"（共{cc}个，完整清单见图谱）"
                                    if cc > len(members.get(vv, [])) else "")
                            vals.append(f"{vv} {cc} 个（{names}{more}）")
                        dist_parts.append(f"「{k}」" + "；".join(vals))
                    if dist_parts:
                        out.append(RetrievedSource(
                            doc_file="本体图谱",
                            # cap=4000：成员清单型引用与表格枚举同待遇——1500 默认
                            # 上限会把 51 个成员名截到前 7 个，模型又数可见项（349）
                            quote=_quote_clip(
                                f"「{label}」属性分布：共 {len(insts)} 条实例\n"
                                + "\n".join(f"- {part}" for part in dist_parts[:3]),
                                cap=4000),
                            ref_type='graph_node',
                            score=0.93,
                            evidence_kind="fact",
                            class_label=label,
                        ))
            except Exception as e:  # noqa: BLE001 —— 分布聚合失败不影响清单本体
                logger.warning(f"[retrieval] 类 {label} 属性分布聚合失败：{e}")
    # 全图类分布概览：计数类问题的口径兜底——类名漂移（同文档不同轮抽成不同类名）
    # 或用户口径与类名不一致时，锚定类清单覆盖不到真类；把全图实例数 top 类一次性
    # 给到 LLM，让它自行挑选相关类并说明口径（分数低于锚定清单，名额让位）
    if out:
        try:
            dist_rows = (
                db.query(Entity.class_label, func.count(Entity.id))
                .filter(
                    Entity.project_id == query.project_id,
                    Entity.is_class_node.is_(False),
                    Entity.status != "rejected",
                    Entity.class_label.isnot(None),
                )
                .group_by(Entity.class_label)
                .order_by(func.count(Entity.id).desc())
                .limit(12)
                .all()
            )
            if dist_rows:
                # 每类带来源构成（graph_data 聚合），LLM 才能说"152 来自基线、30 来自梳理"
                def _lab_part(lab: str, cnt: int) -> str:
                    dd = {k: v for k, v in (_doc_dist.get(lab) or {}).items() if k != "__total"}
                    if not dd or len(dd) <= 1:
                        return f"{lab} {cnt} 个"
                    srcs = "、".join(f"{fn} {c} 个" for fn, c in sorted(dd.items(), key=lambda x: -x[1])[:3])
                    return f"{lab} {cnt} 个（{srcs}）"
                overview_lines = [f"- {_lab_part(lab, cnt)}" for lab, cnt in dist_rows[:8]]
                shown = dist_rows[:8]
                n_cls = (
                    db.query(func.count(func.distinct(Entity.class_label)))
                    .filter(
                        Entity.project_id == query.project_id,
                        Entity.is_class_node.is_(False),
                        Entity.status != "rejected",
                        Entity.class_label.isnot(None),
                    )
                    .scalar()
                )
                all_total = (
                    db.query(func.count(Entity.id))
                    .filter(
                        Entity.project_id == query.project_id,
                        Entity.is_class_node.is_(False),
                        Entity.status != "rejected",
                    )
                    .scalar()
                )
                tail = "" if all_total == sum(c for _l, c in shown) else \
                    f"其余 {n_cls - len(shown)} 个类合计 {all_total - sum(c for _l, c in shown)} 个"
                out.append(RetrievedSource(
                    doc_file="本体图谱",
                    quote=_quote_clip(
                        f"全图数据概览：实例 {all_total} 条、类 {n_cls} 个。主要类分布：\n"
                        + "\n".join(overview_lines)
                        + (f"\n- {tail}" if tail else "")),
                    ref_type="graph_node",
                    score=0.72,
                    evidence_kind="fact",
                ))
        except Exception as e:  # noqa: BLE001 —— 概览失败不影响锚定清单
            logger.warning(f"[retrieval] 类分布概览生成失败：{e}")
    return out


def _tbox_class_anchor(query: RetrievalQuery, db: Session) -> list[str]:
    """类锚定（向量回退）：问题没逐字提到类名时，用 TBox 索引语义匹配 top 类。
    查询未命中也可能只是相似度低。索引刷新由构建任务负责。"""
    try:
        from app.adapters.tbox_index import search_class_anchors

        anchors = search_class_anchors(query.question, query.project_id)
        return [label for label, _sim in anchors]
    except Exception as e:  # noqa: BLE001 —— 锚定失败不阻断检索
        logger.warning(f"[retrieval] TBox 类锚定向量回退失败：{e}")
        return []


def _schema_axioms(schema: dict | None) -> list[dict]:
    """画布 schema → 已声明公理的人话摘要列表（preds/clses=涉及的关系/类标签，
    quote=摘要）。公理涉及两类名字分权匹配：问题问到关系名比提到类名更定向。

    只收「有意义」的结构约束：互斥/函数性/反函数性/传递/对称/互逆/定义域/值域。
    层次（parent_classes）不收——类锚定与实例清单已覆盖 is-a 语义，重复注入
    只会挤占引用名额。
    """
    schema = schema or {}
    out: list[dict] = []
    classes = [c for c in (schema.get("classes") or []) if isinstance(c, dict)]
    for c in classes:
        label = str(c.get("label") or "")
        if not label:
            continue
        for peer in (c.get("disjoint_with") or []):
            peer = str(peer or "")
            if peer and peer != label:
                out.append({"preds": [], "clses": [label, peer], "pair": True,
                            "quote": f"类「{label}」与「{peer}」声明互斥（disjointWith）："
                                     f"二者不可能有共同实例，答案不得同时归入两类"})
    for op in (schema.get("object_properties") or []):
        if not (isinstance(op, dict) and op.get("label")):
            continue
        p = str(op["label"])
        dom, rng = str(op.get("domain") or ""), str(op.get("range") or "")
        if dom:
            out.append({"preds": [p], "clses": [dom], "kind": "domain",
                        "quote": f"关系「{p}」的定义域是「{dom}」：只有「{dom}」的实例能作主体"})
        if rng:
            out.append({"preds": [p], "clses": [rng], "kind": "range",
                        "quote": f"关系「{p}」的值域是「{rng}」：客体只能是「{rng}」的实例"})
        if op.get("functional"):
            out.append({"preds": [p], "clses": [],
                        "quote": f"关系「{p}」是函数性的：每个主体至多有一个客体，"
                                 f"多值即矛盾"})
        if op.get("inverse_functional"):
            out.append({"preds": [p], "clses": [],
                        "quote": f"关系「{p}」是反函数性的：每个客体至多被一个主体指向"})
        if op.get("transitive"):
            out.append({"preds": [p], "clses": [],
                        "quote": f"关系「{p}」可传递：A→B 且 B→C ⇒ A→C，"
                                 f"间接可达即视为成立"})
        if op.get("symmetric"):
            out.append({"preds": [p], "clses": [],
                        "quote": f"关系「{p}」是对称的：A—{p}→B 则 B—{p}→A"})
        if op.get("inverse_of"):
            q = str(op["inverse_of"])
            out.append({"preds": [p, q], "clses": [], "pair": True,
                        "quote": f"关系「{p}」与「{q}」互逆：A—{p}→B ⇔ B—{q}→A"})
    return out


def _axiom_sources(query: RetrievalQuery, db: Session) -> list[RetrievedSource]:
    """路径 D：已声明公理 → QA 引用（ref_type='axiom'，高信任约束证据）。

    问题词项命中公理涉及的类/关系名才注入——公理是结构约束而非事实，
    命中才相关（如「ABCS和URSC能是同一个系统吗」命中互斥公理）。命中的
    公理进 LLM 上下文后，模型可以直接引用约束回答（而非只靠事实统计）。
    排序按相关度：关系名命中权重 2（问谓词的场合关系公理最定向），
    类名命中权重 1；同分保持声明顺序。
    """

    schema = db.query(Project.graph_data["schema"]).filter_by(id=query.project_id).scalar()
    if not isinstance(schema,dict):
        return []
    axioms = _schema_axioms(schema)
    if not axioms:
        return []
    question = query.question or ""
    terms = set(_question_terms(question))
    hits: list[tuple[int, int, RetrievedSource]] = []  # (-相关度, 序, 引用)
    quote_seen: set[str] = set()  # 同文公理去重（schema 里 domain/range 双写会产出同 quote 两条）
    for order, ax in enumerate(axioms):
        rel_hit = sum(1 for lbl in ax["preds"] if lbl in question or lbl in terms)
        cls_hit = sum(1 for lbl in ax["clses"] if lbl in question or lbl in terms)
        # 定义域/值域公理必须同时命中端点类，否则「服务」这类通用动词会把
        # 不相干的 domain/range 约束灌进上下文（如「服务的域是电商管家系统」）。
        if ax.get("kind") in ("domain", "range") and cls_hit == 0:
            continue
        # 泛动词（服务/关联/包含…）单独命中时也不注入纯谓词公理，
        # 避免「服务有哪些」被“服务是反函数性的”这类无关约束带偏。
        _GENERIC = {"服务", "关联", "包含", "使用", "调用", "支持", "属于",
                    "提供", "涉及", "对接", "流转", "到达", "处理"}
        if cls_hit == 0 and any(str(p) in _GENERIC for p in ax["preds"]):
            continue
        relevance = rel_hit * 2 + cls_hit
        # 类对公理（互斥/等价）两个类名同时命中 = 问题正面问这两类的关系，+2 加成
        if ax.get("pair") and cls_hit >= 2:
            relevance += 2
        if not relevance or ax["quote"] in quote_seen:
            continue
        quote_seen.add(ax["quote"])
        hits.append((-relevance, order, RetrievedSource(
            doc_file="本体公理（已声明约束）",
            quote=ax["quote"],
            ref_type="axiom",
            score=0.9,
            evidence_kind="rule",
            # chips 只收类名：谓词/关系名不是业务实体（"流转告警至" 进实体 chips 会误导）
            entities=[x for x in ax["clses"] if x],
        )))
    hits.sort(key=lambda t: (t[0], t[1]))
    return [s for _, _, s in hits[:MAX_AXIOM_SOURCES]]


MAX_RULE_SOURCES = 6
_RULE_OPERATOR_CN = {"LT": "小于", "LE": "小于等于", "EQ": "等于",
                     "NE": "不等于", "GE": "大于等于", "GT": "大于"}


def _rule_sources(query: RetrievalQuery, db: Session) -> list[RetrievedSource]:
    """业务规则 / 数据规则 / 推理规则 → QA 引用（ref_type=axiom，evidence_kind=rule）。

    之前 QA 只注入对象属性公理，`business_rules`、`data_rules`、`ontology_rules`
    完全没进检索，导致“某字段是否必填/某任务多久跑一次/有什么约束”类问题
    永远命中不到规则。这里按问题词项 + 目标类/字段名匹配，规则类意图即使
    词面弱也保底给出检索结论，避免模型编规则。
    """
    from app.infrastructure.database import DataRule, OntologyRule

    schema = db.query(Project.graph_data["schema"]).filter_by(id=query.project_id).scalar()
    schema = schema if isinstance(schema,dict) else {}
    question = query.question or ""
    # 「规则/约束/字段/什么」这类泛词几乎出现在每条规则里，参与打分会让所有规则都命中
    _RULE_STOP = {"规则", "约束", "字段", "什么", "哪些", "哪个", "怎么", "如何",
                  "是否", "可以", "需要", "要求", "有没有", "有哪些", "一下",
                  "标准", "校验", "范围", "多久", "执行", "一次"}
    terms = [t for t in _question_terms(question)
             if len(t) >= 2 and t not in _RULE_STOP]
    term_set = set(terms)

    def _score(text: str, anchors: list[str]) -> tuple[int, int]:
        score = sum(1 for t in term_set if t in text)
        anchor_hits = 0
        for a in anchors:
            a = str(a or "").strip()
            if len(a) >= 2 and a in question:
                score += 3
                anchor_hits += 1
        return score, anchor_hits

    cands: list[tuple[int, int, RetrievedSource]] = []
    order = 0
    n_business = n_data = n_onto = 0

    # 1) schema.business_rules（构建期从文档抽的业务约束/流程）
    for r in schema.get("business_rules") or []:
        if not isinstance(r, dict):
            continue
        n_business += 1
        statement = str(r.get("statement") or "").strip()
        evidence = str(r.get("evidence") or "").strip()
        kind = str(r.get("kind") or "规则").strip()
        if not statement:
            continue
        text = f"{statement} {evidence}"
        sc, _anchors = _score(text, [])
        if sc <= 0:
            continue
        quote = f"【业务{kind}】{statement}"
        if evidence and evidence != statement:
            quote += f"\n证据：{evidence[:240]}"
        cands.append((-(sc + 2), order, RetrievedSource(
            doc_file="业务规则（文档抽取）", quote=quote, ref_type="axiom",
            score=round(min(0.98, 0.86 + sc * 0.01), 4),
            evidence_kind="rule")))
        order += 1

    # 2) data_rules（REQUIRED/ENUM/RANGE/FORMAT 列级规则）
    _data_rows = (db.query(DataRule)
                  .filter(DataRule.project_id == query.project_id,
                          DataRule.status != "disabled").all())
    n_data = len(_data_rows)
    for r in _data_rows:
        cls = str(r.target_class or "").strip()
        col = str(r.target_column or "").strip()
        typ = str(r.rule_type or "").upper()
        if not col:
            continue
        if typ == "REQUIRED":
            body = f"字段「{col}」必填，不能为空"
        elif typ == "ENUM":
            body = f"字段「{col}」取值必须是：{r.value or '（未列枚举）'}"
        elif typ == "RANGE":
            body = (f"字段「{col}」必须{_RULE_OPERATOR_CN.get(str(r.operator or ''), '满足')}"
                    f" {r.value}")
        elif typ == "FORMAT":
            body = f"字段「{col}」必须符合格式：{r.value or '（未列格式）'}"
        else:
            body = f"字段「{col}」规则：{r.value or typ}"
        target = f"{cls}.{col}" if cls else col
        quote = f"【数据规则】{target}：{body}"
        if r.failure_message and r.failure_message not in quote:
            quote += f"（校验提示：{r.failure_message}）"
        sc, _anchors = _score(quote + " " + cls + " " + col, [col, cls])
        if sc < 2 and _anchors == 0:
            continue
        cands.append((-(sc + 3), order, RetrievedSource(
            doc_file="数据规则（列级校验）", quote=quote, ref_type="axiom",
            score=round(min(0.98, 0.86 + sc * 0.01), 4),
            evidence_kind="rule")))
        order += 1

    # 3) ontology_rules（IF … THEN … 推理规则）
    _onto_rows = (db.query(OntologyRule)
                  .filter(OntologyRule.project_id == query.project_id,
                          OntologyRule.enabled.is_(True)).all())
    from app.services.rule_scope import preserves_endpoints
    classes = {c.get("label") for c in schema.get("classes") or [] if isinstance(c, dict)}
    classes.update(k for r in _onto_rows for k in (r.if_subject_class, r.if_object_class))
    _onto_rows = [r for r in _onto_rows if preserves_endpoints(
        r.if_subject_class, r.then_predicate, r.if_object_class, classes)]
    n_onto = len(_onto_rows)
    for r in _onto_rows:
        _rlabel = rule_label(r.name)
        quote = (f"【推理规则】{_rlabel}：若「{r.if_subject_class}」"
                 f"—[{r.if_predicate}]→「{r.if_object_class}」，"
                 f"则推断「{r.then_predicate}」")
        anchors = [r.if_subject_class, r.if_predicate, r.if_object_class,
                   r.then_predicate, _rlabel]
        sc, _anchors = _score(quote, anchors)
        if _anchors == 0:
            continue
        cands.append((-(sc + 1), order, RetrievedSource(
            doc_file="推理规则（产生式）", quote=quote, ref_type="axiom",
            score=round(min(0.98, 0.86 + sc * 0.01), 4),
            evidence_kind="rule")))
        order += 1

    if _question_intent(question) == "rule_list":
        # 规则总览题：把当前项目所有规则条文按类型列出来，不能只回“有 N 条”
        overview: list[RetrievedSource] = []
        if n_business > 0:
            lines = []
            for r in (schema.get("business_rules") or []):
                if isinstance(r, dict) and str(r.get("statement") or "").strip():
                    lines.append(f"- {r['statement']}")
            if lines:
                overview.append(RetrievedSource(
                    doc_file=f"业务规则（共 {len(lines)} 条）",
                    quote="【业务规则清单】\n" + "\n".join(lines[:80]),
                    ref_type="axiom", score=0.98, evidence_kind="rule"))
        if _data_rows:
            lines = []
            for r in _data_rows:
                cls = str(r.target_class or "").strip()
                col = str(r.target_column or "").strip()
                typ = str(r.rule_type or "").upper()
                target = f"{cls}.{col}" if cls else col
                if typ == "REQUIRED":
                    body = "必填，不能为空"
                elif typ == "ENUM":
                    body = f"取值必须是：{r.value or '（未列枚举）'}"
                elif typ == "RANGE":
                    body = (f"必须{_RULE_OPERATOR_CN.get(str(r.operator or ''), '满足')}"
                            f" {r.value}")
                elif typ == "FORMAT":
                    body = f"格式要求：{r.value or '（未列格式）'}"
                else:
                    body = f"{typ}：{r.value or ''}"
                lines.append(f"- {target}：{body}")
            overview.append(RetrievedSource(
                doc_file=f"数据规则（共 {len(lines)} 条）",
                quote="【数据规则清单】\n" + "\n".join(lines[:80]),
                ref_type="axiom", score=0.98, evidence_kind="rule"))
        if _onto_rows:
            lines = [f"- {rule_label(r.name)}：若「{r.if_subject_class}」—[{r.if_predicate}]→"
                     f"「{r.if_object_class}」，则推断「{r.then_predicate}」"
                     for r in _onto_rows]
            overview.append(RetrievedSource(
                doc_file=f"推理规则（共 {len(lines)} 条）",
                quote="【推理规则清单】\n" + "\n".join(lines[:80]),
                ref_type="axiom", score=0.97, evidence_kind="rule"))
        # 公理口径必须和项目页「公理 N 条」一致：UI 用 axiom_store.list_axioms，
        # 不含每条关系的 domain/range（它们作为关系属性展示）。此前 QA 用
        # _schema_axioms 把 24 个关系的 domain/range 也算进去，77 ≠ UI 39。
        try:
            from app.services.axiom_store import list_axioms as _list_axioms

            _declared = _list_axioms(Project(graph_data={"schema": schema}))
        except Exception:  # noqa: BLE001
            _declared = []
        if _declared:
            _kind_cn = {
                "functional": "函数性（每个主体至多一个客体）",
                "inverse_functional": "反函数性（每个客体至多被一个主体指向）",
                "transitive": "可传递（A→B 且 B→C ⇒ A→C）",
                "symmetric": "对称（A→B 则 B→A）",
                "inverse_of": "互逆关系",
                "subproperty_of": "子属性",
                "disjoint_with": "类互斥",
                "equivalent_classes": "类等价",
                "subclass_of": "父子类层次",
                "cardinality": "基数约束",
            }
            lines = []
            for a in _declared:
                kind = str(a.get("kind") or "")
                desc = _kind_cn.get(kind, kind)
                if a.get("predicate"):
                    text = f"关系「{a['predicate']}」：{desc}"
                elif a.get("predicates"):
                    text = f"关系 {' / '.join(map(str, a['predicates']))}：{desc}"
                elif a.get("classes"):
                    text = f"类 {' / '.join(map(str, a['classes']))}：{desc}"
                else:
                    text = desc
                lines.append(f"- {text}")
            overview.append(RetrievedSource(
                doc_file=f"已声明公理（共 {len(lines)} 条）",
                quote="【已声明公理清单】\n" + "\n".join(lines[:80]),
                ref_type="axiom", score=0.96, evidence_kind="rule"))
        # 定义域/值域单独列，明确说明不计入上面的“公理”数字
        _dr = [a for a in _schema_axioms(schema) if a.get("kind") in ("domain", "range")]
        if _dr:
            lines = [f"- {a['quote']}" for a in _dr]
            overview.append(RetrievedSource(
                doc_file=f"关系定义域/值域约束（共 {len(lines)} 条，不计入公理数）",
                quote="【关系定义域/值域约束】\n" + "\n".join(lines[:80]),
                ref_type="axiom", score=0.95, evidence_kind="rule"))
        if overview:
            return overview

    if not cands and _question_intent(question) == "rule":
        return [RetrievedSource(
            doc_file="业务规则 / 数据规则", quote=(
                f"没有检索到与该问题直接匹配的规则。当前项目共有业务规则 {n_business} 条、"
                f"数据规则 {n_data} 条、推理规则 {n_onto} 条；"
                "请指明具体对象/字段后重问。若回答需要规则依据，不要自行补规则。"),
            ref_type="axiom", score=0.2, evidence_kind="rule")]
    cands.sort(key=lambda x: (x[0], x[1]))
    return [s for _, _, s in cands[:MAX_RULE_SOURCES]]


def _graph_expand(db: Session, query: RetrievalQuery, seeds: list[Entity]) -> list[dict]:
    """图扩展：种子实体沿 relations 行表 BFS 1~2 跳，返回事实三元组。

    行表是事实源（02 §4），Neo4j 为投影——问答扩展走行表与 graph_view 同源。
    """
    if not seeds or query.max_expansion_hops < 1:
        return []
    hops = min(int(query.max_expansion_hops), 2)
    facts: list[dict] = []
    # 实例属性也是事实（行表 Entity.props）：不进上下文的话「X的客服电话是多少」
    # 这类属性问答永远拿不到值（走查实测——只有 instance_of 关系、无属性值）
    for e in seeds:
        for pk, pv in (e.props or {}).items():
            kk = str(pk).strip()
            vv = "" if pv is None else str(pv).strip()
            if not kk or not vv:
                continue
            # 超长属性通过原文检索定位，避免一个属性撑满全部问答上下文。
            if len(vv) > 1500:
                vv = _focus_quote(vv, sorted(_question_terms(query.question), key=len, reverse=True))
            facts.append({"subject": e.label, "predicate": kk, "object": vv,
                          "hop": 1, "score": 0.95, "entity_ids": [e.id]})
    frontier_ids = [e.id for e in seeds]
    seen_edges: set[tuple[int, str, int]] = set()
    # 按跳批量加载实际端点，避免每次问答读取整张实例图及全部属性。
    ent_by_id = {e.id: e for e in seeds}
    for hop in range(1, hops + 1):
        if not frontier_ids:
            break
        rows = (
            db.query(Relation)
            .filter(
                Relation.project_id == query.project_id,
                Relation.subject_id.in_(frontier_ids),
                Relation.predicate.notin_(("instance_of", "subclass_of", "rdf:type")),
                Relation.status != "rejected",
            )
            .all()
        )
        rows += (
            db.query(Relation)
            .filter(
                Relation.project_id == query.project_id,
                Relation.object_id.in_(frontier_ids),
                Relation.predicate.notin_(("instance_of", "subclass_of", "rdf:type")),
                Relation.status != "rejected",
            )
            .all()
        )
        missing = {i for r in rows for i in (r.subject_id, r.object_id)} - ent_by_id.keys()
        if missing:
            endpoints = db.query(Entity.id, Entity.label).filter(
                Entity.project_id == query.project_id, Entity.id.in_(missing),
                Entity.status != "rejected")
            ent_by_id.update((e.id, e) for e in endpoints)
        next_ids: list[int] = []
        seen_ids: set[int] = set()
        for rel in rows:
            key = (rel.subject_id, rel.predicate, rel.object_id)
            if key in seen_edges:
                continue
            seen_edges.add(key)
            subj = ent_by_id.get(rel.subject_id)
            obj = ent_by_id.get(rel.object_id)
            if not subj or not obj:
                continue
            facts.append({
                "subject": subj.label,
                "predicate": rel.predicate,
                "object": obj.label,
                "hop": hop,
                "score": 1.0 / hop,
                "entity_ids": [rel.subject_id, rel.object_id],
                "relation_id": rel.id,
            })
            other = obj if rel.subject_id in frontier_ids else subj
            if other.id not in seen_ids and other.id not in frontier_ids:
                seen_ids.add(other.id)
                next_ids.append(other.id)
        frontier_ids = next_ids[:20]  # 邻域扩展宽度限制，防大图爆炸
    return facts[:120]  # 枚举聚合按 (主体,谓词) 分组再限量——40 截断会吃掉组内对象（346 实测 30 边被截）


def _prov_by_entity(db: Session, project_id: int, entity_ids: list[int]) -> dict[int, ProvenanceRecord]:
    """实体 → 溯源记录（evidence 原句 + char 定位，07 §4 引用升级）。"""
    if not entity_ids:
        return {}
    rows = (
        db.query(ProvenanceRecord)
        .filter(
            ProvenanceRecord.project_id == project_id,
            ProvenanceRecord.target_type == "entity",
            ProvenanceRecord.target_id.in_(entity_ids[:200]),
        )
        .order_by(ProvenanceRecord.char_start.is_(None), ProvenanceRecord.id)
        .all()
    )
    return {r.target_id: r for r in rows}


def _vector_sources(query: RetrievalQuery, *, source_file: str | None = None,
                    timeout: float | None = None) -> list[RetrievedSource]:
    """路径 A：Milvus 向量召回（强制 project_id 表达式；可限定图谱锚点所在文档）。"""
    stats = _EMBED_STATS.get()
    if stats is not None:
        stats["requests"] = stats.get("requests", 0) + 1
    try:
        vm = VectorStoreManager()
        expr = _milvus_expr(query)
        if source_file:
            safe = str(source_file).replace("\\", "\\\\").replace('"', '\\"')
            expr += f' and source_file == "{safe}"'
        hits = vm.search_with_expr(query.question, expr, top_k=min(query.top_k, 20), timeout=timeout)
    except Exception as e:  # 向量库抖动不阻断（08 §3 观察项：Milvus 2.3.5 租约脆弱）
        if stats is not None:
            stats["errors"] = stats.get("errors", 0) + 1
        logger.warning(f"[retrieval] 向量召回失败，仅图扩展：{e}")
        return []
    out: list[RetrievedSource] = []
    for h in hits:
        meta = h.get("metadata") or {}
        distance = float(h.get("distance") or 0.0)
        # Milvus COSINE 度量的 distance 字段即相似度（越大越近），夹紧到 [0,1]
        sim = max(0.0, min(1.0, distance))
        out.append(RetrievedSource(
            doc_file=h.get("source_file") or meta.get("source_file") or "未知来源",
            quote=_quote_clip(h.get("source_quote") or meta.get("source_quote") or h.get("text") or ""),
            ref_type="vector_chunk",
            score=round(sim, 4),
            source_document_id=meta.get("source_document_id"),
            chunk_index=meta.get("chunk_index"),
            evidence_kind="document",
        ))
    return out


def _question_terms(question: str) -> list[str]:
    """问题词项化：ASCII 词（≥2 字符）+ CJK 连续段 2~4 元滑窗（短段保留整段）。

    只切二元组会把"投资范围"这类决定性短语打碎（长问题串里它只是窗口一员），
    3~4 元窗口让短语整体成词，IDF 加权后才有足够区分度。
    """
    import re
    terms: list[str] = []
    for w in re.findall(r"[A-Za-z0-9]{2,}", question):
        terms.append(w.lower())
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", question):
        run = run.strip()
        if 2 <= len(run) <= 6:
            terms.append(run)
        for n in (2, 3, 4):
            for i in range(len(run) - n + 1):
                terms.append(run[i:i + n])
    seen: set[str] = set()
    return [t for t in terms if not (t in seen or seen.add(t))]


def _keyword_sources_indexed(query: RetrievalQuery, db: Session, *,
                             source_file: str | None = None) -> list[RetrievedSource] | None:
    """MySQL FULLTEXT(ngram) 关键词召回：返回 None 表示索引不可用，调用方回退旧扫描。"""
    global _FT_INDEX_AVAILABLE
    if _FT_INDEX_AVAILABLE is False:
        return None
    try:
        if db.get_bind().dialect.name != "mysql":
            _FT_INDEX_AVAILABLE = False
            return None
    except Exception:  # noqa: BLE001
        return None
    qtext = _keyword_query_text(query.question)
    if not qtext:
        return []
    from sqlalchemy import text as sa_text

    sql = sa_text(
        "SELECT dc.id, dc.document_id, dc.chunk_index, dc.text, ud.filename, "
        "       MATCH(dc.text) AGAINST (:q IN NATURAL LANGUAGE MODE) AS score "
        "FROM document_chunks dc "
        "JOIN uploaded_documents ud ON ud.id = dc.document_id "
        "WHERE ud.project_id = :pid AND ud.deleted_at IS NULL "
        "  AND MATCH(dc.text) AGAINST (:q IN NATURAL LANGUAGE MODE) "
        + ("  AND ud.filename = :filename " if source_file else "")
        + "ORDER BY score DESC LIMIT :lim"
    )
    params = {
        "q": qtext, "pid": query.project_id,
        "lim": min(max(query.top_k * 3, 20), 60),
    }
    if source_file:
        params["filename"] = source_file
    try:
        rows = db.execute(sql, params).mappings().all()
    except Exception as e:  # noqa: BLE001 —— 索引未建/方言不支持：下次直接走旧扫描
        _FT_INDEX_AVAILABLE = False
        logger.warning(f"[retrieval] FULLTEXT 关键词索引不可用，回退扫描：{str(e)[:160]}")
        return None
    _FT_INDEX_AVAILABLE = True
    out: list[RetrievedSource] = []
    for i, r in enumerate(rows[: min(query.top_k, 12)]):
        out.append(RetrievedSource(
            doc_file=str(r.get("filename") or "未知来源"),
            quote=_quote_clip(str(r.get("text") or "")),
            ref_type="keyword_chunk",
            # MATCH 分数跨度大，融合排序用名次分更稳定（与向量分同量级）
            score=round(max(0.30, 0.95 - i * 0.03), 4),
            source_document_id=int(r.get("document_id") or 0) or None,
            chunk_index=r.get("chunk_index"),
            evidence_kind="document",
        ))
    return out


def _keyword_query_text(question: str) -> str:
    """全文检索查询串：保留中英文实词，去掉标点/疑问词，控制长度。"""
    import re
    q = re.sub(r"[，。！？、；：,.!?;:（）()\[\]【】\"'“”‘’]", " ", question or "")
    parts = re.findall(r"[A-Za-z0-9]{2,}|[\u4e00-\u9fff]{2,}", q)
    text = " ".join(parts)
    return text[:400]


def _keyword_sources(query: RetrievalQuery, db: Session, *,
                     source_file: str | None = None) -> list[RetrievedSource]:
    """路径 B 兜底：关键词召回原文切片。

    优先用 MySQL FULLTEXT(ngram) 索引取 top-K；索引未建（SQLite/旧库）时回退
    分批扫描计算 IDF，只为得分最高的记录载入引用。source_file 用于图谱锚点限域。
    """
    indexed = _keyword_sources_indexed(query, db, source_file=source_file)
    if indexed is not None:
        return indexed
    import math

    from app.infrastructure.database import DocumentChunk, UploadedDocument
    terms = _question_terms(query.question)
    if not terms:
        return []
    hits_by_chunk = []
    df: dict[str, int] = {}
    n_docs = 0
    try:
        rows = (
            db.query(DocumentChunk.id, DocumentChunk.text, UploadedDocument.filename)
            .join(UploadedDocument, DocumentChunk.document_id == UploadedDocument.id)
            .filter(UploadedDocument.project_id == query.project_id,
                    UploadedDocument.deleted_at.is_(None))
            .yield_per(500)
        )
        for cid, text, fname in rows:
            if source_file and fname != source_file:
                continue
            n_docs += 1
            lower = (text or "").lower()
            hit = {t for t in terms if t in lower}
            if hit:
                hits_by_chunk.append((cid, fname or "未知来源", hit))
                for t in hit:
                    df[t] = df.get(t, 0) + 1
    except Exception as e:
        logger.warning(f"[retrieval] 关键词兜底查询失败：{e}")
        return []
    if not hits_by_chunk:
        return []
    weight = {t: math.log(1 + n_docs / d) for t, d in df.items()}
    scored = [
        (sum(weight[t] for t in hit), chunk, fname)
        for chunk, fname, hit in hits_by_chunk
    ]
    scored.sort(key=lambda x: x[0], reverse=True)
    top_score = scored[0][0] or 1.0
    out: list[RetrievedSource] = []
    best = scored[:min(query.top_k, 12)]
    chunks = {c.id: c for c in db.query(DocumentChunk).filter(
        DocumentChunk.id.in_([cid for _, cid, _ in best])).all()}
    for w, cid, fname in best:
        chunk = chunks.get(cid)
        if chunk is None:
            continue
        out.append(RetrievedSource(
            doc_file=fname,
            quote=_quote_clip(chunk.text or ""),
            ref_type="keyword_chunk",
            score=round(min(0.99, 0.3 + 0.6 * w / top_score), 4),
            source_document_id=chunk.document_id,
            chunk_index=chunk.chunk_index,
            evidence_kind="document",
        ))
    return out


def _inference_sources(query: RetrievalQuery, db: Session) -> list[RetrievedSource]:
    """路径 C 补充：语义推理引用（reasoning_results 最新批次，IDF 无需——三元组文本短，
    直接用问题词项命中率打分）。推导产物不得冒充事实：doc_file/ref_type 双标注，
    quote 尾部带"语义推理产物"提示，前端引用卡按 inference 类型着色。"""
    terms = [t for t in _question_terms(query.question) if len(t) >= 2]
    if not terms:
        return []
    rows = (
        db.query(ReasoningResult)
        .filter(ReasoningResult.project_id == query.project_id)
        .order_by(ReasoningResult.id.desc())
        .limit(5000)
        .all()
    )
    if not rows:
        return []
    scored: list[tuple[int, ReasoningResult]] = []
    for r in rows:
        text = f"{r.subject_label}{r.predicate_label}{r.object_label}"
        hits = sum(1 for t in terms if t in text)
        if hits:
            scored.append((hits, r))
    if not scored:
        return []
    scored.sort(key=lambda x: (x[0], x[1].id), reverse=True)
    out: list[RetrievedSource] = []
    for hits, r in scored[:MAX_INFERRED_SOURCES]:
        # 规则推理带规则名；蕴含推理标档位（owlrl/rdfs）
        origin = f"规则「{rule_label(r.rule_name)}」" if r.rule_name else f"语义推导（{r.source}）"
        out.append(RetrievedSource(
            doc_file="语义推理（非原始事实）",
            quote=f"{r.subject_label} —[{r.predicate_label}]→ {r.object_label}（{origin}推导，语义推理产物）",
            ref_type="inference",
            score=round(min(0.8, 0.3 + 0.12 * hits), 4),
            evidence_kind="inference",
            subject=r.subject_label,
            predicate=r.predicate_label,
            object=r.object_label,
            entities=[x for x in (r.subject_label, r.object_label) if x],
        ))
    return out



def _group_edge_facts(facts: list[dict]) -> tuple[list[dict], list[dict]]:
    """图事实聚合：正向 (主体,谓词) 或反向 (宾语,谓词) 达到 ≥2 条即合并。

    纯函数（可测）：输入 _graph_expand 产物，返回 (聚合组列表, 单条事实列表)。
    反向聚合是 2026-11-19 新增：接口字段表是“字段 —属于→ 接口”，按正向分组
    每组只有 1 条，70 个字段全部落到散条后被 MAX_GRAPH_FACTS 挤掉，问答
    答不出“C2504051 的输入项”。反向聚合把同一接口的字段合成一条清单引用。
    """
    fwd: dict[tuple[str, str], list[dict]] = {}
    rev: dict[tuple[str, str], list[dict]] = {}
    for f in facts:
        fwd.setdefault((str(f["subject"]), str(f["predicate"])), []).append(f)
        rev.setdefault((str(f["object"]), str(f["predicate"])), []).append(f)
    agg: list[dict] = []
    used: set[int] = set()

    def _add(fs: list[dict], reverse: bool) -> None:
        if not fs:
            return
        agg.append({"facts": fs, "reverse": reverse})
        used.update(id(x) for x in fs)

    # 正向组优先（既有语义：主体—谓词→对象清单）
    for fs in fwd.values():
        if len(fs) >= 2:
            _add(fs, False)
    # 反向组：只收未被正向组消费的、≥3 条的大组（字段/成员清单）
    for fs in rev.values():
        if len(fs) >= 3 and any(id(x) not in used for x in fs):
            _add(fs, True)
    singles = [f for f in facts if id(f) not in used]
    return agg, singles


def _quote_clip(text: str, cap: int = 1500) -> str:
    """引用截断（根修 3454"数据对不上"）：

    - 表格型引用（markdown 表格行 ≥3 行）：cap 提高到 4000——大表被 2000 字切片后
      quote[:1500] 会把尾部行从 LLM 上下文里整个吃掉（实测 51 个未接入系统丢 5 个）；
    - 截断点回退到最近行边界（不拦腰切行/切单元格）；
    - 截断时保留末尾"…"提示（LLM 知道有后续，不再静默丢失）。
    """
    if not text or len(text) <= cap:
        return text or ""
    # 行式枚举检测：markdown 表格行 / 列表行（- * • 数字. 数字）——枚举型内容
    # （接入清单/限额表/操作步骤清单）截尾=数据点丢失，等同表格待遇（PPT/PDF/Word 常见）
    enum_lines = sum(1 for ln in text.splitlines()
                     if ln.strip().startswith("|")
                     or re.match(r"^(?:[-*•]|\d+[.、)])\s*", ln.strip()))
    limit = 4000 if enum_lines >= 3 else cap
    if len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    if nl > limit * 0.6:
        cut = cut[:nl]
    return cut + "…"


def _focus_terms(question: str) -> list[str]:
    identifiers = re.findall(r"[a-z0-9]+(?:[._/-][a-z0-9]+)+", question.lower())
    return sorted(identifiers + _question_terms(question), key=len, reverse=True)


def _focus_quote(text: str, terms: list[str], cap: int = 1500) -> str:
    """长片段优先保留匹配位置，尤其是单元格末尾和跨片命中。"""
    if len(text) <= cap:
        return text
    clipped = _quote_clip(text, cap) if cap >= 1500 else text[:cap] + "…"
    if len(text) <= len(clipped):
        return clipped
    folded = text.lower()
    for term in terms:
        pos = folded.find(term)
        if pos >= 0:
            if pos + len(term) <= len(clipped) - 1:
                break
            width = max(1, cap - 2)
            start = max(0, min(pos - width // 3, len(text) - width))
            return ("…" if start else "") + text[start:start + width] + (
                "…" if start + width < len(text) else "")
    return clipped


def _document_context(sources, query, db, paths=()):
    """仅回查本项目有效文档，续片两侧最多各带 240 字，不跨记录。"""
    from sqlalchemy import tuple_

    from app.adapters.structured_records import record_context
    from app.infrastructure.database import DocumentChunk, UploadedDocument

    keys = {(s.source_document_id, s.chunk_index + d)
            for s in sources if s.source_document_id and s.chunk_index is not None
            for d in (-1, 0, 1) if s.chunk_index + d >= 0}
    if not keys:
        if paths:
            sources.clear()
        return
    path_keys = {(s.source_document_id, i) for s in paths for i in s.path_chunks}
    keys.update(path_keys)
    rows = db.query(DocumentChunk).join(
        UploadedDocument, DocumentChunk.document_id == UploadedDocument.id
    ).filter(UploadedDocument.project_id == query.project_id, UploadedDocument.deleted_at.is_(None),
             tuple_(DocumentChunk.document_id, DocumentChunk.chunk_index).in_(keys))
    chunks = {(c.document_id, c.chunk_index): c for c in rows}
    if paths:
        # Recall may rank a different system's JSON first just because both rows
        # mention "virtual machine". Only keep graph rows backing these paths.
        allowed = {(key[0], (chunks[key].meta or {}).get("record_start"))
                   for key in path_keys if key in chunks}

        def relevant(s):
            row = chunks.get((s.source_document_id, s.chunk_index))
            if not row:
                return False
            meta = row.meta or {}
            return (meta.get("record_format") not in ("graph", "incomplete")
                    or (row.document_id, meta.get("record_start")) in allowed)
        sources[:] = [s for s in sources if relevant(s)]
    terms = _focus_terms(query.question)
    for source in sources:
        doc, idx = source.source_document_id, source.chunk_index
        c = chunks.get((doc, idx))
        if c is None:
            continue
        meta = c.meta or {}
        text = c.text
        if meta.get("record_start") is not None:
            for d in (-1, 1):
                other = chunks.get((doc, idx + d))
                if not other or (other.meta or {}).get("record_start") != meta["record_start"]:
                    continue
                if d < 0 and other.char_start <= c.char_start <= other.char_end:
                    text = other.text[:c.char_start - other.char_start][-240:] + text
                if d > 0 and other.char_start <= c.char_end <= other.char_end:
                    text += other.text[c.char_end - other.char_start:][:240]
        ctx = record_context(meta)
        if meta.get("record_format") == "incomplete":
            ctx += "，源记录不完整，不能据此断言完整关系"
        source.quote = (f"【{ctx}】\n" if ctx else "") + _focus_quote(text, terms)


def _path_rules(query, db, paths):
    """Apply enabled class/predicate implications only on witnessed, directed edges."""
    from app.infrastructure.database import OntologyRule

    if not query.use_inferred or not isinstance(db, Session):
        return []
    witnessed = {}
    for src in paths:
        # A rule on a branch describes its own endpoints, not the queried pair.
        if src.predicate in ("间接路径", "共享资源候选"):
            continue
        for path in src.path_details:
            for a, edge, b in zip(path["nodes"], path["edges"], path["nodes"][1:]):
                if edge["reverse"]:
                    a,b = b,a
                witnessed[(a["id"],edge["predicate"],b["id"])] = a,edge,b
    if not witnessed:
        return []
    by_condition = {}
    rules = db.query(OntologyRule).filter_by(project_id=query.project_id,enabled=True).order_by(OntologyRule.id).all()
    from app.services.rule_scope import preserves_endpoints
    from app.infrastructure.database import Entity
    classes = {n["ontology_class"] for a, _, b in witnessed.values() for n in (a, b)}
    if rules:
        classes.update(label for label, in db.query(Entity.class_label).filter(
            Entity.project_id == query.project_id, Entity.is_class_node.is_(False),
            Entity.status.notin_(("merged", "rejected"))).distinct())
    classes.update(name for rule in rules for name in (rule.if_subject_class, rule.if_object_class))
    for rule in rules:
        if not preserves_endpoints(rule.if_subject_class, rule.then_predicate, rule.if_object_class, classes):
            continue
        by_condition.setdefault((rule.if_subject_class,rule.if_predicate,rule.if_object_class),[]).append(rule)
    proofs = []
    for a,edge,b in witnessed.values():
        key = (a["ontology_class"],edge["predicate"],b["ontology_class"])
        for rule in by_condition.get(key,()):
            if (a["id"],rule.then_predicate,b["id"]) in witnessed:
                continue
            _rlabel = rule_label(rule.name)
            quote = (f"依据规则「{_rlabel}」（规则ID {rule.id}）和文档中的 {a['name']} —{edge['predicate']}→ "
                     f"{b['name']}，推导 {a['name']} —{rule.then_predicate}→ {b['name']}。该结论属于规则推导。")
            proofs.append(RetrievedSource(doc_file=edge["file"],source_document_id=edge["doc"],
                chunk_index=edge["chunk"],ref_type="inference",evidence_kind="inference",
                subject=a["name"],predicate=rule.then_predicate,object=b["name"],quote=quote,score=0.8,
                verified_claims={"operation": "rule_proof", "rule_id": rule.id, "rule": rule_label(rule.name),
                                 "src": a["id"], "dst": b["id"], "premise": edge["predicate"],
                                 "conclusion": rule.then_predicate}))
            if len(proofs)>=MAX_INFERRED_RESERVED:
                return proofs
    return proofs


def retrieve(query: RetrievalQuery, db: Session | None = None, *, path_only: bool = False) -> list[RetrievedSource]:
    """双路召回 + proximity 融合（07 §4）。db 为 None 时仅向量路径。

    融合规则：文本证据（向量 + 关键词兜底）按分数排满剩余名额，图事实最多占
    MAX_SOURCES//2——此前图事实整体排前曾把向量块全部挤出 10 条引用，
    LLM 拿不到原文只能答"上下文没有"。
    """
    sources: list[RetrievedSource] = []
    class_labels: list[str] = []
    axiom_hits: list[RetrievedSource] = []
    rule_hits: list[RetrievedSource] = []
    _intent, _profile = _intent_profile(query.question)
    facts: list[dict] = []
    paths = []
    if db is not None and query.use_graph and _intent not in ("rule", "rule_list"):
        from app.adapters.graph_paths import path_sources

        paths = path_sources(db, query, explain_gap=path_only)
        pure_path = _pure_path_question(query.question)
        if any(s.topology or s.predicate == "连通范围核对" for s in paths):
            # 纯路径/拓扑题才可提前结束；制度/原因/条件/例外/时间等复合题必须补齐原文。
            if pure_path or path_only:
                return paths
        if paths:
            paths = paths + _path_rules(query,db,paths)
        if paths and pure_path and (
                _intent == "emergency" or re.search("影响|风险|故障|异常|传播", query.question)):
            return paths + _rule_sources(query, db)[:2]
        if path_only and _paths_sufficient(query.question, paths):
            return paths
    if db is not None and not paths:
        # 类锚定枚举：词法优先（问题逐字含类名），未命中走 TBox 向量回退
        class_labels = _match_class_labels(db, query) if query.use_graph else []
        if class_labels:
            sources.extend(_class_inventory_sources(db, query, class_labels))
        # 业务/数据/推理规则：规则意图保底 4 条，其他问题最多补 1 条
        if _profile.get("rules", 0) > 0:
            rule_hits = _rule_sources(query, db)
        # 已声明公理：问题命中约束涉及的类/关系名时注入（高信任，保留名额）
        axiom_hits = (_axiom_sources(query, db)
                      if query.use_graph and _profile["axioms"] > 0 else [])
        # “某个实例的关联对象是什么”也含“是什么”。有明确实例时保留关系证据。
        if query.use_graph and (_profile["expand"] or _intent == "definition"):
            seeds = _match_entities(db, query)
            if _intent == "definition":
                seeds = [e for e in seeds if e.label.lower() in query.question.lower()]
                if seeds:
                    _profile = _INTENT_PROFILES["lookup"]
            facts = _graph_expand(db, query, seeds)
        # 结构边（instance_of/subclass_of）只表达成员关系，类清单引用已覆盖；
        # 挤在图事实名额里会把「访问/途经/包含」等真语义边和原文切片顶掉。
        _structural = {"instance_of", "subclass_of", "sub_class_of", "rdf:type",
                       "type", "属于类"}
        facts = [f for f in facts
                 if str(f.get("predicate") or "") not in _structural]
        if facts:
            prov = _prov_by_entity(db, query.project_id,
                                   sorted({i for f in facts for i in f["entity_ids"]}))
            relation_ids = [f["relation_id"] for f in facts if f.get("relation_id")]
            rel_prov = {p.target_id: p for p in db.query(ProvenanceRecord).filter(
                ProvenanceRecord.project_id == query.project_id,
                ProvenanceRecord.target_type == "relation",
                ProvenanceRecord.target_id.in_(relation_ids))} if relation_ids else {}
            doc_names: dict[int, str] = {}

            def _doc_of(entity_ids: list[int]) -> tuple[str | None, int | None]:
                p = next((prov.get(i) for i in entity_ids if prov.get(i)), None)
                doc_id = p.source_document_id if p else None
                if doc_id and doc_id not in doc_names:
                    d = db.query(UploadedDocument).filter(UploadedDocument.id == doc_id).first()
                    doc_names[doc_id] = d.filename if d else "未知来源"
                return doc_names.get(doc_id, "未知来源" if doc_id else "本体图谱"), doc_id

            def _single_fact(f: dict) -> RetrievedSource:
                # 事实引用 = 端点实体的溯源证据（有 evidence 用原句，无则用三元组文本）
                doc_file, doc_id = _doc_of(f["entity_ids"])
                p = next((prov.get(i) for i in f["entity_ids"] if prov.get(i)), None)
                edge = rel_prov.get(f.get("relation_id"))
                if edge and edge.extraction_method == "json":
                    p = edge
                    if p.source_document_id != doc_id:
                        doc_id = p.source_document_id
                        doc_file = db.query(UploadedDocument.filename).filter(
                            UploadedDocument.id == doc_id, UploadedDocument.project_id == query.project_id
                        ).scalar() or "未知来源"
                use_evidence = p and p.evidence_text and p.extraction_method != "json"
                quote = (p.evidence_text if use_evidence else
                         f"{f['subject']} —{f['predicate']}→ {f['object']}")
                return RetrievedSource(
                    doc_file=doc_file,
                    quote=_quote_clip(quote),
                    char_start=p.char_start if use_evidence or edge else None,
                    char_end=p.char_end if use_evidence or edge else None,
                    ref_type="graph_edge",
                    score=round(f["score"], 4),
                    source_document_id=doc_id,
                    evidence_kind="fact",
                    subject=str(f["subject"]),
                    predicate=str(f["predicate"]),
                    object=str(f["object"]),
                    entities=[str(f["subject"]), str(f["object"])],
                )

            # 枚举聚合（计数题防零头）：同 (主体,谓词) ≥2 条 → 合并成一条对象清单
            # 引用（"X —[调用]→ 30 个对象：C250505A、…"）。"流程涉及哪些接口"类
            # 问题的决定性证据是对象全集，逐条引用会被名额挤掉大半（346 实测
            # 33 条调用边只露 3 条 → 答"3 个接口"）
            agg_groups, singles = _group_edge_facts(facts)
            edge_sources: list[RetrievedSource] = []
            # 聚合引用排在散条前面：融合按 score 排序（同分稳定保序），聚合清单
            # 是枚举问题的决定性证据，必须先进 MAX_GRAPH_FACTS 名额
            for group in agg_groups:
                fs = group["facts"]
                reverse = bool(group.get("reverse"))
                doc_file, doc_id = _doc_of([i for f in fs for i in f["entity_ids"]])
                names = "、".join(str(f["subject"] if reverse else f["object"])
                                 for f in fs[:200])
                more = (f"（共{len(fs)}个，完整清单见图谱）" if len(fs) > 200 else "")
                first_p = next((prov.get(i) for i in fs[0]["entity_ids"] if prov.get(i)), None)
                ev = (first_p.evidence_text[:80] if first_p and first_p.evidence_text
                      else f"{fs[0]['subject']} —{fs[0]['predicate']}→ {fs[0]['object']}")
                if reverse:
                    desc = (f"{fs[0]['object']} ←[{fs[0]['predicate']}]— 共 {len(fs)} 个主体："
                            f"{names}{more}（证据样例：{ev}）")
                    _agg_subject = str(fs[0]["object"])
                    _agg_ents = [_agg_subject] + [str(f["subject"]) for f in fs[:3]]
                else:
                    desc = (f"{fs[0]['subject']} —[{fs[0]['predicate']}]→ 共 {len(fs)} 个对象："
                            f"{names}{more}（证据样例：{ev}）")
                    _agg_subject = str(fs[0]["subject"])
                    _agg_ents = [_agg_subject] + [str(f["object"]) for f in fs[:3]]
                edge_sources.append(RetrievedSource(
                    doc_file=doc_file,
                    quote=_quote_clip(desc, cap=4000),
                    char_start=first_p.char_start if first_p else None,
                    char_end=first_p.char_end if first_p else None,
                    ref_type="graph_edge",
                    score=round(min(1.0, max(f["score"] for f in fs) + 0.01), 4),
                    source_document_id=doc_id,
                    evidence_kind="fact",
                    subject=_agg_subject,
                    predicate=str(fs[0]["predicate"]),
                    object_count=len(fs),
                    entities=[x for x in _agg_ents if x],
                ))
            for f in singles:
                edge_sources.append(_single_fact(f))
            sources.extend(edge_sources)
    if not paths and not class_labels and query.use_graph and db is not None and not facts:
        vec_labels = _tbox_class_anchor(query, db)
        if vec_labels:
            sources.extend(_class_inventory_sources(db, query, vec_labels))
    # 属性分布聚合：计数/构成题才跑（349 修复）
    if not paths and query.use_graph and db is not None and _profile["prop"]:
        sources.extend(_prop_distribution_sources(db, query))
    vector_hits = _vector_sources(query)
    if db is not None and vector_hits:
        ids = {h.source_document_id for h in vector_hits if h.source_document_id}
        if ids:
            active = {i for (i,) in db.query(UploadedDocument.id).filter(
                UploadedDocument.project_id == query.project_id, UploadedDocument.id.in_(ids),
                UploadedDocument.deleted_at.is_(None), UploadedDocument.parse_status == "parsed")}
            vector_hits = [h for h in vector_hits if not h.source_document_id or h.source_document_id in active]
    sources.extend(vector_hits)
    # 关键词兜底始终参与融合（混合检索）：向量相似度对短段落/专有词弱的场景由
    # 词项命中补位；向量正常时两路结果按 (doc_file, quote) 去重互补
    if db is not None:
        sources.extend(_keyword_sources(query, db))

    inventory = [s for s in sources if s.ref_type == "graph_node"]
    text_hits = sorted((s for s in sources if s.ref_type not in ("graph_edge", "graph_node")),
                       key=lambda s: s.score, reverse=True)
    graph_facts = sorted((s for s in sources if s.ref_type == "graph_edge"),
                         key=lambda s: s.score, reverse=True)

    # 先去重再限量：图事实大量共用同一实体证据原文，先截后去会把 5 个名额
    # 全花在重复引用上；图事实去重后最多占半数名额，文本证据保底另一半
    def _dedup(items: list[RetrievedSource]) -> list[RetrievedSource]:
        out: list[RetrievedSource] = []
        key_seen = set()
        for s in items:
            key = ((s.source_document_id, s.chunk_index)
                   if s.source_document_id and s.chunk_index is not None
                   else (s.doc_file, s.quote, s.subject, s.predicate, s.object))
            if key in key_seen:
                continue
            key_seen.add(key)
            out.append(s)
        return out

    # 类锚定实例清单有保留名额（最多 3 条：锚定清单 2 条 + 全图分布概览 1 条）——
    # 枚举问题的决定性证据；全图计数类问题（"总共有多少实例"）依赖概览入选
    # 应急/预案问题优先保原文：压缩图事实名额、多给 2 条原文切片，否则「影响」
    # 和「处置步骤」常被分散到同一切片的两段、切片却被挤出引用列表（386 实测）。
    graph_cap = _profile["graph_facts"]
    source_cap = _profile["sources"]
    # 原文切片保底名额（2026-12-05）：此前「类清单 3 + 公理 2 + 图事实 5」正好
    # 占满 10 条，text_hits 排在最后被整段截掉——拓扑/架构题因此拿不到原文，
    # 本体增强反而答不过纯 RAG（386 CQ467/CQ475 实测）。现在先留够原文再排图源。
    text_pool = _dedup(text_hits)
    text_reserve = max(4, source_cap // 2)
    text_keep = min(len(text_pool), text_reserve)
    graph_budget = max(0, source_cap - text_keep)
    _rule_part = _dedup(rule_hits)[:_profile.get("rules", 0)]
    if _intent == "rule":
        # 规则题：规则引用先占名额，避免被类清单/图事实挤掉
        graph_ordered = (_rule_part
                         + _dedup(inventory)[:_profile["inventory"]]
                         + _dedup(graph_facts)[:graph_cap]
                         + axiom_hits[:_profile["axioms"]])
    else:
        graph_ordered = (_dedup(inventory)[:_profile["inventory"]]
                         + _rule_part
                         + _dedup(graph_facts)[:graph_cap]
                         + axiom_hits[:_profile["axioms"]])
    graph_taken = paths or graph_ordered[:graph_budget]
    selected = text_pool[:source_cap - len(graph_taken)]
    if db is not None:
        _document_context(selected, query, db, paths)
    result = graph_taken + selected
    # 语义推理引用垫底补充（不与事实混排）：
    # 推理引用有保留名额——事实满额时压缩事实到 8 条，保证层级/归属类问题
    # 能拿到推理证据；事实不足时推理最多补 MAX_INFERRED_SOURCES 条
    if not paths and db is not None and query.use_inferred and _profile["infer"]:
        try:
            inferred = _inference_sources(query, db)
        except Exception as e:
            logger.warning(f"[retrieval] 推理引用注入失败，忽略：{e}")
            inferred = []
        if inferred:
            result = result[:max(0, source_cap - MAX_INFERRED_RESERVED)]
            result.extend(inferred[:min(MAX_INFERRED_SOURCES, source_cap - len(result))])
    return result


_QA_SYSTEM_PROMPT = """你是一位熟悉这套业务系统的数据分析同事，基于提供的上下文信息回答用户问题。回答要像同事当面给你讲数据，自然、直接，不要写成系统报告。

【语气与节奏】
- 用说话的方式组织回答，少用"首先/其次/综上所述"这类报告腔和排比句式。
- 篇幅跟着问题的分量走：简单事实问一句答一句就够；构成复杂的问题才分层展开。
- 不要每次都套同一副骨架，让结构跟随问题本身。

【硬约束】（任何情况下不可违反）
1. 只回答所问的事实。当两个对象有共同关联或间接路径时，概述这些事实并单独回答所问关系，明确区分关系类型和方向。仅查到核对记录时只说“当前资料未记录……”并点明具体对象和关系。不得把未记录说成不存在。不要追加猜测、免责声明、查询建议或客套话。
2. 引用标注 [1][2][3] 放在相关语句的末尾。
3. 说业务人话：不出现"实例/类节点/锚定/通道/概览引用"这类实现词汇；类名可以直接用，但句子要像人在解释数据。
4. 引用里写"共 N 个/共 N 项"但只列出其中一部分时，**必须明确说出总数**，并说明"当前列出的是其中 M 个/示例"，不得把已列项当成全集。
5. 来源标注为"本体图谱 · query_facts（确定性查询）"的引用是工具查出的全集/计数，**优先于**其它图谱摘要；清单/字段题必须按它的 items 逐项或按业务分组列全（total > 200 时列前 50 并说明剩余），不得用"等"省略，也不得说"工具没给/去图谱查"。

【计数与构成】（仅计数、统计、构成类问题适用）
- 数字要能对上账：引用里带"来源：文档×数量"时，按"总共 N，其中 A 文档 X 个、B 文档 Y 个"讲清楚。
- 引用给出"类族去重口径"时以去重总数为准，相近类的数量可一并提及并说明差别；"某流程涉及哪些 X"以对象清单型引用（如 X —[调用]→ 30 个对象）的全集计数，不要数引用条数。
- 长清单被上下文预算截断时，回答"共 N 个"并列出可见部分；不要把"当前可见的 M 个"说成"全部 N 个"。
- 按属性分组计数时，各组之和必须等于总数；属性缺失的实例归入"未标注"单列，不得漏掉这一项。

【应急处置类问题】
用户问应急预案、影响、处置/救治步骤时：先用一句话明确「影响」，再按资料原文顺序列处置/救治步骤，步骤要带编号和关键操作；资料里某段步骤缺失时，明确说明缺哪一段，不要把其他预案的步骤套过来。

【业务规则 / 数据规则】
引用标为「业务规则」「数据规则」「推理规则」时，按其原文回答（必填、枚举、阈值、执行频率、约束等）；规则里没有的细节不要自行补充，也不要把业务规则当成已发生的业务事实。
引用是「规则清单」时，逐条列出具体规则（可按业务/数据/推理/结构公理分组），不要只回答“有 N 条”。
「已声明公理」的条数以引用里的数字为准；「关系定义域/值域约束」是关系属性，不计入公理数，回答时不要把它们加到公理总数里。

【语义推理引用】
来自公理/规则推导的结论可用于归属、层级类问题，表述成"根据语义推导"，和文档原文区分开。

【引用格式说明】：[1] 表示引用第 1 条参考信息，以此类推。
"""

_ANSWER_TAIL = "\n\n请根据以上信息回答问题，并在适当位置标注引用标号："


MAX_QA_CONTEXT_CHARS = 12000

# 应急/预案类问题：原文切片必须同时保住「影响」和「处置步骤」两段。
# 普通切片按头部截断时，后者常被 1100 字符预算切掉（实测预案三「马坡职场网络
# 异常」只答出影响、说步骤缺失，其实步骤就在同一切片的后半段）。
_EMERGENCY_RE = re.compile(r"(应急|预案|处置|救治|影响|步骤|故障|异常|切换)")
_STEP_MARKERS = ("处置策略", "处置步骤", "救治步骤", "具体步骤", "操作步骤",
                 "处置方案", "应急措施")
_IMPACT_MARKERS = ("◆影响：", "◆影响:", "影响：")


def _emergency_excerpt(text: str, cap: int) -> str | None:
    """从含应急语义的切片里抽取「影响 + 处置步骤」两段，返回 None 表示不适用。"""
    step_at = -1
    for m in _STEP_MARKERS:
        i = text.find(m)
        if i >= 0 and (step_at < 0 or i < step_at):
            step_at = i
    if step_at < 0:
        return None
    imp_at = -1
    for m in _IMPACT_MARKERS:
        i = text.find(m)
        if i >= 0 and (imp_at < 0 or i < imp_at):
            imp_at = i
    head = ""
    if 0 <= imp_at < step_at:
        end = text.find("\n", imp_at)
        head = text[imp_at:end if end > 0 else imp_at + 160].strip()
    room = max(0, cap - len(head) - 1)
    body = text[step_at:step_at + room].strip()
    out = f"{head}\n{body}".strip() if head else body
    return out or None


def _build_user_prompt(question: str, sources: list[RetrievedSource]) -> str:
    """拼 QA 上下文（预算 12k 字符，优先保图谱事实/清单，文本切片后置压缩）。

    17-19k 字符的长上下文会把首 token 拖到几十秒；图事实/清单是枚举题的决定性
    证据，给 2400 字符额度，普通原文切片 1100 字符；总额耗尽后只保留来源标题。
    应急/预案类问题的原文切片改用「影响 + 处置步骤」摘录，并放宽到 2600 字符，
    避免步骤段被头部截断吃掉。
    """
    _intent, _profile = _intent_profile(question)
    budget = _profile["budget"]
    emergency = _intent == "emergency"
    lines: list[str] = []
    for i, s in enumerate(sources):
        is_text = s.ref_type not in ("graph_edge", "graph_node", "axiom")
        cap = 1100 if is_text else (4000 if s.evidence_kind == "rule" else 2400)
        quote = str(s.quote or "")
        if emergency and is_text:
            excerpt = _emergency_excerpt(quote, 2600)
            if excerpt:
                quote, cap = excerpt, 2600
        allowed = max(0, min(cap, budget))
        if not allowed:
            break
        if len(quote) > allowed:
            if is_text and not emergency:
                prefix, sep, body = quote.partition("\n") if quote.startswith("【") else ("", "", quote)
                if len(prefix) + len(sep) < allowed:
                    quote = prefix + sep + _focus_quote(
                        body, _focus_terms(question), allowed - len(prefix) - len(sep))
            if len(quote) > allowed:
                quote = quote[:allowed].rstrip() + "…"
        budget -= len(quote)
        label = s.predicate if s.predicate in ("直接关系核对", "间接路径", "共享资源候选", "关联路径") else s.ref_type
        lines.append(f"[{i + 1}] 来源：{s.doc_file}（{label}）\n    内容：{quote}")
    context = "\n\n".join(lines)
    for number, src in enumerate(sources, 1):
        if src.topology:
            from app.adapters.connectivity import render_context
            context = render_context(src.topology, number) + "\n\n" + context[:5000]
            break
        if src.predicate == "连通范围核对":
            context += "\n按核对范围说明结果。需要消歧时列出可选名称和 #编号 请用户指定，不猜测所指记录。"
    direct_gap = bool(sources) and all(s.predicate == "直接关系核对" for s in sources)
    if _path_hits(sources) and not direct_gap:
        context += "\n明确区分原文、身份匹配候选与规则推导，推导结论需写明规则及前提。只陈述当前证据支持的事实。故障分析区分路径可达、规则适用前提与实际影响。无明确规则时只列可能相关对象。"
    if direct_gap:
        context += ("\n用一句话回答，格式为「当前图谱未记录 A 与 B 之间的关系名称 [1]。」"
                    "A、B 沿用问题中的称呼，关系名称替换为用户所问的具体关系，引用使用实际编号。"
                    "仅输出这句，省略核对过程、解释和补充说明。")
    elif any(s.predicate in ("共享资源候选", "间接路径", "直接关系核对") for s in sources):
        context += ("\n综合各组证据，分别标注引用。先陈述已证实的关联及数量，再明确回答所问关系。"
                    "直接关系只看两个对象之间语义符合问题、方向正确的原始边或原文明示。"
                    "反向关系按原方向说明。其他类型的边只描述其实际含义。"
                    "间接路径交代关键中间对象，不把多段关系合成直接关系。"
                    "共同节点与跨记录字段一致要区分，写明类别、数量及匹配依据。不同文档的同组统计只计一次。"
                    "共同关联不能单独证明调用、依赖、归属或因果。"
                    "所问直接关系无记录时简述当前资料未记录该关系。不要追加推测、免责声明或建议。")
    elif _path_hits(sources):
        context += ("\n只回答所问关系并标注引用，不要逐行照抄证据。逐边核对关系含义与方向，反向关系不可倒置。仅有其他类型关系时如实说明，所问关系未记录。请按路径中的节点类别和箭头回答，区分直接连接和经由中间节点的路径。"
                    "只有连接证据时只能说连接，禁止推断部署、运行、挂载或调用。不要把同类型其他系统的节点混入结果。角色标签只表明标记，不能证明正在运行、"
                    "存在独立软件节点或具体库名。数量以相应路径统计为准，未完整列出时标明仅为示例。")
    return f"【用户问题】\n{question}\n\n【参考信息列表】\n{context}{_ANSWER_TAIL}"


def _path_hits(sources):
    return [s for s in sources if s.path_chunks or s.path_details]


_TOPOLOGY_PREDICATES = ("关联路径", "间接路径", "共享资源候选",
                        "直接关系核对", "关系核对", "连通范围核对")


def _topology_hits(sources) -> bool:
    """是否存在确定性拓扑/关系证据（用于决定是否让 graph_agent 接管）。"""
    return any(getattr(s, "predicate", "") in _TOPOLOGY_PREDICATES
               for s in (sources or []))


_COMPOUND_QUESTION_RE = re.compile(
    r"为什么|为何|原因|条件|例外|制度|规定|条款|依据|时间|何时|多久|频率|周期|"
    r"步骤|流程|预案|应急|处置|解释|建议|区别|比较"
)


def _pure_path_question(question: str) -> bool:
    """纯拓扑/路径题可提前结束；涉及制度、原因、条件、例外、时间等复合问题不提前。"""
    return not bool(_COMPOUND_QUESTION_RE.search(question or ""))


def _paths_sufficient(question, paths):
    """Skip extra recall for pure path lookups, never skip model synthesis for compound."""
    if not _pure_path_question(question):
        return False
    if any(s.predicate == "直接关系核对" for s in paths):
        return True
    if not paths or re.search(r"为什么|原因|解释|分析|建议|区别|比较|是否|能否|风险|怎么|如何|时间|多久|何时", question):
        return False
    return any(s.predicate in ("路径核对", "共享资源候选") for s in paths) or bool(re.search(
        r"拓扑|路径|链路|关联|联系|连接|关系|属于|对应|下沉|挂载|部署|承载|在哪|上游|下游|依赖", question))


def _fallback_answer(question: str, sources: list[RetrievedSource]) -> str:
    """模型不可用/返回空时的兜底：应急题直接按原文整理「影响 + 处置步骤」。

    原来的兜底只是把前 5 条引用原样拼出来，用户看到的是资料片段而不是答案；
    应急处置类问题即使模型挂了，也必须能拿到影响和规定步骤。
    """
    if not sources:
        return "未检索到足够的相关信息，无法回答该问题。"
    if _path_hits(sources):
        return "\n\n".join(f"[{i}] {s.quote}" for i, s in enumerate(sources, 1)
                            if s.path_chunks)
    if _EMERGENCY_RE.search(question or ""):
        terms = [t for t in _question_terms(question or "") if len(t) >= 2]
        cands: list[tuple[int, int, str]] = []
        seen: set[str] = set()
        for order, s in enumerate(sources):
            ex = _emergency_excerpt(str(s.quote or ""), 2600)
            if not ex:
                continue
            key = ex[:60]
            if key in seen:
                continue
            seen.add(key)
            # 兜底也要挑和问题最贴近的预案段落：问「切换」时不能只给网络异常那段
            hit = sum(1 for t in terms if t in ex)
            cands.append((hit, order, ex))
        if cands:
            cands.sort(key=lambda x: (-x[0], x[1]))
            parts = [ex for _, _, ex in cands[:2]]
            return ("（对话模型暂时不可用，以下直接按资料原文整理影响和处置内容）\n\n"
                    + "\n\n".join(parts))
    return "根据检索到的信息：\n" + "\n".join(
        f"[{i + 1}] {s.quote}" for i, s in enumerate(sources[:5]))


def _confidence(sources: list[RetrievedSource]) -> float:
    """启发式置信：top 引用相似度均值，上限 0.95（不伪造确定感）。"""
    if not sources:
        return 0.0
    top = sources[:5]
    return round(min(0.95, sum(s.score for s in top) / len(top) * 0.9 + 0.05), 3)


def _tool_args_desc(args: dict) -> str:
    """query_facts 条件 → 用户能看懂的查询说明（不再暴露 JSON/工具名）。"""
    kind = str(args.get("kind") or "relations")
    kind_desc = "关联关系" if kind in ("relation", "relations", "关系") else "实例清单"
    parts: list[str] = []
    if args.get("entity_label"):
        parts.append(f"实体「{args['entity_label']}」")
    if args.get("subject_label"):
        parts.append(f"主体「{args['subject_label']}」")
    if args.get("object_label"):
        parts.append(f"客体「{args['object_label']}」")
    if args.get("class_label"):
        parts.append(f"类「{args['class_label']}」")
    if args.get("predicate"):
        parts.append(f"关系「{args['predicate']}」")
    if args.get("label_contains"):
        parts.append(f"名称含「{args['label_contains']}」")
    cond = "、".join(parts) if parts else "全图"
    return f"{cond}的{kind_desc}"


def _tool_observations_to_sources(observations: list[dict]) -> list[RetrievedSource]:
    """query_facts 工具结果 → 用户能读的图谱引用（不再暴露 JSON/工具名）。"""
    out: list[RetrievedSource] = []
    seen: set[str] = set()
    for obs in observations or []:
        res = obs.get("result") or {}
        if not isinstance(res, dict) or res.get("error"):
            continue
        total = int(res.get("total") or 0)
        returned = int(res.get("returned") or 0)
        items = res.get("items") or []
        if total <= 0 or not items:
            continue
        args = obs.get("args") or {}
        key = json.dumps({"args": args, "total": total, "returned": returned},
                         ensure_ascii=False, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        lines: list[str] = []
        for x in items[:300]:
            if isinstance(x, dict) and "predicate" in x:
                lines.append(f"- {x.get('subject') or '?'} —[{x.get('predicate')}]→ "
                             f"{x.get('object') or '?'}")
            elif isinstance(x, dict):
                props = x.get("props") or {}
                prop_txt = "；".join(f"{k}={v}" for k, v in list(props.items())[:8])
                lines.append(f"- {x.get('label') or '?'}（{x.get('class_label') or ''}）"
                             + (f"：{prop_txt}" if prop_txt else ""))
        more = ""
        if res.get("has_more"):
            next_offset = res.get("next_offset")
            if next_offset is None:
                next_offset = int(args.get("offset") or 0) + returned
            more = f"（还有 {total - returned} 条未展示，next_offset={next_offset}）"
        quote = (f"图谱查询：{_tool_args_desc(args)}\n"
                 f"共 {total} 条，本页 {returned} 条{more}\n" + "\n".join(lines))
        if len(quote) > 12000:
            quote = quote[:12000] + "\n（结果过长已截断，完整数据在图谱里）"
        out.append(RetrievedSource(
            doc_file="本体图谱 · 确定性查询",
            quote=quote,
            ref_type="tool_query",
            score=0.995,
            evidence_kind="tool",
        ))
    return out


def _augment_with_qa_tools(query: RetrievalQuery, sources: list[RetrievedSource],
                           db: Session | None, llm: LLMClient | None
                           ) -> tuple[list[RetrievedSource], list[dict], int, list[dict]]:
    """清单/计数类问题先走 query_facts 工具；失败静默回落原检索。"""
    if db is None or llm is None or not query.use_graph or _path_hits(sources) or any(s.predicate == "连通范围核对" for s in sources):
        return sources, [], 0, []
    try:
        from app.services.qa_tool_loop import run_qa_tool_loop, should_use_tools

        if not should_use_tools(query.question):
            return sources, [], 0, []
        # 首轮图谱证据已足够（清单/边事实 ≥3 条）时不再让模型做工具规划：
        # 工具规划多一次 LLM 往返，是 90s+ 时延的主要增量之一。
        _graph_hits = sum(1 for s in sources
                          if s.ref_type in ("graph_edge", "graph_node", "tool_query"))
        _has_code = bool(re.search(r"(?<![A-Za-z0-9])[A-Za-z]{1,5}\d{4,}[A-Za-z]?(?![A-Za-z0-9])",
                                   query.question or ""))
        if _graph_hits >= 3 and not _has_code:
            return sources, [], 0, []
        info = run_qa_tool_loop(db, query.project_id, query.question, llm)
        observations = info.get("observations") or []
        tool_sources = _tool_observations_to_sources(observations)
        tool_meta: list[dict] = []
        for obs in observations:
            res = obs.get("result") or {}
            if int(res.get("total") or 0) <= 0:
                continue
            tool_meta.append({
                "args": obs.get("args") or {},
                "total": int(res.get("total") or 0),
                "returned": int(res.get("returned") or 0),
                "has_more": bool(res.get("has_more")),
            })
        if not tool_sources:
            return sources, info.get("calls") or [], 0, tool_meta
        # 工具结果是确定性全集，放最前：模型先看到 total/items，再读普通检索引用，
        # 避免被后面的类清单/边引用带偏（C2504051 实测工具在第 11 条时模型只说“去图谱查”）。
        return (tool_sources + sources, info.get("calls") or [],
                len(tool_sources), tool_meta)
    except Exception as e:  # noqa: BLE001 —— 工具失败不阻断问答
        logger.warning(f"[retrieval] QA 工具查询失败，回落原检索：{e}")
        return sources, [], 0, []


_SHARED_PREDICATE = "共享资源候选"


def _shared_claims(sources) -> dict | None:
    for s in sources:
        c = getattr(s, "verified_claims", None)
        if isinstance(c, dict) and c.get("operation") == "shared_meeting":
            return c
    return None


def _shared_meeting_labels(sources) -> list[str]:
    """共享证据里两侧都经过的共同节点名称（每个 group 的路径末端）。"""
    claims = _shared_claims(sources)
    if claims:
        out: list[str] = []
        for g in claims.get("groups") or []:
            out.extend(g.get("meetings") or [])
        return list(dict.fromkeys(out))
    counts: dict[str, int] = {}
    for s in sources:
        if getattr(s, "predicate", "") != _SHARED_PREDICATE:
            continue
        for det in (s.path_details or []):
            if not isinstance(det, dict):
                continue
            nodes = det.get("nodes") or []
            if not nodes:
                continue
            name = str((nodes[-1] or {}).get("name") or "")
            if name:
                counts[name] = counts.get(name, 0) + 1
    shared = [k for k, n in counts.items() if n >= 2]
    return shared or list(counts)


def _shared_answer_violation(question: str, sources, answer: str) -> str:
    """共享关系答案的一致性校验（指南 §5.3，确定性零 LLM）。

    只检查两件高置信、可判定的事：
    1. 回答必须覆盖至少一个已验证的共同资源（否则证据没被用上）；
    2. 共享资源不得被表述成两个对象之间的直接调用/连接（否定句允许）。
    返回空串表示通过；否则返回用于重生成的约束说明。
    """
    if str(os.getenv("SHARED_ANSWER_GUARD_ENABLED", "1")).strip().lower() in (
            "0", "false", "off", "no"):
        return ""
    citations = [int(n) for n in re.findall(r"\[(\d{1,8})\]", answer or "")]
    if any(n < 1 or n > len(sources) for n in citations):
        return "引用编号越界，请仅引用本次检索提供的证据。"
    cited = [sources[n - 1] for n in citations]
    for number, src in enumerate(sources, 1):
        if src.topology:
            from app.adapters.connectivity import answer_violation
            error = answer_violation(src.topology, answer, citations, number)
            if error:
                return error
    if "直接" in question and "调用" in question:
        for clause in re.split(r"[。；;！？\n]", answer or ""):
            if "调用" not in clause or re.search(
                    r"无|没有|未|不存在|不能|无法|不支持|间接|不是|并非|不代表|不构成|"
                    r"不属于|不等于|不证明|不表示|不算|未见|未发现|0\s*条", clause):
                continue
            if not any(s.predicate == "关联路径" and any(
                    len(d.get("edges", [])) == 1 and "调用" in d["edges"][0]["predicate"]
                    for d in s.path_details) for s in cited):
                return "直接调用须引用有向调用边，普通关联和共享路径无法证明调用。"
    if not any(getattr(s, "predicate", "") == _SHARED_PREDICATE for s in sources):
        return ""
    text = (answer or "").strip()
    if not text:
        return ""
    # 覆盖断言只对"共同/共享"意图生效：直接关系问题可以只回答"没有"，
    # 不能因为它没重复共享资源就判失败（指南 §5.2 语义）。
    from app.adapters.shared_paths import shared_intent

    if shared_intent(question):
        meetings = _shared_meeting_labels(sources)
        if meetings and not any(m in text for m in meetings[:8]):
            return ("回答未提及任何已验证的共同资源（" + "、".join(meetings[:3]) +
                    "），请按证据列出共同对象及其两侧路径。")
        claims = _shared_claims(sources)
        if claims:
            peers: list[str] = []
            for g in claims.get("groups") or []:
                peers.extend(g.get("peers") or [])
            peers = list(dict.fromkeys(peers))
            confirmed = [p for g in claims.get("groups", []) if g.get("confirmed") for p in g["peers"]]
            if confirmed and any(
                re.search(r"(?:没有|未记录|不存在|未发现|没有找到)[^。，；\n]{0,45}(?:共用|共享|共同)", clause)
                and not (re.search(r"(?:其他|其它|更多|其余|此外|额外)", clause)
                         and not any(peer in clause for peer in confirmed))
                for clause in re.split(r"[。，；\n]", text)
            ):
                return "已有共同对象的事实，不能否定共同关系。请按原文端点类型列出：" + "、".join(confirmed[:10])
            if confirmed and len(confirmed) <= 8 and any(p not in text for p in confirmed):
                return "请列出已核验的全部目标对象：" + "、".join(confirmed)
            if peers and not any(p in text for p in peers[:8]):
                return ("回答未提及共同关系中的目标对象（" + "、".join(peers[:3]) +
                        "），请按证据说明目标是谁。")
    claims = _shared_claims(sources)
    direct_total = 0
    if claims:
        dr = claims.get("direct_relation")
        if isinstance(dr, dict):
            direct_total = int(dr.get("total") or 0)
        # 数量覆盖：回答若写了"共 N 组"，必须与事实包一致（指南 P0-4）。
        groups_total = int(claims.get("groups_total") or 0)
        if groups_total:
            nums = re.findall(r"共\s*(\d+)\s*组|(\d+)\s*组(?:资源|匹配|共享)", text)
            claimed = {int(a or b) for a, b in nums if (a or b)}
            if claimed and groups_total not in claimed:
                return (f"回答中的组数（{'、'.join(str(n) for n in sorted(claimed))}）"
                        f"与已验证事实（{groups_total} 组）不一致，请按证据纠正。")
        # 引用覆盖：共享事实必须带至少一个 [n] 角标（指南 §5.3）。
        if shared_intent(question) and not re.search(r"\[\d+\]", text):
            return "回答缺少引用编号 [n]，请为每条共享事实标注来源。"
    if citations and shared_intent(question) and not any(s.predicate == _SHARED_PREDICATE for s in cited):
        return "共享结论须引用相应的共享路径证据。"
    for clause in re.split(r"[。；;！!？?\n]", text):
        if "直接" not in clause or not re.search(r"调用|连接|关联|关系|依赖|链路", clause):
            continue
        if re.search(r"规则|前提|推导|推出|若.{0,20}则", clause):
            continue
        if re.search(r"没有|无|未|不存在|0\s*条|零|不能|无法|不是|并非|而非|非原文|非直接|不算|不应|不属于|不代表|不表示|不构成|不说明|不意味|不证明|候选|仅(?:表示|为|是|有)", clause):
            continue
        if not direct_total:
            return "共享资源只能说明共同关联，不能表述为两个对象之间的直接调用/连接。"
        edges = claims["direct_relation"].get("edges", [])
        for verb in ("调用", "依赖", "投资", "签署"):
            if verb not in clause:
                continue
            supported = any(verb in e["predicate"] and e["subject"] in clause and e["object"] in clause
                            and clause.index(e["subject"]) < clause.index(e["object"]) for e in edges)
            if not supported:
                return f"没有匹配当前主体、客体和方向的直接{verb}证据。"
    return ""


def _checked_answer(query, sources, llm, answer, system_prompt=None, temperature=None):
    """Retry once over the same evidence. Never publish a rejected draft."""
    violation = _shared_answer_violation(query.question, sources, answer)
    if not violation:
        return answer, False
    try:
        resp = llm.call_llm_text(
            system_prompt=(system_prompt or _QA_SYSTEM_PROMPT) + "\n\n" + violation,
            user_prompt=_build_user_prompt(query.question, sources), stream=None,
            timeout=getattr(llm, "qa_timeout", 60.0), max_retries=1,
            temperature=temperature, max_tokens=2200)
        revised = (resp.get("content", "") if isinstance(resp, dict) else str(resp or "")).strip()
        if revised and not _shared_answer_violation(query.question, sources, revised):
            return revised, True
    except Exception:
        logger.warning("[retrieval] answer validation retry failed")
    return "", True


def _evidence_summary(question: str, sources: list[RetrievedSource]) -> str:
    """模型不可用/输出未通过核验时的确定性摘要：只陈述已核验证据与范围，不补造事实。"""
    if not sources:
        return "未检索到足够的相关信息，无法回答该问题。"
    if _path_hits(sources) or _EMERGENCY_RE.search(question or ""):
        base = _fallback_answer(question, sources)
        if base and not base.startswith(("未检索到", "根据检索到的信息")):
            return base
    lines: list[str] = []
    for number, src in enumerate(sources[:6], 1):
        if src.topology:
            try:
                from app.adapters.connectivity import render_context
                lines.append("- " + render_context(src.topology, number, instructions=False)[:400])
                continue
            except Exception:  # noqa: BLE001
                pass
        quote = _quote_clip(str(src.quote or "").strip(), cap=260)
        if not quote:
            continue
        lines.append(f"- {src.doc_file or '证据'}：{quote} [{number}]")
    if not lines:
        return _fallback_answer(question, sources)
    return "根据已核验的检索证据：\n" + "\n".join(lines)


def _deterministic_non_topology_answer(query: RetrievalQuery, db: Session | None,
                                       sources: list[RetrievedSource]
                                       ) -> tuple[str | None, list[RetrievedSource]]:
    """计数/枚举题模板化回答（零生成）：只在能确定性回答时返回。

    优先用类锚定实例清单证据；其次用 query_facts 的确定性全集查询（编码/类/实体）。
    其它情况返回 (None, sources)，交给最多一次生成或已核验摘要。
    """
    intent = _question_intent(query.question)
    if intent not in ("count", "list"):
        return None, sources
    # 1) 类锚定实例清单证据
    for idx, src in enumerate(sources, 1):
        if src.ref_type != "graph_node":
            continue
        m = re.search(r"「(.+?)」实例清单：共\s*(\d+)\s*条", str(src.quote or ""))
        if not m:
            continue
        label, total = m.group(1), int(m.group(2))
        lines = [ln[2:].strip() for ln in str(src.quote or "").splitlines()
                 if ln.strip().startswith("- ")]
        shown = lines[:80]
        listed = "、".join(shown)
        more = (f"（引用仅列前 {len(shown)} 项，完整清单以图谱为准）"
                if total > len(shown) else "")
        verb = "共有" if intent == "count" else "有以下"
        return f"「{label}」{verb} {total} 条实例 [{idx}]：{listed}{more}。", sources
    if db is None or not query.use_graph:
        return None, sources
    try:
        from app.services.fact_query import query_facts
        from app.services.qa_tool_loop import _likely_class_label, _prefetch_args

        args: dict | None = None
        prefetch = _prefetch_args(query.question)
        if prefetch:
            args = {**prefetch, "limit": 200}
        else:
            cls = _likely_class_label(db, query.project_id, query.question)
            if cls:
                args = {"kind": "entities", "class_label": cls, "limit": 200, "offset": 0}
        if args is None:
            seeds = _match_entities(db, query)
            if seeds and re.search(r"哪些|什么|列出|清单|包含|字段|输入项|输出项|成员", query.question):
                args = {"kind": "relations", "entity_label": seeds[0].label,
                        "limit": 200, "offset": 0}
        if args is None:
            return None, sources
        safe = dict(args)
        if str(safe.get("kind") or "") == "entities":
            safe["include_classes"] = False
        res = query_facts(db, query.project_id, safe)
        total = int(res.get("total") or 0)
        if total <= 0:
            return None, sources
        obs_sources = _tool_observations_to_sources(
            [{"tool": "query_facts", "args": args, "result": res}]
        )
        if not obs_sources:
            return None, sources
        merged = obs_sources + [s for s in sources if s.ref_type != "tool_query"]
        items = res.get("items") or []
        if str(args.get("kind") or "") == "relations":
            lines = [
                f"{x.get('subject') or '?'}—[{x.get('predicate')}]→{x.get('object') or '?'}"
                for x in items[:100] if isinstance(x, dict)
            ]
        else:
            lines = [str(x.get("label") or "") for x in items[:100]
                     if isinstance(x, dict) and x.get("label")]
        more = f"（共 {total} 条，此处列出前 {len(items[:100])} 条）" if total > len(items[:100]) else ""
        desc = _tool_args_desc(args)
        answer = f"{desc}共 {total} 条 [1]：" + "、".join(lines) + (f"{more}" if more else "") + "。"
        return answer, merged
    except Exception as e:  # noqa: BLE001 —— 确定性查询失败回落通用链路
        logger.warning(f"[retrieval] 确定性列举查询失败，回落通用链路：{e}")
        return None, sources


def _channels_of(sources: list[RetrievedSource]) -> list[str]:
    channels: list[str] = []
    for s in sources:
        if s.path_details or s.topology or s.predicate in (
                "关联路径", "间接路径", "共享资源候选", "直接关系核对", "连通范围核对", "路径核对"):
            name = "graph_paths"
        elif s.ref_type == "graph_edge":
            name = "graph_fact"
        elif s.ref_type == "graph_node":
            name = "class_inventory"
        elif s.ref_type == "axiom":
            name = "rule"
        elif s.ref_type == "inference":
            name = "inference"
        elif s.ref_type == "vector_chunk":
            name = "vector"
        elif s.ref_type == "keyword_chunk":
            name = "keyword"
        elif s.ref_type == "tool_query":
            name = "tool_query"
        else:
            name = s.ref_type or "other"
        if name not in channels:
            channels.append(name)
    return channels


def _grounded_fallback(query: RetrievalQuery, db: Session | None = None,
                       llm: LLMClient | None = None, *,
                       system_prompt: str | None = None,
                       temperature: float | None = None,
                       base_log: dict | None = None,
                       prefetched_sources: list[RetrievedSource] | None = None) -> QAResult:
    """Grounded 通用链路：检索 → 至多一次生成 → 程序校验 → 已核验摘要降级。"""
    t0 = time.time()
    log = dict(base_log or {})
    log.setdefault("mode", "grounded")
    log.setdefault("qa_mode", "grounded")
    log.setdefault("channels", [])
    log.setdefault("generations", 0)
    log.setdefault("degradation", None)
    log.setdefault("stage_ms", {})
    log.setdefault("entities_hit", [])
    log.setdefault("evidence_ids", [])
    log["search_scope"] = {"top_k": query.top_k, "max_expansion_hops": query.max_expansion_hops}

    embed_stats = {"requests": 0, "errors": 0}
    embed_token = _EMBED_STATS.set(embed_stats)
    try:
        t_retrieve = time.monotonic()
        if prefetched_sources is not None:
            sources = list(prefetched_sources)
        else:
            sources = (retrieve(query, db=db, path_only=True) if db is not None and not system_prompt
                       else retrieve(query, db=db))
        log["stage_ms"]["retrieve"] = int((time.monotonic() - t_retrieve) * 1000)
    finally:
        _EMBED_STATS.reset(embed_token)
    log["embedding_requests"] = int(embed_stats.get("requests") or 0)
    if embed_stats.get("errors") and not log.get("degradation"):
        log["degradation"] = "vector_unavailable"
    log["channels"] = list(dict.fromkeys(log.get("channels", []) + _channels_of(sources)))
    if sources:
        try:
            from app.services import grounded_qa as _grounded_qa

            _grounded_qa.attach_evidence_topology(query, db, sources)
        except Exception as exc:  # noqa: BLE001 —— 拓扑兜底失败不影响回答
            logger.warning(f"[retrieval] 证据拓扑补充失败：{type(exc).__name__}")

    inv = [s for s in sources if s.ref_type == "graph_node"]
    axm = [s for s in sources if s.ref_type == "axiom"]
    gef = [s for s in sources if s.ref_type == "graph_edge"]
    txt = [s for s in sources if s.ref_type not in ("graph_node", "graph_edge", "axiom")]
    anchored = [m.group(1) for s in inv if (m := re.match(r"「(.+?)」类共", s.quote))]
    reasoning: list[str] = []
    if anchored:
        reasoning.append(f"类锚定命中：{'、'.join(anchored[:4])}（实例清单/分布概览 {len(inv)} 条）")
    elif sources and all(s.predicate == "直接关系核对" for s in sources):
        reasoning.append("已核对两个方向，直接关系 0 条")
    elif _path_hits(sources):
        reasoning.append("沿已验证的实例连接追踪路径，按目标节点去重")
    else:
        reasoning.append("未命中类锚定，走文本通道")
    if axm:
        reasoning.append(f"公理约束参与 {len(axm)} 条（定义域/值域/互斥等）")
    reasoning.append(f"图谱事实 {len(gef)} 条 | 文本切片 {len(txt)} 条 → 融合排序取 {len(sources)} 条")

    answer = ""
    model_name = None
    used_model = False
    deterministic, sources = _deterministic_non_topology_answer(query, db, sources)
    if deterministic is not None:
        answer = deterministic
        log["channels"] = list(dict.fromkeys(log.get("channels", []) + ["template"]))
        reasoning.append("计数/枚举题：使用确定性模板回答（零生成调用）")
    elif sources and llm is not None:
        log["generations"] = int(log.get("generations") or 0) + 1
        t_generate = time.monotonic()
        try:
            resp = llm.call_llm_text(
                system_prompt=system_prompt or _QA_SYSTEM_PROMPT,
                user_prompt=_build_user_prompt(query.question, sources),
                stream=None,
                timeout=getattr(llm, "qa_timeout", 60.0), max_retries=1,
                temperature=temperature,
                max_tokens=2200,
            )
            answer = (resp.get("content", "") if isinstance(resp, dict) else str(resp)).strip()
            model_name = getattr(llm, "model", None)
            violation = _shared_answer_violation(query.question, sources, answer) if answer else ""
            if not answer:
                log["degradation"] = "empty_model_answer"
                reasoning.append("模型返回为空，返回已核验事实摘要")
                answer = _evidence_summary(query.question, sources)
            elif violation:
                log["degradation"] = "answer_validation_failed"
                reasoning.append(f"回答未通过证据核验（{violation[:60]}），返回已核验事实摘要")
                answer = _evidence_summary(query.question, sources)
            else:
                used_model = True
                reasoning.append("LLM 接地生成：结论先行 + 口径构成推理 + [n] 溯源标注")
        except Exception as e:  # noqa: BLE001
            logger.error(f"[retrieval] LLM 生成失败：{e}")
            log["degradation"] = "model_failed"
            reasoning.append("LLM 生成失败，返回已核验事实摘要")
            answer = _evidence_summary(query.question, sources)
        log["stage_ms"]["generate"] = int((time.monotonic() - t_generate) * 1000)
    elif sources and llm is None:
        log["degradation"] = "model_unavailable"
        reasoning.append("未配置可用对话模型，返回已核验事实摘要")
        answer = _evidence_summary(query.question, sources)
    if not answer:
        answer = _evidence_summary(query.question, sources)
    if getattr(query, "previous_entities", None) and "previous_scope_used" not in log:
        log["previous_scope_used"] = False
    log["evidence_ids"] = [
        {"source_document_id": s.source_document_id, "chunk_index": s.chunk_index,
         "predicate": s.predicate, "subject": s.subject, "object": s.object,
         "ref_type": s.ref_type}
        for s in sources[:64]
    ]
    if not log.get("entities_hit"):
        log["entities_hit"] = list(dict.fromkeys(
            x for s in sources[:16] for x in (s.entities or []) if x
        ))[:16]
    log["stage_ms"]["total"] = int((time.time() - t0) * 1000)
    return QAResult(
        answer=answer,
        sources=sources,
        reasoning_path=reasoning,
        retrieval_trace=_retrieval_trace(sources, query.question, generated=used_model),
        confidence=_confidence(sources) if sources else 0.0,
        model=model_name if used_model else None,
        latency_ms=int((time.time() - t0) * 1000),
        retrieval_log=log,
    )


def query_with_reasoning(query: RetrievalQuery, db: Session | None = None,
                         llm: LLMClient | None = None,
                         system_prompt: str | None = None,
                         temperature: float | None = None) -> QAResult:
    """问答统一入口：默认走 agent（ReAct）；显式 qa_mode=grounded 保留确定性对照。"""
    mode = resolve_qa_mode(query)
    if mode == "agent" and query.use_graph:
        from app.services.graph_agent import run_agent
        # Standalone callers can supply a retrieval adapter without a project DB.
        if db is None:
            return _grounded_fallback(query, db, llm, system_prompt=system_prompt,
                                      temperature=temperature)
        # Preserve the same terminal state as SSE, including failed attempts.
        # Retrying via a different retrieval policy loses the request and rule scope.
        return run_agent(query, db, llm, instructions=system_prompt)
    if mode == "grounded":
        from app.services.grounded_qa import answer as _grounded_answer
        return _grounded_answer(query, db, llm, system_prompt=system_prompt,
                                temperature=temperature)
    return _grounded_fallback(query, db, llm, system_prompt=system_prompt,
                              temperature=temperature)


def retrieve_structured(query: RetrievalQuery, db: Session | None = None) -> dict:
    """结构化检索（非问答场景，零 LLM）：向量召回 + 图扩展 + 推理引用 → 结构化 JSON。

    对外 MCP retrieve 工具 / REST /retrieval?mode=retrieve 的执行体：
    输出 {results: [{rank, ref_type, quote, doc_file, source_document_id,
    char_start, char_end, score, knowledge_domain}], total, query{...}}——
    与问答模式的差异：无 answer/reasoning_path，纯来源数据，适合 Agent 二次加工。
    """
    t0 = time.time()
    from app.services.grounded_qa import deterministic_sources

    sources, _grounded_log = deterministic_sources(query, db)
    if sources is None:
        sources = (retrieve(query, db=db, path_only=True) if "直接" in query.question
                   else retrieve(query, db=db))
        if sources and db is not None and query.use_graph:
            try:
                from app.services.grounded_qa import attach_evidence_topology

                attach_evidence_topology(query, db, sources)
            except Exception:  # noqa: BLE001 —— 拓扑兜底失败不影响检索结果
                pass
    results = [{
        "rank": i + 1,
        "ref_type": src.ref_type,
        "quote": src.quote,
        "doc_file": src.doc_file,
        "source_document_id": src.source_document_id,
        "char_start": src.char_start,
        "char_end": src.char_end,
        "score": round(float(src.score or 0), 4),
        # 展示层结构（2026-12-02）：MCP/REST 调用方可直接渲染业务分层与三元组标题
        "evidence_kind": src.evidence_kind,
        "subject": src.subject,
        "predicate": src.predicate,
        "object": src.object,
        "object_count": src.object_count,
        "class_label": src.class_label,
        "entities": src.entities,
        "path_chunks": src.path_chunks,
        "path_details": src.path_details,
        "verified_claims": src.verified_claims,
        "topology": src.topology,
        "chunk_index": src.chunk_index,
    } for i, src in enumerate(sources)]
    return {"results": results, "total": len(results),
            "mode": "retrieve",
            "query": {"question": query.question, "top_k": query.top_k,
                      "use_graph": query.use_graph,
                      "use_inferred": query.use_inferred,
                      "knowledge_domain": query.knowledge_domain},
            "latency_ms": int((time.time() - t0) * 1000)}


def query_with_repair(query: RetrievalQuery, db: Session | None = None,
                      llm: LLMClient | None = None) -> QAResult:
    """带自修复的问答（O3-B15①）：常规流水线失败检测 → 换策略重试，最多 2 轮。

    失败判定：检索 0 引用 / LLM 生成异常回退聚合 / 答案为"未检索到"兜底话术。
    修复策略（确定性，不引框架）：R1 核心词重述 + top_k×2 + 关推理引用；
    R2 最宽召回（top_k 上限 + 图扩展 + 推理引用）。修复成功 repair_rounds=轮数。
    """
    t0 = time.time()
    mode = resolve_qa_mode(query)
    result = query_with_reasoning(query, db=db, llm=llm)
    if mode == "agent" and query.use_graph:
        return result
    llm_failed = any("LLM 生成失败" in r for r in result.reasoning_path)
    if result.failed or _path_hits(result.sources) or not _is_failed(result, llm_failed):
        return result
    if mode == "grounded" and int((result.retrieval_log or {}).get("generations") or 0) > 0:
        # grounded 模式：解释题最多一次文本生成（含改写/判分/重试），不二次生成
        return result

    strategies = [
        # R1：核心词重述 + 扩大召回 + 只看事实
        RetrievalQuery(project_id=query.project_id,
                       question=_core_question(query.question),
                       top_k=min(30, max(query.top_k * 2, 20)),
                       use_graph=query.use_graph, use_inferred=False, include_candidates=query.include_candidates,
                       max_expansion_hops=query.max_expansion_hops,
                       knowledge_domain=query.knowledge_domain, qa_mode=mode,
                       previous_entities=query.previous_entities),
        # R2：最宽召回（原始问题 + 推理引用）
        RetrievalQuery(project_id=query.project_id,
                       question=query.question, top_k=30,
                       use_graph=query.use_graph, use_inferred=query.use_inferred, include_candidates=query.include_candidates,
                       max_expansion_hops=query.max_expansion_hops,
                       knowledge_domain=query.knowledge_domain, qa_mode=mode,
                       previous_entities=query.previous_entities),
    ]
    total_generations = int((result.retrieval_log or {}).get("generations") or 0)
    for round_no, q2 in enumerate(strategies, start=1):
        if mode == "grounded" and total_generations > 0:
            break
        result = query_with_reasoning(q2, db=db, llm=llm)
        total_generations += int((result.retrieval_log or {}).get("generations") or 0)
        llm_failed = any("LLM 生成失败" in r for r in result.reasoning_path)
        result.repair_rounds = round_no
        result.latency_ms = int((time.time() - t0) * 1000)
        result.reasoning_path = [f"自修复第 {round_no} 轮：{_strategy_label(q2, query)}"] + result.reasoning_path
        if not _is_failed(result, llm_failed):
            return result
    result.failed = True
    result.latency_ms = int((time.time() - t0) * 1000)
    return result


def _is_failed(result: QAResult, llm_failed: bool) -> bool:
    if llm_failed:
        return True
    if not result.sources:
        return True
    return result.answer.strip().startswith(
        ("未检索到足够的相关信息", "根据检索到的信息", "（对话模型暂时不可用"))


def _core_question(question: str) -> str:
    """核心词重述：去掉疑问框架词，只留实体/关系词（提升向量与关键词命中率）。"""
    import re
    q = re.sub(r"(请问|一下|什么|哪些|哪个|如何|怎么|怎样|是否|多少|有没有|介绍一下|说明|谢谢|吗|呢|吧|的)", " ", question)
    q = re.sub(r"\s+", " ", q).strip()
    return q or question


def _is_rate_limit(e: Exception) -> bool:
    """供应商限流（429/TPM/RPM/TooManyRequests）。"""
    return "429" in str(e) or "RateLimit" in str(e) or "TooManyRequests" in str(e)


def _friendly_llm_error(e: Exception) -> str:
    """供应商报错 → 可操作的人话（429"流式生成未完成"这类黑话用户没法行动）。"""
    msg = str(e)
    if _is_rate_limit(e):
        return ("模型限流（429）：请求过于频繁或账号配额暂时超限。"
                "请稍等一两分钟再问，或在右上「对话模型」里换一个模型。")
    if "401" in msg or "Unauthorized" in msg or "Authentication" in msg:
        return "模型鉴权失败（401）：请到「系统配置→模型配置」检查该模型的 API Key。"
    if "timeout" in msg.lower() or "timed out" in msg.lower():
        return "模型响应超时：请稍后重试，或更换更快的对话模型。"
    if "connection" in msg.lower():
        return "无法连接对话模型，请检查模型服务或切换对话模型。"
    return f"模型调用失败：{msg[:200]}"


def _strategy_label(repaired: RetrievalQuery, original: RetrievalQuery) -> str:
    if repaired.question != original.question:
        return "核心词重述 + 扩大召回 + 关推理引用"
    return "最宽召回（top_k=30 + 图扩展 + 推理引用）"


def iter_answer(query: RetrievalQuery, db: Session | None = None,
                llm: LLMClient | None = None) -> Iterator[tuple[str, Any]]:
    """流式问答（SSE 后端，07 §4）：yield ("token", str) 增量 ... ("done", QAResult)。

    先推送进度/引用，结论经证据核验后再发（避免先显示错误答案）；
    grounded 模式下确定性题零生成，解释题最多一次生成。
    """
    t0 = time.time()
    mode = resolve_qa_mode(query)
    if mode == "agent" and query.use_graph:
        from app.services.graph_agent import iter_agent
        yield from iter_agent(query, db, llm)
        return
    from app.services.grounded_qa import iter_answer as _iter_grounded
    yield from _iter_grounded(query, db, llm)


__all__ = ["RetrievedSource", "QAResult", "RetrievalQuery", "retrieve", "retrieve_structured", "query_with_reasoning",
           "query_with_repair", "iter_answer", "_milvus_expr"]
