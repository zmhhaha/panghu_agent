"""Typed full-source custody preserves existing narration clocks and packages."""
from copy import deepcopy
import hashlib

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_animation_film_module as profile
from agent_service.profiles import video_animation_film_module_contract as contract
from video_workbench import film_appearance_context as appearance
from video_workbench.creative_film_module_contract import (
    build_module_input, collect_module_result, predecessor_from_package, validate_module_package,
)
from video_workbench.animation_skill_production import SkillProductionAdapter
from test_creative_film_module_contract import collected, core, raw_module, raw_result
from test_film_author_context_v3_review import (
    explicit_core, first_package as explicit_package, reseal, stage_task, synthetic_source,
)
from test_film_creation_workflow import env, OWNER, module_request, start_module


def historical_profile(package, revision):
    instruction, manifest = profile.HISTORICAL_BUNDLES[revision]
    return dict(name=profile.PROFILE, revision='1', instruction_revision=instruction,
        bundle_revision=revision, bundle_manifest_sha256=manifest,
        prompt_sha256=hashlib.sha256(profile.build_prompt_for_bundle(
            {'input_sha256': package['input_sha256']}, revision).encode()).hexdigest())


def first_package(directory, *, source_size=26000, typed=False, revision=None):
    task = core(instruction='Keep the original narration recording.')
    if typed:
        task = appearance.attach_structured_recording_predecessor_appearance(task)
    staged = stage_task(directory, task)
    result = raw_result(staged[1])
    module = result['module']
    module['files'][module['entry']] = synthetic_source(source_size)
    package = collected(staged, result)[2]
    if revision is not None:
        package['profile'] = historical_profile(package, revision)
    return validate_module_package(package)


def next_task(package):
    return core(1, predecessor_from_package(package),
        instruction='Keep this user instruction verbatim.\r\nNo regenerated narration.')


@pytest.mark.parametrize('revision', ['animation-film-module-v1', 'animation-film-module-v2',
                                     'animation-film-module-v3'])
def test_large_original_source_from_each_old_bundle_keeps_recording_clock_and_identity(tmp_path, revision):
    previous = first_package(tmp_path / revision, revision=revision)
    original = deepcopy(previous)
    task = next_task(previous)
    old_task = deepcopy(task)
    with pytest.raises(ServiceError, match='instruction_too_large'):
        appearance.attach_predecessor_appearance(task, previous)
    enhanced = appearance.attach_structured_recording_predecessor_appearance(task, previous)
    context = enhanced['film_context']
    reference = context['predecessor_appearance']
    assert context['schema'] == contract.STRUCTURED_RECORDING_CONTEXT_SCHEMA
    assert len(canonical_bytes(reference)) > 16000
    assert len(enhanced['scene']['instruction']) <= 16000
    assert enhanced['scene']['instruction'].startswith(task['scene']['instruction'])
    assert synthetic_source(26000) not in enhanced['scene']['instruction']
    assert canonical_bytes(context['film']) == canonical_bytes(task['film_context']['film'])
    assert context['film_sha256'] == task['film_context']['film_sha256'] == previous['result']['module']['film_sha256']
    assert 'schema' not in context['film']
    assert all('clock_source' not in row for row in context['film']['scenes'])
    assert not contract.is_silent_task(enhanced)
    for key in ('narration', 'beats', 'alignment', 'audio_sha256'):
        assert canonical_bytes(enhanced['scene'][key]) == canonical_bytes(task['scene'][key])
    assert enhanced['constraints'] == task['constraints']
    assert reference['files'] == previous['result']['module']['files']
    assert reference['files_sha256'] == previous['result']['module']['files_sha256']
    assert reference['exit_states'] == previous['result']['module']['states']['exit']
    assert previous == original and task == old_task
    staged = stage_task(tmp_path / 'next', enhanced)
    new = collected(staged, raw_result(staged[1]))[2]
    assert new['profile']['bundle_revision'] == 'animation-film-module-v4'
    assert validate_module_package(new) == new
    assert validate_module_package(previous) == original


def test_recording_first_scene_is_null_and_never_infers_silence(tmp_path):
    task = appearance.attach_structured_recording_predecessor_appearance(core())
    assert task['film_context']['predecessor_appearance'] is None
    assert not contract.is_silent_task(task)
    assert contract.validate_core_task(task) == task
    for field in ('audio_sha256', 'alignment', 'beats'):
        changed = deepcopy(task)
        changed['scene'][field] = None
        with pytest.raises(ServiceError):
            contract.validate_core_task(changed)
    explicit = explicit_core()
    with pytest.raises(ServiceError, match='recording_clock_required'):
        appearance.attach_structured_recording_predecessor_appearance(explicit)
    changed = deepcopy(task)
    changed['film_context']['schema'] = contract.STRUCTURED_CONTEXT_SCHEMA
    with pytest.raises(ServiceError):
        contract.validate_core_task(changed)


@pytest.mark.parametrize('change', ['source', 'source_and_hash', 'exit_state', 'scene',
                                  'film_hash', 'module_hash', 'input_hash', 'result_hash', 'asset'])
def test_recording_reference_rejects_changed_or_foreign_source_even_after_resealing(tmp_path, change):
    previous = first_package(tmp_path / 'first')
    task = appearance.attach_structured_recording_predecessor_appearance(next_task(previous), previous)
    reference = task['film_context']['predecessor_appearance']
    if change in {'source', 'source_and_hash'}:
        reference['files'][reference['entry']] += '// tampered\r\n'
        if change == 'source_and_hash':
            reference['files_sha256'][reference['entry']] = hashlib.sha256(
                reference['files'][reference['entry']].encode()).hexdigest()
    elif change == 'exit_state':
        reference['exit_states']['subject']['x'] = 99
    elif change == 'asset':
        reference['assets_sha256']['assets/foreign.svg'] = 'a' * 64
    else:
        key = dict(scene='scene_id', film_hash='film_sha256', module_hash='module_sha256',
            input_hash='input_sha256', result_hash='result_sha256')[change]
        reference[key] = 'f' * 64
    reseal(reference)
    with pytest.raises(ServiceError):
        contract.validate_core_task(task)


def test_v4_recording_reference_uses_whole_canonical_byte_budget_without_truncating(tmp_path):
    previous = first_package(tmp_path / 'small', source_size=300)
    reference = appearance.predecessor_appearance_reference(next_task(previous), previous)
    size = 300 + contract.MAX_PREDECESSOR_APPEARANCE_BYTES - len(canonical_bytes(reference))
    exact = first_package(tmp_path / 'exact', source_size=size)
    task = appearance.attach_structured_recording_predecessor_appearance(next_task(exact), exact)
    assert len(canonical_bytes(task['film_context']['predecessor_appearance'])) == 512 * 1024
    larger = first_package(tmp_path / 'larger', source_size=size + 1)
    with pytest.raises(ServiceError) as raised:
        appearance.attach_structured_recording_predecessor_appearance(next_task(larger), larger)
    assert raised.value.status == 413
    assert larger['result']['module']['files'][larger['result']['module']['entry']] == synthetic_source(size + 1)


def test_v4_input_cannot_be_claimed_by_any_old_author_bundle(tmp_path):
    package = first_package(tmp_path / 'typed', typed=True)
    for old in ('animation-film-module-v1', 'animation-film-module-v2', 'animation-film-module-v3'):
        with pytest.raises(ServiceError, match='structured_profile_not_admitted'):
            collect_module_result(package['input_document'], package['result'], package['skill_tool_evidence'],
                skill_delivery=package['skill_delivery'], frozen_profile=historical_profile(package, old))
    old_explicit = explicit_package(tmp_path / 'old-explicit')
    old_explicit['profile'] = historical_profile(old_explicit, 'animation-film-module-v3')
    assert validate_module_package(old_explicit) == old_explicit
    assert profile.verified_bundle('animation-film-module-v3')
    assert profile.verified_bundle('animation-film-module-v4')


def test_complete_v4_input_budget_counts_the_frozen_skill_catalog(tmp_path):
    previous = first_package(tmp_path / 'first', source_size=200000)
    task = appearance.attach_structured_recording_predecessor_appearance(next_task(previous), previous)
    base = raw_module(task, entry_x=1, exit_x=2)
    base['files'] = {f"modules/{base['namespace']}/part{i}.mjs": '/*original base*/' for i in range(4)}
    base['entry'] = next(iter(base['files']))
    base['files_sha256'] = {name: hashlib.sha256(source.encode()).hexdigest()
                            for name, source in base['files'].items()}
    task['base_module'] = base
    remaining = contract.STRUCTURED_INPUT_MAX_BYTES - 32 - len(canonical_bytes(task))
    for index, name in enumerate(base['files']):
        base['files'][name] += 'B' * (remaining // 4 + int(index < remaining % 4))
        base['files_sha256'][name] = hashlib.sha256(base['files'][name].encode()).hexdigest()
    assert len(canonical_bytes(task)) == contract.STRUCTURED_INPUT_MAX_BYTES - 32
    assert contract.validate_core_task(task) == task
    delivery = SkillProductionAdapter(lambda _: [], None, tmp_path / 'catalog.sqlite3').freeze(
        'fixture-owner', 'near-limit-recording-module', task, ['html-svg'])
    with pytest.raises(ServiceError) as raised:
        build_module_input(task, delivery)
    assert raised.value.status == 413


def test_store_freezes_full_recording_reference_before_second_module_admission(env, monkeypatch):
    import test_film_creation_workflow as workflow_fixture
    original_result = workflow_fixture.raw_result
    def full_original_source(document):
        result = original_result(document)
        if document['film_context']['current_scene_index'] == 0:
            result['module']['files'][result['module']['entry']] = synthetic_source(26000)
        return result
    monkeypatch.setattr(workflow_fixture, 'raw_result', full_original_source)
    original_film = canonical_bytes(env.film)
    first = start_module(env)
    env.workflow.tick()
    first = env.creation.operation('module', first['id'])
    assert first['status'] == 'completed'
    previous = env.creation.module_package(OWNER, first['version_id'])
    original_package = deepcopy(previous)
    request = module_request(env, 1, first['version_id'])
    request['instruction'] = 'Preserve this direction and the original spoken recording.'
    second = env.workflow.start_module(OWNER, env.project['id'], env.project['scenes'][1]['id'],
        request, 'typed-recording-before-second-admission')
    pending = env.creation.operation('module', second['id'])
    core_task = pending['document']['core_task']
    context = core_task['film_context']
    assert context['schema'] == contract.STRUCTURED_RECORDING_CONTEXT_SCHEMA
    assert canonical_bytes(context['film']) == original_film
    reference = context['predecessor_appearance']
    assert len(canonical_bytes(reference)) > 16000
    assert reference['files'] == previous['result']['module']['files']
    assert len(core_task['scene']['instruction']) <= 16000
    assert not pending['submit_attempted'] and ('submit', second['id']) not in env.gateway.calls
    prepared = env.creation.prepare_module(second['id'], env.adapter)
    assert prepared['document']['film_context']['predecessor_appearance'] == reference
    assert prepared['document']['skill_catalog']['task_sha256'] == digest(core_task)
    env.workflow.tick()
    assert env.creation.operation('module', second['id'])['status'] == 'completed'
    assert env.creation.module_package(OWNER, first['version_id']) == original_package
