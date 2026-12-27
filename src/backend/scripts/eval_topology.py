"""Domain-independent M0 runner. Never use text overlap as a correctness verdict."""
import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line.strip()]


def case_digest(case):
    encoded = json.dumps(case, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def offline(case):
    from app.adapters.graph_paths import Edge, PathIndex, Vertex
    data = case["graph"]
    ids = {n["id"]: i for i, n in enumerate(data["nodes"], 1)}
    vertices = [Vertex(ids[n["id"]], n["label"], n["type"], n.get("properties", {}), 1, i)
                for i, n in enumerate(data["nodes"])]
    edges = [Edge(ids[a], p, ids[b], i, 1) for i, (a, p, b) in enumerate(data["edges"])]
    graph = PathIndex(vertices, edges, {1: "fixture"})
    graph.freeze()
    return {"sources": [s.model_dump() for s in graph.sources(case["question"], case.get("hops", 8), use_inferred=False)]}


def live(case, project_id):
    import requests
    response = requests.post(f"http://127.0.0.1:3001/api/projects/{project_id}/qa",
                             headers={"Authorization": "Bearer " + os.environ["JWT"]},
                             json={"question": case["question"], "stream": False, "qa_mode": "agent",
                                   "include_candidates": False}, timeout=(5, 55), allow_redirects=False)
    response.raise_for_status()
    return response.json()


def summarize(rows, reviews):
    keys = {(r["case_id"], r["round"]) for r in rows}
    indexed = {(r["case_id"], r["round"]): r for r in reviews}
    if not keys or len(keys) != len(rows) or len(indexed) != len(reviews) or not indexed.keys() <= keys:
        raise ValueError("Empty run, duplicate or unmatched review")
    runs = {(r["case_id"], r["round"]): r for r in rows}
    for review in reviews:
        run = runs[review["case_id"], review["round"]]
        if not run.get("source_hash") or review.get("source_hash") != run["source_hash"]:
            raise ValueError("Review does not match source version")
        if review["correct"] != (review["cause"] == "ok") or (review["correct"] and run["failed"]):
            raise ValueError("Inconsistent review verdict")
        if run.get("diagnostics") and (
            review.get("request_id") != run["diagnostics"].get("request_id")
        ):
            raise ValueError("Review does not match request")
        if (type(review["correct"]) is not bool or type(review["covered"]) is not bool
                or review["cause"] not in {"source", "chunk", "graph", "retrieval", "answer", "ui", "ok"}):
            raise ValueError("Invalid verdict")
    times = sorted(r["ms"] for r in rows)
    rounds = Counter(r["case_id"] for r in rows)
    passed = Counter(r["case_id"] for r in reviews if r["correct"])
    stable = sum(passed[k] == n for k, n in rounds.items()) if len(reviews) == len(rows) else None
    return dict(n=len(rows), cases=len(rounds), all_rounds_passed=stable, failed=sum(r["failed"] for r in rows), p95_ms=times[math.ceil(.95*len(times))-1],
                unreviewed=len(rows)-len(reviews), causes=dict(Counter(r["cause"] for r in reviews)),
                **{key: sum(r[key] for r in reviews)/len(rows) if len(rows)==len(reviews) else None
                   for key in ["correct", "covered"]})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["offline", "live"], default="offline")
    parser.add_argument("--project-id", type=int)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--reviewed", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=True)
    report = args.output / (args.mode + ".jsonl")
    cases = read(args.fixture)
    if not cases or args.repeat < 1 or len({c["case_id"] for c in cases}) != len(cases):
        parser.error("Require non-empty distinct cases and positive repeats")
    for c in cases:
        if not c.get("source_hash") or not c.get("evidence_locations") or not c.get("question"):
            parser.error("Missing provenance or question")
        if not {"anchor_ids", "target_ids", "required_edges", "forbidden_claims", "rule_ids", "scope"} <= c.keys():
            parser.error("Incomplete case specification")
        if args.mode == "offline" and "graph" not in c:
            parser.error("Offline cases require a reference graph")
    if args.reviewed:
        rows = read(report)
        expected = {(c["case_id"], c["source_hash"], i) for c in cases for i in range(1, args.repeat+1)}
        if {(r["case_id"], r["source_hash"], r["round"]) for r in rows} != expected:
            parser.error("Report does not match fixture versions and repeat count")
        digests = {c["case_id"]: case_digest(c) for c in cases}
        if any(r.get("case_digest") and r["case_digest"] != digests[r["case_id"]] for r in rows):
            parser.error("Case changed since evaluation")
        if args.mode == "live" and (not args.project_id or any(r["project_id"] != args.project_id for r in rows)):
            parser.error("Review needs the matching project ID")
        reviews = read(args.reviewed)
        summary = summarize(rows, reviews)
        for split in ("baseline", "holdout"):
            ids = {c["case_id"] for c in cases if c.get("split") == split}
            if ids:
                summary[split] = summarize([r for r in rows if r["case_id"] in ids],
                                           [r for r in reviews if r["case_id"] in ids])
        print(json.dumps(summary))
        return
    if args.mode == "live" and (not args.project_id or args.project_id < 1 or not os.getenv("JWT")):
        parser.error("Live mode needs a test project and JWT")
    with report.open("x", encoding="utf8") as out:
        for run in range(1, args.repeat + 1):
            for c in cases:
                start = time.monotonic()
                row = dict(case_id=c["case_id"], source_hash=c["source_hash"], case_digest=case_digest(c), round=run, project_id=args.project_id)
                try:
                    r = offline(c) if args.mode == "offline" else live(c, args.project_id)
                    trace = r.get("retrieval_trace") or [{}]
                    row.update(failed=bool(r.get("failed")), model=r.get("model"), history_id=r.get("history_id"),
                               diagnostics=trace[0].get("diagnostics"), evidence_count=len(r["sources"]),
                               evidence=r["sources"], answer=r.get("answer"))
                except Exception as exc:
                    row.update(failed=True, error=type(exc).__name__)
                row["ms"] = round((time.monotonic()-start)*1000)
                out.write(json.dumps(row, ensure_ascii=False, default=str)+"\n")
                out.flush()
    summary = summarize(read(report), [])
    print(json.dumps(summary))
    if summary["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
