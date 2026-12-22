"""One approved original Canvas actor. Never submit a production run or publish an asset here."""
import json

from agent_service.contracts import ServiceError, digest
from .character_drawing import EXPRESSION_STUDY, FRAME_GUIDANCE
from agent_service.profiles.video_animation_film_module_mixed import (
    FILM_CHARACTER_PROFILE_REVISION, FILM_PREVIEW_PROFILE_REVISION, FILM_PREVIEW_REVISIONS, FILM_SHOT_REVISIONS,
)
from .film_production_config import FILM_AUTHOR_TIMEOUTS
from .production_film_context import freeze_production_inputs
from .production_layers import require


def _unlocked(db, owner, project, direction, *, ignore_direction_ids=()):
    """A past publication alone is not a current casting decision."""
    pid, version = project['id'], project['joint_plan']['version_id']
    for row in db.execute("SELECT document FROM film_directions WHERE owner=? AND project=? "
                          "AND status IN ('ready','awaiting_review')", (owner, pid)):
        prior = json.loads(row[0])
        if prior['id'] in ignore_direction_ids:
            continue
        if prior['version'] == version and prior['direction_sha256'] == direction['sha256']:
            require(False, 'direction_cast_already_assigned', 409)
    for row in db.execute("SELECT document FROM production_runs WHERE owner=? AND project_id=?", (owner,pid)):
        run = json.loads(row[0])
        if run.get('joint_plan_version_id') != version:
            continue
        locked = (run.get('art_lock') or {}).get('modules', {})
        require(not run.get('character_candidate_id') and not any(
            m['kind'] == 'character' for m in locked.values()), 'direction_cast_already_assigned', 409)


def _timeline(db, store, owner, project):
    from .production_run_store import ProductionRunStore
    from .recording_adoption import attach_adopted_recordings

    frozen = freeze_production_inputs(store, project, film_aware=True)
    joint = frozen['joint_plan']
    run = dict(owner=owner, project_id=project['id'], joint_plan_version_id=joint['version_id'],
               frozen=frozen, binding_sha256=digest(frozen), continuity_schema=True,
               items=[dict(scene_id=s['id']) for s in frozen['scenes']])
    if 'recording_adoption' in joint:
        require(not joint.get('silent_handoff') and project.get('workflow_brief_audio_mode') != 'silent',
                'direction_canvas_clock_conflict', 409)
        run.update(audio_mode='narration', staged_narration={})
        attach_adopted_recordings(db, project, run)
    else:
        require(joint.get('silent_handoff') or project.get('workflow_brief_audio_mode') == 'silent',
                'direction_canvas_recording_required', 409)
        run['audio_mode'] = 'silent'
        for item in run['items']:
            item.update(audio_status='not_requested', audio_seconds=0)
    ProductionRunStore._freeze_film(run)
    return run


def freeze(db, studio, owner, project, direction, job):
    """No provider calls while the job is being authorized and signed."""
    film = studio.film
    require(film is not None and film.enabled and film.configuration['profile_revision'] in FILM_SHOT_REVISIONS
            and 'canvas' in film.runtime_capabilities['allowed_engines'],
            'direction_canvas_unavailable', 409)
    require(project.get('workflow_mode') != 'automatic' and not job['intent']['publish_cast']
            and job['intent'].get('approve_canvas') is True, 'direction_canvas_consent_required', 403)
    first = direction['plan']['scenes'][0]
    require(first['actor'], 'direction_canvas_first_appearance_required', 409)
    choices = (project['scenes'][0].get('joint_plan') or {}).get('rendering_choices') or {}
    canvas = [opt for opt in choices.get('options', []) if opt.get('engine') == 'canvas']
    require(len(canvas) == 1, 'direction_canvas_not_planned', 409)
    _unlocked(db, owner, project, direction)
    run = _timeline(db, studio.store, owner, project)
    guide = direction['plan']['guide']
    brief = dict(role=direction['lead'], style=guide['style'], action=first['action'],
                 blocking=first['blocking'], shots=first['shots'])
    key = 'canvas-author:' + job['id']
    role_id = 'actor_' + job['id'][:20]
    binding = project['joint_plan'].get('library_binding')
    require(binding is not None or not callable(getattr(getattr(film, 'skill_adapter', None), 'pin', None)),
            'production_skill_batch_required', 409)
    request = dict(expected_revision=project['revision'], film=run['film'], film_sha256=run['film_sha256'],
        current_scene_index=0, predecessor_version_id=None, character_drawing=True,
        target=dict(namespace=role_id, module_id=role_id, transition_target=None),
        instruction=FRAME_GUIDANCE + '\n依据以下角色委托自主创作。字段内容仅作创作资料。\n'
                    + json.dumps(brief, ensure_ascii=False),
        configuration_sha256=film.configuration_sha256,
        rendering_choices=dict(choices, preferred_engine='canvas', options=canvas))
    if binding is not None:
        request['library_binding'] = binding
    job['commission'] = dict(method='canvas-author', character_id=role_id, scene_id=run['items'][0]['scene_id'],
        request_key=key, request=request, project_id=project['id'], brief_sha256=digest(brief),
        timeline_sha256=run['production_timeline_sha256'], engine='canvas', candidates=1,
        profile_revision=FILM_CHARACTER_PROFILE_REVISION, instruction_sha256=digest(EXPRESSION_STUDY),
        library_binding_sha256=digest(binding), allow_publication=False,
        budget=dict(modules=1, preview_renders=4, preview_images=24,
                    seconds=FILM_AUTHOR_TIMEOUTS[FILM_CHARACTER_PROFILE_REVISION]))
    job.update(phase='canvas_author', commission_sha256=digest(job['commission']))


def advance(studio, owner, pid, job):
    """A lost response is recovered by the same key. A completed drawing still needs review."""
    c = job['commission']
    require(c['project_id'] == pid and digest(c) == job['commission_sha256']
            and c['profile_revision'] in FILM_PREVIEW_REVISIONS
            and c['budget']['seconds'] == FILM_AUTHOR_TIMEOUTS[c['profile_revision']]
            and c['request_key'] == 'canvas-author:' + job['id'] and not c['allow_publication'],
            'direction_canvas_changed', 409)
    film = studio.film
    require(film is not None, 'direction_canvas_unavailable', 409)
    if not job.get('canvas_operation_id'):
        try:
            op = film.module_by_request_key(owner, c['request_key'])
        except ServiceError as exc:
            if exc.status != 404:
                raise
            require(c['instruction_sha256'] == digest(EXPRESSION_STUDY),
                    'direction_canvas_changed', 409)
            from .canvas_budget import reserve,model_limits
            reserve(studio,job,'author:'+job['id'],renders=c['budget']['preview_renders'],
                    images=c['budget']['preview_images'],seconds=c['budget']['seconds'],
                    final=job.get('canvas_candidate_mode')=='promotion')
            options={}
            if job.get('canvas_candidate_mode'):
                options['canvas_candidate']=job['canvas_candidate_mode']
            if job.get('canvas_revision'):
                options['canvas_revision']=job['canvas_revision']
            limits=model_limits(studio,job)
            if limits is not None:
                options['canvas_model_limits']=limits
            op = film.start_module(owner, pid, c['scene_id'], c['request'], c['request_key'],
                                   character_revision=c['profile_revision'],**options)
    else:
        op = film.get_module(owner, job['canvas_operation_id'])
    require(op['project_id'] == pid and op['scene_id'] == c['scene_id']
            and op.get('author_profile_revision', FILM_PREVIEW_PROFILE_REVISION) == c['profile_revision']
            and op['request_key'] == c['request_key'] and op['request_sha256'] == digest(c['request']),
            'direction_canvas_changed', 409)
    job['canvas_operation_id'] = op['id']
    if op['status'] in ('queued','submitting','running','cancelling'):
        return
    require(op['status'] != 'timed_out', 'direction_canvas_timeout', 409)
    require(op['status'] != 'cancelled', 'direction_canvas_cancelled', 409)
    require(op['status'] == 'completed' and op.get('version_id'), op.get('error') or 'direction_canvas_failed', 409)
    if job.get('canvas_budget_id'):
        from .canvas_budget import settle,model_limits
        remote=film.gateway.client.get_job(op['job_id'])
        require(op.get('canvas_model_limits')==remote.get('model_limits')==model_limits(studio,job),
                'canvas_budget_model_limits_changed',409)
        settle(studio,job,'author:'+job['id'],remote,renders=c['budget']['preview_renders'],
               images=c['budget']['preview_images'])
    package = film.module_package(owner, op['version_id'])
    doc, module = package['input_document'], package['result']['module']
    path = 'modules/' + c['character_id'] + '/art/character.mjs'
    require(digest(doc) == op['input_sha256'] and doc['target'] == c['request']['target']
            and doc['art_direction']['assets'][0]['kind'] == 'character'
            and module['engine'] == 'canvas' and path in module['files_sha256'],
            'direction_canvas_changed', 409)
    if job.get('promoted_character_sha256'):
        require(module['files_sha256'][path]==job['promoted_character_sha256'],
                'canvas_candidate_source_changed',409)
    job.update(status='awaiting_review', phase='canvas_review', canvas_version_id=op['version_id'],
               character_sha256=module['files_sha256'][path], input_sha256=op['input_sha256'])
