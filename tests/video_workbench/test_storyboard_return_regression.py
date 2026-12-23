"""A technical objection must pause for a deliberate storyboard revision."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_result
from agent_service.profiles.video_joint_plan_staged_contract import validate_technical_result
from agent_service.profiles.video_joint_plan_staged_contract import validate_storyboard_return
from agent_service.profiles.video_joint_plan_direction import LEGACY_DIRECTION_PROMPT_SHA256S
from test_recording_first_api import recording_run
from test_technical_retry_api import _confirmed_storyboard


def test_return_contract_rejects_unbound_unknown_or_duplicate_shots(tmp_path):
    with recording_run(tmp_path) as run:
        _confirmed_storyboard(run)
        document, checksum = run.store.staged_input(run.store.operation(run.operation_id))
        valid = dict(schema_version='video-joint-plan-storyboard-return.v1', input_sha256=checksum,
                     creative_result_sha256=digest(document['creative_result']),
                     affected_shot_ids=['shot-1'], reason='Change the visual relationship.')
        assert validate_technical_result(valid, document)['storyboard_return'] == valid
        for field, value in [('input_sha256', '0' * 64), ('creative_result_sha256', '0' * 64),
                             ('affected_shot_ids', []), ('affected_shot_ids', ['missing']),
                             ('affected_shot_ids', ['shot-1', 'shot-1']), ('reason', ''),
                             ('reason', 'x' * 1201)]:
            invalid = dict(valid, **{field: value})
            with pytest.raises(ServiceError):
                validate_technical_result(invalid, document)
        legacy = deepcopy(document)
        legacy['creative_input']['binding']['direction_prompt_sha256s'] = LEGACY_DIRECTION_PROMPT_SHA256S
        with pytest.raises(ServiceError):
            validate_storyboard_return(dict(valid, input_sha256=digest(legacy)), legacy)


def test_exhausted_creative_budget_does_not_offer_unusable_return_confirmation(tmp_path, monkeypatch):
    with recording_run(tmp_path) as run:
        def objection(job_id, input_sha256, document):
            return dict(schema_version='video-joint-plan-storyboard-return.v1', input_sha256=input_sha256,
                        creative_result_sha256=digest(document['creative_result']),
                        affected_shot_ids=['shot-1'], reason='The relationship is not visible.')
        monkeypatch.setattr(run.technical, 'collect', objection)
        _confirmed_storyboard(run)
        with run.store.store.transaction() as db:
            operation = run.store._op(db, run.operation_id)
            operation['staged']['independent']['jobs'] = run.store._creative_limit(operation)
            run.store._write_op(db, operation)
        run.workflow.tick()
        operation = run.store.operation(run.operation_id)
        assert operation['status'] == 'failed' and operation['version_id'] is None
        assert operation['staged']['independent'].get('awaiting_step') != 'storyboard'
        assert operation['error'] == 'joint_plan_creative_job_budget_exhausted'


@pytest.mark.parametrize('second_return,unchanged', [(False, False), (True, False), (False, True)])
def test_technical_return_requires_confirmation_and_preserves_recording(tmp_path, monkeypatch, second_return, unchanged):
    with recording_run(tmp_path) as run:
        original_collect = run.technical.collect

        def objection(job_id, input_sha256, document):
            shot = document['creative_result']['stages'][-1]['result']['shots'][0]
            return dict(schema_version='video-joint-plan-storyboard-return.v1',
                        input_sha256=input_sha256, creative_result_sha256=digest(document['creative_result']),
                        affected_shot_ids=[shot['shot_id']], reason='The shot cannot show the required relation.')

        monkeypatch.setattr(run.technical, 'collect', objection)
        _confirmed_storyboard(run)
        before = deepcopy(run.store.operation(run.operation_id))
        old_checksum = before['staged']['independent']['steps']['storyboard']['stage']['output_sha256']
        assert before['status'] != 'completed', (before, run.technical.submits)
        run.workflow.tick()
        returned = run.store.operation(run.operation_id)
        assert returned['status'] == 'running' and returned['version_id'] is None, returned
        assert returned['staged']['storyboard_return']['request']['affected_shot_ids'] == ['shot-1']
        assert run.staged()['awaiting_step'] == 'storyboard'
        assert run.independent.submits == 3 and run.technical.submits == 1
        for key in ('recording_first', 'recording_timeline'):
            assert returned['staged'][key] == before['staged'][key]
        assert len(run.speech.calls) == 1
        run.workflow.tick()
        assert run.independent.submits == 3 and run.technical.submits == 1
        old_replay = run.client.post(f'{run.path}/creative-step/storyboard', json=dict(
            action='confirm', expected_output_sha256=old_checksum))
        assert old_replay.status_code in (200, 409)
        assert run.staged()['awaiting_step'] == 'storyboard'
        assert run.independent.submits == 3

        # Confirmation authorizes another board job, not silent adoption of the objection.
        monkeypatch.setattr(run.technical, 'collect', original_collect)
        original_board = run.independent.collect
        def revised_board(job_id, checksum, document):
            result = original_board(job_id, checksum, document)
            output = result['stage']['result']
            if not unchanged:
                output['shots'][0]['visual_description'] += ' Show the relationship from a different angle.'
            return make_creative_step_result(document, output)
        monkeypatch.setattr(run.independent, 'collect', revised_board)
        run.confirm('storyboard')
        run.workflow.tick()
        assert run.independent.submits == 4
        if unchanged:
            failed = run.store.operation(run.operation_id)
            assert failed['status'] == 'failed' and failed['version_id'] is None
            assert failed['error'] == 'joint_plan_storyboard_return_unchanged'
            assert run.technical.submits == 1
            return
        assert run.staged()['awaiting_step'] == 'storyboard'
        assert run.store.operation(run.operation_id)['version_id'] is None
        assert len(run.speech.calls) == 1
        if second_return:
            monkeypatch.setattr(run.technical, 'collect', objection)
        run.confirm('storyboard')
        run.workflow.tick()
        completed = run.store.operation(run.operation_id)
        if second_return:
            assert completed['status'] == 'failed' and completed['version_id'] is None, completed
            assert 'return' in completed['error']
        else:
            assert completed['status'] == 'completed' and completed['version_id'], completed
        assert run.technical.submits == 2
        dispatches = list(run.technical.inputs)
        assert len(dispatches) == 2 and dispatches[0] != dispatches[1]
        assert run.technical.inputs[dispatches[1]]['creative_result'] != run.technical.inputs[dispatches[0]]['creative_result']
        assert run.technical.inputs[dispatches[1]]['creative_result'] == completed['staged']['creative_result']
