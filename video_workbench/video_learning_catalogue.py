"""Indexed browsing summaries for video learning. Execution records remain authoritative."""
from __future__ import annotations

import json

from .learning_catalog_page import catalogue_request, page_rows, register_catalogue_search, validate_catalogue_page
from .picture_learning_store import identifier, require


def _first_frame(path):
    return f"""(SELECT json_object('sha',json_extract(f.value,'$.sha256'),
                                   'pts',json_extract(f.value,'$.actual_pts'))
                FROM json_each(s.document,'{path}') f
                WHERE json_type(f.value,'$.actual_pts') IN ('real','integer')
                  AND length(json_extract(f.value,'$.sha256'))=64
                  AND json_extract(f.value,'$.sha256') NOT GLOB '*[^a-f0-9]*'
                ORDER BY json_extract(f.value,'$.actual_pts'), f.key LIMIT 1)"""


_ANALYSIS_FIELDS = f"""
    s.reference_id, json_extract(s.document,'$.state') AS state,
    json_extract(s.document,'$.request_id') AS request_id,
    json_extract(s.document,'$.frozen.goal') AS goal,
    json_extract(s.document,'$.created_at') AS created_at,
    json_extract(s.document,'$.updated_at') AS updated_at,
    json_extract(s.document,'$.result.analysis.summary') AS summary,
    json_array_length(s.document,'$.result.analysis.candidate_segments') AS candidate_count,
    {_first_frame('$.observation.frames')} AS frame
"""

_RUN_FIELDS = f"""
    s.project_id, json_extract(s.document,'$.state') AS state,
    json_extract(s.document,'$.request_id') AS request_id,
    json_extract(s.document,'$.work_kind') AS work_kind, json_extract(s.document,'$.mode') AS mode,
    coalesce(json_extract(s.document,'$.frozen.start_seconds'),
             json_extract(s.document,'$.frozen.clip.start_seconds')) AS start_seconds,
    coalesce(json_extract(s.document,'$.frozen.end_seconds'),
             json_extract(s.document,'$.frozen.clip.end_seconds')) AS end_seconds,
    json_extract(s.document,'$.frozen.reference_sources[0].reference_id') AS source_ref,
    {_first_frame('$.frozen.reference_observation.frames')} AS frame,
    (SELECT json_group_array(json_object('id',json_extract(c.value,'$.id'),
                                         'poster',json_extract(c.value,'$.artifacts.poster.id')))
       FROM json_each(s.document,'$.candidates') c
      WHERE length(json_extract(c.value,'$.media_sha256'))>0
        AND json_extract(c.value,'$.artifacts.media.sha256')=json_extract(c.value,'$.media_sha256')
        AND json_array_length(c.value,'$.observation.frames')>0
        AND json_extract(c.value,'$.artifacts.poster.id') IS NOT NULL) AS posters
"""


def install_video_catalogue(db):
    """Backfill old rows and install their update triggers in the same transaction."""
    for source, table, fields, parent in (
        ('video_experiments', 'video_catalog_runs', _RUN_FIELDS, 'project_id'),
        ('video_analyses', 'video_catalog_analyses', _ANALYSIS_FIELDS, 'reference_id'),
    ):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        summary = f'SELECT s.rowid AS seq,s.owner,s.id,{fields} FROM {source} s'
        db.execute(f'CREATE TABLE {table} AS {summary}')
        db.execute(f'CREATE UNIQUE INDEX {table}_identity ON {table}(owner,id)')
        db.execute(f'CREATE INDEX {table}_parent ON {table}(owner,{parent},seq)')
        for event in ('insert', 'update'):
            db.execute(f"""CREATE TRIGGER {table}_{event} AFTER {event} ON {source} BEGIN
                INSERT OR REPLACE INTO {table} {summary} WHERE s.rowid=NEW.rowid; END""")
        db.execute(f"""CREATE TRIGGER {table}_delete AFTER DELETE ON {source} BEGIN
            DELETE FROM {table} WHERE owner=OLD.owner AND id=OLD.id; END""")


# The identity namespace keeps uploads, remote source IDs and legacy aliases distinct.
_REFS = """SELECT r.rowid AS seq,r.id,r.document,
    CASE WHEN json_extract(r.document,'$.source_type')='video-url'
               AND length(json_extract(r.document,'$.source.source_id'))>0
         THEN 'remote:'||json_extract(r.document,'$.source.source_id')
         WHEN length(json_extract(r.document,'$.sha256'))=64
               AND json_extract(r.document,'$.sha256') NOT GLOB '*[^a-f0-9]*'
         THEN 'upload:'||json_extract(r.document,'$.sha256') ELSE 'reference:'||r.id END AS film,
    json_extract(r.document,'$.file_name') AS title,
    json_extract(r.document,'$.description') AS description,
    json_extract(r.document,'$.created_at') AS created_at
    FROM video_references r WHERE r.owner=(SELECT owner FROM scope)"""

_PROJECTS = """SELECT p.rowid AS seq,p.id,p.document,r.film,r.id AS reference_id,r.title AS film_title,
    json_extract(p.document,'$.title') AS title,json_extract(p.document,'$.created_at') AS created_at,
    EXISTS (SELECT 1 FROM video_catalog_runs v WHERE v.owner=p.owner AND v.project_id=p.id
            AND v.posters<>'[]') AS has_sample
    FROM video_projects p JOIN refs r ON r.id=json_extract(p.document,'$.reference_ids[0]')
    WHERE p.owner=(SELECT owner FROM scope)"""

_BASE = f"WITH scope AS (SELECT ? AS owner), refs AS ({_REFS}), projects AS ({_PROJECTS}) "

_FILMS = _BASE + """, films AS (
        SELECT film,max(seq) AS representative,max(created_at) AS created_at FROM refs GROUP BY film
    ), project_stats AS (
        SELECT film,count(*) AS project_count,sum(has_sample) AS sample_count,max(created_at) AS updated
        FROM projects GROUP BY film
    ), analysis_stats AS (
        SELECT r.film,count(*) AS analysis_count,max(a.created_at) AS updated
        FROM video_catalog_analyses a JOIN refs r ON r.id=a.reference_id
        WHERE a.owner=(SELECT owner FROM scope) GROUP BY r.film
    )
    SELECT r.*,coalesce(ps.project_count,0) AS project_count,coalesce(ps.sample_count,0) AS sample_count,
           coalesce(s.analysis_count,0) AS analysis_count,
           max(f.created_at,coalesce(ps.updated,0),coalesce(s.updated,0)) AS updated
    FROM films f JOIN refs r ON r.seq=f.representative
    LEFT JOIN project_stats ps ON ps.film=f.film LEFT JOIN analysis_stats s ON s.film=f.film"""


def project_card(db, owner, project_row, prefix):
    project = json.loads(project_row['document'])
    project.pop('owner', None)
    runs = db.execute('SELECT * FROM video_catalog_runs WHERE owner=? AND project_id=? ORDER BY seq DESC',
                      (owner, project['id'])).fetchall()
    latest = next(run for run in runs if run['id'] == project['latest_experiment_id'])
    posters = [poster for run in runs for poster in json.loads(run['posters'])]
    chosen = project.get('adopted_candidate_id') or project.get('best_candidate_id')
    preview = next((poster for poster in posters if poster['id'] == chosen), posters[0] if posters else None)
    initial = [run for run in runs if run['work_kind'] != 'transfer' and run['mode'] in (None, 'initial')]
    clip = next((run for run in initial if run['request_id'] == project['request_id']),
                next((run for run in initial if run['mode'] == 'initial'), None))
    if clip and isinstance(clip['start_seconds'], (float, int)) and isinstance(clip['end_seconds'], (float, int)):
        if 0 <= clip['start_seconds'] < clip['end_seconds']:
            project.update(start_seconds=clip['start_seconds'], end_seconds=clip['end_seconds'])
    ref = project_row['reference_id']
    project.update(state=latest['state'], experiments_count=len(runs),
                   latest_experiment_request_id=latest['request_id'],
                   reference_url=None if project_row['film'].startswith('remote:') else f'{prefix}/references/{ref}/media',
                   preview_url=f"{prefix}/projects/{project['id']}/artifacts/{preview['poster']}" if preview else None)
    return project


def analysis_card(db, row):
    card = {key: row[key] for key in (
        'id', 'reference_id', 'state', 'request_id', 'goal', 'created_at', 'updated_at', 'summary', 'candidate_count')}
    # Read only the small request intent for visible rows, never the analysis evidence bundle.
    request = db.execute("""SELECT json_extract(document,'$.request.body.mode')
        FROM video_preparations WHERE owner=? AND kind=? AND request_id=?""",
        (row['owner'], 'reference-analysis:' + row['reference_id'], row['request_id'])).fetchone()
    if request and request[0] == 'incremental':
        card['mode'] = 'incremental'
    return card


def reference_card(service, db, owner, row, grouped=False):
    """Prefer an observed original frame over any generated sample."""
    ref = json.loads(row['document'])
    card = service._reference_public(ref)
    if grouped:
        members = 'SELECT id FROM refs WHERE film=?'
        member_key = row['film']
    else:
        members = 'SELECT ?'
        member_key = ref['id']
    params = (owner, owner, member_key) if grouped else (owner, member_key)
    base = _BASE if grouped else ''
    scope = f'owner=? AND reference_id IN ({members})'
    frames = db.execute(base + f'''SELECT id,reference_id,frame FROM video_catalog_analyses
        WHERE {scope} AND frame IS NOT NULL ORDER BY json_extract(frame,'$.pts'),seq DESC LIMIT 1''', params).fetchone()
    if frames:
        sha = json.loads(frames['frame'])['sha']
        card['original_frame_url'] = f"{service.prefix}/references/{frames['reference_id']}/analyses/{frames['id']}/frames/{sha}"
    elif row['film'].startswith('remote:'):
        frame = db.execute(base + f'''SELECT project_id,frame FROM video_catalog_runs
            WHERE owner=? AND source_ref IN ({members}) AND frame IS NOT NULL
              AND coalesce(mode,'')<>'transfer' AND coalesce(work_kind,'')<>'transfer'
            ORDER BY json_extract(frame,'$.pts'),seq DESC LIMIT 1''', params).fetchone()
        if frame:
            card['original_frame_url'] = (f"{service.prefix}/projects/{frame['project_id']}/artifacts/reference-"
                                          + json.loads(frame['frame'])['sha'])
    source_description = ref.get('description')
    if grouped and not source_description:
        other = db.execute(_BASE + """SELECT description FROM refs WHERE film=?
            AND trim(coalesce(description,''))<>'' ORDER BY seq DESC LIMIT 1""", (owner, member_key)).fetchone()
        source_description = other[0] if other else None
    if isinstance(source_description, str) and source_description.strip():
        card.update(description=source_description.strip(), description_source='source')
    else:
        summary = db.execute(base + f"""SELECT summary FROM video_catalog_analyses WHERE {scope}
            AND state='completed' AND trim(coalesce(summary,''))<>'' ORDER BY seq DESC LIMIT 1""", params).fetchone()
        if summary:
            card.update(description=summary[0].strip(), description_source='analysis')
    if grouped:
        card.update({key: row[key] for key in ('project_count', 'sample_count', 'analysis_count')})
    return card


def video_catalogue_page(service, owner, view, limit, offset, q, reference_id, project_id, analysis_id, request_id, mode):
    validate_catalogue_page(limit, offset, q)
    require(view in ('references', 'projects', 'saved_references', 'reference_entries'), 'learning_catalogue_query_invalid')
    require((mode is None and view != 'reference_entries') or
            (view == 'reference_entries' and reference_id and mode in ('projects', 'analyses')), 'learning_catalogue_query_invalid')
    for key in (reference_id, project_id, analysis_id, request_id):
        if key is not None:
            identifier(key)
    with service.store.db() as db:
        register_catalogue_search(db)
        db.execute('BEGIN')
        counts = dict(db.execute(_BASE + """SELECT (SELECT count(*) FROM projects) AS projects,
            (SELECT count(DISTINCT film) FROM refs) AS "references",
            (SELECT count(*) FROM refs) AS saved_references,
            (SELECT coalesce(sum(has_sample),0) FROM projects) AS samples,
            (SELECT count(*) FROM video_catalog_analyses WHERE owner=(SELECT owner FROM scope)) AS analyses""",
            (owner,)).fetchone())
        active = db.execute("""SELECT (SELECT count(*) FROM video_catalog_runs WHERE owner=?
            AND state NOT IN ('completed','cancelled','failed')) +
            (SELECT count(*) FROM video_catalog_analyses WHERE owner=?
            AND state NOT IN ('completed','cancelled','failed'))""", (owner, owner)).fetchone()[0]
        query_params = [owner]
        if view == 'references':
            query = _FILMS
            if q:
                query += """ WHERE f.film IN (
                    SELECT film FROM refs WHERE instr(catalogue_text(title||' '||coalesce(description,'')||' '||film),catalogue_text(?))>0
                    UNION SELECT film FROM projects
                    WHERE instr(catalogue_text(title||' '||coalesce(json_extract(document,'$.goal'),'')),catalogue_text(?))>0
                    UNION SELECT x.film FROM video_catalog_analyses a JOIN refs x ON x.id=a.reference_id
                    WHERE a.owner=(SELECT owner FROM scope) AND
                    instr(catalogue_text(coalesce(a.goal,'')||' '||coalesce(a.summary,'')),catalogue_text(?))>0)"""
                query_params.extend([q, q, q])
            order = 'updated DESC,r.seq DESC'
        elif view == 'saved_references':
            query, order = _BASE + 'SELECT * FROM refs', 'seq DESC'
            if q:
                query += " WHERE instr(catalogue_text(title||' '||film),catalogue_text(?))>0"
                query_params.append(q)
        elif view == 'projects' or mode == 'projects':
            query = _BASE + 'SELECT * FROM projects WHERE '
            if view == 'projects':
                query += 'has_sample'
                order = 'created_at DESC,seq DESC'
            else:
                query += 'film=(SELECT film FROM refs WHERE id=?)'
                query_params.append(reference_id)
                order = """coalesce((SELECT start_seconds FROM video_catalog_runs v
                    WHERE v.owner=(SELECT owner FROM scope) AND v.project_id=projects.id
                    AND coalesce(v.mode,'initial')='initial' ORDER BY seq LIMIT 1),1e99),seq DESC"""
            if q:
                query += " AND instr(catalogue_text(title||' '||film_title||' '||coalesce(json_extract(document,'$.goal'),'')),catalogue_text(?))>0"
                query_params.append(q)
        else:
            query = _BASE + """SELECT a.* FROM video_catalog_analyses a JOIN refs r ON r.id=a.reference_id
                WHERE a.owner=(SELECT owner FROM scope) AND r.film=(SELECT film FROM refs WHERE id=?)"""
            query_params.append(reference_id)
            if q:
                query += " AND instr(catalogue_text(coalesce(a.goal,'')||' '||coalesce(a.summary,'')),catalogue_text(?))>0"
                query_params.append(q)
            order = 'a.created_at DESC,a.seq DESC'
        rows, total = page_rows(db, query, query_params, limit=limit, offset=offset, order=order)
        projects, references, analyses = [], [], []
        if view in ('references','saved_references'):
            references = [reference_card(service, db, owner, r, view=='references') for r in rows]
        else:
            if mode == 'analyses':
                analyses = [analysis_card(db, r) for r in rows]
            else:
                projects = [project_card(db, owner, r, service.prefix) for r in rows]
            for ref_id in dict.fromkeys([r['reference_id'] for r in rows] + ([reference_id] if reference_id else [])):
                ref = db.execute(_BASE + 'SELECT * FROM refs WHERE id=?',(owner, ref_id)).fetchone()
                if ref:
                    references.append(reference_card(service, db, owner, ref))
        bindings = catalogue_request(db, 'video', owner, request_id)
        lookup = {'request_id': bindings['request_id']} if bindings else {}
        exact_ref = bindings.get('reference_id') or reference_id
        if exact_ref:
            ref = db.execute(_BASE + 'SELECT * FROM refs WHERE id=?',(owner, exact_ref)).fetchone()
            if ref:
                lookup['reference'] = reference_card(service, db, owner, ref)
        exact_project = bindings.get('project_id') or project_id
        if exact_project:
            project = db.execute(_BASE + 'SELECT * FROM projects WHERE id=?',(owner, exact_project)).fetchone()
            if project:
                lookup['project'] = project_card(db, owner, project, service.prefix)
        exact_analysis = bindings.get('analysis_id') or analysis_id
        if exact_analysis:
            analysis = db.execute('SELECT * FROM video_catalog_analyses WHERE owner=? AND id=?',
                                  (owner, exact_analysis)).fetchone()
            if analysis:
                lookup['analysis'] = analysis_card(db, analysis)
        return dict(projects=projects, references=references, analyses=analyses, counts=counts, lookup=lookup,
                    active_count=active, pagination=dict(offset=offset,limit=limit,total=total))
