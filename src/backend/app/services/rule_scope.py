"""Single-edge implications preserve both endpoint variables."""

import re


def preserves_endpoints(subject, predicate, obj, classes):
    # Only interpret a compound label when BOTH endpoint types are explicit.
    # Ordinary verbs and opaque identifiers have no implied type signature.
    label = predicate.strip().casefold()
    names = {c.strip().casefold() for c in classes if isinstance(c, str) and c.strip()}
    left = max((c for c in names if label.startswith(c)), key=len, default="")
    right = max((c for c in names if label.endswith(c)), key=len, default="")
    subj = subject.strip().casefold()
    objc = obj.strip().casefold()
    # A target change requires a separate typed path with all its premises.
    if right and label[:-len(right)].endswith(("于", "至", "到", "为", "向", "属于", "连接", "访问", "包含")):
        if right != objc:
            return False
    if not left or not right or len(left) + len(right) >= len(label):
        return True
    return (left, right) == (subj, objc)


_RULE_IMPL = re.compile(r"^\s*(.+?)\s*蕴含\s*(.+?)\s*$")


def rule_label(name):
    """Display a rule name in plain Chinese: A蕴含B -> 若A，则B."""
    if not isinstance(name, str):
        return ""
    m = _RULE_IMPL.match(name)
    if m:
        return f"若{m.group(1).strip()}，则{m.group(2).strip()}"
    return name.replace("蕴含", "推导")


def declared_signatures(schema):
    """Resolve ID-based, named and multi-valued endpoint declarations once per build."""
    from collections import defaultdict
    labels = {c["label"] for c in schema.get("classes") or []
              if isinstance(c, dict) and isinstance(c.get("label"), str)}
    aliases = {str(c["id"]): c["label"] for c in schema.get("classes") or []
               if isinstance(c, dict) and c.get("id") and isinstance(c.get("label"), str)}
    declarations = defaultdict(list)

    def endpoints(raw):
        values = raw if isinstance(raw, list) else [raw]
        return frozenset(aliases.get(str(x), str(x)) for x in values if isinstance(x, (str, int))) & labels

    for op in schema.get("object_properties") or []:
        if isinstance(op, dict) and isinstance(op.get("label"), str):
            declarations[op["label"]].append((endpoints(op.get("domain")), endpoints(op.get("range"))))
    return labels, declarations


def valid_implication(signature, conclusion, classes, declarations):
    left, predicate, right = signature
    if not all(isinstance(v, str) and v.strip() and len(v) <= 128 for v in (*signature, conclusion)):
        return False
    if predicate == conclusion or not preserves_endpoints(left, conclusion, right, classes):
        return False

    def matches(name):
        return any(left in domains and right in ranges for domains, ranges in declarations.get(name, ()))

    return matches(predicate) and (conclusion not in declarations or matches(conclusion))
