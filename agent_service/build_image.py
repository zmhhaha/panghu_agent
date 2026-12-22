"""Build bounded Agent images and retain only a verified pushed registry digest."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile
import uuid

try:
    from .pi_cage import PI_CAGE_REVISION
except ImportError:  # build.sh executes this file directly.
    from pi_cage import PI_CAGE_REVISION


SERVICE = Path(__file__).resolve().parent
PYTHON_BASE = "python@sha256:cf50a4f6ac4f026458b08d5222023d700ac806410dff5e9ca8728fa44f2b850f"
TARGETS = {"control": "Dockerfile.control", "pi": "Dockerfile.agent-pi", "hermes": "Dockerfile.agent-hermes"}
SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z")
PART = re.compile(r"[a-z0-9]+(?:[._-]+[a-z0-9]+)*\Z")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
PROFILE_RESOURCE = "resources/workspace-text-v1/"
# Keep the standard-library-only builder independent of service imports. These
# reviewed pins are also checked by the profile and image-owned catalog reader.
VIDEO_RESOURCE = "resources/video-workbench-v1/"
VIDEO_MANIFEST_SHA256 = "d5a5fcb5081d65acce5783f72effe3fafe1954613e62d6dc5471cbfe2cd8a681"
VIDEO_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'video-procedure/SKILL.md'})
MOTION_RESOURCE = "resources/video-motion-v2/"
MOTION_MANIFEST_SHA256 = "b64687707555b3f52c66d801ef57890d40efe6113fa7753b5d86da9ca0e25653"
MOTION_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'PLAN.schema.json', 'motion-procedure/SKILL.md'})
LEGACY_MOTION_RESOURCE = "resources/video-motion-v1/"
LEGACY_MOTION_MANIFEST_SHA256 = "4eba854c6f858a6ec18eb01687a87865dca53efc1346eb4456e6a47bd9dac104"
EXPLANATION_RESOURCE = "resources/video-explanation-v1/"
EXPLANATION_MANIFEST_SHA256 = 'bb1da41c91bc3393b7cafea3ab165ec9f92e658a8efc256378cebe8294f660c0'
EXPLANATION_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'RESULT.schema.json', 'explanation-procedure/SKILL.md'})
PROCESS_RESOURCE = 'resources/video-process-v1/'
PROCESS_MANIFEST_SHA256 = '3f70951641a0ebd8a3b08771734f0ece568a8fa392caf296181ecf303ea1f409'
PROCESS_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'PLAN.schema.json', 'process-procedure/SKILL.md'})
ANIMATION_RESOURCE = 'resources/animation-experiment-v1/'
ANIMATION_MANIFEST_SHA256 = '2c090966b7df774b399b5c8d48acc002a35fd4b0a5612c21936780f109202b86'
ANIMATION_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'animation-procedure/SKILL.md'})
REVIEW_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'review-procedure/SKILL.md'})
CREATION_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'creation-procedure/SKILL.md'})
METHOD_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'method-procedure/SKILL.md'})
PRODUCTION_FILES = frozenset({'CONTRACT.md', 'LICENSE', 'production-procedure/SKILL.md'})
# Clean builds must carry every reviewed execution identity, including the
# older observe/review resources still referenced by immutable accepted Hosts.
# These pins deliberately remain independent of importing the service runtime.
ANIMATION_RUNTIME_BUNDLES = (
    ('video-art-studio-v1', '8640d4d6c7c2934b6c8b69722f9c937042210f488765c88142e2005b2f3d082e',
     frozenset({'CONTRACT.md'})),
    ('video-joint-plan-editorial-review-v1', 'd5c7cc2158db2e820e6176422e71debb7a9da2ef9df811b212b157f63689258f',
     frozenset({'CONTRACT.md'})),
    ('video-joint-plan-v9', '972de154e108363fb5839480c9db415f8f7e5369681c099545969043d466b005',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('video-joint-plan-v8', '7c0aefb5c6cca48d0f8e4f895ccca8b430fca4c22272f6510c000d7e177034e4',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('video-joint-plan-v7', '29f40af3c23c4cdd9d4a52e46a34c7507724defd11eda68c9482a423ccd71200',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('video-joint-plan-v6', '64add4abd7efa91e1dd9a75f7c4ff8649135a6fbc7d4977f00c077bf6e463cec',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('video-joint-plan-v5', 'ae4eb104bddbe07fd81f1064990c102723fc81c8b749806beb069c4675674add',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('video-joint-plan-v4', '1b81516b71a24d835c546e113f37ad5c5abf0c864631ce12bca93b2a1fa6aca8',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('video-joint-plan-v3', 'bf9bc18e155dc7ca31c605f224f5257c62b33df4a6342cd7365df8532c01481f',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('animation-film-module-v7', '991a0359a02e3e9f6f03e18f6fc242c6ffaf1ffdf2f410224b5523a6fefbd01d',
     frozenset({'CONTRACT.md', 'LICENSE', 'author-procedure/SKILL.md', 'foundation/SKILL.md'})),
    ('animation-film-module-v6', 'd28776606c469f523ddc9db06d5f82985c3f7d8494519eaa942de886162b28d6',
     frozenset({'CONTRACT.md', 'LICENSE', 'author-procedure/SKILL.md', 'foundation/SKILL.md'})),
    ('animation-film-module-v5', '56580badaf61384c0cefa8e974064c791c1197b28f2c53eea6d70b6e3bcf3a9d',
     frozenset({'CONTRACT.md', 'LICENSE', 'author-procedure/SKILL.md', 'foundation/SKILL.md'})),
    ('video-resource-plan-v2', '9be6fe88239f1723dc8dc9e9313b7af4d9846d97c5b759daf050671f4406c01e',
     frozenset({'CONTRACT.md', 'LICENSE', 'resource-plan-procedure/SKILL.md'})),
    ('reference-learning-v1', '4bfbd0f9bb20c8a055417287c67e6be14fc05089fba28d8618dad16d40eb119e',
     frozenset({'CONTRACT.md', 'LICENSE', 'learning-procedure/SKILL.md'})),
    ('picture-learning-v1', 'f99ab90f2863220a59a6d760bb5a422717830d46774d76df45ef2ccd1a8ecde6',
     frozenset({'CONTRACT.md', 'LICENSE', 'learning-procedure/SKILL.md'})),
    ('picture-review-v2', '9bb58187f3f194f7c1cf56b593b76a672ea2cf0cab76546c04af68d9b33599e4',
     frozenset({'CONTRACT.md', 'LICENSE', 'review-procedure/SKILL.md'})),
    ('animation-collaboration-v1', 'd8c3070184a0d18e0d2224c6245879cf6c934512d341a9423712617af0af42a5',
     frozenset({'CONTRACT.md', 'LICENSE', 'collaboration-procedure/SKILL.md'})),
    ('animation-wikiskill-v4', '46d5522c97127e9de73e7c8006462eb6cf7a8d31b8e0474c67934cfa29e3e661',
     frozenset({'CONTRACT.md', 'LICENSE', 'compile-procedure/SKILL.md'})),
    ('animation-wikiskill-incremental', 'f4635f6f73fa2ddbffb2ee5ca4be5bfcfbf06dc202b42221212cf2b0beb145d0',
     frozenset({'CONTRACT.md', 'LICENSE', 'compile-procedure/SKILL.md'})),
    ('animation-wikiskill-incremental-errata-v1', '68b28e07ad75ba525d3296311bbe40e07c0102f2504cede32f22ff269a6f12a4',
     frozenset({'CONTRACT.md', 'LICENSE', 'compile-procedure/SKILL.md'})),
    ('animation-wikiskill-v3', '528e7d1f8daccff8425de2f4c763683d45137b989bebbaad998fe4a95f97c10c',
     frozenset({'CONTRACT.md', 'LICENSE', 'compile-procedure/SKILL.md'})),
    ('animation-wikiskill-v2', '8c9d0891c0d7dceb965ea63fc8b5c95dc82353bda7eee93b977473161d6eaa78',
     frozenset({'CONTRACT.md', 'LICENSE', 'compile-procedure/SKILL.md'})),
    ('animation-wikiskill-v1', 'cbc8665c75cfaff22299f8444cd6863fb63c0eb13d2ce2b994cee58825572292',
     frozenset({'CONTRACT.md', 'LICENSE', 'compile-procedure/SKILL.md'})),
    ('video-joint-plan-v2', '8096dda4dddd5167b724029f96b95acb32064443eaff400cf7cbaba86187b4da',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('video-resource-plan-v1', '32cb9b6bc30083a784f6b07235dc29fd0dba3647a8ce94fddc3d8f7d936783c9',
     frozenset({'CONTRACT.md', 'LICENSE', 'resource-plan-procedure/SKILL.md'})),
    ('animation-manim-recipe-v1', '051093b78ffa0d338627461094816831ca3075ec23f3b201ebd6f44f4f16ec98',
     frozenset({'CONTRACT.md', 'LICENSE', 'author-procedure/SKILL.md', 'foundation/SKILL.md'})),
    ('animation-film-module-v1', 'fc40e7b8cab8bbbefc5ede30f9001aa64f197f296e84e9113fb45880106a628f',
     frozenset({'CONTRACT.md', 'LICENSE', 'author-procedure/SKILL.md', 'foundation/SKILL.md'})),
    ('animation-film-module-v2', '53d43557bbd8e672ee2c45e536cff046f2f522b0b6086adc38d19ed5af01c414',
     frozenset({'CONTRACT.md', 'LICENSE', 'author-procedure/SKILL.md', 'foundation/SKILL.md'})),
    ('animation-film-module-v3', '0edbd7a41993dd8cd76df31af7c80572ee71452eccea2081c5f85bd0ca2f24e3',
     frozenset({'CONTRACT.md', 'LICENSE', 'author-procedure/SKILL.md', 'foundation/SKILL.md'})),
    ('animation-film-module-v4', '9fc299416f12a0a32f5e5eecfe375be3b013c8bcd420fe92146a00fbb937a380',
     frozenset({'CONTRACT.md', 'LICENSE', 'author-procedure/SKILL.md', 'foundation/SKILL.md'})),
    ('video-joint-plan-v1', 'bc38815a2f394181383fa4cea3811380dc899f0cf3ad1e61a7e15f84552cc9ca',
     frozenset({'CONTRACT.md', 'LICENSE', 'joint-plan-procedure/SKILL.md'})),
    ('animation-review-v1', '165e4bc85eeae28a1fd30028f555b5d5a832f4dfdcfed09904bfd49859126f29', REVIEW_FILES),
    ('animation-review-v2', 'ce0ea7908798bcca99c7effc5cf6cbc3f3c9166e12cfadf2bae50a5d862fe77c', REVIEW_FILES),
    ('animation-review-v3', '841e048b5493d290160e6ab8694460fb0f0b2032dc9f7ed12e2798f2d5f95676', REVIEW_FILES),
    ('animation-review-v4', 'bcef4965e4b8a564ee6905ad598d71fd4510abbf25cdca06d63c6544476db8f8', REVIEW_FILES),
    ('animation-create-v2', '5033ca38c868c54b860caf678bdcb39ae30088a89b659990ac609b45113fc923', CREATION_FILES),
    ('animation-method-v1', '5736a38aa05058011ad9ee7e886360e15b0a0cf28be3211b242241c2299c7b91', METHOD_FILES),
    ('animation-production-v1', '275a909d0d8b7e5e406b87f63455fd450c47a40a8234ce57ee4e0e5f6effbb14', PRODUCTION_FILES),
    ('animation-method-v2', '0f99e0b20a647726270889a16c15eca5631837c09fc999ef3e0741e736376fea', METHOD_FILES),
    ('animation-method-v3', 'e8be4336b8ba12a2e3af1fd8c6c350e349fafc25014e3d4e3cf5311eeb38dcc8', METHOD_FILES),
    ('animation-method-v4', '24c7c973b8a1d9d63e31047f633da038313cc0b500bbdaa2014fea7cd4b9f02c', METHOD_FILES),
    ('animation-method-v5', '3e17c8b9766568021b9fbca2ace6cc31f588c966266e169bf229cdbafb69cce0', METHOD_FILES),
    ('animation-production-v2', '46074b77f1a5aed5ca798652c987ad9e583b383a0a15ff841b5a8c94268931c3', PRODUCTION_FILES),
    ('animation-production-v3', 'f309927ae86038d40956101174dd52af8912633cb2a5aa4f66083d4d55af9276', PRODUCTION_FILES),
    ('animation-production-v4', '79d2a35d95452b68329c823373b8d6eea1880582d1dda2aca71d6e116013ed8d',
     PRODUCTION_FILES | {'foundation/SKILL.md'}),
)


class BuildError(RuntimeError):
    """Fixed diagnostic categories only; never echo arbitrary build inputs."""


def unique_pairs(entries):
    result = {}
    for key, value in entries:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def repository(value, *, registry_required=False):
    if (not isinstance(value, str) or not 1 <= len(value) <= 255 or ".." in value
            or "@" in value or "//" in value):
        raise BuildError("invalid_image_repository")
    parts = value.split("/")
    if len(parts) > 1:
        host = parts[0]
        if ":" in host:
            address, separator, port = host.rpartition(":")
            if (not separator or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", address)
                    or not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535):
                raise BuildError("invalid_image_repository")
        elif not PART.fullmatch(host):
            raise BuildError("invalid_image_repository")
        body = parts[1:]
    else:
        host, body = "", parts
    if any(not PART.fullmatch(part) for part in body):
        raise BuildError("invalid_image_repository")
    if registry_required and not ("." in host or ":" in host or host == "localhost"):
        raise BuildError("explicit_registry_required")
    return value


def tagged_image(value):
    if not isinstance(value, str) or ":" not in value.rsplit("/", 1)[-1]:
        raise BuildError("tagged_image_required")
    name, tag = value.rsplit(":", 1)
    repository(name, registry_required=True)
    if not TAG.fullmatch(tag):
        raise BuildError("invalid_image_tag")
    return name


def immutable_image(value):
    if not isinstance(value, str) or value.count("@") != 1:
        raise BuildError("immutable_base_required")
    name, checksum = value.split("@")
    repository(name.removesuffix(':latest'))
    if not SHA256.fullmatch(checksum):
        raise BuildError("immutable_base_required")
    return value


def checked_directory(path):
    path = Path(path).absolute()
    for parent in (*reversed(path.parents), path):
        if parent.is_symlink() or (hasattr(parent, "is_junction") and parent.is_junction()):
            raise BuildError("linked_build_path")
    if not path.is_dir():
        raise BuildError("missing_build_directory")
    return path


def read_regular(path, limit=2 * 1024 * 1024):
    checked_directory(path.parent)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise BuildError("invalid_build_source")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened):
            raise BuildError("build_source_changed")
        content = stream.read(limit + 1)
    after = path.stat()
    if len(content) != info.st_size or len(content) > limit or after.st_mtime_ns != info.st_mtime_ns:
        raise BuildError("build_source_changed")
    return content


def animation_runtime_resources(service):
    """Measure only the fixed animation role bundle file inventories."""
    files = {}
    for revision, expected_sha, expected_files in ANIMATION_RUNTIME_BUNDLES:
        prefix = 'resources/' + revision + '/'
        try:
            manifest = read_regular(service / (prefix + 'manifest.json'), 65536)
            resource = json.loads(manifest, object_pairs_hook=unique_pairs)
            if (hashlib.sha256(manifest).hexdigest() != expected_sha
                    or type(resource) is not dict or resource.get('bundle_revision') != revision
                    or resource.get('automatic_updates') is not False
                    or resource.get('upstream_content_vendored') is not False
                    or resource.get('license') != 'MIT'):
                raise ValueError()
            rows = resource['local_files']
            if (type(rows) is not list or len(rows) != len(expected_files)
                    or any(type(row) is not dict or set(row) != {'path', 'sha256'} for row in rows)
                    or {row['path'] for row in rows} != expected_files):
                raise ValueError()
            for row in rows:
                raw = read_regular(service / (prefix + row['path']), 128 * 1024)
                if hashlib.sha256(raw).hexdigest() != row['sha256']:
                    raise ValueError()
                files['agent_service/' + prefix + row['path']] = raw
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise BuildError('invalid_animation_runtime_resource_manifest') from None
        files['agent_service/' + prefix + 'manifest.json'] = manifest
    return files


def reset_receipt(service, target):
    service = checked_directory(service)
    rendered = service / "rendered"
    if not rendered.exists():
        rendered.mkdir(mode=0o700)
    checked_directory(rendered)
    receipt = rendered / (target + "-image.txt")
    if receipt.exists() or receipt.is_symlink():
        read_regular(receipt, 1024)
        receipt.unlink()
    return receipt


def evaluation_runtime_resources(service):
    """Include the reviewed initial content through the existing resource allowlist."""
    prefix = 'resources/evaluation-skills-v1/'
    recipe = 'resources/evaluation-skill-recipes-v1.json'
    recipe_raw = read_regular(service / recipe, 128 * 1024)
    catalog_raw = read_regular(service / (prefix + 'catalog.json'), 128 * 1024)
    if (hashlib.sha256(recipe_raw).hexdigest() != 'fa76c92c52d84db409413facb45058418147bf8f7a1c865436ddaf8a6edad3ab'
            or hashlib.sha256(catalog_raw).hexdigest() != '2a0ce8a6959dd1ce8d96e3956c29e351e875f4a1bc57a0751ec58132d2be4b85'):
        raise BuildError('invalid_evaluation_resource_manifest')
    catalog = json.loads(catalog_raw)
    files = {'agent_service/' + recipe: recipe_raw,
             'agent_service/' + prefix + 'catalog.json': catalog_raw}
    names = {'picture-learning-review', 'video-learning-review', 'effect-review',
             'capability-review', 'production-review'}
    if {row['id'] for row in catalog['skills']} != names or len(catalog['skills']) != 5:
        raise BuildError('invalid_evaluation_resource_manifest')
    for row in catalog['skills']:
        for name in ('SKILL.md', 'references/guidance.md', 'provenance.json'):
            relative = prefix + row['id'] + '/' + name
            raw = read_regular(service / relative, 128 * 1024)
            expected = (row['provenance_sha256'] if name == 'provenance.json' else
                        next(item['sha256'] for item in row['files'] if item['path'] == name))
            if hashlib.sha256(raw).hexdigest() != expected:
                raise BuildError('invalid_evaluation_resource_content')
            files['agent_service/' + relative] = raw
    return files


def context_archive(service, target, destination):
    service = checked_directory(service)
    files = {}
    for path in sorted(service.rglob("*")):
        relative = path.relative_to(service)
        if any(part.startswith(".") or part in {"__pycache__", "rendered", "docs", "tests", "secrets", "resources"}
               for part in relative.parts):
            continue
        if (path.suffix in {".py", ".mjs"} or relative.as_posix() in {"requirements.txt", TARGETS[target]}):
            files["agent_service/" + relative.as_posix()] = read_regular(path)
    for required in ("__init__.py", "__main__.py", "requirements.txt", TARGETS[target]):
        if "agent_service/" + required not in files:
            raise BuildError("required_build_source_missing")
    if target in {'control', 'pi', 'hermes'}:
        # Only this reviewed image-owned bundle crosses the non-code allowlist.
        # Its manifest cannot add files, change the directory or load settings.
        manifest = read_regular(service / (PROFILE_RESOURCE + "manifest.json"), 16 * 1024)
        contract = read_regular(service / (PROFILE_RESOURCE + "CONTRACT.md"), 64 * 1024)
        try:
            resource = json.loads(manifest, object_pairs_hook=unique_pairs)
            if (not isinstance(resource, dict) or set(resource) != {"bundle_revision", "local_files"}
                    or resource["bundle_revision"] != "workspace-text-v1"
                    or not isinstance(resource["local_files"], list) or len(resource["local_files"]) != 1):
                raise ValueError()
            entry = resource["local_files"][0]
            if (not isinstance(entry, dict) or set(entry) != {"path", "sha256"}
                    or entry["path"] != "CONTRACT.md"
                    or entry["sha256"] != hashlib.sha256(contract).hexdigest()):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise BuildError("invalid_profile_resource_manifest") from None
        files["agent_service/" + PROFILE_RESOURCE + "manifest.json"] = manifest
        files["agent_service/" + PROFILE_RESOURCE + "CONTRACT.md"] = contract
        manifest = read_regular(service / (VIDEO_RESOURCE + 'manifest.json'), 65536)
        try:
            resource = json.loads(manifest, object_pairs_hook=unique_pairs)
            if (hashlib.sha256(manifest).hexdigest() != VIDEO_MANIFEST_SHA256
                    or resource.get('bundle_revision') != 'video-workbench-v1'
                    or resource.get('automatic_updates') is not False
                    or resource.get('upstream_content_vendored') is not False
                    or resource.get('license') != 'MIT'):
                raise ValueError()
            rows = resource['local_files']
            if (type(rows) is not list or len(rows) != len(VIDEO_FILES)
                    or any(type(row) is not dict or set(row) != {'path', 'sha256'} for row in rows)
                    or {row['path'] for row in rows} != VIDEO_FILES):
                raise ValueError()
            for row in rows:
                raw = read_regular(service / (VIDEO_RESOURCE + row['path']), 128 * 1024)
                if hashlib.sha256(raw).hexdigest() != row['sha256']:
                    raise ValueError()
                files['agent_service/' + VIDEO_RESOURCE + row['path']] = raw
        except (ValueError, TypeError, KeyError, AttributeError):
            raise BuildError('invalid_video_resource_manifest') from None
        files['agent_service/' + VIDEO_RESOURCE + 'manifest.json'] = manifest
        # Old accepted bindings still measure v1. Keep its exact reviewed
        # bytes in clean images while admitting v2 independently.
        for motion_root, motion_revision, manifest_sha in (
                (LEGACY_MOTION_RESOURCE, 'video-motion-v1', LEGACY_MOTION_MANIFEST_SHA256),
                (MOTION_RESOURCE, 'video-motion-v2', MOTION_MANIFEST_SHA256)):
            manifest = read_regular(service / (motion_root + 'manifest.json'), 65536)
            try:
                resource = json.loads(manifest, object_pairs_hook=unique_pairs)
                if (hashlib.sha256(manifest).hexdigest() != manifest_sha
                        or resource.get('bundle_revision') != motion_revision
                        or resource.get('automatic_updates') is not False
                        or resource.get('upstream_content_vendored') is not False
                        or resource.get('license') != 'MIT'):
                    raise ValueError()
                rows = resource['local_files']
                if (type(rows) is not list or len(rows) != len(MOTION_FILES)
                        or any(type(row) is not dict or set(row) != {'path', 'sha256'} for row in rows)
                        or {row['path'] for row in rows} != MOTION_FILES):
                    raise ValueError()
                for row in rows:
                    raw = read_regular(service / (motion_root + row['path']), 128 * 1024)
                    if hashlib.sha256(raw).hexdigest() != row['sha256']:
                        raise ValueError()
                    files['agent_service/' + motion_root + row['path']] = raw
            except (ValueError, TypeError, KeyError, AttributeError):
                raise BuildError('invalid_motion_resource_manifest') from None
            files['agent_service/' + motion_root + 'manifest.json'] = manifest
        manifest = read_regular(service / (PROCESS_RESOURCE + 'manifest.json'), 65536)
        try:
            resource = json.loads(manifest, object_pairs_hook=unique_pairs)
            if (hashlib.sha256(manifest).hexdigest() != PROCESS_MANIFEST_SHA256
                    or resource.get('bundle_revision') != 'video-process-v1'
                    or resource.get('automatic_updates') is not False
                    or resource.get('upstream_content_vendored') is not False
                    or resource.get('license') != 'MIT'):
                raise ValueError()
            rows = resource['local_files']
            if (type(rows) is not list or len(rows) != len(PROCESS_FILES)
                    or any(type(row) is not dict or set(row) != {'path', 'sha256'} for row in rows)
                    or {row['path'] for row in rows} != PROCESS_FILES):
                raise ValueError()
            for row in rows:
                raw = read_regular(service / (PROCESS_RESOURCE + row['path']), 128 * 1024)
                if hashlib.sha256(raw).hexdigest() != row['sha256']:
                    raise ValueError()
                files['agent_service/' + PROCESS_RESOURCE + row['path']] = raw
        except (ValueError, TypeError, KeyError, AttributeError):
            raise BuildError('invalid_process_resource_manifest') from None
        files['agent_service/' + PROCESS_RESOURCE + 'manifest.json'] = manifest
        manifest = read_regular(service / (EXPLANATION_RESOURCE + 'manifest.json'), 65536)
        try:
            resource = json.loads(manifest, object_pairs_hook=unique_pairs)
            if (hashlib.sha256(manifest).hexdigest() != EXPLANATION_MANIFEST_SHA256
                    or resource.get('bundle_revision') != 'video-explanation-v1'
                    or resource.get('automatic_updates') is not False
                    or resource.get('upstream_content_vendored') is not False
                    or resource.get('license') != 'MIT'):
                raise ValueError()
            rows = resource['local_files']
            if (type(rows) is not list or len(rows) != len(EXPLANATION_FILES)
                    or any(type(row) is not dict or set(row) != {'path', 'sha256'} for row in rows)
                    or {row['path'] for row in rows} != EXPLANATION_FILES):
                raise ValueError()
            for row in rows:
                raw = read_regular(service / (EXPLANATION_RESOURCE + row['path']), 128 * 1024)
                if hashlib.sha256(raw).hexdigest() != row['sha256']:
                    raise ValueError()
                files['agent_service/' + EXPLANATION_RESOURCE + row['path']] = raw
        except (ValueError, TypeError, KeyError, AttributeError):
            raise BuildError('invalid_explanation_resource_manifest') from None
        files['agent_service/' + EXPLANATION_RESOURCE + 'manifest.json'] = manifest
        manifest = read_regular(service / (ANIMATION_RESOURCE + 'manifest.json'), 65536)
        try:
            resource = json.loads(manifest, object_pairs_hook=unique_pairs)
            if (hashlib.sha256(manifest).hexdigest() != ANIMATION_MANIFEST_SHA256
                    or resource.get('bundle_revision') != 'animation-experiment-v1'
                    or resource.get('automatic_updates') is not False
                    or resource.get('upstream_content_vendored') is not False
                    or resource.get('license') != 'MIT'):
                raise ValueError()
            rows = resource['local_files']
            if (type(rows) is not list or len(rows) != len(ANIMATION_FILES)
                    or any(type(row) is not dict or set(row) != {'path', 'sha256'} for row in rows)
                    or {row['path'] for row in rows} != ANIMATION_FILES):
                raise ValueError()
            for row in rows:
                raw = read_regular(service / (ANIMATION_RESOURCE + row['path']), 128 * 1024)
                if hashlib.sha256(raw).hexdigest() != row['sha256']:
                    raise ValueError()
                files['agent_service/' + ANIMATION_RESOURCE + row['path']] = raw
        except (ValueError, TypeError, KeyError, AttributeError):
            raise BuildError('invalid_animation_resource_manifest') from None
        files['agent_service/' + ANIMATION_RESOURCE + 'manifest.json'] = manifest
        files.update(animation_runtime_resources(service))
        files.update(evaluation_runtime_resources(service))
    root = service.parent
    if target == 'pi':
        # Keep the preview renderer offline. No workbench Python, database,
        # remote assets or caller-selected paths enter the worker image.
        for asset in ('hyperframes_film_realm_guard.mjs', 'film_composition.mjs', 'film_pose.mjs',
                      'vendor/three.module.min.js', 'vendor/three.LICENSE.txt',
                      'vendor/anime_timeline.mjs', 'vendor/anime.esm.min.js', 'vendor/animejs.LICENSE.txt'):
            files['agent_service/film_preview_assets/' + asset] = read_regular(
                root / 'video_workbench' / 'motion_renderer' / asset)
    # Explicit framework-neutral dependencies of the reviewed collectors. No
    # business API/database/publisher, sessions or private Agent HOME is copied.
    ordinary = ['pi_worker/__init__.py', 'scientific_agent/__init__.py', 'tools/__init__.py']
    ordinary += ['scientific_agent/' + name for name in ('pi_contracts.py', 'pi_citations.py',
        'pi_sections.py', 'pi_revision_contracts.py', 'pi_revision_validation.py',
        'academic_observations.py', 'workflow_contracts.py', 'writing_requirements.py', 'retrieval_guidance.py')]
    for name in ordinary:
        files[name] = read_regular(root / name)
    for prefix in ('pi_worker/research_tools', 'tools/academic'):
        base = checked_directory(root / prefix)
        for path in sorted(base.rglob('*.py')):
            relative = path.relative_to(root)
            if any(part.startswith('.') or part == '__pycache__' for part in relative.parts):
                continue
            files[relative.as_posix()] = read_regular(path)
    for name in ('manifest.json', 'LICENSE', 'task-template.md', 'research-procedure/SKILL.md'):
        files['scientific_skills/' + name] = read_regular(root / 'scientific_skills' / name)
    if len(files) > 512 or sum(map(len, files.values())) > 32 * 1024 * 1024:
        raise BuildError("build_context_too_large")
    with tarfile.open(destination, "w") as archive:
        for name, content in sorted(files.items()):
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode, entry.mtime = len(content), 0o644, 0
            archive.addfile(entry, io.BytesIO(content))


def docker_json(runner, arguments, *, limit=4 * 1024 * 1024):
    result = runner(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    try:
        if type(result.stdout) is not bytes or not 0 < len(result.stdout) <= limit:
            raise ValueError()
        return json.loads(result.stdout, object_pairs_hook=unique_pairs)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise BuildError('invalid_docker_inspection') from None


def native_platform(runner, platform):
    info = docker_json(runner, ['docker', 'info', '--format',
        '{"os":{{json .OSType}},"architecture":{{json .Architecture}}}'], limit=65536)
    aliases = {'amd64': 'amd64', 'x86_64': 'amd64', 'arm64': 'arm64', 'aarch64': 'arm64'}
    if (type(info) is not dict or info.get('os') != 'linux'
            or type(info.get('architecture')) is not str
            or 'linux/' + aliases.get(info['architecture'], '') != platform):
        raise BuildError('native_builder_platform_mismatch')


def local_image(runner, image, platform):
    info = docker_json(runner, ['docker', 'image', 'inspect', '--format',
        '{"id":{{json .Id}},"os":{{json .Os}},"architecture":{{json .Architecture}},'
        '"repo_digests":{{json .RepoDigests}}}', image], limit=128 * 1024)
    if (type(info) is not dict or type(info.get('id')) is not str
            or not SHA256.fullmatch(info['id']) or info.get('os') != 'linux'
            or info.get('architecture') != platform.split('/')[1]):
        raise BuildError('built_image_platform_mismatch')
    return info


def native_push(runner, image, name, platform):
    # The local content ID binds the inspected remote config to the image that
    # was just built. RepoDigests are checked after a successful push, never
    # treated as proof that a stale image had been published by this invocation.
    built = local_image(runner, image, platform)
    runner(['docker', 'push', image], check=True)
    remote = docker_json(runner, ['docker', 'manifest', 'inspect', '--insecure', '--verbose', image])
    published = local_image(runner, image, platform)
    if type(remote) is not dict:
        raise BuildError('single_platform_manifest_required')
    descriptor = remote.get('Descriptor')
    manifest = remote.get('SchemaV2Manifest', remote.get('OCIManifest'))
    if type(descriptor) is not dict or type(manifest) is not dict:
        raise BuildError('pushed_manifest_mismatch')
    checksum = descriptor.get('digest')
    config = manifest.get('config')
    declared_platform = descriptor.get('platform')
    if (type(checksum) is not str or not SHA256.fullmatch(checksum)
            or manifest.get('schemaVersion') != 2 or type(config) is not dict
            or config.get('digest') != built['id'] or published['id'] != built['id']
            or type(published.get('repo_digests')) is not list
            or name + '@' + checksum not in published['repo_digests']
            or (declared_platform is not None and (type(declared_platform) is not dict
                or declared_platform.get('os') != 'linux'
                or declared_platform.get('architecture') != platform.split('/')[1]))):
        raise BuildError('pushed_manifest_mismatch')
    return checksum


def build(target="control", *, push=True, service=SERVICE, environ=None, runner=None):
    if target not in TARGETS or type(push) is not bool:
        raise BuildError("invalid_build_target")
    receipt = reset_receipt(service, target)
    environ = os.environ if environ is None else environ
    runner = subprocess.run if runner is None else runner
    registry = environ.get("REGISTRY", "arm-cluster-master:5000")
    tag = environ.get("IMAGE_TAG", "latest")
    image = environ.get("IMAGE", registry + "/agent-service-" + target + ":" + tag)
    name = tagged_image(image)
    if tag != 'latest' or image.rsplit(':', 1)[1] != 'latest':
        raise BuildError('latest_image_tag_required')
    source_revision = environ.get('SOURCE_REVISION')
    if source_revision is not None and (not isinstance(source_revision, str)
            or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', source_revision)):
        raise BuildError('invalid_source_revision')
    platform = environ.get("PLATFORM", "linux/arm64")
    if platform not in {"linux/arm64", "linux/amd64"}:
        raise BuildError("invalid_build_platform")
    base = immutable_image(environ.get("PYTHON_BASE_IMAGE", PYTHON_BASE))
    arguments = ["--platform", platform, "--file", "agent_service/" + TARGETS[target], "--tag", image,
                 "--build-arg", "PYTHON_BASE_IMAGE=" + base]
    if target == "pi":
        donor = immutable_image(environ.get("PI_CAGE_IMAGE"))
        arguments += ["--build-arg", "PI_CAGE_IMAGE=" + donor,
                      "--build-arg", "PI_CAGE_REVISION=" + PI_CAGE_REVISION]
    if target in {'pi', 'hermes'}:
        ppt_donor = immutable_image(environ.get('PPT_DONOR_IMAGE'))
        arguments += ['--build-arg', 'PPT_DONOR_IMAGE=' + ppt_donor]
    with tempfile.TemporaryDirectory(prefix="agent-service-build-") as temporary:
        archive, metadata = Path(temporary) / "context.tar", Path(temporary) / "metadata.json"
        context_archive(service, target, archive)
        context_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
        labels = {
            'org.opencontainers.image.created': datetime.now(timezone.utc).isoformat(),
            'org.opencontainers.image.source': 'https://github.com/zmhhaha/panghu_agent',
            'io.panghu.source.context-sha256': context_sha256,
            'agent-service.panghuer.top/source-sha256': context_sha256,
        }
        if source_revision is not None:
            labels['org.opencontainers.image.revision'] = source_revision
        for key, value in labels.items():
            arguments += ['--label', key + '=' + value]
        probe = runner(['docker', 'buildx', 'version'], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, check=False)
        use_buildx = probe.returncode == 0
        if use_buildx:
            arguments = ['docker', 'buildx', 'build', *arguments,
                '--push' if push else '--load', '--metadata-file', str(metadata), '-']
        else:
            native_platform(runner, platform)
            arguments = ['docker', 'build', *arguments, '-']
        with archive.open("rb") as stream:
            options = dict(stdin=stream, check=True)
            if not use_buildx:
                # An inherited DOCKER_BUILDKIT=1 must not make docker build
                # demand the optional plugin that the probe just found absent.
                options['env'] = {**os.environ, 'DOCKER_BUILDKIT': '0'}
            runner(arguments, **options)
        if not push:
            return None
        if use_buildx:
            try:
                report = json.loads(read_regular(metadata, 128 * 1024), object_pairs_hook=unique_pairs)
                checksum = report["containerimage.digest"]
                if (not isinstance(checksum, str) or not SHA256.fullmatch(checksum)
                        or report.get("image.name", image) != image):
                    raise ValueError()
            except (ValueError, TypeError, KeyError):
                raise BuildError("invalid_build_metadata") from None
            # Fetch the exact pushed tag's raw manifest. Its digest must match
            # this build's metadata rather than an unrelated/raced registry tag.
            result = runner(["docker", "buildx", "imagetools", "inspect", "--raw", image],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
            raw = result.stdout
            if (type(raw) is not bytes or len(raw) > 4 * 1024 * 1024
                    or "sha256:" + hashlib.sha256(raw).hexdigest() != checksum):
                raise BuildError("pushed_manifest_mismatch")
        else:
            checksum = native_push(runner, image, name, platform)
        digest = image + "@" + checksum
        checked_directory(receipt.parent)
        pending = receipt.with_name("." + target + "-image-" + uuid.uuid4().hex + ".tmp")
        try:
            with pending.open("x", encoding="utf-8", newline="\n") as output:
                output.write(digest + "\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(pending, receipt)
        finally:
            pending.unlink(missing_ok=True)
        return digest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Environment: REGISTRY, IMAGE_TAG (latest only), IMAGE (latest tag only), SOURCE_REVISION, PLATFORM (default linux/arm64), "
        "PYTHON_BASE_IMAGE (reviewed Python digest), PI_CAGE_IMAGE (pinned pi-cage digest required for pi), "
        "PPT_DONOR_IMAGE (reviewed PPT/Hermes runtime required for pi/hermes). "
        "A successful push writes rendered/<target>-image.txt; --no-push writes no deployable digest."))
    parser.add_argument("--target", choices=TARGETS, default="control")
    parser.add_argument("--no-push", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = build(args.target, push=not args.no_push)
        print("Published " + result if result else "Built locally; no deployable registry digest was retained.")
    except (BuildError, OSError, subprocess.SubprocessError):
        print("Agent image build failed; no deployable digest was retained.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
