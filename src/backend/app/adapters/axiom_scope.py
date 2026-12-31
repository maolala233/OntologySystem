"""Conservative OWL scope. Never sample a class or cut a relation at a boundary."""
from app.services.build_resources import batch_budget


def fact_limit():
    return batch_budget()


class ScopeOverflow(Exception):
    """A dependency cannot be split safely within the configured budget."""


def partitions(schema, entities, relations, index, *, limit=None):
    """Exact overlap for _fact_graph's OWL fragment, never sample rows.

    Each individual is a centre once, with ALL inbound and outbound facts.
    Domain/range, inverse, subclass and disjointness are local to this star.
    Functional and max-one predicates can propagate identity beyond one hop:
    keep their connected components (including inverse chains) indivisible.
    Shared literal values are also grouped, since they can gain types.
    If _fact_graph gains property chains or transitivity, extend this boundary
    rule before emitting those axioms.
    """
    from collections import defaultdict
    from app.adapters.shacl_checks import _class_ancestors

    ops = [op for op in schema.get("object_properties") or [] if isinstance(op, dict)]
    equality = {op.get("label") for op in ops if op.get("functional") or any(
        str(r.get("max")) == "1" for r in op.get("cardinality_restrictions") or [])}
    while True:
        old = len(equality)
        for op in ops:
            pair = {op.get("label"), op.get("inverse_of")} - {None, ""}
            if pair & equality:
                equality.update(pair)
        if len(equality) == old:
            break

    rows, parents, literals = {}, {}, {}

    def root(x):
        while parents[x] != x:
            parents[x] = parents[parents[x]]
            x = parents[x]
        return x

    def join(x, y):
        parents[root(x)] = root(y)

    for row in entities:
        i = row.get("id")
        if i is None or not row.get("class_label"):
            continue
        if i in rows:
            raise ScopeOverflow("duplicate id")
        rows[i] = row
        parents[i] = i
        for value in row.get("props", {}).values():
            if value not in (None, ""):
                join(i, literals.setdefault(str(value), i))
    for edge in relations:
        a, b = edge.get("subject_id"), edge.get("object_id")
        for i in (a, b):
            if i not in rows and i in (index or {}):
                rows[i] = {"id": i, "class_label": index[i].get("class_label")}
                parents[i] = i
        if a in rows and b in rows and str(edge.get("predicate")).strip() in equality:
            join(a, b)
    if len({str(k) for k in rows}) != len(rows):
        raise ScopeOverflow("ambiguous id")
    groups, incident = defaultdict(list), defaultdict(list)
    for i in rows:
        groups[root(i)].append(i)
    for n, edge in enumerate(relations):
        a, b = edge.get("subject_id"), edge.get("object_id")
        if a in rows and b in rows:
            for group in {root(a), root(b)}:
                incident[group].append(n)

    classes = [c for c in schema.get("classes") or [] if isinstance(c, dict)]
    labels = {c.get("label"): c for c in classes}
    ids = {c.get("id"): c for c in classes if c.get("id")}
    widths = {}
    def weight(i):
        cls = str(rows[i].get("class_label") or "").strip()
        if cls not in widths:
            widths[cls] = max(1, len(_class_ancestors(cls, labels, ids)))
        return widths[cls] + len(rows[i].get("props") or {})

    limit = limit or fact_limit()
    nodes, edges, used = set(), set(), 0
    # Use stable ID boundaries in addition to the memory ceiling. A local
    # insertion should not shift every subsequent batch in a large graph.
    import zlib
    for group in sorted(groups, key=lambda k: (type(k).__name__, k)):
        members = groups[group]
        needed = set(members)
        links = set(incident[group])
        for n in links:
            needed.update((relations[n]["subject_id"], relations[n]["object_id"]))
        cost = len(links - edges) + sum(weight(i) for i in needed - nodes)
        anchor = used >= limit * 0.65 and zlib.crc32(str(group).encode()) % 128 == 0
        if used + cost > limit or anchor:
            if nodes:
                yield [rows[i] for i in nodes], [relations[n] for n in edges]
            nodes, edges, used = set(), set(), 0
            cost = len(links) + sum(weight(i) for i in needed)
            if cost > limit:
                raise ScopeOverflow("indivisible identity component")
        used += cost
        nodes.update(needed)
        edges.update(links)
    yield [rows[i] for i in nodes], [relations[n] for n in edges]


def fits(schema, entities, relations, index=None, *, limit=None):
    from app.adapters.shacl_checks import _class_ancestors
    budget = (limit or fact_limit()) - len(relations) - len(index or {})
    if len(entities) > budget:
        return False
    classes = [c for c in schema.get("classes") or [] if isinstance(c, dict)]
    labels = {c.get("label"): c for c in classes}
    ids = {c.get("id"): c for c in classes if c.get("id")}
    widths = {}
    for e in entities:
        cls = str(e.get("class_label") or "").strip()
        if cls not in widths:
            widths[cls] = max(1, len(_class_ancestors(cls, labels, ids)))
        budget -= widths[cls] + len(e.get("props") or {})
        if budget < 0:
            return False
    return True
