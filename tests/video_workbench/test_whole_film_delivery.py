"""Follow adopted narrative intent to the author and reviewers without new Agent contracts."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import production_shot_previews, whole_film_delivery as delivery
from video_workbench.production_creative_revision import POLICY_REVISION
from video_workbench.production_film_context import freeze_production_inputs
from video_workbench.production_refinement_driver import ProductionRefinementDriver
from video_workbench.production_refinement_service import ProductionRefinementService
from video_workbench.whole_film_direction import SCHEMA
from test_film_creation_workflow import OWNER as RENDER_OWNER, env as render_env
from test_film_direction import prepare
from test_production_film_runs import OWNER, env, children
from test_production_refinement_driver import baseline, driver, state
from test_production_shot_previews import staged_preview
from test_production_timeline_review import setup_review


def project_for(ids, *, silent=False):
    segments = [dict(segment_id=key, title='章节' + key, understanding='任务' + key)
                for key in dict.fromkeys(ids)]
    plan = dict(schema=SCHEMA, script_sha256=digest(segments), summary='辨别统计口径',
                understanding_goal='区分计划和结果', continuity='先展示一件物品，最后回到开头的疑问。', segments=segments)
    scenes = [dict(id=f'project-{n}', joint_plan=dict(segment_id=f'part-{n}')) for n in range(len(ids))]
    rows = [dict(project_scene_id=s['id'], scene_segment_id=s['joint_plan']['segment_id'], segment_id=key,
                 shot_ids=[f'first-{n}', f'last-{n}']) for n, (s, key) in enumerate(zip(scenes, ids, strict=True))]
    joint = dict(whole_film_direction=dict(plan, sha256=digest(plan)))
    joint['silent_handoff' if silent else 'scene_adaptation'] = dict(scenes=rows)
    return dict(joint_plan=joint, scenes=scenes)


def adopt(project):
    source = project_for(['open', 'close'])['joint_plan']['whole_film_direction']
    project['joint_plan']['whole_film_direction'] = source
    for segment, scene in zip(source['segments'], project['scenes'], strict=True):
        scene.setdefault('joint_plan', {})['segment_id'] = segment['segment_id']
    return source


@pytest.mark.parametrize('silent', [False, True])
def test_scene_mapping_uses_script_neighbours_instead_of_shot_numbers(silent):
    project = project_for(['late', 'early', 'early', 'return'], silent=silent)
    mapped = delivery.freeze(project)
    for scene in ('project-1', 'project-2'):
        description = delivery.scene_notes(mapped, scene)[0]
        assert '"本段":"early"' in description and '"任务":"任务early"' in description
        assert '"前段":["late"' in description and '"后段":["return"' in description
    assert '前段":' not in delivery.scene_notes(mapped, 'project-0')[0]
    assert '后段":' not in delivery.scene_notes(mapped, 'project-3')[0]
    single = delivery.freeze(project_for(['only'], silent=silent))
    assert '任务only' in delivery.scene_notes(single, 'project-0')[0]


@pytest.mark.parametrize('defect', ['digest', 'reorder', 'duplicate', 'missing', 'wrong_id',
                                    'missing_key', 'duplicate_scene', 'invalid_segment', 'duplicate_segment'])
def test_reject_broken_adoption_instead_of_guessing(defect):
    project = project_for(['one', 'two'])
    joint = project['joint_plan']
    rows = joint['scene_adaptation']['scenes']
    if defect == 'digest':
        joint['whole_film_direction']['continuity'] = 'tampered'
    elif defect == 'reorder':
        project['scenes'].reverse()
    elif defect == 'duplicate':
        rows.append(rows[-1])
    elif defect == 'missing':
        rows.pop()
    elif defect == 'missing_key':
        del rows[0]['scene_segment_id']
    elif defect == 'duplicate_scene':
        project['scenes'].append(project['scenes'][-1])
    elif defect == 'invalid_segment':
        rows[0]['segment_id'] = ['one']
    elif defect == 'duplicate_segment':
        plan = joint['whole_film_direction']
        plan['segments'].append(plan['segments'][-1])
        del plan['sha256']
        plan['sha256'] = digest(plan)
    else:
        rows[0]['scene_segment_id'] = 'unknown'
    with pytest.raises(ServiceError, match='direction_changed'):
        delivery.freeze(project)
    assert delivery.freeze(dict(joint_plan={'continuity': 'legacy'})) is None


def test_author_receives_narrative_in_existing_contract_and_preserves_no_cast(env):
    _, project, _ = prepare(env, revision='4')
    with env.store.transaction() as db:
        current = env.store._project(db, OWNER, project['id'])
        plan = adopt(current)
        current['workflow_brief_visual_cast'] = 'none'
        env.store._save(db, current)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
                   (env.joint._binding(current), project['id']))
    result = env.runs.start(OWNER, project['id'], dict(expected_revision=current['revision'],
        joint_plan_version_id='adopted-plan-1', audio_mode='silent', production_scope={'mode': 'trial'}), 'directed')
    env.runs.tick()
    child, = children(env, 'film_module_operations')
    prepared = env.creation.prepare_module(child['id'], env.adapter)['document']
    note = prepared['scene']['instruction']
    assert 'no independent performing character' in note
    assert '任务open' in note and '任务close' in note and plan['continuity'] in note
    with env.store.transaction() as db:
        run = env.runs._read(db, result['id'], OWNER)
    assert run['whole_film_delivery']['plan_sha256'] == plan['sha256']
    revision = child['request']['expected_revision']
    assert env.runs._film_module_request(run, 0, revision) == child['request']
    legacy = deepcopy(run)
    del legacy['whole_film_delivery']
    old = env.runs._film_module_request(legacy, 0, revision)
    assert '任务open' not in old['instruction']
    assert dict(child['request'], instruction=old['instruction']) == old


def test_professional_review_gets_intent_only_after_blind_observation(staged_preview, monkeypatch):
    _, previews, run = staged_preview
    project = project_for(['only'])
    project['scenes'][0]['id'] = project['joint_plan']['scene_adaptation']['scenes'][0]['project_scene_id'] = 'scene'
    run.update(whole_film_delivery=delivery.freeze(project), production_scope=dict(requires_selection=True))
    previews.film = SimpleNamespace(check_git_preview_readiness=lambda: None, git_preview_release='test')
    previews.review = SimpleNamespace(freeze=lambda *a, **kw: kw, advance=lambda *a, **kw:
        dict(state='completed', clip=dict(summary='只见物品', review_id='blind', sampling_manifest_sha256='b' * 64)))
    raw = b'preview'
    packet = dict(snapshot=dict(sha256='d' * 64), manifest=dict(shot_start_frame=24, shot_end_frame=120,
        frame_window=dict(start_frame=18, end_frame=120)))
    monkeypatch.setattr(previews, '_snapshot', lambda *a: packet)
    monkeypatch.setattr(previews, 'render_window', lambda *a: (dict(bytes=len(raw), sha256=sha256(raw).hexdigest()), raw))
    monkeypatch.setattr(production_shot_previews.gpu_render_client, 'plan', lambda *a: None)
    monkeypatch.setattr(production_shot_previews, 'prepare', lambda *a: None)
    monkeypatch.setattr(production_shot_previews, 'shot_sampling', lambda *a: dict(frame_indices=[2, 30], concerns=[]))
    monkeypatch.setattr('video_workbench.production_media_diagnostics.analyze', lambda *a, **kw: {})
    row = previews.reserve(run, 0, 'module')
    previews._render(row, run, dict(revision=1))
    blind = row['review_intent']
    assert blind['independent'] and not blind['narration'] and '任务only' not in str(blind)
    previews._review(row)
    assert row['review_stage'] == 'recall_saved'
    previews._review(row)
    actual = row['review_intent']
    assert row['review_stage'] == 'professional'
    assert '任务only' in actual['visual_relation'] and '只见物品' in actual['visual_relation']
    assert actual['required_visual_checks'] and actual['frame_indices'] == blind['frame_indices']
    row.pop('professional_direction')
    original = previews._freeze_review(row, row['clip'], None)
    assert dict(actual, visual_relation=original['visual_relation'], deadline_at=original['deadline_at']) == original


def test_real_review_freeze_and_targeted_revision_preserve_existing_scope(render_env, tmp_path):
    e = render_env
    with e.store.transaction() as db:
        project = e.store._project(db, RENDER_OWNER, e.project['id'])
        project['joint_plan'] = dict(version_id=e.film['joint_plan_version_id'])
        plan = adopt(project)
        e.store._save(db, project)
        e.project = project
        e.film['content_binding_sha256'] = digest(freeze_production_inputs(e.store, project, film_aware=True))
    source = baseline(e)
    real = driver(e, tmp_path)
    context = real.freeze(RENDER_OWNER, e.project['id'], source)
    assert context['whole_film_delivery']['plan_sha256'] == plan['sha256']
    assert '任务open' in real._timeline_goal(context)
    task = state(context)
    task['creative_revision_policy'] = POLICY_REVISION
    payload = json.loads(real._instruction(context, task, 1))
    assert '"本段":"close"' in payload.pop('whole_film_direction')
    old = deepcopy(context)
    del old['whole_film_delivery']
    assert payload == json.loads(real._instruction(old, task, 1))
    findings = [dict(id='finding-a', problem='遮挡', expected='可读', time_seconds=[0, 1])]
    assert real._timeline_goal(dict(context, verification_findings=findings)) == real._timeline_goal(
        dict(old, verification_findings=findings))


def test_batched_review_keeps_scope_and_routes_writing_to_summary(setup_review):
    review, facade, _ = setup_review
    review.context['whole_film_delivery'] = delivery.freeze(project_for(['opening', 'case', 'ending']))
    review.context['film']['understanding_goal'] = '区分计划和结果'
    review.driver._timeline_goal = lambda ctx: ProductionRefinementDriver._timeline_goal(review.driver, ctx)
    _, batches = review.inputs()
    assert len(batches) == 3
    for _, document, _ in batches:
        assert '任务opening' in document['goal'] and '任务ending' in document['goal']
        assert '只评本批' in document['goal'] and '不列入画面 issues' in document['goal']
        assert document['observation']['audio_available'] is False
    issue = '追问前未引入统计数字，应回到 2.2 旁白稿。'
    facade.collect = lambda *a: dict(summary=issue, issues=[], limitations=['仅依据抽帧。'])
    checksum, authorize = review.prepare()
    review.state['children'][0].update(status='submitting', input_sha256=checksum)
    authorize()
    for _ in range(4):
        result = review.lookup()
        if result['state'] == 'completed':
            break
        for identity in facade.posted:
            facade.stop(identity)
    report = result['output']
    assert issue in report['summary'] and not report['issues']
    assert not report['audio_reviewed'] and not report['continuous_playback_reviewed']
    value = dict(kind='automatic', request={}, review=report, creative_revision_policy=POLICY_REVISION,
                 context=dict(film=dict(scenes=review.context['shot_objectives'])))
    assert ProductionRefinementService._first_changed(value) is None
    report['issues'].append(dict(kind='continuity', severity='minor', start_seconds=26, end_seconds=27))
    assert ProductionRefinementService._first_changed(value) == 1


def test_existing_evidence_and_limits_take_priority():
    mapped = delivery.freeze(project_for(['first', 'second', 'last']))
    notes = delivery.scene_notes(mapped, 'project-1', review=True)
    assert delivery.append_notes('x' * 3499, notes, 3500) == 'x' * 3499
    assert delivery.review_goal('x' * 7999, mapped) == 'x' * 7999
    mapped['continuity'] = '长' * 500
    full, short = delivery.scene_notes(mapped, 'project-1')
    assert len(short) < len(full)
    assert delivery.append_notes('required', [full, short], len(short) + 9) == 'required\n' + short


def test_long_review_preserves_original_constraints_and_ordered_overview():
    mapped = delivery.freeze(project_for([f'id-{n}' for n in range(24)]))
    for segment in mapped['segments']:
        segment.update(task='目的' * 120, title=segment['title'] + '内容' * 36)
    required = 'x' * 7100
    goal = delivery.review_goal(required, mapped)
    assert goal.startswith(required) and len(goal) <= 8000
    assert goal.index('章节id-0') < goal.index('章节id-23')
    assert '不列入画面 issues' in goal
