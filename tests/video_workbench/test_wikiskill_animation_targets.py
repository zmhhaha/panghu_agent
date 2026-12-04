"""Discover archived case bytes and carry an exact read into normal planning."""
from copy import deepcopy
import json

import pytest

from agent_service.animation_skills_contract import SkillCatalogTools, build_skill_package
from agent_service.contracts import ServiceError, digest
from video_workbench.joint_plan_store import JointPlanStore
from video_workbench.store import Store
from video_workbench import wikiskill_animation_targets as targets
from video_workbench.wikiskill_animation_targets import animation_target_index, append_planning_target_hints
from video_workbench.wikiskill_video_catalog import _package
from test_animation_wikiskill_production import adapter, release
from test_production_runs import OWNER, seed


def example_release():
    value = release(count=1)
    cases = [dict(id='case-' + engine, title=title, goal='辨认共同起点和不同去向',
        technique='成对释放并记录共同起点', engine=engine, score=91,
        observation='抽帧显示两条路线', limitation='连续运动还有待验证',
        review_sha256='c' * 64, comparison={'output': {'sha256': 'd' * 64}},
        sources={'video-work:case-' + engine: 'e' * 64})
        for engine, title in [('canvas', '同源不同路'), ('three', '共享起点和两条路径')]]
    package, index = _package('motion-effects', 1, cases, 'skill-0')
    value['packages'].append(package)
    value['index'].append(index)
    value.pop('sha256')
    value['sha256'] = digest(value)
    return value, package


def test_targets_preserve_release_evidence_and_exact_attachment_identity():
    value, package = example_release()
    before = deepcopy(value)
    response = animation_target_index(value, q='同一起点', target='common-origin-branching', engine='canvas')
    assert len(response['matches']) == 1
    row, = response['matches']
    assert row['id'] == 'case-canvas' and row['skill_id'] == package['skill_id']
    assert row['package_sha256'] == package['sha256']
    assert row['engine'] == 'canvas' and row['version'] == 1
    assert row['evidence_summary'] == '抽帧显示两条路线' and row['limitation'] == '连续运动还有待验证'
    scope = row['production_scope']
    assert scope['verified_scope'] == 'sampled_output' and scope['evidence_kind'] == 'sampled_frames_only'
    assert 'canvas' in scope['applicability'] and '异题材迁移需另验' in scope['limitations']
    assert row['path'] == 'references/cases-01.md'
    assert row['id'] in package['files'][row['path']]
    assert animation_target_index(value, q='斐波那契')['matches'] == []
    assert animation_target_index(None)['matches'] == []
    assert value == before
    with pytest.raises(ServiceError, match='target_query_invalid'):
        animation_target_index(value, engine='webgl')
    value['sha256'] = '0' * 64
    with pytest.raises(ServiceError, match='release_changed'):
        animation_target_index(value)


def test_target_hints_keep_full_user_instruction_when_it_fills_the_planning_input():
    release, _ = example_release()
    instruction = '说明文字' * 500
    document = dict(project={'title': '两条路线'}, brief={'goal': '同一起点'},
        instruction=instruction, allowed_engines=['canvas'])
    assert append_planning_target_hints(document, release, instruction) is False
    assert document['instruction'] == instruction


def rebuild_root(value, files):
    root = value['packages'][0]
    result = dict(value, packages=[build_skill_package(skill_id=root['skill_id'], version=root['version'],
        kind=root['kind'], runtime_requirements=root['runtime_requirements'], files=files), *value['packages'][1:]])
    result.pop('sha256', None)
    return dict(result, sha256=digest(result))


def test_frozen_objective_index_and_planner_do_not_use_changed_live_classification(monkeypatch):
    legacy, _ = example_release()
    candidate = targets.freeze_animation_objectives(legacy)
    root_files = candidate['packages'][0]['files']
    value = rebuild_root(candidate, root_files)
    assert legacy['packages'][0]['files'].keys() < root_files.keys()
    guide = root_files[targets.GROUP_GUIDE]
    assert all(heading in guide for heading in ('动画组入口', '理解目标', '表现目标', '技法与案例', '采用与验证'))
    index = json.loads(root_files[targets.OBJECTIVE_INDEX])
    assert index['schema'] == 'video.animation-wikiskill-objectives.v1'
    assert any(row['id'] == 'case-canvas' and row['evidence_scope'] == 'sampled_frames_only' for row in index['entries'])
    monkeypatch.setattr(targets, 'target_catalogue', lambda _: [])
    monkeypatch.setattr(targets, '_relations', lambda _: [])
    response = animation_target_index(value, q='从同一处出发', engine='canvas', target='common-origin-branching')
    assert [(row['id'], row['path']) for row in response['matches']] == [('case-canvas', 'references/cases-01.md')]
    assert animation_target_index(legacy, q='从同一处出发')['matches'] == []
    document = dict(project={'title': '无关题材'}, brief={'goal': '从同一处出发'}, instruction='', allowed_engines=['canvas'])
    assert append_planning_target_hints(document, value, '')
    assert 'case-canvas' in document['instruction']

    index['entries'][0]['path'] = 'references/missing.md'
    corrupt = rebuild_root(value, {**root_files, targets.OBJECTIVE_INDEX: json.dumps(index)})
    with pytest.raises(ServiceError, match='objective_index_invalid'):
        animation_target_index(corrupt)


def test_publication_scope_is_bound_to_sample_evidence_and_reads_legacy_gaps():
    value, package = example_release()
    candidate = targets.freeze_animation_objectives(value, include_production_scope=True)
    files = candidate['packages'][0]['files']
    index = json.loads(files[targets.OBJECTIVE_INDEX])
    assert index['schema'] == 'video.animation-wikiskill-objectives.v2'
    assert index['production_scope']['case']['verified_scope'] == 'sampled_output'
    assert '## 选用边界' in files[targets.GROUP_GUIDE]
    assert candidate['packages'][1] == package
    scoped = rebuild_root(candidate, files)
    assert [row['production_scope'] for row in animation_target_index(scoped)['matches']] == [
        row['production_scope'] for row in animation_target_index(value)['matches']]

    index['production_scope']['case']['verified_scope'] = 'approved_transfer'
    corrupt = rebuild_root(scoped, {**files, targets.OBJECTIVE_INDEX: json.dumps(index)})
    with pytest.raises(ServiceError, match='objective_index_invalid'):
        animation_target_index(corrupt)

    case_page = 'references/cases-01.md'
    legacy_case = {**package['files'], case_page: package['files'][case_page].replace('- Output sample', '- Sample')}
    rebuilt = build_skill_package(skill_id=package['skill_id'], version=package['version'], kind=package['kind'],
                                  runtime_requirements=package['runtime_requirements'], files=legacy_case)
    historical = rebuild_root(dict(value, packages=[value['packages'][0], rebuilt]), value['packages'][0]['files'])
    assert {row['production_scope']['verified_scope'] for row in animation_target_index(historical)['matches']
            if row['kind'] == 'case'} == {'not_documented'}
    with pytest.raises(ServiceError, match='objective_index_invalid'):
        targets.freeze_animation_objectives(historical, include_production_scope=True)


@pytest.mark.parametrize('use_wikiskill', [True, False])
def test_normal_planner_freezes_readable_case_hints_and_replays_the_same_release(tmp_path, use_wikiskill):
    original, package = example_release()
    state, calls = dict(active=original, recent={original['id']: original}), []
    service = adapter(tmp_path / 'library', state, calls)
    store = Store(tmp_path / 'business.db')
    joint = JointPlanStore(store, skill_adapter=service)
    joint.allowed_engines = ['canvas']
    project = seed(store, joint)
    request = dict(expected_revision=project['revision'],
        brief=dict(audience='', goal='同一起点，展示两条不同的路线', tone='precise'),
        instruction='九秒内讲清楚。', use_wikiskill=use_wikiskill)
    public = joint.start(OWNER, project['id'], request, 'target-aware-plan')
    document = joint.operation(public['id'])['document']
    state['active'] = release(2)
    assert joint.start(OWNER, project['id'], request, 'target-aware-plan') == public
    prepared = joint.prepare(public['id'], service)
    assert prepared['document']['instruction'] == document['instruction']
    assert prepared['input_sha256'] == digest(prepared['document'])
    assert document['instruction'].startswith(request['instruction'])
    if use_wikiskill:
        expected_read = f"Case case-canvas {package['sha256']} references/cases-01.md"
        assert expected_read in document['instruction']
        assert 'case-three' not in document['instruction']
        catalog = prepared['document']['skill_catalog']
        bundle = service.get_bundle(OWNER, 'video-joint-plan:' + public['id'], catalog['sha256'])
        tools = SkillCatalogTools(catalog, bundle['packages'])
        assert 'case-canvas' in tools.read(package['sha256'], 'references/cases-01.md')['text']
        assert calls == [('active', OWNER)]
    else:
        assert document['instruction'] == request['instruction']
        assert calls == []
