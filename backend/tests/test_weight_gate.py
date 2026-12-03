"""Pure-logic tests for weighted ranking and the release gate.

These run without Postgres/Redis: the evaluation core scores plain dict rows and
the gate classification is a pure function. End-to-end behaviour is exercised
separately against a real database.
"""
# ruff: noqa: E402
import os
import sys
from decimal import Decimal

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://test@localhost:5432/test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("PROJECT_ID", "wangxu-0094")
os.environ.setdefault("JWT_SECRET", "unit-test-jwt-secret-key-0123456789abcdef")

BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from domain import evaluation, seed as seed_data
from domain.ranking import eligible_rank, score
from domain.weight_routes import parse_version_payload


def _seed_inputs():
    aliases = [
        {"concept": concept, "locale": locale, "phrase": phrase}
        for concept, locale, phrase, status in seed_data.ALIASES
        if status == "approved"
    ]
    columns = ("code", "title", "overview", "locale", "credits", "semester", "campus", "exchange_open")
    courses = [dict(zip(columns, course)) for course in seed_data.COURSES]
    brief = {
        "reference": "EX-27", "home_course": "流域水文", "search_text": "水文 模拟",
        "locale": "zh", "semester": "autumn", "minimum_credits": Decimal("5"),
    }
    return brief, courses, aliases


def _version(**overrides):
    row = {
        "id": 1, "version_key": "legacy-3-1",
        "title_weight": Decimal("3"), "overview_weight": Decimal("1"),
        "literal_weight": Decimal("1"), "concept_scale": Decimal("3"),
    }
    row.update(overrides)
    return row


def test_legacy_scheme_keeps_seed_fr208_at_top_of_eligible():
    brief, courses, aliases = _seed_inputs()
    matches = score(brief, courses, aliases)
    codes = [row["course_code"] for row in matches]
    assert codes[0] == "FR-208"  # only eligible course for EX-27
    rank, value, eligible_count = eligible_rank(matches, "FR-208")
    assert (rank, eligible_count) == (1, 1)
    assert value == Decimal("1.000")
    fr208 = next(row for row in matches if row["course_code"] == "FR-208")
    assert fr208["score"] == Decimal("1.000")
    # Legacy evidence weights stay plain ints, preserving the old JSON shape.
    assert fr208["evidence"]["HYDRO"]["weight"] == 3
    assert isinstance(fr208["evidence"]["HYDRO"]["weight"], int)
    by_code = {row["course_code"]: row for row in matches}
    assert by_code["EN-108"]["exclusions"] == ["insufficient_credits"]
    assert by_code["EN-311"]["exclusions"] == ["semester_mismatch"]
    assert by_code["FR-312"]["exclusions"] == ["exchange_closed"]


def test_explicit_legacy_weights_match_default_scoring():
    brief, courses, aliases = _seed_inputs()
    default = score(brief, courses, aliases)
    explicit = score(brief, courses, aliases, {
        "title_weight": 3, "overview_weight": 1, "literal_weight": 1, "concept_scale": 3,
    })
    assert [(r["course_code"], str(r["score"])) for r in default] == \
           [(r["course_code"], str(r["score"])) for r in explicit]


def _swap_scenario():
    brief = {
        "id": 101, "reference": "T-SWAP", "search_text": "水文 模拟", "locale": "zh",
        "semester": "autumn", "minimum_credits": Decimal("5"),
        "selected_course": "ZH-T1",
    }
    aliases = [
        {"concept": "HYDRO", "locale": "zh", "phrase": "水文"},
        {"concept": "SIM", "locale": "zh", "phrase": "模拟"},
    ]
    # T hits both concepts in the title (title-heavy).
    title_course = {
        "code": "ZH-T1", "title": "水文与模拟综合", "overview": "课程简介不含关键词",
        "locale": "zh", "credits": 6, "semester": "autumn", "campus": "A", "exchange_open": True,
    }
    # O hits HYDRO in title and SIM only in the overview (overview-heavy).
    overview_course = {
        "code": "ZH-O1", "title": "水文课程", "overview": "本课程涵盖模拟建模实践",
        "locale": "zh", "credits": 6, "semester": "autumn", "campus": "A", "exchange_open": True,
    }
    return brief, [title_course, overview_course], aliases


def test_title_overview_rebalance_can_drop_selected_rank():
    brief, courses, aliases = _swap_scenario()
    baseline = _version()
    candidate = _version(
        id=2, version_key="swap-title1-overview3",
        title_weight=Decimal("1"), overview_weight=Decimal("3"),
    )
    row = evaluation.evaluate_sheet(brief, courses, aliases, baseline, candidate)
    assert row["baseline_rank"] == 1
    assert row["candidate_rank"] == 2
    assert row["outcome"] == "dropped"


def test_keeping_title_dominant_weights_passes():
    brief, courses, aliases = _swap_scenario()
    brief["selected_course"] = "ZH-T1"
    baseline = _version()
    candidate = _version(
        id=3, version_key="title-boost",
        title_weight=Decimal("5"), overview_weight=Decimal("1"),
    )
    row = evaluation.evaluate_sheet(brief, courses, aliases, baseline, candidate)
    assert row["baseline_rank"] == 1
    assert row["candidate_rank"] == 1
    assert row["outcome"] == "unchanged"


def test_zero_overview_weight_misses_overview_only_selected_course():
    brief = {
        "id": 102, "reference": "T-MISS", "search_text": "水文 模拟", "locale": "zh",
        "semester": "autumn", "minimum_credits": Decimal("5"),
        "selected_course": "ZH-M1",
    }
    aliases = [
        {"concept": "HYDRO", "locale": "zh", "phrase": "水文"},
        {"concept": "SIM", "locale": "zh", "phrase": "模拟"},
    ]
    missing_course = {
        "code": "ZH-M1", "title": "野外综合实践", "overview": "内容包括水文观测与模拟分析",
        "locale": "zh", "credits": 6, "semester": "autumn", "campus": "A", "exchange_open": True,
    }
    baseline = _version()
    candidate = _version(
        id=4, version_key="no-overview",
        title_weight=Decimal("3"), overview_weight=Decimal("0"),
    )
    row = evaluation.evaluate_sheet(brief, [missing_course], aliases, baseline, candidate)
    assert row["baseline_rank"] == 1
    assert row["candidate_rank"] is None
    assert row["outcome"] == "missed"


@pytest.mark.parametrize("base,cand,outcome", [
    (1, 2, "dropped"),
    (2, 1, "improved"),
    (1, 1, "unchanged"),
    (1, None, "missed"),
    (None, None, "missed"),
])
def test_classify_rules(base, cand, outcome):
    assert evaluation.classify(base, cand) == outcome


def test_parse_version_payload_accepts_alias_shapes():
    parsed = parse_version_payload({
        "key": "wv-a", "name": "标题加权",
        "weights": {"title": 5, "overview": 1},
    })
    assert parsed["version_key"] == "wv-a"
    assert parsed["label"] == "标题加权"
    assert parsed["weights"]["title_weight"] == Decimal("5")
    assert parsed["weights"]["overview_weight"] == Decimal("1")

    parsed2 = parse_version_payload({
        "version_key": "wv-b", "title_weight": "2.5", "overview_weight": 0.5,
        "literal_weight": 1, "concept_scale": 3,
    })
    assert parsed2["weights"]["title_weight"] == Decimal("2.5")
    assert parsed2["weights"]["overview_weight"] == Decimal("0.5")
