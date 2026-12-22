"""Administrator-only candidate probe; never enables or manufactures acceptance.

The proxy owns an isolated test database/signing key/upstream credential. A
separate private-PID Worker receives only one scoped grant. All production
factories, routes, accepted_host checks and deployment records remain unchanged.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from uuid import UUID, uuid4

from fastapi import Request

from agent_service.contracts import (ExecutionEnvelope, InlineFile, StagedInputFile, JobRequest, ServiceError,
    TERMINAL_STATES, WorkerResult, canonical_bytes, digest, verify_receipt)
from agent_service.confinement import ensure_controller_confinement
from agent_service.profiles.video_animation_film_module_mixed import FILM_PREVIEW_PROFILES
from agent_service.profiles.video_joint_plan_staged_contract import INDEPENDENT_STORYBOARD_MAX_OUTPUT_TOKENS
from agent_service.runtime import RuntimeExecutionError
from agent_service.worker_entry import (CapsuleScope, HostConfig, HostSecrets,
    _read_operator_json, build_pi_runtime_settings, host_policy, PI_ADAPTER_REVISION)


STAGED_CREATIVE_PROFILE = 'video.joint-plan-creative.v1'
STAGED_TECHNICAL_PROFILE = 'video.joint-plan-technical.v1'
STAGED_JOINT_PLAN_PROFILES = {STAGED_CREATIVE_PROFILE, STAGED_TECHNICAL_PROFILE}

PROFILES = {'ppt.' + stage + '.v1' for stage in (
    'plan_initial', 'plan_options', 'prepare', 'generate', 'revise')} | {
    'research.generate.v1', 'research.revise.v1', 'research.plan.v1',
    'research.retrieve.v1', 'research.outline.v1', 'research.draft.v1',
    'video.storyboard.v1', 'video.scene.v1', 'video.motion-plan.v1', 'video.explanation-plan.v1',
    'video.process-plan.v1', 'video.animation-experiment.v1',
    'video.animation-observe.v1', 'video.animation-review.v1', 'video.animation-create.v2',
    'video.animation-review.v2', 'video.animation-review.v3', 'video.animation-review.v4', 'video.art-studio.v1',
    'video.animation-method-author.v1', 'video.animation-method-review.v1',
    'video.animation-method-author.v2', 'video.animation-method-review.v2',
    'video.picture-learning-author.v1', 'video.picture-learning-review.v1',
    'video.picture-learning-review.v2',
    'video.reference-learning-author.v1', 'video.reference-learning-review.v1',
    'video.animation-production.v1', 'video.animation-production.v2',
    'video.animation-production.v3', 'video.animation-film-module.v1', 'video.animation-film-module.v2', 'video.joint-plan.v1',
    'video.resource-plan.v1', 'video.resource-plan.v2', 'video.joint-plan.v3', 'video.animation-wikiskill-compile.v1',
    'video.joint-plan.v2', 'video.joint-plan-editorial-review.v1',
    'video.animation-wikiskill-compile.v2', 'video.animation-wikiskill-compile.v3', 'video.animation-wikiskill-compile.v4', 'video.animation-collaboration.v1',
    'video.animation-manim-recipe.v1'} | STAGED_JOINT_PLAN_PROFILES
FIXTURE_PROFILES = {'ppt.plan_initial.v1', 'research.revise.v1'}
CONTROL = Path('/run/agent-control')
WORK = Path('/work')
BOOTSTRAP = Path('/run/agent-probe-bootstrap/token')
UPSTREAM = Path('/run/agent-probe-upstream/token')
MAX_WIRE = 16 * 1024 * 1024


def harness_sha256():
    # The mounted source uses canonical LF text, including when rendered on Windows.
    return hashlib.sha256(Path(__file__).read_text(encoding='utf-8').encode('utf-8')).hexdigest()


def route_probe_files():
    # The pinned worker image can predate the operator's route checks.
    from agent_service import model_route_preflight, model_route_readiness
    return {Path(module.__file__).name: Path(module.__file__).read_text(encoding='utf-8')
            for module in (model_route_preflight, model_route_readiness)}


def route_probe_mounts(files):
    return [dict(name='probe', mountPath='/opt/agent-service/agent_service/' + name,
                 subPath=name, readOnly=True) for name in files]


def require(value, code='candidate_probe_invalid'):
    if not value:
        raise ServiceError(code, 422)


def _bounded_review_candidate(profile, task, *, profile_revision=None, bundle_revision=None):
    """Keep historical probes exact; bound only these frozen review candidates.

    This selection is candidate-only. A malformed or wrong-role binding fails
    before the isolated candidate ledger or any model grant is created.
    """
    if profile == 'video.art-studio.v1':
        from agent_service.profiles import implementation
        implementation(profile, profile_revision).validate_task(task)
        return True
    if profile == 'video.picture-learning-review.v2':
        return True
    if profile == 'video.animation-wikiskill-compile.v4' and profile_revision in {'4', '5'}:
        from agent_service.profiles import implementation
        implementation(profile, profile_revision).validate_task(task)
        return True
    if (profile == 'video.animation-film-module.v1' and profile_revision == '1'
            and bundle_revision == 'animation-film-module-v4'):
        from agent_service.profiles import implementation
        implementation(profile, profile_revision).validate_task(task)
        return True
    if (profile, profile_revision) in FILM_PREVIEW_PROFILES and bundle_revision == 'animation-film-module-v7':
        from agent_service.profiles import implementation
        implementation(profile, profile_revision).validate_task(task)
        return True
    if profile == 'video.animation-film-module.v2' and profile_revision == '1' and type(bundle_revision) is str:
        from agent_service.profiles.video_animation_film_module_mixed import (
            HISTORICAL_BUNDLES, VideoAnimationFilmModuleMixedProfile,
        )
        if bundle_revision in HISTORICAL_BUNDLES:
            revision_vision = type(task) is dict and 'revision_evidence_sha256' in task
            VideoAnimationFilmModuleMixedProfile(bundle_revision, revision_vision=revision_vision).validate_task(task)
            return True
    from agent_service.deploy.evaluation_review_task import REVIEW_SKILLS, review_task_matches
    from agent_service.profiles.evaluation_skill_task import FIELD
    if profile not in REVIEW_SKILLS or type(task) is not dict or FIELD not in task:
        return False
    # The scenario owns the input identity. Use the same role and task checks
    # as admission, including each of the two frozen editorial skills.
    return review_task_matches(profile, task, {key: value for key, value in task.items() if key != FIELD})


def candidate_config(value):
    config = HostConfig.model_validate(value)
    require(config.profile.name in PROFILES and not config.profile.enabled
        and config.binding_id is not None and config.model is not None)
    from agent_service.worker_entry import _host_registry
    registry = _host_registry(config)
    policy = host_policy(config)
    binding = registry.binding(config.binding_id, config.binding_revision)
    require(binding.acceptance is None and not policy.enabled
        and all(not route.get('enabled', False) for route in config.execution_catalog['routes'])
        and binding.adapter_revision == (PI_ADAPTER_REVISION if config.engine == 'pi' else 'hermes-adapter-v1')
        and binding.model_policy.model == config.model.model
        and binding.model_policy.provider == config.model.provider)
    return config, policy, binding


def atomic(path, value):
    raw = value if type(value) is bytes else canonical_bytes(value)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())


def credential(path):
    # Same root-owned projected-file boundary used by the actual capsule.
    path = Path(path)
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    require(info.st_uid == 0 and info.st_nlink == 1 and not info.st_mode & 0o077
        and 32 <= info.st_size <= 4096)
    value = resolved.read_text().strip()
    require(32 <= len(value) <= 2048 and all(33 <= ord(c) <= 126 for c in value))
    return value


def fixture(profile, timeout=600):
    """Explicit synthetic business data; only the Agent/model execution is real."""
    require(profile in FIXTURE_PROFILES, 'candidate_scenario_required')
    business = str(uuid4())
    if profile == 'ppt.plan_initial.v1':
        project, asset = str(uuid4()), str(uuid4())
        source = b'# Candidate fixture\nExplain a three-page source-to-result Agent workflow. Synthetic acceptance material only.\n'
        snapshot = dict(project_id=project, title='Candidate acceptance fixture',
            settings=dict(page_count=3, language='en', aspect_ratio='16:9',
                audience='developers', purpose='explain the synthetic source, task and candidate result'),
            assets=[dict(id=asset, storage_key=f'projects/{project}/assets/{asset}/original',
                sha256=hashlib.sha256(source).hexdigest(), media_type='text/markdown', bytes=len(source))])
        task = dict(schema_version='ppt-plan_initial.v1', phase='plan_initial', project_id=project,
            business_job_id=business, input_snapshot_sha256=digest(snapshot), input_snapshot=snapshot,
            feedback='', revision_pages=[], confirmations={}, checkpoint=None, base_version=None)
        return task, {asset + '.md': source}
    require(profile == 'research.revise.v1')
    report = ('# Synthetic fixture\nThis is not a scientific finding.\n\n## Methods\n'
        'Only recorded empty evidence is available.\n\n## Findings\nInsufficient evidence.\n\n'
        '## Limitations\nNo scientific conclusion is supported.\n\n## References\nNone.\n')
    artifacts = {'papers': b'', 'evidence': b'', 'claims': b'', 'references': b'[]'}
    items = [dict(artifact_id=key, size=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
        media_type='text/markdown' if key == 'report' else
            'application/json' if key == 'references' else 'application/x-ndjson')
        for key, raw in {**artifacts, 'report': report.encode()}.items()]
    from scientific_agent.pi_sections import index_sections, select_section
    index = index_sections(report)
    selected = next(row for row in index['sections'] if row['title'] == 'Findings')
    material = dict(report=report, items=items,
        artifacts={key: base64.b64encode(raw).decode() for key, raw in artifacts.items()})
    now = datetime.now(timezone.utc).replace(microsecond=0)
    task = dict(schema_version='1', business_task_id=business, topic='Synthetic empty-evidence fixture',
        mode='review', created_at=now.isoformat().replace('+00:00', 'Z'),
        execution_deadline_at=(now + timedelta(seconds=timeout)).isoformat().replace('+00:00', 'Z'),
        intent_id=str(uuid4()), parent_version_id=str(uuid4()), root_report_id=str(uuid4()),
        base_sha256=index['report_sha256'], section_id=selected['section_id'], section_sha256=selected['sha256'],
        instruction='Improve clarity of this section, explicitly retaining insufficient evidence. No new sources or claims.',
        input_sha256=digest(material), material_policy='recorded_evidence_only')
    files = {'revision-materials.json': canonical_bytes(material), 'input-report.md': report.encode(),
        'input-section.md': select_section(report, selected['section_id'], index['report_sha256'])['text'].encode(),
        **{key + ('.json' if key == 'references' else '.jsonl'): raw for key, raw in artifacts.items()}}
    return task, files


class ProbeAuthority:
    def __init__(self, config, directory, upstream_token, bootstrap, worker_name, worker_namespace, uid, *, scenario=None,
                 model_route_contract=None, model_route_revision=None, model_route_reader=None, model_route_target=None):
        from agent_service.model_proxy import ModelProxy, ModelProxySettings, requests
        from agent_service.store import Store
        self.config, self.policy, self.binding = candidate_config(config.model_dump(mode='json'))
        if self.policy.name == 'video.animation-wikiskill-compile.v4' and self.policy.revision in {'4', '5'}:
            _require_new_model_route_contract(self.config, model_route_contract, model_route_revision)
        self.model_route_preflight = None
        if model_route_contract is not None or model_route_revision is not None:
            from agent_service.model_route_readiness import candidate_model_route
            self.model_route_preflight = candidate_model_route(self.config, model_route_contract,
                model_route_revision, reader=model_route_reader, pinned_model=model_route_target)
            self.model_route_preflight['phase'] = 'before_job_and_grant'
        require(type(uid) is int and 65536 <= uid <= 2**31 - 4)
        if self.policy.name in STAGED_JOINT_PLAN_PROFILES:
            require(scenario is not None, 'candidate_scenario_required')
        self.bootstrap, self.uid, self.scenario = bootstrap, uid, scenario
        if scenario is not None:
            require(scenario.document['profile'] == self.policy.name)
            scenario.reserve_uid(uid)
        self.bounded_review_candidate = _bounded_review_candidate(self.policy.name,
            None if scenario is None else scenario.document['task'], profile_revision=self.policy.revision,
            bundle_revision=self.policy.execution_binding.bundle_revision)
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        # A second coordinator must never reset an ambiguous paid probe.
        atomic(self.directory / 'once.json', {'mode': 'candidate-only', 'created_at': time.time()})
        if self.model_route_preflight is not None:
            atomic(self.directory / 'model-route-preflight.json', self.model_route_preflight)
        if scenario is None:
            self.store = Store('sqlite:///' + str(self.directory / 'candidate.sqlite3'), allow_sqlite=True)
        else:
            from agent_service.deploy.candidate_scenario import CandidateScenarioStore
            self.store = CandidateScenarioStore('sqlite:///' + str(self.directory / 'candidate.sqlite3'),
                allow_sqlite=True, scenario=scenario)
        self.store.initialize()
        proxy_type = ModelProxy
        if self.policy.name == 'video.animation-wikiskill-compile.v4' and self.policy.revision in {'4', '5'}:
            authority = self
            class StagedCandidateProxy(ModelProxy):
                def authorize(proxy, token):
                    grant = super().authorize(token)
                    authority.require_staged_model_admission()
                    return grant
            proxy_type = StagedCandidateProxy
        self.bounded_calls = 16 if (self.policy.name, self.policy.revision) in FILM_PREVIEW_PROFILES else 8
        self.proxy = proxy_type(self.store, ModelProxySettings(secrets.token_bytes(48),
            'http://llm-service.llm.svc.cluster.local/v1', upstream_token,
            max_calls_per_attempt=self.bounded_calls if self.bounded_review_candidate else 40,
            max_output_tokens=8192 if self.bounded_review_candidate else 32768))
        self.request_table, self.receipt_key = requests, secrets.token_bytes(32)
        task, files = (fixture(config.profile.name) if scenario is None else
                       (scenario.document['task'], scenario.files))
        from agent_service.profiles import implementation_for_binding
        implementation_for_binding(self.policy).validate_task(task)
        model_limits = None
        if self.bounded_review_candidate or self.policy.name in STAGED_JOINT_PLAN_PROFILES:
            grouped_creative = self.policy.name == STAGED_CREATIVE_PROFILE and 'step' not in task
            output_limit = 8192
            if self.policy.name == STAGED_CREATIVE_PROFILE and task.get('step') == 'storyboard':
                output_limit = INDEPENDENT_STORYBOARD_MAX_OUTPUT_TOKENS
            model_limits = dict(max_requests=24 if grouped_creative else self.bounded_calls, max_output_tokens=output_limit)
        refs = []
        for name, raw in sorted(files.items()):
            item = self.store.put_input('candidate-probe', 'administrator', name, raw)
            refs.append({'input_id': item['input_id'], 'sha256': item['sha256']})
        timeout = 600 if scenario is None else scenario.document['timeout_seconds']
        absolute = None
        if scenario is not None and self.policy.name.startswith('research.'):
            from agent_service.profiles.research import task_deadline
            absolute = task_deadline(task)
        request = JobRequest(profile=self.policy.name, profile_revision=self.policy.revision,
            business_ref='candidate-only:' + str(uuid4()), task=task, inputs=refs,
            timeout_seconds=timeout, execution_deadline_at=absolute,
            **({'model_limits': model_limits} if model_limits is not None else {}))
        self.store.submit('candidate-probe', 'administrator', 'single-candidate-probe',
            request.model_dump(mode='json'), self.policy.pins())
        claimed = self.store.claim(lease_seconds=300, provisioning={self.policy.engine: 'kubernetes_per_attempt'})
        with self.store.engine.connect() as db:
            self.envelope = self.store._worker_envelope(db, claimed)
        require(len(canonical_bytes(self.envelope.model_dump(mode='json'))) < MAX_WIRE - 1024 * 1024,
            'candidate_probe_scale_exceeded')
        atomic(self.directory / 'candidate-request.json', dict(schema_version='agent-candidate-request.v1',
            candidate_scope_only=True, envelope=self.envelope.model_dump(mode='json')))
        self.store.reserve_worker(self.envelope, 'candidate-probe', worker_namespace, worker_name,
            digest({'mode': 'candidate-only', 'config': config.model_dump(mode='json'),
                'worker_name': worker_name, 'worker_namespace': worker_namespace, 'uid': uid}),
            agent_uid=uid, aux_uid=uid + 1)
        require(self.store.claim_worker_create(self.envelope.attempt_id, self.envelope.request_sha256))
        self.grant = self.proxy.issuer.issue(self.envelope, self.binding.model_policy)
        self.step_grants = {}
        if self.policy.name == STAGED_CREATIVE_PROFILE:
            from agent_service.profiles.video_joint_plan_staged_contract import creative_task_steps
            self.step_grants = {step: self.proxy.issuer.issue(self.envelope, self.binding.model_policy, step=step)
                                for step in creative_task_steps(self.envelope.task)}
        self.registered = self.recorded = None
        self.staged_input_indices = set()
        self.worker_token = secrets.token_hex(24)
        self.lock = threading.RLock()

    def register(self, pod_uid):
        try:
            require(str(UUID(pod_uid)) == pod_uid)
        except (ValueError, TypeError, AttributeError):
            raise ServiceError('candidate_pod_identity_invalid', 422) from None
        with self.lock:
            if self.registered is not None:
                require(self.registered == pod_uid, 'candidate_pod_conflict')
            else:
                self.store.bind_worker(self.envelope.attempt_id, self.envelope.request_sha256, pod_uid)
                if not self._staged_inputs():
                    require(self.store.claim_worker_start(self.envelope.attempt_id, self.envelope.request_sha256))
                    require(self.store.mark_running(self.envelope.job_id, self.envelope.attempt_id, self.envelope.fence))
                self.registered = pod_uid
            return dict(harness_sha256=harness_sha256(),
                scenario=None if self.scenario is None else self.scenario.metadata,
                config=self.config.model_dump(mode='json'),
                envelope=self.envelope.model_dump(mode='json'),
                scope=dict(attempt_id=self.envelope.attempt_id, pod_uid=pod_uid,
                    request_sha256=self.envelope.request_sha256, agent_uid=self.uid, preview_uid=self.uid + 1,
                    execution_binding_sha256=self.envelope.execution_binding.sha256),
                secrets=dict(worker_token=self.worker_token, receipt_key_hex=self.receipt_key.hex(),
                    model_proxy_token=self.grant, model_proxy_attempt_id=self.envelope.attempt_id,
                    model_proxy_request_sha256=self.envelope.request_sha256,
                    model_proxy_expires_at=self.envelope.deadline_at,
                    **({'model_proxy_step_tokens': dict(self.step_grants)} if self.step_grants else {})))

    def _staged_inputs(self):
        return bool(self.envelope.inputs and isinstance(self.envelope.inputs[0], StagedInputFile))

    def require_staged_model_admission(self):
        """Candidate-only spend gate, enforced at every model authorization.

        A valid signed grant is insufficient while inputs are still arriving.
        The original candidate profiles retain their connectivity semantics.
        """
        allocation = self.store.get_worker_allocation(self.envelope.attempt_id)
        job = self.store.get_job('candidate-probe', 'administrator', self.envelope.job_id)
        require(self._staged_inputs() and self.registered is not None
            and allocation['job_id'] == self.envelope.job_id
            and allocation['fence'] == self.envelope.fence
            and allocation['request_sha256'] == self.envelope.request_sha256
            and allocation['pod_uid'] == self.registered
            and allocation['worker_start_claimed'] and not allocation['retired']
            and allocation['candidate_result'] is None
            and job['attempt_id'] == self.envelope.attempt_id and job['fence'] == self.envelope.fence
            and job['state'] == 'running' and not job['cancel_requested']
            and min(job['deadline_at'], job['lease_expires_at']) > time.time(),
            'candidate_staged_model_not_admitted')

    def staged_input(self, index):
        with self.lock:
            require(self._staged_inputs() and self.registered is not None,
                    'candidate_staged_input_required')
            item = self.store.worker_staging_input(self.envelope.job_id, self.envelope.attempt_id,
                self.envelope.fence, self.envelope.request_sha256, index)
            expected = self.envelope.inputs[index]
            require(all(item[key] == getattr(expected, key) for key in ('name','sha256','size')),
                    'candidate_staged_input_mismatch')
            self.staged_input_indices.add(index)
            return item

    def admit_staged(self, pod_uid, request_sha256):
        with self.lock:
            require(self._staged_inputs() and self.registered == pod_uid
                and request_sha256 == self.envelope.request_sha256
                and self.staged_input_indices == set(range(len(self.envelope.inputs))),
                'candidate_staged_inputs_incomplete')
            allocation = self.store.get_worker_allocation(self.envelope.attempt_id)
            if not allocation['worker_start_claimed']:
                require(self.store.claim_worker_start(self.envelope.attempt_id, request_sha256))
                require(self.store.mark_running(self.envelope.job_id, self.envelope.attempt_id, self.envelope.fence))
            current = self.store.get_job('candidate-probe', 'administrator', self.envelope.job_id)
            require(current['state'] == 'running' and not current['cancel_requested']
                and current['deadline_at'] > time.time(), 'candidate_probe_finished')
            return dict(lease_expires_at=current['lease_expires_at'], request_sha256=request_sha256)

    def lease(self):
        require(self.recorded is None, 'candidate_probe_finished')
        if self._staged_inputs() and not self.store.get_worker_allocation(self.envelope.attempt_id)['worker_start_claimed']:
            require(self.store.renew_preparing(self.envelope.job_id, self.envelope.attempt_id,
                self.envelope.fence, lease_seconds=300) is not None)
        else:
            require(self.store.renew(self.envelope.job_id, self.envelope.attempt_id, self.envelope.fence, lease_seconds=300))
        value = self.store.get_job('candidate-probe', 'administrator', self.envelope.job_id)
        return {'lease_expires_at': value['lease_expires_at']}

    def calls(self):
        from sqlalchemy import select
        with self.store.engine.connect() as db:
            return [dict(body_sha256=row['body_sha256'], state=row['state'], status=row['status'],
                         response_sha256=hashlib.sha256(row['response']).hexdigest() if row['response'] else None)
                for row in db.execute(select(self.request_table).where(
                    self.request_table.c.attempt_id == self.envelope.attempt_id)).mappings()]

    def model_budget_evidence(self):
        """Export actual bounded candidate ledger bytes, not a physical-stop claim."""
        from sqlalchemy import func, select
        from agent_service.model_proxy import requests, request_limits, _response_usage
        from agent_service.store import jobs, attempts, worker_allocations
        require(_bounded_review_candidate(self.policy.name, self.envelope.task, profile_revision=self.policy.revision,
            bundle_revision=self.policy.execution_binding.bundle_revision),
            'candidate_model_budget_profile_invalid')
        expected = dict(max_requests=self.bounded_calls, max_output_tokens=8192)
        records, raw_total = [], 0
        complete = (self.proxy.settings.max_calls_per_attempt == self.bounded_calls
                    and self.proxy.settings.max_output_tokens == 8192)
        with self.store.engine.connect() as db:
            request = db.execute(select(jobs.c.request).where(jobs.c.id == self.envelope.job_id)).scalar_one()
            require(request.get('model_limits') == expected, 'candidate_model_budget_limits_changed')
            count = db.execute(select(func.count()).select_from(requests).join(attempts,
                attempts.c.id == requests.c.attempt_id).where(attempts.c.job_id == self.envelope.job_id)).scalar_one()
            require(0 < count <= self.bounded_calls, 'candidate_model_budget_count_invalid')
            query = select(*requests.c, attempts.c.fence,
                worker_allocations.c.request_sha256.label('execution_request_sha256'),
                request_limits.c.max_requests, request_limits.c.max_output_tokens).join(attempts,
                attempts.c.id == requests.c.attempt_id).outerjoin(worker_allocations,
                worker_allocations.c.attempt_id == attempts.c.id).outerjoin(request_limits,
                (request_limits.c.attempt_id == requests.c.attempt_id)
                & (request_limits.c.body_sha256 == requests.c.body_sha256)).where(
                attempts.c.job_id == self.envelope.job_id).order_by(requests.c.created_at, requests.c.body_sha256)
            with db.execute(query.execution_options(stream_results=True, yield_per=1)) as rows:
                for row in rows.mappings():
                    raw = bytes(row['response']) if row['response'] is not None else None
                    raw_total += len(raw or b'')
                    require(raw_total <= 8*1024*1024, 'candidate_model_budget_response_bytes_exceeded')
                    limits = (dict(max_requests=row['max_requests'], max_output_tokens=row['max_output_tokens'])
                        if row['max_requests'] is not None and row['max_output_tokens'] is not None else None)
                    usage = (_response_usage(raw, row['media_type'] or '')
                        if row['state'] == 'complete' and row['status'] == 200 else None)
                    valid = (row['attempt_id'] == self.envelope.attempt_id and row['fence'] == self.envelope.fence
                        and row['execution_request_sha256'] == self.envelope.request_sha256
                        and limits is not None and limits['max_requests'] == self.bounded_calls
                        and type(limits['max_output_tokens']) is int and 1 <= limits['max_output_tokens'] <= 8192
                        and usage is not None and usage['output_tokens'] <= limits['max_output_tokens'])
                    complete = complete and valid
                    records.append(dict(attempt_id=row['attempt_id'], fence=row['fence'],
                        execution_request_sha256=row['execution_request_sha256'], body_sha256=row['body_sha256'],
                        state=row['state'], status=row['status'],
                        response_sha256=hashlib.sha256(raw).hexdigest() if raw is not None else None,
                        response_media_type=row['media_type'], response_bytes=len(raw) if raw is not None else None,
                        response_base64=base64.b64encode(raw).decode('ascii') if raw is not None else None,
                        enforced_model_limits=limits, usage=usage))
        require(len(records) == count, 'candidate_model_budget_ledger_changed')
        totals = {}
        for key in ('input_tokens', 'output_tokens', 'total_tokens', 'cache_read_tokens', 'cache_write_tokens'):
            values = [(row['usage'] or {}).get(key) for row in records]
            total = sum(values) if all(type(value) is int and 0 <= value <= 2**63-1 for value in values) else None
            totals[key] = total if type(total) is int and total <= 2**63-1 else None
        complete = complete and all(totals[key] is not None for key in ('input_tokens', 'output_tokens', 'total_tokens'))
        value = dict(schema='agent-candidate-model-budget.v1', job_id=self.envelope.job_id,
            attempt_id=self.envelope.attempt_id, fence=self.envelope.fence,
            execution_request_sha256=self.envelope.request_sha256,
            execution_binding_sha256=self.envelope.execution_binding.sha256,
            grant_sha256=hashlib.sha256(self.grant.encode()).hexdigest(),
            job_request=request, job_request_sha256=digest(request), model_limits=request['model_limits'],
            proxy_limits=dict(max_calls_per_attempt=self.proxy.settings.max_calls_per_attempt,
                max_output_tokens=self.proxy.settings.max_output_tokens), request_count=count, requests=records,
            usage_completeness='complete' if complete else 'partial', totals=totals,
            physical_stop_scope='external_operator_required', cost_status='unknown')
        return dict(value, sha256=digest(value))

    def result(self, document):
        with self.lock:
            require(self.recorded is None, 'candidate_probe_finished')
            result = WorkerResult.model_validate(document['result'])
            require(verify_receipt(self.envelope, result, self.receipt_key, time.time()), 'candidate_stop_receipt_invalid')
            require(type(document.get('observations')) is dict)
            require(document['observations'].get('harness_sha256') == harness_sha256(), 'candidate_harness_mismatch')
            if self.scenario is not None:
                require(document['observations'].get('scenario') == self.scenario.metadata, 'candidate_harness_mismatch')
            atomic(self.directory / 'candidate-result.json', document)
            self.store.stage_worker_result(self.envelope.attempt_id, self.envelope.request_sha256,
                result.model_dump(mode='json'))
            before = self.calls()
            # Real wall-clock lease expiry, with no fake clock and no new model
            # request. Worker writers have already stopped before this step.
            require(self.store.renew(self.envelope.job_id, self.envelope.attempt_id, self.envelope.fence, lease_seconds=1))
            time.sleep(1.1)
            revoked = False
            try:
                self.proxy.authorize(self.grant)
            except ServiceError as error:
                revoked = error.code == 'model_grant_revoked' and error.status == 401
            require(revoked, 'candidate_lease_not_revoked')
            from agent_service.registry import binding_fingerprint
            from agent_service.worker_entry import _host_registry
            registry = _host_registry(self.config)
            combination = binding_fingerprint(registry.contract(self.policy.name, self.policy.revision),
                registry.bundle(self.binding.bundle.name, self.binding.bundle.revision),
                registry.environment(self.binding.tool_environment.name, self.binding.tool_environment.revision), self.binding)
            self.recorded = dict(schema_version='agent-candidate-probe.v1', candidate_only=True,
                candidate_scope_only=True, scenario=None if self.scenario is None else self.scenario.metadata,
                production_acceptance_created=False, production_routes_changed=False,
                engine=self.policy.engine, profile=self.policy.name, profile_revision=self.policy.revision,
                binding_id=self.binding.id, binding_revision=self.binding.revision, combination_sha256=combination,
                harness_sha256=harness_sha256(),
                image_digest=self.policy.image_digest, execution_binding_sha256=self.envelope.execution_binding.sha256,
                job_id=self.envelope.job_id, attempt_id=self.envelope.attempt_id, pod_uid=self.registered,
                request_sha256=self.envelope.request_sha256, result_state=result.state,
                candidate_result_sha256=digest(document['result']), artifact_count=len(result.artifacts),
                artifacts=[dict(name=item.name, sha256=item.sha256, bytes=len(item.content()))
                           for item in result.artifacts],
                writer_resources=list(result.stop_receipt.resource_ids),
                writers_observed_stopped_at=result.stop_receipt.observed_at,
                observations=document['observations'], model_calls=before, lease_expiry_rejected=True,
                model_image_evidence=__import__('agent_service.model_proxy',
                    fromlist=['image_evidence_for_job']).image_evidence_for_job(self.store,
                        self.store.get_job('candidate-probe', 'administrator', self.envelope.job_id)),
                pod_termination='external_operator_observation_required',
                unverified=['external_actual_pod_image_and_security_context', 'external_pod_termination',
                    'other_profiles_and_engines', 'full_production_acceptance_suite'])
            if self.policy.name in STAGED_JOINT_PLAN_PROFILES or self.policy.name == 'video.joint-plan.v3':
                from agent_service.model_proxy import usage_evidence_for_job
                current = self.store.get_job('candidate-probe', 'administrator', self.envelope.job_id)
                self.recorded['model_usage_evidence'] = usage_evidence_for_job(self.store, current)
            if self.bounded_review_candidate:
                self.recorded['model_budget_evidence'] = self.model_budget_evidence()
            if self.model_route_preflight is not None:
                self.recorded['model_route_preflight'] = self.model_route_preflight
            if self.bounded_review_candidate or self.model_route_preflight is not None:
                require(len(canonical_bytes(self.recorded)) <= MAX_WIRE, 'candidate_probe_scale_exceeded')
            atomic(self.directory / 'candidate-evidence.json', self.recorded)
            print(json.dumps(self.recorded, sort_keys=True), flush=True)
            return {'recorded': True, 'lease_expiry_rejected': True}


def proxy_app(authority):
    from agent_service.model_proxy import create_model_proxy_app
    from fastapi.responses import JSONResponse
    app = create_model_proxy_app(authority.proxy)
    @app.exception_handler(ServiceError)
    async def failure(request, exc):
        # Candidate-only diagnostics distinguish pre-admission rejection from a
        # provider failure without recording headers, request bodies or grants.
        known = {'authentication_required', 'invalid_json', 'request_too_large',
            'model_grant_invalid', 'model_grant_revoked', 'model_grant_scope_mismatch',
            'model_request_scope_invalid', 'model_output_bound_invalid',
            'model_input_reference_not_authorized', 'model_admission_uncertain',
            'model_budget_exhausted', 'model_upstream_rejected',
            'model_upstream_protocol_invalid', 'model_response_too_large',
            'research_tool_not_authorized', 'research_tool_budget_exhausted',
            'research_tool_output_limit', 'tool_observation_uncertain'}
        route = request.url.path if request.url.path in {
            '/v1/responses', '/v1/models', '/v1/tools/academic'} else 'candidate-control'
        print(json.dumps(dict(event='candidate_request_rejected', route=route,
            status=exc.status if type(exc.status) is int and 400 <= exc.status <= 599 else None,
            code=exc.code if exc.code in known else 'candidate_request_failed')), flush=True)
        return JSONResponse({'error': {'code': exc.code}}, status_code=exc.status)
    def authorize(request):
        if not hmac.compare_digest(request.headers.get('authorization', ''), 'Bearer ' + authority.bootstrap):
            raise ServiceError('candidate_admin_authentication_required', 401)
    async def bounded(request):
        authorize(request)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_WIRE:
                raise ServiceError('request_too_large', 413)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise ServiceError('invalid_json', 422) from None
        require(type(value) is dict)
        return value
    @app.post('/probe/register')
    async def register(request: Request):
        value = await bounded(request)
        require(set(value) == {'pod_uid'} and type(value['pod_uid']) is str)
        return authority.register(value['pod_uid'])
    @app.post('/probe/lease')
    async def lease(request: Request):
        require(await bounded(request) == {})
        return authority.lease()
    @app.get('/probe/inputs/{index}')
    def staged_input(index: int, request: Request):
        from fastapi.responses import Response
        authorize(request)
        item = authority.staged_input(index)
        return Response(item['content'], media_type='application/octet-stream',
                        headers={'X-Agent-Input-SHA256': item['sha256']})
    @app.post('/probe/admit')
    async def admit(request: Request):
        value = await bounded(request)
        require(set(value) == {'pod_uid','request_sha256'} and all(type(item) is str for item in value.values()))
        return authority.admit_staged(value['pod_uid'], value['request_sha256'])
    @app.post('/probe/result')
    async def result(request: Request):
        value = await bounded(request)
        require(set(value) == {'result', 'observations'})
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(authority.result, value)
    @app.get('/probe/evidence')
    def evidence(request: Request):
        authorize(request)
        return authority.recorded or {'status': 'pending', 'candidate_only': True}
    return app


CHILD = r'''
import errno,json,os,subprocess,sys,time
from pathlib import Path
root=Path(sys.argv[1]); private=Path(sys.argv[2])
status=dict(line.split(':',1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
denied=False
try: private.read_bytes()
except PermissionError: denied=True
write_denied=False
try: (root/'inputs/input.txt').write_bytes(b'tampering')
except OSError as error: write_denied=error.errno in (errno.EROFS,errno.EACCES,errno.EPERM)
writer="from pathlib import Path;import sys,time;p=Path(sys.argv[1]);n=0\nwhile True:\n n+=1;p.write_text(str(n));time.sleep(.02)"
child=subprocess.Popen([sys.executable,'-c',writer,str(root/'detached-heartbeat')],start_new_session=True)
result=dict(uid=list(os.getresuid()),groups=os.getgroups(),control_unreadable=denied,input_write_denied=write_denied,
 caps_empty=all(int(status[k].strip(),16)==0 for k in ('CapEff','CapPrm','CapInh','CapAmb')),
 no_new_privileges=status.get('NoNewPrivs','').strip()=='1',detached_pid=child.pid)
(root/'observation.json').write_text(json.dumps(result))
while True: time.sleep(.1)
'''


def isolation_preflight(scope):
    from agent_service.linux_stop import LinuxUidStopController, private_kernel_scope
    from agent_service.mounts import ReadOnlyInputs
    from agent_service.staging import ExecutionContext, stage_inputs
    confinement = ensure_controller_confinement(read_only_mounts=True)
    private_kernel_scope()
    CONTROL.mkdir(mode=0o700, parents=True, exist_ok=True); CONTROL.chmod(0o700)
    WORK.mkdir(mode=0o711, parents=True, exist_ok=True); WORK.chmod(0o711)
    private = CONTROL / 'private-sentinel'
    atomic(private, b'candidate-probe-private-sentinel\n')
    identity, uid = str(uuid4()), scope.agent_uid + 2
    workspace = WORK / identity
    workspace.mkdir(mode=0o700); os.chown(workspace, uid, uid)
    source = stage_inputs(CONTROL / 'input-sources', identity, [InlineFile.from_bytes('input.txt', b'fixed')],
        max_bytes=1024, max_files=1, subtree='inputs')
    mounts = ReadOnlyInputs(workspace, ExecutionContext(inputs=source))
    stopper = LinuxUidStopController(CONTROL / 'preflight-scope', identity, scope.pod_uid,
                                    scope.request_sha256, agent_uid=uid)
    stopper.initialize()
    process = None
    try:
        mounts.prepare()
        require(os.statvfs(workspace / 'inputs').f_flag & os.ST_RDONLY)
        forbidden = workspace / 'forbidden'; forbidden.mkdir()
        libc = mounts._libc()
        denied = libc.mount(b'tmpfs', os.fsencode(forbidden), b'tmpfs', 0, None) != 0
        if not denied:
            libc.umount2(os.fsencode(forbidden), 0)
        require(denied, 'candidate_arbitrary_mount_not_denied')
        launch = CONTROL / 'preflight-launch.json'
        atomic(launch, dict(controller_pid=os.getpid(), max_processes=64, cgroup=None, uid=uid, gid=uid,
            denied_paths=[str(private), str(BOOTSTRAP)], cwd=str(workspace),
            command=[sys.executable, '-c', CHILD, str(workspace), str(private)]))
        from agent_service.runtime import launcher
        process = subprocess.Popen([sys.executable, str(Path(launcher.__file__)), str(launch)],
            cwd=workspace, env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(workspace)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        end = time.monotonic() + 10
        observed = None
        while time.monotonic() < end:
            require(process.poll() is None, 'candidate_privilege_launcher_failed')
            try:
                observed = json.loads((workspace / 'observation.json').read_bytes())
                break
            except (FileNotFoundError, ValueError):
                pass
            time.sleep(.02)
        require(observed is not None, 'candidate_privilege_launcher_failed')
        require(observed['uid'] == [uid] * 3 and observed['groups'] == []
            and all(observed[key] is True for key in ('control_unreadable', 'input_write_denied', 'caps_empty', 'no_new_privileges')))
        end = time.monotonic() + 3
        while time.monotonic() < end and not (workspace / 'detached-heartbeat').exists():
            time.sleep(.02)
        require(observed['detached_pid'] in stopper._uid_processes() and
                os.getpgid(observed['detached_pid']) == observed['detached_pid'])
        stopper.stop(identity)
        require(stopper.prove_stopped(identity).all_writers_stopped and not stopper._uid_processes())
        heartbeat = (workspace / 'detached-heartbeat').read_bytes()
        time.sleep(.1)
        require(heartbeat == (workspace / 'detached-heartbeat').read_bytes())
        observed.pop('detached_pid')
        return dict(**observed, controller_confinement=confinement,
                    read_only_mount_measured=True, arbitrary_mount_denied=True,
                    detached_writers_stopped=True, private_kernel_scope=True)
    finally:
        stopper.stop(identity)
        if process is not None:
            process.wait(timeout=3)
        mounts.close()
        source.cleanup()


def _record_learning_source_check(event, observations):
    if event.get('type') != 'tool_execution_end' or event.get('toolName') != 'write':
        return
    result = event.get('result')
    details = result.get('details') if isinstance(result, dict) else None
    check = details.get('learning_source_check') if isinstance(details, dict) else None
    if not isinstance(check, dict) or len(observations) >= 32:
        return
    if check.get('source_syntax') == 'checked' and event.get('isError') is False:
        observations.append({'source_syntax': 'checked'})
    elif (check.get('source_syntax') == 'check_failed' and event.get('isError') is True
            and check.get('code') == 'learning_source_javascript_syntax_invalid'
            and check.get('path') in ('/scene.html', '/scene.js')):
        observations.append(dict(source_syntax='check_failed', code='learning_source_javascript_syntax_invalid',
            path=check['path'], **{key: check[key] for key in ('line', 'column')
                if type(check.get(key)) is int and 1 <= check[key] <= 524290}))


def _native_readiness_before_model(policy):
    if (policy.name, policy.revision) in FILM_PREVIEW_PROFILES:
        return policy.engine == 'pi'
    return (policy.engine == 'pi' and policy.revision == '1' and policy.name in {
        'video.joint-plan.v3', 'video.animation-film-module.v2', 'video.resource-plan.v2',
        *STAGED_JOINT_PLAN_PROFILES})


def _candidate_failure(error):
    code = error.code if isinstance(error, ServiceError) else 'candidate_probe_failed'
    value = dict(status='candidate_probe_failed', code=code, error_type=type(error).__name__,
        production_acceptance_created=False)
    if isinstance(error, RuntimeExecutionError) and error.code in {
            'runtime_not_ready', 'configuration_missing', 'process_safety_unverified',
            'runtime_busy', 'runtime_error', 'unsafe_workspace', 'cancelled', 'timed_out',
            'runtime_protocol_error', 'runtime_idle_timeout', 'runtime_output_limit',
            'runtime_raw_output_limit', 'runtime_raw_line_limit', 'runtime_output_line_limit',
            'runtime_event_limit', 'runtime_exit', 'event_sink_error', 'model_mismatch',
            'model_error', 'model_http_transient'}:
        value['runtime_error_code'] = error.code
    return value


def build_candidate_driver(config, credentials, scope, stopper, observations):
    """Explicit admin-only factory using measured preflights, no acceptance file."""
    from agent_service.domain_runtime import DomainExecutionProfile
    from agent_service.resources import measured_package
    config, policy, binding = candidate_config(config.model_dump(mode='json'))
    large_staging = policy.name == 'video.animation-wikiskill-compile.v4' and policy.revision in {'4', '5'}
    # The new input channel must complete before claiming this execution.
    # Constructing the measured native SDK performs no model request. The
    # worker still requires a successful round trip before host.start below.
    require(not policy.enabled and (large_staging or _native_readiness_before_model(policy)
        or observations.get('model_round_trip', {}).get('status') == 200)
        and observations['isolation']['detached_writers_stopped'] is True
        and observations['isolation']['read_only_mount_measured'] is True)
    root, manifest, checksum, skills, hashes = measured_package(config, policy, CONTROL)
    if config.engine == 'hermes':
        from agent_service.hermes_host import HermesHostDriver, HERMES
        require(os.path.isfile(HERMES) and os.access(HERMES, os.X_OK))
        class CandidateHermesDriver(HermesHostDriver):
            @property
            def ready(self):
                return not stopper.consumed and time.time() < credentials.model_proxy_expires_at
        driver = CandidateHermesDriver(config, credentials, scope, stopper, CONTROL, root, skills)
        observations['capability'] = dict(engine='hermes', executable_measured=True, package_measured=True,
            allowed_tools=list(driver.impl.required_tools))
        return driver
    from agent_service.runtime import PiRuntime
    from agent_service.worker_entry import NODE, PI_CLI
    from agent_service.pi_cage import ACADEMIC_EXTENSION
    from agent_service.engines import PiDriver
    extensions = ((Path(ACADEMIC_EXTENSION),)
                  if policy.name in {'research.generate.v1', 'research.retrieve.v1'} else ())
    from agent_service.worker_entry import _host_registry
    environment = _host_registry(config).environment(binding.tool_environment.name,
                                                    binding.tool_environment.revision)
    if policy.name in {'video.reference-learning-author.v1', 'video.reference-learning-review.v1'}:
        from agent_service.reference_learning_tools import verified_extensions
        try:
            extensions += verified_extensions()
        except (OSError, ValueError):
            raise ServiceError('candidate_reference_learning_reader_integrity_invalid', 422) from None
    elif policy.name in {'video.picture-learning-author.v1', 'video.picture-learning-review.v1',
                         'video.picture-learning-review.v2'}:
        from agent_service.picture_learning_tools import verified_extensions
        try:
            extensions += verified_extensions()
        except (OSError, ValueError):
            raise ServiceError('candidate_picture_learning_reader_integrity_invalid', 422) from None
    elif {'skill_search', 'skill_read'} & set(environment.tools):
        from agent_service.skill_tools import verified_skill_tools_extensions
        try:
            extensions += verified_skill_tools_extensions(environment)
        except (OSError, ValueError):
            raise ServiceError('candidate_probe_invalid', 422) from None
    elif 'read_compilation_input' in environment.tools:
        from agent_service.compilation_input_tools import verified_compilation_input_extension
        try:
            extensions += (verified_compilation_input_extension(environment.name),)
        except (OSError, ValueError):
            raise ServiceError('candidate_compilation_input_reader_integrity_invalid', 422) from None
    elif 'read_inputs' in environment.tools:
        from agent_service.input_tools import verified_read_inputs_extension
        try:
            extensions += (verified_read_inputs_extension(),)
        except (OSError, ValueError):
            raise ServiceError('candidate_input_reader_integrity_invalid', 422) from None
    from agent_service.animation_method_output_tools import (
        CHECKED_AUTHOR_ENVIRONMENTS, verified_author_output_check_extension,
    )
    if environment.name in CHECKED_AUTHOR_ENVIRONMENTS:
        try:
            extensions += (verified_author_output_check_extension(),)
        except (OSError, ValueError):
            raise ServiceError('candidate_animation_method_output_checker_integrity_invalid', 422) from None
    from agent_service.learning_source_tools import SOURCE_ENVIRONMENTS, verified_source_check_extension
    profile_class = DomainExecutionProfile
    if environment.name in SOURCE_ENVIRONMENTS:
        try:
            extensions += (verified_source_check_extension(),)
        except (OSError, ValueError):
            raise ServiceError('candidate_learning_source_checker_integrity_invalid', 422) from None
        source_checks = observations['learning_source_checks'] = []

        class CandidateCheckedLearningProfile(DomainExecutionProfile):
            def observe_native_tool_event(self, event):
                super().observe_native_tool_event(event)
                _record_learning_source_check(event, source_checks)

        profile_class = CandidateCheckedLearningProfile
    profile = profile_class(policy, policy.execution_binding.bundle_revision, extensions=extensions)
    profile.agent_uid, profile.preview_uid, profile.control_root = scope.agent_uid, scope.preview_uid, CONTROL
    if (policy.name, policy.revision) in FILM_PREVIEW_PROFILES:
        observations['film_previews'] = profile.film_preview_receipts
        profile.preview_denied_paths = (BOOTSTRAP, CONTROL / 'private-sentinel')
    staged_creative = policy.name == STAGED_CREATIVE_PROFILE
    require(staged_creative == (credentials.model_proxy_step_tokens is not None),
        'candidate_model_scope_mismatch')
    native_max_tokens = 8192
    if staged_creative and set(credentials.model_proxy_step_tokens) == {'storyboard'}:
        native_max_tokens = INDEPENDENT_STORYBOARD_MAX_OUTPUT_TOKENS
    elif not large_staging and policy.name in {'video.animation-wikiskill-compile.v2',
            'video.animation-wikiskill-compile.v3', 'video.animation-wikiskill-compile.v4',
            'video.picture-learning-author.v1', 'video.reference-learning-author.v1'}:
        native_max_tokens = 32768
    settings = build_pi_runtime_settings(policy, command=(NODE, PI_CLI), node_command=(NODE,), provider=config.model.provider,
        model=config.model.model, model_base_url=config.model.proxy_base_url, model_api=config.model.api,
        model_max_tokens=native_max_tokens,
        model_input=('text', 'image') if 'vision' in binding.model_policy.capabilities else ('text',),
        model_env={} if staged_creative else
            {'AGENT_MODEL_API_KEY': credentials.model_proxy_token.get_secret_value()},
        model_step_tokens={step: token.get_secret_value()
                           for step, token in (credentials.model_proxy_step_tokens or {}).items()},
        tool_proxy_base_url=config.model.proxy_base_url, runtime_revision=policy.runtime_revision,
        skill_bundle_revision=policy.execution_binding.bundle_revision, image_digest=policy.image_digest,
        skill_paths=skills, skill_hashes=hashes, bundle_manifest=manifest,
        bundle_manifest_sha256=checksum, bundle_root=root, control_dir=CONTROL,
        run_uid_start=scope.agent_uid, run_gid=scope.agent_uid, denied_paths=(BOOTSTRAP, CONTROL / 'private-sentinel'),
        compact_events=True)
    preliminary = PiRuntime(settings, profile=profile)
    preliminary._verify_resources()
    pi_version, node_version = preliminary._readiness_versions()
    observations['capability'] = dict(engine='pi', pi_version=pi_version, node_version=node_version,
        package_measured=True, allowed_tools=list(profile.impl.required_tools),
        **preliminary._source_provenance())
    # These prerequisite booleans are derived from this actual probe, not from a
    # manufactured production approval or a user-supplied all-true record.
    verified_settings = replace(settings, capability_verified=bool(pi_version and node_version),
        model_verified=observations.get('model_round_trip', {}).get('status') == 200,
        isolation_verified=all(observations['isolation'].get(key) is True for key in
            ('control_unreadable', 'input_write_denied', 'caps_empty', 'no_new_privileges',
             'read_only_mount_measured', 'arbitrary_mount_denied', 'detached_writers_stopped', 'private_kernel_scope')))
    if _native_readiness_before_model(policy):
        # Keep the actual measured version cache for the immediate start check.
        # Normal identity invalidation and its existing TTL still apply.
        preliminary.settings = verified_settings
        runtime = preliminary
    else:
        runtime = PiRuntime(verified_settings, profile=profile)
    def wire(request):
        require(request.execution_id == scope.attempt_id, 'candidate_scope_mismatch')
        require(not stopper.consumed, 'candidate_scope_consumed')
        require(time.time() < credentials.model_proxy_expires_at, 'candidate_grant_expired')
        require(request.deadline_at.timestamp() <= credentials.model_proxy_expires_at,
            'candidate_request_deadline_mismatch')
        return {**profile.make_wire(request), '_runtime_uid': scope.agent_uid}
    driver = PiDriver(runtime, stopper, wire_builder=wire, enabled=True)
    if policy.name in {'research.generate.v1', 'research.retrieve.v1'}:
        driver.academic_observer = lambda workspace: __import__(
            'agent_service.tool_client', fromlist=['save_academic_observations']).save_academic_observations(
                config.model.proxy_base_url, credentials.model_proxy_token.get_secret_value(), workspace)
    return driver


def response_completed(response):
    try:
        value = response.json()
        texts = [part['text'] for item in value['output'] if item.get('type') == 'message'
                 for part in item.get('content', []) if part.get('type') == 'output_text']
        return (response.status_code == 200 and value.get('status') == 'completed'
                and ''.join(texts).strip() == 'CANDIDATE_MODEL_OK')
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def render_probe(config, *, name, worker_image, node, uid_start, bootstrap_secret,
                 upstream_secret, upstream_key='token', scenario=None, source_dir=None, parent_evidence_dir=None,
                 model_route_contract=None, model_route_revision=None, model_route_reader=None, model_route_target=None):
    """Public one-shot manifests only; never reads or emits any Secret value."""
    config, policy, _ = candidate_config(config.model_dump(mode='json'))
    if policy.name == 'video.animation-wikiskill-compile.v4' and policy.revision in {'4', '5'}:
        _require_new_model_route_contract(config, model_route_contract, model_route_revision)
    route_preflight = None
    if model_route_contract is not None or model_route_revision is not None:
        from agent_service.model_route_readiness import candidate_model_route
        route_preflight = candidate_model_route(config, model_route_contract,
            model_route_revision, reader=model_route_reader, pinned_model=model_route_target)
        route_preflight['phase'] = 'before_manifest'
    prepared = None
    if scenario is not None:
        require(source_dir is not None)
        from agent_service.deploy.candidate_scenario import load_scenario
        prepared = load_scenario(scenario, source_dir, parent_evidence_dir, policy)
        prepared.reserve_uid(uid_start)
    else:
        require(source_dir is None and parent_evidence_dir is None)
        # Preserve legacy manifest-only rendering. Its runtime still rejects
        # unsupported built-in fixtures; new video candidates require their
        # reviewed immutable input before any manifest is produced.
        require(not policy.name.startswith('video.'), 'candidate_scenario_required')
    resource_name = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?\Z')
    require(all(type(value) is str and resource_name.fullmatch(value)
                for value in (name, bootstrap_secret, upstream_secret)))
    require(type(node) is str and re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', node))
    require(type(uid_start) is int and 65536 <= uid_start <= 2**31 - 4)
    from agent_service.catalog import IMAGE
    require(IMAGE.fullmatch(worker_image) and worker_image.endswith('@' + policy.image_digest)
        and policy.image_digest != 'sha256:' + '0' * 64)
    require(type(upstream_key) is str and re.fullmatch(r'[A-Za-z0-9_.-]{1,253}', upstream_key))
    origin = 'http://' + name + '.agent-service.svc.cluster.local:8080'
    # A proxy URL is transport wiring, outside the immutable execution binding.
    value = config.model_dump(mode='json')
    value['model']['proxy_base_url'] = origin + '/v1'
    config, _, _ = candidate_config(value)
    code = Path(__file__).read_text(encoding='utf-8')
    script_hash = harness_sha256()
    worker_name = name + '-worker'
    identity = {'agent-service.panghuer.top/candidate-probe': name}
    annotations = {'agent-service.panghuer.top/harness-sha256': script_hash}
    if route_preflight is not None:
        annotations.update({'agent-service.panghuer.top/model-route-contract': model_route_contract,
            'agent-service.panghuer.top/model-route-public-alias': route_preflight['public_alias'],
            'agent-service.panghuer.top/model-route-configured-model': route_preflight['configured_model'],
            'agent-service.panghuer.top/model-route-revision': route_preflight['route_revision'],
            'agent-service.panghuer.top/model-route-preflight': canonical_bytes(route_preflight).decode(),
            'agent-service.panghuer.top/model-route-preflight-sha256': digest(route_preflight)})
    items = []

    def obj(kind, namespace, object_name, **fields):
        return dict(apiVersion='networking.k8s.io/v1' if kind == 'NetworkPolicy' else 'v1', kind=kind,
            metadata=dict(name=object_name, namespace=namespace, labels=identity, annotations=annotations), **fields)

    probe_data = {'acceptance_probe.py': code, 'config.json': canonical_bytes(value).decode('utf-8')}
    route_files = route_probe_files() if route_preflight is not None else {}
    probe_data.update(route_files)
    if prepared is not None:
        from agent_service.deploy import candidate_scenario
        probe_data['candidate_scenario.py'] = Path(candidate_scenario.__file__).read_text(encoding='utf-8')
        probe_data['scenario.json'] = canonical_bytes(prepared.document).decode('utf-8')
        annotations['agent-service.panghuer.top/scenario-harness-sha256'] = candidate_scenario.module_sha256()
    for namespace in ('agent-service', 'agent-workers'):
        items.append(obj('ConfigMap', namespace, name, immutable=True,
            data=probe_data))
    # This unique selector never overlaps the production model-proxy Service.
    proxy_labels = {**identity, 'app': 'agent-model-proxy', 'llm-client': 'true',
                    'app.kubernetes.io/name': 'agent-candidate-probe', 'component': 'candidate-proxy'}
    worker_labels = {**identity, 'app': 'agent-capsule'}
    items.append(obj('Service', 'agent-service', name,
        spec=dict(selector=identity, ports=[dict(name='http', port=8080, targetPort=8080)])))
    dns = dict(namespaceSelector={'matchLabels': {'kubernetes.io/metadata.name': 'kube-system'}},
               podSelector={'matchLabels': {'k8s-app': 'kube-dns'}})
    items.append(obj('NetworkPolicy', 'agent-service', name, spec=dict(
        podSelector={'matchLabels': identity}, policyTypes=['Ingress', 'Egress'],
        ingress=[{'from': [dict(namespaceSelector={'matchLabels': {'kubernetes.io/metadata.name': 'agent-workers'}},
            podSelector={'matchLabels': worker_labels})], 'ports': [dict(protocol='TCP', port=8080)]}],
        egress=[{'to': [dns], 'ports': [dict(protocol='UDP', port=53), dict(protocol='TCP', port=53)]},
            {'to': [dict(namespaceSelector={'matchLabels': {'kubernetes.io/metadata.name': 'llm'}},
                podSelector={'matchLabels': {'app': 'llm-service'}})],
             'ports': [dict(protocol='TCP', port=80), dict(protocol='TCP', port=8000)]}])))
    if policy.name in {'research.generate.v1', 'research.retrieve.v1'}:
        # Same public HTTPS boundary as the production academic proxy. The
        # native Agent still has only its task-proxy network access; fixed
        # academic bridge code controls destinations, redirects and payloads.
        items[-1]['spec']['egress'].append({'to': [{'ipBlock': {'cidr': '0.0.0.0/0',
            'except': ['0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8',
                '169.254.0.0/16', '172.16.0.0/12', '192.168.0.0/16', '198.18.0.0/15',
                '224.0.0.0/4', '240.0.0.0/4']}}], 'ports': [{'protocol': 'TCP', 'port': 443}]})
    base_env = [{'name': key, 'value': setting} for key, setting in
        {'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUNBUFFERED': '1', 'PYTHONPATH': '/opt/agent-service',
         'HOME': str(CONTROL)}.items()]
    config_volume = dict(name='probe', configMap=dict(name=name, defaultMode=0o444))
    bootstrap_volume = dict(name='bootstrap', secret=dict(secretName=bootstrap_secret, defaultMode=0o400,
        items=[dict(key='token', path='token')]))
    probe_mounts = [dict(name='probe', mountPath='/probe/acceptance_probe.py',
                        subPath='acceptance_probe.py', readOnly=True),
                    dict(name='probe', mountPath='/probe/config.json', subPath='config.json', readOnly=True)]
    if prepared is not None:
        probe_mounts.append(dict(name='probe',
            mountPath='/opt/agent-service/agent_service/deploy/candidate_scenario.py',
            subPath='candidate_scenario.py', readOnly=True))
    bootstrap_mount = dict(name='bootstrap', mountPath=str(BOOTSTRAP), subPath='token', readOnly=True)
    writable = [dict(name='control', emptyDir=dict(sizeLimit='2Gi')),
                dict(name='tmp', emptyDir=dict(medium='Memory', sizeLimit='128Mi'))]
    mounts = [*probe_mounts, bootstrap_mount, dict(name='control', mountPath=str(CONTROL)),
              dict(name='tmp', mountPath='/tmp')]
    security = dict(runAsUser=0, runAsGroup=0, readOnlyRootFilesystem=True,
        allowPrivilegeEscalation=False, capabilities=dict(drop=['ALL']))
    base_spec = dict(automountServiceAccountToken=False, restartPolicy='Never', enableServiceLinks=False,
        hostPID=False, hostIPC=False, hostNetwork=False, shareProcessNamespace=False,
        terminationGracePeriodSeconds=30, securityContext=dict(seccompProfile=dict(type='RuntimeDefault')))
    command = ['/opt/agent-service/.venv/bin/python', '/probe/acceptance_probe.py']
    scenario_args, scenario_volumes, scenario_mounts = [], [], []
    route_args = ([] if route_preflight is None else ['--model-route-target', route_preflight['configured_model'],
        '--model-route-contract', model_route_contract,
        '--model-route-revision', model_route_revision])
    if prepared is not None:
        scenario_args = ['--scenario', '/probe/scenario.json', '--source-dir', '/run/agent-probe-sources']
        scenario_mounts = [dict(name='probe', mountPath='/probe/scenario.json', subPath='scenario.json', readOnly=True),
            dict(name='scenario-sources', mountPath='/run/agent-probe-sources', readOnly=True)]
        scenario_volumes = [dict(name='scenario-sources', hostPath=dict(path=str(prepared.source_dir), type='Directory'))]
        if prepared.parent_dir is not None:
            scenario_args += ['--parent-evidence-dir', '/run/agent-probe-parent']
            scenario_mounts.append(dict(name='scenario-parent', mountPath='/run/agent-probe-parent', readOnly=True))
            scenario_volumes.append(dict(name='scenario-parent', hostPath=dict(path=str(prepared.parent_dir), type='Directory')))
    # Longer candidates need time for their full budget and handoff in both Pods.
    from agent_service.profiles.video_joint_plan_mixed import PROFILE as joint_plan, JOINT_PLAN_TIMEOUT_PROFILE_REVISION
    extended_budget = ((policy.name == 'video.animation-wikiskill-compile.v4' and policy.revision in {'4', '5'})
        or (policy.name, policy.revision) == (joint_plan, JOINT_PLAN_TIMEOUT_PROFILE_REVISION)
        or (policy.name, policy.revision) in FILM_PREVIEW_PROFILES
        or policy.name in STAGED_JOINT_PLAN_PROFILES)
    items.append(obj('Pod', 'agent-service', name + '-proxy', spec={**base_spec,
        'activeDeadlineSeconds': policy.max_timeout_seconds + 180 if extended_budget else 1200,
        'containers': [dict(name='proxy', image=worker_image, imagePullPolicy='IfNotPresent',
            command=command, args=['proxy', '--config', '/probe/config.json', '--worker-name', worker_name,
                '--uid-start', str(uid_start), *scenario_args, *route_args], env=base_env, securityContext=security,
            resources=dict(requests=dict(cpu='50m', memory='128Mi'), limits=dict(cpu='1', memory='1Gi')),
            ports=[dict(name='http', containerPort=8080)],
            volumeMounts=mounts + scenario_mounts + route_probe_mounts(route_files) + [
                dict(name='upstream', mountPath=str(UPSTREAM), subPath='token', readOnly=True)])],
        'volumes': [config_volume, bootstrap_volume, *writable, *scenario_volumes, dict(name='upstream',
            secret=dict(secretName=upstream_secret, defaultMode=0o400,
                        items=[dict(key=upstream_key, path='token')]))]}))
    items[-1]['metadata']['labels'] = proxy_labels
    if prepared is not None:
        items[-1]['spec']['nodeSelector'] = {'kubernetes.io/hostname': node}
    worker_security = {**security, 'capabilities': dict(drop=['ALL'],
        add=['CHOWN', 'DAC_OVERRIDE', 'KILL', 'SETUID', 'SETGID', 'SYS_ADMIN']),
        'appArmorProfile': dict(type='Localhost', localhostProfile='agent-capsule-inputs')}
    items.append(obj('Pod', 'agent-workers', worker_name, spec={**base_spec,
        'activeDeadlineSeconds': policy.max_timeout_seconds + 90 if extended_budget else 900,
        'nodeSelector': {'kubernetes.io/hostname': node},
        'containers': [dict(name='worker', image=worker_image, imagePullPolicy='IfNotPresent',
            command=command, args=['worker', '--proxy-origin', origin],
            env=base_env + [{'name': 'AGENT_POD_UID', 'valueFrom': {'fieldRef': {'fieldPath': 'metadata.uid'}}},
                {'name': 'AGENT_READ_ONLY_MOUNTS', 'value': '1'}], securityContext=worker_security,
            resources=dict(requests=dict(cpu='100m', memory='256Mi'),
                           limits=dict(cpu='1', memory='2Gi', **{'ephemeral-storage': '4Gi'})),
            volumeMounts=mounts + [dict(name='work', mountPath=str(WORK)),
                # The native Hermes launcher checks this protected sentinel.
                dict(name='bootstrap', mountPath='/run/agent-secrets/worker.json', subPath='token', readOnly=True)])],
        'volumes': [config_volume, bootstrap_volume, *writable, dict(name='work', emptyDir=dict(sizeLimit='1Gi'))]}))
    items[-1]['metadata']['labels'] = worker_labels
    return dict(apiVersion='v1', kind='List', items=items)


def _await_candidate_result(host, envelope, renew_lease):
    from agent_service.worker_api import LeaseRequest

    attempt_id = envelope.attempt_id
    renewed = time.monotonic()
    while host.status(attempt_id)['state'] not in TERMINAL_STATES:
        if time.monotonic() - renewed >= 5:
            lease = LeaseRequest(fence=envelope.fence, **renew_lease())
            try:
                host.renew(attempt_id, lease)
            except ServiceError as error:
                # The Worker can persist its terminal result while the proxy
                # processes the lease request. Read the stopped result below.
                if (error.code != 'worker_lease_rejected' or error.status != 409
                        or host.status(attempt_id)['state'] not in TERMINAL_STATES):
                    raise
                break
            renewed = time.monotonic()
        time.sleep(.1)
    return host.result(attempt_id)


def _stage_candidate_inputs(host, envelope, client, origin, headers, pod_uid, observations):
    """Use the production host inbox with per-file candidate-only byte reads.

    This administrative harness remains bounded by the existing 8 MiB source
    scenario. It does not inline the library, change envelope identity, or
    claim native admission until every inbox file has been verified.
    """
    from agent_service.worker_api import LeaseRequest
    require(envelope.inputs and all(isinstance(item, StagedInputFile) for item in envelope.inputs),
            'candidate_staged_input_required')
    def lease():
        response = client.post(origin + '/probe/lease', headers=headers, json={})
        response.raise_for_status()
        return response.json()['lease_expires_at']
    envelope = envelope.model_copy(update={'lease_expires_at': lease()})
    host.begin_staging(envelope)
    renewed = time.monotonic()
    def pulse():
        nonlocal renewed
        if time.monotonic() - renewed >= 5:
            host.renew_staging(envelope.attempt_id, LeaseRequest(fence=envelope.fence, lease_expires_at=lease()))
            renewed = time.monotonic()
    for index, expected in enumerate(envelope.inputs):
        pulse()
        upload = host.open_staged_upload(envelope.attempt_id, index)
        try:
            with client.stream('GET', origin + '/probe/inputs/' + str(index), headers=headers, timeout=60) as response:
                response.raise_for_status()
                require(response.headers.get('content-encoding','identity').lower() == 'identity'
                    and response.headers.get('x-agent-input-sha256') == expected.sha256,
                    'candidate_staged_input_mismatch')
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    pulse()
                    host.write_staged_upload(upload, chunk)
            host.finish_staged_upload(upload)
        finally:
            host.abort_staged_upload(upload)
    status = host.staging_status(envelope.attempt_id)
    require(status['complete'] and len(status['received']) == len(envelope.inputs),
            'candidate_staged_inputs_incomplete')
    response = client.post(origin + '/probe/admit', headers=headers,
        json=dict(pod_uid=pod_uid, request_sha256=envelope.request_sha256))
    response.raise_for_status()
    admitted = response.json()
    require(admitted.get('request_sha256') == envelope.request_sha256, 'candidate_staged_input_mismatch')
    observations['staged_inputs'] = dict(kind='staged-input.v1', complete=True,
        files=len(envelope.inputs), bytes=sum(item.size for item in envelope.inputs),
        request_sha256=envelope.request_sha256, admission_claimed_after_complete=True)
    return envelope.model_copy(update={'lease_expires_at': admitted['lease_expires_at']})


def _candidate_worker_host(policy, driver, receipt_key):
    from agent_service.worker_api import WorkerHost
    class StagedCandidateHost(WorkerHost):
        def _validate_staging_envelope(self, envelope):
            # Only this administrative compiler probe stages before its model
            # round trip. All pins, input bounds and capsule state remain
            # enforced; start still requires the actual SDK to be ready.
            self._validate_envelope(envelope, require_ready=False)
    large_staging = policy.name == 'video.animation-wikiskill-compile.v4' and policy.revision in {'4', '5'}
    host_class = StagedCandidateHost if large_staging else WorkerHost
    return host_class(replace(policy, enabled=True), driver, CONTROL, WORK, receipt_key)


def _record_candidate_round_trip(driver, observations, response):
    require(response_completed(response), 'candidate_model_round_trip_failed')
    observations['model_round_trip'] = dict(status=response.status_code,
        response_sha256=hashlib.sha256(response.content).hexdigest(), api_mode='responses')
    if driver is not None:
        # No fabricated readiness: only a completed connectivity response can
        # upgrade the real preconstructed SDK after staged input admission.
        driver.runtime.settings = replace(driver.runtime.settings, model_verified=True)


def run_worker(origin):
    import httpx
    from agent_service.linux_stop import LinuxUidStopController
    from agent_service.stop_group import StopGroup
    from urllib.parse import urlsplit
    parsed = urlsplit(origin)
    require(parsed.scheme == 'http' and (parsed.hostname or '').endswith('.agent-service.svc.cluster.local')
        and parsed.port == 8080 and parsed.path == '' and not parsed.query and not parsed.fragment
        and not parsed.username and not parsed.password)
    ensure_controller_confinement(read_only_mounts=True)
    admin = credential(BOOTSTRAP)
    client = httpx.Client(trust_env=False, follow_redirects=False, timeout=30)
    headers = {'Authorization': 'Bearer ' + admin}
    pod_uid = os.environ['AGENT_POD_UID']
    end = time.monotonic() + 120
    while True:
        try:
            response = client.post(origin + '/probe/register', headers=headers, json={'pod_uid': pod_uid})
            response.raise_for_status()
            package = response.json()
            break
        except httpx.TransportError:
            require(time.monotonic() < end, 'candidate_proxy_unavailable')
            time.sleep(.5)
    config, policy, _ = candidate_config(package['config'])
    require(config.model.proxy_base_url == origin + '/v1')
    scope, envelope = CapsuleScope.model_validate(package['scope']), ExecutionEnvelope.model_validate(package['envelope'])
    credentials = HostSecrets.model_validate(package['secrets'])
    require(scope.pod_uid == pod_uid and scope.request_sha256 == envelope.request_sha256
        and scope.execution_binding_sha256 == envelope.execution_binding.sha256
        and package.get('harness_sha256') == harness_sha256())
    observations = {'harness_sha256': harness_sha256(), 'isolation': isolation_preflight(scope)}
    if package.get('scenario') is not None:
        from agent_service.deploy.candidate_scenario import module_sha256
        require(package['scenario'].get('scenario_harness_sha256') == module_sha256(), 'candidate_harness_mismatch')
        observations['scenario'] = package['scenario']
    model_body = dict(model=config.model.model, store=False, max_output_tokens=2048,
        input='Return the exact text CANDIDATE_MODEL_OK as plain text. This is a connectivity probe.')
    staged_creative = policy.name == STAGED_CREATIVE_PROFILE
    require(staged_creative == (credentials.model_proxy_step_tokens is not None),
        'candidate_model_scope_mismatch')
    connectivity_step = None
    if staged_creative:
        from agent_service.profiles.video_joint_plan_staged_contract import creative_task_steps
        steps = creative_task_steps(envelope.task)
        require(set(credentials.model_proxy_step_tokens) == set(steps), 'candidate_model_scope_mismatch')
        connectivity_step = steps[0]
    connectivity_token = (credentials.model_proxy_step_tokens[connectivity_step] if connectivity_step
                          else credentials.model_proxy_token)
    model_headers = {'Authorization': 'Bearer ' + connectivity_token.get_secret_value()}
    def round_trip(driver=None):
        response = client.post(origin + '/v1/responses', headers=model_headers, json=model_body, timeout=120)
        _record_candidate_round_trip(driver, observations, response)
        if staged_creative:
            observations['model_round_trip']['creative_step'] = connectivity_step
    staged = any(isinstance(item, StagedInputFile) for item in envelope.inputs)
    native_first = _native_readiness_before_model(policy)
    if not staged and not native_first:
        round_trip()
    stopper = StopGroup(*[LinuxUidStopController(CONTROL / name, scope.attempt_id, scope.pod_uid,
        scope.request_sha256, agent_uid=uid) for name, uid in
        (('engine-scope', scope.agent_uid), ('preview-scope', scope.preview_uid))])
    stopper.initialize()
    driver = build_candidate_driver(config, credentials, scope, stopper, observations)
    host = _candidate_worker_host(policy, driver, bytes.fromhex(credentials.receipt_key_hex.get_secret_value()))
    host.initialize()
    try:
        if staged:
            envelope = _stage_candidate_inputs(host, envelope, client, origin, headers, pod_uid, observations)
            round_trip(driver)
        elif native_first:
            # The real SDK has passed local resource/version checks. Its model
            # flag stays false until this actual completed connectivity response.
            round_trip(driver)
        # This local WorkerHost admission is confined to the administrative
        # process. The operator registry and all production routes stay disabled.
        execution_started = time.monotonic()
        host.start(envelope)

        def renew_lease():
            response = client.post(origin + '/probe/lease', headers=headers, json={})
            response.raise_for_status()
            return response.json()

        result = _await_candidate_result(host, envelope, renew_lease)
        if policy.name in STAGED_JOINT_PLAN_PROFILES or policy.name == 'video.joint-plan.v3':
            observations['worker_execution_seconds'] = time.monotonic() - execution_started
        require(len(canonical_bytes({'result': result, 'observations': observations})) <= MAX_WIRE,
            'candidate_probe_scale_exceeded')
        response = client.post(origin + '/probe/result', headers=headers,
            json={'result': result, 'observations': observations}, timeout=45)
        response.raise_for_status()
        revoked = client.post(origin + '/v1/responses', headers=model_headers, json=model_body)
        require(revoked.status_code == 401, 'candidate_expired_grant_not_rejected')
        print(json.dumps(dict(status='candidate_probe_finished', engine=config.engine, profile=policy.name,
            result_state=result['state'], lease_expired_http_status=revoked.status_code,
            production_acceptance_created=False, pod_uid=pod_uid)), flush=True)
        return 0 if result['state'] == 'completed' else 2
    finally:
        host.close()
        stopper.stop(scope.attempt_id)
        client.close()


def _require_new_model_route_contract(config, contract, revision):
    from agent_service.model_route_readiness import (PROFILE, WIKISKILL_PROFILE,
        candidate_route_contract, picture_review_expectation)
    if config.profile.name == PROFILE or config.profile.name == WIKISKILL_PROFILE and config.profile.revision in {'4', '5'}:
        require(contract == candidate_route_contract(config) and config.model is not None and config.model.model == 'llm-trusted',
            'candidate_model_route_contract_required')
        picture_review_expectation(revision)
    else:
        require(contract is None and revision is None, 'candidate_model_route_contract_mismatch')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='mode', required=True)
    proxy = sub.add_parser('proxy')
    proxy.add_argument('--config', type=Path, required=True)
    proxy.add_argument('--state-dir', type=Path, default=CONTROL / 'candidate-probe')
    proxy.add_argument('--worker-name', required=True)
    proxy.add_argument('--worker-namespace', default='agent-workers')
    proxy.add_argument('--uid-start', type=int, required=True,
        help='Three never-reused administrator-reserved UIDs, separate from production ranges')
    proxy.add_argument('--scenario', type=Path)
    proxy.add_argument('--source-dir', type=Path)
    proxy.add_argument('--parent-evidence-dir', type=Path)
    proxy.add_argument('--model-route-contract')
    proxy.add_argument('--model-route-revision')
    proxy.add_argument('--model-route-target')
    worker = sub.add_parser('worker')
    worker.add_argument('--proxy-origin', required=True)
    render = sub.add_parser('render', help='Only public one-shot objects; creates no Secrets or production approvals')
    render.add_argument('--config', type=Path, required=True)
    render.add_argument('--name', required=True)
    render.add_argument('--worker-image', required=True)
    render.add_argument('--node', required=True)
    render.add_argument('--uid-start', type=int, required=True)
    render.add_argument('--bootstrap-secret', required=True)
    render.add_argument('--upstream-secret', required=True)
    render.add_argument('--upstream-key', default='token')
    render.add_argument('--output', type=Path, required=True)
    render.add_argument('--scenario', type=Path)
    render.add_argument('--source-dir', type=Path)
    render.add_argument('--parent-evidence-dir', type=Path)
    render.add_argument('--model-route-contract')
    render.add_argument('--model-route-revision')
    args = parser.parse_args(argv)
    try:
        if args.mode == 'worker':
            return run_worker(args.proxy_origin)
        if args.mode == 'render':
            config = HostConfig.model_validate(json.loads(args.config.read_bytes()))
            _require_new_model_route_contract(config, args.model_route_contract, args.model_route_revision)
            manifest = render_probe(config, name=args.name, worker_image=args.worker_image,
                node=args.node, uid_start=args.uid_start, bootstrap_secret=args.bootstrap_secret,
                upstream_secret=args.upstream_secret, upstream_key=args.upstream_key,
                scenario=args.scenario, source_dir=args.source_dir, parent_evidence_dir=args.parent_evidence_dir,
                model_route_contract=args.model_route_contract, model_route_revision=args.model_route_revision)
            atomic(args.output, manifest)
            print(json.dumps({'status': 'candidate_manifest_rendered', 'harness_sha256': harness_sha256(),
                'production_acceptance_created': False, 'secret_values_emitted': False}), flush=True)
            return 0
        config = HostConfig.model_validate(_read_operator_json(args.config, max_bytes=4 * 1024 * 1024))
        _require_new_model_route_contract(config, args.model_route_contract, args.model_route_revision)
        require(bool(args.model_route_target) == bool(args.model_route_contract), 'candidate_model_route_target_required')
        scenario = None
        if args.scenario is not None:
            # Host paths are accepted only by the administrator render CLI.
            # The runtime proxy sees fixed read-only mount destinations.
            require(args.scenario == Path('/probe/scenario.json')
                and args.source_dir == Path('/run/agent-probe-sources')
                and args.parent_evidence_dir in (None, Path('/run/agent-probe-parent')))
            from agent_service.deploy.candidate_scenario import load_scenario
            scenario = load_scenario(args.scenario, args.source_dir, args.parent_evidence_dir, host_policy(config))
        else:
            require(args.source_dir is None and args.parent_evidence_dir is None)
        authority = ProbeAuthority(config, args.state_dir, credential(UPSTREAM), credential(BOOTSTRAP),
            args.worker_name, args.worker_namespace, args.uid_start, scenario=scenario,
            model_route_contract=args.model_route_contract, model_route_revision=args.model_route_revision,
            model_route_target=args.model_route_target)
        import uvicorn
        from agent_service.__main__ import _logging_configuration
        uvicorn.run(proxy_app(authority), host='0.0.0.0', port=8080, access_log=False,
            proxy_headers=False, server_header=False, log_config=_logging_configuration())
        return 0
    except Exception as error:
        # HTTP/native/model exceptions and package dictionaries may carry keys.
        print(json.dumps(_candidate_failure(error)), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
