"""Retire obsolete soft shot counts only when forking a visual plan."""
from copy import deepcopy

import pytest

from agent_service.contracts import digest
from test_recording_first_api import recording_run
from test_visual_planning_api import _cancel, _plan, _record, _submit


@pytest.mark.parametrize('instruction', [
    '必须锁定机位，每段只用一镜。',
    '不要优先每段一至两镜。',
    '他说“每段优先一至两镜”，作为历史记录。',
    '上次每段优先一至两镜，实际用了三镜。',
])
def test_hard_negative_quoted_and_historical_instructions_are_preserved(instruction):
    from video_workbench.visual_planning import retire_soft_shot_preferences
    assert retire_soft_shot_preferences(instruction) == (instruction, [])


def test_visual_fork_retires_old_preference_preserves_source_and_new_style(tmp_path):
    instruction = '保持人物造型连续；每段优先一至两镜；保持画面方向一致。'
    style = '这次每段优先一至两镜，水彩。'
    with recording_run(tmp_path, instruction=instruction) as run:
        _record(run)
        _cancel(run)
        source = deepcopy(run.store.operation(run.operation_id))
        frozen = source['document']['instruction']
        token = _plan(run)['operation']['visual_planning']['token']
        response = _submit(run, style, token)
        assert response.status_code == 202, response.text
        fork = run.store.operation(response.json()['id'])
        derived = fork['document']['instruction']
        assert '每段优先一至两镜' not in derived
        assert '保持人物造型连续' in derived and '保持画面方向一致' in derived
        assert fork['document']['project']['style'] == style
        audit = fork['visual_replan']['retired_shot_preferences']
        assert audit['source_operation_id'] == source['id']
        assert audit['source_instruction_sha256'] == digest(frozen)
        assert all(frozen[c['start']:c['end']] == c['text'] for c in audit['clauses'])
        for clause in audit['clauses']:
            assert clause['text'] in frozen and clause['text'] not in derived
        # Preserve any appended system guidance as well as the human continuity instructions.
        assert derived.endswith(frozen[frozen.index('保持画面方向一致'):])
        assert run.store.operation(source['id']) == source
        run.operation_id = fork['id']
        run.path = '/api/v1/joint-plan-operations/' + fork['id']
        _cancel(run)
        second_source = deepcopy(run.store.operation(fork['id']))
        token = _plan(run)['operation']['visual_planning']['token']
        again = _submit(run, '另一次风格。', token)
        assert again.status_code == 202, again.text
        second = run.store.operation(again.json()['id'])
        assert second['document']['instruction'] == derived
        assert run.store.operation(fork['id']) == second_source
