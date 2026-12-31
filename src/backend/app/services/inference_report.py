"""Snapshot-scoped inference report backed by the unified reasoning_v2 engine.

No derived edge is written into the graph. Paging/export share one immutable SQLite
result set, scoped by project, snapshot, engine version and rule digest.
"""
from __future__ import annotations

import json
import hashlib
import os
import tempfile
from pathlib import Path
import sqlite3
import threading
import time
from collections import OrderedDict

from app.adapters import connectivity
from app.adapters.graph_paths import project_path_index
from app.infrastructure.database import Project
from app.services.qa_cancel import check_cancel
from app.services.reasoning_v2.engine import (
    Limits, expand_proof, from_path_index, run_engine,
)
from app.services.reasoning_v2.store import load_rules, rule_digest

ENGINE_VERSION = "engine.v9"
LABELS = {
    "rule": "推导出的新关系",
    "type": "类型归属",
    "constraint": "需核查的数据",
    "template": "多跳关联路径",
    "path": "间接关联",
    "shared": "共同关联对象",
    "impact": "可达上游范围",
    "statistics": "关系分布统计",
}
LIMIT = 250_000
PATH_LIMIT = 650_000
WORK = 600_000
STRUCT_WORK = 2_000_000
_CACHE = OrderedDict()
_LOCK = threading.Lock()
_BUILD = [threading.Lock() for _ in range(4)]



def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _node_dict(node):
    return dict(id=node.id, name=node.label, kind=node.kind,
                code=str(node.props.get("id") or ""),
                ip=str(node.props.get("ip") or ""),
                doc=node.props.get("_doc_id"), chunk=node.props.get("_chunk"))


def _edge_dict(fact, filenames):
    return dict(src=fact.src, dst=fact.dst, predicate=fact.predicate,
                fact_id=fact.raw_id, status=fact.status,
                doc=fact.doc, chunk=fact.chunk,
                file=filenames.get(fact.doc, ""), quote=(fact.quote or "")[:180],
                parts=list(fact.parts or [])[:12])


def _chain_tokens(records: list[list[int]]) -> list[list[int]]:
    """Encoded signed fact tokens for Report.page; traversal direction is explicit."""
    out: list[list[int]] = []
    for chain in records:
        tokens: list[int] = []
        prev_end = None
        for fid in chain:
            tokens.append(fid)
            prev_end = fid
        if tokens:
            out.append(tokens)
    return out


def _fact_chains(graph, fact_ids: list[int], fmap=None) -> list[list[tuple[int, bool]]]:
    """Turn unordered premise fact ids into contiguous chains when possible.

    Returns list of chains; each item is (fact_id, forward) where forward=False
    means traversal is opposite to the stored arrow.
    """
    if fmap is None:
        fmap = {f.id: f for f in graph.facts}
    facts = [fmap[i] for i in fact_ids if i in fmap]
    if not facts:
        return []
    remaining = list(facts)
    chains: list[list[tuple[int, bool]]] = []
    while remaining:
        start = remaining.pop(0)
        chain = [(start.id, True)]
        start_node, end_node = start.src, start.dst
        changed = True
        while changed:
            changed = False
            for idx, f in enumerate(list(remaining)):
                if f.src == end_node:
                    chain.append((f.id, True))
                    end_node = f.dst
                elif f.dst == end_node:
                    chain.append((f.id, False))
                    end_node = f.src
                elif f.dst == start_node:
                    chain.insert(0, (f.id, True))
                    start_node = f.src
                elif f.src == start_node:
                    chain.insert(0, (f.id, False))
                    start_node = f.dst
                else:
                    continue
                remaining.remove(f)
                changed = True
                break
        chains.append(chain)
    return chains


class Report:
    """Private SQLite temporary file: bounded page cache, deleted on last close."""
    def __init__(self, snapshot, *, rule_version="", rule_stat="", graph_generation=None):
        self.sql = sqlite3.connect("", check_same_thread=False)
        self.lock = threading.Lock()
        self.sql.executescript("""
        PRAGMA cache_size=-4096;
        PRAGMA temp_store=FILE;
        CREATE TABLE facts(id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE entries(id INTEGER PRIMARY KEY, category TEXT, a INTEGER, b INTEGER,
            subject TEXT, predicate TEXT, object TEXT, reason TEXT, proof TEXT, qty INTEGER,
            extra TEXT);
        """)
        self.created = time.monotonic()
        self.summary = {
            "snapshot": snapshot, "engine_version": ENGINE_VERSION,
            "rule_version": rule_version, "rule_digest": rule_stat,
            "graph_generation": graph_generation,
            "counts": dict.fromkeys(LABELS, 0), "labels": LABELS,
            "complete": False, "limits": [], "facts": 0, "rules": 0,
            "rules_declared": 0, "skipped_rules": 0, "quarantined_rules": 0,
            "templates": 0, "derived": 0, "types": 0, "constraints": 0,
            "constraint_checks": 0, "constraint_violations": 0,
        }
        self.total = 0
        self.streamed_paths = 0
        self.fact_nodes: set[int] = set()
        self._facts_buffer: list[tuple] = []
        self._entries_buffer: list[tuple] = []

    def _flush(self):
        if self._facts_buffer:
            self.sql.executemany("INSERT INTO facts VALUES(?,?)", self._facts_buffer)
            self._facts_buffer.clear()
        if self._entries_buffer:
            self.sql.executemany(
                "INSERT INTO entries VALUES(NULL,?,?,?,?,?,?,?,?,?,?)", self._entries_buffer)
            self._entries_buffer.clear()

    def register_fact(self, fact, graph, filenames):
        if fact.id in self.fact_nodes:
            return
        data = [_node_dict(graph.nodes[fact.src]), _edge_dict(fact, filenames),
                _node_dict(graph.nodes[fact.dst])]
        self.fact_nodes.add(fact.id)
        self._facts_buffer.append((fact.id, _dump(data)))
        if len(self._facts_buffer) >= 2000:
            self._flush()

    def add(self, category, a, b, subject, pred, obj, reason, proof, qty=1, extra=None):
        if category != "direct" and self.total - self.streamed_paths >= LIMIT:
            if "结果数量达到保护上限" not in self.summary["limits"]:
                self.summary["limits"].append("结果数量达到保护上限")
            return
        self._entries_buffer.append(
            (category, a, b, subject, pred, obj, reason, _dump(proof), qty,
             _dump(extra or {})))
        if len(self._entries_buffer) >= 2000:
            self._flush()
        if category in self.summary["counts"]:
            self.total += 1
            self.summary["counts"][category] += 1

    def finish(self):
        self._flush()
        self.sql.executescript("""
        CREATE INDEX by_category ON entries(category,qty DESC,id);
        CREATE INDEX by_source ON entries(a,category);
        CREATE INDEX by_target ON entries(b,category);
        CREATE INDEX by_category_id ON entries(category,id);
        """)
        self.fact_nodes.clear()
        self.summary.update(total=self.total, complete=not self.summary["limits"],
                            elapsed_ms=round((time.monotonic() - self.created) * 1000))

    def page(self, category="", term="", offset=0, limit=10, *, paths=True, target=None,
             recount=True, after_id=None, direct_only=False, focus=None, rule_key=""):
        terms, params = [], []
        if target is not None:
            if direct_only:
                terms.append("b=? AND category='direct'")
            else:
                terms.append("b=? AND category IN ('path','direct')")
            params.append(target)
        else:
            terms.append("category!='direct'")
        if category:
            terms.append("category=?")
            params.append(category)
        if focus is not None:
            terms.append("(a=? OR b=?)")
            params.extend([focus, focus])
        if rule_key:
            terms.append("json_extract(extra, '$.rule_id')=?")
            params.append(rule_key)
        if term:
            terms.append(
                "instr(lower(subject||' '||predicate||' '||object||' '||reason),lower(?))>0")
            params.append(term)
        if after_id is not None:
            terms.append("id>?")
            params.append(after_id)
        where = " WHERE " + " AND ".join(terms)
        order = "qty DESC,id" if after_id is None and category in ("shared", "impact") else "id"
        with self.lock:
            count = (self.sql.execute("SELECT count(*) FROM entries" + where, params).fetchone()[0]
                     if recount else None)
            rows = self.sql.execute(
                "SELECT * FROM entries" + where + " ORDER BY " + order + " LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
            decoded = {r[0]: json.loads(r[8]) for r in rows} if paths else {}
            keys = list({abs(k) for tokens in decoded.values() for token in tokens for k in token})
            facts = {}
            for i in range(0, len(keys), 500):
                batch = keys[i:i + 500]
                sql = "SELECT id,data FROM facts WHERE id IN (" + ",".join("?" for _ in batch) + ")"
                facts.update((k, json.loads(raw)) for k, raw in self.sql.execute(sql, batch))
        items = []
        for row in rows:
            idx, cat, a, b, subject, pred, obj, reason, encoded, qty, extra_json = row
            item = dict(id=idx, category=cat, subject=subject, predicate=pred, object=obj,
                        subject_id=a, object_id=b, reason=reason, count=qty)
            extra = json.loads(extra_json) if extra_json else {}
            if extra:
                item.update({k: v for k, v in extra.items() if k not in item})
            if paths:
                tokens_list = decoded[idx]
                records = []
                for tokens in tokens_list:
                    chain, edges = [], []
                    for key in tokens:
                        x, e, y = facts[abs(key)]
                        if key < 0:
                            x, y = y, x
                            e = dict(e, reverse=True)
                        if not chain:
                            chain.append(x)
                        chain.append(y)
                        edges.append(e)
                    records.append(dict(nodes=chain, edges=edges, basis=reason))
                topology = connectivity.evidence_topology(records) if records else None
                item["topology"] = topology
                item["premises"] = [e for record in records for e in record["edges"]]
            items.append(item)
        return dict(summary=self.summary, total=count, offset=offset, items=items)


def _build_report(db, pid, snap, graph, query, stop, rules, digest):
    report = Report(snap)
    schema, audit, discovery, fusion = db.query(
        Project.graph_data["schema"],
        Project.graph_data["business_rules_cache"]["result"],
        Project.graph_data["reasoning_v2_discovery"], Project.graph_data["narrative_stats"]["fusion"]
    ).filter(Project.id == pid).one()
    fusion = fusion if isinstance(fusion, dict) else {}
    report.summary["fusion"] = {k:fusion.get(k) for k in ("groups", "reviewed", "pending", "merged", "stop_reason")}
    report.summary["recovered_records"] = fusion.get("recovered_count", len(fusion.get("recovered") or []))
    schema = schema if isinstance(schema, dict) else {}
    discovery = discovery if isinstance(discovery, dict) else {}
    from app.infrastructure.database import UploadedDocument, DocumentChunk
    rows = (db.query(DocumentChunk.meta["parse_quality"])
            .join(UploadedDocument, UploadedDocument.id == DocumentChunk.document_id)
            .filter(UploadedDocument.project_id == pid, UploadedDocument.deleted_at.is_(None),
                    DocumentChunk.chunk_index == 0))
    report.summary["incomplete_records"] = sum(
        int(q.get("incomplete_records") or 0) for (q,) in rows if isinstance(q, dict))
    structure = (discovery.get("semantic_review") or {}).get("structure") or {}
    report.summary["structure"] = {k:structure.get(k) for k in (
        "eligible", "evaluated", "approved", "enabled", "unavailable", "failed")}
    report.summary["rule_digest"] = digest
    report.summary["rules_declared"] = len(rules)
    report.summary["business_rules"] = sum(
        r.kind == "implication" and r.state == "active" for r in rules)
    report.summary["axiom_declarations"] = sum(
        r.id.startswith("axiom:") and r.state == "active" for r in rules)
    report.summary["audit"] = {
        k: audit[k] for k in ("rules_added", "rejected", "reasons", "patterns",
                              "mined", "doc_rules")
        if isinstance(audit, dict) and k in audit
    }

    active_paths = [r for r in rules if r.state == "active" and r.meta.get("composition")]
    estimated = sum(min(8000, max(0, int(r.meta.get("trial_count") or 0))) for r in active_paths)
    limits = Limits(max_entries=LIMIT, max_work=min(12_000_000, WORK + len(active_paths) * 500_000),
                    max_derived=min(60_000, 10_000 + estimated),
                    max_structure_work=STRUCT_WORK, deadline=stop,
                    cancel=lambda: check_cancel(query))
    templates = graph.path_templates if isinstance(graph.path_templates, list) else []
    # Persist BFS rows directly in the private paged report. They must not
    # consume the in-memory rule budget or crowd out constraints/statistics.
    def stream_path(item):
        if report.streamed_paths >= PATH_LIMIT:
            return
        report.add("path", item["subject_id"], item["object_id"], item["subject"],
                   item["predicate"], item["object"], item["reason"], [item["path_fact_ids"]],
                   extra={"proof_count": 0})
        report.streamed_paths += 1
    result = run_engine(graph, rules, schema=schema, limits=limits, path_sink=stream_path,
                        path_templates=templates)
    summary = result["summary"]
    report.summary.update({
        "facts": summary.get("facts", 0),
        "rules": summary.get("rules_executable", 0),
        "skipped_rules": len(summary.get("inactive_rules") or []),
        "quarantined_rules": len(summary.get("quarantined_rules") or []),
        "templates": summary.get("templates", 0),
        "derived": summary.get("derived_new", 0),
        "composed": summary.get("composed", 0),
        "derived_existing": summary.get("derived_existing", 0),
        "types": summary.get("type_derivations", 0),
        "constraints": summary.get("constraint_violations", 0),
        "constraint_checks": summary.get("constraint_checks", 0),
        "constraint_violations": summary.get("constraint_violations", 0),
        "bindings": summary.get("bindings", 0),
        "rules_executable": summary.get("rules_executable", 0),
        "implications_executable": summary.get("implications_executable"),
        "governance": summary.get("governance"),
        "rules_executed": summary.get("rules_executed", 0),
        "rules_hit": summary.get("rules_hit", 0),
        "complete": bool(summary.get("complete", False)),
        "limits": list(summary.get("limits") or []),
        "rule_breakdown": summary.get("rule_breakdown") or {},
        "rule_risks": summary.get("quarantined_rules") or [],
        "inactive_rules": summary.get("inactive_rules") or [],
    })
    state_counts: dict[str, int] = {}
    for states in (summary.get("rule_breakdown") or {}).values():
        for st, n in (states or {}).items():
            state_counts[st] = state_counts.get(st, 0) + int(n)
    report.summary["rule_states"] = state_counts
    report.summary["discovery"] = {
        name: {k: ch.get(k) for k in ("status", "candidates", "accepted", "deduped", "mined", "reason")
               if k in (ch or {})} | {"rejected_count": len((ch or {}).get("rejected") or [])}
        for name, ch in (discovery.get("channels") or {}).items()
        if isinstance(ch, dict)
    }
    report.summary["discovery_complete"] = discovery.get("complete")
    # Recompute from this snapshot, including projects built before the TBox filter.
    from app.services.reasoning_v2.discovery import discover_statistical_patterns
    check_cancel(query)
    observations = []
    if time.monotonic() < stop and summary.get("facts") == len(graph.facts):
        stats = discover_statistical_patterns(graph)[0]
        observations = stats.get("observations", [])
        if stats.get("batch_failures"):
            report.summary["limits"].append("实例关系统计未完整覆盖")
    else:
        report.summary["limits"].append("未完成全量实例关系统计")
    report.summary["statistics_candidates"] = len(observations)
    report.summary["structural_patterns"] = len(discovery.get("patterns") or [])
    if summary.get("proofs"):
        report.summary["proof_count"] = len(summary["proofs"])

    report.summary["report_id"] = hashlib.sha256(
        _dump([snap, digest, ENGINE_VERSION, WORK, STRUCT_WORK, LIMIT]).encode()
    ).hexdigest()[:24]
    # Only materialise facts actually admitted by this engine run.
    admitted = [f for f in graph.facts if f"fact:{f.id}" in result["facts"]]
    facts_by_id = {f.id: f for f in admitted}
    facts_by_dst: dict[int, list] = {}
    fact_by_pair: dict[tuple[int, int], object] = {}
    for f in admitted:
        facts_by_dst.setdefault(f.dst, []).append(f)
        fact_by_pair.setdefault((f.src, f.dst), f)
    # Direct facts are used only for target drill-down; not in category counts.
    for idx, fact in enumerate(admitted):
        if idx % 512 == 0:
            check_cancel(query)
        report.register_fact(fact, graph, graph.filenames)
        if fact_by_pair[(fact.src, fact.dst)] is not fact:
            continue
        report.add("direct", fact.src, fact.dst,
                   graph.nodes[fact.src].label, fact.predicate,
                   graph.nodes[fact.dst].label, "直接关系", [[fact.id]], qty=1)

    from app.services.reasoning_v2.rules import composition_description
    formal = {r.id: composition_description(r) for r in active_paths}
    breakdown = {}
    for idx, entry in enumerate(result["entries"]):
        if idx % 256 == 0:
            check_cancel(query)
            if time.monotonic() >= stop:
                report.summary["limits"].append("报告整理时间达到上限")
                break
        cat = entry.get("category")
        if cat not in LABELS and cat not in ("direct", "relation"):
            continue
        report_cat = "rule" if cat == "relation" else cat
        reason = entry.get("reason") or ""
        if entry.get("composition") and entry.get("rule_id") in formal:
            title, reason = formal[entry["rule_id"]]
            entry["meaning"] = title
        proof_records: list[list[int]] = []
        if entry.get("path_fact_ids"):
            proof_records = _chain_tokens([list(entry["path_fact_ids"])])
        elif cat == "shared":
            members = entry.get("members") or []
            tokens = []
            for member in members[:2]:
                f = fact_by_pair.get((member, entry.get("object_id")))
                if f is not None:
                    tokens.append([f.id])
            proof_records = tokens
        elif cat == "impact":
            target = entry.get("object_id")
            first = (facts_by_dst.get(target) or [None])[0]
            if first is not None:
                proof_records = [[first.id]]
        else:
            proof_ids = entry.get("proof") or []
            all_fact_tokens: list[int] = []
            for pid_ in proof_ids[:6]:
                expanded = expand_proof(result, pid_)
                for sf in expanded.get("source_facts") or []:
                    fid = sf.get("fact_id")
                    if isinstance(fid, int) and fid in facts_by_id:
                        if fid not in all_fact_tokens:
                            all_fact_tokens.append(fid)
            for chain in _fact_chains(graph, all_fact_tokens, facts_by_id):
                proof_records.append([fid if forward else -fid for fid, forward in chain])
        extra = {}
        if report_cat == "rule" and report.total - report.streamed_paths < LIMIT:
            key = (entry.get("rule_id"), entry.get("predicate"))
            group = breakdown.setdefault(key, dict(
                rule_id=key[0], predicate=key[1], reason=reason,
                composition=bool(entry.get("composition")), count=0, first=report.summary["counts"].get("rule", 0)))
            group["count"] += 1
        for key in ("composition", "shared_target", "meaning", "rule_id", "rule_ids", "rule_revision", "evidence", "node_id",
                    "members", "proof_count"):
            if entry.get(key) not in (None, [], {}):
                extra[key] = entry[key]
        report.add(report_cat, entry.get("subject_id"), entry.get("object_id"),
                   entry.get("subject"), entry.get("predicate"), entry.get("object"),
                   reason, proof_records, qty=entry.get("qty", 1), extra=extra)
    # Discovery statistical observations are reported as candidate statistics, never
    # as executable conclusions. This keeps "统计规律" visible even when no aggregate
    # rule executes.
    signatures = {}
    for f in admitted:
        a, b = graph.nodes[f.src], graph.nodes[f.dst]
        pair = (a.ontology_class or a.kind, b.ontology_class or b.kind)
        if signatures.setdefault(f.predicate, pair) != pair:
            signatures[f.predicate] = ("起点对象", "终点对象")
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        pred = str(obs.get("predicate") or "")
        fn = obs.get("functional") or {}
        inv = obs.get("inverse_functional") or {}
        left, right = signatures.get(pred, ("起点对象", "终点对象"))
        if left == right:
            left, right = f"起点{left}", f"终点{right}"
        def distribution(start, end, counts, multi_key):
            one, many = counts["support"], counts[multi_key]
            if not one:
                return f"每个{start}都关联了多个{end}。"
            if not many:
                return f"每个{start}都只关联 1 个{end}。"
            return f"{one} 个{start}只关联 1 个{end}，另有 {many} 个{start}关联多个{end}。"

        reason = (f"涉及 {fn['denominator']} 个{left}和 {inv['denominator']} 个{right}。"
                  + distribution(left, right, fn, "multi_subjects")
                  + distribution(right, left, inv, "multi_objects"))
        report.add("statistics", None, None, pred, "共", f"{obs['facts']} 条关系",
                   reason, [], qty=1,
                   extra={"statistical": True, "predicate": pred,
                          "functional": fn, "inverse_functional": inv})
    report.summary["rule_groups"] = sorted(breakdown.values(), key=lambda r: -r["count"])
    if summary["counts"].get("path", 0) > PATH_LIMIT and "普通间接路径明细达到上限" not in report.summary["limits"]:
        report.summary["limits"].append("普通间接路径明细达到上限")
    report.summary["rules_complete"] = bool(summary.get("rules_complete") and
        not any("报告整理" in reason for reason in report.summary["limits"]) and
        report.summary["counts"]["rule"] == summary["counts"].get("relation", 0))
    report.finish()
    # Discovery coverage is fixed for this snapshot. Execution limits are transient.
    report.summary["execution_complete"] = bool(summary.get("complete") and report.summary["complete"])
    if discovery.get("complete") is False:
        report.summary["limits"].append("本轮构建的规则发现未完整覆盖，明细基于已取得的规则")
        report.summary["complete"] = False
    return report


def _shared_file(engine, key):
    """Opt-in local worker cache. Never write evidence to a public directory."""
    location = os.getenv("ONTOLOGY_REPORT_CACHE_DIR")
    if not location or os.name != "posix" or engine.dialect.name != "mysql":
        return None
    try:
        root = Path(location)
        if not root.is_absolute() or root.is_symlink():
            return None
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        stat = root.stat()
        if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            return None
        namespace = engine.url.render_as_string(hide_password=True)
        digest = hashlib.sha256(_dump([namespace, *key[1:]]).encode()).hexdigest()
        return root / ("ontology-" + digest + ".sqlite")
    except OSError:
        return None


def _read_shared(path):
    if path is None:
        return None
    try:
        age = time.time() - path.stat().st_mtime
        if path.is_symlink() or not 0 <= age < 600:
            return None
        sql = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, check_same_thread=False)
        summary = json.loads(sql.execute("SELECT payload FROM metadata").fetchone()[0])
        report = Report.__new__(Report)
        report.sql, report.lock = sql, threading.Lock()
        report.summary, report.total = summary, summary["total"]
        report.created = time.monotonic() - age
        return report
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return None


def _publish_shared(path, report):
    if path is None:
        return
    tmp = None
    try:
        # Atomic replacement permits readers to finish using the previous inode.
        report.sql.execute("CREATE TABLE metadata(payload TEXT)")
        report.sql.execute("INSERT INTO metadata VALUES(?)", (_dump(report.summary),))
        report.sql.commit()
        size = (report.sql.execute("PRAGMA page_count").fetchone()[0] *
                report.sql.execute("PRAGMA page_size").fetchone()[0])
        if size > 256 * 1024**2:
            return
        files = sorted(path.parent.glob("ontology-*.sqlite"), key=lambda f: f.stat().st_mtime, reverse=True)
        used = size
        for old in files:
            stat = old.stat()
            if time.time() - stat.st_mtime >= 600 or used + stat.st_size > 1024**3:
                old.unlink(missing_ok=True)
            else:
                used += stat.st_size
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".building-")
        os.close(fd)
        target = sqlite3.connect(tmp)
        try:
            report.sql.backup(target)
        finally:
            target.close()
        os.replace(tmp, path)
    except (OSError, sqlite3.Error):
        pass  # Caching is optional, the completed in-process report remains valid.
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def get_report(db, query, graph=None, deadline=None, *, overview=False):
    from app.services.topology_query import snapshot_id
    pid = query.project_id
    snap = query.retrieval_snapshot or snapshot_id(db, pid)
    rules = load_rules(db, pid, snapshot=snap)
    digest = rule_digest(rules)
    scope = (getattr(query, "knowledge_domain", None), getattr(query, "use_inferred", True))
    key = (db.get_bind(), pid, snap, ENGINE_VERSION, digest, scope, WORK, STRUCT_WORK, LIMIT)
    if overview:
        # A bounded preview including its coverage flags can be paged repeatedly.
        # Never serve this cache to regular QA callers.
        key += ("overview.v1",)
    gate = _BUILD[pid % len(_BUILD)]
    stop = min(deadline or float("inf"), time.monotonic() + (75 if overview else 25))
    while not gate.acquire(timeout=.2):
        check_cancel(query)
        if time.monotonic() > stop:
            raise TimeoutError("推理报告排队超时")
    try:
        with _LOCK:
            cached = _CACHE.get(key)
            if cached and time.monotonic() - cached.created < 600:
                _CACHE.move_to_end(key)
                return cached
        check_cancel(query)
        shared = _shared_file(key[0], key)
        saved = _read_shared(shared)
        if saved is not None:
            with _LOCK:
                _CACHE[key] = saved
                while len(_CACHE) > 6:
                    _CACHE.popitem(last=False)
            return saved
        graph = graph or project_path_index(db, query, required=True)
        if graph is None:
            report = Report(snap)
            report.summary["limits"].append("图谱索引暂不可用")
            report.finish()
            return report
        gs = from_path_index(graph, snapshot=snap,
                             generation=str(getattr(graph, "generation_id", "") or ""))
        report = _build_report(db, pid, snap, gs, query, stop, rules, digest)
        # A short agent time budget must not poison later interactive reports.
        if not report.summary.get("execution_complete", report.summary["complete"]):
            if not overview:
                return report
        else:
            _publish_shared(shared, report)
        with _LOCK:
            for previous in list(_CACHE):
                if (previous[:2] == key[:2] and previous[2] != snap) or time.monotonic() - _CACHE[previous].created >= 600:
                    del _CACHE[previous]
            _CACHE[key] = report
            while len(_CACHE) > 6:
                _CACHE.popitem(last=False)
        return report
    finally:
        gate.release()
