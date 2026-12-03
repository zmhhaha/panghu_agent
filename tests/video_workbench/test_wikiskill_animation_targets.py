"""Discover archived case bytes and carry an exact read into normal planning."""
from copy import deepcopy

import pytest

from agent_service.animation_skills_contract import SkillCatalogTools
from agent_service.contracts import ServiceError, digest
from video_workbench.joint_plan_store import JointPlanStore
from video_workbench.store import Store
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
