#!/usr/bin/env python3
"""Generate deterministic cross-domain fixtures for reasoning v2 acceptance (seed 452).

Writes raw source files under tests/fixtures/reasoning_v2/ plus independent golden JSON.
Golden values are specified from the plan, never produced by the engine under test.
"""
from __future__ import annotations

import csv
import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "fixtures" / "reasoning_v2"
SEED = 452


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def generate_a() -> None:
    from openpyxl import Workbook

    random.seed(SEED)
    nodes = [
        {"id": "S1", "name": "S1", "category": "系统"},
        {"id": "S2", "name": "S2", "category": "系统"},
        {"id": "V1", "name": "V1", "category": "运行单元"},
        {"id": "V2", "name": "V2", "category": "运行单元"},
        {"id": "H", "name": "H", "category": "主机"},
        {"id": "G", "name": "G", "category": "组"},
    ]
    edges = [
        {"from": "S1", "to": "V1"}, {"from": "S2", "to": "V2"},
        {"from": "V1", "to": "H"}, {"from": "V2", "to": "H"},
        {"from": "H", "to": "G"},
    ]
    wb = Workbook()
    ws = wb.active
    ws.title = "纯连接图"
    ws.append(["system_code", "graph_json", "update_time", "system_name"])
    ws.append(["A01", json.dumps({"nodes": nodes, "edges": edges}, ensure_ascii=False),
               "2026-12-28 00:00:00", "纯连接图样本"])
    wb.save(OUT / "A_纯连接图.xlsx")


def generate_b() -> None:
    (OUT / "B_doc1.txt").write_text(
        "客户甲签署合同 C01。客户乙签署合同 C02。", encoding="utf-8")
    (OUT / "B_doc2.txt").write_text(
        "合同 C01 涉及产品 P1。合同 C02 涉及产品 P2。", encoding="utf-8")
    (OUT / "B_doc3.txt").write_text(
        "若客户签署合同且该合同涉及产品，则该客户合同关联产品为该产品。", encoding="utf-8")
    (OUT / "B_doc2_variant.txt").write_text(
        "合同 C01（登记范围：分支机构B）涉及产品 P1。合同 C02 涉及产品 P2。", encoding="utf-8")


def generate_c() -> None:
    (OUT / "C_types.txt").write_text(
        "专用设备是设备的子类，设备是资产的子类。X 属于专用设备。\n"
        "每名学生在系统中登记了自己选择的一门课程，源文档未规定源文唯一性。", encoding="utf-8")
    with (OUT / "C_students.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["student", "course"])
        for i in range(1, 101):
            w.writerow([f"学生{i}", f"课程{i}"])
    with (OUT / "C_students_variant1.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["student", "course"])
        for i in range(1, 101):
            w.writerow([f"学生{i}", f"课程{i}"])
        w.writerow(["学生101", "课程1"])
    with (OUT / "C_students_variant2.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["student", "course"])
        for i in range(1, 101):
            w.writerow([f"学生{i}", f"课程{i}"])
        w.writerow(["学生1", "课程2"])


def generate_d() -> None:
    (OUT / "D_rule.txt").write_text(
        "申请金额不低于 10000 元且已通过复核的申请进入二级审批。", encoding="utf-8")
    (OUT / "D_exception.txt").write_text(
        "申请金额不低于 10000 元且已通过复核的申请进入二级审批，紧急申请除外。", encoding="utf-8")
    with (OUT / "D_applications.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["application", "金额", "复核状态"])
        w.writerow(["申请A", 9999, "是"])
        w.writerow(["申请B", 10000, "是"])
        w.writerow(["申请C", 10001, "否"])
        w.writerow(["申请D", "", "是"])


def golden() -> dict:
    return {
        "seed": SEED,
        "A": {
            "nodes": ["S1", "S2", "V1", "V2", "H", "G"],
            "edges": [["S1", "V1"], ["S2", "V2"], ["V1", "H"], ["V2", "H"], ["H", "G"]],
            "indirect_ordered_pairs": [
                ["S1", "H"], ["S1", "G"], ["S2", "H"],
                ["S2", "G"], ["V1", "G"], ["V2", "G"],
            ],
            "shared_targets": {"H": ["V1", "V2"]},
            "upstream_counts": {"H": 4, "G": 5},
            "structural_pattern": {
                "path": [["系统", "连接", "运行单元"], ["运行单元", "连接", "主机"]],
                "distinct_middles": 2, "distinct_subjects": 2, "distinct_targets": 1,
            },
            "must_not_derive": ["S1 调用 S2", "H 故障必致 S1 中断"],
            "after_remove_v1_h_no_path": [["S1", "H"], ["S1", "G"]],
        },
        "B": {
            "derived": [["客户甲", "合同关联产品", "P1"], ["客户乙", "合同关联产品", "P2"]],
            "rule_quote": "若客户签署合同且该合同涉及产品，则该客户合同关联产品为该产品。",
            "premises_per_derivation": 2,
            "remove_rule_source_derived": 0,
            "variant_scoped": {"derived": 0},
        },
        "C": {
            "types": {"X": ["设备", "资产"]},
            "base_statistics": {"选课": {"functional_multi_subjects": 0,
                                         "inverse_functional_multi_objects": 0,
                                         "denominator": 100}},
            "variant1_counterexample": {"course": "课程1", "students": ["学生1", "学生101"]},
            "variant2_cardinality_max1_violations": 1,
            "violation_subject": "学生1",
            "invalid_rules_executed": 0,
        },
        "D": {
            "matched": ["申请B"],
            "boundary_rows": {"申请A": "金额低于 10000", "申请C": "复核状态为否",
                              "申请D": "金额为空，不等于 0"},
            "exception_variant": {"executed_derived": 0, "must_remain_candidate": True},
            "missing_condition_suggestion": {"executed": 0, "rejected_or_candidate": True},
        },
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    generate_a()
    generate_b()
    generate_c()
    generate_d()
    write_json(OUT / "expected.json", golden())
    print(f"fixtures written to {OUT}")


if __name__ == "__main__":
    main()
