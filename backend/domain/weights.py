"""Ranking weight versions and the release switch gate.

A weight version is an immutable set of scoring weights once registered. Exactly
one version is ``active`` at a time; compare jobs pin the active version (and its
weights) into the job payload at queue time, so already-queued retrievals keep
using the weights they were queued with even after a switch.
"""
from decimal import Decimal

from core.errors import DomainError
from domain.ranking import WEIGHT_KEYS, json_number, normalize_weights

VERSION_FIELDS = (
    "id", "version_key", "label", "title_weight", "overview_weight",
    "literal_weight", "concept_scale", "status", "created_by",
    "created_at", "activated_at",
)


def serialize(row) -> dict:
    if row is None:
        return None
    data = dict(row)
    data["weights"] = {
        key: json_number(Decimal(str(row[key]))) for key in WEIGHT_KEYS
    }
    data["active"] = row["status"] == "active"
    return data


def snapshot(row) -> dict:
    """JSON-safe weights embedded into a queued job's payload."""
    return {key: json_number(Decimal(str(row[key]))) for key in WEIGHT_KEYS}


def validate_weights(weights: dict) -> dict:
    """Normalize and range-check a partial/full weight mapping."""
    resolved = normalize_weights(weights)
    bounds = {
        "title_weight": (Decimal("0"), Decimal("999"), True),
        "concept_scale": (Decimal("0"), Decimal("999"), True),
        "overview_weight": (Decimal("0"), Decimal("999"), False),
        "literal_weight": (Decimal("0"), Decimal("999"), False),
    }
    for key, (low, high, strict_low) in bounds.items():
        value = resolved[key]
        if not value.is_finite() or value < low or value > high or (strict_low and value == low):
            raise DomainError(422, f"{key} must be within ({low}, {high}]" if strict_low
                               else f"{key} must be within [{low}, {high}]")
    return resolved


def resolve(conn, ref):
    """Resolve a version by numeric id or by ``version_key``."""
    if ref is None:
        return None
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        row = conn.execute(
            f"SELECT {', '.join(VERSION_FIELDS)} FROM ranking_weight_version WHERE id=%s",
            (int(ref),),
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT {', '.join(VERSION_FIELDS)} FROM ranking_weight_version WHERE version_key=%s",
            (str(ref),),
        ).fetchone()
    if row is None:
        raise DomainError(404, f"Ranking weight version not found: {ref}")
    return row


def active(conn, *, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {', '.join(VERSION_FIELDS)} FROM ranking_weight_version "
        f"WHERE status='active'{suffix}"
    ).fetchone()


def require_active(conn):
    row = active(conn)
    if row is None:  # Migration always seeds legacy-3-1; defensive fallback.
        raise DomainError(409, "No active ranking weight version; run migrations")
    return row


def list_versions(conn):
    rows = conn.execute(
        f"SELECT {', '.join(VERSION_FIELDS)} FROM ranking_weight_version "
        "ORDER BY id"
    ).fetchall()
    return [serialize(row) for row in rows]


def create_version(conn, *, version_key, label, weights, actor):
    normalized = validate_weights(weights)
    if not version_key:
        import uuid
        version_key = "WV-" + uuid.uuid4().hex[:12].upper()
    version_key = str(version_key).strip()
    if len(version_key) > 64 or not all(
        ch.isalnum() or ch in "-_" for ch in version_key
    ) or not version_key[0].isalnum():
        raise DomainError(422, "Weight version key must be 1-64 letters, digits, '-' or '_'")
    label = (label or "").strip()[:120]
    try:
        row = conn.execute(
            "INSERT INTO ranking_weight_version "
            "(version_key,label,title_weight,overview_weight,literal_weight,concept_scale,status,created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,'candidate',%s) "
            "RETURNING " + ", ".join(VERSION_FIELDS),
            (
                version_key, label,
                normalized["title_weight"], normalized["overview_weight"],
                normalized["literal_weight"], normalized["concept_scale"],
                actor,
            ),
        ).fetchone()
    except Exception as exc:  # unique key collision surfaces as 409 via error handler
        from psycopg.errors import UniqueViolation
        if isinstance(exc, UniqueViolation):
            raise DomainError(409, f"Weight version key already exists: {version_key}") from None
        raise
    return serialize(row)


def latest_evaluation(conn, baseline_id, candidate_id):
    return conn.execute(
        "SELECT id, evaluation_no, verdict, reasons, sample_count, created_at "
        "FROM weight_evaluation WHERE baseline_version_id=%s AND candidate_version_id=%s "
        "ORDER BY id DESC LIMIT 1",
        (baseline_id, candidate_id),
    ).fetchone()


def activate(conn, ref, actor, *, evaluation_id=None):
    """Switch the active version after the release gate passes.

    The switch and the old-version retirement happen in one transaction; any
    refusal/error rolls the whole change back so the previous active version
    stays in service.
    """
    target = resolve(conn, ref)
    current = active(conn, lock=True)

    if current is not None and current["id"] == target["id"]:
        return {
            "switched": False,
            "active": serialize(target),
            "previous": serialize(current),
            "evaluation": None,
            "message": "Version is already active",
        }

    baseline_id = current["id"] if current is not None else target["id"]
    evaluation = None
    if evaluation_id is not None:
        if isinstance(evaluation_id, int) or str(evaluation_id).isdigit():
            evaluation = conn.execute(
                "SELECT id, evaluation_no, baseline_version_id, candidate_version_id, verdict, reasons "
                "FROM weight_evaluation WHERE id=%s", (int(evaluation_id),),
            ).fetchone()
        else:
            evaluation = conn.execute(
                "SELECT id, evaluation_no, baseline_version_id, candidate_version_id, verdict, reasons "
                "FROM weight_evaluation WHERE evaluation_no=%s", (str(evaluation_id),),
            ).fetchone()
        if evaluation is None:
            raise DomainError(404, "Weight evaluation not found")
        if evaluation["baseline_version_id"] != baseline_id or evaluation["candidate_version_id"] != target["id"]:
            raise DomainError(
                409,
                "Evaluation does not compare the current online version with this target; "
                "re-run the evaluation against the live version before switching",
            )
    else:
        evaluation = latest_evaluation(conn, baseline_id, target["id"])
        if evaluation is None:
            raise DomainError(
                409,
                f"No evaluation against the current online version "
                f"({current['version_key'] if current else 'none'}); run the weight evaluation first",
            )
        if evaluation["verdict"] != "passed":
            reasons = evaluation["reasons"] or []
            if isinstance(reasons, str):
                reasons = [reasons]
            raise DomainError(
                409,
                "Weight release gate failed: " + "; ".join(str(item) for item in reasons)
                if reasons else "Weight release gate failed",
            )

    if evaluation["verdict"] != "passed":
        reasons = evaluation["reasons"] or []
        raise DomainError(409, "Weight release gate failed: " + "; ".join(map(str, reasons)))

    previous_id = current["id"] if current is not None else None
    if current is not None:
        conn.execute("UPDATE ranking_weight_version SET status='retired' WHERE id=%s", (current["id"],))
    conn.execute(
        "UPDATE ranking_weight_version SET status='active', activated_at=now() WHERE id=%s",
        (target["id"],),
    )
    switch = conn.execute(
        "INSERT INTO ranking_weight_switch(target_version_id,previous_version_id,evaluation_id,actor) "
        "VALUES (%s,%s,%s,%s) RETURNING id,created_at",
        (target["id"], previous_id, evaluation["id"], actor),
    ).fetchone()
    fresh = active(conn)
    return {
        "switched": True,
        "active": serialize(fresh),
        "previous": serialize(current) if current is not None else None,
        "evaluation": {
            "id": evaluation["id"], "evaluation_no": evaluation["evaluation_no"],
            "verdict": evaluation["verdict"],
        },
        "switch": {"id": switch["id"], "created_at": switch["created_at"]},
    }
