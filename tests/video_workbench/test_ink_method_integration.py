"""Canvas drawing selection is independent of the motion tool and of WikiSkill."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_skill_method as skill
from video_workbench.animation_creation_selection import validate_drawing_result
from video_workbench.animation_method_service import AnimationMethodService, _sample_engine
from video_workbench.animation_method_renderer import MethodAnimationRenderer
from video_workbench.animejs_library import enable_in_capabilities as with_anime
from video_workbench.formal_drawing_libraries import enable_in_capabilities
from video_workbench.ink_landscape_library import descriptor
from test_animation_method_renderer import IMAGE, SOURCE, document
from test_animation_method_service import Gateway, Renderer, start, runtime_capabilities, CRITERIA
from test_learning_drawing_runtime import observation


INK = {'ink-landscape': descriptor()}


class SkillGateway(Gateway):
    protocol = skill


def service(tmp_path, *, ink=True):
    caps = with_anime(runtime_capabilities(['html-svg', 'canvas', 'three']))
    return AnimationMethodService(tmp_path / 'lab', author_gateway=SkillGateway(),
        review_gateway=SkillGateway(True), renderer=Renderer(tmp_path / 'render'),
        runtime_capabilities=enable_in_capabilities(caps) if ink else caps)


@pytest.mark.parametrize('choice,engine,offer', [
    ('auto', 'canvas', True), ('native', 'canvas', False),
    ('ink-landscape', 'canvas', True), ('auto', 'three', False)])
def test_selection_frozen_across_authoring_and_replay_without_wiki(tmp_path, choice, engine, offer):
    app = service(tmp_path)
    assert app.catalogue('developer')['availability']['drawing_libraries'] == INK
    options = dict(criteria=CRITERIA, drawing_library=choice, use_wikiskill=False,
        capability_selection=dict(creation=[engine], motion=['animejs']))
    detail = start(app, **options)
    run = app.commissions.get('developer', detail['id'])
    assert start(app, request_id=run['request_id'], **options)['id'] == run['id']
    assert app.get('developer', run['id'])['drawing_library'] == choice
    for mode in ['plan', 'create']:
        doc = skill.validate_input(app._document('developer', run, mode))
        bounds = doc['constraints']
        assert bounds['allowed_engines'] == [engine]
        assert bounds['capability_selection']['motion'] == ['animejs']
        assert ('ink-landscape.mjs' in doc['assets']) == offer
        assert ('drawing_library_api' in bounds) == offer
        if offer:
            assert bounds['drawing_libraries'] == INK
            assert './assets/ink-landscape.mjs' in bounds['drawing_library_api']
            assert ('a required Canvas 2D drawing library' in bounds['drawing_library_api']) == (
                choice == 'ink-landscape')
        else:
            assert 'ink-landscape' not in json.dumps(doc['assets'])
    if choice == 'ink-landscape':
        with pytest.raises(ServiceError, match='idempotency_conflict'):
            start(app, request_id=run['request_id'], **dict(options, drawing_library='native'))


def test_library_cannot_elevate_an_unadmitted_engine_or_resource(tmp_path):
    app = service(tmp_path, ink=False)
    for value in [None, {}, 'remote', ['ink-landscape']]:
        with pytest.raises(ServiceError, match='drawing_library_invalid'):
            start(app, drawing_library=value)
    with pytest.raises(ServiceError, match='drawing_library_not_admitted'):
        start(app, drawing_library='ink-landscape')
    for engines in [['three'], ['canvas', 'manim'], ['canvas', 'html-svg']]:
        with pytest.raises(ServiceError, match='drawing_library_conflict'):
            start(app, drawing_library='ink-landscape', capability_selection={'creation': engines})
    assert not app.commissions.list_all('developer')


def test_only_actual_ink_drawing_counts_as_usage():
    frozen = dict(drawing_library='ink-landscape', constraints=dict(drawing_libraries=INK))
    proof = observation(loaded=True)
    runtime = dict(engine='canvas', drawing_libraries=INK, drawing_library_observation=proof,
                   admission=dict(status='admitted'))
    candidate = dict(id='c', operation_id='r', media=dict(sha256='a'*64), technical=dict(status='passed'),
                     source=dict(engine='canvas', files={'scene.js': 'import "./assets/ink-landscape.mjs"'}))
    demos = {'c': [dict(candidate, provenance=dict(render_operation_id='r'), runtime=runtime)]}
    assert 'drawing_libraries' not in _sample_engine(candidate, demos)
    with pytest.raises(ServiceError, match='not_observed'):
        validate_drawing_result(frozen, runtime)
    proof['api_execution']['functions'].append(dict(function_name='renderCanvas',
        start_offset=1, end_offset=20, call_count=1))
    validate_drawing_result(frozen, runtime)
    assert _sample_engine(candidate, demos)['drawing_libraries'] == ['ink-landscape']
    proof['api_execution']['module_sha256'] = 'f'*64
    assert 'drawing_libraries' not in _sample_engine(candidate, demos)


def test_candidate_never_advertised_without_ink_admission_and_binding_tied_to_usage(tmp_path):
    renderer = MethodAnimationRenderer(tmp_path, IMAGE, hyperframes=True, candidate_engines=('canvas',))
    doc = document()
    doc['constraints'].update(allowed_engines=['html-svg','canvas'], drawing_libraries=INK)
    doc['assets'].update(descriptor()['assets'])
    original = deepcopy(doc)
    assert 'drawing_libraries' not in renderer.capabilities()
    assert 'drawing_libraries' not in renderer._snapshot('plain', SOURCE, doc, [])['request']
    ink = dict(SOURCE, engine='canvas', files=dict(SOURCE['files']))
    ink['files']['scene.js'] = 'import "./assets/ink-landscape.mjs"'
    bound = renderer._snapshot('probe', ink, doc, [])
    assert bound['request']['drawing_libraries'] == INK
    assert bound['request']['assets_sha256'] == descriptor()['assets']
    assert bound['request_sha256'] == digest(bound['request']) and doc == original
    with pytest.raises(ServiceError, match='drawing_library_conflict'):
        renderer._snapshot('bad', dict(ink, engine='html-svg'), doc, [])
    doc['assets']['ink-landscape.mjs'] = 'f'*64
    with pytest.raises(ServiceError, match='not_admitted'):
        renderer._snapshot('bad-hash', ink, doc, [])
