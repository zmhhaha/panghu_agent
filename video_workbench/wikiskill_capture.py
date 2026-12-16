"""Stream eligible learning facts for publication without a whole-library list."""
import hashlib
import json

from agent_service.animation_wikiskill_contract import ADMITTED_VIDEO_WORK_KIND, ADMITTED_VIDEO_METHOD_KIND
from agent_service.contracts import ServiceError, digest
from .picture_learning_store import owner_id
from .rendering_method_description import describe_rendering_method


VIDEO_MINIMUM_SCORE = 85


def _record(identity, category, content):
    return dict(record_id=identity, kind=category, content=content, sha256=digest(content))


def _picture_payload_reference(content):
    raw = content.encode('utf-8')
    return dict(schema='video.wikiskill.picture-payload-reference.v1',
                encoding='utf-8', bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


def _picture_capture_content(value):
    """Keep picture observations and method facts with verifiable raw payload references."""
    if isinstance(value, list):
        return [_picture_capture_content(item) for item in value]
    if isinstance(value, str) and value.startswith('data:') and ';base64,' in value:
        return _picture_payload_reference(value)
    if not isinstance(value, dict):
        return value

    content = {}
    for key, item in value.items():
        if key in {'content_base64', 'image_base64'} and isinstance(item, str):
            content[key] = _picture_payload_reference(item)
        elif key == 'files' and 'engine' in value and isinstance(item, dict):
            content[key] = {path: _picture_payload_reference(source) if isinstance(source, str)
                            else _picture_capture_content(source) for path, source in item.items()}
            content['wikiskill_source_object_sha256'] = digest(value)
        else:
            content[key] = _picture_capture_content(item)
        if key == 'knowledge_snapshot' and isinstance(content[key], dict):
            # The embedded pages came from prior publications. Their page IDs,
            # revisions and original hashes remain available alongside each receipt.
            pages = content[key].get('pages')
            if isinstance(pages, list):
                for page in pages:
                    body = page.get('body') if isinstance(page, dict) else None
                    if isinstance(body, dict) and isinstance(body.get('content'), str):
                        body['content'] = _picture_payload_reference(body['content'])
    return content


def _picture_record(identity, category, content):
    return _record(identity, category, _picture_capture_content(content))


def _video_review_score(candidate):
    review = candidate.get('review')
    score = review.get('score') if isinstance(review, dict) else None
    return score if type(score) in (int, float) and 0 <= score <= 100 else None


def _drawing_runtime(db, owner, kind, run, candidate):
    """Retrieve only the host result bound to this exact learning output."""
    operation_id = candidate.get('render_operation_id')
    if not operation_id or (candidate.get('source') or {}).get('engine') != 'canvas':
        return None
    table, artifact = ('video_operations', 'media') if kind == 'video' else ('picture_operations', 'picture')
    sha = candidate.get(artifact + '_sha256')
    if not sha or candidate.get('artifacts', {}).get(artifact, {}).get('sha256') != sha:
        return None
    row = db.execute('SELECT json_extract(document, \'$.result.runtime\') AS runtime FROM ' + table +
        ' WHERE owner=? AND experiment_id=? AND id=? AND json_extract(document, \'$.stage\')=\'render\' '
        'AND json_extract(document, \'$.status\')=\'completed\' '
        'AND json_extract(document, \'$.result.technical_passed\')=1 '
        'AND json_extract(document, \'$.result.sha256\')=?', (owner, run['id'], operation_id, sha)).fetchone()
    return json.loads(row['runtime']) if row is not None and row['runtime'] else None


def _video_review_provenance(db, owner, run, candidate):
    identity = candidate.get('review_operation_id')
    if candidate.get('status') != 'reviewed' or not identity:
        return None
    row = db.execute('SELECT document FROM video_operations WHERE owner=? AND experiment_id=? AND id=?',
        (owner, run['id'], identity)).fetchone()
    if row is None:
        return None
    operation = json.loads(row['document'])
    result, document = operation.get('result'), operation.get('input')
    if not (operation.get('status') == 'completed' and operation.get('stage') == 'review'
            and operation.get('owner') == owner and operation.get('id') == identity
            and operation.get('experiment_id') == run['id'] and type(result) is dict
            and result.get('review') == candidate.get('review') and type(document) is dict
            and document.get('mode') == 'review' and document.get('experiment_id') == run['id']):
        return None

    from agent_service.profiles import video_picture_review_v2, video_reference_learning
    protocol = (video_picture_review_v2 if run['frozen'].get('classified_review') is not None
                else video_reference_learning)
    input_sha256 = operation.get('input_sha256')
    try:
        protocol.validate_result(result, input_sha256, document)
    except ServiceError:
        return None

    observation = candidate.get('observation') or {}
    candidate_frame_hashes = {frame.get('sha256') for frame in observation.get('frames', [])}
    frames = document['observation']['frames']
    output_frames = [frame for frame in frames if frame.get('purpose') == 'output']
    reviewed_frame_hashes = {frame['sha256'] for frame in output_frames}
    media_sha256 = candidate.get('media_sha256')
    if not (media_sha256 and candidate.get('artifacts', {}).get('media', {}).get('sha256') == media_sha256
            and reviewed_frame_hashes and reviewed_frame_hashes <= candidate_frame_hashes):
        return None
    # Keep a real comparison anchor from the accepted review, with its original clocks.
    output = output_frames[len(output_frames) // 2]
    anchor_keys = ('frame_id', 'sha256', 'actual_pts', 'clip_time')
    comparison = {'output': {key: output[key] for key in anchor_keys if key in output}}
    reference_frames = [frame for frame in frames if frame.get('purpose') == 'reference'
        and type(frame.get('clip_time')) in (int, float)]
    if reference_frames and type(output.get('clip_time')) in (int, float):
        reference = min(reference_frames, key=lambda frame: abs(frame['clip_time'] - output['clip_time']))
        comparison['nearest_reference'] = {key: reference[key] for key in anchor_keys if key in reference}
    return dict(review_operation_id=identity,
        review_input_sha256=input_sha256, review_result_sha256=digest(result),
        reviewed_output_frame_sha256s=sorted(reviewed_frame_hashes), comparison_anchor=comparison)


def video_work_admission_status(db, owner, run, candidate):
    score = _video_review_score(candidate)
    if candidate.get('review') is None:
        status = 'unreviewed'
    elif score is None or _video_review_provenance(db, owner, run, candidate) is None:
        status = 'invalid_review'
    elif score < VIDEO_MINIMUM_SCORE:
        status = 'below_threshold'
    else:
        status = 'eligible'
    return dict(status=status, score=score, minimum_score=VIDEO_MINIMUM_SCORE)


def _iter_admitted_video_records(db, owner):
    # The admitted work carries its score, review evidence and lesson context.
    # Raw project/analysis and operation records can contain other candidates.
    for row in db.execute('SELECT e.document AS experiment, json_extract(p.document, \'$.title\') AS title '
            'FROM video_experiments e JOIN video_projects p ON p.owner=e.owner AND p.id=e.project_id '
            'WHERE e.owner=? ORDER BY e.id', (owner,)):
        run = json.loads(row['experiment'])
        frozen = run['frozen']
        for candidate in run['candidates']:
            score = _video_review_score(candidate)
            if score is None or score < VIDEO_MINIMUM_SCORE:
                continue
            provenance = _video_review_provenance(db, owner, run, candidate)
            if provenance is None:
                continue
            admission = dict(schema='video.wikiskill-video-review-admission.v1', score=score,
                minimum_score=VIDEO_MINIMUM_SCORE, **provenance)
            content = dict(candidate, project_id=run['project_id'], experiment_id=run['id'],
                verification_scope='sampled_frames_only', continuous_motion_verified=False,
                audio_verified=False, model_opinion_is_developer_acceptance=False,
                wikiskill_admission=admission, case_title=row['title'], case_goal=frozen.get('goal'))
            yield _record('video-work:' + candidate['id'], ADMITTED_VIDEO_WORK_KIND, content)
            description = describe_rendering_method(candidate,
                runtime=_drawing_runtime(db, owner, 'video', run, candidate),
                goal=frozen.get('goal'), criteria=frozen.get('criteria', []),
                evidence_scope='sampled_frames_only')
            if description is not None:
                description['wikiskill_admission'] = admission
                yield _record('video-rendering-method:' + candidate['id'], ADMITTED_VIDEO_METHOD_KIND, description)


def iter_learning_records(store, owner, kind):
    owner_id(owner)
    if kind not in {'picture', 'video'}:
        raise ValueError('Unsupported learning fact family')

    with store.db() as db:
        db.execute('BEGIN')
        if kind == 'video':
            yield from _iter_admitted_video_records(db, owner)
            return
        for row in db.execute('SELECT document FROM picture_projects WHERE owner=? ORDER BY id', (owner,)):
            project = json.loads(row['document'])
            content = dict(project, verification_scope='static_only',
                artistic_acceptance='developer_adoption_is_not_global_validation')
            yield _picture_record('picture-project:' + project['id'], 'picture_project', content)
        for row in db.execute('SELECT document FROM picture_experiments WHERE owner=? ORDER BY id', (owner,)):
            run = json.loads(row['document'])
            content = {key: value for key, value in run.items() if key not in {'candidates', 'operation_ids'}}
            content.update(verification_scope='static_only', motion_verified=False, audio_verified=False)
            yield _picture_record('picture-experiment:' + run['id'], 'picture_experiment', content)
            for candidate in run['candidates']:
                content = dict(candidate, project_id=run['project_id'], experiment_id=run['id'],
                    verification_scope='static_only', motion_verified=False, audio_verified=False,
                    model_opinion_is_developer_acceptance=False)
                yield _picture_record('picture-work:' + candidate['id'], 'picture_work', content)
                description = describe_rendering_method(candidate,
                    runtime=_drawing_runtime(db, owner, 'picture', run, candidate),
                    goal=run['frozen'].get('goal'), criteria=run['frozen'].get('criteria', []),
                    evidence_scope=content['verification_scope'])
                if description is not None:
                    yield _picture_record('picture-rendering-method:' + candidate['id'], 'picture_rendering_method', description)
        for row in db.execute('SELECT document FROM picture_operations WHERE owner=? ORDER BY id', (owner,)):
            operation = json.loads(row['document'])
            identity = 'picture-operation:' + operation['id']
            yield _picture_record(identity, 'picture_operation',
                {key: value for key, value in operation.items() if key not in {'input', 'result'}})
            yield _picture_record(identity + ':input', 'picture_operation_input', operation['input'])
            if operation.get('result') is not None:
                yield _picture_record(identity + ':result', 'picture_operation_result', operation['result'])
