"""Recorded role bundle pins select their exact independently measured bytes."""
import hashlib
import json
from pathlib import Path

import pytest

from agent_service import resources
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.profiles import implementation_for_binding
from agent_service.profiles import video_joint_plan_mixed as planner
from agent_service.deploy.mixed_rendering_catalog import (
    measure_mixed_rendering_bundle, prepare_mixed_rendering_catalog,
)
from agent_service.profiles import video_animation_film_module_mixed as film
from agent_service.worker_entry import HostConfig, host_policy
from test_animation_review_catalog import IMAGE, public_config


@pytest.mark.parametrize(('role', 'revision'), [
    (film, 'animation-film-module-v5'), (film, 'animation-film-module-v6'), (film, 'animation-film-module-v7'),
    (planner, 'video-joint-plan-v3'), (planner, 'video-joint-plan-v4'), (planner, 'video-joint-plan-v5'),
    (planner, 'video-joint-plan-v6'), (planner, 'video-joint-plan-v7'), (planner, 'video-joint-plan-v8'),
])
def test_registered_role_resource_measurement_uses_recorded_bundle_revision(monkeypatch, tmp_path, role, revision):
    source_root = role.BUNDLE_ROOT.parent
    verify = role.verified_bundle
    # Reconstruct either immutable registry identity with its original resources;
    # this creates no worker, admission, model request or execution identity.
    with monkeypatch.context() as historical:
        historical.setattr(role, 'BUNDLE_REVISION', revision)
        historical.setattr(role, 'BUNDLE_ROOT', source_root / revision)
        historical.setattr(role, 'BUNDLE_MANIFEST_SHA256', role.HISTORICAL_BUNDLES[revision][1])
        historical.setattr(role, 'verified_bundle', lambda: verify(revision))
        manifests, _ = measure_mixed_rendering_bundle(role.PROFILE)
        _, hosts, _ = prepare_mixed_rendering_catalog(public_config(), profile=role.PROFILE,
            worker_image=IMAGE, resource_manifests=manifests, source_pool_id='existing-pool')
    config = HostConfig.model_validate(hosts[role.PROFILE])
    policy = host_policy(config)
    assert policy.execution_binding.bundle_revision == revision

    image_root = tmp_path / 'image-resources'
    names = {'manifest.json', *role.BUNDLE_FILES}
    for bundle in role.HISTORICAL_BUNDLES:
        for name in names:
            target = image_root / bundle / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((source_root / bundle / name).read_bytes())

    class ImageOwnedStat:
        def __init__(self, observed):
            self.observed = observed
            self.st_uid = 0
            self.st_mode = observed.st_mode & ~0o022

        def __getattr__(self, name):
            return getattr(self.observed, name)

    class ImageOwnedPath(type(Path())):
        def lstat(self, *args, **kwargs):
            observed = super().lstat(*args, **kwargs)
            try:
                self.relative_to(image_root)
            except ValueError:
                return observed
            return ImageOwnedStat(observed)

    # Only copied image ownership metadata is synthetic. The catalog, policy,
    # verifier, original file hashes and measured package are real.
    monkeypatch.setattr(role, 'BUNDLE_ROOT', ImageOwnedPath(image_root / role.BUNDLE_REVISION))
    control = tmp_path / 'control'
    control.mkdir()
    root, manifest, checksum, skills, skill_hashes = resources.measured_package(config, policy, control)
    assert root == image_root / revision
    assert hashlib.sha256((root / 'manifest.json').read_bytes()).hexdigest() == role.HISTORICAL_BUNDLES[revision][1]
    assert hashlib.sha256(manifest.read_bytes()).hexdigest() == checksum
    package = json.loads(manifest.read_bytes())
    assert package['bundle_revision'] == revision
    assert {row['path'] for row in package['local_files']} == names
    for row in package['local_files']:
        assert hashlib.sha256((root / row['path']).read_bytes()).hexdigest() == row['sha256']
    assert set(skills) == {root / name for name in names if name.endswith('/SKILL.md')}
    assert set(skill_hashes) == {hashlib.sha256(path.read_bytes()).hexdigest() for path in skills}

    task = {'input_sha256': 'a' * 64}
    worker_profile = implementation_for_binding(policy)
    runtime = DomainExecutionProfile(policy, revision)
    wire = dict(schema_version='1', task_id='candidate', runtime_revision=policy.runtime_revision,
        skill_bundle_revision=revision, timeout_seconds=60, execution_deadline_at='2030-01-02T00:00:00Z', task=task)
    prompt = worker_profile.build_prompt(task)
    assert worker_profile.bundle_revision == revision
    assert runtime.build_prompt(wire) == prompt
    assert role.HISTORICAL_BUNDLES[revision][0] in prompt
    if role is planner:
        assert ('For each shot, include spatial_review.' in prompt) == (revision in {'video-joint-plan-v7', 'video-joint-plan-v8'})
    expected = {
        'video-joint-plan-v3': '1b9bec811fc7ae7f8183c001634b5409f4c029b0f1f032f95a443d4d86733ad1',
        'video-joint-plan-v5': '3e8e8f125b4e3f4f8eab81ca91058282e4b408cbcec4946367bcf424e56404f9',
        'animation-film-module-v6': '8a878b63e24114a170ee43eaf5cc3d7392f28578f87c7d0e03f158a638b40d0a',
    }
    if revision in expected:
        assert hashlib.sha256(prompt.encode()).hexdigest() == expected[revision]
