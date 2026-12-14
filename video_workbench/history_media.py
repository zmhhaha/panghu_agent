"""Read bounded media from the immutable archive, never from a caller-supplied path."""

import json
import re
from hashlib import sha256

from agent_service.contracts import ServiceError


_IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9_.-]{0,179}')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_MAX_BYTES = 64 * 1024 * 1024


def _document(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def media_index(db, project_id, owner):
    """Authorize by published run/version and original owner, without selecting BLOBs."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'projects', 'production_workspace_publications', 'production_runs'} <= tables:
        return {}
    scope = (project_id, owner)
    runs, audio, previews = set(), set(), set()
    for row in db.execute("""SELECT r.id,r.document FROM production_workspace_publications w
            JOIN projects p ON p.id=w.project_id AND p.owner=w.owner
            JOIN production_runs r ON r.project_id=p.id AND r.owner=p.owner AND r.id=w.run_id
            WHERE w.project_id=? AND w.owner=? AND w.kind='runs' AND w.version_id=r.id
              AND w.commit_sha IS NOT NULL""", scope):
        run = _document(row['document'])
        if (run.get('id') != row['id'] or run.get('project_id') != project_id or run.get('owner') != owner
                or not isinstance(run.get('items'), list)):
            continue
        runs.add(row['id'])
        for item in run['items']:
            if not isinstance(item, dict) or not isinstance(item.get('scene_id'), str):
                continue
            scene_id = item['scene_id']
            if isinstance(item.get('audio_version_id'), str) and isinstance(item.get('audio_sha256'), str):
                audio.add((item['audio_version_id'], scene_id, item['audio_sha256']))
            shot = item.get('shot_preview')
            if isinstance(shot, dict):
                for field in ('preview_id', 'revised_preview_id'):
                    if isinstance(shot.get(field), str):
                        previews.add((shot[field], row['id'], scene_id))
    if not runs:
        return {}

    media = {}

    def add(kind, row, document, result, **metadata):
        key, size = row['id'], row['size']
        digest = result.get('sha256')
        if (not isinstance(key, str) or not _IDENTIFIER.fullmatch(key) or document.get('id') != key
                or not isinstance(digest, str) or not _SHA256.fullmatch(digest)
                or not size or not 0 < size <= _MAX_BYTES):
            return
        media[f'{kind}-{key}'] = dict(kind=kind, id=key, bytes=size, sha256=digest,
            media_type='audio/wav' if kind == 'audio' else 'video/mp4',
            created_at=document.get('created_at'), duration_seconds=result.get('duration_seconds'), **metadata)

    if 'film_render_operations' in tables:
        for row in db.execute("""SELECT f.id, f.document, length(f.data) AS size, w.document AS publication,
                w.run_id FROM production_workspace_publications w
                JOIN film_render_operations f ON f.id=w.version_id AND f.owner=w.owner AND f.project_id=w.project_id
                WHERE w.project_id=? AND w.owner=? AND w.kind='versions' AND w.commit_sha IS NOT NULL""", scope):
            doc = _document(row['document'])
            result, request = doc.get('result'), doc.get('request')
            source = _document(row['publication']).get('source')
            if (row['run_id'] in runs and doc.get('owner') == owner and doc.get('project_id') == project_id
                    and doc.get('status') == 'completed' and doc.get('stop_proven') is True
                    and isinstance(result, dict) and result.get('bytes') == row['size']
                    and isinstance(request, dict) and request.get('production_run_id') == row['run_id']
                    and isinstance(source, dict) and source.get('run_id') == row['run_id']
                    and source.get('version_id') == row['id'] and source.get('sha256') == result.get('sha256')):
                add('video', row, doc, result, run_id=row['run_id'], version_id=row['id'])

    if audio and {'audio_versions', 'audio_operations'} <= tables:
        for row in db.execute("""SELECT a.id,a.scene_id,a.operation_id,a.document,length(a.data) AS size
                FROM audio_versions a JOIN audio_operations o
                  ON o.id=a.operation_id AND o.project_id=a.project_id AND o.scene_id=a.scene_id
                WHERE a.project_id=? AND o.owner=?""", scope):
            doc = _document(row['document'])
            if (doc.get('type') == 'audio/wav' and doc.get('audio_bytes') == row['size']
                    and doc.get('operation_id') == row['operation_id'] and isinstance(doc.get('sha256'), str)
                    and (row['id'], row['scene_id'], doc['sha256']) in audio):
                add('audio', row, doc, doc, audio_id=row['id'], scene_id=row['scene_id'])

    if previews and 'production_shot_previews' in tables:
        for row in db.execute("""SELECT s.id,s.run_id,s.document,length(s.video) AS size
                FROM production_shot_previews s JOIN production_runs r ON r.id=s.run_id AND r.owner=s.owner
                WHERE r.project_id=? AND r.owner=?""", scope):
            doc = _document(row['document'])
            clip = doc.get('clip')
            if (doc.get('owner') == owner and doc.get('project_id') == project_id
                    and doc.get('status') == 'completed' and doc.get('stop_proven') is True
                    and isinstance(clip, dict) and clip.get('run_id') == row['run_id'] == doc.get('run_id')
                    and isinstance(doc.get('scene_id'), str)
                    and (row['id'], row['run_id'], doc['scene_id']) in previews):
                add('preview', row, doc, clip, preview_id=row['id'], scene_id=doc['scene_id'], run_id=row['run_id'])
    return media


def load_media(db, project_id, owner, token, request):
    """Recheck exact bindings and bytes even if a prior index advertised this token."""
    from .app import media_response

    entry = media_index(db, project_id, owner).get(token)
    if not entry:
        raise ServiceError('not_found', 404)
    query = {
        'video': 'SELECT data FROM film_render_operations WHERE project_id=? AND owner=? AND id=? AND length(data)=?',
        'audio': '''SELECT a.data FROM audio_versions a JOIN audio_operations o ON o.id=a.operation_id
                    WHERE a.project_id=? AND o.owner=? AND a.id=? AND length(a.data)=?''',
        'preview': '''SELECT s.video FROM production_shot_previews s JOIN production_runs r ON r.id=s.run_id
                      WHERE r.project_id=? AND s.owner=? AND s.id=? AND length(s.video)=?''',
    }[entry['kind']]
    row = db.execute(query, (project_id, owner, entry['id'], entry['bytes'])).fetchone()
    data = row[0] if row else None
    audio = entry['kind'] == 'audio'
    if (not isinstance(data, bytes) or sha256(data).hexdigest() != entry['sha256']
            or (audio and (data[:4] != b'RIFF' or data[8:12] != b'WAVE'))
            or (not audio and data[4:8] != b'ftyp')):
        raise ServiceError('not_found', 404)
    response = media_response(data, request, entry['media_type'], token + ('.wav' if audio else '.mp4'))
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response
