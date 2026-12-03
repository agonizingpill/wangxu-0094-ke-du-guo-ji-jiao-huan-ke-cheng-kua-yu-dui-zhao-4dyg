from psycopg.types.json import Jsonb


def save(conn, request_id, matches, weight_version_id=None):
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO course_match(request_id,course_code,rank,score,evidence,exclusions,"
            "weight_version_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            [
                (request_id, row["course_code"], rank, row["score"], Jsonb(row["evidence"]), row["exclusions"],
                 weight_version_id)
                for rank, row in enumerate(matches, 1)
            ],
        )


def sheet_weight_version(conn, request_id):
    return conn.execute(
        "SELECT v.id,v.version_key,v.label,v.status,v.title_weight,v.overview_weight,"
        "v.literal_weight,v.concept_scale "
        "FROM course_match m JOIN ranking_weight_version v ON v.id=m.weight_version_id "
        "WHERE m.request_id=%s LIMIT 1",
        (request_id,),
    ).fetchone()


def for_review(conn, request_id):
    return conn.execute(
        "SELECT m.course_code,m.rank,m.score,m.evidence,m.exclusions,c.title,c.locale,c.semester,c.credits "
        "FROM course_match m JOIN partner_course c ON c.code=m.course_code "
        "WHERE m.request_id=%s ORDER BY m.rank", (request_id,)
    ).fetchall()


def has_candidate(conn, request_id, code):
    return conn.execute(
        "SELECT 1 FROM course_match WHERE request_id=%s AND course_code=%s",
        (request_id, code),
    ).fetchone() is not None
