from app.services.record_inventory import check_rows, plan
from app.services.cq_service import _row_evidence


def test_inventory_does_not_pass_missing_duplicate_or_wrong_field():
    expected = [["合同A", "10"], ["合同B", "20"], ["合同B", "30"]]
    assert check_rows(expected, expected[::-1])["complete"]
    for actual in (
        expected[:2],
        expected + [expected[0]],
        expected[:2] + [expected[1]],
        [expected[0], ["合同B", "40"], expected[2]],
    ):
        assert not check_rows(expected, actual)["complete"]
    assert not check_rows(expected, expected, issues=1)["complete"]
    blank = [["合同C", ""]]
    assert check_rows(blank, blank)["empty"] == 1
    assert not check_rows(blank, blank)["complete"]


def test_inventory_distinguishes_record_membership_and_edges():
    labels = ["合同", "产品", "绿色产品", "客户"]
    assert plan("哪些合同的清单中同时出现绿色产品与客户？", labels) == ("合同", ["绿色产品", "客户"])
    assert plan("哪些合同的清单中同时出现绿色产品或客户？", labels) is None
    assert plan("甲公司包含哪些产品？", labels) == (None, ["产品"])
    assert plan("哪些合同的清单中同时出现产品与客户之间的路径？", labels) is None


def test_cq_complete_rows_do_not_stop_at_twenty():
    rows = [{"产品编号": str(i)} for i in range(125)]
    data = _row_evidence("有哪些产品？", rows, 125)
    assert not data["list_incomplete"] and data["rows_shown"] == 125
    assert _row_evidence("有哪些产品？", rows[:20], 125)["list_incomplete"]
    assert _row_evidence("列出全部产品", rows + [{"大字段": "X" * 41000}], 126)["rows_shown"] == 125
    assert not _row_evidence("举例说说有哪些产品", rows, 125)["list_incomplete"]


def test_scoped_inventory_suffix_and_all_nodes():
    classes = ["产品", "绿色产品", "合同"]
    assert plan("项目甲的绿色产品节点有哪些？", classes) == (None, ["绿色产品"])
    assert plan("项目甲包含哪些节点？", classes) == (None, [""])
    assert plan("项目甲的未生效合同有哪些？", classes) is None
    assert plan("项目甲不包含哪些节点？", classes) is None


def test_level_semantics_require_unique_named_subject_and_consistent_depth():
    from app.services.record_inventory import projection, level_rows

    assert projection("当对象的层次为2时，它表示什么？") == ("level", "2", "")
    assert projection("层级为0的节点代表什么？") == ("level", "0", "")
    assert projection("等级为0的合同能否审批？") is None
    nodes = {"1": ("协议", "甲", {"depth": 2}, None)}
    ctx = {"contract_name": "甲"}
    assert level_rows(nodes, ctx, "2") == ([["甲", "协议", "2"]], {"contract_name"}, 0)
    assert not level_rows(nodes, {"contract_name": "乙"}, "2")[1]
    nodes["2"] = ("条款", "乙", {"depth": 2}, None)
    assert not level_rows(nodes, ctx, "2")[1]
    nodes["2"][2]["level"] = 0
    assert level_rows(nodes, ctx, "2")[1:] == (set(), 1)
    nodes["2"][2].clear()
    assert level_rows(nodes, ctx, "2")[1:] == (set(), 1)


def test_record_paths_preserve_branches_without_duplicate_edges():
    from app.services.record_analysis import analyze, analysis_plan

    labels = ["合同", "客户", "产品"]
    nodes = {
        uid: (cls, uid, {"level": i}, {})
        for i, (uid, cls) in enumerate([("A", "合同"), ("B", "客户"), ("C", "客户"), ("D", "产品"), ("E", "产品")])
    }
    links = [(a, "关联", b, {}, {}) for a, b in ["AB", "AC", "BD", "BD", "CD", "DC"]]
    spec = analysis_plan("项目甲的合同 A 关联到哪些客户和产品？")
    _, rows = analyze(spec, nodes, links, {}, labels)
    assert len(rows) == 5
    assert {r[1] for r in rows if r[3] == "D"} == {"B", "C"}
    assert not any("E" in r for r in rows)
    assert analysis_plan("项目甲的合同 A 是否关联客户？") is None


def test_level_projection_excludes_disconnected_records_and_dead_ends():
    from app.services.record_analysis import analyze, analysis_plan

    labels = ["订单", "发票", "资金", "备注"]
    nodes = {k: (cls, k, {"level": i}, None) for i, (k, cls) in enumerate(zip("ABCD", labels))}
    edges = [(a, "关联", b, {}, None) for a, b in ["AB", "BC", "AD"]]
    spec = analysis_plan("依据节点 level 数值，从订单到资金的层级顺序是什么？")
    _, rows = analyze(spec, nodes, edges, {}, labels)
    assert rows == [["0", "订单", "1", "发票", "1"], ["1", "发票", "2", "资金", "1"]]
    assert not analyze(spec, nodes, edges[1:], {}, labels)[1]
