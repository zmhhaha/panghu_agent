"""Admitted writing review precedes recording, a separate review uses the final timeline."""
from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_joint_plan_editorial as profile
from combined_review_fixture import repository
from test_joint_plan_api import EditorialGateway, Gateway, start
from test_recording_first_api import recording_run
from test_staged_joint_plan_api import StagedGateway
from test_staged_joint_plan_independent_api import IndependentGateway
from video_workbench import joint_plan_editorial_stages as reviews, whole_film_direction
from video_workbench.app import create_app
from video_workbench.joint_plan_editorial_gateway import JointPlanEditorialAgentGateway
from video_workbench.joint_plan_editorial_review import _review_direction


class Reviewer(EditorialGateway):
    def __init__(self, root, **kwargs):
        super().__init__('approve', **kwargs)
        self.documents = []
        self.root = root
        self.skill_repository = repository(root)
        self.finding = dict(severity='blocking', category='meaning', shot_id=None,
            evidence='[task] A task enters the queue.', impact='Missing step', recommendation='Explain queue order')

    freeze_skill = JointPlanEditorialAgentGateway.freeze_skill

    def submit(self, operation_id, document, deadline_at, input_ref=None):
        assert operation_id not in self.jobs
        self.documents.append(deepcopy(document))
        adapter = JointPlanEditorialAgentGateway(None)
        raw = adapter._document_bytes(document)
        task = adapter._task(document, input_ref['sha256'])
        root = self.root / operation_id / 'inputs'
        root.mkdir(parents=True)
        (root / profile.INPUT_NAME).write_bytes(raw)
        agent = profile.VideoJointPlanEditorialProfile()
        assert agent._input(root.parent, task) == adapter._model_input(document)
        prompt = agent.build_prompt(task)
        assert all(text in prompt for text in task['evaluation_skill_binding']['files'].values())
        job = dict(job_id=str(uuid4()), state='running')
        self.jobs[operation_id] = job
        if self.lose_response:
            raise ServiceError('service_timeout', 504)
        return job

    def collect(self, job_id, checksum, document):
        assert document == self.documents[-1]
        report = dict(verdict=self.verdict, summary='Review of the submitted evidence', findings=[])
        if self.verdict == 'revise':
            report['findings'].append(deepcopy(self.finding))
        return JointPlanEditorialAgentGateway.result_validator(
            dict(schema_version=profile.OUTPUT_SCHEMA, input_sha256=checksum, skill_sha256=document['skill_sha256'],
                 review=report), checksum, document)


def test_real_recording_flow_has_two_frozen_jobs_and_no_paid_retry(tmp_path):
    reviewer = Reviewer(tmp_path, lose_response=True)
    with recording_run(tmp_path, editorial_gateway=reviewer) as run:
        op = lambda: run.store.operation(run.operation_id)
        assert op()['editorial_review']['review_kind'] == 'script'
        assert 'awaiting_step' not in run.staged()
        assert run.action('start').status_code == 409 and not run.speech.calls
        run.workflow.tick()
        assert op()['editorial_review']['status'] == 'submission_unknown'
        reviewer.lose_response = False
        run.workflow.tick()
        assert op()['script_review']['status'] == 'approved', op()['error']
        initial = op()['script_review']
        assert initial['skill']['skill_id'] == 'script-editorial-review'
        assert len(reviewer.documents) == 1 and reviewer.documents[0]['draft']['shots'] == []
        assert 'actor_staging_guidance' not in reviewer.documents[0]['brief']
        assert reviewer.documents[0]['draft']['narration']['segments'][0]['recording_hint']
        run.confirm('narration')
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        assert op()['editorial_review']['review_kind'] == 'storyboard'
        assert 'resource_planning' not in op()
        assert run.store.update_editorial(run.operation_id, {}, terminal='approved',
            review_operation_id=initial['operation_id']) is None
        run.workflow.tick()
        assert op()['status'] == 'completed', op()['error']
        assert len(reviewer.documents) == 2 and len(run.speech.calls) == 1
        board = reviewer.documents[1]
        frozen = op()['staged']['binding']['whole_film_direction']
        for document, key in zip(reviewer.documents, ('writing_review', 'visual_review'), strict=True):
            assert document['brief']['instruction'] == op()['user_instruction']
            assert document['brief']['whole_film_direction'] == dict(schema=whole_film_direction.SCHEMA,
                excerpt_source='narration', transitions=[], **{key: frozen[key]})
        from agent_service.profiles.video_joint_plan_direction import ACTOR_STAGING_GUIDANCE
        assert board['brief']['actor_staging_guidance'] == ACTOR_STAGING_GUIDANCE
        assert board['evaluation_skill_binding']['skill_id'] == 'storyboard-editorial-review'
        context = board['draft']['staged_context']
        assert 'whole_film_direction' not in context['frozen_brief']
        assert context['frozen_brief']['actor_staging_guidance'] == ACTOR_STAGING_GUIDANCE
        assert context['script_approval']['operation_id'] == initial['operation_id']
        assert context['recording_timeline'] == op()['staged']['recording_timeline']
        assert context['recording_timeline']['segments'][0]['duration_seconds'] == 13
        assert context['stages'][-1]['step'] == 'technical'
        context['recording_timeline_sha256'] = 'b' * 64
        with pytest.raises(ServiceError):
            profile.validate_input(JointPlanEditorialAgentGateway._model_input(board))


def test_queued_writing_review_binds_policy_and_preserves_a_legacy_digest(tmp_path):
    reviewer = Reviewer(tmp_path)
    with recording_run(tmp_path, editorial_gateway=reviewer) as run:
        op = run.store.operation(run.operation_id)
        review = run.workflow.editorial_review
        op['staged']['binding']['whole_film_direction']['writing_review'] = 'Changed after queuing.'
        with pytest.raises(ServiceError, match='editorial_draft_changed'):
            review._document(op)
        del op['staged']['binding']['whole_film_direction']
        legacy = reviews.writing_draft(op)
        checksum = legacy.pop('sha256')
        assert checksum == digest(dict(operation_id=op['id'], input_sha256=op['input_binding_sha256'],
            planning_input_sha256=digest(op['document']), draft=legacy))
        op['editorial_review']['draft_sha256'] = checksum
        legacy_input = review._document(op)
        assert 'whole_film_direction' not in legacy_input['brief']
        op['staged']['binding']['whole_film_direction'] = {'schema': 'unknown'}
        assert review._document(op) == legacy_input


def test_transition_excerpts_fit_remaining_wire_budget_without_trimming_source(tmp_path):
    frozen = whole_film_direction.guidance(silent=False)
    staged = dict(binding=dict(whole_film_direction=frozen))
    adapter = JointPlanEditorialAgentGateway(None)
    before, after = '甲' * 245 + '说完。', '回到昨天。' + '乙' * 245
    scripts = [dict(segment_id=key) for key in ('last', 'first')]
    narration = [dict(scripts[0], narration=before), dict(scripts[1], narration=after)]
    draft = dict(review_kind='script', shots=[], sha256='a' * 64, audio_mode='narrated',
        script=dict(segments=scripts), narration=dict(segments=narration), source='')
    original = adapter.document(dict(title='倒叙'), draft, Reviewer(tmp_path).freeze_skill()['script'])
    criteria = dict(schema=frozen['schema'], writing_review=frozen['writing_review'])
    for length in (240, 64, 0, None):
        expected = deepcopy(original)
        if length is not None:
            context = expected['brief']['whole_film_direction'] = dict(criteria)
            if length:
                context.update(excerpt_source='narration', transitions=[
                    dict(previous=dict(segment_id='last', excerpt=before[-length:]),
                         next=dict(segment_id='first', excerpt=after[:length]))])
        filler = 'x' * (profile.INPUT_MAX_BYTES - len(adapter._document_bytes(expected)))
        submitted = deepcopy(original)
        submitted['draft']['source'] = expected['draft']['source'] = filler
        actual = _review_direction(submitted, staged)
        assert actual == expected
        assert len(adapter._document_bytes(actual)) == profile.INPUT_MAX_BYTES


def test_writing_rejection_blocks_confirm_and_recheck_fences_old_job(tmp_path, monkeypatch):
    from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_result
    from test_recording_first_api import RecordingGateway

    first = 'A task enters the queue.'
    question = 'Where did the other 638 tasks go?'
    corrected = 'A worker accepts it.'
    original = RecordingGateway.collect

    def writing(self, job_id, checksum, document):
        if document['step'] == 'script':
            script = original(self, job_id, checksum, document)['stage']['result']
            script['segments'].append(dict(script['segments'][0], segment_id='question', title='Acceptance',
                                           understanding='A worker takes the task.'))
            return make_creative_step_result(document, script)
        text = corrected if 'feedback' in document else question
        return make_creative_step_result(document, dict(segments=[
            dict(segment_id=segment_id, narration=line, pronunciation={}, duration_seconds=5,
                 recording_hint=dict(multi_shot_expected=False, unit_plan='single', reason='', break_offsets=[]))
            for segment_id, line in [('task', first), ('question', text)]]))

    monkeypatch.setattr(RecordingGateway, 'collect', writing)
    reviewer = Reviewer(tmp_path)
    reviewer.verdict = 'revise'
    reviewer.finding.update(evidence='[question] ' + question, impact=f'[task] {first} 尚未提出被追问的数字。',
                            recommendation='退回 2.2，补足追问前的铺垫。')
    with recording_run(tmp_path, editorial_gateway=reviewer) as run:
        run.workflow.tick()
        state = run.store.public_operation('local-developer', run.operation_id)
        assert state['script_review']['status'] == 'revision_required'
        transition, = reviewer.documents[0]['brief']['whole_film_direction']['transitions']
        assert transition == dict(previous=dict(segment_id='task', excerpt=first),
                                  next=dict(segment_id='question', excerpt=question))
        assert state['script_review']['report']['findings'] == [reviewer.finding]
        for invented in ('[wrong] ' + first, '[task] fabricated passage', '[task] ' + question,
                         f'[task] {first} [question] {question}'):
            report = deepcopy(state['script_review']['report'])
            report['findings'][0]['evidence'] = invented
            with pytest.raises(ServiceError, match='evidence_invalid'):
                profile.validate_review(report, reviewer.documents[0])
        path = run.path + '/creative-step/narration'
        sha = state['staged']['creative_steps'][-1]['output_sha256']
        assert run.client.post(path, json=dict(action='confirm', expected_output_sha256=sha)).status_code == 409
        assert run.action('start').status_code == 409 and not run.speech.calls
        assert run.client.post(path, json=dict(action='revise', expected_output_sha256=sha,
            notes=['补足追问前的铺垫。'])).status_code == 200
        reviewer.verdict = 'approve'
        run.workflow.tick()
        assert 'script_review' not in run.store.operation(run.operation_id)
        run.workflow.tick()
        run.confirm('narration')
        op = run.store.operation(run.operation_id)
        assert op['script_review']['operation_id'] != op['script_review_history'][0]['operation_id']
        assert len(reviewer.jobs) == 2 and not run.speech.calls
        changed, = reviewer.documents[1]['brief']['whole_film_direction']['transitions']
        assert changed['previous'] == transition['previous'] and changed['next']['excerpt'] == corrected


def test_auto_mode_waits_for_writing_before_storyboard(tmp_path):
    reviewer = Reviewer(tmp_path)
    independent = IndependentGateway('creative')
    app = create_app(db_path=tmp_path / 'app.db', local_mode=True, background=False,
        joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
        staged_creative_gateway=StagedGateway('creative'), staged_technical_gateway=StagedGateway('technical'),
        staged_independent_enabled=True, staged_independent_gateway=independent,
        joint_plan_editorial_enabled=True, joint_plan_editorial_gateway=reviewer, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = app.state.joint_plan_store.store.create_project('local-developer', dict(
            title='Queue', script='A worker accepts a task.', style='Blue task cards.',
            production_mode='motion', workflow_mode='automatic', workflow_brief_confirmed=True))
        started = start(client, project)
        assert started.status_code == 202, started.text
        workflow = app.state.joint_plan_workflow
        for _ in range(2):
            workflow.tick()
        assert len(independent.inputs) == 2
        workflow.tick()
        op = workflow.store.operation(started.json()['id'])
        assert op['script_review']['status'] == 'approved'
        assert op['staged']['independent']['current_step'] == 'storyboard'
        assert len(independent.inputs) == 2
        for _ in range(3):
            workflow.tick()
        assert len(reviewer.documents) == 2 and reviewer.documents[-1]['draft']['review_kind'] == 'storyboard'


def test_rejected_assembly_reopens_only_changed_recordings_twice(tmp_path, monkeypatch):
    from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_result
    from test_recording_first_api import RecordingGateway
    from test_staged_joint_plan_api import creative_result, direct_track

    def two_sections(self, job_id, checksum, document):
        source, step = document['creative_input'], document['step']
        fixture = dict(schema_version=source['schema_version'], planning_input=source['planning_input'],
                       binding=dict(instruction_revision=source['binding']['instruction_revision']))
        result = next(row['result'] for row in creative_result(fixture)['stages'] if row['step'] == step)
        if step == 'storyboard':
            first = result['shots'][0]
            result['shots'].append(dict(deepcopy(first), segment_id='second', shot_id='second-shot'))
            result['direction'] = direct_track(result['shots'])
            for i, shot in enumerate(result['shots']):
                clock = source['recording_timeline']['segments'][i]
                word = clock['anchors'][1]
                text = document['prior'][1]['result']['segments'][i]['narration']
                shot['end_seconds'] = clock['duration_seconds']
                shot['cue'].update(id=f'cue-{i}', start=word['start'], end=word['end'],
                    excerpt=text[word['start']:word['end']], at_seconds=word['start_seconds'])
        else:
            first = result['segments'][0]
            result['segments'].append(dict(deepcopy(first), segment_id='second'))
            if step == 'narration':
                text = first['narration']
                replacement = document.get('feedback', {}).get('notes', ['worker'])[0]
                result['segments'][1]['narration'] = text.replace('worker', replacement)
                for segment in result['segments']:
                    segment['recording_hint'] = dict(multi_shot_expected=False, unit_plan='single',
                        reason='', break_offsets=[])
        return make_creative_step_result(document, result)

    monkeypatch.setattr(RecordingGateway, 'collect', two_sections)
    reviewer = Reviewer(tmp_path)
    with recording_run(tmp_path, editorial_gateway=reviewer) as run:
        old_ids = []
        for index, replacement in enumerate(('person', 'writer', None)):
            reviewer.verdict = 'approve'
            if index:
                run.workflow.tick()
            run.workflow.tick()
            run.confirm('narration')
            kept, changed = run.recording()['units']
            if index:
                assert kept['recording_unit_id'] == old_ids[0][0] and kept['status'] == 'aligned'
                assert changed['status'] == 'pending' and 'narration_review' not in changed
                assert changed['recording_unit_id'] not in {row[1] for row in old_ids}
            old_ids.append((kept['recording_unit_id'], changed['recording_unit_id']))
            assert run.action('start').status_code == 200
            for _ in range(4):
                run.workflow.tick()
                if run.recording()['status'] == 'awaiting_confirmation':
                    break
            assert run.action('confirm_timeline').status_code == 200
            run.workflow.tick()
            run.confirm('storyboard')
            run.workflow.tick()
            reviewer.verdict = 'revise' if replacement else 'approve'
            if replacement:
                first, second = reviewer.documents[-1]['draft']['narration']['segments']
                reviewer.finding.update(category='narration', shot_id='second',
                    evidence=f"[task] shot-1 {first['narration']} [second] second-shot {second['narration']}",
                    impact='Both scenes introduce the same action without explaining who takes over.',
                    recommendation='Return to 2.2 and re-record only the second segment.')
            run.workflow.tick()
            op = run.store.operation(run.operation_id)
            if replacement:
                assert op['status'] == 'needs_input', op['error']
                old = op['version_id']
                report = run.store.version('local-developer', old)['editorial_review']['report']
                assert report['findings'] == [reviewer.finding]
                report['findings'][0]['shot_id'] = 'second-shot'
                with pytest.raises(ServiceError, match='editorial_result_invalid'):
                    profile.validate_review(report, reviewer.documents[-1])
                response = run.action('revise_narration', notes=[replacement])
                assert response.status_code == 200, response.text
                assert run.store.version('local-developer', old)['adoptable'] is False
                current = run.store.operation(run.operation_id)
                assert 'recording_timeline' not in current['staged'] and 'script_review' not in current
            else:
                assert op['status'] == 'completed' and len(op['returned_storyboards']) == 2
        assert len(run.speech.calls) == 4 and len(run.technical.inputs) == 3
        assert len(reviewer.documents) == 6
        for writing, board in zip(reviewer.documents[::2], reviewer.documents[1::2], strict=True):
            before, after = writing['draft']['narration']['segments']
            cut, = board['brief']['whole_film_direction']['transitions']
            assert cut == dict(
                previous=dict(segment_id='task', excerpt=before['narration'], storyboard_shot_id='shot-1'),
                next=dict(segment_id='second', excerpt=after['narration'], storyboard_shot_id='second-shot'))
        assert len({d['draft']['staged_context']['recording_timeline_sha256']
                    for d in reviewer.documents[1::2]}) == 3
