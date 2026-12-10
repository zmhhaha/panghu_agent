"""Synthetic stopped captures verify all three new technical suites offline."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service import worker_entry
from agent_service.animation_skills_contract import bundle_files, freeze_skill_catalog
from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.deploy import mixed_rendering_acceptance as admission
from agent_service.deploy.mixed_rendering_catalog import (
    PROFILES, SUITES, measure_mixed_rendering_bundle, prepare_mixed_rendering_catalog, role,
)
from agent_service.profiles import implementation
from agent_service.profiles.video_joint_plan_mixed import (
    PROFILE as JOINT_PLAN_PROFILE, JOINT_PLAN_TIMEOUT_PROFILE_REVISION, JOINT_PLAN_TIMEOUT_SECONDS,
)
from agent_service.profiles.video_joint_plan_mixed_contract import PLAN_CONTENT_FIELDS, planning_method_task
from agent_service.worker_entry import HostConfig, accepted_host
from test_animation_review_catalog import IMAGE, public_config
from test_candidate_scenario import synthetic_source_root_owner
from test_mixed_rendering_contracts import plan, module_document, raw_result
import test_wikiskill_acceptance as captures


def prepare(profile, profile_revision='1'):
    manifests, _ = measure_mixed_rendering_bundle(profile)
    return prepare_mixed_rendering_catalog(public_config(), profile=profile, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool', profile_revision=profile_revision)


def role_source(tmp_path, profile, *, profile_revision='1', refine=False, **unused):
    module = role(profile)
    if profile == 'video.animation-film-module.v2':
        context = module_document('three')
        raw = raw_result(context, 'three', ['three', 'canvas', 'html-svg'])
    else:
        context, raw = plan()
        if profile == 'video.joint-plan.v3':
            if refine:
                context['refinement'] = dict(version_id='prior-candidate', notes=['Keep the visual layout.'],
                    previous_plan={field: deepcopy(raw[field]) for field in PLAN_CONTENT_FIELDS})
            context['skill_catalog'] = freeze_skill_catalog([], recipient_owner='author', consumer_id='planner',
                task_sha256=digest(planning_method_task(context)), allowed_engines=context['allowed_engines'])
            raw.update(input_sha256=digest(context), skill_decisions=[])
            for scene in raw['scenes']:
                scene['spatial_review'] = None
        else:
            context = dict(schema_version='video-resource-plan-input.v2', joint_input=context,
                joint_input_sha256=digest(context), joint_result=raw, joint_result_sha256=digest(raw),
                producer_catalog=[], producer_catalog_sha256=digest([]))
            raw = dict(schema_version='video-resource-plan-result.v2', input_sha256=digest(context),
                resource_plan=dict(nodes=[], budget=dict(max_attempts=1, max_attempts_per_node=1)),
                reason='Runtime composition is sufficient.', warnings=[])
    files = [InlineFile.from_bytes(module.INPUT_NAME, canonical_bytes(context))]
    if profile != 'video.resource-plan.v2':
        files.extend(bundle_files(context['skill_catalog'], []))
    workspace = tmp_path / 'new-role-business'
    for item in files:
        target = workspace / 'inputs' / item.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.content())
    captures.save(workspace / 'output.json', raw)
    attempt = str(uuid4())
    task = (module.planner_task(context, digest(context)) if profile == JOINT_PLAN_PROFILE
        else dict(input_sha256=digest(context)))
    envelope = SimpleNamespace(profile=profile, profile_revision=profile_revision, attempt_id=attempt,
        task=task, inputs=files, checkpoint_inputs=[], checkpoint_ref=None)
    handler = implementation(profile, profile_revision)
    proof = StopEvidence(attempt, True, ('synthetic-writer',))
    if profile == 'video.resource-plan.v2':
        artifacts = handler.collect_output(workspace, envelope, proof)
    else:
        observer = handler.create_tool_observer(workspace, envelope.task)
        artifacts = handler.collect_output_with_host_evidence(workspace, envelope, proof, observer.finish(attempt))
    return (context, {item.name: item.content() for item in files}, artifacts), attempt


def capture(tmp_path, monkeypatch, profile, profile_revision='1'):
    monkeypatch.setattr(captures, 'profile_module', role)
    monkeypatch.setattr(captures, 'COMPILER_PROFILES', ())
    monkeypatch.setattr(captures, 'prepare', lambda profile: prepare(profile, profile_revision))
    monkeypatch.setattr(captures, 'role_source', lambda *args, **kwargs:
        role_source(*args, profile_revision=profile_revision, **kwargs))
    monkeypatch.setattr(worker_entry, '_read_operator_json', lambda path, **kwargs: captures.read(path))
    return captures.capture(tmp_path, profile)


@pytest.mark.parametrize('profile', PROFILES)
def test_exact_new_role_capture_creates_only_a_disabled_technical_host(tmp_path, monkeypatch, profile, synthetic_source_root_owner):
    directory, root, _, artifact = capture(tmp_path, monkeypatch, profile)
    before = {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob('*') if path.is_file()}
    host, report = admission.assess_candidate(directory, source_root=Path(admission.__file__).parents[1])
    summary = admission.review_candidate(directory, tmp_path / 'disabled-technical-host',
        source_root=Path(admission.__file__).parents[1])
    assert report['suite'] == summary['suite'] == SUITES[profile]
    assert report['rendering_verified'] is False and report['acceptance_created'] is False
    assert summary['accepted_host'] and not summary['enabled'] and summary['model_requests'] == 0
    assert {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob('*') if path.is_file()} == before
    config_path = tmp_path / 'disabled-technical-host' / 'worker-configs' / summary['host_config_map']
    config = HostConfig.model_validate(captures.read(config_path / 'config.json'))
    assert accepted_host(config, config_path / 'acceptance.json')
    if profile == 'video.animation-film-module.v2':
        assert report['checks']['rendering_selection'] == artifact['rendering_selection']
    if profile != 'video.resource-plan.v2':
        assert report['checks']['skill_use_required'] is False and report['checks']['actual_root_read_count'] == 0


def test_extended_joint_plan_capture_can_be_technically_accepted(tmp_path, monkeypatch, synthetic_source_root_owner):
    directory, root, _, _ = capture(tmp_path, monkeypatch, JOINT_PLAN_PROFILE, JOINT_PLAN_TIMEOUT_PROFILE_REVISION)
    summary = admission.review_candidate(directory, tmp_path / 'extended-technical-host',
        source_root=Path(admission.__file__).parents[1])
    assert summary['profile_revision'] == JOINT_PLAN_TIMEOUT_PROFILE_REVISION
    assert summary['accepted_host'] and not summary['enabled']
    deadlines = {row['metadata']['name'].rsplit('-', 1)[-1]: row['spec']['activeDeadlineSeconds']
        for row in captures.read(root / 'manifest.json')['items'] if row['kind'] == 'Pod'}
    assert deadlines == {'proxy': JOINT_PLAN_TIMEOUT_SECONDS + 180, 'worker': JOINT_PLAN_TIMEOUT_SECONDS + 90}


def test_refinement_admission_binds_task_marker_to_the_frozen_plan(tmp_path):
    profile = JOINT_PLAN_PROFILE
    revision = JOINT_PLAN_TIMEOUT_PROFILE_REVISION
    (context, files, artifacts), attempt = role_source(tmp_path, profile, profile_revision=revision, refine=True)
    root = tmp_path / 'candidate-output'
    for name, raw in files.items():
        captures.save(root / name, raw)
    for item in artifacts:
        captures.save(root / item.name, item.content())
    task = role(profile).planner_task(context, digest(context))
    envelope = SimpleNamespace(profile=profile, profile_revision=revision, attempt_id=attempt,
        task=task, inputs=[InlineFile.from_bytes(name, raw) for name, raw in files.items()])
    result = SimpleNamespace(artifacts=artifacts)
    assert admission._role_capture(root, envelope, result, {})[0] == context
    envelope.task = dict(input_sha256=task['input_sha256'])
    with pytest.raises(ServiceError, match='mixed_rendering_admission_input_mismatch'):
        admission._role_capture(root, envelope, result, {})


@pytest.mark.parametrize('profile', PROFILES)
def test_changed_profile_artifact_cannot_create_a_new_host(tmp_path, monkeypatch, profile, synthetic_source_root_owner):
    directory, root, _, _ = capture(tmp_path, monkeypatch, profile)
    module = role(profile)
    captures.edit(root, module.RESULT_NAME, lambda value: value.update(input_sha256='0' * 64))
    output = tmp_path / 'must-not-exist'
    with pytest.raises(ServiceError):
        admission.review_candidate(directory, output, source_root=Path(admission.__file__).parents[1])
    assert not output.exists()
