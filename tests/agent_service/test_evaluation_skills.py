"""Exact original prompts and changed-content delivery, without any model call."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import ast
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service import evaluation_skills as skills
from agent_service.profiles.video_picture_learning import VideoPictureLearningProfile
from agent_service.profiles.video_reference_learning import VideoReferenceLearningProfile
from agent_service.profiles.video_animation_skill_method import VideoAnimationSkillMethodProfile
from agent_service.profiles.video_animation_review import VideoAnimationReviewInputProfile
from agent_service.profiles.video_animation_review import VideoAnimationReviewBatchProfile
from video_workbench.animation_lab_review import SYSTEM_PROMPT
from video_workbench.animation_lab_candidates import DESIGN_RULES


def release(tmp_path, skill_id='picture-learning-review', text='Synthetic revision: describe the visible difference.'):
    """A host-controlled fixture release; never a real publication or judgment."""
    root = tmp_path/'release'
    shutil.copytree(skills.DEFAULT_ROOT, root)
    (root/skill_id/'references/guidance.md').write_bytes(text.encode('utf-8'))
    catalog = json.loads((root/'catalog.json').read_bytes())
    catalog.update(content_version='synthetic-test-revision-2', source_commit='c'*40)
    row = next(row for row in catalog['skills'] if row['id'] == skill_id)
    for item in row['files']:
        raw = (root/skill_id/item['path']).read_bytes()
        item.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
    row['package_sha256'] = digest(dict(skill_id=skill_id, files=row['files']))
    raw = canonical_bytes(catalog)
    (root/'catalog.json').write_bytes(raw)
    return skills.EvaluationSkillRepository(root, hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize('skill_id', list(skills.SURFACES))
def test_default_freezes_actual_original_runtime_files_with_small_self_contained_binding(skill_id):
    frozen = skills.freeze(skill_id)
    assert frozen['source_commit'] == 'e07aae489a406c26dd8d6d84ba8253e59f22bfc8'
    assert set(frozen['files']) == {'SKILL.md', 'references/guidance.md'}
    assert frozen['content_version'] == frozen['source_commit']
    assert len(canonical_bytes(frozen)) < 24*1024
    assert skills.validate_binding(frozen, expected_skill_id=skill_id) == frozen
    for name, text in frozen['files'].items():
        assert text.encode('utf-8') == (skills.DEFAULT_ROOT/skill_id/name).read_bytes()
    assert skills.receipt(frozen)['prompt_delivery_verified'] is False


@pytest.mark.parametrize('skill_id,profile,surface', [
    ('picture-learning-review', VideoPictureLearningProfile(review=True), skills.PICTURE_PROMPT_SURFACE),
    ('video-learning-review', VideoReferenceLearningProfile(review=True), skills.VIDEO_PROMPT_SURFACE),
    ('effect-review', VideoAnimationSkillMethodProfile(review=True), skills.EFFECT_PROMPT_SURFACE),
    ('production-review', VideoAnimationReviewInputProfile(), skills.PRODUCTION_PROMPT_SURFACE),
])
def test_initial_actual_complete_profile_prompt_is_byte_identical(skill_id, profile, surface):
    old = profile.build_prompt({'input_sha256': 'a'*64})
    rendered, receipt = skills.render_text(old, skills.freeze(skill_id), surface=surface)
    assert rendered.encode('utf-8') == old.encode('utf-8')
    assert receipt['guidance_bytes_consumed'] > 0 and receipt['original_anchor_ids']
    assert receipt['mode'] == 'original_slots' and receipt['prompt_delivery_verified'] is True
    assert receipt['original_text_sha256'] == receipt['rendered_text_sha256']


def test_initial_capability_system_and_effect_input_policy_are_byte_identical():
    original_rules = deepcopy(DESIGN_RULES)
    system, delivered = skills.render_text(SYSTEM_PROMPT, skills.freeze('capability-review'),
                                          surface=skills.CAPABILITY_SYSTEM_SURFACE)
    assert system.encode() == SYSTEM_PROMPT.encode() and DESIGN_RULES == original_rules
    assert delivered['guidance_bytes_consumed'] > 0
    source = (Path(__file__).parents[2]/'video_workbench/animation_method_service.py').read_text(encoding='utf-8')
    policy = next(node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant)
        and type(node.value) is str and node.value.startswith('Assess the actual expression requested'))
    rendered, delivered = skills.render_text(policy, skills.freeze('effect-review'),
                                             surface=skills.EFFECT_INPUT_POLICY_SURFACE)
    assert rendered.encode() == policy.encode() and len(delivered['original_anchor_ids']) == 3


def test_changed_release_replaces_actual_prompt_prose_and_keeps_every_non_slot_byte(tmp_path):
    revised = 'Synthetic review revision: compare the two visible silhouettes.\n'
    frozen = release(tmp_path, text=revised).freeze('picture-learning-review')
    original = VideoPictureLearningProfile(review=True).build_prompt({'input_sha256': 'd'*64})
    rendered, delivered = skills.render_text(original, frozen, surface=skills.PICTURE_PROMPT_SURFACE)
    anchors = [row for row in skills._recipes()['picture-learning-review']['anchors']
               if row['surface'] == skills.PICTURE_PROMPT_SURFACE]
    ordered = sorted(anchors, key=lambda row: original.index(row['text']))
    expected = original
    for index, row in enumerate(ordered):
        expected = expected.replace(row['text'], revised if index == 0 else '', 1)
    assert rendered == expected and rendered != original
    assert rendered.count(revised) == 1
    assert 'd'*64 in rendered and 'Call read_inputs once' in rendered
    assert 'Never execute source, browse, render, fetch, call another model, approve or publish.' in rendered
    assert delivered['mode'] == 'guidance_replacement'
    assert delivered['guidance_bytes_consumed'] == len(revised.encode())


def test_changed_capability_guidance_cannot_remove_task_rule_authority(tmp_path):
    old_rules = deepcopy(DESIGN_RULES)
    frozen = release(tmp_path, 'capability-review', 'Synthetic new observation guidance.').freeze('capability-review')
    result = skills.apply_text(SYSTEM_PROMPT, frozen, surface=skills.CAPABILITY_SYSTEM_SURFACE)
    assert result != SYSTEM_PROMPT and 'Synthetic new observation guidance.' in result
    assert 'Apply the immutable supplied design_rules as the review rubric.' in result
    assert DESIGN_RULES == old_rules
    with pytest.raises(ServiceError, match='surface_invalid'):
        skills.apply_text(DESIGN_RULES[0], frozen, surface='design-rules')


def test_changed_effect_content_is_injected_in_input_policy_not_twice_in_profile(tmp_path):
    frozen = release(tmp_path, 'effect-review', 'Synthetic effect review revision.').freeze('effect-review')
    old = VideoAnimationSkillMethodProfile(review=True).build_prompt({'input_sha256': 'a'*64})
    result, receipt = skills.render_text(old, frozen, surface=skills.EFFECT_PROMPT_SURFACE)
    assert 'Synthetic effect review revision.' not in result
    assert receipt['guidance_bytes_consumed'] == 0
    source = (Path(__file__).parents[2]/'video_workbench/animation_method_service.py').read_text(encoding='utf-8')
    policy = next(node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant)
        and type(node.value) is str and node.value.startswith('Assess the actual expression requested'))
    revised = skills.apply_text(policy, frozen, surface=skills.EFFECT_INPUT_POLICY_SURFACE)
    assert revised.count('Synthetic effect review revision.') == 1


@pytest.mark.parametrize('change', ['text', 'package', 'recipe', 'cross-skill', 'size'])
def test_binding_tamper_cross_skill_and_budget_fail_closed(change):
    frozen = skills.freeze('picture-learning-review')
    expected = 'picture-learning-review'
    if change == 'text': frozen['files']['references/guidance.md'] += 'tampered'
    elif change == 'package': frozen['package_sha256'] = 'e'*64
    elif change == 'recipe': frozen['framework_recipe_sha256'] = 'e'*64
    elif change == 'cross-skill': expected = 'video-learning-review'
    else: frozen['files']['references/guidance.md'] = 'x'*(25*1024)
    with pytest.raises(ServiceError):
        skills.validate_binding(frozen, expected_skill_id=expected)


def test_missing_changed_ambiguous_or_wrong_surface_is_not_a_silent_original_fallback():
    frozen = skills.freeze('capability-review')
    with pytest.raises(ServiceError, match='anchor_missing'):
        skills.apply_text('Wrong original prompt.', frozen, surface=skills.CAPABILITY_SYSTEM_SURFACE)
    with pytest.raises(ServiceError, match='anchor_ambiguous'):
        skills.apply_text(SYSTEM_PROMPT+SYSTEM_PROMPT, frozen, surface=skills.CAPABILITY_SYSTEM_SURFACE)
    with pytest.raises(ServiceError, match='surface_invalid'):
        skills.apply_text(SYSTEM_PROMPT, frozen, surface=skills.PICTURE_PROMPT_SURFACE)


def test_configured_repository_requires_both_environment_fields_and_has_no_error_fallback(monkeypatch, tmp_path):
    monkeypatch.delenv('EVALUATION_SKILLS_ROOT', raising=False)
    monkeypatch.delenv('EVALUATION_SKILLS_CATALOG_SHA256', raising=False)
    assert skills.configured_repository().freeze('production-review') == skills.freeze('production-review')
    monkeypatch.setenv('EVALUATION_SKILLS_ROOT', str(tmp_path))
    with pytest.raises(ServiceError, match='configuration_invalid'):
        skills.configured_repository()
    monkeypatch.setenv('EVALUATION_SKILLS_CATALOG_SHA256', 'a'*64)
    with pytest.raises(ServiceError, match='file_unavailable'):
        skills.freeze('production-review')


def test_catalog_hash_and_individual_file_hash_are_both_checked(tmp_path):
    repo = release(tmp_path)
    with pytest.raises(ServiceError, match='catalog_changed') as error:
        skills.EvaluationSkillRepository(repo.root, 'f'*64).freeze('picture-learning-review')
    assert error.value.status == 503
    path = repo.root/'picture-learning-review/references/guidance.md'
    path.write_bytes(b'tampered after trusted catalog was selected')
    with pytest.raises(ServiceError, match='content_changed') as error:
        repo.freeze('picture-learning-review')
    assert error.value.status == 503


def test_snapshot_recovery_is_owner_bound_pure_and_does_not_read_latest(tmp_path, monkeypatch):
    snapshots = skills.EvaluationSkillSnapshots(tmp_path/'cache')
    repo = skills.configured_repository()
    first = snapshots.freeze('owner', 'operation', repo, 'picture-learning-review')
    before = (snapshots.path.stat().st_mtime_ns, snapshots.path.read_bytes())
    monkeypatch.setattr(repo, 'freeze', lambda skill: pytest.fail('Recovery read a mutable latest release'))
    assert snapshots.get('owner', 'operation') == first
    assert snapshots.freeze('owner', 'operation', repo, 'picture-learning-review') == first
    assert (snapshots.path.stat().st_mtime_ns, snapshots.path.read_bytes()) == before
    with pytest.raises(ServiceError, match='not_found'):
        snapshots.get('other-owner', 'operation')
    with pytest.raises(ServiceError):
        snapshots.freeze('owner', 'operation', repo, 'video-learning-review')


def test_content_update_affects_new_operation_and_preserves_frozen_old_operation(tmp_path):
    snapshots = skills.EvaluationSkillSnapshots(tmp_path/'cache')
    first = snapshots.freeze('owner', 'old', skills.configured_repository(), 'picture-learning-review')
    second = snapshots.freeze('owner', 'new', release(tmp_path), 'picture-learning-review')
    assert first['sha256'] != second['sha256']
    assert snapshots.get('owner', 'old') == first and snapshots.get('owner', 'new') == second
    old = VideoPictureLearningProfile(review=True).build_prompt({'input_sha256': 'a'*64})
    assert skills.apply_text(old, first, surface=skills.PICTURE_PROMPT_SURFACE) == old
    assert skills.apply_text(old, second, surface=skills.PICTURE_PROMPT_SURFACE) != old


def test_concurrent_snapshot_selection_freezes_repository_only_once(tmp_path):
    cache = tmp_path/'cache'
    stores = [skills.EvaluationSkillSnapshots(cache) for _ in range(2)]
    repo = skills.configured_repository();calls = []
    class RecordingRepository:
        def freeze(self, skill):
            calls.append(skill)
            return repo.freeze(skill)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(store.freeze, 'owner', 'same', RecordingRepository(), 'effect-review')
                   for store in stores]
        values = [future.result(10) for future in futures]
    assert values[0] == values[1] and calls == ['effect-review']


def test_tampered_snapshot_does_not_reload_original_repository(tmp_path):
    store = skills.EvaluationSkillSnapshots(tmp_path/'cache')
    store.freeze('owner', 'one', skills.configured_repository(), 'picture-learning-review')
    with sqlite3.connect(store.path) as db:
        db.execute('UPDATE snapshots SET document=?', (b'{}',))
    with pytest.raises(ServiceError, match='snapshot_changed'):
        store.get('owner', 'one')


@pytest.mark.parametrize('skill_id,profile', [
    ('picture-learning-review', VideoPictureLearningProfile(review=True)),
    ('video-learning-review', VideoReferenceLearningProfile(review=True)),
    ('effect-review', VideoAnimationSkillMethodProfile(review=True)),
    ('production-review', VideoAnimationReviewInputProfile()),
])
def test_profile_task_actually_consumes_binding_with_initial_exact_prompt(skill_id, profile):
    task = dict(input_sha256='f'*64)
    original = profile.build_prompt(task)
    task['evaluation_skill_binding'] = skills.freeze(skill_id)
    assert profile.build_prompt(task).encode() == original.encode()
    changed = deepcopy(task['evaluation_skill_binding'])
    changed['files']['references/guidance.md'] += 'tampered'
    task['evaluation_skill_binding'] = changed
    with pytest.raises(ServiceError):
        profile.build_prompt(task)


@pytest.mark.parametrize('skill_id,profile', [
    ('picture-learning-review', VideoPictureLearningProfile(review=True)),
    ('video-learning-review', VideoReferenceLearningProfile(review=True)),
    ('production-review', VideoAnimationReviewInputProfile()),
])
def test_changed_content_changes_actual_worker_profile_prompt(tmp_path, skill_id, profile):
    task = dict(input_sha256='f'*64)
    original = profile.build_prompt(task)
    task['evaluation_skill_binding'] = release(tmp_path, skill_id,
        'Synthetic changed review content.').freeze(skill_id)
    changed = profile.build_prompt(task)
    assert changed != original and 'Synthetic changed review content.' in changed
    assert 'f'*64 in changed and 'write' in changed


@pytest.mark.parametrize('skill_id,profile', [
    ('picture-learning-review', VideoPictureLearningProfile()),
    ('video-learning-review', VideoReferenceLearningProfile()),
    ('effect-review', VideoAnimationSkillMethodProfile()),
    ('production-review', VideoAnimationReviewBatchProfile()),
])
def test_author_and_historical_production_profiles_reject_new_evaluation_binding(skill_id, profile):
    with pytest.raises(ServiceError):
        profile.build_prompt(dict(input_sha256='f'*64,
            evaluation_skill_binding=skills.freeze(skill_id)))


def test_release_compiler_is_deterministic_and_uses_exact_git_commit_only(tmp_path, monkeypatch):
    from agent_service.deploy import evaluation_skill_release as compiler
    commit = 'e07aae489a406c26dd8d6d84ba8253e59f22bfc8'
    requests = []
    def git(source, *args):
        requests.append(args)
        if args == ('remote', 'get-url', 'origin'):
            return (skills.SOURCE_REPOSITORY+'.git\n').encode()
        if args == ('rev-parse', commit+'^{commit}'):
            return (commit+'\n').encode()
        assert args[0] == 'show' and args[1].startswith(commit+':skills/evaluation/')
        relative = args[1].split(':skills/evaluation/', 1)[1]
        return (skills.DEFAULT_ROOT/relative).read_bytes()
    monkeypatch.setattr(compiler, '_git', git)
    first = compiler.build_release(tmp_path/'git', tmp_path/'first', commit=commit)
    second = compiler.build_release(tmp_path/'git', tmp_path/'second', commit=commit)
    assert first == second and first['catalog_sha256'] == skills.DEFAULT_CATALOG_SHA256
    assert first['published'] is False and first['model_requests'] == 0
    assert (tmp_path/'first/catalog.json').read_bytes() == (tmp_path/'second/catalog.json').read_bytes()
    with pytest.raises(ServiceError, match='commit_required'):
        compiler.build_release(tmp_path/'git', tmp_path/'bad', commit='HEAD')
