"""M1 review evidence is reused for M2 private revisions, without a model call."""
from copy import deepcopy
from hashlib import sha256

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import canvas_review, canvas_revision
from test_canvas_review import evidence as review_evidence


ACTOR = 'modules/actor/art/character.mjs'
SCENE = 'modules/actor/scene.mjs'
SOURCE = 'export function face(){return "calm"}\nexport function body(){return "blue"}\n'
WINDOWS = {'gait': [0, 2, 4, 6, 8], 'contact': [10, 11, 12]}


def package(source=SOURCE):
    files = {ACTOR: source, SCENE: 'export function renderAt(frame) {}'}
    doc = dict(target={'namespace': 'actor'}, film_context={'fps': 24},
               art_direction={'character_windows': deepcopy(WINDOWS)}, assets={}, constraints={})
    return dict(input_document=doc, input_sha256=digest(doc), result={'module': dict(
        namespace='actor', engine='canvas', files=files,
        files_sha256={p: sha256(s.encode()).hexdigest() for p, s in files.items()})})


def observations(pkg, job):
    actor_sha = pkg['result']['module']['files_sha256'][ACTOR]
    op = dict(job_id=job, input_sha256=pkg['input_sha256'])
    value = review_evidence(op, WINDOWS)
    value['source_sha256'] = actor_sha
    for view in value['views']:
        view['source_sha256'] = actor_sha
    return value


def revision_pair():
    parent = package()
    before = observations(parent, 'author-original')
    start = SOURCE.index('calm')
    control = canvas_revision.freeze('version-1', parent, parent_evidence=before,
        parent_job_id='author-original', actor='director', motivation='澄清眼神',
        scope=['expression'], expected_files_sha256={ACTOR: parent['result']['module']['files_sha256'][ACTOR]},
        source_ranges={ACTOR: [dict(start=start, end=start + len('calm'))]})
    child = package(SOURCE.replace('calm', 'alert'))
    child['input_document']['constraints']['canvas_revision'] = control
    child['input_sha256'] = digest(child['input_document'])
    return parent, before, child, observations(child, 'director-child')


def compare(parent, before, child, after):
    return canvas_revision.verify_observations(parent, child, before, after,
        parent_job_id='author-original', child_job_id='director-child')


def test_m1_review_to_controlled_edit_and_same_scene_observations():
    parent, before, child, after = revision_pair()
    images, proof = canvas_review.sheets(before, dict(input_sha256=parent['input_sha256'],
        character_sha256=before['source_sha256']), 'author-original', WINDOWS)
    assert set(images) == {'blind', 'context'} and proof['frames'] == sorted(set(sum(WINDOWS.values(), [])))
    result = compare(parent, before, child, after)
    assert result['diff']['actor'] == 'director'
    assert result['diff']['redraw_count'] == 1
    assert result['diff']['format_repair_count'] == 0
    assert result['diff']['changes'][0]['path'] == ACTOR
    assert parent['result']['module']['files'][ACTOR] == SOURCE
    assert child['result']['module']['files'][SCENE] == parent['result']['module']['files'][SCENE]


@pytest.mark.parametrize('violation', ['body', 'scene', 'digest', 'timeline', 'image', 'source', 'job', 'missing'])
def test_revision_rejects_scope_or_observation_mismatch(violation):
    parent, before, child, after = revision_pair()
    module = child['result']['module']
    if violation == 'body':
        module['files'][ACTOR] = module['files'][ACTOR].replace('blue', 'red')
        module['files_sha256'][ACTOR] = sha256(module['files'][ACTOR].encode()).hexdigest()
        after['source_sha256'] = module['files_sha256'][ACTOR]
        for view in after['views']:
            view['source_sha256'] = after['source_sha256']
    elif violation == 'scene':
        module['files'][SCENE] += '// changed'
        module['files_sha256'][SCENE] = sha256(module['files'][SCENE].encode()).hexdigest()
    elif violation == 'digest': module['files_sha256'][ACTOR] = '0' * 64
    elif violation == 'timeline':
        child['input_document']['film_context']['fps'] = 30
        child['input_sha256'] = after['input_sha256'] = digest(child['input_document'])
    elif violation == 'image': after['views'][0]['image_sha256s'][0] = '0' * 64
    elif violation == 'source': after['source_sha256'] = before['source_sha256']
    elif violation == 'job': after['job_id'] = 'another-job'
    else: after['views'][-1]['painted_frames'] = []
    with pytest.raises(ServiceError):
        compare(parent, before, child, after)


def test_rollback_checks_actual_source_not_only_the_claimed_hash():
    parent, before, _, _ = revision_pair()
    assert canvas_revision.verify_rollback(parent, before, job_id='author-original')
    parent['result']['module']['files'][ACTOR] += '// tampered'
    with pytest.raises(ServiceError):
        canvas_revision.verify_rollback(parent, before, job_id='author-original')


@pytest.mark.parametrize('violation', ['stale-digest', 'foreign-path', 'parent-evidence', 'overlap'])
def test_edit_is_frozen_against_parent_and_declared_range(violation):
    parent = package()
    before = observations(parent, 'author-original')
    paths = {ACTOR: parent['result']['module']['files_sha256'][ACTOR]}
    ranges = {ACTOR: [dict(start=0, end=8)]}
    if violation == 'stale-digest': paths[ACTOR] = '0' * 64
    elif violation == 'foreign-path':
        paths = {SCENE: parent['result']['module']['files_sha256'][SCENE]}
        ranges = {SCENE: [dict(start=0, end=8)]}
    elif violation == 'parent-evidence': before['job_id'] = 'another-job'
    else: ranges[ACTOR].append(dict(start=4, end=9))
    with pytest.raises(ServiceError):
        canvas_revision.freeze('version-1', parent, parent_evidence=before,
            parent_job_id='author-original', actor='author', motivation='改善', scope=['expression'],
            expected_files_sha256=paths, source_ranges=ranges)


def test_format_repair_is_counted_separately_and_cannot_hide_a_redraw():
    parent = package()
    before = observations(parent, 'author-original')
    control = canvas_revision.freeze('version-1', parent, parent_evidence=before,
        parent_job_id='author-original', actor='author', motivation='统一换行',
        scope=['whole'], expected_files_sha256={ACTOR: parent['result']['module']['files_sha256'][ACTOR]},
        kind='format')
    child = package(SOURCE.replace('\n', '\r\n'))
    child['input_document']['constraints']['canvas_revision'] = control
    child['input_sha256'] = digest(child['input_document'])
    result = compare(parent, before, child, observations(child, 'director-child'))
    assert result['diff']['redraw_count'] == 0 and result['diff']['format_repair_count'] == 1
    changed = package(SOURCE.replace('calm', 'alert'))
    changed['input_document']['constraints']['canvas_revision'] = control
    changed['input_sha256'] = digest(changed['input_document'])
    with pytest.raises(ServiceError):
        compare(parent, before, changed, observations(changed, 'director-child'))


def test_private_agent_http_views_feed_m2_comparison(tmp_path):
    """Use actual Agent ASGI routes and storage; no models or simulated HTTP peer."""
    from fastapi.testclient import TestClient
    from agent_service.client import AgentClient
    from agent_service.store import Store
    from agent_service.api import ApiSettings, create_app
    from agent_service.contracts import Principal, ProfilePolicy, ProfileRegistry, validate_workspace_task

    TOKEN, OTHER = 'a' * 40, 'b' * 40
    profile = ProfilePolicy('workspace-task.v1', 'r1', 'pi', 'runtime-r1', 'sha256:' + 'a' * 64,
        enabled=True, task_validator=validate_workspace_task, supports_inputs=True)
    settings = ApiSettings({TOKEN: Principal('tenant-a', 'ppt-service', frozenset({profile.name})),
                            OTHER: Principal('tenant-b', 'ppt-service', frozenset({profile.name}))})
    class Ready:
        def ready(self, policy): return True
    request_body = dict(api_version='1', profile=profile.name, profile_revision='r1',
                        business_ref='project-stage-1', task={'prompt': 'synthetic'}, timeout_seconds=300)

    parent, before, child, after = revision_pair()
    store = Store('sqlite:///' + str(tmp_path / 'agent.db'), allow_sqlite=True)
    store.initialize()
    jobs = []
    for key, evidence in [('original', before), ('child', after)]:
        store.submit('tenant-a', 'ppt-service', key, request_body, profile.pins())
        job = store.claim(lease_seconds=300)
        evidence['job_id'], evidence['attempt_id'] = job['job_id'], job['attempt_id']
        store.finish(job['job_id'], job['attempt_id'], job['fence'], dict(state='completed'), [],
                     stopped=True, character_views=evidence)
        jobs.append(job['job_id'])
    # Re-freeze with the actual Agent evidence identities and bind the child input to it.
    start = SOURCE.index('calm')
    control = canvas_revision.freeze('version-1', parent, parent_evidence=before,
        parent_job_id=jobs[0], actor='director', motivation='澄清眼神', scope=['expression'],
        expected_files_sha256={ACTOR: parent['result']['module']['files_sha256'][ACTOR]},
        source_ranges={ACTOR: [dict(start=start, end=start+4)]})
    child['input_document']['constraints']['canvas_revision'] = control
    child['input_sha256'] = after['input_sha256'] = digest(child['input_document'])
    # The fixture's completed child was recorded before this input existed; write a fresh job
    # so the bytes fetched over the real route are the bytes used by the comparator.
    store.submit('tenant-a', 'ppt-service', 'child-final', request_body, profile.pins())
    final = store.claim(lease_seconds=300)
    after['job_id'], after['attempt_id'] = final['job_id'], final['attempt_id']
    store.finish(final['job_id'], final['attempt_id'], final['fence'], dict(state='completed'), [],
                 stopped=True, character_views=after)
    app = create_app(settings, store, ProfileRegistry([profile]), {'pi': Ready()})
    try:
        with TestClient(app) as service:
            with AgentClient('http://testserver', TOKEN, transport=service._transport) as client:
                p, c = client.character_views(jobs[0]), client.character_views(final['job_id'])
                result = canvas_revision.verify_observations(parent, child, p, c,
                    parent_job_id=jobs[0], child_job_id=final['job_id'])
                assert result['diff']['redraw_count'] == 1
            with AgentClient('http://testserver', OTHER, transport=service._transport) as other:
                with pytest.raises(ServiceError):
                    other.character_views(jobs[0])
    finally:
        store.engine.dispose()


def test_long_repetitive_source_stays_within_single_granted_span():
    from agent_service.canvas_revision import validate_change
    source='x'*30000+'calm'+'x'*30000
    parent=package(source); before=observations(parent,'parent')
    control=canvas_revision.freeze('v',parent,parent_evidence=before,parent_job_id='parent',
        actor='author',motivation='expression',scope=['expression'],
        expected_files_sha256={ACTOR:parent['result']['module']['files_sha256'][ACTOR]},
        source_ranges={ACTOR:[dict(start=30000,end=30004)]})
    changed=package(source[:30000]+'alert'+source[30004:])
    assert validate_change(control,parent['result']['module'],changed['result']['module'])['redraw_count']==1
    outside=package('y'+source[1:30000]+'alert'+source[30004:])
    with pytest.raises(ServiceError,match='range_violation'):
        validate_change(control,parent['result']['module'],outside['result']['module'])


def test_multiple_distant_ranges_are_bounded_and_noop_is_not_a_format_repair():
    from agent_service.canvas_revision import validate_change
    source='a'+('x'*9000)+'b'
    parent=package(source); before=observations(parent,'parent')
    args=dict(parent_evidence=before,parent_job_id='parent',actor='author',motivation='two regions',
              scope=['expression'],expected_files_sha256={ACTOR:parent['result']['module']['files_sha256'][ACTOR]},
              source_ranges={ACTOR:[dict(start=0,end=1),dict(start=len(source)-1,end=len(source))]})
    control=canvas_revision.freeze('v',parent,**args)
    changed=package('c'+source[1:-1]+'d')
    with pytest.raises(ServiceError,match='comparison_too_large'):
        validate_change(control,parent['result']['module'],changed['result']['module'])
    control['kind']='format'
    with pytest.raises(ServiceError,match='no_change'):
        validate_change(control,parent['result']['module'],parent['result']['module'])
