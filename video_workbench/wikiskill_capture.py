"""Stream learning facts for publication without a whole-library list."""
from copy import deepcopy
import json

from agent_service.contracts import digest
from .picture_learning_store import owner_id
from .rendering_method_description import describe_rendering_method


def iter_learning_records(store, owner, kind):
    owner_id(owner)
    if kind not in {'picture', 'video'}:
        raise ValueError('Unsupported learning fact family')

    def record(identity, category, content):
        return dict(record_id=identity, kind=category, content=content, sha256=digest(content))

    prefix = 'picture' if kind == 'picture' else 'video_learning'
    with store.db() as db:
        db.execute('BEGIN')
        for row in db.execute('SELECT document FROM ' + kind + '_projects WHERE owner=? ORDER BY id', (owner,)):
            project = json.loads(row['document'])
            content = dict(project, verification_scope='static_only',
                artistic_acceptance='developer_adoption_is_not_global_validation') if kind == 'picture' else project
            yield record(kind + '-project:' + project['id'], prefix + '_project', content)
        for row in db.execute('SELECT document FROM ' + kind + '_experiments WHERE owner=? ORDER BY id', (owner,)):
            run = json.loads(row['document'])
            content = {key: value for key, value in run.items() if key not in {'candidates', 'operation_ids'}}
            if kind == 'picture':
                content.update(verification_scope='static_only', motion_verified=False, audio_verified=False)
            yield record(kind + '-experiment:' + run['id'], prefix + '_experiment', content)
            for candidate in run['candidates']:
                content = dict(candidate, project_id=run['project_id'], experiment_id=run['id'],
                    verification_scope='static_only' if kind == 'picture' else 'sampled_frames_only',
                    audio_verified=False, model_opinion_is_developer_acceptance=False)
                content['motion_verified' if kind == 'picture' else 'continuous_motion_verified'] = False
                yield record(kind + '-work:' + candidate['id'], prefix + '_work', content)
                description = describe_rendering_method(candidate,
                    goal=run['frozen'].get('goal'), criteria=run['frozen'].get('criteria', []),
                    evidence_scope=content['verification_scope'])
                if description is not None:
                    yield record(kind + '-rendering-method:' + candidate['id'],
                        prefix + '_rendering_method', description)
        for row in db.execute('SELECT document FROM ' + kind + '_operations WHERE owner=? ORDER BY id', (owner,)):
            operation = json.loads(row['document'])
            identity = kind + '-operation:' + operation['id']
            yield record(identity, prefix + '_operation',
                {key: value for key, value in operation.items() if key not in {'input', 'result'}})
            yield record(identity + ':input', prefix + '_operation_input', operation['input'])
            if operation.get('result') is not None:
                yield record(identity + ':result', prefix + '_operation_result', operation['result'])
        if kind == 'video':
            for row in db.execute('SELECT document FROM video_analyses WHERE owner=? ORDER BY id', (owner,)):
                analysis = json.loads(row['document'])
                yield record('video-analysis:' + analysis['id'], 'video_learning_analysis', analysis)
