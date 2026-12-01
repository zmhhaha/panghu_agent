"""Recorded film bundle pins select their exact independently measured bytes."""
import hashlib
import json
from pathlib import Path

import pytest

from agent_service import resources
from agent_service.deploy.mixed_rendering_catalog import (
    measure_mixed_rendering_bundle, prepare_mixed_rendering_catalog,
)
from agent_service.profiles import video_animation_film_module_mixed as film
from agent_service.worker_entry import HostConfig, host_policy
from test_animation_review_catalog import IMAGE, public_config


@pytest.mark.parametrize('revision', ['animation-film-module-v5', 'animation-film-module-v6'])
def test_registered_film_resource_measurement_uses_recorded_bundle_revision(monkeypatch, tmp_path, revision):
    source_root = film.BUNDLE_ROOT.parent
    verify = film.verified_bundle
    # Reconstruct either immutable registry identity with its original resources;
    # this creates no worker, admission, model request or execution identity.
    with monkeypatch.context() as historical:
        historical.setattr(film, 'BUNDLE_REVISION', revision)
        historical.setattr(film, 'BUNDLE_ROOT', source_root / revision)
        historical.setattr(film, 'BUNDLE_MANIFEST_SHA256', film.HISTORICAL_BUNDLES[revision][1])
        historical.setattr(film, 'verified_bundle', lambda: verify(revision))
        manifests, _ = measure_mixed_rendering_bundle(film.PROFILE)
        _, hosts, _ = prepare_mixed_rendering_catalog(public_config(), profile=film.PROFILE,
            worker_image=IMAGE, resource_manifests=manifests, source_pool_id='existing-pool')
    config = HostConfig.model_validate(hosts[film.PROFILE])
    policy = host_policy(config)
    assert film.BUNDLE_REVISION == 'animation-film-module-v6'
    assert policy.execution_binding.bundle_revision == revision

    image_root = tmp_path / 'image-resources'
    names = {'manifest.json', *film.BUNDLE_FILES}
    for bundle in ('animation-film-module-v5', 'animation-film-module-v6'):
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
    monkeypatch.setattr(film, 'BUNDLE_ROOT', ImageOwnedPath(image_root / film.BUNDLE_REVISION))
    control = tmp_path / 'control'
    control.mkdir()
    root, manifest, checksum, skills, skill_hashes = resources.measured_package(config, policy, control)
    assert root == image_root / revision
    assert hashlib.sha256((root / 'manifest.json').read_bytes()).hexdigest() == film.HISTORICAL_BUNDLES[revision][1]
    assert hashlib.sha256(manifest.read_bytes()).hexdigest() == checksum
    package = json.loads(manifest.read_bytes())
    assert package['bundle_revision'] == revision
    assert {row['path'] for row in package['local_files']} == names
    for row in package['local_files']:
        assert hashlib.sha256((root / row['path']).read_bytes()).hexdigest() == row['sha256']
    assert set(skills) == {root / 'author-procedure/SKILL.md', root / 'foundation/SKILL.md'}
    assert set(skill_hashes) == {hashlib.sha256(path.read_bytes()).hexdigest() for path in skills}

