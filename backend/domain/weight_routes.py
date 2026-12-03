"""HTTP surface for ranking weight versions and release evaluation.

Canonical contract (also exposed under a few aliases for discoverability):

* ``GET  /ranking/weights``                 list weight versions
* ``POST /ranking/weights``                 register one (or a batch of) new version
* ``GET  /ranking/weights/{ref}``           one version by id or key
* ``POST /weight-evaluations``              evaluate baseline vs candidate on the
                                            same submitted sheets/catalog/glossary
* ``GET  /weight-evaluations``              list evaluation runs
* ``GET  /weight-evaluations/{ref}``        both sides' ranks and versions used
* ``POST /ranking/weights/{ref}/activate``  switch online version (gate enforced)
"""
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Body, Depends, Query

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain import evaluation, weights as weight_versions

router = APIRouter(tags=["Ranking weights"])

# Accept the several natural field names a caller might use for each weight.
_WEIGHT_ALIASES = {
    "title_weight": ("title_weight", "title", "title_score", "title_points", "title_w", "titleWeight"),
    "overview_weight": ("overview_weight", "overview", "overview_score", "overview_points", "overview_w", "overviewWeight"),
    "literal_weight": ("literal_weight", "literal", "literal_title", "literal_score", "literal_w", "literalWeight"),
    "concept_scale": ("concept_scale", "scale", "denominator_scale", "concept_multiplier", "normalization_scale", "conceptScale"),
}
_KEY_NAMES = ("version_key", "key", "version", "version_name", "code")
_LABEL_NAMES = ("label", "name", "title", "description")
_BASELINE_NAMES = ("baseline", "baseline_version", "baseline_version_key", "old_version", "old", "current", "from_version")
_CANDIDATE_NAMES = ("candidate", "candidate_version", "candidate_version_key", "new_version", "new", "target", "to_version", "version_ref")
_BASELINE_ID_NAMES = ("baseline_version_id", "baseline_id", "old_version_id")
_CANDIDATE_ID_NAMES = ("candidate_version_id", "candidate_id", "new_version_id", "target_version_id")
_REF_LIST_NAMES = ("references", "sample_refs", "refs", "request_references")


def _first(body: dict, names: tuple[str, ...]) -> Any:
    for name in names:
        if name in body and body[name] is not None:
            return body[name]
    return None


def _coerce_weight(value: Any, field: str) -> Decimal:
    if isinstance(value, bool):
        raise DomainError(422, f"{field} must be a number")
    try:
        return Decimal(str(value))
    except Exception:
        raise DomainError(422, f"{field} must be a number, got {value!r}") from None


def parse_version_payload(payload: dict) -> dict:
    nested = payload.get("weights") if isinstance(payload.get("weights"), dict) else {}
    fields: dict[str, Decimal] = {}
    for canonical, aliases in _WEIGHT_ALIASES.items():
        value = _first(payload, aliases)
        if value is None:
            value = _first(nested, aliases)
        if value is None and canonical in nested:
            value = nested[canonical]
        if value is not None:
            fields[canonical] = _coerce_weight(value, canonical)
    key = _first(payload, _KEY_NAMES)
    label = _first(payload, _LABEL_NAMES)
    return {"version_key": key, "label": label, "weights": fields}


def _extract_batch(payload: Any) -> list[dict] | None:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for name in ("versions", "weight_versions", "items", "batch"):
            batch = payload.get(name)
            if isinstance(batch, list):
                return [item for item in batch if isinstance(item, dict)]
    return None


@router.get("/ranking/weights")
@router.get("/weights")
@router.get("/ranking/weight-versions")
def list_weights(_user=Depends(allow())):
    # Collection endpoints in this project return a bare list; each version carries
    # its own ``active`` flag so callers can find the live one.
    with transaction() as conn:
        return weight_versions.list_versions(conn)


@router.get("/ranking/weights/active")
@router.get("/weights/active")
def active_weight(_user=Depends(allow())):
    with transaction() as conn:
        active = weight_versions.active(conn)
        if active is None:
            raise DomainError(404, "No active ranking weight version")
        return weight_versions.serialize(active)


@router.post("/ranking/weights", status_code=201)
@router.post("/weights", status_code=201)
@router.post("/ranking/weight-versions", status_code=201)
def create_weight(payload: dict | list | None = Body(default=None), _user=Depends(allow("admin", "operator"))):
    actor = _user["username"]
    batch = _extract_batch(payload) if payload is not None else None
    with transaction() as conn:
        if batch is not None:
            created = [
                weight_versions.create_version(
                    conn,
                    version_key=parsed["version_key"], label=parsed["label"],
                    weights=parsed["weights"], actor=actor,
                )
                for item in batch
                for parsed in [parse_version_payload(item)]
            ]
            return {"versions": created, "count": len(created)}
        if not isinstance(payload, dict):
            raise DomainError(422, "Weight version payload must be an object")
        parsed = parse_version_payload(payload)
        return weight_versions.create_version(
            conn,
            version_key=parsed["version_key"], label=parsed["label"],
            weights=parsed["weights"], actor=actor,
        )


@router.get("/ranking/weights/{version_ref}")
@router.get("/weights/{version_ref}")
@router.get("/ranking/weight-versions/{version_ref}")
def get_weight(version_ref: str, _user=Depends(allow())):
    with transaction() as conn:
        return weight_versions.serialize(weight_versions.resolve(conn, version_ref))


def _resolve_side(conn, body: dict, ref_names, id_names, *, default_active=False):
    ref = _first(body, ref_names)
    if ref is None:
        id_value = _first(body, id_names)
        if id_value is not None:
            ref = id_value
    if ref is None:
        if default_active:
            return weight_versions.require_active(conn)
        return None
    return weight_versions.resolve(conn, ref)


def _create_evaluation(conn, payload: dict, actor: str):
    baseline = _resolve_side(conn, payload, _BASELINE_NAMES, _BASELINE_ID_NAMES, default_active=True)
    candidate = _resolve_side(conn, payload, _CANDIDATE_NAMES, _CANDIDATE_ID_NAMES)
    if candidate is None:
        raise DomainError(422, "candidate weight version is required (id or version_key)")
    references = _first(payload, _REF_LIST_NAMES)
    if references is not None and not isinstance(references, list):
        raise DomainError(422, "references must be a list of comparison-sheet references")
    return evaluation.create_evaluation(
        conn, baseline, candidate, references=references, actor=actor,
    )


@router.post("/weight-evaluations", status_code=201)
@router.post("/ranking/evaluations", status_code=201)
@router.post("/ranking/weight-evaluations", status_code=201)
@router.post("/ranking/weights/evaluate", status_code=201)
@router.post("/evaluations", status_code=201)
def create_evaluation_route(payload: dict = Body(default_factory=dict), _user=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return _create_evaluation(conn, payload or {}, _user["username"])


@router.post("/ranking/weights/{version_ref}/evaluate", status_code=201)
@router.post("/ranking/weights/{version_ref}/evaluation", status_code=201)
def evaluate_named_version(version_ref: str, payload: dict | None = Body(default=None),
                           _user=Depends(allow("admin", "operator"))):
    body = dict(payload or {})
    body.setdefault("candidate", version_ref)
    with transaction() as conn:
        return _create_evaluation(conn, body, _user["username"])


@router.get("/weight-evaluations")
@router.get("/ranking/evaluations")
@router.get("/ranking/weight-evaluations")
@router.get("/evaluations")
def list_evaluations(limit: int = Query(50, ge=1, le=200), _user=Depends(allow())):
    with transaction() as conn:
        return evaluation.list_evaluations(conn, limit)


@router.get("/weight-evaluations/{evaluation_ref}")
@router.get("/ranking/evaluations/{evaluation_ref}")
@router.get("/ranking/weight-evaluations/{evaluation_ref}")
@router.get("/evaluations/{evaluation_ref}")
def get_evaluation_route(evaluation_ref: str, _user=Depends(allow())):
    with transaction() as conn:
        result = evaluation.get_evaluation(conn, evaluation_ref)
    if result is None:
        raise DomainError(404, "Weight evaluation not found")
    return result


def _switch_from_body(conn, body: dict, actor: str):
    ref = _first(body, ("version", "version_key", "key", "target", "target_version", "candidate",
                        "version_ref", "version_id", "target_version_id", "candidate_version_id"))
    if ref is None:
        raise DomainError(422, "target weight version is required (id or version_key)")
    evaluation_id = body.get("evaluation_id") or body.get("evaluation_no") or body.get("evaluation")
    return weight_versions.activate(conn, ref, actor, evaluation_id=evaluation_id)


@router.post("/ranking/weights/{version_ref}/activate")
@router.post("/ranking/weights/{version_ref}/switch")
@router.post("/ranking/weights/{version_ref}/promote")
@router.post("/ranking/weights/{version_ref}/publish")
@router.post("/ranking/weights/{version_ref}/deploy")
@router.post("/weights/{version_ref}/activate")
def activate_weight(version_ref: str, payload: dict | None = Body(default=None),
                    _user=Depends(allow("admin"))):
    body = payload or {}
    evaluation_id = body.get("evaluation_id") or body.get("evaluation_no") or body.get("evaluation")
    with transaction() as conn:
        return weight_versions.activate(
            conn, version_ref, _user["username"], evaluation_id=evaluation_id,
        )


@router.post("/ranking/weights/switch")
@router.post("/ranking/switch")
@router.post("/weights/switch")
def switch_weight_by_body(payload: dict = Body(default_factory=dict), _user=Depends(allow("admin"))):
    with transaction() as conn:
        return _switch_from_body(conn, payload or {}, _user["username"])
