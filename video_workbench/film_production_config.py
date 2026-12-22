"""Explicit, operator-owned release and credentials for whole-film production.

Configuration verifies a previously admitted executor; it does not admit an
Agent profile, approve animation quality, or publish a Skill.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_film_module_mixed import (
    FILM_PREVIEW_PROFILE_REVISION, FILM_CHARACTER_PROFILE_REVISION, FILM_CHARACTER_TIMEOUT_SECONDS,
    FILM_SHOT_PROFILE_REVISION, FILM_SHOT_TIMEOUT_SECONDS,
)
from .config import AgentSettings
from .hyperframes_film_browser import HOST_NAMES
from .hyperframes_film_execution import _ordinary
from .hyperframes_film_snapshot import _release
from .hyperframes_film_k8s import verify_execution_admission
from .animation_runtime_capabilities import validate_runtime_capabilities
from .hyperframes_film_limits import MAX_SECONDS, STREAM_MODE, validate_ordinary_capture_policy
from .film_production_hosts import read_image_host_files


FILM_MODULE_TIMEOUTS = {
    '1': 600, FILM_PREVIEW_PROFILE_REVISION: 1200,
    FILM_SHOT_PROFILE_REVISION: FILM_SHOT_TIMEOUT_SECONDS,
}
# A frozen character commission selects a dedicated route, never a workbench default.
FILM_AUTHOR_TIMEOUTS = {**FILM_MODULE_TIMEOUTS, FILM_CHARACTER_PROFILE_REVISION: FILM_CHARACTER_TIMEOUT_SECONDS}


def author_revision(op):
    return op.get('author_profile_revision', op['configuration'].get('profile_revision'))


@dataclass(frozen=True, repr=False)
class FilmModuleAgentSettings:
    base_url: str
    token: str
    revision: str = FILM_SHOT_PROFILE_REVISION

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        try:
            settings = AgentSettings.from_env({
                'VIDEO_AGENT_URL': env.get('VIDEO_FILM_MODULE_AGENT_URL', ''),
                'VIDEO_AGENT_TOKEN': env.get('VIDEO_FILM_MODULE_AGENT_TOKEN', ''),
                'VIDEO_AGENT_TOKEN_FILE': env.get('VIDEO_FILM_MODULE_AGENT_TOKEN_FILE', ''),
                'VIDEO_AGENT_PROFILE_REVISION': env.get('VIDEO_FILM_MODULE_PROFILE_REVISION', cls.revision),
            })
        except ValueError:
            raise ValueError('Invalid dedicated VIDEO_FILM_MODULE_AGENT configuration') from None
        if settings is not None and settings.revision not in FILM_MODULE_TIMEOUTS:
            raise ValueError('Unsupported film module profile revision')
        return cls(settings.base_url, settings.token, settings.revision) if settings else None


@dataclass(frozen=True)
class FilmProductionSettings:
    enabled: bool
    image: str
    runtime_fingerprint: dict
    runtime_capabilities: dict
    trusted_host_sha256: dict
    host_files: dict
    assets: dict
    admission: dict
    source_runtime_admission: dict | None = None
    source_runtime_admission_file: str | None = None
    capture_policy: dict | None = None

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        gate = env.get('VIDEO_FILM_PRODUCTION_ENABLED', '0')
        if gate not in {'0', '1'}:
            raise ValueError('Invalid VIDEO_FILM_PRODUCTION_ENABLED')
        name = env.get('VIDEO_FILM_PRODUCTION_RELEASE_FILE', '')
        if not name:
            if gate == '1':
                raise ValueError('Whole-film production requires an explicit admitted release')
            return None
        try:
            path = Path(name)
            if not path.is_absolute():
                raise ValueError()
            value = json.loads(_ordinary(path, 65536))
            required = {'schema', 'image', 'runtime_fingerprint', 'runtime_capabilities',
                        'trusted_host_sha256', 'execution_admission'}
            if (type(value) is not dict or not required <= set(value) <= required | {'capture_policy'}
                    or value['schema'] != 'video.film-production-release.v1'):
                raise ValueError()
            capture_policy = (validate_ordinary_capture_policy(value['capture_policy'])
                              if 'capture_policy' in value else None)
            runtime, hosts = _release(value['runtime_fingerprint'], value['image'], value['trusted_host_sha256'])
            capabilities = validate_runtime_capabilities(value['runtime_capabilities'])
            identity = capabilities['runtime_identity']
            if (identity['image_digest'] != runtime['image_digest']
                    or identity['engine_runtime_sha256'] != runtime['engine_runtime_sha256']
                    or identity['host_sha256'] != digest(hosts)):
                raise ValueError()
            # These are application-image-owned hosts. Request files and Agent
            # output can never nominate the executable implementation.
            host_files = read_image_host_files(hosts, capabilities)
            admission = verify_execution_admission(value['execution_admission'], image=value['image'],
                runtime_fingerprint=runtime, trusted_host_sha256=hosts)
            assets = {}
            if capabilities['assets']:
                directory = Path(env.get('VIDEO_FILM_PRODUCTION_ASSET_DIRECTORY', ''))
                if not directory.is_absolute() or not directory.is_dir():
                    raise ValueError()
                for asset, expected in capabilities['assets'].items():
                    raw = _ordinary(directory / asset, 32 * 1024 * 1024)
                    if hashlib.sha256(raw).hexdigest() != expected:
                        raise ValueError()
                    assets['assets/' + asset] = raw
            expected_assets = {'gsap.min.js': runtime['gsap_sha256'],
                'NotoSansCJK-Regular.ttc': runtime['font_sha256'],
                'three.module.min.js': runtime['three_sha256'],
                'three.LICENSE.txt': runtime['three_license_sha256']}
            # Version 2 only admits the complete, pinned optional library.
            # Image digest and the frozen project asset inventory bind these
            # bytes without changing the legacy motion-runtime.v3 schema.
            if capabilities['schema'] in {'video.animation-runtime-capabilities.v2',
                    'video.animation-runtime-capabilities.v3', 'video.animation-runtime-capabilities.v4',
                    'video.animation-runtime-capabilities.v5'}:
                from .animejs_library import ASSETS as ANIME_ASSETS
                expected_assets.update(ANIME_ASSETS)
            if capabilities.get('drawing_libraries'):
                from .ink_landscape_library import read_assets as read_drawing_assets
                revision = capabilities['drawing_libraries']['ink-landscape']['source_revision']
                drawing_assets = read_drawing_assets(source_revision=revision)
                expected_assets.update({name: hashlib.sha256(raw).hexdigest() for name, raw in drawing_assets.items()})
                if any(assets.get('assets/' + name) != raw for name, raw in drawing_assets.items()):
                    raise ValueError()
            if capabilities.get('spatial_libraries'):
                from .spatial_three_library import read_assets as read_spatial_assets, validate_libraries
                validate_libraries(capabilities['spatial_libraries'], capabilities['assets'])
                spatial_assets = read_spatial_assets()
                expected_assets.update({name: hashlib.sha256(raw).hexdigest() for name, raw in spatial_assets.items()})
                if any(assets.get('assets/' + name) != raw for name, raw in spatial_assets.items()):
                    raise ValueError()
            if capabilities.get('composition_libraries'):
                from .film_composition_library import read_assets as composition_assets, validate_libraries as validate_composition
                validate_composition(capabilities['composition_libraries'], capabilities['assets'])
                expected_assets.update({name: hashlib.sha256(raw).hexdigest() for name, raw in composition_assets().items()})
                if any(assets.get('assets/' + name) != raw for name, raw in composition_assets().items()):
                    raise ValueError()
            if any(checksum != expected_assets[key] for key, checksum in capabilities['assets'].items()):
                raise ValueError()
            source_policy = None
            source_policy_file = env.get('VIDEO_FILM_SOURCE_RUNTIME_ADMISSION_FILE', '')
            if source_policy_file:
                from .film_source_runtime_admission import load_policy_file, validate_execution_target
                target_settings = cls(gate == '1', value['image'], runtime, capabilities, hosts, host_files, assets, admission)
                target_manim = FilmManimSettings.from_env(target_settings, env)
                source_policy = validate_execution_target(load_policy_file(source_policy_file),
                    image=value['image'], runtime_fingerprint=runtime, trusted_host_sha256=hosts,
                    runtime_capabilities=capabilities, execution_admission_sha256=admission['sha256'],
                    resource_authoring=target_manim.context if target_manim is not None else None)
            return cls(gate == '1', value['image'], runtime, capabilities, hosts, host_files, assets, admission,
                source_runtime_admission=source_policy,
                source_runtime_admission_file=source_policy_file or None, capture_policy=capture_policy)
        except (ValueError, KeyError, TypeError, OSError, ServiceError):
            raise ValueError('Whole-film production release is unavailable or does not match installed hosts and assets') from None


def execution_readiness(renderer, settings):
    """Check an authenticated executor's exact release before incurring work."""
    try:
        response = renderer._request('GET', '/v1/capabilities', 'film-production-preflight')
        value = response.json()['hyperframes_film']
        available = (value.get('configured') is True
            and value.get('schema') == 'video.hyperframes-film-execution-snapshot.v1'
            and value.get('image') == settings.image
            and value.get('runtime_fingerprint') == settings.runtime_fingerprint
            and value.get('trusted_host_sha256') == settings.trusted_host_sha256
            and value.get('admission_sha256') == settings.admission['sha256']
            and value.get('fps') == 24 and value.get('audio_sample_rate') == 48000
            and value.get('audio_channels') == 2 and value.get('max_seconds') == MAX_SECONDS
            and STREAM_MODE in value.get('capture_modes', []))
        return {'available': bool(available)}
    except (ServiceError, ValueError, KeyError, TypeError, AttributeError):
        return {'available': False}


@dataclass(frozen=True, repr=False)
class FilmManimSettings:
    base_url: str
    token: str
    context: dict

    @classmethod
    def from_env(cls, film_settings, env=None):
        env = os.environ if env is None else env
        path = env.get('VIDEO_FILM_MANIM_ADMISSION_FILE', '')
        if not path:
            return None
        try:
            from .manim_film_admission import read_admission, consumer_context, validate_consumer_context
            if film_settings is None:
                raise ValueError()
            connection = AgentSettings.from_env({
                'VIDEO_AGENT_URL': env.get('VIDEO_FILM_MANIM_URL', env.get('VIDEO_METHOD_LAB_URL', '')),
                'VIDEO_AGENT_TOKEN': env.get('VIDEO_FILM_MANIM_TOKEN', env.get('VIDEO_METHOD_LAB_TOKEN', '')),
                'VIDEO_AGENT_TOKEN_FILE': env.get('VIDEO_FILM_MANIM_TOKEN_FILE', env.get('VIDEO_METHOD_LAB_TOKEN_FILE', '')),
            })
            if connection is None:
                raise ValueError()
            context = validate_consumer_context(consumer_context(read_admission(path)),
                runtime=film_settings.runtime_fingerprint, hosts=film_settings.trusted_host_sha256,
                image=film_settings.image)
            return cls(connection.base_url, connection.token, context)
        except (ValueError, ServiceError, OSError, TypeError, KeyError):
            raise ValueError('Formal Manim producer and consumer admission configuration is unavailable') from None
