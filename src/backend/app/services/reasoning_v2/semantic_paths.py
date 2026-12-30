"""Model-selected, independently challenged compositions over typed source edges.

These rules are terminal views. They cannot supply premises for a stronger claim.
A model may select a path and explain it, never supply code, variables or facts.
"""
import hashlib
import json
import re
import time
from collections import Counter, defaultdict

from .model_review import request
from .rules import RuleV2, build_schema_context, validate_rule


def identity_card(node):
    """Use intrinsic attributes rather than display suffixes to distinguish objects."""
    props = node.props or {}
    locator = props.get("locator") or {}
    if not isinstance(locator, dict):
        locator = {}
    original = locator.get("original_label") or props.get("name") or node.label
    omit = {"source_quote", "description", "evidence", "label", "name", "text", "content",
            "source_chunk_no", "source_chunk_index", "source_document_id"}
    fields = {}
    for k in sorted(props, key=lambda k: (not bool(re.search(r"id$|key$|code$|编号|标识|版本|域|scope|cluster|tenant", k, re.I)), k)):
        v = props[k]
        if (k not in omit and isinstance(v, (str, int, float)) and v != "" and
                not re.search("secret|password|token|密码|密钥", k, re.I)):
            fields[k[:48]] = str(v)[:72]
        if len(fields) >= 7:
            break
    context = locator.get("record_fields") or []
    return {"original": str(original)[:90], "fields": fields,
            "context_fields": list(context)[:8] if isinstance(context, (list, dict)) else []}


def _examples(graph, patterns):
    # One index, bounded DFS per pattern. Never infer joins from matching labels.
    outgoing = defaultdict(list)
    by_sig = defaultdict(list)
    types = {i: n.ontology_class or n.kind for i, n in graph.nodes.items()}
    for f in graph.facts:
        if f.status not in ("auto", "approved") or f.src == f.dst:
            continue
        sig = (types.get(f.src), f.predicate, types.get(f.dst))
        outgoing[f.src, sig].append(f.dst)
        by_sig[sig].append((f.src, f.dst))
    for item in patterns:
        steps = [tuple(s) for s in item["path"]]
        if not 2 <= len(steps) <= 5 or any(len(s) != 3 or not all(s) for s in steps):
            continue
        samples, middles = [], set()
        work = 0

        def walk(ids):
            nonlocal work
            work += 1
            if len(ids) == len(steps) + 1:
                if ids[1] not in middles:
                    middles.add(ids[1])
                    samples.append([graph.nodes[i].label[:64] for i in ids])
                return
            for nxt in outgoing.get((ids[-1], steps[len(ids)-1]), ()):
                if len(samples) == 2 or work >= 2500:
                    return
                if nxt not in ids:
                    walk(ids + [nxt])

        for a,b in by_sig[steps[0]]:
            if b not in middles:
                walk([a,b])
            if len(samples) == 2 or work >= 2500:
                break
        if len(samples) == 2:
            yield {"path": steps, "examples": samples, "support": item["support"]}


def _shared_examples(graph):
    """Repeated common objects. Bound quadratic fan-out before joining."""
    buckets = defaultdict(lambda: defaultdict(set))
    for f in graph.facts:
        if f.status not in ("approved", "auto") or f.src == f.dst:
            continue
        a, b = graph.nodes.get(f.src), graph.nodes.get(f.dst)
        if a and b:
            sig = (a.ontology_class or a.kind, f.predicate, b.ontology_class or b.kind)
            buckets[sig][f.dst].add(f.src)
    for sig, targets in sorted(buckets.items(), key=lambda item: -len(item[1]))[:64]:
        pairs = sum(len(ids)*(len(ids)-1)//2 for ids in targets.values())
        if not 2 <= pairs <= 1500:
            continue
        examples = []
        for target, ids in targets.items():
            if len(ids) < 2:
                continue
            left, right = sorted(ids)[:2]
            examples.append([graph.nodes[i].label[:64] for i in (left, target, right)])
            if len(examples) == 2:
                break
        if len(examples) == 2:
            yield dict(path=[sig, sig], shared=True, examples=examples,
                       support=dict(distinct_middles=sum(len(ids)>1 for ids in targets.values()),
                                    pair_bound=pairs))


def _unique(rows, ids):
    counts = Counter(r["id"] for r in rows or [])
    return {r["id"]: r for r in rows or [] if r["id"] in ids and counts[r["id"]] == 1}


def discover_compositions(client, graph, schema, patterns, rules, project_id, snapshot, cancel=None):
    audit = dict(eligible=0, evaluated=0, proposed=0, approved=0, enabled=0,
                 calls=0, failed=0, rejected=[], examples=[])
    if not graph.facts:
        return [], audit
    ctx = build_schema_context(schema)
    definitions = {c["label"]: str(c.get("description") or c.get("comment") or "")[:140]
                   for c in schema.get("classes") or [] if isinstance(c,dict) and c.get("label")}
    axioms = [str(r.name or "")[:180] for r in rules if r.state == "active" and r.kind != "implication"
              and not r.meta.get("relation_snapshot")]
    relations = {o["label"]: str(o.get("description") or o.get("comment") or "")[:140]
                 for o in schema.get("object_properties") or [] if isinstance(o, dict) and o.get("label")}
    for r in rules:
        if r.state == "active" and r.kind == "subclass":
            for ev in r.evidence:
                context = ev.get("concept_context") if isinstance(ev, dict) else None
                if isinstance(context, dict):
                    for c, detail in context.items():
                        if not definitions.get(c) and isinstance(detail, dict):
                            definitions[c] = "模型归纳，仅作参考。" + str(detail.get("definition") or "")[:110]
    pool = list(_examples(graph, patterns[:24])) + list(_shared_examples(graph))[:8]
    audit["eligible"] = len(pool)
    audit["shared"] = sum(bool(p.get("shared")) for p in pool)
    if not pool or not client:
        audit["unavailable"] = bool(pool)
        return [], audit
    deadline = time.monotonic() + 210
    proposals = []
    from app.services.model_batches import ModelBatches
    scheduler = ModelBatches(client, cancel)
    def call(prompt, data):
        rows = yield lambda: request(client, prompt, data, deadline-time.monotonic())
        if rows is None:
            audit["failed"] += 1
        return rows

    def evaluate(offset):
        group = pool[offset:offset+8]
        ids = set(range(offset, offset+len(group)))
        classes = {c for item in group for a,_,b in item["path"] for c in (a,b)}
        predicates = {p for item in group for _, p, _ in item["path"]}
        context = dict(concepts={c: definitions.get(c) for c in sorted(classes)},
                       relations={p: relations[p] for p in sorted(predicates) if relations.get(p)},
                       axioms=[name for name in axioms if any(c in name for c in classes)][:16])
        batch = [dict(id=offset+j, **x) for j,x in enumerate(group)]
        for row in batch:
            if row.get("shared"):
                a, p, b = row["path"][0]
                row["binding"] = f"两个不同的{a}实例 X、Y 经「{p}」分别指向同一个{b}实例 Z。X → Z ← Y。不是自连接。"
            else:
                row["binding"] = row["path"][0][0] + "".join(
                    f" —{p}→ {b}" for _, p, b in row["path"])
        ballot = yield from call("""从本体关系结构发现有业务解释价值的间接关系。逐项判定。
path 每个三元组是起点类、关系、终点类。普通链路为连续有向关系。shared=true 时两条关系共同指向同一中间对象，样例顺序为左端、共同目标、右端，结论仅限共同关联。概念定义和公理只作语义约束。
选择能说明两端通过何种中间角色相关的路径，给出简洁中文关系短语（2到24字，不含实例名）。
严格限于路径实际表达的关联。禁止凭连接推断直接调用、授权、风险、因果、必然依赖或其他未提供事实。
若方向矛盾、概念混淆、需额外条件或仅偶然共现，拒绝。逐项返回
{"items":[{"id":编号,"use":true或false,"label":"关系短语","reason":"说明两端角色、中间对象及适用边界"}]}""",
                            dict(context, candidates=batch))
        votes = _unique(ballot, ids)
        votes = {i:v for i,v in votes.items() if type(v.get("use")) is bool
                 and isinstance(v.get("reason"), str) and v["reason"].strip()}
        if ballot is not None and len(votes) != len(batch):
            audit["failed"] += 1
        audit["evaluated"] += len(votes)
        challenge = []
        for row in batch:
            i = row["id"]
            v = votes.get(i, {})
            label = v.get("label")
            reason = v.get("reason")
            if (v.get("use") is True and isinstance(label,str) and isinstance(reason,str)
                    and reason.strip() and re.fullmatch(r"[\w·（）() -]{2,24}", label.strip())
                    and not re.search("直接|必然|因果|授权|调用|风险|影响|故障|传染", label)):
                challenge.append(dict(row, label=label.strip(), reason=reason[:220]))
            else:
                audit["rejected"].append(dict(id=i, reason=str(reason or "未获得有效语义判断")[:140]))
        audit["proposed"] += len(challenge)
        if not challenge:
            return
        reviewed = yield from call("""独立寻找反例，逐项检查拟议的间接关联。只判断原链路是否足以推出拟议语义。
考虑同名不同对象、共享资源、关系方向、缺失限定和例外。无法仅由给定前提推出的强语义必须拒绝。
共享模式中两个起点必须不同，关系类型相同不表示两个起点是同一实例。核对binding与样例，不采信提议者的结论。只返回 {"items":[{"id":编号,"valid":true或false,"reason":"依据或反例"}]}""",
                              dict(context, candidates=challenge))
        checks = _unique(reviewed, {c["id"] for c in challenge})
        if reviewed is not None and (len(checks) < len(challenge) or any(
                type(v.get("valid")) is not bool or not isinstance(v.get("reason"), str)
                or not v["reason"].strip() for v in checks.values())):
            audit["failed"] += 1
        for c in challenge:
            check = checks.get(c["id"], {})
            reason = check.get("reason")
            if check.get("valid") is not True or not isinstance(reason,str) or not reason.strip():
                audit["rejected"].append(dict(id=c["id"], reason=str(reason or "独立复核未通过")[:140]))
                continue
            path = c["path"]
            roles = [path[0][0]] + [s[2] for s in path]
            # Stable predicate and fingerprint across model wording changes.
            pred = "经" + "、".join(roles[1:-1]) + "间接关联"
            shared = bool(c.get("shared"))
            if shared:
                roles = [path[0][0], path[0][2], path[0][0]]
                pred = f"共同关联{roles[1]}"
            if len(pred) > 120 or pred in ctx.predicates:
                audit["rejected"].append(dict(id=c["id"], reason="推导关系名称过长或与原始关系重名"))
                continue
            rid = "composition:" + hashlib.sha256(json.dumps([shared, path]).encode()).hexdigest()[:20]
            premise = " → ".join(p for _,p,_ in path)
            steps = [dict(s=f"n{j}", p=step[1], o=f"n{j+1}") for j,step in enumerate(path)]
            if shared:
                steps[1] = dict(s="n2", p=path[1][1], o="n1")
                premise = f"两个{roles[0]}通过「{path[0][1]}」指向同一{roles[1]}"
            r = RuleV2(id=rid, kind="implication", origin="model", state="active",
                       name=f"{c['label']}（间接）｜{premise}"[:250],
                       scope=dict(project_id=project_id, snapshot=snapshot),
                       variables={f"n{i}": role for i,role in enumerate(roles)},
                       body=steps,
                       head=dict(s="n0",p=pred,o=f"n{len(path)}"),
                       meta=dict(composition=True, shared_target=shared, model_reviewed=True, evidence_level="verified_path",
                                 path=path, support=c["support"], meaning=c["label"],
                                 rationale=c["reason"], review=reason[:220]))
            issues = validate_rule(r, ctx)
            if issues:
                audit["rejected"].append(dict(id=c["id"], reason=issues[0]["message"]))
            else:
                proposals.append(r)
    scheduler.drive([evaluate(i) for i in range(0, len(pool), 8)], lambda: deadline-time.monotonic()-3)
    audit.update(calls=scheduler.completed, parallel_peak=scheduler.peak)
    proposals.sort(key=lambda r: r.id)
    audit["approved"] = len(proposals)
    return proposals, audit
