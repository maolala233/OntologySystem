# tests/unit/test_semantic_normalize.py - 抽取后语义归一化聚类（semantica 思路）回归
from app.adapters.extraction import _same_concept, _same_predicate, _semantic_normalize


def _cls(label, count=1, props=None, definition=""):
    return {"label": label, "definition": definition,
            "properties": props or [], "aliases": [], "_count": count}


def test_same_concept_cases():
    assert _same_concept("日志中心系统", "日志中心") is True       # 泛化尾词包含
    assert _same_concept("交易接口服务管理", "交易接口服务") is False  # 管理不在泛化尾词表
    assert _same_concept("零售管理域", "零售渠道域") is False       # 消解事故教训：共享前后缀不许并
    assert _same_concept("服务", "管理系统") is False              # 短名不参与
    assert _same_concept("价差服务平台", "价差服务平台系统") is True


def test_same_predicate_strict():
    assert _same_predicate("接入", "接入到") is False  # 0.667 < 0.90
    assert _same_predicate("数据同步", "数据同步至") is False
    assert _same_predicate("进行对接", "进行连接") is False


def test_normalize_merges_alias_and_remaps_predicates():
    m = {"a": _cls("日志中心系统", count=3, props=[{"name": "名称"}], definition="权威定义"),
         "b": _cls("日志中心", count=1, props=[{"name": "ID"}])}
    ops = {"x": {"label": "存入", "domain": "日志中心系统", "range": "日志中心"}}
    n = _semantic_normalize(m, ops)
    assert n == 1
    assert list(m.keys()) == ["a"]
    canon = m["a"]
    assert canon["aliases"] == ["日志中心"]
    assert canon["definition"] == "权威定义"
    assert {p["name"] for p in canon["properties"]} == {"名称", "ID"}  # 属性并入
    # A relation between different instances of the same class remains legal.
    assert list(ops.values()) == [{"label": "存入", "domain": "日志中心系统", "range": "日志中心系统"}]


def test_normalize_canonical_is_most_frequent():
    m = {"a": _cls("价差服务平台", count=1), "b": _cls("价差服务平台系统", count=5)}
    n = _semantic_normalize(m, {})
    assert n == 1
    canon = m["b"]
    assert canon["label"] == "价差服务平台系统"           # 出现多者胜
    assert canon["aliases"] == ["价差服务平台"]


def test_normalize_deterministic():
    """同输入两次运行结果一致（归一化本身必须确定，否则违背初衷）。"""
    m1 = {"a": _cls("交易接口服务系统", count=2), "b": _cls("交易接口服务", count=2)}
    m2 = {"a": _cls("交易接口服务系统", count=2), "b": _cls("交易接口服务", count=2)}
    _semantic_normalize(m1, {})
    _semantic_normalize(m2, {})
    assert m1 == m2
