"""A producer dependency must not implicitly select the lab's Manim coordinator."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError
from video_workbench.manim_method_resources import PRODUCER_REQUIREMENT as MANIM
from video_workbench.python2d_renderer import PRODUCER_REQUIREMENT as PYTHON2D
from test_animation_method_service import finish, start
from test_manim_capability_planning import mixed, work


def forbidden(*args, **kwargs):
    pytest.fail('unsupported resource reached the Manim coordinator')


def test_unsupported_request_and_resumed_snapshot_do_not_select_manim(tmp_path, monkeypatch):
    service, coordinator, recipe, executor, author = work(tmp_path)
    monkeypatch.setattr(coordinator, 'preflight', forbidden)
    request = dict(resource_authoring=dict(kind='python2d'))
    with pytest.raises(ServiceError, match='animation_method_resource_producer_not_admitted'):
        start(service, **request)
    for planned in (True, False):
        run = dict(frozen=dict(request, resource_planning=planned), adopted_capabilities=dict(uses_manim=True))
        with pytest.raises(ServiceError, match='animation_method_resource_producer_not_admitted'):
            service._uses_manim(run)
    assert not service.commissions.list_all('developer') and not author.submissions
    assert recipe.submissions == executor.calls == 0


@pytest.mark.parametrize('nested', [True, False])
def test_incompatible_existing_method_rejected_before_manim_preflight(tmp_path, monkeypatch, nested):
    service, coordinator, recipe, executor, author = work(tmp_path)
    monkeypatch.setattr(coordinator, 'preflight', forbidden)
    method = dict(runtime_requirements=dict(engine='canvas', resource_authoring=MANIM if nested else PYTHON2D))
    if nested:
        method['skill_package'] = dict(runtime_requirements=dict(engine='canvas', resource_authoring=PYTHON2D))
    monkeypatch.setattr(service.methods, 'get_method', lambda *args: deepcopy(method))
    with pytest.raises(ServiceError, match='animation_method_dependency_not_admitted'):
        start(service, resource_authoring=dict(kind='manim'), method_versions=['test-method'])
    assert not service.commissions.list_all('developer') and not author.submissions
    assert recipe.submissions == executor.calls == 0


@pytest.mark.parametrize('transfer', [False, True])
def test_mixed_plan_with_foreign_skill_is_not_a_manim_plan(tmp_path, monkeypatch, transfer):
    service, _, _, _, _ = work(tmp_path)
    monkeypatch.setattr('video_workbench.manim_method_resources.require_method_producer', forbidden)
    run = dict(frozen=dict(resource_authoring=dict(kind='manim'), role='transfer' if transfer else 'reference'))
    method = dict(runtime_requirements=dict(engine='canvas', resource_authoring=MANIM),
                  skill_package=dict(runtime_requirements=dict(engine='canvas', resource_authoring=PYTHON2D)))
    operation = dict(input=dict(methods=[method] if transfer else []),
                     result=dict(methods=[] if transfer else [method]))
    with pytest.raises(ServiceError, match='animation_method_dependency_not_admitted'):
        service._derive_capability_decision(run, operation)


@pytest.mark.parametrize('deferred,mode', [(True, 'plan'), (False, 'plan'), (False, 'create')])
def test_python2d_output_stops_before_resource_or_browser_render(tmp_path, monkeypatch, deferred, mode):
    service, coordinator, recipe, executor, author = work(tmp_path)
    monkeypatch.setattr(coordinator, 'preflight', forbidden)
    monkeypatch.setattr(service.resource_stage, 'advance', forbidden)
    collect = author.collect

    def incompatible(*args):
        result = collect(*args)
        if result['mode'] == mode:
            result['methods'][0]['runtime_requirements']['resource_authoring'] = deepcopy(PYTHON2D)
        return result

    monkeypatch.setattr(author, 'collect', incompatible)
    row = mixed(service) if deferred else start(service)
    result = finish(service, row['id'])
    assert result['state'] == 'failed' and not result.get('adopted_capabilities')
    assert len(author.submissions) == (1 if mode == 'plan' else 2)
    assert recipe.submissions == executor.calls == 0 and not service.renderer.results
