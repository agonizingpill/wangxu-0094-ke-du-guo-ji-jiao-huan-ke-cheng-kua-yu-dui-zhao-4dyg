"""Offline evaluation of ranking weight versions against submitted sheets.

The sample is every ``submitted`` equivalency request whose coordinator selected
a course. Baseline and candidate are scored with the *same* brief rows, the
*same* catalog rows and the *same* approved glossary rows loaded once per run.
For every sheet we compare the selected course's 1-based rank inside the
eligible candidates of each side. The candidate is rejected when it misses the
selected course or moves it to a worse rank; a run with no samples is rejected
too, so an empty batch can never be promoted.
"""
import hashlib
import json
import uuid

from domain import catalog, glossary, ranking, weights as weight_versions


def _digest(rows, columns) -> str:
    payload = [
        {column: (str(row[column]) if hasattr(row[column], "isoformat") else row[column])
         for column in columns}
        for row in rows
    ]
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def catalog_digest(conn) -> str:
    rows = catalog.list_courses(conn)
    return _digest(rows, [
        "code", "title", "overview", "locale", "credits", "semester", "campus", "exchange_open",
    ])


def glossary_digest(conn) -> str:
    rows = glossary.approved(conn)
    return _digest(rows, ["concept", "locale", "phrase"])


def sample_briefs(conn, references=None):
    if references:
        wanted = {str(ref) for ref in references}
        rows = conn.execute(
            "SELECT * FROM equivalency_request "
            "WHERE state='submitted' AND selected_course IS NOT NULL ORDER BY id"
        ).fetchall()
        return [row for row in rows if row["reference"] in wanted]
    return conn.execute(
        "SELECT * FROM equivalency_request "
        "WHERE state='submitted' AND selected_course IS NOT NULL ORDER BY id"
    ).fetchall()


def classify(baseline_rank, candidate_rank) -> str:
    if candidate_rank is None:
        return "missed"
    if baseline_rank is None:
        # Both sides share catalog/eligibility; this only happens on drifted data.
        return "unchanged"
    if candidate_rank > baseline_rank:
        return "dropped"
    if candidate_rank < baseline_rank:
        return "improved"
    return "unchanged"


def evaluate_sheet(brief, courses, aliases, baseline_version, candidate_version):
    """Pure-ish core: score one sheet under both versions with shared inputs."""
    baseline_matches = ranking.score(
        brief, courses, aliases, weight_versions.snapshot(baseline_version)
    )
    candidate_matches = ranking.score(
        brief, courses, aliases, weight_versions.snapshot(candidate_version)
    )
    selected = brief["selected_course"]
    base_rank, base_score, base_eligible = ranking.eligible_rank(baseline_matches, selected)
    cand_rank, cand_score, cand_eligible = ranking.eligible_rank(candidate_matches, selected)
    outcome = classify(base_rank, cand_rank)
    return {
        "request_id": brief["id"],
        "reference": brief["reference"],
        "selected_course": selected,
        "baseline_rank": base_rank,
        "candidate_rank": cand_rank,
        "baseline_score": base_score,
        "candidate_score": cand_score,
        "baseline_eligible_count": base_eligible,
        "candidate_eligible_count": cand_eligible,
        "outcome": outcome,
    }


def create_evaluation(conn, baseline_version, candidate_version, *, references=None, actor=None):
    briefs = sample_briefs(conn, references)
    catalog_rows = catalog.list_courses(conn)
    alias_rows = glossary.approved(conn)
    c_digest = _digest(catalog_rows, [
        "code", "title", "overview", "locale", "credits", "semester", "campus", "exchange_open",
    ])
    g_digest = _digest(alias_rows, ["concept", "locale", "phrase"])

    evaluation_no = "EV-" + uuid.uuid4().hex[:16].upper()
    rows = [
        evaluate_sheet(brief, catalog_rows, alias_rows, baseline_version, candidate_version)
        for brief in briefs
    ]

    missed = [row for row in rows if row["outcome"] == "missed"]
    dropped = [row for row in rows if row["outcome"] == "dropped"]
    improved = [row for row in rows if row["outcome"] == "improved"]
    unchanged = [row for row in rows if row["outcome"] == "unchanged"]

    reasons = []
    if not rows:
        reasons.append("no_submitted_samples: 没有已交对照单（教务选定课程）样本，禁止放行")
    for row in missed:
        reasons.append(
            f"{row['reference']} 选中课 {row['selected_course']} 在新版合格候选中消失（漏掉）"
        )
    for row in dropped:
        reasons.append(
            f"{row['reference']} 选中课 {row['selected_course']} 名次 "
            f"{row['baseline_rank']} -> {row['candidate_rank']}（掉名次）"
        )

    verdict = "passed" if rows and not missed and not dropped else "rejected"

    evaluation = conn.execute(
        "INSERT INTO weight_evaluation "
        "(evaluation_no,baseline_version_id,candidate_version_id,sample_count,sample_refs,"
        "catalog_digest,glossary_digest,verdict,missed_count,dropped_count,improved_count,"
        "unchanged_count,reasons,created_by) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (
            evaluation_no, baseline_version["id"], candidate_version["id"], len(rows),
            json.dumps([row["reference"] for row in rows], ensure_ascii=False),
            c_digest, g_digest, verdict,
            len(missed), len(dropped), len(improved), len(unchanged),
            json.dumps(reasons, ensure_ascii=False), actor,
        ),
    ).fetchone()
    evaluation_id = evaluation["id"]

    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO weight_evaluation_row "
            "(evaluation_id,request_id,reference,selected_course,baseline_rank,candidate_rank,"
            "baseline_score,candidate_score,baseline_eligible_count,candidate_eligible_count,"
            "outcome,detail) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            [
                (
                    evaluation_id, row["request_id"], row["reference"], row["selected_course"],
                    row["baseline_rank"], row["candidate_rank"], row["baseline_score"],
                    row["candidate_score"], row["baseline_eligible_count"],
                    row["candidate_eligible_count"], row["outcome"],
                    json.dumps({
                        "baseline_score": str(row["baseline_score"]) if row["baseline_score"] is not None else None,
                        "candidate_score": str(row["candidate_score"]) if row["candidate_score"] is not None else None,
                    }, ensure_ascii=False),
                )
                for row in rows
            ],
        )
    return get_evaluation(conn, evaluation_id)


def _version_brief(conn, version_id):
    row = conn.execute(
        "SELECT id,version_key,label,title_weight,overview_weight,literal_weight,concept_scale,"
        "status,activated_at FROM ranking_weight_version WHERE id=%s",
        (version_id,),
    ).fetchone()
    return weight_versions.serialize(row) if row else None


def get_evaluation(conn, evaluation_ref):
    if isinstance(evaluation_ref, int) or (isinstance(evaluation_ref, str) and evaluation_ref.isdigit()):
        row = conn.execute(
            "SELECT * FROM weight_evaluation WHERE id=%s", (int(evaluation_ref),),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM weight_evaluation WHERE evaluation_no=%s", (str(evaluation_ref),),
        ).fetchone()
    if row is None:
        return None
    detail = dict(row)
    detail["sample_refs"] = row["sample_refs"] if isinstance(row["sample_refs"], list) else json.loads(row["sample_refs"] or "[]")
    detail["reasons"] = row["reasons"] if isinstance(row["reasons"], list) else json.loads(row["reasons"] or "[]")
    detail["baseline_version"] = _version_brief(conn, row["baseline_version_id"])
    detail["candidate_version"] = _version_brief(conn, row["candidate_version_id"])
    # Convenience aliases for callers that think in terms of old/new weights.
    detail["old_version"] = detail["baseline_version"]
    detail["new_version"] = detail["candidate_version"]
    raw_rows = conn.execute(
        "SELECT reference,selected_course,baseline_rank,candidate_rank,baseline_score,candidate_score,"
        "baseline_eligible_count,candidate_eligible_count,outcome "
        "FROM weight_evaluation_row WHERE evaluation_id=%s ORDER BY id",
        (row["id"],),
    ).fetchall()
    detail["rows"] = [
        {
            **dict(item),
            "old_rank": item["baseline_rank"],
            "new_rank": item["candidate_rank"],
            "old_score": item["baseline_score"],
            "new_score": item["candidate_score"],
        }
        for item in raw_rows
    ]
    return detail


def list_evaluations(conn, limit=50):
    rows = conn.execute(
        "SELECT id,evaluation_no,baseline_version_id,candidate_version_id,sample_count,"
        "catalog_digest,glossary_digest,verdict,missed_count,dropped_count,improved_count,"
        "unchanged_count,reasons,created_by,created_at "
        "FROM weight_evaluation ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["reasons"] = row["reasons"] if isinstance(row["reasons"], list) else json.loads(row["reasons"] or "[]")
        item["baseline_version"] = weight_versions.serialize(
            conn.execute("SELECT * FROM ranking_weight_version WHERE id=%s", (row["baseline_version_id"],)).fetchone()
        )
        item["candidate_version"] = weight_versions.serialize(
            conn.execute("SELECT * FROM ranking_weight_version WHERE id=%s", (row["candidate_version_id"],)).fetchone()
        )
        result.append(item)
    return result
