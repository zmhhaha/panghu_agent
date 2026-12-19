"""Composite releases preserve one frame set, two criteria packages and separate results."""
from copy import deepcopy
import json

import pytest

from agent_service import evaluation_skills as skills
from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles.video_picture_learning import VideoPictureLearningProfile
from agent_service.profiles.video_reference_learning import VideoReferenceLearningProfile
from agent_service.profiles.video_animation_skill_method import VideoAnimationSkillMethodProfile
from agent_service.profiles.video_animation_review import VideoAnimationReviewInputProfile
from agent_service.deploy import evaluation_skill_release
from video_workbench.animation_lab_review import build_review_messages, validate_review_output
from combined_review_fixture import repository
from test_animation_lab_review import request_fixture, review_fixture


@pytest.mark.parametrize('skill', [skills.SCRIPT_SKILL_ID, skills.STORYBOARD_SKILL_ID])
def test_split_editorial_probe_and_budget_enforce_the_same_role(tmp_path, skill, monkeypatch):
    from types import SimpleNamespace
    from agent_service.deploy import acceptance_probe, candidate_model_budget as budget
    from agent_service.profiles.video_joint_plan_editorial import PROFILE

    repo = repository(tmp_path)
    task = dict(input_sha256='1' * 64, evaluation_skill_binding=repo.freeze(skill))
    envelope = SimpleNamespace(profile=PROFILE, profile_revision='1', task=task)
    record = dict(model_image_evidence=dict(images=[]))
    monkeypatch.setattr(budget, 'verify_model_budget', lambda *args, **kwargs: dict(request_count=2))
    assert acceptance_probe._bounded_review_candidate(PROFILE, task)
    assert budget.verify_evaluation_review_budget(record, envelope, [], {}) == dict(request_count=2)
    for bad in (dict(task, evaluation_skill_binding=repo.freeze('effect-review')),
                dict(task, check_staged_context=False)):
        envelope.task = bad
        with pytest.raises(ServiceError):
            acceptance_probe._bounded_review_candidate(PROFILE, bad)
        with pytest.raises(ServiceError):
            budget.verify_evaluation_review_budget(record, envelope, [], {})


def assessment(frame):
    return {key: dict(status='advisory', frame_ids=[frame], evidence='Low contrast edge',
        suggestion='Try a stronger rim light') for key in skills.AESTHETIC_DIMENSIONS}


@pytest.mark.parametrize('skill,profile', [
    ('production-review', VideoAnimationReviewInputProfile()),
    ('effect-review', VideoAnimationSkillMethodProfile(review=True)),
    ('picture-learning-review', VideoPictureLearningProfile(review=True)),
    ('video-learning-review', VideoReferenceLearningProfile(review=True)),
])
def test_review_prompt_consumes_both_versioned_packages_once(tmp_path, skill, profile):
    repo = repository(tmp_path)
    frozen = repo.freeze(skill)
    task = dict(input_sha256='1'*64, evaluation_skill_binding=frozen)
    prompt = profile.build_prompt(task)
    assert len(canonical_bytes(task)) <= 32768
    if skill == 'effect-review':
        # Effect criteria also have an immutable slot in the input document.
        policy = '\n'.join(row['text'] for row in skills._recipes()[skill]['anchors']
            if row['surface'] == skills.EFFECT_INPUT_POLICY_SURFACE)
        prompt += skills.apply_text(policy, frozen, surface=skills.EFFECT_INPUT_POLICY_SURFACE)
    for package in (frozen, frozen['aesthetics']):
        for path in ('references/guidance.md', *skills.EXAMPLE_FILES):
            assert prompt.count(package['files'][path]) == 1
    assert 'visible_harm' in prompt and all(key in prompt for key in skills.AESTHETIC_DIMENSIONS)
    assert skills.receipt(frozen)['aesthetics']['sha256'] == frozen['aesthetics']['sha256']
    assert repo.supports(skills.SCRIPT_SKILL_ID) and not repo.supports(skills.EDITORIAL_SKILL_ID)
    assert not skills.configured_repository().supports(skills.SCRIPT_SKILL_ID)


def test_replay_rejects_mixed_packages_or_changed_examples(tmp_path):
    first = repository(tmp_path/'old')
    second = repository(tmp_path/'new', version='test-v2')
    snapshots = skills.EvaluationSkillSnapshots(tmp_path/'frozen')
    original = snapshots.freeze('owner','job',first,'production-review')
    assert snapshots.freeze('owner','job',second,'production-review') == original
    changed = deepcopy(original)
    changed['aesthetics'] = second.freeze(skills.AESTHETICS_SKILL_ID)
    changed['sha256'] = digest({k:v for k,v in changed.items() if k!='sha256'})
    with pytest.raises(ServiceError, match='release_mismatch'):
        skills.validate_binding(changed)
    (first.root/skills.AESTHETICS_SKILL_ID/'references/positive-cases.md').write_bytes(b'changed')
    with pytest.raises(ServiceError, match='content_changed'):
        first.freeze('production-review')
    assert snapshots.get('owner', 'job') == original


def test_combined_capability_uses_same_blinded_inputs_and_never_grants_approval(tmp_path):
    request, images = request_fixture()
    frozen = repository(tmp_path).freeze('capability-review')
    messages = build_review_messages(request, images, evaluation_skill_binding=frozen)
    content = messages[1]['content']
    assert len([item for item in content if item['type']=='image_url']) == len(images)
    assert 'aesthetics' in json.loads(content[0]['text'])['output_contract']
    opinion = review_fixture(request)
    with pytest.raises(ServiceError, match='aesthetics_binding'):
        skills.check_review_contract(opinion, frozen)
    opinion['aesthetics'] = assessment(opinion['comparison_frame_ids'][0])
    validated = validate_review_output(opinion, request)
    skills.check_review_contract(validated['opinion'], frozen)
    assert not validated['human_approved'] and not validated['auto_adopt']
    assert validated['opinion']['aesthetics'] == opinion['aesthetics']
    with pytest.raises(ServiceError):
        skills.check_review_contract(opinion, None)


def test_assessment_requires_actual_output_evidence_and_all_dimensions():
    frames = [dict(purpose='reference', frame_id='r'),dict(purpose='output', file_name='o')]
    for invalid in ('r', 'unseen'):
        with pytest.raises(ServiceError, match='evidence_invalid'):
            skills.validate_aesthetics(dict(aesthetics=assessment(invalid)), frames)
    report = assessment('o')
    report['depth'].update(status='insufficient_evidence', frame_ids=[], suggestion='')
    skills.validate_aesthetics(dict(aesthetics=report), frames)
    report['style']['suggestion'] = ''
    with pytest.raises(ServiceError, match='text_invalid'):
        skills.validate_aesthetics(dict(aesthetics=report), frames)
    del report['style']
    with pytest.raises(ServiceError, match='dimensions_invalid'):
        skills.validate_aesthetics(dict(aesthetics=report), frames)


@pytest.mark.parametrize('names', skills.COMBINED_RELEASES, ids=['nine','eleven'])
def test_compiler_checks_source_manifest_and_freezes_complete_release(tmp_path, monkeypatch, names):
    fixture = repository(tmp_path/'fixture', names=names)
    commit = 'b'*40
    raw = {}
    rows = []
    for name in sorted(names):
        prefix = 'skills/evaluation/'+name
        package = fixture.freeze(name)
        files = dict(package['files'], **{'provenance.json': '{}'})
        entries = []
        for path, value in files.items():
            key = prefix+'/'+path
            raw[key] = value.encode()
            entries.append(dict(path=key, bytes=len(raw[key]), sha256=skills._sha(raw[key])))
        rows.append(dict(id=name,path=prefix,files=entries))
    raw['catalog.json'] = canonical_bytes(dict(schema='panghu.skills.catalog.v1',skills=rows))

    def git(source, *args):
        if args[0] == 'remote':
            return skills.SOURCE_REPOSITORY.encode()
        if args[0] == 'rev-parse':
            return commit.encode()
        return raw[args[1].split(':',1)[1]]

    monkeypatch.setattr(evaluation_skill_release, '_git', git)
    report = evaluation_skill_release.build_release(tmp_path,tmp_path/'built',commit=commit,combined_reviews=True)
    assert set(report['skills']) == names and report['model_requests'] == 0
    if names == skills.CURRENT_SKILLS:
        raw['catalog.json'] = canonical_bytes(dict(schema='panghu.skills.catalog.v1',
            skills=[row for row in rows if row['id'] != skills.PERFORMANCE_SKILL_ID]))
        with pytest.raises(ServiceError, match='source_catalog_invalid'):
            evaluation_skill_release.build_release(tmp_path,tmp_path/'partial',commit=commit,combined_reviews=True)
        raw['catalog.json'] = canonical_bytes(dict(schema='panghu.skills.catalog.v1',skills=rows))
    raw['skills/evaluation/visual-aesthetics-review/references/calibration.md'] = b'out of date'
    with pytest.raises(ServiceError, match='source_catalog_changed'):
        evaluation_skill_release.build_release(tmp_path,tmp_path/'changed',commit=commit,combined_reviews=True)


@pytest.mark.parametrize('name', sorted(skills.STUDIO_SKILLS))
def test_studio_evaluation_loads_one_role_with_shared_aesthetics(tmp_path, name):
    repo = repository(tmp_path)
    frozen = repo.freeze(name)
    host = 'Preserve the immutable result contract. Cite the supplied sheet.'
    prompt, delivery = skills.render_studio_review(host, frozen, expected_skill_id=name)
    assert prompt.startswith(host)
    assert delivery['rendered_text_sha256'] == skills._sha(prompt.encode())
    assert len(canonical_bytes(dict(input_sha256='f'*64, evaluation_skill_binding=frozen))) <= 32768
    assert 'top-level aesthetics' in prompt
    for package, detail in ((frozen,delivery),(frozen['aesthetics'],delivery['aesthetics'])):
        assert detail['prompt_delivery_verified'] and detail['sha256'] == package['sha256']
        assert detail['source_commit'] == frozen['source_commit']
        for path in ('references/guidance.md', *skills.EXAMPLE_FILES):
            assert prompt.count(package['files'][path]) == 1
            assert path in detail['consumed_file_paths']
    for role in (skills.STUDIO_SKILLS - {name}) | {'production-review'}:
        with pytest.raises(ServiceError):
            skills.render_studio_review(host, repo.freeze(role), expected_skill_id=name)
    without = {k:v for k,v in frozen.items() if k not in {'aesthetics','sha256'}}
    with pytest.raises(ServiceError, match='binding_invalid'):
        skills.validate_binding(dict(without,sha256=digest(without)))
    with pytest.raises(ServiceError, match='aesthetics_binding'):
        skills.check_review_contract(dict(passed=True), frozen)
    opinion = dict(passed=True,aesthetics=assessment('sheet'))
    skills.check_review_contract(opinion,frozen)
    skills.validate_aesthetics(opinion,[dict(frame_id='sheet',file_name='sheet.png')])
    with pytest.raises(ServiceError, match='evidence_invalid'):
        skills.validate_aesthetics(opinion,[dict(frame_id='different-sheet')])


def test_legacy_combined_release_retains_original_pairs_without_studio_fallback(tmp_path):
    original = repository(tmp_path/'old', names=skills.NINE_SKILLS)
    for role in skills.SURFACES:
        assert original.freeze(role)['aesthetics']['skill_id'] == skills.AESTHETICS_SKILL_ID
    for role in skills.STUDIO_SKILLS:
        assert not original.supports(role)
        with pytest.raises(ServiceError, match='release_missing') as error:
            original.freeze(role)
        assert error.value.status == 503
    partial = repository(tmp_path/'partial', names=skills.NINE_SKILLS | {skills.ART_DESIGN_SKILL_ID})
    with pytest.raises(ServiceError, match='catalog_invalid'):
        partial.freeze(skills.ART_DESIGN_SKILL_ID)
