"""Role resolution from verified attributes and declared ontology roles.

问题（指南 §2.2/§3.1）：目标角色（数据库/中间件/…）不能只靠名称匹配——
「宁波分行挖掘环境数据服务」名字不含"数据库"，但其虚拟机 ip_label 带 DBS，
它就是数据库角色；反之「新服务流程平台」承载别的系统的数据库，它不是。

通用模型：
- 规则表 ROLE_ALIASES 定义"术语 → 角色"；
- 声明的角色：节点 kind/category/label 直接带角色词；
- 证据角色：基础设施节点（虚拟机/物理机/宿主机/容器）属性中出现引擎标记
  （DBS/MYSQL/KAFKA/REDIS…），按 **所有者（ip_label 前缀或 system_code）**
  向上传播到所属业务根；
- 已知角色但无候选 → 返回空集（计划缺口），由调用方显式报告，不静默放宽；
- 未知术语 → 返回 None，回落到既有的 kind/tag/名称解析。

新增角色只需加一条规则（别名 + 引擎正则 + 允许的证据节点类型），不改查询代码。
"""
from __future__ import annotations

import re
from functools import lru_cache

ROLE_ALIASES: dict[str, tuple[str, ...]] = {
    # 只保留中文角色词：短英文（db/mq）会以子串命中 zhdb… 这类实例名。
    # 英文引擎标记由 ENGINE_PATTERNS 在 ip_label/role 属性上匹配。
    "数据库": ("数据库", "数据库系统"),
    "中间件": ("中间件", "消息队列", "缓存"),
}

# 引擎标记只在这些基础设施节点上作为证据（容器 Pod 默认不作为本系统证据：
# 它常承载其他系统的数据库）。
EVIDENCE_KINDS: dict[str, tuple[str, ...]] = {
    "数据库": ("虚拟机", "物理机", "宿主机"),
    "中间件": ("虚拟机", "物理机", "宿主机", "容器Pod"),
}

ENGINE_PATTERNS: dict[str, re.Pattern] = {
    "数据库": re.compile(
        r"(?:^|:)(?:DBS|DB2|MYSQL|ORACLE|SQLSERVER|MONGODB?|POSTGRES|TIDB|"
        r"OCEANBASE|GAUSSDB)(?::|$)", re.I),
    "中间件": re.compile(
        r"(?:^|:)(?:MQ|KAFKA|RABBITMQ|ROCKETMQ|REDIS|TOMCAT|WEBLOGIC|NGINX)(?::|$)",
        re.I),
}

PROPAGATE_HOPS = 2
_ATTR_KEYS = ("ip_label", "role", "roles", "engine", "type", "category")


def _norm(value) -> str:
    return "".join(str(value or "").lower().split())


def _owner(node) -> str:
    """节点所属系统：优先 ip_label 前缀，其次 system_code。"""
    p = node.props or {}
    label = str(p.get("ip_label") or "")
    if ":" in label:
        return label.split(":", 1)[0].strip()
    return str(p.get("system_code") or "").strip()


def _owner_match(parent_code: str, owner: str) -> bool:
    """系统码与所有者前缀匹配（支持缩写：ITCM ↔ ITCMSWDB）。"""
    c = str(parent_code or "").lower()
    o = str(owner or "").lower()
    if not c or not o:
        return True
    return c == o or c.startswith(o) or o.startswith(c)


class RoleResolver:
    """Snapshot-scoped role term resolver（在 PathIndex.freeze 时创建并缓存）。"""

    def __init__(self, graph):
        self.graph = graph

    @lru_cache(maxsize=32)
    def resolve(self, term: str):
        """返回角色成员 frozenset；未知术语返回 None（交由通用解析）。"""
        term_n = _norm(term)
        role = None
        for name, aliases in ROLE_ALIASES.items():
            if term_n == _norm(name) or term_n in {_norm(a) for a in aliases}:
                role = name
                break
        if role is None:
            return None
        normalized_aliases = {_norm(a) for a in ROLE_ALIASES[role]}
        ids: set[int] = set()

        # 1) 声明式：节点 kind/category/label 本身就带角色词（业务对象本体）
        for i, n in self.graph.nodes.items():
            p = n.props or {}
            kind_text = f"{n.kind} {p.get('category') or ''}"
            if any(a in _norm(n.label) or a in _norm(kind_text)
                   for a in normalized_aliases):
                ids.add(i)

        # 2) 证据式：基础设施节点的引擎标记，按所有者向上传播到业务根
        pattern = ENGINE_PATTERNS.get(role)
        evidence_kinds = EVIDENCE_KINDS.get(role, ())
        if pattern is not None:
            for i, n in self.graph.nodes.items():
                p = n.props or {}
                kind_text = f"{n.kind} {p.get('category') or ''} {p.get('type') or ''}"
                if not any(k in kind_text for k in evidence_kinds):
                    continue
                attrs = " ".join(str(p.get(k) or "") for k in _ATTR_KEYS)
                if not pattern.search(attrs):
                    continue
                owner = _owner(n)
                cur = i
                for _ in range(PROPAGATE_HOPS):
                    ups = self.graph.up.get(cur, ())
                    if len(ups) != 1:
                        break
                    parent = ups[0].src
                    pcode = _owner(self.graph.nodes[parent])
                    if owner and pcode and not _owner_match(pcode, owner):
                        break
                    cur = parent
                if cur not in self.graph.up:  # 只把根级业务对象作为角色目标
                    ids.add(cur)
        return frozenset(ids)
