"""Measure declared package resources under fixed image-owned roots only."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

from .contracts import ServiceError, canonical_bytes


PPT_COMMIT = 'c350bc31e6d43b7bcf5234183d650ba8f9f4c9d7'
PPT_ROOT = Path('/opt/ppt-master')
RESEARCH_ROOT = Path(__file__).resolve().parent.parent / 'scientific_skills'
VIDEO_ROOT = Path(__file__).resolve().parent / 'resources' / 'video-workbench-v1'
MOTION_ROOT = Path(__file__).resolve().parent / 'resources' / 'video-motion-v1'
EXPLANATION_ROOT = Path(__file__).resolve().parent / 'resources' / 'video-explanation-v1'
PROCESS_ROOT = Path(__file__).resolve().parent / 'resources' / 'video-process-v1'
LEGACY_MOTION_MANIFEST_SHA256 = '4eba854c6f858a6ec18eb01687a87865dca53efc1346eb4456e6a47bd9dac104'


def motion_package_root(revision):
    """Resolve only reviewed bundle identities; old pools retain their v1 bytes."""
    from .profiles.video import _read
    from .profiles.video_motion import BUNDLE_REVISION, BUNDLE_ROOT, verified_bundle
    if revision == BUNDLE_REVISION:
        verified_bundle()
        return BUNDLE_ROOT
    if revision != 'video-motion-v1':
        raise ServiceError('package_bundle_revision_unsupported', 503)
    raw = _read(MOTION_ROOT, 'manifest.json', 65536)
    if hashlib.sha256(raw).hexdigest() != LEGACY_MOTION_MANIFEST_SHA256:
        raise ServiceError('motion_bundle_integrity', 422)
    # The fixed manifest supplies a bounded, exact four-file inventory. Never
    # interpret a caller-controlled revision as a filesystem path.
    for row in json.loads(raw)['local_files']:
        content = _read(MOTION_ROOT, row['path'], 128 * 1024)
        if hashlib.sha256(content).hexdigest() != row['sha256']:
            raise ServiceError('motion_bundle_integrity', 422)
    return MOTION_ROOT


def _runtime_documents(profile, resources):
    # The editorial prompt embeds the verified contract. Its stage-specific
    # review guidance comes from the task, never an image-local SKILL.md.
    if profile in {'video.joint-plan-editorial-review.v1', 'video.art-studio.v1'}:
        return tuple(item for item in resources if item.name == 'CONTRACT.md')
    return tuple(item for item in resources if item.name.endswith('/SKILL.md'))


def measured_package(config, policy, control_root):
    from .worker_entry import _host_registry
    registry = _host_registry(config)
    pins = policy.execution_binding
    if pins is None:
        raise ServiceError('execution_binding_required', 503)
    bundle = registry.bundle(pins.bundle_name, pins.bundle_revision)
    if policy.name.startswith('ppt.'):
        root = PPT_ROOT
        mandatory = {'skills/ppt-master/SKILL.md', 'LICENSE'}
        commit = Path('/opt/ppt-service/build-info/ppt-master.commit')
        if commit.read_text().strip() != PPT_COMMIT:
            raise ServiceError('package_provenance_mismatch', 503)
    elif policy.name.startswith('research.'):
        root = RESEARCH_ROOT
        mandatory = {'research-procedure/SKILL.md', 'task-template.md', 'LICENSE'}
        from .profiles.research import verified_bundle
        verified_bundle()
    elif policy.name in {'video.joint-plan.v3', 'video.animation-film-module.v2', 'video.resource-plan.v2'}:
        if policy.name == 'video.joint-plan.v3':
            from .profiles import video_joint_plan_mixed as role
        elif policy.name == 'video.animation-film-module.v2':
            from .profiles import video_animation_film_module_mixed as role
        else:
            from .profiles import video_resource_plan_mixed as role
        mandatory = {'manifest.json', *role.BUNDLE_FILES}
        if policy.name == 'video.joint-plan.v3':
            role.verified_bundle(pins.bundle_revision)
            root = role.bundle_root(pins.bundle_revision)
        elif policy.name == 'video.animation-film-module.v2':
            role.verified_bundle(pins.bundle_revision)
            root = (role.BUNDLE_ROOT if pins.bundle_revision == role.BUNDLE_REVISION
                else role.BUNDLE_ROOT.parent / pins.bundle_revision)
        else:
            root = role.BUNDLE_ROOT
            role.verified_bundle()
    elif policy.name in {'video.joint-plan-creative.v1', 'video.joint-plan-technical.v1'}:
        from .profiles import video_joint_plan_mixed as role
        if pins.bundle_revision != role.BUNDLE_REVISION:
            raise ServiceError('package_bundle_revision_unsupported', 503)
        role.verified_bundle(pins.bundle_revision)
        root = role.bundle_root(pins.bundle_revision)
        mandatory = {'manifest.json', *role.BUNDLE_FILES}
    elif policy.name == 'video.resource-plan.v1':
        from .profiles.video_resource_plan import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.art-studio.v1':
        from .profiles.video_art_studio import BUNDLE_ROOT, BUNDLE_FILES, BUNDLE_REVISION, verified_bundle
        if pins.bundle_revision != BUNDLE_REVISION:
            raise ServiceError('package_bundle_revision_unsupported', 503)
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.joint-plan-editorial-review.v1':
        from .profiles.video_joint_plan_editorial import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.joint-plan.v1':
        from .profiles.video_joint_plan import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.explanation-plan.v1':
        root = EXPLANATION_ROOT
        mandatory = {'explanation-procedure/SKILL.md', 'CONTRACT.md', 'RESULT.schema.json', 'LICENSE'}
        from .profiles.video_explanation import verified_bundle
        verified_bundle()
    elif policy.name == 'video.process-plan.v1':
        root = PROCESS_ROOT
        mandatory = {'process-procedure/SKILL.md', 'CONTRACT.md', 'PLAN.schema.json', 'LICENSE'}
        from .profiles.video_process import verified_bundle
        verified_bundle()
    elif policy.name == 'video.animation-experiment.v1':
        from .profiles.video_animation_experiment import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name in {'video.animation-observe.v1', 'video.animation-review.v1'}:
        from .profiles.video_animation_review import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-create.v2':
        from .profiles.video_animation_create import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-review.v2':
        from .profiles.video_animation_review import (
            SEQUENCE_BUNDLE_ROOT, SEQUENCE_BUNDLE_FILES, verified_sequence_bundle)
        root = SEQUENCE_BUNDLE_ROOT
        mandatory = {'manifest.json', *SEQUENCE_BUNDLE_FILES}
        verified_sequence_bundle()
    elif policy.name == 'video.animation-review.v3':
        from .profiles.video_animation_review import (
            BATCH_BUNDLE_ROOT, BATCH_BUNDLE_FILES, verified_batch_bundle)
        root = BATCH_BUNDLE_ROOT
        mandatory = {'manifest.json', *BATCH_BUNDLE_FILES}
        verified_batch_bundle()
    elif policy.name == 'video.animation-review.v4':
        from .profiles.video_animation_review import (
            PACKED_BUNDLE_ROOT, PACKED_BUNDLE_FILES, verified_packed_bundle)
        root = PACKED_BUNDLE_ROOT
        mandatory = {'manifest.json', *PACKED_BUNDLE_FILES}
        verified_packed_bundle()
    elif policy.name in {'video.reference-learning-author.v1', 'video.reference-learning-review.v1'}:
        from .profiles.video_reference_learning import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.picture-learning-review.v2':
        from .profiles.video_picture_review_v2 import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name in {'video.picture-learning-author.v1', 'video.picture-learning-review.v1'}:
        from .profiles.video_picture_learning import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-collaboration.v1':
        from .profiles.video_animation_collaboration import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-wikiskill-compile.v4':
        from .profiles import video_animation_wikiskill_v4 as module
        if policy.revision in {'4', '5'}:
            module = module.large_bundle(policy.revision, bundle_revision=pins.bundle_revision)
        root = module.BUNDLE_ROOT
        mandatory = {'manifest.json', *module.BUNDLE_FILES}
        module.verified_bundle()
    elif policy.name == 'video.animation-wikiskill-compile.v3':
        from .profiles.video_animation_wikiskill_v3 import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-wikiskill-compile.v2':
        from .profiles.video_animation_wikiskill_v2 import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-wikiskill-compile.v1':
        from .profiles.video_animation_wikiskill import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.joint-plan.v2':
        from .profiles.video_joint_plan_skills import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name in {'video.animation-method-author.v1', 'video.animation-method-review.v1'}:
        from .profiles.video_animation_method import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name in {'video.animation-method-author.v2', 'video.animation-method-review.v2'}:
        from .profiles.video_animation_skill_method import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-production.v1':
        from .profiles.video_animation_production import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-production.v2':
        from .profiles.video_animation_production import FILM_BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = FILM_BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle(film=True)
    elif policy.name == 'video.animation-manim-recipe.v1':
        from .profiles.video_animation_manim_recipe import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-film-module.v1':
        from .profiles.video_animation_film_module import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.animation-production.v3':
        from .profiles.video_animation_skill_production import BUNDLE_ROOT, BUNDLE_FILES, verified_bundle
        root = BUNDLE_ROOT
        mandatory = {'manifest.json', *BUNDLE_FILES}
        verified_bundle()
    elif policy.name == 'video.motion-plan.v1':
        root = motion_package_root(pins.bundle_revision)
        mandatory = {'manifest.json', 'motion-procedure/SKILL.md', 'CONTRACT.md', 'PLAN.schema.json', 'LICENSE'}
    elif policy.name in {'video.storyboard.v1', 'video.scene.v1'}:
        root = VIDEO_ROOT
        mandatory = {'video-procedure/SKILL.md', 'CONTRACT.md', 'LICENSE'}
        from .profiles.video import verified_bundle
        verified_bundle()
    else:
        raise ServiceError('package_profile_unknown', 503)
    if bundle is None or not mandatory <= {r.name for r in bundle.resources}:
        raise ServiceError('package_resources_incomplete', 503)
    total = 0
    for item in bundle.resources:
        path = root.joinpath(*item.name.split('/'))
        for part in (root, *path.relative_to(root).parents):
            observed = (root / part if not part.is_absolute() else part).lstat()
            if stat.S_ISLNK(observed.st_mode) or observed.st_uid != 0 or observed.st_mode & 0o022:
                raise ServiceError('unsafe_package_resource', 503)
        observed = path.lstat()
        if (not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1
                or observed.st_uid != 0 or observed.st_mode & 0o022 or observed.st_size > 16 * 1024 * 1024):
            raise ServiceError('unsafe_package_resource', 503)
        raw = path.read_bytes()
        total += len(raw)
        if total > 128 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != item.sha256:
            raise ServiceError('package_digest_mismatch', 503)
    raw = canonical_bytes(dict(bundle_revision=bundle.revision,
        local_files=[dict(path=r.name, sha256=r.sha256) for r in bundle.resources]))
    manifest = Path(control_root) / ('package-' + hashlib.sha256(raw).hexdigest() + '.json')
    if not manifest.exists():
        fd = os.open(manifest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o400)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    elif manifest.read_bytes() != raw:
        raise ServiceError('package_manifest_conflict', 503)
    documents = _runtime_documents(policy.name, bundle.resources)
    skills = tuple(root / r.name for r in documents)
    skill_hashes = tuple(r.sha256 for r in documents)
    return root, manifest, hashlib.sha256(raw).hexdigest(), skills, skill_hashes
