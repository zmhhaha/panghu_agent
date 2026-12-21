"""Publish one approved self-drawn actor. No scene, review images or model transcript leave the project."""
from hashlib import sha256
import json
import re

from agent_service.contracts import digest
from .art_library import SCHEMA, validate_lock
from .film_direction import inputs
from .production_layers import require


GUIDE = ("Synchronous draw(ctx,frame,options={}) with the scene frame, full-body default at 1280x720. "
         "Use ctx.save()/restore() and the shot transform for placement. "
         "For portraits use {view:'face',expression:i} with the original expression indices 0..4. "
         "Use {view:'body'} for a full figure. Inspect the exact source for its acting controls.")


def _approval(job):
    consent = job.get('canvas_consent') or {}
    review = job.get('canvas_review') or {}
    final=review.get('context',{})
    if 'supplement' in review:
        source=review.get('supplement_source',{})
        issues=final['result']['issues']
        require(job['intent'].get('approve_supplement') is True and job['commission']['budget']['reviews']==3
                and source.get('version_id')==job['canvas_version_id']
                and source.get('timeline_sha256')==job['commission']['timeline_sha256']
                and source.get('context_sha256')==digest(final)
                and not final['result']['passed'] and issues and all(s.startswith('【补看】') for s in issues),
                'direction_canvas_evidence_changed',409)
        final=review['supplement']
    require(job['intent'].get('creation_method') == 'canvas-author'
            and job['intent'].get('approve_review') is True and not job.get('human_rejection')
            and consent.get('approve') is True and type(consent.get('key')) is str and consent['key'].strip()
            and consent.get('character_sha256') == job['character_sha256'] == review.get('character_sha256')
            and consent.get('review_sha256') == digest(review)
            and review.get('input_sha256') == job['input_sha256']
            and review.get('passed') is True and review.get('decision') == 'keep'
            and not review.get('issues') and not review.get('supplement_error')
            and final.get('result',{}).get('passed') is True,
            'character_approval_required',409)


def _verified_evidence(db, job):
    """Both signed evaluation jobs and the exact pictures are required at publication."""
    seen = {job['canvas_observations']['author_job']}
    stages=[('blind','art-review'),('context','performance-review')]
    if 'supplement' in job['canvas_review']:
        stages.append(('supplement','performance-review'))
    for view, mode in stages:
        item = job['canvas_review'][view]
        receipt = item['receipt']
        sheet_view=item.get('sheet_view',view)
        if job.get('parent_direction_id') and view=='context':
            require(sheet_view=='comparison','canvas_revision_comparison_changed',409)
            from .canvas_review import verify_comparison
            verify_comparison(db,job)
        else:
            require(sheet_view==view,'direction_canvas_evidence_changed',409)
        row = db.execute("""SELECT receipt_sha FROM art_studio_calls WHERE operation=? AND study=?
              AND mode=? AND job=? AND skill_sha=? AND state='completed' AND result_sha=?""",
              (receipt['operation_id'],job['id'],mode,receipt['job_id'],receipt['skill_sha256'],
               digest(item['result']))).fetchone()
        sheet = db.execute("SELECT content,sha FROM canvas_review_sheets WHERE direction=? AND view=?",
                           (job['id'],sheet_view)).fetchone()
        require(row and row[0] == digest(receipt) and receipt['mode'] == mode
                and receipt['job_id'] not in seen and sheet and sha256(sheet[0]).hexdigest() == sheet[1]
                == item['sheet_sha256'] == job['canvas_images'][sheet_view]
                and any(i.get('model_request_completed') is True and i.get('sha256') == sheet[1]
                        for i in receipt.get('model_image_evidence',{}).get('images', [])),
                'direction_canvas_evidence_changed',409)
        seen.add(receipt['job_id'])


def _manifest(pid, job, *, guide=GUIDE):
    candidate = job['id']
    module = dict(id='character', kind='character', entry='character.mjs',
        files={'character.mjs': job['character_sha256']}, runtime={'engine':'canvas'},
        allowed_projects=[pid], license='Project use only',
        interface=dict(online_character='canvas-author.v1', guide=guide, export='draw',
                       views=['body','face'], expression_indices=list(range(5))),
        source=dict(candidate_id=candidate, character_id=job['commission']['character_id'],
                    author_version_id=job['canvas_version_id'], input_sha256=job['input_sha256'],
                    review_sha256=digest(job['canvas_review']), consent_sha256=digest(job['canvas_consent'])))
    return dict(schema=SCHEMA, series_id='canvas-author-' + candidate, modules=[module])


def _source(studio, owner, pid, job):
    c = job['commission']
    op = studio.film.get_module(owner,job['canvas_operation_id'])
    require(digest(c) == job['commission_sha256'] and c['project_id'] == op['project_id'] == pid
            and op['request_key'] == c['request_key'] and op['request_sha256'] == digest(c['request'])
            and op['status'] == 'completed' and op['version_id'] == job['canvas_version_id']
            and op['job_id'] == job['canvas_observations']['author_job']
            and op['input_sha256'] == job['input_sha256'], 'direction_canvas_changed',409)
    package = studio.film.module_package(owner,job['canvas_version_id'])
    if job.get('canvas_revision'):
        from .canvas_director import verify_child
        evidence=studio.film.gateway.client.character_views(op['job_id'])
        require(digest(evidence)==job['canvas_observations']['evidence_sha256'],
                'direction_canvas_evidence_changed',409)
        verified=verify_child(studio,owner,pid,job,op,package,evidence)
        require(verified==job.get('canvas_revision_verification')
                and verified['diff']==job.get('canvas_revision_diff'),'canvas_revision_changed',409)
    doc, module = package['input_document'], package['result']['module']
    path = 'modules/' + c['character_id'] + '/art/character.mjs'
    require(digest(doc) == job['input_sha256'] and doc['target'] == c['request']['target']
            and module['engine'] == 'canvas' and module['files_sha256'].get(path) == job['character_sha256']
            and path in module['files'], 'character_snapshot_changed',409)
    source = module['files'][path]
    raw = source.encode('utf8')
    require(0 < len(raw) <= 128*1024 and sha256(raw).hexdigest() == job['character_sha256'],
            'character_snapshot_changed',409)
    # The isolated browser already exercised the named draw export with only
    # this file mounted. Keep dormant external loads and re-exports out too.
    require(not re.search(r'\b(?:import|XMLHttpRequest|WebSocket)\b|\bfetch\s*\(|'
                          r'\bexport\s*(?:\*|\{[^}]*\})\s*from\b',source),
            'direction_canvas_dependency',409)
    return {'character.mjs':raw}


def _check_reservation(studio,owner,pid,job):
    with studio.store.transaction() as db:
        project = studio.store._project(db,owner,pid)
        row = db.execute("""SELECT document FROM film_directions WHERE id=? AND owner=? AND project=?
                    AND status='working'""",(job['id'],owner,pid)).fetchone()
        require(row and digest(job) == digest(json.loads(row[0])) and job['phase'] == 'canvas_publication'
                and not project.get('workflow_needs_plan') and digest(inputs(project)) == job['source_sha256'],
                'direction_canvas_changed',409)
        from .canvas_director import head
        require(head(db,job)[0]==job['id'],'canvas_director_stale_parent',409)
        if job.get('parent_direction_id'):
            require(job.get('canvas_revision_verification') and job.get('canvas_revision_diff'),
                    'canvas_revision_observations_required',409)
        _verified_evidence(db,job)


def publish(studio,owner,pid,job):
    """Only a server-reserved human decision can move a private draft to its immutable Git path."""
    _approval(job)
    _check_reservation(studio,owner,pid,job)
    files = _source(studio,owner,pid,job)
    manifest = _manifest(pid,job)
    repository = studio.studies.repository
    require(repository is not None, 'series_art_repository_unavailable',503)
    result = repository.publish(manifest,files)
    lock = repository.lock(manifest['series_id'],result['commit'])
    require(lock['modules']['character']['source_manifest_sha256'] == digest(manifest)
            and repository.locked_files(lock) == {'character':files},'character_snapshot_changed',409)
    _check_reservation(studio,owner,pid,job)
    job['canvas_lock'] = lock
    return job['id']


def published_lock(db,owner,pid,cid, *, require_head=True):
    """Resolve only a completed, selected job within the owning project."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='film_directions'").fetchone():
        return None
    row = db.execute("""SELECT document FROM film_directions WHERE id=? AND owner=? AND project=?
                        AND status='ready'""",(cid,owner,pid)).fetchone()
    if not row:
        return None
    job = json.loads(row[0])
    if not job.get('canvas_lock'):
        return None
    from .canvas_director import head
    if require_head:
        require(head(db,job)[0]==job['id'],'canvas_director_stale_parent',409)
    _approval(job)
    lock = validate_lock(job['canvas_lock'])
    require(job['id'] == job.get('candidate_id') == cid and set(lock['modules']) == {'character'},
            'character_snapshot_changed',409)
    # Caller instructions may evolve. Replay the original guide, whose bytes
    # are checked against the selected Git commit before handing it to Pi.
    actor = lock['modules']['character']
    manifest = _manifest(pid,job,guide=actor['interface'].get('guide'))
    require(lock['series_id'] == manifest['series_id']
            and actor['module_sha256'] == digest(manifest['modules'][0])
            and actor['source_manifest_sha256'] == digest(manifest),
            'character_snapshot_changed',409)
    return lock
