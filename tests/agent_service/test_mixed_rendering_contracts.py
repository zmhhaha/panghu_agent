"""New film choices permit justified backend changes and retain frozen history."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.animation_skills_contract import freeze_skill_catalog, bundle_files
from agent_service.contracts import ServiceError, InlineFile, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.mixed_rendering_contract import (
    choice_engines, make_rendering_offer, validate_rendering_choices, validate_rendering_offer, validate_rendering_selection,
)
from agent_service.spatial_rendering_contract import resolve_quality
from agent_service.profiles import video_joint_plan_mixed_contract as J
from agent_service.profiles import video_joint_plan_mixed as JOINT_PROFILE
from agent_service.profiles import video_animation_film_module_mixed_contract as C
from agent_service.profiles import video_animation_film_module_mixed as P
from agent_service.profiles import video_joint_plan_contract as OLD_J
from agent_service.profiles import video_animation_film_module_contract as OLD_C
from agent_service.profiles.video_resource_plan_mixed_contract import validate_input as validate_resource_input
from test_joint_plan_profile import document as original_document, result as original_result


def choices(*engines, preferred=None):
    return dict(schema='video.rendering-choices.v1', preferred_engine=preferred or engines[0], options=[
        dict(schema='video.spatial-rendering-intent.v1', space_mode='planar', engine=engine,
            camera_mode='static', required_features=['scale', 'coverage'], optional_features=[],
            quality=dict(structural_errors='block', optional_degradation='declared')) for engine in engines])


def offer(*engines, preferred=None):
    value = choices(*engines, preferred=preferred)
    return make_rendering_offer(value, {option['engine']: resolve_quality(option, ['scale', 'coverage'])
        for option in value['options']})


def plan():
    context = original_document()
    context['schema_version'] = 'video-joint-plan-input.v2'
    context['allowed_engines'] = ['html-svg', 'canvas', 'three']
    output = original_result(context)
    output['schema_version'] = 'video-joint-plan-result.v2'
    output['scenes'][0]['rendering_choices'] = choices('html-svg', 'canvas', preferred='html-svg')
    second = deepcopy(output['scenes'][0])
    second.update(segment_id='s2', rendering_choices=choices('three'))
    output['scenes'].append(second)
    return context, output


def module_document(*engines):
    row = dict(scene_id='s1', title='A visible relationship', narration='', visual_intent='Show the relation.',
        audio_version_id=None, audio_sha256=None, audio_seconds=0, start_seconds=0, end_seconds=1,
        leading_silence_seconds=0, trailing_silence_seconds=1, clock_source='silent')
    film = dict(schema=C.FILM_CLOCK_SCHEMA, project_id='project', joint_plan_version_id='plan',
        content_binding_sha256='a' * 64, title='Relationship', script='', understanding_goal='Show a relation.',
        style='', scenes=[row], total_seconds=1)
    core = dict(scene=dict(scene_id='s1', title=row['title'], visual_description=row['visual_intent'],
        narration='', beats=None, alignment=None, audio_sha256=None, style='', instruction=''),
        constraints=dict(width=1280, height=720, fps=24, duration_seconds=1,
            allowed_engines=list(engines), runtime_identity=dict(image_digest='sha256:' + 'b' * 64,
                host_sha256='c' * 64, engine_runtime_sha256='d' * 64, admission_id='synthetic-custody-only'),
            spatial_rendering=offer(*engines)),
        film_context=dict(schema=C.EXPLICIT_CONTEXT_SCHEMA, film=film, film_sha256=digest(film),
            current_scene_index=0, predecessor=None),
        target=dict(module_id='module-1', namespace='s1', transition_target=None), assets={}, base_module=None)
    if 'three' in engines:
        core['assets'] = {'assets/three.module.min.js': 'e' * 64, 'assets/three.LICENSE.txt': 'f' * 64}
    C.validate_core_task(core)
    catalog = freeze_skill_catalog([], recipient_owner='author', consumer_id='module',
        task_sha256=digest(core), allowed_engines=list(engines))
    return dict(schema=C.INPUT_SCHEMA, **core, skill_catalog=catalog)


def raw_result(context, engine, techniques):
    target = context['target']
    path = 'modules/' + target['namespace'] + '/entry.mjs'
    module = dict(schema=C.MODULE_SCHEMA, module_id=target['module_id'], namespace=target['namespace'], role='scene', scene_id=context['scene']['scene_id'],
        film_sha256=context['film_context']['film_sha256'], engine=engine, entry=path,
        files={path: 'export async function mount(){}\nexport async function renderAt(){}\nexport async function dispose(){}'},
        lifecycle=deepcopy(C.LIFECYCLE), assets=list(context['assets']) if engine == 'three' else [],
        states=dict(entry={}, exit={}))
    return dict(schema=C.RESULT_SCHEMA, input_sha256=digest(context), module=module,
        strategy=dict(description='Represent the relationship.', tradeoffs='Synthetic source custody only.'),
        incoming_boundary=None, skill_decisions=[], rendering_selection=dict(primary_engine=engine,
            techniques=[dict(engine=value, purpose='Owned scene layer.') for value in techniques],
            reason='Canvas handles the authored shape without approximating it through SVG paths.'))


def test_old_pose_base_is_read_only_and_cannot_authorize_new_output():
    old = module_document('canvas')
    old['assets']['assets/film_pose.mjs'] = 'a' * 64
    draft = raw_result(old, 'canvas', ['canvas'])['module']
    draft['assets'] = ['assets/film_pose.mjs']
    base = C.scene_draft(draft, old)
    core = {key: deepcopy(old[key]) for key in C.CORE_FIELDS}
    core['base_module'] = base
    core['assets'].pop('assets/film_pose.mjs')
    core['constraints']['historical_pose_reference'] = True
    assert C.validate_core_task(core)['base_module'] == base
    with pytest.raises(ServiceError, match='film_module_resources_not_admitted'):
        C.scene_draft(draft, core)
    del core['constraints']['historical_pose_reference']
    with pytest.raises(ServiceError, match='film_module_resources_not_admitted'):
        C.validate_core_task(core)


def test_planner_can_choose_distinct_scenes_and_rejects_old_top_level_singleton():
    context, output = plan()
    checked = J.validate_joint_plan_result(output, digest(context), context)
    with pytest.raises(ServiceError):
        J.validate_joint_plan_input(dict(context, preserve_script=False))
    assert [choice_engines(scene['rendering_choices']) for scene in checked['scenes']] == [
        ['html-svg', 'canvas'], ['three']]
    output['rendering_intent'] = choices('html-svg')['options'][0]
    with pytest.raises(ServiceError):
        J.validate_joint_plan_result(output, digest(context), context)
    with pytest.raises(ServiceError):
        OLD_J.validate_joint_plan_input(context)


def test_refinement_guidance_requires_a_task_marker_bound_to_the_frozen_plan(tmp_path):
    context, previous = plan()
    context['refinement'] = dict(version_id='prior-candidate', notes=['Keep the visual layout.'],
        previous_plan={key: previous[key] for key in J.PLAN_CONTENT_FIELDS})
    context['skill_catalog'] = freeze_skill_catalog([], recipient_owner='planner',
        consumer_id='refinement', task_sha256=digest(J.planning_method_task(context)),
        allowed_engines=context['allowed_engines'])
    task = JOINT_PROFILE.planner_task(context, digest(context))
    assert task['refinement_requested'] is True
    handler = JOINT_PROFILE.VideoJointPlanMixedProfile()
    files = [InlineFile.from_bytes(JOINT_PROFILE.INPUT_NAME, canonical_bytes(context)),
             *bundle_files(context['skill_catalog'], [])]
    for item in files:
        target = tmp_path / 'inputs' / item.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.content())
    assert 'Refine refinement.previous_plan' in handler.build_prompt(task)
    legacy_task = dict(input_sha256=task['input_sha256'])
    assert 'Refine refinement.previous_plan' not in handler.build_prompt(legacy_task)
    handler.validate_inputs(tmp_path, task)
    with pytest.raises(ServiceError, match='joint_plan_input_binding_mismatch'):
        handler.validate_inputs(tmp_path, legacy_task)


@pytest.mark.parametrize('change', ['duplicate', 'too-many', 'unoffered', 'preference'])
def test_unbounded_or_unavailable_choices_are_rejected(change):
    value = choices('html-svg', 'canvas')
    if change == 'duplicate': value['options'].append(deepcopy(value['options'][0]))
    elif change == 'too-many': value['options'] *= 2
    elif change == 'unoffered': value['options'][1]['engine'] = 'three'
    else: value['preferred_engine'] = 'three'
    with pytest.raises(ServiceError): validate_rendering_choices(value, allowed_engines=['html-svg', 'canvas'])


@pytest.mark.parametrize('revision', [2.0, True, False])
def test_offer_revision_is_an_integer_even_when_python_numeric_equality_would_match(revision):
    value = offer('canvas')
    assert type(value['revision']) is int and validate_rendering_offer(value) == value
    value['revision'] = revision
    with pytest.raises(ServiceError, match='rendering_offer_revision_invalid'):
        validate_rendering_offer(value)


@pytest.mark.parametrize('engine,techniques', [('canvas', ['canvas', 'html-svg']), ('three', ['three', 'canvas', 'html-svg'])])
def test_author_can_change_preference_and_compose_supporting_engines(engine, techniques):
    context = module_document('html-svg', engine) if engine == 'canvas' else module_document('three')
    raw = raw_result(context, engine, techniques)
    normalized = C.normalize_agent_result(raw, context, tool_evidence_sha256='a' * 64)
    checked = C.validate_result(normalized, digest(context), context,
        read_package_sha256s=set(), tool_evidence_sha256='a' * 64)
    assert checked['module']['engine'] == engine
    assert checked['rendering_selection']['techniques'] == raw['rendering_selection']['techniques']
    with pytest.raises(ServiceError): OLD_C.validate_input(context)


@pytest.mark.parametrize('change', ['unoffered-primary', 'hidden-webgl', 'unknown-field', 'empty-reason', 'quality-tamper'])
def test_result_and_host_offer_remain_strict(change):
    context = module_document('html-svg', 'canvas')
    raw = raw_result(context, 'canvas', ['canvas'])
    if change == 'unoffered-primary': raw['rendering_selection']['primary_engine'] = 'three'
    elif change == 'hidden-webgl': raw['rendering_selection']['techniques'].append(dict(engine='three', purpose='Hidden renderer.'))
    elif change == 'unknown-field': raw['rendering_selection']['approved'] = True
    elif change == 'empty-reason': raw['rendering_selection']['reason'] = ''
    else: context['constraints']['spatial_rendering']['qualities']['canvas']['status'] = 'degraded'
    with pytest.raises(ServiceError):
        normalized = C.normalize_agent_result(raw, context, tool_evidence_sha256='a' * 64)
        C.validate_result(normalized, digest(context), context, read_package_sha256s=set(), tool_evidence_sha256='a' * 64)


def test_real_profile_collector_keeps_empty_skill_reads_and_original_source_bytes(tmp_path):
    context = module_document('html-svg', 'canvas')
    files = [InlineFile.from_bytes(P.INPUT_NAME, canonical_bytes(context)), *bundle_files(context['skill_catalog'], [])]
    for item in files:
        target = tmp_path / 'inputs' / item.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.content())
    raw = raw_result(context, 'canvas', ['canvas', 'html-svg'])
    (tmp_path / 'output.json').write_bytes(canonical_bytes(raw))
    attempt = str(uuid4())
    envelope = SimpleNamespace(profile=P.PROFILE, profile_revision='1', attempt_id=attempt,
        task=dict(input_sha256=digest(context)), inputs=files, checkpoint_inputs=[], checkpoint_ref=None)
    handler = P.VideoAnimationFilmModuleMixedProfile()
    evidence = handler.create_tool_observer(tmp_path, envelope.task).finish(attempt)
    result_file, evidence_file = handler.collect_output_with_host_evidence(tmp_path, envelope,
        StopEvidence(attempt, True, ('synthetic-stopped-writer',)), evidence)
    result = json.loads(result_file.content())
    assert result['module']['files'] == raw['module']['files']
    assert result['module']['files_sha256'] == {path: hashlib.sha256(source.encode()).hexdigest()
        for path, source in raw['module']['files'].items()}
    assert result['skill_decisions'] == [] and json.loads(evidence_file.content())['events'] == []


def test_resource_planner_preserves_each_scene_choices_and_original_joint_digest():
    joint_input, joint_result = plan()
    context = dict(schema_version='video-resource-plan-input.v2', joint_input=joint_input,
        joint_input_sha256=digest(joint_input), joint_result=joint_result,
        joint_result_sha256=digest(joint_result), producer_catalog=[], producer_catalog_sha256=digest([]))
    assert validate_resource_input(context) == context
    context['joint_result']['scenes'][0]['rendering_choices']['preferred_engine'] = 'canvas'
    with pytest.raises(ServiceError, match='joint_result_changed'): validate_resource_input(context)


@pytest.mark.parametrize('transition_engine', ['html-svg', 'canvas'])
def test_transition_uses_current_selected_primary_without_restricting_predecessor(transition_engine):
    first = module_document('html-svg', 'canvas')
    film = first['film_context']['film']
    film['scenes'].append(dict(deepcopy(film['scenes'][0]), scene_id='s2', start_seconds=1, end_seconds=2))
    film['total_seconds'] = 2
    first['film_context']['film_sha256'] = digest(film)
    def rebind(value):
        core = {key: value[key] for key in C.CORE_FIELDS}
        value['skill_catalog'] = freeze_skill_catalog([], recipient_owner='author', consumer_id='module',
            task_sha256=digest(core), allowed_engines=core['constraints']['allowed_engines'])
        return value
    rebind(first)
    # Predecessor Canvas does not need to match the new scene's SVG selection.
    previous = C.normalize_agent_result(raw_result(first, 'canvas', ['canvas']), first,
        tool_evidence_sha256='a' * 64)['module']
    second = deepcopy(first)
    second['scene']['scene_id'] = 's2'
    second['target'] = dict(module_id='module-2', namespace='s2',
        transition_target=dict(module_id='transition-1', namespace='bridge'))
    second['film_context'].update(current_scene_index=1, predecessor=dict(
        module=C.module_metadata(previous), module_sha256=C.module_identity(previous),
        input_sha256=digest(first), result_sha256='b' * 64))
    rebind(second)
    raw = raw_result(second, 'html-svg', ['html-svg'])
    transition = deepcopy(raw['module'])
    source = next(iter(transition['files'].values()))
    transition.update(module_id='transition-1', namespace='bridge', role='transition', scene_id=None,
        engine=transition_engine, entry='modules/bridge/entry.mjs', files={'modules/bridge/entry.mjs': source})
    raw['incoming_boundary'] = dict(intent='Continue the same visible relationship.', objects=[],
        transition=dict(module=transition, start_frame=22, end_frame=26))
    normalized = C.normalize_agent_result(raw, second, tool_evidence_sha256='a' * 64)
    if transition_engine == 'html-svg':
        assert C.validate_result(normalized, digest(second), second, read_package_sha256s=set(),
            tool_evidence_sha256='a' * 64)['incoming_boundary']['transition_module']['engine'] == 'html-svg'
    else:
        with pytest.raises(ServiceError, match='transition_selected_engine_mismatch'):
            C.validate_result(normalized, digest(second), second, read_package_sha256s=set(),
                tool_evidence_sha256='a' * 64)
