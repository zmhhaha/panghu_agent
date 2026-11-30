"""Separate trusted recorded-export target; ordinary author settings stay intact."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path

from agent_service.contracts import ServiceError
from .config import AgentSettings
from .film_production_config import FilmProductionSettings,execution_readiness
from .hyperframes_film_execution import _ordinary
from . import film_source_runtime_admission_recorded as recorded


@dataclass(frozen=True,repr=False)
class FilmRecordedExportSettings:
    enabled: bool
    policy: dict
    configuration: dict
    image: str
    runtime_fingerprint: dict
    runtime_capabilities: dict
    trusted_host_sha256: dict
    host_files: dict
    assets: dict
    admission: dict
    base_url: str
    token: str
    policy_file: str | None = None
    release_file: str | None = None
    evidence_sha256: dict | None = None

    @classmethod
    def from_env(cls,env=None):
        env=os.environ if env is None else env
        gate=env.get('VIDEO_FILM_RECORDED_EXPORT_ENABLED','0')
        if gate not in {'0','1'}:raise ValueError('Invalid VIDEO_FILM_RECORDED_EXPORT_ENABLED')
        release=env.get('VIDEO_FILM_RECORDED_EXPORT_RELEASE_FILE','')
        policy_file=env.get('VIDEO_FILM_RECORDED_EXPORT_ADMISSION_FILE','')
        url=env.get('VIDEO_FILM_RECORDED_EXPORT_URL','')
        token_file=env.get('VIDEO_FILM_RECORDED_EXPORT_TOKEN_FILE','')
        if not any((release,policy_file,url,token_file)) and gate=='0':return None
        try:
            if not all((release,policy_file,url,token_file)):raise ValueError()
            path=Path(policy_file)
            if not path.is_absolute():raise ValueError()
            policy=recorded.validate_policy(json.loads(_ordinary(path,recorded.MAX_BYTES)))
            # Reuse the ordinary admitted release/host/asset verifier with an
            # isolated mapping. Never mutate os.environ or load the unrelated
            # old twelve-module authority/Manim consumer into this target.
            isolated=dict(env)
            isolated.update(VIDEO_FILM_PRODUCTION_ENABLED='1',VIDEO_FILM_PRODUCTION_RELEASE_FILE=release)
            isolated.pop('VIDEO_FILM_SOURCE_RUNTIME_ADMISSION_FILE',None)
            isolated.pop('VIDEO_FILM_MANIM_ADMISSION_FILE',None)
            target=FilmProductionSettings.from_env(isolated)
            expected=dict(image=target.image,runtime_identity=target.runtime_capabilities['runtime_identity'],
                runtime_fingerprint=target.runtime_fingerprint,trusted_host_sha256=target.trusted_host_sha256,
                runtime_capabilities=target.runtime_capabilities,execution_admission_sha256=target.admission['sha256'])
            recorded.require(recorded.exact(policy['target'],expected),'film_recorded_export_target_configuration_mismatch')
            connection=AgentSettings.from_env(dict(VIDEO_AGENT_URL=url,VIDEO_AGENT_TOKEN_FILE=token_file,
                VIDEO_AGENT_PROFILE_REVISION='1'))
            if connection is None:raise ValueError()
            evidence={}
            for name,row in policy['evidence'].items():
                evidence_path=path.parent/row['reference']
                data=_ordinary(evidence_path,recorded.MAX_BYTES)
                if hashlib.sha256(data).hexdigest()!=row['sha256']:raise ValueError()
                # Evidence stays inert JSON. Its integrity is checked here;
                # actual execution and determinism are established by the
                # independent operator before this authority is admitted.
                if type(json.loads(data)) is not dict:raise ValueError()
                evidence[name]=row['sha256']
            return cls(gate=='1',policy,recorded.execution_configuration(policy),target.image,
                target.runtime_fingerprint,target.runtime_capabilities,target.trusted_host_sha256,
                target.host_files,target.assets,target.admission,connection.base_url,connection.token,
                str(path),release,evidence)
        except (ValueError,KeyError,TypeError,OSError,ServiceError):
            raise ValueError('Recorded-film export authority or independent executor is unavailable') from None

    def validate_author_configuration(self,configuration):
        recorded.require(recorded.exact(configuration,self.policy['source']['configuration']),
            'film_recorded_export_author_configuration_changed')
        recorded.validate_target_configuration(self.policy,self.configuration,
            execution_admission_sha256=self.admission['sha256'])
        return True

    def revalidate(self):
        """Reopen mounted authority and its inert evidence without new work."""
        if self.policy_file is None or self.release_file is None:
            recorded.require(False,'film_recorded_export_mounted_authority_required')
        policy=recorded.validate_policy(json.loads(_ordinary(Path(self.policy_file),recorded.MAX_BYTES)))
        recorded.require(recorded.exact(policy,self.policy),'film_recorded_export_policy_changed')
        release=json.loads(_ordinary(Path(self.release_file),65536))
        recorded.require(release.get('image')==self.image and release.get('runtime_fingerprint')==self.runtime_fingerprint
            and release.get('trusted_host_sha256')==self.trusted_host_sha256
            and release.get('runtime_capabilities')==self.runtime_capabilities
            and release.get('execution_admission')==self.admission,'film_recorded_export_release_changed')
        for row in self.policy['evidence'].values():
            recorded.require(hashlib.sha256(_ordinary(Path(self.policy_file).parent/row['reference'],recorded.MAX_BYTES)).hexdigest()==row['sha256'],
                'film_recorded_export_evidence_changed')
        recorded.validate_target_configuration(self.policy,self.configuration,
            execution_admission_sha256=self.admission['sha256'])
        return True

    def renderer(self):
        from .film_render_adapter import RemoteFilmRenderer
        return RemoteFilmRenderer(self.base_url,self.token)

    def readiness(self,renderer):
        self.revalidate()
        return execution_readiness(renderer,self)
