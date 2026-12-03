from collections import defaultdict
from decimal import Decimal

from domain.catalog import exclusions
from domain.lexical import matched_concepts, occurs, units

# 上线前的固定口径：标题 3 分、简介 1 分、同语种标题字面命中 1 分，
# 归一化分母为“标题权重 × 查询概念数”（原代码直接写死 3）。
LEGACY_WEIGHTS = {
    "title_weight": Decimal("3"),
    "overview_weight": Decimal("1"),
    "literal_weight": Decimal("1"),
    "concept_scale": Decimal("3"),
}

WEIGHT_KEYS = ("title_weight", "overview_weight", "literal_weight", "concept_scale")


def as_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def json_number(value: Decimal):
    """Keep integral weights as ints so persisted evidence stays byte-for-byte familiar."""
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def normalize_weights(weights=None) -> dict:
    """Merge caller-supplied weights over the legacy defaults."""
    resolved = dict(LEGACY_WEIGHTS)
    if weights:
        for key in WEIGHT_KEYS:
            if key in weights and weights[key] is not None:
                resolved[key] = as_decimal(weights[key])
    return resolved


def score(brief, courses, approved_aliases, weights=None):
    """Rank matched courses for one brief.

    ``weights`` may carry any subset of :data:`WEIGHT_KEYS`; when omitted the
    historical 3/1/1/3 scheme is used, so existing sheets and jobs are unchanged.
    """
    weight_map = normalize_weights(weights)
    title_weight = weight_map["title_weight"]
    overview_weight = weight_map["overview_weight"]
    literal_weight = weight_map["literal_weight"]
    concept_scale = weight_map["concept_scale"]

    source_aliases = [entry for entry in approved_aliases if entry["locale"] == brief["locale"]]
    concepts = matched_concepts(brief["search_text"], source_aliases)
    by_locale = defaultdict(list)
    for alias in approved_aliases:
        if alias["concept"] in concepts:
            by_locale[alias["locale"]].append((alias["concept"], alias["phrase"], units(alias["phrase"])))

    matches = []
    for course in courses:
        title, overview = units(course["title"]), units(course["overview"])
        evidence = {}
        best_weight = {}
        for concept, label, phrase in by_locale[course["locale"]]:
            title_hit = occurs(title, phrase)
            if title_hit:
                weight = title_weight
                field = "title"
            elif occurs(overview, phrase):
                weight = overview_weight
                field = "overview"
            else:
                weight = Decimal(0)
                field = None
            if weight and (concept not in best_weight or weight > best_weight[concept]):
                best_weight[concept] = weight
                evidence[concept] = {
                    "source": concepts[concept], "translation": label,
                    "field": field, "weight": json_number(weight),
                }
        # Same-locale titles can also match exact words outside the glossary.
        literal_weight_hit = False
        if not evidence and course["locale"] == brief["locale"]:
            query = units(brief["search_text"])
            if occurs(title, query):
                literal_weight_hit = True
                evidence["literal"] = {
                    "source": brief["search_text"], "field": "title",
                    "weight": json_number(literal_weight),
                }
        if evidence:
            denominator = concept_scale * max(len(concepts), 1)
            total = sum(best_weight.values(), Decimal(0))
            if literal_weight_hit:
                total += literal_weight
            relevance = total / Decimal(denominator)
            matches.append({
                "course_code": course["code"], "score": relevance.quantize(Decimal("0.001")),
                "evidence": evidence, "exclusions": exclusions(course, brief),
            })
    return sorted(matches, key=lambda row: (bool(row["exclusions"]), -row["score"], row["course_code"]))


def eligible_order(matches):
    """Return matched courses that pass every admission rule, in ranking order."""
    return [row for row in matches if not row["exclusions"]]


def eligible_rank(matches, course_code):
    """1-based rank of ``course_code`` among eligible candidates.

    Returns ``(rank, score, eligible_count)`` with ``rank=None`` when the selected
    course is absent from the eligible list (the new version “漏掉选中课”).
    """
    eligible = eligible_order(matches)
    for rank, row in enumerate(eligible, 1):
        if row["course_code"] == course_code:
            return rank, row["score"], len(eligible)
    return None, None, len(eligible)
