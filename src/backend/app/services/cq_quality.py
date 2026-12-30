"""Source-bound CQ standards. Keep manual and structured path criteria intact."""

import re

LABELS = {"example": "样例回答", "collection": "完整集合", "inference": "语义推导", "fact": "原文事实"}
GUIDE = {
    "example": "核实所举对象及出处，不据此断言全集。",
    "collection": "按问题限定范围核对全部对象及所问字段，保留同名记录；示例不限定全集，缺值单列。",
    "inference": "列出原文前提、适用条件、例外和推导依据，区分原文事实与结论。",
    "fact": "核对对象、字段、条件与原文出处，不补造缺值。",
}
SAMPLE = re.compile(r"举例|举出|示例|为例|任选|列举[一二三四五六七八九十\d]+|给出[一二三四五六七八九十\d]+个例")
ALL = re.compile("全部|所有|完整|清单|每个|逐一|各自|逐项|逐个|共多少|总数")
INFER = re.compile(
    "推导|推断|推理|意味着|代表什么|如何判断|如何依据|如何根据|能否判定|是否符合|是否满足|是否适用|可否|是否可以|是否需|是否应|能否|应否|为什么|若.+则|如果.+(?:能否|是否|应当|应该)"
)
TAGS = {v: k for k, v in LABELS.items()}


def kind(question, criteria="", hint=None):
    q = question.strip()
    if SAMPLE.search(q) and not re.search("全部|所有|完整|每个|逐一|逐项|各自", q):
        return "example"
    if INFER.search(q):
        return "inference"
    if ALL.search(q) or re.search(
        "哪些|多少(?:个|条|家|台|项|种|份|名|位)|几种|列出|各类|层级顺序|分别列|各节点|各对象|各实例", q
    ):
        return "collection"
    tag = re.match(r"【([^】]+)】", criteria or "")
    if tag and tag[1] in TAGS:
        return TAGS[tag[1]]
    if re.search(r"(?:字段|时间|日期|地址|价格|金额|[a-zA-Z_]+)\s*是多少", q):
        return "fact"
    if hint in ("inference", "collection"):
        return hint
    return "fact"


def generated_standard(question, criteria, hint):
    k = kind(question, hint=hint)
    raw = re.sub(r"^【[^】]+】", "", criteria).strip()[:450]
    # Do not turn predictions from an excerpt into a gold answer. Retain
    # procedural criteria, and derive the checks from the question otherwise.
    if not re.match("^(核对|检查|验证|按|比对|逐|确认|须核|需核|应核)", raw) or re.search(
        r"例[如子]|如[：:]|包括但不限于|示例|答案|等[。；，]|仅有|均为|判定为|未出现|固定为|共[计有]?\s*[0-9一二两三四五六七八九十]+|\d{1,3}\.\d{1,3}\.",
        raw,
    ):
        keys = list(
            dict.fromkeys(
                re.findall(
                    r"(?<![A-Za-z0-9_])[a-z][a-z_0-9]{1,60}(?![a-zA-Z0-9_])|[A-Z][A-Z0-9_]{2,}(?![a-z])", question
                )
                + re.findall(r"[「“]([^」”]{1,50})[」”]", question)
            )
        )
        raw = "核对要素包括" + "、".join(keys[:10]) + "。" if keys else "限定范围按题意核对，结论须能定位到原文。"
    if k == "fact":
        raw += "同名对象有不同取值时分别核对。"
    return f"【{LABELS[k]}】{GUIDE[k]}{raw}"


def normalize(value):
    return re.sub(r"\s+", "", str(value or ""))


def check_judgment(result, verdict, evidence, k, full_text=False):
    """Require verifiable support, not the model's confidence alone."""
    raw = normalize(evidence)

    def anchored(key):
        quote = verdict.get(key)
        return isinstance(quote, str) and 3 <= len(normalize(quote)) <= 800 and normalize(quote) in raw

    reason = ""
    if anchored("missing_quote") and re.search(
        r"未提供|未填写|无记录|为空|未披露|暂无|未注明|缺失|未列明|未给出", verdict["missing_quote"]
    ):
        result["source_gap"] = verdict["missing_quote"][:500]
        reason = "原文明示所问字段缺值"
    elif k == "collection":
        # A complete document is necessary but not sufficient: an open list
        # (e.g. 'including but not limited to') is not an enumeration.
        closed = anchored("scope_quote") and bool(
            re.search(
                r"仅限|共[计有]?\s*[0-9一二两三四五六七八九十百]+|分为|清单如下|全部如下|仅包括|包括以下|如下[：:]",
                verdict["scope_quote"],
            )
        )
        if (
            not (closed or result.get("field_evidence") or (full_text and anchored("scope_quote")))
            or verdict.get("set_complete") is not True
        ):
            reason = "仅取得样例或局部证据，尚未确认全集及所问字段"
        if anchored("scope_quote") and re.search("例如|举例|包括但不限于|等[。；]", verdict["scope_quote"]):
            reason = "原文只给出示例，不能证明清单完整"
        # Independently verify short explicitly enumerated clauses, including
        # counts written with 两. Keep free-form paragraphs with the judge.
        if closed and not reason:
            for clause in re.split(r"[。；\n]", evidence):
                if normalize(verdict["scope_quote"]).rstrip("。；") not in normalize(clause):
                    continue
                match = re.search(
                    r"共[计有]?\s*(\d+|[一二两三四五六七八九十])(?:项|种|个|类|份)[：:]([^。；]+)", clause
                )
                if match:
                    count = (
                        int(match[1])
                        if match[1].isdigit() and len(match[1]) < 6
                        else "零一二三四五六七八九十".find(match[1].replace("两", "二"))
                    )
                    members = [normalize(item) for item in match[2].split("、")]
                    if len(members) == count and any(item not in normalize(result.get("answer")) for item in members):
                        reason = "答案未列全原文明确枚举的成员"
                break
        if not reason and anchored("scope_quote"):
            result["scope_quote"] = verdict["scope_quote"][:500]
    elif k == "inference":
        if not (
            anchored("premise")
            and anchored("rule")
            and normalize(verdict["premise"]) != normalize(verdict["rule"])
            and isinstance(verdict.get("reasoning"), str)
            and verdict["reasoning"].strip()
            and verdict.get("conditions_checked") is True
        ):
            reason = "缺少可回查的前提、规则或适用条件核对"
        else:
            result["derivation"] = {key: verdict[key][:500] for key in ("premise", "rule", "reasoning")}
    if k == "example" and result["answerable"] and not anchored("example_quote"):
        reason = "示例缺少可回查的原文依据"
    elif k == "example" and anchored("example_quote"):
        result["scope_quote"] = verdict["example_quote"][:500]
    if result["answerable"] and not result.get("answer", "").strip():
        reason = "模型未给出可核对的答案"
    if reason and (result["answerable"] or result.get("source_gap") or not result.get("missing")):
        result.update(answerable=False, coverage=0.0, missing=reason)


def decorate(result, cq):
    criteria = getattr(cq, "answer_criteria", "") or ""
    k = kind(cq.question, criteria)
    inv = result.get("inventory") or {}
    if result.get("mode") == "expected_path":
        k = "inference"
    elif inv and result.get("subject_verified"):
        k = "inference"
    status = (
        "pending"
        if result.get("judged") is False
        else "partial"
        if inv.get("missing") or inv.get("issues") or result.get("list_incomplete")
        else "source_missing"
        if inv.get("empty") or result.get("source_gap")
        else "passed"
        if result["answerable"]
        else "insufficient"
    )
    result.update(standard=LABELS[k], assessment=status)
    if k == "collection" and (getattr(cq, "source", None) == "auto" or re.search("例如|如[：:]|样例|示例", criteria)):
        result["reference_note"] = "参考内容不限定全集，按问题范围核对。"
