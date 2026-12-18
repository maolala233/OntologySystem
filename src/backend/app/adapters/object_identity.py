"""Project-local business identity mappings. Never rewrite source records."""
from collections import defaultdict
from hashlib import sha256
import json


def policies(schema):
    result = {}
    if not isinstance(schema, dict):
        return result
    for c in schema.get("classes") or []:
        if not isinstance(c, dict) or not c.get("label"):
            continue
        keys = c.get("identity_keys")
        scope = c.get("identity_scope", [])
        guards = c.get("identity_conflicts", [])
        if not keys or not all(isinstance(x, list) and all(isinstance(k, str) and k.strip() for k in x)
                               for x in (keys, scope, guards)):
            continue
        result[c["label"]] = (tuple(sorted(set(keys + scope))), tuple(sorted(set(guards))))
    return result


def value(p, key):
    v = p.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        return ""
    v = str(v).strip()
    return "" if v.casefold() in ("", "null", "-", "未知", "n/a", "none", "unknown") else v


def identity_map(nodes, schema, project_id):
    from app.adapters.shared_paths import conflicting_keys

    rules = policies(schema)
    buckets = defaultdict(list)
    missing = []
    for node in nodes:
        d = node.get("data") or {}
        cls = d.get("class_label")
        if d.get("type") in ("Class", "owl:Class") or cls not in rules or d.get("archived") or not node.get("id"):
            continue
        fields, _ = rules[cls]
        props = d.get("properties") if isinstance(d.get("properties"), dict) else {}
        pairs = [(k, value(props, k)) for k in fields]
        if not all(v for _, v in pairs):
            missing.append(node["id"])
            continue
        key = sha256(json.dumps([project_id, cls, pairs], ensure_ascii=False).encode()).hexdigest()
        buckets[cls, key].append((node["id"], props))
    objects, conflicts = [], []
    for (cls, key), records in sorted(buckets.items()):
        members = sorted({str(i) for i, _ in records})
        issues = set(conflicting_keys(p for _, p in records))
        for field in rules[cls][1]:
            if len({value(p, field) for _, p in records} - {""}) > 1:
                issues.add(field)
        if issues:
            conflicts.append(dict(members=members, fields=sorted(issues)))
        else:
            objects.append(dict(key=key, members=members))
    return dict(version=1, objects=objects, conflicts=conflicts, missing=missing)
