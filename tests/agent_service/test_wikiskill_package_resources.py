"""Measure real registered Wiki bundles; fixture POSIX ownership is not readiness."""
import hashlib
import json
from pathlib import Path

import pytest

from agent_service import resources
from agent_service.contracts import canonical_bytes, digest
from agent_service.deploy.wikiskill_catalog import measure_wikiskill_bundle, prepare_wikiskill_catalog
from agent_service.profiles import video_animation_wikiskill_v4 as module
from agent_service.worker_entry import HostConfig, host_policy, _host_registry
from test_animation_review_catalog import IMAGE, public_config

PROFILE='video.animation-wikiskill-compile.v4'


def measure_registered(config, tmp_path, monkeypatch):
    policy=host_policy(config);bundle=_host_registry(config).bundle(
        policy.execution_binding.bundle_name,policy.execution_binding.bundle_revision)
    selected=module.large_bundle(config.profile.revision,bundle_revision=bundle.revision)
    copied=tmp_path/'image-owned-large-bundle';copied.mkdir()
    for item in bundle.resources:
        target=copied/item.name;target.parent.mkdir(parents=True,exist_ok=True)
        target.write_bytes((selected.BUNDLE_ROOT/item.name).read_bytes())

    class OwnedStat:
        def __init__(self,value):
            self.value=value;self.st_uid=0;self.st_mode=value.st_mode&~0o022
        def __getattr__(self,key):return getattr(self.value,key)

    class OwnedPath(type(Path())):
        def lstat(self,*args,**kwargs):
            value=super().lstat(*args,**kwargs)
            try:self.relative_to(copied)
            except ValueError:return value
            return OwnedStat(value)

    root=OwnedPath(copied);monkeypatch.setattr(module,
        'ERRATA_BUNDLE_ROOT' if bundle.revision==module.ERRATA_BUNDLE_REVISION else 'LARGE_BUNDLE_ROOT',root)
    control=tmp_path/'control';control.mkdir()
    actual_root,manifest,checksum,skills,hashes=resources.measured_package(config,policy,control)
    expected=dict(bundle_revision=bundle.revision,
        local_files=[dict(path=item.name,sha256=item.sha256)for item in bundle.resources])
    assert actual_root==root
    assert manifest.read_bytes()==canonical_bytes(expected)
    assert checksum==hashlib.sha256(manifest.read_bytes()).hexdigest()==digest(expected)
    # Bundle identity includes metadata; measured package identity includes the
    # exact registered file inventory. Neither hash substitutes for the other.
    assert digest(bundle.model_dump(mode='json'))==policy.execution_binding.bundle_sha256
    assert all(hashlib.sha256((root/row['path']).read_bytes()).hexdigest()==row['sha256']
        for row in json.loads(manifest.read_bytes())['local_files'])
    assert tuple(hashlib.sha256(path.read_bytes()).hexdigest()for path in skills)==hashes
    return dict(profile=policy.name,profile_revision=policy.revision,
        bundle_revision=bundle.revision,binding_bundle_sha256=policy.execution_binding.bundle_sha256,
        measured_package_sha256=checksum,files=len(bundle.resources),
        copied_fixture_ownership_only=True,container_readiness_proven=False)


@pytest.mark.parametrize('revision',['4','5'])
def test_budget_revision_and_original_revision_measure_the_registered_large_bundle(revision,tmp_path,monkeypatch):
    manifests,_=measure_wikiskill_bundle(PROFILE,revision)
    _,hosts,_=prepare_wikiskill_catalog(public_config(),profile=PROFILE,profile_revision=revision,
        worker_image=IMAGE,source_pool_id='existing-pool',resource_manifests=manifests)
    config=HostConfig.model_validate(hosts[PROFILE])
    result=measure_registered(config,tmp_path,monkeypatch)
    assert result['bundle_revision']==module.large_bundle(revision).BUNDLE_REVISION
