"""The independently admitted execution target for a HyperFrames frame window."""

from dataclasses import dataclass
import json
import os
from pathlib import Path

from agent_service.contracts import ServiceError
from .hyperframes_film_execution import _ordinary
from .hyperframes_film_k8s import verify_execution_admission
from .hyperframes_film_snapshot import _release


@dataclass(frozen=True)
class FilmPreviewRelease:
    image: str
    runtime_fingerprint: dict
    trusted_host_sha256: dict
    admission: dict

    @property
    def release(self):
        return dict(image=self.image, runtime_fingerprint=self.runtime_fingerprint,
                    trusted_host_sha256=self.trusted_host_sha256)

    @classmethod
    def from_env(cls, full_release, env=None):
        env = os.environ if env is None else env
        name = env.get('VIDEO_HYPERFRAMES_PREVIEW_RELEASE_FILE')
        if not name:
            return None
        try:
            path = Path(name)
            if not path.is_absolute() or full_release is None:
                raise ValueError()
            data = json.loads(_ordinary(path, 65536))
            if set(data) != {'schema', 'image', 'runtime_fingerprint', 'trusted_host_sha256', 'execution_admission'} \
                    or data['schema'] != 'video.hyperframes-film-preview-release.v1':
                raise ValueError()
            image = data['image']
            runtime, hosts = _release(data['runtime_fingerprint'], image, data['trusted_host_sha256'])
            if (image == full_release['image'] or hosts != full_release['trusted_host_sha256']
                    or runtime != dict(full_release['runtime_fingerprint'], image_digest=runtime['image_digest'])):
                raise ValueError()
            admission = verify_execution_admission(data['execution_admission'], image=image,
                runtime_fingerprint=runtime, trusted_host_sha256=hosts)
            return cls(image, runtime, hosts, admission)
        except (ServiceError, ValueError, KeyError, TypeError, OSError):
            raise ValueError('Film preview release is unavailable or differs from the formal film runtime') from None

    def readiness(self, renderer):
        if renderer is not None:
            try:
                response = renderer._request('GET', '/v1/capabilities', 'film-preview-preflight')
                preview = response.json()['hyperframes_film']['local_preview']
                if preview == dict(**self.release, admission_sha256=self.admission['sha256']):
                    return {'available': True}
            except (ServiceError, ValueError, KeyError, TypeError, AttributeError):
                pass
        return {'available': False}
