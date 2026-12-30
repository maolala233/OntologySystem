"""Deterministic fixtures for reasoning v2 (seed 452). No engine is used to make gold labels."""
from __future__ import annotations

from app.services.reasoning_v2.engine import GraphSnapshot, Limits, Node, Fact, run_engine
from app.services.reasoning_v2.rules import (
    RuleV2, SchemaContext, build_schema_context, prepare_rules, validate_rule,
)


def make_graph(nodes, edges, *, snapshot="fixture-v1"):
    """nodes: [(id,label,kind,props)], edges: [(src,pred,dst)] or (src,pred,dst,doc,chunk,quote)."""
    ns = {}
    for item in nodes:
        if isinstance(item, Node):
            ns[item.id] = item
        else:
            nid, label, kind, *rest = item
            ns[nid] = Node(id=nid, label=label, kind=kind, props=(rest[0] if rest else {}) or {})
    fs = []
    for i, item in enumerate(edges, 1):
        src, pred, dst, *rest = item
        doc = rest[0] if len(rest) > 0 else None
        chunk = rest[1] if len(rest) > 1 else None
        quote = rest[2] if len(rest) > 2 else ""
        fs.append(Fact(id=i, src=src, predicate=pred, dst=dst,
                       doc=doc, chunk=chunk, quote=quote, status="approved"))
    return GraphSnapshot(nodes=ns, facts=fs, snapshot=snapshot)


def make_schema(classes, predicates):
    """classes: {label: [parents]}; predicates: {label: (domain, range)}."""
    return {
        "classes": [{"label": c, "parent_classes": list(p or [])} for c, p in classes.items()],
        "object_properties": [
            {"label": p, "domain": d, "range": r} for p, (d, r) in predicates.items()
        ],
    }


def implication(rid, x_cls, y_cls, body, head, *, variables=None, evidence=None,
                conditions=None, state="active", origin="document"):
    return RuleV2(
        id=rid, kind="implication", origin=origin, state=state,
        variables=variables or {"x": x_cls, "y": y_cls},
        body=body, head=head, evidence=evidence or [], conditions=conditions or [],
        scope={"project_id": 1, "snapshot": "fixture-v1"},
    )


def rule(rid, kind, **meta):
    return RuleV2(id=rid, kind=kind, origin="axiom", state="active", meta=meta,
                  scope={"project_id": 1, "snapshot": "fixture-v1"})


def fixture_a():
    """A 纯连接图: S1->V1->H->G and S2->V2->H."""
    nodes = [
        (1, "S1", "系统", {}), (2, "S2", "系统", {}),
        (3, "V1", "运行单元", {}), (4, "V2", "运行单元", {}),
        (5, "H", "主机", {}), (6, "G", "组", {}),
    ]
    edges = [
        (1, "连接", 3), (2, "连接", 4), (3, "连接", 5),
        (4, "连接", 5), (5, "连接", 6),
    ]
    return make_graph(nodes, edges)


def fixture_b():
    """B 合同多文档: 甲签署C01, 乙签署C02; C01涉及P1, C02涉及P2; rule text is granular."""
    nodes = [
        (1, "客户甲", "客户", {}), (2, "客户乙", "客户", {}),
        (3, "C01", "合同", {}), (4, "C02", "合同", {}),
        (5, "P1", "产品", {}), (6, "P2", "产品", {}),
    ]
    edges = [
        (1, "签署", 3, 1, 0, "客户甲签署合同 C01。"),
        (2, "签署", 4, 1, 0, "客户乙签署合同 C02。"),
        (3, "涉及", 5, 2, 0, "合同 C01 涉及产品 P1。"),
        (4, "涉及", 6, 2, 0, "合同 C02 涉及产品 P2。"),
    ]
    schema = make_schema(
        {"客户": [], "合同": [], "产品": []},
        {"签署": ("客户", "合同"), "涉及": ("合同", "产品"),
         "合同关联产品": ("客户", "产品")},
    )
    quote = "若客户签署合同且该合同涉及产品，则该客户合同关联产品为该产品。"
    r = implication(
        "r-contract-01", "客户", "合同",
        [{"s": "x", "p": "签署", "o": "y"}, {"s": "y", "p": "涉及", "o": "z"}],
        {"s": "x", "p": "合同关联产品", "o": "z"},
        variables={"x": "客户", "y": "合同", "z": "产品"},
        evidence=[{"document_id": 3, "chunk": 0,
                   "locator": {"start": 0, "end": len(quote)}, "quote": quote}],
    )
    return make_graph(nodes, edges), schema, r


def fixture_c():
    """C 类型与约束: 专用设备 ⊑ 设备 ⊑ 资产; 100 students each choose one distinct course."""
    nodes = [(1, "X", "专用设备", {})]
    edges = []
    for i in range(1, 101):
        nodes.append((100 + i, f"学生{i}", "学生", {}))
        nodes.append((300 + i, f"课程{i}", "课程", {}))
        edges.append((100 + i, "选课", 300 + i))
    schema = make_schema(
        {"专用设备": ["设备"], "设备": ["资产"], "资产": [], "学生": [], "课程": []},
        {"选课": ("学生", "课程")},
    )
    return make_graph(nodes, edges), schema


def fixture_d():
    """D 制度与条件: amount>=10000 and reviewed=是."""
    nodes = [
        (1, "申请A", "申请", {"金额": 9999, "复核状态": "是"}),
        (2, "申请B", "申请", {"金额": 10000, "复核状态": "是"}),
        (3, "申请C", "申请", {"金额": 10001, "复核状态": "否"}),
        (4, "申请D", "申请", {"金额": None, "复核状态": "是"}),
    ]
    schema = make_schema({"申请": []}, {"进入二级审批": ("申请", None)})
    r = implication(
        "r-approval-01", "申请", "申请",
        [{"var": "x", "attr": "金额", "op": ">=", "value": 10000},
         {"var": "x", "attr": "复核状态", "op": "==", "value": "是"}],
        {"s": "x", "p": "进入二级审批"},
        variables={"x": "申请"},
        evidence=[{"document_id": 1, "chunk": 0, "quote": "申请金额不低于 10000 元且已通过复核的申请进入二级审批。"}],
    )
    return make_graph(nodes, []), schema, r


def run(graph, rules, schema):
    return run_engine(graph, rules, schema=schema, limits=Limits())
