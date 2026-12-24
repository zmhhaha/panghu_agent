"""The creative grant belongs only to a new formal scene commission."""
from copy import deepcopy

import pytest

from video_workbench.film_author_autonomy import FIRST_AUTHOR_GUIDANCE, authorize_first_author
from video_workbench.film_creation_workflow import FilmCreationWorkflow
from test_film_creation_workflow import OWNER, env, start_module
from test_film_creation_revision_input import revision_request, revise


def core():
    return {'scene': {'instruction': 'Maintain the spoken cue.'}, 'base_module': None,
            'constraints': {}, 'predecessor_package': {'scene_id': 'previous'}}


def test_new_scene_receives_grant_without_displacing_original_task_or_continuity():
    request = core()
    before = deepcopy(request)
    result = authorize_first_author(request)
    assert result['scene']['instruction'].startswith(before['scene']['instruction'])
    assert FIRST_AUTHOR_GUIDANCE in result['scene']['instruction']
    assert result['predecessor_package'] == before['predecessor_package']
    assert all(word in FIRST_AUTHOR_GUIDANCE for word in ('剧情事实', '配音词点', '连续性', '自主'))


@pytest.mark.parametrize('case', ['revision', 'drawing', 'base', 'canvas_revision', 'canvas_candidate'])
def test_existing_draft_retry_and_specialist_requests_are_unchanged(case):
    request = core()
    kwargs = {}
    if case == 'revision':
        kwargs['revision_evidence'] = {'frames': []}
    elif case == 'drawing':
        kwargs['character_drawing'] = True
    elif case == 'base':
        request['base_module'] = {'source': 'previous draft'}
    else:
        request['constraints'][case] = {}
    before = deepcopy(request)
    assert authorize_first_author(request, **kwargs) == before


def test_frozen_and_submitted_formal_task_gets_grant_but_revision_does_not(env):
    first = start_module(env)
    frozen = env.creation.operation('module', first['id'])['document']['core_task']
    assert FIRST_AUTHOR_GUIDANCE in frozen['scene']['instruction']
    env.workflow.tick()
    first = env.workflow.get_module(OWNER, first['id'])
    assert first['status'] == 'completed'
    assert FIRST_AUTHOR_GUIDANCE in env.gateway.documents[first['id']]['scene']['instruction']
    revision = revise(env, revision_request(env, first))
    revised = env.creation.operation('module', revision['id'])['document']['core_task']
    assert FIRST_AUTHOR_GUIDANCE not in revised['scene']['instruction']


def test_lost_admission_recovery_reuses_exact_frozen_author_input(env):
    env.gateway.lose_submit = True
    op = start_module(env)
    env.workflow.tick()
    submitted = deepcopy(env.gateway.documents[op['id']])
    assert FIRST_AUTHOR_GUIDANCE in submitted['scene']['instruction']
    resumed = FilmCreationWorkflow(env.creation, env.gateway, env.adapter, env.renderer,
        enabled=False, render_readiness=None)
    resumed.tick()
    assert resumed.get_module(OWNER, op['id'])['status'] == 'completed'
    assert env.gateway.documents[op['id']] == submitted
    assert [call[0] for call in env.gateway.calls].count('submit') == 1
