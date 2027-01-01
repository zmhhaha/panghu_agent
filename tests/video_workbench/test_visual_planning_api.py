"""Editing the art direction at step four must preserve approved writing and the recording clock."""
import pytest

from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from test_recording_first_api import recording_run
from test_split_plan_editorial import Reviewer
from test_staged_joint_plan_api import creative_result
from video_workbench.joint_plan_editorial_stages import queue_writing


@pytest.fixture(autouse=True)
def _use_current_visual_setting(monkeypatch):
    # The default fake LLM always assumes "Blue task cards." Real storyboards
    # echo the visual setting hash supplied for their frozen style.
    def result(document):
        response = creative_result(document)
        script, _, board = (entry['result'] for entry in response['stages'])
        source = document['planning_input']
        if style := source['project']['style']:
            board['visual_setting_sha256'] = visual_setting_sha256(source, dict(script, visual_style=style))
        return response

    monkeypatch.setattr('test_recording_first_api.creative_result', result)


def _plan(run):
    response = run.client.get(f'/api/v1/projects/{run.project["id"]}/joint-plan')
    assert response.status_code == 200, response.text
    return response.json()


def _record(run, *, await_visuals=True):
    assert not _plan(run)['operation'].get('visual_planning')
    assert run.action('start').status_code == 200
    run.workflow.tick()
    run.workflow.tick()
    assert run.recording()['status'] == 'awaiting_confirmation'
    fields = {'await_visuals': True} if await_visuals else {}
    response = run.action('confirm_timeline', **fields)
    assert response.status_code == 200, response.text
    assert run.recording()['status'] == 'confirmed'
    return run.store.operation(run.operation_id)['staged']['recording_timeline']


def _submit(run, style, token):
    return run.client.post(run.path + '/visual-planning', json=dict(token=token, style=style))


def _start_visuals(run, style, *, new_candidate):
    from agent_service.profiles.video_joint_plan_direction import ACTOR_STAGING_GUIDANCE
    operation = _plan(run)['operation']
    source_id = run.operation_id
    source_document = run.store.operation(source_id)['document']
    settings = operation['visual_planning']
    assert settings['token'] and settings['requires_grant'] is new_candidate
    response = _submit(run, style, settings['token'])
    assert response.status_code == 202, response.text
    current = response.json()
    assert (current['id'] != run.operation_id) is new_candidate
    assert _submit(run, style, settings['token']).status_code == 409
    run.operation_id = current['id']
    run.path = '/api/v1/joint-plan-operations/' + run.operation_id
    run.workflow.tick()
    assert run.staged().get('awaiting_step') == 'storyboard', _plan(run)['operation']
    board = list(run.independent.inputs.values())[-1]
    script, narration = (entry['result'] for entry in board['prior'])
    original_script, original_narration = (entry['result'] for entry in operation['staged']['creative_steps'][:2])
    assert script == dict(original_script, visual_style=style)
    assert narration == original_narration
    assert board['creative_input']['planning_input']['project']['style'] == style
    creative_input = board['creative_input']
    assert (creative_input['binding']['whole_film_direction']
            == run.store.operation(source_id)['staged']['binding']['whole_film_direction'])
    if creative_input['planning_input'].get('visual_cast') == 'none':
        assert 'actor_staging_guidance' not in creative_input['binding']
    else:
        assert creative_input['binding']['actor_staging_guidance'] == ACTOR_STAGING_GUIDANCE
    if new_candidate:
        assert run.store.operation(source_id)['document'] == source_document
    assert len(run.speech.calls) == 1
    return board['creative_input']['recording_timeline']


def _cancel(run):
    assert run.client.post(run.path + '/cancel').status_code == 200
    run.workflow.tick()
    cancelled = _plan(run)['operation']
    assert cancelled['status'] == 'cancelled'
    assert cancelled['visual_planning']['pending']
    assert cancelled['staged']['recording_first']['status'] == 'confirmed'
    unit, = cancelled['staged']['recording_first']['units']
    preview = run.client.get(unit['audio_url'])
    assert preview.status_code == 200 and preview.content == run.speech.data


@pytest.mark.parametrize('fork', [False, True])
def test_visual_cast_only_brief_edit_reuses_confirmed_recordings(tmp_path, fork):
    with recording_run(tmp_path) as run:
        timeline = _record(run)
        if fork:
            _cancel(run)
        original = run.store.operation(run.operation_id)
        path = f'/api/projects/{run.project["id"]}'
        project = run.client.get(path).json()
        response = run.client.patch(path + '/workflow/brief', json=dict(
            expected_revision=project['revision'], script=project['script'],
            style=project.get('style', ''), visual_cast='none'))
        assert response.status_code == 409, response.text
        assert run.store.operation(run.operation_id) == original
        visual = _plan(run)['operation']['visual_planning']
        response = run.client.post(run.path + '/visual-planning', json=dict(
            token=visual['token'], style=visual['style'], visual_cast='none'))
        assert response.status_code == 202, response.text
        project = run.client.get(path).json()
        assert project['workflow_brief_visual_cast'] == 'none'
        assert project['workflow_brief_confirmed']
        op = _plan(run)['operation']
        updated = run.store.operation(op['id'])
        assert updated['document']['visual_cast'] == 'none'
        assert 'actor_staging_guidance' not in updated['staged']['binding']
        assert 'actor_staging_guidance' in original['staged']['binding']
        assert updated['staged']['recording_timeline'] == timeline
        assert (updated['staged']['independent']['steps']['narration']['stage']['result']
                == original['staged']['independent']['steps']['narration']['stage']['result'])
        assert len(run.speech.calls) == 1
        run.workflow.tick()
        assert list(run.independent.inputs.values())[-1]['step'] == 'storyboard'
        assert 'actor_staging_guidance' not in list(run.independent.inputs.values())[-1]['creative_input']['binding']
        assert len(run.speech.calls) == 1


def test_confirm_recording_waits_for_art_direction_and_keeps_writing_approval(tmp_path):
    reviewer = Reviewer(tmp_path)
    with recording_run(tmp_path, editorial_gateway=reviewer) as run:
        run.workflow.tick()
        run.confirm('narration')
        approval = run.store.operation(run.operation_id)['script_review']
        timeline = _record(run)
        run.workflow.tick()
        waiting = _plan(run)['operation']
        assert waiting['status'] == 'running'
        assert waiting['staged']['awaiting_step'] == 'visual_planning'
        settings = waiting['visual_planning']
        assert settings['pending'] and settings['style'] == 'Blue task cards.'
        assert settings == _plan(run)['operation']['visual_planning']
        assert run.independent.submits == 2 and not run.technical.submits
        for invalid in ('', '  ', 'x' * 1201):
            assert _submit(run, invalid, settings['token']).status_code == 422
        assert _submit(run, 'Other style', '0' * 64).status_code == 409
        style = '手绘水彩，人物动作清晰，暖色调。'
        assert _start_visuals(run, style, new_candidate=False) == timeline
        run.confirm('storyboard')
        run.workflow.tick()
        run.workflow.tick()
        plan = _plan(run)
        assert plan['operation']['status'] == 'completed', plan['operation']
        assert plan['versions'][0]['result']['visual_style'] == style
        narrative = plan['versions'][0]['whole_film_direction']
        assert narrative['script_sha256'] == plan['operation']['staged']['creative_steps'][0]['output_sha256']
        assert [row['draft']['review_kind'] for row in reviewer.documents] == ['script', 'storyboard']
        context = reviewer.documents[-1]['draft']['staged_context']
        assert context['script_approval']['operation_id'] == approval['operation_id']
        assert context['recording_timeline'] == timeline
        assert run.recording()['alignment_calls'] == 1


def test_cancelled_visuals_resume_without_rewriting_recording_or_realigning(tmp_path):
    with recording_run(tmp_path) as run:
        timeline = _record(run)
        _cancel(run)
        original = run.store.operation(run.operation_id)
        assert _start_visuals(run, 'Paper cutouts.', new_candidate=True) == timeline
        assert run.store.operation(original['id']) == original
        assert run.recording()['units'][0]['grant_id']
        assert run.recording()['alignment_calls'] == 0
        _cancel(run)
        assert _plan(run)['operation']['visual_planning']['style'] == 'Paper cutouts.'
        assert _start_visuals(run, 'Pencil sketch.', new_candidate=True) == timeline
        assert [row['step'] for row in run.independent.inputs.values()] == [
            'script', 'narration', 'storyboard', 'storyboard']
        assert not run.technical.submits


def test_interrupted_visual_replan_rechecks_unapproved_text_only_on_explicit_submit(tmp_path):
    reviewer = Reviewer(tmp_path)
    with recording_run(tmp_path, editorial_gateway=reviewer) as run:
        run.workflow.tick()
        run.confirm('narration')
        timeline = _record(run)
        # A pre-existing visual candidate could be cancelled while its reused
        # text was being checked. It has a clock but no completed approval.
        with run.store.store.transaction() as db:
            op = run.store._op(db, run.operation_id)
            op.pop('script_review')
            op['staged']['independent'].pop('awaiting_step')
            op['visual_replan'] = dict(trailing_seconds_by_segment={'task': 4})
            queue_writing(op, reused=True)
            run.store._write_op(db, op)
        _cancel(run)
        run.workflow.tick()
        cancelled = _plan(run)['operation']
        assert cancelled['script_review']['status'] == 'cancelled'
        assert len(reviewer.documents) == 1 and run.independent.submits == 2
        response = _submit(run, 'Ink drawing.', cancelled['visual_planning']['token'])
        assert response.status_code == 202, response.text
        run.workflow.tick()
        run.workflow.tick()
        current = _plan(run)['operation']
        assert current['script_review']['status'] == 'approved'
        assert len(reviewer.documents) == 2 and run.independent.submits == 2
        run.workflow.tick()
        assert _plan(run)['operation']['staged']['awaiting_step'] == 'storyboard'
        board = list(run.independent.inputs.values())[-1]
        assert board['creative_input']['recording_timeline'] == timeline
        assert len(run.speech.calls) == 1


def test_visual_changes_freeze_an_independent_method_catalog(tmp_path):
    from agent_service.animation_skills_contract import freeze_skill_catalog
    from agent_service.contracts import digest
    from video_workbench.mixed_rendering import planning_method_task

    class Catalog:
        def freeze(self, owner, consumer_id, task, engines, **kwargs):
            return dict(catalog=freeze_skill_catalog([], recipient_owner=owner, consumer_id=consumer_id,
                task_sha256=digest(task), allowed_engines=engines))

    with recording_run(tmp_path) as run:
        _record(run)
        run.workflow.method_adapter = Catalog()
        _start_visuals(run, 'Watercolor.', new_candidate=False)
        original = run.store.operation(run.operation_id)['document']['skill_catalog']
        _cancel(run)
        _start_visuals(run, 'Line art.', new_candidate=True)
        document = run.store.operation(run.operation_id)['document']
        revised = document['skill_catalog']
        assert revised['consumer_id'] != original['consumer_id']
        assert revised['task_sha256'] != original['task_sha256']
        assert revised['task_sha256'] == digest(planning_method_task(document))


def _adopt(run, version, head, **fields):
    path = f'/api/v1/projects/{run.project["id"]}/joint-plan'
    facts = version['fact_review']
    checked = run.client.post(f'{path}/{version["id"]}/confirm-facts', json=dict(
        expected_revision=_plan(run)['project_revision'], review_sha256=facts['review_sha256'],
        fact_ids=[row['id'] for row in facts['facts']]))
    assert checked.status_code == 200, checked.text
    response = run.client.post(path + '/adopt', json=dict(
        version_id=version['id'], expected_head_version_id=head, expected_revision=_plan(run)['project_revision'],
        **fields))
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize('previous_director', [False, True])
def test_existing_adopted_recording_can_get_new_art_direction_without_editing_the_brief(tmp_path, monkeypatch, previous_director):
    from copy import deepcopy
    from video_workbench import visual_planning
    from agent_service.profiles.video_joint_plan_direction import DIRECTION_PROMPT_SHA256S
    from agent_service.profiles.video_storyboard_narrative import STORYBOARD_NARRATIVE_REVISION

    if previous_director:
        revise = visual_planning.revise

        def from_older_release(db, source, *args, **kwargs):
            source = deepcopy(source)
            binding = source['staged']['binding']
            binding['direction_prompt_sha256s'] = dict(storyboard='b' * 64, technical='d' * 64)
            binding.pop('storyboard_narrative_revision', None)
            frozen = deepcopy(binding)
            result = revise(db, source, *args, **kwargs)
            assert binding == frozen
            assert result['staged']['binding']['direction_prompt_sha256s'] == DIRECTION_PROMPT_SHA256S
            assert result['staged']['binding']['storyboard_narrative_revision'] == STORYBOARD_NARRATIVE_REVISION
            return result

        monkeypatch.setattr(visual_planning, 'revise', from_older_release)
    with recording_run(tmp_path) as run:
        timeline = _record(run, await_visuals=False)
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        first, = _plan(run)['versions']
        original = _adopt(run, first, None)
        assert not _plan(run)['operation']['visual_planning']['pending']
        assert _start_visuals(run, 'Warm pastel illustration.', new_candidate=True) == timeline
        assert _plan(run)['operation']['visual_planning']['pending']
        assert _plan(run)['head_version_id'] == first['id']
        run.confirm('storyboard')
        run.workflow.tick()
        plan = _plan(run)
        assert plan['operation']['status'] == 'completed', plan['operation']
        second = next(row for row in plan['versions'] if row['id'] == plan['operation']['version_id'])
        assert second['result']['visual_style'] == 'Warm pastel illustration.'
        assert not second.get('trailing_seconds_by_segment')
        revised = _adopt(run, second, first['id'])
        assert not _plan(run)['operation']['visual_planning']['pending']
        assert revised['script'] == original['script']
        assert revised.get('workflow_brief_generation') == original.get('workflow_brief_generation')
        assert not revised.get('workflow_needs_plan')
        for key in ('audio_sha256', 'alignment_sha256', 'audio_seconds', 'trailing_seconds'):
            assert (revised['joint_plan']['recording_adoption']['recordings'][0][key]
                    == original['joint_plan']['recording_adoption']['recordings'][0][key])
        assert len(run.speech.calls) == 1 and run.technical.submits == 2


@pytest.mark.parametrize('changed', ['brief', 'audio'])
def test_visual_edit_rechecks_recording_and_project_before_dispatch(tmp_path, changed):
    with recording_run(tmp_path) as run:
        _record(run)
        _cancel(run)
        token = _plan(run)['operation']['visual_planning']['token']
        if changed == 'brief':
            path = f'/api/projects/{run.project["id"]}'
            project = run.client.get(path).json()
            response = run.client.patch(path + '/workflow/brief', json=dict(
                expected_revision=project['revision'], script='A new story.', style=project.get('style', '')))
            assert response.status_code == 200, response.text
            assert not _plan(run)['operation'].get('visual_planning')
        else:
            with run.store.store.transaction() as db:
                db.execute("UPDATE candidate_recordings SET wav=? WHERE operation_id=? AND kind='official'",
                           (b'changed', run.operation_id))
        assert _submit(run, 'A new style.', token).status_code == 409
        run.workflow.tick()
        assert _plan(run)['operation']['id'] == run.operation_id
        assert run.independent.submits == 2 and len(run.speech.calls) == 1


def test_explicit_hold_confirmation_reopens_visuals_with_original_take(tmp_path):
    with recording_run(tmp_path) as run:
        _record(run, await_visuals=False)
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        source = run.recording()
        settings = _plan(run)['operation']['visual_planning']
        hold = dict(segment_id='task', event_id='trailing', position='after', seconds=4)
        result = run.client.post(run.path + '/visual-planning', json=dict(
            token=settings['token'], style='Line art.', confirmed_holds=[hold]))
        assert result.status_code == 202, result.text
        run.operation_id = result.json()['id']
        run.path = '/api/v1/joint-plan-operations/' + run.operation_id
        staged = run.store.operation(run.operation_id)['staged']
        assert staged['recording_first']['timeline_sha256'] != source['timeline_sha256']
        assert staged['recording_first']['holds'] == [hold]
        assert staged['recording_first']['units'][0]['audio_sha256'] == source['units'][0]['audio_sha256']
        assert len(run.speech.calls) == 1
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        plan = _plan(run)
        version = next(v for v in plan['versions'] if v['id'] == plan['operation']['version_id'])
        project = _adopt(run, version, None)
        assert project['scenes'][0]['trailing_seconds'] == 4
