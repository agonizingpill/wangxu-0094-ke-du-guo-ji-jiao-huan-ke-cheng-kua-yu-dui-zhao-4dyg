from core.errors import DomainError
from domain import briefs, catalog, glossary, match_sheet, ranking, weights as weight_versions


def run(conn, kind, payload):
    if kind != "compare_courses":
        raise DomainError(422, "Unknown course job")
    brief = briefs.find(conn, payload["reference"], lock=True)
    briefs.change_state(conn, brief, "queued", "review")

    # Weights are pinned into the payload when the compare request is enqueued,
    # so a switch made while the job is queued cannot change its ranking.
    weights = payload.get("weights")
    version_id = payload.get("weight_version_id")
    if weights is None and version_id is not None:
        version = weight_versions.resolve(conn, version_id)
        weights = weight_versions.snapshot(version)

    matches = ranking.score(brief, catalog.list_courses(conn), glossary.approved(conn), weights)
    match_sheet.save(conn, brief["id"], matches, weight_version_id=version_id)
    return {
        "reference": brief["reference"],
        "matches": len(matches),
        "eligible": sum(not match["exclusions"] for match in matches),
        "weight_version_id": version_id,
        "weight_version_key": payload.get("weight_version_key"),
    }
