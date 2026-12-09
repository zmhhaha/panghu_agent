"""Bounded pages and owner-scoped receipt lookup for the learning libraries."""
import unicodedata
from urllib.parse import parse_qs, urlencode


PAGE_ARGUMENTS = {'view', 'limit', 'offset', 'q', 'project_id', 'reference_id', 'analysis_id', 'request_id', 'mode'}


def parse_catalogue_query(query, *, video=False):
    import re
    from .animation_creation_http import _require as require
    allowed = PAGE_ARGUMENTS if video else PAGE_ARGUMENTS - {'mode', 'analysis_id'}
    try:
        values = parse_qs(query, strict_parsing=True, keep_blank_values=True,
                          encoding='utf-8', errors='strict', max_num_fields=len(PAGE_ARGUMENTS))
    except ValueError:
        require(False, 'learning_catalogue_query_invalid')
    require(set(values) <= allowed and all(len(value) == 1 for value in values.values()),
            'learning_catalogue_query_invalid')
    result = {key: value[0] for key, value in values.items()}
    for key in ('limit', 'offset'):
        if key in result:
            raw = result[key]
            require(raw.isascii() and raw.isdecimal() and len(raw) <= 9, 'learning_catalogue_query_invalid')
            result[key] = int(raw)
    require(_valid_page(result.get('limit', 15), result.get('offset', 0), result.get('q', '')),
            'learning_catalogue_query_invalid')
    for key in ('project_id', 'reference_id', 'analysis_id', 'request_id'):
        if key in result:
            require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', result[key]),
                    'learning_catalogue_query_invalid')
    return result


def catalogue_path(prefix, pagination):
    return prefix + '/catalog' + ('?' + urlencode(pagination) if pagination else '')


def _valid_page(limit, offset, query):
    return (type(limit) is int and 1 <= limit <= 40 and type(offset) is int and 0 <= offset <= 10**8
            and type(query) is str and len(query) <= 200 and all(ord(ch) >= 32 for ch in query))


def validate_catalogue_page(limit, offset, query):
    from .picture_learning_store import require
    require(_valid_page(limit, offset, query),
            'learning_catalogue_query_invalid')


def catalogue_text(value):
    return unicodedata.normalize('NFKC', value).casefold().strip() if isinstance(value, str) else ''


def register_catalogue_search(db):
    db.create_function('catalogue_text', 1, catalogue_text, deterministic=True)


def page_rows(db, query, params, *, limit, offset, order):
    total = db.execute(f'SELECT count(*) FROM ({query})', params).fetchone()[0]
    rows = db.execute(f'{query} ORDER BY {order} LIMIT ? OFFSET ?', (*params, limit, offset)).fetchall()
    return rows, total


def catalogue_request(db, prefix, owner, request_id):
    if request_id is None:
        return {}
    # Pending actions carry their parent project/reference as well. Constrain
    # the lookup to the signed-in owner and fall back to that parent in the caller.
    row = db.execute(f'SELECT kind,entity_id FROM {prefix}_requests '
                     'WHERE owner=? AND request_id=? ORDER BY rowid DESC LIMIT 1',
                     (owner, request_id)).fetchone()
    if row is None:
        return {}
    kind, identity = row
    if kind == 'reference':
        return dict(request_id=request_id, reference_id=identity)
    if kind == 'project':
        return dict(request_id=request_id, project_id=identity)
    if prefix == 'video' and kind.startswith('reference-analysis:'):
        row = db.execute("SELECT json_extract(document,'$.reference_id') FROM video_analyses WHERE owner=? AND id=?",
                         (owner, identity)).fetchone()
        return dict(request_id=request_id, reference_id=row[0], analysis_id=identity) if row else {}
    row = db.execute(f'SELECT project_id FROM {prefix}_experiments WHERE owner=? AND id=?',
                     (owner, identity)).fetchone()
    return dict(request_id=request_id, project_id=row[0]) if row else {}


def project_preview(db, prefix, owner, project_id, preferred, media_field, artifact_kind='picture'):
    row = db.execute(f"""
        SELECT json_extract(candidate.value, '$.id') AS candidate_id,
               json_extract(candidate.value, ?) AS artifact_id
        FROM {prefix}_experiments AS run, json_each(run.document, '$.candidates') AS candidate
        WHERE run.owner=? AND run.project_id=? AND json_extract(candidate.value, ?) IS NOT NULL
        ORDER BY (candidate_id IS ?) DESC, run.rowid DESC, candidate.key LIMIT 1
        """, (f'$.artifacts.{artifact_kind}.id', owner, project_id, f'$.{media_field}', preferred)).fetchone()
    return dict(id=row['candidate_id'], artifact_id=row['artifact_id']) if row and row['artifact_id'] else None
