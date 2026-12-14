"""Only declared producer roles can read producer-specific methods."""
from copy import deepcopy

import pytest

from agent_service.animation_skills_contract import SkillCatalogTools, build_skill_package
from agent_service.contracts import ServiceError, digest
from video_workbench.animation_skill_compatibility import freeze_compatibility, require_method_compatible
from video_workbench.animation_wikiskill_evidence import producer_evidence, publication_records
from video_workbench.manim_method_resources import PRODUCER_REQUIREMENT as MANIM
from video_workbench.python2d_pilot import author_exercise
from video_workbench.python2d_renderer import example_recipe
from video_workbench.python2d_renderer import PRODUCER_REQUIREMENT as PYTHON2D
from test_animation_wikiskill_production import adapter, release


def package(base, producer, host='html-svg'):
    return build_skill_package(skill_id=base['skill_id'], version=1, kind=base['kind'], files=base['files'],
        runtime_requirements=dict(engines=[host], resource_authoring=producer))


def mixed():
    library = release(count=5)
    rows = library['packages']
    subset = deepcopy(PYTHON2D)
    subset['python2d']['libraries'] = {'pillow': PYTHON2D['python2d']['libraries']['pillow']}
    rows[1] = package(rows[1], MANIM)
    rows[2] = package(rows[2], PYTHON2D)
    rows[3] = package(rows[3], subset)
    rows[4] = package(rows[4], subset, 'canvas')
    del library['sha256']
    library['sha256'] = digest(library)
    return library


def test_pinned_mixed_catalog_filters_role_host_and_library_subset(tmp_path):
    library = mixed()
    service = adapter(tmp_path, {'active': library}, [])
    pin = service.pin('owner', 'batch')
    task = dict(resource_authoring=PYTHON2D)
    rows = library['packages']
    subset = rows[3]['runtime_requirements']['resource_authoring']
    for role, producer, expected in [('planning', None, [0]), ('host', None, [0]), ('manim', MANIM, [0, 1]),
                                     ('pillow', subset, [0, 3]), ('python2d', PYTHON2D, [0, 2, 3])]:
        delivery = service.freeze('owner', role, task, ['html-svg'], resource_authoring=producer,
                                  library_binding=pin, discovery_only=role == 'planning')
        assert set(delivery['packages']) == {rows[n]['sha256'] for n in expected}
        assert delivery['retrieval_receipts'][0]['catalog_status'] == 'available'
        tools = SkillCatalogTools(delivery['catalog'], delivery['packages'])
        for n, row in enumerate(rows):
            if n in expected:
                assert tools.search(row['skill_id'])['skills'] and tools.read(row['sha256'])
            else:
                with pytest.raises(ServiceError, match='not_in_snapshot'):
                    tools.read(row['sha256'])
    with pytest.raises(ServiceError, match='frozen_input_changed'):
        service.freeze('owner', 'python2d', task, ['html-svg'], library_binding=pin)
    method = dict(runtime_requirements={}, skill_package=rows[2])
    require_method_compatible(method, assets={}, authoring_libraries={}, resource_authoring=PYTHON2D)
    with pytest.raises(ServiceError, match='dependency_not_admitted'):
        require_method_compatible(method, assets={}, authoring_libraries={}, resource_authoring=subset)


@pytest.mark.parametrize('reason', ['disabled', 'no_release', 'no_match'])
def test_empty_catalog_reason_and_no_enable_on_retry(tmp_path, reason):
    state, calls = {'active': None if reason == 'no_release' else mixed()}, []
    service = adapter(tmp_path, state, calls)
    pin = service.pin('owner', 'batch', use_wikiskill=reason != 'disabled')
    delivery = service.freeze('owner', 'recipe', {}, ['three'], library_binding=pin, resource_authoring=PYTHON2D)
    assert not delivery['packages'] and delivery['retrieval_receipts'][0]['catalog_status'] == reason
    assert bool(calls) == (reason != 'disabled')
    state['active'] = release(2)
    assert delivery == service.freeze('owner', 'recipe', {}, ['three'], library_binding=pin,
                                      resource_authoring=PYTHON2D)


def test_producer_requirement_validation():
    for bad in [{**MANIM, **PYTHON2D}, {'python2d': {'version': '1.0.0', 'libraries': {}}},
                {'python2d': {'version': '1.0.0', 'libraries': {'os': '1.0'}}},
                {'python2d': {'version': '1.0.0', 'libraries': {'pillow': 'latest'}}}]:
        with pytest.raises(ServiceError, match='resource_invalid'):
            package(release(count=1)['packages'][0], bad)
    mismatch = deepcopy(PYTHON2D)
    mismatch['python2d']['libraries']['pillow'] = '0.0.1'
    with pytest.raises(ServiceError, match='dependency_invalid'):
        freeze_compatibility({}, resource_authoring=mismatch)


def test_candidate_scope_not_proof_of_actual_use():
    run = dict(id='commission', frozen=dict(capability_selection=dict(creation=['manim', 'python2d'])),
               adopted_capabilities=dict(creation=['manim']), operations=[])
    candidate = dict(id='candidate')
    evidence = list(producer_evidence(run, candidate, dict(engine='html-svg', engine_status='rendered',
        authoring_tools=[dict(id='manim', status='loaded')])))
    assert evidence[0]['selected_by_plan'] and evidence[0]['host_loading'] == 'observed'
    assert not evidence[1]['selected_by_plan'] and evidence[1]['host_loading'] == 'unverified'
    assert list(producer_evidence(run, candidate, {}))[0]['host_loading'] == 'unverified'


def test_withdrawn_embedded_feedback_is_redacted_in_new_compiler_inputs_only():
    raw = dict(frozen=dict(developer_feedback=[{'id': 'a', 'comment': 'withdrawn opinion'},
                                               {'id': 'b', 'comment': 'retained opinion'}]))
    source = [dict(kind='commission', content=raw, sha256=digest(raw))]
    filtered, = publication_records(source, {'a'})
    assert 'withdrawn opinion' in str(source) and 'withdrawn opinion' not in str(filtered)
    assert 'retained opinion' in str(filtered)
    assert digest(filtered['content']) == filtered['sha256']


def test_pilot_planner_and_author_share_release_but_not_producer_packages(tmp_path):
    library = mixed()
    rows = library['packages']
    rows[0] = build_skill_package(skill_id=rows[0]['skill_id'], version=1, kind='foundation',
        files=rows[0]['files'], runtime_requirements=dict(engines=['canvas']))
    rows[1] = package(rows[1], MANIM, 'canvas')
    rows[2] = package(rows[2], PYTHON2D, 'canvas')
    del library['sha256']
    library['sha256'] = digest(library)
    state, calls = {'active': library}, []

    def plan(task, search, read):
        state['active'] = release(2)
        assert [s['package_sha256'] for s in search()['skills']] == [rows[0]['sha256']]
        read(rows[0]['sha256'])
        return dict(backend='pillow', reason='Use simple flat layers'), []

    def draw(task, search, read):
        assert task['decision']['backend'] == 'pillow'
        assert {s['package_sha256'] for s in search()['skills']} == {rows[i]['sha256'] for i in (0, 4)}
        read(rows[4]['sha256'])
        return example_recipe(80, 48, 4), [rows[4]['sha256']]

    for _ in range(2):
        result = author_exercise(tmp_path/'lab', skills=adapter(tmp_path, state, calls), batch_id='trial',
            owner='owner', project='demo', objective='test', use_wikiskill=True, planner=plan, author=draw)
        record = result['authoring']
        assert record['release_sha256'] == library['sha256']
        assert record['planning']['read_receipts'] and not record['planning']['declared_adopted']
        assert record['writing']['declared_adopted'] == [rows[4]['sha256']]
        assert (tmp_path/'lab'/result['resource_version_id']/'authoring.json').is_file()
    assert result['reused'] == 4 and calls == [('active', 'owner')]


@pytest.mark.parametrize('error', ['python2d_unread_method', 'python2d_backend_changed'])
def test_pilot_rejects_unread_claims_and_silent_backend_changes(tmp_path, error):
    calls = []
    def plan(task, search, read):
        assert not search()['skills']
        return dict(backend='pillow', reason='Flat layers'), []

    def draw(task, search, read):
        return example_recipe(80, 48, 4, backend='skia'), ['a' * 64] if error == 'python2d_unread_method' else []

    with pytest.raises(ServiceError, match=error):
        author_exercise(tmp_path/'lab', skills=adapter(tmp_path, {}, calls), batch_id='trial', owner='owner',
            project='demo', objective='test', use_wikiskill=False, planner=plan, author=draw)
    assert not calls and not (tmp_path/'lab').exists()
