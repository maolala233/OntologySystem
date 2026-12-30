# app/adapters/resolution.py - 实体消解三层流水线（docs/design/04 §5，M3-5）
# 系统性替代 extractor.py 的前缀去重（修复缺陷 #1）与 names_are_similar
# snake_case 比较（修复缺陷 #10：中文消解失效）。
# 第 1 层 确定性归一（同 label_normalized+class 必合并）
# 第 2 层 拼音 blocking（pypinyin 全拼/首字母 + jaro_winkler/leva 候选对）
# 第 3 层 向量相似（bge-m3，≥0.85 自动合并 / 0.60-0.85 转人工 / <0.60 放行）
# detect_duplicates 纯函数可测；merge_entities/split_entities 走行表（可逆，溯源保留）。

from __future__ import annotations

import re
from difflib import SequenceMatcher

from collections.abc import Callable
from typing import Any, Optional

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

# 消解阈值（README §4.3 全局常量）
AUTO_MERGE_THRESHOLD = 0.85   # 相似度 >= 0.85 自动合并
MANUAL_REVIEW_THRESHOLD = 0.75  # 0.75–0.85 生成 review_items(entity_merge)；
# （原 0.60：bge-m3 对共享后缀的无关短名（"XX系统"）实测也能到 0.7+，0.6 阈值把
#  备份管理系统/服务台系统这类完全不同的实体聚成"疑似同一"噪声簇——项目 245 实测）

# 拼音层候选判定（04 §5：jaro_winkler≥0.9 或 leva≤2）
PINYIN_JW_THRESHOLD = 0.9
PINYIN_LEVA_MAX = 2


def _differs_only_by_numbers(a: str, b: str) -> bool:
    """两个名字只差数字/IP → 是不同节点（redis1/redis2、不同 IP），绝不合并。"""
    na, nb = normalize_label(a), normalize_label(b)
    if not na or not nb or na == nb:
        return False
    return re.sub(r"\d+", "#", na) == re.sub(r"\d+", "#", nb)


def _label_shape_ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, normalize_label(a), normalize_label(b)).ratio()


class DuplicateCluster(BaseModel):
    canonical_label: str
    class_label: str
    member_labels: list[str] = Field(default_factory=list)
    member_ids: list[int] = Field(default_factory=list)   # 行表 id（内存探测时可为空）
    canonical_id: Optional[int] = None
    similarity: float = 0.0
    layer: str = "normalized"   # normalized | pinyin | vector
    needs_review: bool = False   # 落在 0.60–0.85 区间


class MergeResult(BaseModel):
    canonical_id: int
    merged_ids: list[int] = Field(default_factory=list)
    relations_migrated: int = 0
    provenance_preserved: bool = True


# 编码形 label（字母数字混合短码，如 C250405E/0206203）——此类实体是
# 系统编码（同一编码=同一对象），语义相似度（向量余弦/拼音 JW）对它们
# 虚高（MVP 实测 bge-m3 把 25 个 BP 编码误并到 6 个），一律豁免模糊合并
_CODE_LIKE = re.compile(r"^(?=[A-Za-z0-9_-]{4,12}$)(?=.*\d)")


def _is_code_like(label: str | None) -> bool:
    return bool(label) and bool(_CODE_LIKE.match(label))


def normalize_label(label: str | None) -> str:
    """第 1 层·确定性归一（04 §5）：去空白 → 全角转半角 → NFKC → 小写（仅 ASCII）。

    ★ isascii 守卫：中文经 NFKC 后保持原样，禁止 isalnum() 类判定（修复缺陷 #10）。
    纯函数，M0 可测试。None 入参返回 ""（LLM 抽取的关系 domain/range 可为 null，
    2026-11-05 实测 248 崩溃根因：缝合阶段 normalize_label(None) 上抛炸掉整个
    schema 阶段——在根上兜住，保护全部调用点）。
    """
    import unicodedata

    if not isinstance(label, str):
        return ""
    out = []
    for ch in label.strip():
        if ch == "　":  # 全角空格
            continue
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:  # 全角 ASCII 区转半角
            ch = chr(code - 0xFEE0)
        out.append(ch)
    text = unicodedata.normalize("NFKC", "".join(out))
    return "".join(c.lower() if c.isascii() else c for c in text if not c.isspace())


def pinyin_keys(label: str) -> list[str]:
    """第 2 层·拼音 blocking 键（中文专属）：返回 [全拼, 首字母串] 两种键。

    非中文字符（ASCII）原样拼入（" Fund2024" → "fund2024"）。
    """
    from pypinyin import Style, lazy_pinyin

    text = (label or "").strip()
    if not text:
        return []
    full = lazy_pinyin(text, style=Style.NORMAL, errors=lambda x: [x.lower()])
    initial = lazy_pinyin(text, style=Style.FIRST_LETTER, errors=lambda x: [x.lower()])
    return ["".join(full), "".join(initial)]


def jaro_winkler(s1: str, s2: str) -> float:
    """Jaro-Winkler 相似度（本地实现，避免额外依赖；短中文串常用）。"""
    if s1 == s2:
        return 1.0
    if not s1 or not s2:
        return 0.0
    len1, len2 = len(s1), len(s2)
    match_dist = max(len1, len2) // 2 - 1
    match_dist = max(match_dist, 0)
    m1 = [False] * len1
    m2 = [False] * len2
    matches = 0
    for i, c in enumerate(s1):
        lo = max(0, i - match_dist)
        hi = min(len2, i + match_dist + 1)
        for j in range(lo, hi):
            if not m2[j] and s2[j] == c:
                m1[i] = m2[j] = True
                matches += 1
                break
    if matches == 0:
        return 0.0
    # 逆序对
    t = 0
    k = 0
    for i in range(len1):
        if m1[i]:
            while not m2[k]:
                k += 1
            if s1[i] != s2[k]:
                t += 1
            k += 1
    t //= 2
    jaro = (matches / len1 + matches / len2 + (matches - t) / matches) / 3
    # Winkler 前缀加权
    prefix = 0
    for a, b in zip(s1, s2):
        if a != b or prefix == 4:
            break
        prefix += 1
    return jaro + prefix * 0.1 * (1 - jaro)


def levenshtein(s1: str, s2: str, cap: int = PINYIN_LEVA_MAX) -> int:
    """编辑距离（早停 cap）。"""
    if abs(len(s1) - len(s2)) > cap:
        return cap + 1
    prev = list(range(len(s2) + 1))
    for i, a in enumerate(s1, 1):
        cur = [i]
        row_min = i
        for j, b in enumerate(s2, 1):
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a != b))
            cur.append(v)
            row_min = min(row_min, v)
        if row_min > cap:
            return cap + 1
        prev = cur
    return prev[-1] if prev[-1] <= cap else cap + 1


def _as_entity(e: Any) -> dict:
    """Entity 行 / dict 统一为内部表示。"""
    if isinstance(e, dict):
        return {"id": e.get("id"), "label": str(e.get("label") or ""),
                "class_label": str(e.get("class_label") or ""),
                "props": e.get("props") or {}}
    return {"id": getattr(e, "id", None), "label": str(getattr(e, "label", "") or ""),
            "class_label": str(getattr(e, "class_label", "") or ""),
            "props": getattr(e, "props", None) or {}}


def _embed_text(e: dict) -> str:
    # 只嵌 label + props，不嵌 class_label：消解只在同类实体间比较，类名是常量，
    # 拼进去只会把所有同类对的基线推高（项目 245 实测：裸人名 0.25-0.36 → 带类名 0.69-0.73，
    # 无关人名/系统名被推过复核阈值聚成「疑似同一实体」）
    return f"{e['label']}｜{' '.join(f'{k}:{v}' for k, v in list((e.get('props') or {}).items())[:8])}"


def _cosine(a: list[float], b: list[float]) -> float:
    import math

    num = sum(x * y for x, y in zip(a, b))
    da = math.sqrt(sum(x * x for x in a)) or 1e-9
    db = math.sqrt(sum(y * y for y in b)) or 1e-9
    return num / (da * db)


def _pinyin_similar(n1: str, n2: str) -> Optional[float]:
    """拼音层判定：jaro_winkler≥0.9 或 leva≤2 → 返回相似度（取 JW）；否则 None。"""
    return _key_similarity(pinyin_keys(n1), pinyin_keys(n2))


def _key_similarity(k1, k2):
    for a, b in zip(k1, k2):
        jw = jaro_winkler(a, b)
        if jw >= PINYIN_JW_THRESHOLD or (
                abs(len(a) - len(b)) <= PINYIN_LEVA_MAX and levenshtein(a, b) <= PINYIN_LEVA_MAX):
            return jw
    return None


def detect_duplicates(entities: list, blocking: str = "pinyin",
                      embeddings_fn: Optional[Callable[[list[str]], list[list[float]]]] = None,
                      auto_threshold: float = AUTO_MERGE_THRESHOLD,
                      review_threshold: float = MANUAL_REVIEW_THRESHOLD,
                      max_vector_pairs: int = 200) -> list[DuplicateCluster]:
    """三层流水线（04 §5）。entities 为 Entity 行或 dict 列表；同 class 内比较。

    - L1 同 label_normalized+class → 必合并（similarity 1.0）
    - L2 pinyin blocking 候选对（jw≥0.9 或 leva≤2）
    - L3 embeddings_fn 注入时向量余弦判定；未注入时沿用拼音 JW 兜底
      ≥auto 自动合并；review≤x<auto 转人工；其余放行。
    增量模式（只与新批次+canonical 池比对）由调用方裁剪 entities 列表实现。
    """
    ents = [_as_entity(e) for e in (entities or [])]
    ents = [e for e in ents if e["label"].strip()]
    # 同 class 分组（跨类不消解）
    by_class: dict[str, list[dict]] = {}
    for e in ents:
        by_class.setdefault(e["class_label"], []).append(e)

    # 并查集（同 class 内）
    index_of = {id(e): i for i, e in enumerate(ents)}
    parent = list(range(len(ents)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    # union 事件表：簇的相似度/层在输出时按成员聚合（路径压缩会改根，不能按根记）
    events: list[tuple[int, int, float, str]] = []  # (i, j, sim, layer)

    def union(a: int, b: int, sim: float, layer: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
        events.append((a, b, sim, layer))

    # L1：同 (norm, class) 直接合并
    norm_groups: dict[tuple, int] = {}
    for i, e in enumerate(ents):
        key = (normalize_label(e["label"]), normalize_label(e["class_label"]))
        if key in norm_groups:
            union(norm_groups[key], i, 1.0, "normalized")
        else:
            norm_groups[key] = i

    def union_to(a: int, b: int, sim: float, layer: str) -> None:
        """a 吸收 b（a 为规范根，无视下标大小）——多数类规范选取专用。"""
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
        events.append((a, b, sim, layer))

    # L1.5 跨类精确同名（346 修复，2026-11-18）：同类隔离导致同码实例散落
    # 前端接口/接口/BP接口 多类永不合并（C2506052×3 实测）。两档：
    # - 编码形（字母数字混合短码）：确定性合并到多数类——同编码即同对象，
    #   两文档各自抽取的同一接口，编码是强身份证据（MVP 四层消解 L2 平台化）；
    # - 非编码同名跨类：只进待审（layer=crossclass），绝不自动合
    #   （60 实例拼音误并事故底线：跨类只认精确同名，不认模糊相似）。
    _codeish = re.compile(r"^(?=[A-Za-z0-9_-]{4,12}$)(?=.*\d)")
    cls_size: dict[str, int] = {}
    for e in ents:
        cls_size[e["class_label"]] = cls_size.get(e["class_label"], 0) + 1
    label_roots: dict[str, list[int]] = {}
    for i, e in enumerate(ents):
        label_roots.setdefault(normalize_label(e["label"]), []).append(i)
    for _nl, idxs in label_roots.items():
        roots: list[int] = []
        seen_roots: set[int] = set()
        for i in idxs:
            r = find(i)  # L1 已把同类同名并到同根，收集簇代表
            if r not in seen_roots:
                seen_roots.add(r)
                roots.append(r)
        if len(roots) < 2:
            continue  # 单类内 L1 已处理
        is_codeish = bool(_codeish.match(_nl))
        # 多数类规范选取：类实例数多者为 canonical（多数类统一），并列取小 id
        roots.sort(key=lambda r: (-cls_size.get(ents[r]["class_label"], 0),
                                  ents[r]["id"] or 0))
        base = roots[0]
        for r in roots[1:]:
            union_to(base, r, 1.0 if is_codeish else 0.99,
                     "codeish" if is_codeish else "crossclass")

    # L2/L3：组内候选对
    vector_pairs: list[tuple[int, int]] = []  # (i, j) 待向量判定
    if embeddings_fn is not None and blocking == "pinyin" and max_vector_pairs > 0:
        # 原先生成全部同类组合再排序截断。按原下标字典序直接生成前 K 个合法对。
        from bisect import bisect_right

        codes = [_is_code_like(e["label"]) for e in ents]
        names = [normalize_label(e["label"]) for e in ents]
        shapes = [re.sub(r"\d+", "#", name) for name in names]
        indices, noncodes = {}, {}
        for i, e in enumerate(ents):
            cls = e["class_label"]
            indices.setdefault(cls, []).append(i)
            if not codes[i]:
                noncodes.setdefault(cls, []).append(i)
        for i, e in enumerate(ents):
            if len(vector_pairs) >= max_vector_pairs:
                break
            bucket = (noncodes if codes[i] else indices).get(e["class_label"], [])
            for pos in range(bisect_right(bucket, i), len(bucket)):
                j = bucket[pos]
                if names[i] and names[j] and names[i] != names[j] and shapes[i] == shapes[j]:
                    continue
                if find(i) != find(j):
                    vector_pairs.append((i, j))
                    if len(vector_pairs) >= max_vector_pairs:
                        break

    for members in by_class.values():
        if len(members) < 2 or blocking != "pinyin" or embeddings_fn is not None:
            continue
        # blocking 桶：全拼键 + 首字母键 + 音节键（防"星辰1号/星辰一号"这类接续差异漏配）
        buckets: dict[str, list[int]] = {}
        from pypinyin import lazy_pinyin

        coded = {index_of[id(e)] for e in members if _is_code_like(e["label"])}
        spellings = {}
        if len(coded) == len(members):
            continue
        shapes = {index_of[id(e)]: re.sub(r"\d+", "#", normalize_label(e["label"])) for e in members}
        for e in members:
            i = index_of[id(e)]
            spellings[i] = pinyin_keys(e["label"])
            keys = list(spellings[i] or [normalize_label(e["label"])[:1]])
            keys += [s for s in lazy_pinyin(e["label"],
                                            errors=lambda x: [x.lower()]) if s]
            for k in set(keys):
                buckets.setdefault(k, []).append(i)
        seen_pairs: set[tuple[int, int]] = set()
        for bucket in buckets.values():
            if len(bucket) < 2 or all(shapes[i] == shapes[bucket[0]] for i in bucket):
                continue
            from bisect import bisect_right
            ordinary = [i for i in bucket if i not in coded]
            for x, i in enumerate(bucket):
                targets = ordinary if i in coded else bucket
                start = bisect_right(ordinary, i) if i in coded else x + 1
                for y in range(start, len(targets)):
                    j = targets[y]
                    if shapes[i] == shapes[j] or find(i) == find(j):
                        continue
                    pair = (min(i, j), max(i, j))
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    # Numeric-only variants and code pairs were excluded by the bucket indexes.
                    sim = _key_similarity(spellings[i], spellings[j])
                    if sim is None:
                        continue
                    if embeddings_fn is not None:
                        vector_pairs.append(pair)  # 交给 L3 终判
                    elif sim >= review_threshold:
                        union(i, j, sim, "pinyin")  # <review_threshold 的直接放行（不成簇）

    # L3：向量余弦终判（候选对去重后批量嵌入）
    if embeddings_fn is not None and vector_pairs:
        uniq_pairs = sorted(set(vector_pairs))[:max_vector_pairs]
        texts = {i: _embed_text(ents[i]) for pair in uniq_pairs for i in pair}
        def embed_unique(values):
            unique = list(dict.fromkeys(values))
            vectors = embeddings_fn(unique)
            if len(vectors) != len(unique):
                raise ValueError("向量服务返回数量不完整")
            return dict(zip(unique, vectors))

        vectors = embed_unique(texts.values())
        vec_by_text = {i: vectors[text] for i, text in texts.items()}
        # 标签独立嵌入（366 根治）：展开行实体的 props 是整行单元格值，同一模板
        # 表格（各 Sheet 列结构相同）不同主体的 props 余弦可达 0.93（合同签订/
        # 贷款申请 实测，纯标签仅 0.66）——props 把标签差异淹没导致跨流程误并。
        # 自动合并必须标签自身也过 auto 线；标签不过线时压回 review 区间转人工/AI 复核
        _pair_idx = sorted({k for pair in uniq_pairs for k in pair})
        missing = [ents[i]["label"] for i in _pair_idx if ents[i]["label"] not in vectors]
        if missing:
            vectors.update(embed_unique(missing))
        lvec = {i: vectors[ents[i]["label"]] for i in _pair_idx}
        for i, j in uniq_pairs:
            sim = _cosine(vec_by_text[i], vec_by_text[j])
            if sim >= review_threshold:
                if sim >= auto_threshold:
                    lsim = _cosine(lvec[i], lvec[j])
                    if lsim < auto_threshold:
                        # props 抬高的伪相似：降为待复核（sim 压到 auto 线下，
                        # 簇聚合按 max(event) 定 needs_review）
                        sim = round(auto_threshold - 0.01, 4)
                    elif _label_shape_ratio(ents[i]["label"], ents[j]["label"]) < 0.98:
                        # 标签只是"像"（共享长前缀/后缀，中间语义不同）：
                        # 向量易高估，压回复核区，不自动合并
                        sim = round(auto_threshold - 0.01, 4)
                union(i, j, sim, "vector")  # <0.60 放行

    # 输出簇：根 → 成员；相似度/层取该簇 union 事件的最大值
    groups: dict[int, list[int]] = {}
    for i in range(len(ents)):
        groups.setdefault(find(i), []).append(i)
    # Union is complete. Index once by the final root, preserving event order
    # (ties retain the first layer). Avoid two global scans per cluster.
    from app.adapters.shared_paths import conflicting_keys

    events_by_root = {}
    for event in events:
        events_by_root.setdefault(find(event[0]), []).append(event)
    clusters: list[DuplicateCluster] = []
    for root, members in groups.items():
        if len(members) < 2:
            continue
        cluster_events = events_by_root.get(root, [])
        direct = {}
        best_sim, best_layer = 0.0, "normalized"
        for i, j, sim, layer in cluster_events:
            if sim > best_sim:
                best_sim, best_layer = sim, layer
            if root == i or root == j:
                other = j if root == i else i
                direct[other] = max(sim, direct.get(other, 0.0))
        if best_sim <= 0.0:  # 簇必有 union 事件；防御缺省回 L1
            best_sim, best_layer = 1.0, "normalized"
        # 自动合并安全闸（2026-12-03 实测：单链接聚类会把 A~B~C 串成一大簇，
        # 最大相似度却按 A~B 计算 → 组内语义不同的成员被自动并掉）。要求：
        # ① 簇内所有 vector 边 ≥auto；② 每个成员与 canonical 有直接边且 ≥auto
        # （或与 canonical 归一化同名）。不满足则整簇转 AI/人工复核。
        _vector_edges = [(i, j, sim_) for i, j, sim_, layer_ in cluster_events
                         if layer_ == "vector"]
        _safe = not any(sim_ < auto_threshold for _i, _j, sim_ in _vector_edges)
        if _safe:
            for m in members:
                if m == root:
                    continue
                if normalize_label(ents[m]["label"]) == normalize_label(ents[root]["label"]):
                    continue
                _direct = direct.get(m, 0.0)
                if _direct < auto_threshold:
                    _safe = False
                    break
        if _safe and conflicting_keys(ents[i]["props"] for i in members):
            _safe = False
        cluster = DuplicateCluster(
            canonical_label=ents[root]["label"],
            class_label=ents[root]["class_label"],
            member_labels=[ents[i]["label"] for i in members],
            member_ids=[ents[i]["id"] for i in members if ents[i]["id"] is not None],
            canonical_id=ents[root]["id"],
            similarity=round(best_sim, 4),
            layer=best_layer,
            # 拼音层证据弱（长名共享前/后缀即可过 JW/leva 阈值：2026-11-03 项目 238 实测
        # 「零售管理域/财务管理域/风险管理域」等 60 个不同实体被误并）——一律转人工，
        # 自动合并只认 L1 归一化同名、L1.5 编码形精确同名、L3 向量 ≥auto 三条硬证据
        needs_review=(not _safe) or best_layer in ("pinyin", "crossclass"),
        )
        clusters.append(cluster)
    clusters.sort(key=lambda c: (-c.similarity, c.canonical_label))
    return clusters


def merge_entities(canonical_id: int, duplicate_ids: list[int],
                   property_strategy: str = "keep_most_complete",
                   db: Optional[Session] = None) -> MergeResult:
    """合并执行（04 §5）：canonical 保留 + 属性合并 + 关系迁移去重 + 溯源保留 + 可逆登记。

    行表操作（S1 期以行表为消解事实源；blob 投影 M4 收敛）。
    被合并实体 status=merged、canonical_id 指向 canonical；
    指向被合并实体的 relation 全部改指 canonical（同 (s,p,o) 去重）；
    provenance_records.target_id 改指 canonical（保留各来源记录）；
    合并历史写 review_items(entity_merge, status=approved, result_ref) 可逆。
    """
    if db is None:
        from app.infrastructure.database import SessionLocal

        db = SessionLocal()
        own = True
    else:
        own = False
    try:
        from app.infrastructure.database import Entity, ProvenanceRecord, Relation, ReviewItem

        canonical = db.query(Entity).filter(Entity.id == canonical_id).first()
        if canonical is None:
            raise ValueError(f"canonical 实体不存在: {canonical_id}")
        dupes = db.query(Entity).filter(
            Entity.id.in_([i for i in duplicate_ids if i != canonical_id])).all()
        if not dupes:
            return MergeResult(canonical_id=canonical_id)

        # 属性合并（keep_most_complete：canonical 为底，缺失键由成员补齐）
        merged_props = dict(canonical.props or {})
        for d in dupes:
            for k, v in (d.props or {}).items():
                if k not in merged_props or merged_props[k] in (None, ""):
                    merged_props[k] = v
        if property_strategy == "keep_first":
            merged_props = dict(dupes[-1].props or {}) or dict(canonical.props or {})
        canonical.props = merged_props
        # 别名收集：被合并实体的原 label 进入 canonical 别名（消解可逆的关键）
        aliases = list(canonical.aliases or [])
        for d in dupes:
            if d.label != canonical.label and d.label not in aliases:
                aliases.append(d.label)
        canonical.aliases = aliases[:64]

        merged_ids = []
        merged_labels: list[str] = []
        relations_migrated = 0
        seen_edges: set[tuple[int, str, int]] = {
            (r.subject_id, r.predicate, r.object_id)
            for r in db.query(Relation).filter(
                (Relation.subject_id == canonical_id) | (Relation.object_id == canonical_id)).all()}
        for d in dupes:
            d_id = d.id
            # 关系迁移：改指 canonical + 去重
            for r in db.query(Relation).filter(Relation.subject_id == d_id).all():
                key = (canonical_id, r.predicate, r.object_id)
                if key in seen_edges:
                    db.delete(r)
                else:
                    r.subject_id = canonical_id
                    seen_edges.add(key)
                    relations_migrated += 1
            for r in db.query(Relation).filter(Relation.object_id == d_id).all():
                key = (r.subject_id, r.predicate, canonical_id)
                if key in seen_edges:
                    db.delete(r)
                else:
                    r.object_id = canonical_id
                    seen_edges.add(key)
                    relations_migrated += 1
            # 溯源保留（改指 canonical，各来源记录保留）
            db.query(ProvenanceRecord).filter(
                ProvenanceRecord.target_type == "entity",
                ProvenanceRecord.target_id == d_id,
            ).update({"target_id": canonical_id}, synchronize_session=False)
            d.status = "merged"
            d.canonical_id = canonical_id
            merged_ids.append(d_id)
            merged_labels.append(str(d.label or ""))

        # 可逆登记（审核队列留痕，状态直接 approved——合并不需要人再裁决）
        db.add(ReviewItem(
            project_id=canonical.project_id,
            item_type="entity_merge",
            payload={"canonical_id": canonical_id, "merged_ids": merged_ids,
                     "merged_labels": merged_labels,
                     "canonical_label": canonical.label,
                     "strategy": property_strategy},
            reason="自动/手动合并留痕（可逆拆分依据）",
            status="approved",
            suggested_action={"action": "split"},
            result_ref={"canonical_id": canonical_id, "merged_ids": merged_ids},
        ))
        db.commit()
        return MergeResult(canonical_id=canonical_id, merged_ids=merged_ids,
                           relations_migrated=relations_migrated,
                           provenance_preserved=True)
    except Exception:
        db.rollback()
        raise
    finally:
        if own:
            db.close()


def split_entities(canonical_id: int, split_ids: list[int],
                   db: Optional[Session] = None) -> bool:
    """拆分误合并（04 §5 可逆）：成员恢复 auto、canonical_id 清空。

    关系不自动迁回（拆分后由下次消解/画布修订处理），合并留痕 review_item 保留原历史。
    """
    if db is None:
        from app.infrastructure.database import SessionLocal

        db = SessionLocal()
        own = True
    else:
        own = False
    try:
        from app.infrastructure.database import Entity

        rows = db.query(Entity).filter(
            Entity.id.in_([i for i in split_ids if i != canonical_id]),
            Entity.canonical_id == canonical_id).all()
        for r in rows:
            r.status = "auto"
            r.canonical_id = None
        db.commit()
        return len(rows) > 0
    except Exception:
        db.rollback()
        raise
    finally:
        if own:
            db.close()


__all__ = [
    "AUTO_MERGE_THRESHOLD", "MANUAL_REVIEW_THRESHOLD",
    "DuplicateCluster", "MergeResult", "normalize_label", "pinyin_keys",
    "jaro_winkler", "levenshtein", "detect_duplicates", "merge_entities", "split_entities",
]
