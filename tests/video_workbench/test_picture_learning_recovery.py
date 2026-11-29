"""Explicit still-source recovery preserves failed content and bypasses authorship."""
from copy import deepcopy
import json
from types import SimpleNamespace
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.animation_creation_http import CreationHTTPServer
from test_picture_learning_service import system, start, finish
from test_scene_space_learning_service import system as scene_system
from test_animation_method_http import serving, TOKEN
from test_evaluation_skill_business import UnavailableRepository


OWNER = 'developer'


def failed_render(work, *, scene=False):
    service, author, reviewer, renderer = work
    if scene:
        renderer.prepare_error = 'scene_material_smoothing_invalid'
    else:
        renderer.fail = True
    project, _ = start(service, max_rounds=1)
    failed = finish(service, project)
    prior = service.store.read('experiments', OWNER, failed['latest_experiment_id'])
    operation = service.store.read('operations', OWNER, prior['operation_ids'][-1])
    candidate = prior['candidates'][-1]
    assert prior['state'] == 'failed' and prior['stage'] == 'render' and prior['stop_proven'] is True
    body = dict(request_id=uuid4().hex, failed_experiment_id=prior['id'], operation_id=operation['id'],
        operation_input_sha256=operation['input_sha256'], origin=dict(kind='candidate', sha256=candidate['source_sha256']),
        source=deepcopy(candidate['source']), method=deepcopy(candidate['method']),
        reason='Explicit technical repair preserving this reference and requested still image.')
    return failed, prior, operation, body


@pytest.mark.parametrize('scene', [False, True])
def test_picture_source_recovery_retains_content_and_scene_custody_without_video_fields(
        request, scene):
    work = request.getfixturevalue('scene_system' if scene else 'system')
    service, author, reviewer, renderer = work
    project, prior, operation, body = failed_render(work, scene=scene)
    calls = len(author.submissions)
    renderer.fail = False
    if scene: renderer.prepare_error = None
    accepted = service.recover_source(OWNER, project['id'], body)
    run = service.store.read('experiments', OWNER, accepted['latest_experiment_id'])
    assert run['mode'] == 'source_recovery' and run['stage'] == 'render'
    assert run['budget'] == dict(max_rounds=1, max_seconds=3600)
    for key in ('goal', 'criteria', 'references', 'reference_ids', 'library_binding', 'knowledge_snapshot', 'use_wikiskill'):
        assert run['frozen'][key] == prior['frozen'][key]
    assert run['source_recovery']['model_authorship_claimed'] is False
    assert run['source_recovery']['operator_supplied'] is True
    candidate = run['candidates'][0]
    assert candidate['source'] == body['source'] and 'author_operation_id' not in candidate
    assert 'sound_events' not in candidate and 'duration_seconds' not in run['frozen']
    if scene:
        assert candidate['scene_space']['plan'] is not None
        assert candidate['scene_space']['world'] == prior['candidates'][-1]['scene_space']['world']
    binding = deepcopy(run['source_recovery_evaluation_skill_binding'])
    service.evaluation_skills = UnavailableRepository()
    completed = finish(service, accepted)
    assert completed['state'] == 'completed' and len(author.submissions) == calls and len(reviewer.submissions) == 1
    assert reviewer.jobs[reviewer.submissions[0]]['evaluation_skill_binding'] == binding
    assert service.store.read('experiments', OWNER, prior['id']) == prior
    assert service.store.read('operations', OWNER, operation['id']) == operation
    assert service.recover_source(OWNER, project['id'], body)['latest_experiment_id'] == run['id']
    assert completed['adopted_candidate_id'] is None


@pytest.mark.parametrize('change', ['source-sha', 'origin', 'input', 'goal', 'sound', 'unproven', 'owner'])
def test_picture_source_recovery_refuses_changed_custody_or_video_fields_before_work(system, change):
    service = system[0]
    project, prior, _, body = failed_render(system)
    owner = OWNER
    if change == 'source-sha': body['source']['files']['scene.js'] += '\n// unsigned change'
    elif change == 'origin': body['origin']['sha256'] = 'f'*64
    elif change == 'input': body['operation_input_sha256'] = 'f'*64
    elif change == 'goal': body['goal'] = 'A different painting'
    elif change == 'sound': body['sound_events'] = []
    elif change == 'unproven':
        prior['stop_proven'] = False; service.store.put('experiments', prior)
    else: owner = 'another-owner'
    with pytest.raises(ServiceError):
        service.recover_source(owner, project['id'], body)
    assert len(service.store.list('experiments', OWNER, project_id=project['id'])) == 1
    assert len(system[1].submissions) == len(system[3].calls) == 1


def test_private_picture_source_recovery_preserves_owner_and_replays_one_attempt(system):
    service = system[0]
    project, _, _, body = failed_render(system)
    with serving(CreationHTTPServer(SimpleNamespace(), TOKEN, pump=False, picture_service=service)) as server:
        url = 'http://127.0.0.1:'+str(server.server_port)+'/api/picture-lab/projects/'+project['id']+'/recover-source'
        def request(owner):
            return Request(url, data=json.dumps(body).encode(), method='POST', headers={
                'Authorization': 'Bearer '+TOKEN, 'X-Animation-Creation-Owner': owner, 'Content-Type': 'application/json'})
        with pytest.raises(HTTPError) as error:
            urlopen(request('other-owner'), timeout=10)
        assert error.value.code == 404
        with urlopen(request(OWNER), timeout=10) as response:
            accepted = json.load(response); assert response.status == 202
        with urlopen(request(OWNER), timeout=10) as response:
            assert json.load(response)['latest_experiment_id'] == accepted['latest_experiment_id']
    assert len(service.store.list('experiments', OWNER, project_id=project['id'])) == 2


@pytest.mark.parametrize('kind', [[], {}])
def test_picture_recovery_origin_kind_must_be_a_string_without_internal_error(system, kind):
    service = system[0]
    project, _, _, body = failed_render(system)
    body['origin']['kind'] = kind
    with pytest.raises(ServiceError, match='picture_learning_recovery_origin_invalid') as error:
        service.recover_source(OWNER, project['id'], body)
    assert error.value.status == 422
    assert len(service.store.list('experiments', OWNER, project_id=project['id'])) == 1


def test_large_historical_reference_recovers_completed_author_source_without_another_author(
        system, tmp_path, monkeypatch):
    import base64
    import hashlib
    from PIL import Image
    import io
    from video_workbench.visual_sampling import VisualSamplingService
    from test_native_sampling import receipt
    service, author, reviewer, renderer = system
    stream = io.BytesIO(); Image.new('RGB', (1500, 2100), '#e9e7db').save(stream, 'PNG')
    raw = stream.getvalue(); checksum = hashlib.sha256(raw).hexdigest()
    ref = service.upload_reference(OWNER, dict(request_id=uuid4().hex, file_name='old-poster.png',
        mime_type='image/png', content_base64=base64.b64encode(raw).decode()))
    row = service.store.read('references', OWNER, ref['id'])
    # Reproduce the retained pre-fix reference/author input; this is fixture construction only.
    row.update(observed_sha256=checksum, observed_mime_type='image/png')
    service.store.put('references', row)
    refresh = service._refresh_still_frozen
    monkeypatch.setattr(service, '_refresh_still_frozen', lambda *args: [])
    author.receipt_missing = True
    project = service.start(OWNER, dict(request_id=uuid4().hex, title='Retained poster',
        goal='Preserve the actual original poster geometry and material.', criteria=['Keep the original structure.'],
        reference_ids=[ref['id']], width=320, height=180, use_wikiskill=False, max_rounds=1, max_seconds=900))
    failed = finish(service, project)
    old = service.store.read('experiments', OWNER, failed['latest_experiment_id'])
    operation = service.store.read('operations', OWNER, old['operation_ids'][-1])
    assert old['stage'] == 'author' and old['state'] == 'failed' and old['candidates'] == []
    assert author._job(operation['job_id'])['state'] == 'completed'
    original = author.collect(operation['job_id'], operation['input_sha256'], operation['input'])
    monkeypatch.setattr(service, '_refresh_still_frozen', refresh)
    service.sampling_service = VisualSamplingService(tmp_path/'shared-sampling')
    def delivered(job_id):
        document = reviewer._job(job_id)['document']
        files = next(files for candidate, files in reviewer.uploads if candidate == document)
        return receipt(document['observation']['frames'], files)
    reviewer.model_frame_receipt = delivered
    body = dict(request_id=uuid4().hex, failed_experiment_id=old['id'], operation_id=operation['id'],
        operation_input_sha256=operation['input_sha256'], origin=dict(kind='author_result', sha256=digest(original)),
        source=deepcopy(original['source']), method=deepcopy(original['method']),
        reason='Recover the already completed author; derive a bounded copy from the unchanged original reference.')
    accepted = service.recover_source(OWNER, project['id'], body)
    run = service.store.read('experiments', OWNER, accepted['latest_experiment_id'])
    derived = run['frozen']['references'][0]
    assert derived['sha256'] == checksum and derived['id'] == row['id']
    assert derived['observed_sha256'] != checksum and derived['observed_mime_type'] == 'image/jpeg'
    document = service._document(run, 'create'); service.protocol.validate_input(document)
    assert document['observation']['frames'][0]['sha256'] == derived['observed_sha256']
    provenance = run['source_recovery']['reference_observation_derivation']
    assert provenance['original'][0]['observed_sha256'] == checksum
    assert provenance['recovered'][0]['observed_sha256'] == derived['observed_sha256']
    assert provenance['derivations'][0]['sampling_ref'] == derived['sampling_ref']
    assert run['frozen']['goal'] == old['frozen']['goal'] and run['frozen']['criteria'] == old['frozen']['criteria']
    service.evaluation_skills = UnavailableRepository()
    completed = finish(service, accepted)
    assert completed['state'] == 'completed'
    assert len(author.submissions) == len(renderer.calls) == len(reviewer.submissions) == 1
    assert reviewer.jobs[reviewer.submissions[0]]['evaluation_skill_binding'] == run['source_recovery_evaluation_skill_binding']
    assert service.store.read('references', OWNER, row['id']) == row
    assert service.store.read('experiments', OWNER, old['id']) == old
    assert service.store.read('operations', OWNER, operation['id']) == operation
