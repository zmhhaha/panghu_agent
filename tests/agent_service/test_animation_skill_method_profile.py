"""Skill authorship contracts; all experiences are explicit synthetic fixtures."""
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.animation_skills_contract import build_skill_package
from agent_service.contracts import ServiceError, InlineFile, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.profiles import video_animation_skill_method as contract
from video_workbench.animation_knowledge import AnimationKnowledgeStore
from test_animation_method_profile import document as old_document, result as old_result, review_context


def context(tmp_path, mode='create'):
    wiki = AnimationKnowledgeStore(tmp_path / 'knowledge.sqlite3')
    experience = wiki.record_experience('fixture-owner', 'brief', 'fixture-request',
        {'goal': 'Synthetic test goal; no rendered or human approved sample.'})
    snapshot = wiki.snapshot('fixture-owner', experience_ids=[experience['id']])
    value = old_document(mode)
    value.update(schema=contract.INPUT_SCHEMA, knowledge_snapshot=snapshot, research_records=[])
    return value


def output(value):
    result = old_result(value)
    result.update(schema=contract.RESULT_SCHEMA, knowledge_proposals=[])
    result['methods'][0].update(schema='video.animation-method.v2', research_record_ids=[],
        skill_package=build_skill_package(skill_id='fixture-skill', version=1, kind='expression',
            files={'SKILL.md': '---\nname: fixture-causality\ndescription: Preserve the visible intervention.\n---\n'
                              'Show a cause before its effect; adapt the entities and relation structure.'},
            runtime_requirements={'engines': ['html-svg']}))
    return result


def test_separate_roles_and_verified_resource_identity_do_not_reinterpret_v1():
    from agent_service.profiles import video_animation_method as old
    author, reviewer = contract.VideoAnimationSkillMethodProfile(), contract.VideoAnimationSkillMethodProfile(True)
    assert author.name == contract.AUTHOR_PROFILE != old.AUTHOR_PROFILE
    assert reviewer.name == contract.REVIEW_PROFILE != old.REVIEW_PROFILE
    assert author.task_schema == 'video-animation-method-author.v2'
    assert reviewer.output_schema == 'video-animation-method-review-output.v2'
    assert author.required_tools == ('read_inputs', 'write') and 'vision' in reviewer.required_model_capabilities
    assert set(contract.verified_bundle()) == contract.BUNDLE_FILES
    assert old.BUNDLE_REVISION == 'animation-method-v2'
    assert author.limits.max_input_bytes < 2 * 1024 * 1024
    assert author.limits.max_input_total_bytes == 32 * 1024 * 1024


def test_complete_skill_and_real_frozen_knowledge_are_required(tmp_path):
    value = context(tmp_path)
    result = output(value)
    assert contract.validate_result(result, digest(value), value) == result
    changed = deepcopy(result)
    changed['methods'][0].pop('skill_package')
    with pytest.raises(ServiceError):
        contract.validate_result(changed, digest(value), value)
    value['knowledge_snapshot']['experiences'][0]['document']['goal'] = 'Substituted raw experience.'
    with pytest.raises(ServiceError, match='record_changed'):
        contract.validate_input(value)


def test_create_prompt_discloses_exact_source_boundary_and_host_timeline(tmp_path):
    from agent_service.profiles.video_animation_experiment import FILE_NAMES
    value = context(tmp_path)
    prompt = contract.VideoAnimationSkillMethodProfile().build_prompt({'input_sha256': digest(value)})
    # The real failed candidate used index.html because the new bundle omitted
    # the renderer's filenames and interface. Verify what the Agent receives,
    # including every allowed filename; do not relax the source validator.
    assert all(name in prompt for name in FILE_NAMES)
    assert 'The entry file `scene.html` is mandatory.' in prompt
    assert '`index.html`' in prompt and 'not accepted' in prompt
    assert 'window.__animationExperiment.seek(seconds)' in prompt
    assert 'window.__animationExperiment.ready' in prompt
    assert all(name in prompt for name in ('constraints.width', 'constraints.height',
                                          'constraints.fps', 'constraints.duration_seconds'))
    assert 'backward' in prompt and 'same time repeatedly' in prompt and 'fresh page load' in prompt
    assert 'source.strategy.description' in prompt and 'JSON strings' in prompt


@pytest.mark.parametrize('extra_files', [{}, {'scene.html': '<html><body>Fixture</body></html>'}])
def test_index_entry_regression_remains_rejected_without_renaming_original_output(tmp_path, extra_files):
    value = context(tmp_path)
    result = output(value)
    result['source']['files'] = dict(extra_files, **{'index.html': '<html><body>Fixture</body></html>'})
    before = canonical_bytes(result)
    with pytest.raises(ServiceError, match='animation_experiment_files_invalid'):
        contract.validate_result(result, digest(value), value)
    assert canonical_bytes(result) == before


def test_collector_computes_standard_package_hashes_from_agent_authored_files(tmp_path):
    value = context(tmp_path)
    result = output(value)
    package = result['methods'][0]['skill_package']
    result['methods'][0]['skill_package'] = {key: deepcopy(package[key]) for key in
        ('skill_id', 'version', 'kind', 'files', 'runtime_requirements')}
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    raw = canonical_bytes(value)
    (inputs / contract.INPUT_NAME).write_bytes(raw)
    (tmp_path / 'output.json').write_bytes(canonical_bytes(result))
    attempt = str(uuid4())
    envelope = SimpleNamespace(profile=contract.AUTHOR_PROFILE, profile_revision='1', attempt_id=attempt,
        task={'input_sha256': digest(value)}, inputs=[InlineFile.from_bytes(contract.INPUT_NAME, raw)],
        checkpoint_inputs=[], checkpoint_ref=None)
    proof = StopEvidence(execution_id=attempt, all_writers_stopped=True, resource_ids=('fixture-stopped-writer',))
    collected = contract.VideoAnimationSkillMethodProfile().collect_output(tmp_path, envelope, proof)
    standard = json.loads(collected[0].content())['methods'][0]['skill_package']
    assert standard == package
    assert 'publication' not in standard
    envelope.inputs = [InlineFile.from_bytes(contract.INPUT_NAME, b'substituted')]
    with pytest.raises(ServiceError, match='input_binding_mismatch'):
        contract.VideoAnimationSkillMethodProfile().collect_output(tmp_path, envelope, proof)


@pytest.mark.parametrize('extra_fields', [{"summary": "A summary", "version": 1},
                                          {"description": "A description", "steps": ["Show the outline"]}])
def test_checked_author_write_reports_observed_missing_fields_then_accepts_correction(tmp_path, extra_fields):
    value = context(tmp_path, 'plan')
    corrected = output(value)
    method = corrected['methods'][0]
    method['skill_package'] = {key: item for key, item in method['skill_package'].items()
                               if key in {'skill_id', 'version', 'kind', 'files', 'runtime_requirements'}}
    malformed = deepcopy(corrected)
    missing_fields = {'guidance', 'limitations', 'problem', 'research_record_ids'}
    for key in missing_fields:
        del malformed['methods'][0][key]
    malformed['methods'][0].update(extra_fields)
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    (inputs / contract.INPUT_NAME).write_bytes(canonical_bytes(value))
    path = tmp_path / 'output.json'
    raw = canonical_bytes(malformed)
    path.write_bytes(raw)
    result = contract.check_author_draft(tmp_path)
    assert result['valid'] is False
    assert {(issue['path'], issue['code']) for issue in result['errors']} == (
        {(f'methods[0].{key}', 'missing') for key in missing_fields}
        | {(f'methods[0].{key}', 'unexpected') for key in extra_fields})
    assert path.read_bytes() == raw
    path.write_bytes(canonical_bytes(corrected))
    assert contract.check_author_draft(tmp_path) == {'valid': True, 'errors': []}
    assert json.loads(path.read_bytes()) == corrected


def test_checked_author_prompt_example_matches_current_draft_schema(tmp_path):
    value = context(tmp_path, 'plan')
    value['criteria'] = []
    prompt = contract.checked_author_prompt_appendix()
    example, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('\n{') + 1:])
    result = output(value)
    result['criteria'] = example['criteria']
    result['methods'] = [example]
    checked = contract.validate_result(result, digest(value), value, author_draft=True)
    assert checked['methods'][0]['skill_package'] == build_skill_package(**example['skill_package'])
    assert 'The write tool validates output.json' in prompt
    assert example['research_record_ids'] == []


def test_wiki_candidates_must_use_actual_frozen_experience_not_invented_success(tmp_path):
    value = context(tmp_path, 'plan')
    result = output(value)
    candidate = dict(page_id='observed-principle', expected_revision=0,
        body=dict(title='A provisional principle', content='A hypothesis, not rendered success.'),
        evidence_ids=[value['knowledge_snapshot']['experiences'][0]['id']],
        change_note='Derived from the actual requested brief; remains provisional.')
    result['knowledge_proposals'] = [candidate]
    assert contract.validate_result(result, digest(value), value) == result
    candidate['evidence_ids'] = ['invented-current-render-success']
    with pytest.raises(ServiceError, match='snapshot_mismatch'):
        contract.validate_result(result, digest(value), value)


@pytest.fixture
def review_pair(tmp_path):
    value, result = review_context()
    value.update(schema=contract.INPUT_SCHEMA, knowledge_snapshot=context(tmp_path)['knowledge_snapshot'],
                 research_records=[])
    result.update(schema=contract.RESULT_SCHEMA, input_sha256=digest(value), knowledge_proposals=[])
    return value, result


def test_reviewer_prompt_separates_outcome_status_and_guidance_types():
    prompt = contract.VideoAnimationSkillMethodProfile(review=True).build_prompt({'input_sha256': 'a' * 64})
    assert 'review.outcome is one of improved, regressed, equal, inconclusive, goal_met' in prompt
    assert 'review.criteria_results[].status is one of passed, failed, insufficient_evidence' in prompt
    assert 'review.next_guidance is a single JSON string' in prompt


@pytest.mark.parametrize('variant', ['evidence', 'guidance'])
def test_review_collector_canonicalizes_only_the_raw_handoff(tmp_path, review_pair, variant):
    from test_animation_method_input_reader import PNG
    value, draft = review_pair
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    files = []
    for frame in value['observation']['frames']:
        image = InlineFile.from_bytes(frame['file_name'], PNG)
        frame['sha256'] = image.sha256
        files.append(image)
    files.append(InlineFile.from_bytes(contract.INPUT_NAME, canonical_bytes(value)))
    for item in files:
        (inputs / item.name).write_bytes(item.content())
    draft['input_sha256'] = digest(value)
    expected = deepcopy(draft)
    if variant == 'evidence':
        draft['review'].update(outcome='insufficient_evidence', preferred_candidate_id=None)
        draft['review']['criteria_results'][0]['status'] = 'pass'
        expected['review'].update(outcome='inconclusive', preferred_candidate_id=None)
    else:
        draft['review']['next_guidance'] = ['Show the cause.', 'Keep the scale.']
        expected['review']['next_guidance'] = 'Show the cause.\nKeep the scale.'
    with pytest.raises(ServiceError):
        contract.validate_result(draft, digest(value), value)
    raw = canonical_bytes(draft)
    (tmp_path / 'output.json').write_bytes(raw)
    attempt = str(uuid4())
    envelope = SimpleNamespace(profile=contract.REVIEW_PROFILE, profile_revision='1', attempt_id=attempt,
        task={'input_sha256': digest(value)}, inputs=files, checkpoint_inputs=[], checkpoint_ref=None)
    proof = StopEvidence(execution_id=attempt, all_writers_stopped=True, resource_ids=('fixture-stopped-writer',))
    collected, = contract.VideoAnimationSkillMethodProfile(review=True).collect_output(tmp_path, envelope, proof)
    assert (tmp_path / 'output.json').read_bytes() == raw
    assert collected.name == contract.RESULT_NAME and collected.content() == canonical_bytes(expected)
    assert contract.validate_result(json.loads(collected.content()), digest(value), value) == expected


@pytest.mark.parametrize('key,invalid', [
    ('outcome', 'pass'), ('outcome', []), ('status', 'likely'), ('status', True),
    ('next_guidance', []), ('next_guidance', [' ']), ('next_guidance', ['Text', 1]),
    ('next_guidance', ['x' * 16000, 'y']), ('next_guidance', {'text': 'Sketch'}),
])
def test_review_draft_rejects_unknown_aliases_and_invalid_guidance(review_pair, key, invalid):
    value, draft = review_pair
    target = draft['review']['criteria_results'][0] if key == 'status' else draft['review']
    target[key] = invalid
    with pytest.raises(ServiceError):
        contract.validate_result(draft, digest(value), value, author_draft=True)


def test_review_draft_cannot_promote_candidate_on_inconclusive_comparison(review_pair):
    value, draft = review_pair
    draft['review']['outcome'] = 'insufficient_evidence'
    with pytest.raises(ServiceError, match='comparison_contradiction'):
        contract.validate_result(draft, digest(value), value, author_draft=True)


@pytest.mark.parametrize('dimension', ['requires_motion', 'requires_audio'])
def test_wiki_does_not_upgrade_sampled_images_into_observed_motion_or_audio(review_pair, dimension):
    value, result = review_pair
    value['criteria'][0][dimension] = True
    result['input_sha256'] = digest(value)
    with pytest.raises(ServiceError, match='unobserved_quality_claim'):
        contract.validate_result(result, digest(value), value)
    result['review']['criteria_results'][0]['status'] = 'pass'
    with pytest.raises(ServiceError, match='unobserved_quality_claim'):
        contract.validate_result(result, digest(value), value, author_draft=True)
    result['review']['criteria_results'][0]['status'] = 'insufficient_evidence'
    assert contract.validate_result(result, digest(value), value) == result


def test_full_main_json_budget_rejects_large_knowledge_before_reader_or_submission(tmp_path):
    value = context(tmp_path)
    value['reference'] = {'raw': 'x' * contract.INPUT_MAX_BYTES}
    with pytest.raises(ServiceError):
        contract.validate_input(value)
