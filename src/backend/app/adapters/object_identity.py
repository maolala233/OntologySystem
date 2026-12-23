"""Project-local business identity mappings. Never rewrite source records."""
import json
from collections import defaultdict
from hashlib import sha256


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


GLOBAL_KEYS = ("global_id", "uuid", "统一社会信用代码", "全局标识")


def global_key(props):
    """Local ids, names and addresses alone never authorize automatic fusion."""
    from app.adapters.shared_paths import _SCOPE

    if not isinstance(props, dict):
        return ()
    ids = [(k, value(props, k)) for k in GLOBAL_KEYS if value(props, k) not in ("", "0", "无")]
    if not ids:
        return ()
    return tuple(ids + [(k, value(props, k)) for k in _SCOPE if value(props, k)])


def identity_map(nodes, schema, project_id):
    from app.adapters.shared_paths import conflicting_keys

    rules = policies(schema)
    buckets = defaultdict(list)
    missing = []
    for node in nodes:
        d = node.get("data") or {}
        cls = d.get("class_label")
        if d.get("type") in ("Class", "owl:Class") or not cls or d.get("archived") or not node.get("id"):
            continue
        props = d.get("properties") if isinstance(d.get("properties"), dict) else {}
        if cls in rules:
            pairs = [(k, value(props, k)) for k in rules[cls][0]]
        else:
            pairs = global_key(props)
            if not pairs:
                continue
        if not all(v for _, v in pairs):
            missing.append(node["id"])
            continue
        key = sha256(json.dumps([project_id, cls, pairs], ensure_ascii=False).encode()).hexdigest()
        buckets[cls, key].append((node["id"], props))
    objects, conflicts = [], []
    for (cls, key), records in sorted(buckets.items()):
        members = sorted({str(i) for i, _ in records})
        if cls not in rules and len(members) < 2:
            continue
        issues = set(conflicting_keys(p for _, p in records))
        for field in rules.get(cls, ((), ()))[1]:
            if len({value(p, field) for _, p in records} - {""}) > 1:
                issues.add(field)
        if issues:
            conflicts.append(dict(members=members, fields=sorted(issues)))
        else:
            objects.append(dict(key=key, members=members))
    return dict(version=1, objects=objects, conflicts=conflicts, missing=sorted(missing, key=str))
