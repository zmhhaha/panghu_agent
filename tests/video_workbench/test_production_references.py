"""Cross-shot references keep source identity, ranges and a dependency graph."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_references import (FOLLOW_UP_SCHEMA,
    SOURCE_IDENTITY_FIELDS, ProductionReferenceStore)
from video_workbench.store import Store


OWNER = 'local-developer'


def mode_data(mode):
    if mode == 'frame_replay':
        return dict(clip_sha256='b' * 64, crop=None)
    if mode == 'action_replay':
        return dict(parameters_sha256='c' * 64, seed='seed-1', anchors=['anchor-1'])
    return dict(object_id='shoe', art_pack_sha256='d' * 64,
        state_sha256='e' * 64, allowed_changes=['color'])


def request(mode='frame_replay', *, source_project='project-1', target_project=None,
            source_shot='shot-1', target_shot='shot-2', source_segment='segment-a',
            target_segment='segment-b', approval='approved',
            input_sha256='a' * 64, source_end=24, target_end=24,
            mapping=None, grant_id='grant-1'):
    target_project = target_project or source_project
    cross = source_project != target_project
    return dict(mode=mode,
        source=dict(project_id=source_project, run_id='run-1', version_id='module-1',
            segment_id=source_segment, shot_id=source_shot, input_sha256=input_sha256,
            approval=dict(status=approval, ref='selection-1'),
            source_range=dict(start_frame=0, end_frame=source_end, clock='shot'),
            mode_data=mode_data(mode)),
        target=dict(project_id=target_project, segment_id=target_segment, shot_id=target_shot,
            target_range=dict(start_frame=0, end_frame=target_end, clock='shot'),
            event_mapping=mapping or [dict(source_frame=0, target_frame=0),
                dict(source_frame=min(12, source_end - 1),
                    target_frame=min(12, target_end - 1))]),
        bounds=dict(source_frame_count=48, target_frame_count=48),
        authorization=dict(cross_project=cross,
            grant_id=grant_id if cross else None))


def setup(tmp_path, projects=1):
    store = Store(tmp_path / 'references.db')
    references = ProductionReferenceStore(store)
    created = []
    for index in range(projects):
        created.append(store.create_project(OWNER, dict(title=f'project-{index + 1}',
            script='write')))
    return references, created


def for_project(project, mode='frame_replay', **kwargs):
    kwargs.setdefault('source_project', project['id'])
    kwargs.setdefault('target_project', project['id'])
    return request(mode, **kwargs)


def test_all_three_modes_are_recorded_with_ranges_and_event_mapping(tmp_path):
    references, (project,) = setup(tmp_path)
    created = []
    for mode in ('frame_replay', 'action_replay', 'object_reentry'):
        reference = references.create(OWNER, project['id'],
            for_project(project, mode, target_shot='target-' + mode), 'reference-' + mode)
        assert reference['mode'] == mode and reference['available'] is True
        assert reference['source']['source_range']['clock'] == 'shot'
        assert reference['target']['target_range']['end_frame'] == 24
        assert reference['target']['event_mapping'][0] == dict(source_frame=0, target_frame=0)
        created.append(reference)
    assert references.get(OWNER, created[0]['id']) == created[0]
    assert references.list(OWNER, project['id']) == created


def test_unapproved_and_continued_sources_cannot_be_formal_references(tmp_path):
    references, (project,) = setup(tmp_path)
    for index, status in enumerate(('draft', 'continued', 'unselected')):
        with pytest.raises(ServiceError, match='production_reference_source_not_approved'):
            references.create(OWNER, project['id'],
                for_project(project, approval=status), f'reference-unapproved-{index}')


def test_cross_project_reference_requires_a_grant_and_project_ownership(tmp_path):
    references, (first, second) = setup(tmp_path, projects=2)
    with pytest.raises(ServiceError, match='production_reference_cross_project_grant_required'):
        references.create(OWNER, second['id'],
            request(source_project=first['id'], target_project=second['id'], grant_id=None),
            'reference-cross-missing')
    same = request(source_project=first['id'], target_project=first['id'])
    same['authorization'] = dict(cross_project=True, grant_id='grant-1')
    with pytest.raises(ServiceError, match='production_reference_authorization_invalid'):
        references.create(OWNER, first['id'], same, 'reference-same-grant')
    created = references.create(OWNER, second['id'],
        request(source_project=first['id'], target_project=second['id'], grant_id='grant-1'),
        'reference-cross')
    assert created['authorization']['grant_id'] == 'grant-1'
    graph = references.graph(OWNER, second['id'])
    assert len(graph['nodes']) == 2


def test_out_of_bounds_ranges_and_non_monotonic_mapping_are_rejected(tmp_path):
    references, (project,) = setup(tmp_path)
    with pytest.raises(ServiceError, match='production_reference_range_invalid'):
        references.create(OWNER, project['id'],
            for_project(project, source_end=49), 'reference-source-over')
    with pytest.raises(ServiceError, match='production_reference_range_invalid'):
        references.create(OWNER, project['id'],
            for_project(project, target_end=49), 'reference-target-over')
    with pytest.raises(ServiceError, match='production_reference_event_mapping_invalid'):
        references.create(OWNER, project['id'],
            for_project(project, mapping=[dict(source_frame=20, target_frame=20),
                dict(source_frame=10, target_frame=24)]), 'reference-mapping-order')
    with pytest.raises(ServiceError, match='production_reference_event_mapping_invalid'):
        references.create(OWNER, project['id'],
            for_project(project, mapping=[dict(source_frame=30, target_frame=30)]),
            'reference-mapping-range')
    missing = for_project(project)
    missing['source']['mode_data'].pop('clip_sha256')
    with pytest.raises(ServiceError, match='production_reference_mode_data_invalid'):
        references.create(OWNER, project['id'], missing, 'reference-mode-data')


def test_self_reference_and_dependency_cycles_are_rejected(tmp_path):
    references, (project,) = setup(tmp_path)
    with pytest.raises(ServiceError, match='production_reference_cycle'):
        references.create(OWNER, project['id'], for_project(project, source_shot='same',
            target_shot='same',
            target_segment='segment-a'),
            'reference-self')
    references.create(OWNER, project['id'], for_project(project, source_shot='a',
        target_shot='b'),
        'reference-a-b')
    references.create(OWNER, project['id'], for_project(project, source_shot='b',
        target_shot='c',
        source_segment='segment-b', target_segment='segment-c'), 'reference-b-c')
    with pytest.raises(ServiceError, match='production_reference_cycle'):
        references.create(OWNER, project['id'], for_project(project, source_shot='c',
            target_shot='a',
            source_segment='segment-c', target_segment='segment-a'),
            'reference-c-a')


def test_same_source_version_cannot_change_its_input_digest_between_references(tmp_path):
    references, (project,) = setup(tmp_path)
    references.create(OWNER, project['id'], for_project(project), 'reference-source-one')
    with pytest.raises(ServiceError, match='production_reference_source_changed'):
        references.create(OWNER, project['id'], for_project(project, target_shot='shot-3',
            input_sha256='f' * 64), 'reference-source-two')


def test_project_graph_returns_edges_and_topological_order(tmp_path):
    references, (project,) = setup(tmp_path)
    references.create(OWNER, project['id'], for_project(project, source_shot='a',
        target_shot='b'),
        'reference-graph-a')
    references.create(OWNER, project['id'], for_project(project, source_shot='b',
        target_shot='c',
        source_segment='segment-b', target_segment='segment-c'), 'reference-graph-b')
    graph = references.graph(OWNER, project['id'])
    assert graph['schema'] == 'video.production-reference-graph.v1'
    assert len(graph['edges']) == 2
    order = [row['shot_id'] for row in graph['order']]
    assert order.index('a') < order.index('b') < order.index('c')


def test_source_impact_lists_all_targets_and_upgrade_does_not_rewrite_references(tmp_path):
    references, (first, second) = setup(tmp_path, projects=2)
    same = references.create(OWNER, first['id'], for_project(first, target_shot='shot-2'),
        'reference-impact-same')
    references.create(OWNER, second['id'],
        request(source_project=first['id'], target_project=second['id'],
            target_shot='shot-3', grant_id='grant-1'), 'reference-impact-cross')
    identity = dict(project_id=first['id'], run_id='run-1', version_id='module-1',
        segment_id='segment-a', shot_id='shot-1')
    report = references.impact(OWNER, identity)
    assert report['count'] == 2
    assert {row['target']['project_id'] for row in report['references']} == {
        first['id'], second['id']}
    assert report['input_sha256'] == 'a' * 64
    upgraded = references.upgrade_impact(OWNER, identity, 'f' * 64)
    assert upgraded['changed'] is True
    assert upgraded['current_input_sha256'] == 'a' * 64
    assert upgraded['new_input_sha256'] == 'f' * 64
    assert references.get(OWNER, same['id'])['source']['input_sha256'] == 'a' * 64
    assert references.upgrade_impact(OWNER, identity, 'a' * 64)['changed'] is False
    unused = references.impact(OWNER, dict(identity, shot_id='shot-unused'))
    assert unused['count'] == 0 and unused['targets'] == []


def test_reference_routes_record_and_read_a_reference(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='reference', script='write')).json()
        created = client.post(f"/api/v1/projects/{project['id']}/production-references",
            json=for_project(project),
            headers={'Idempotency-Key': 'reference-http-create'})
        assert created.status_code == 201, created.text
        reference = created.json()
        listed = client.get(f"/api/v1/projects/{project['id']}/production-references")
        assert listed.status_code == 200 and listed.json()['references'] == [reference]
        read = client.get(f"/api/v1/production-references/{reference['id']}")
        assert read.status_code == 200 and read.json() == reference
        graph = client.get(f"/api/v1/projects/{project['id']}/production-references/graph")
        assert graph.status_code == 200 and graph.json()['edges'][0]['reference_id'] == reference['id']
        impact = client.post(
            f"/api/v1/projects/{project['id']}/production-references/impact",
            json=dict(source={key: reference['source'][key] for key in (
                'project_id', 'run_id', 'version_id', 'segment_id', 'shot_id')}))
        assert impact.status_code == 200, impact.text
        assert impact.json()['count'] == 1
        upgraded = client.post(
            f"/api/v1/projects/{project['id']}/production-references/impact",
            json=dict(source={key: reference['source'][key] for key in (
                'project_id', 'run_id', 'version_id', 'segment_id', 'shot_id')},
                new_input_sha256='f' * 64))
        assert upgraded.status_code == 200 and upgraded.json()['changed'] is True
        object_payload = request('object_reentry', source_project=project['id'],
            target_project=project['id'], target_shot='target-object')
        object_payload['source']['mode_data']['allowed_changes'] = ['scale']
        object_reference = client.post(
            f"/api/v1/projects/{project['id']}/production-references",
            json=object_payload, headers={'Idempotency-Key': 'reference-http-object'})
        assert object_reference.status_code == 201, object_reference.text
        rejected = client.post(
            f"/api/v1/production-references/{object_reference.json()['id']}/check-change",
            json=dict(changes={'color': 'red'}))
        assert rejected.status_code == 409
        accepted = client.post(
            f"/api/v1/production-references/{object_reference.json()['id']}/check-change",
            json=dict(changes={'scale': 1.1}))
        assert accepted.status_code == 200 and accepted.json()['accepted'] is True


def test_reference_follow_up_records_explicit_decision_and_keeps_references(tmp_path):
    references, (project,) = setup(tmp_path)
    created = references.create(OWNER, project['id'], for_project(project),
        'reference-follow-up-1')
    source = {key: created['source'][key] for key in SOURCE_IDENTITY_FIELDS}
    follow = references.follow_up(OWNER, project['id'], dict(source=source,
        new_input_sha256='f' * 64,
        reason='Review approved the new source.'), 'reference-follow-up-1')
    assert follow['schema'] == FOLLOW_UP_SCHEMA
    assert follow['source'] == source
    assert follow['current_input_sha256'] == 'a' * 64
    assert follow['new_input_sha256'] == 'f' * 64
    assert follow['changed'] is True
    assert follow['reference_ids'] == [created['id']]
    assert follow['targets'][0]['shot_id'] == created['target']['shot_id']
    assert follow['seams'][0]['target_range'] == created['target']['target_range']
    assert follow['reason'] == 'Review approved the new source.'
    assert follow['status'] == 'recorded'
    assert references.get(OWNER, created['id']) == created
    assert references.get_follow_up(OWNER, follow['id']) == follow
    assert references.list_follow_ups(OWNER, project['id']) == [follow]


def test_reference_follow_up_is_idempotent_and_rejects_unchanged_source(tmp_path):
    references, (project,) = setup(tmp_path)
    created = references.create(OWNER, project['id'], for_project(project),
        'reference-follow-up-idem')
    source = {key: created['source'][key] for key in SOURCE_IDENTITY_FIELDS}
    payload = dict(source=source, new_input_sha256='f' * 64,
        reason='Review approved the new source.')
    first = references.follow_up(OWNER, project['id'], payload,
        'reference-follow-up-idem')
    again = references.follow_up(OWNER, project['id'], payload,
        'reference-follow-up-idem')
    assert again['id'] == first['id']
    with pytest.raises(ServiceError, match='production_reference_idempotency_conflict'):
        references.follow_up(OWNER, project['id'], dict(payload,
            reason='A different decision.'), 'reference-follow-up-idem')
    with pytest.raises(ServiceError, match='production_reference_follow_up_unchanged'):
        references.follow_up(OWNER, project['id'], dict(payload,
            new_input_sha256='a' * 64), 'reference-follow-up-unchanged')
    with pytest.raises(ServiceError, match='production_reference_follow_up_nothing'):
        references.follow_up(OWNER, project['id'], dict(payload,
            source=dict(source, shot_id='shot-unused')), 'reference-follow-up-none')


def test_reference_follow_up_only_includes_the_requested_target_project(tmp_path):
    references, (first, second) = setup(tmp_path, projects=2)
    first_ref = references.create(OWNER, first['id'], for_project(first),
        'reference-follow-up-scope-1')
    second_ref = references.create(OWNER, second['id'], request('frame_replay',
        source_project=first['id'], target_project=second['id'],
        target_shot='target-2', grant_id='grant-1'),
        'reference-follow-up-scope-2')
    source = {key: first_ref['source'][key] for key in SOURCE_IDENTITY_FIELDS}
    first_follow = references.follow_up(OWNER, first['id'], dict(source=source,
        new_input_sha256='f' * 64, reason='Follow up the first target.'),
        'reference-follow-up-scope-1')
    second_follow = references.follow_up(OWNER, second['id'], dict(source=source,
        new_input_sha256='e' * 64, reason='Follow up the second target.'),
        'reference-follow-up-scope-2')
    assert first_follow['reference_ids'] == [first_ref['id']]
    assert {row['project_id'] for row in first_follow['targets']} == {first['id']}
    assert second_follow['reference_ids'] == [second_ref['id']]
    assert {row['project_id'] for row in second_follow['targets']} == {second['id']}


def test_reference_follow_up_http_routes(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='references',
            script='write')).json()
        created = client.post(
            f"/api/v1/projects/{project['id']}/production-references",
            json=for_project(project),
            headers={'Idempotency-Key': 'reference-follow-up-http-create'})
        assert created.status_code == 201, created.text
        reference = created.json()
        source = {key: reference['source'][key] for key in SOURCE_IDENTITY_FIELDS}
        follow = client.post(
            f"/api/v1/projects/{project['id']}/production-references/follow-up",
            json=dict(source=source, new_input_sha256='f' * 64,
                reason='Review approved the new source.'),
            headers={'Idempotency-Key': 'reference-follow-up-http-1'})
        assert follow.status_code == 201, follow.text
        listed = client.get(
            f"/api/v1/projects/{project['id']}/production-reference-follow-ups")
        assert listed.status_code == 200
        assert listed.json()['follow_ups'] == [follow.json()]
        read = client.get(
            f"/api/v1/production-reference-follow-ups/{follow.json()['id']}")
        assert read.status_code == 200 and read.json() == follow.json()
