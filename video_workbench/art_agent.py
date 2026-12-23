"""Project-private, bounded Pi commissions with an immutable admission journal."""
from hashlib import sha256
import os
import time

from agent_service.client import AgentClient
from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.evaluation_skills import check_review_contract, validate_binding, configured_repository
from agent_service.profiles import video_art_studio as studio
from .animation_review_gateway import _AnimationGateway
from .config import AgentSettings
from .production_layers import require


class StudioGateway(_AnimationGateway):
    profile = studio.PROFILE
    input_name, input_role, result_name = studio.INPUT_NAME, studio.INPUT_ROLE, studio.RESULT_NAME
    business_prefix, idempotency_prefix = 'video-art-studio:', 'art-studio-'
    input_limit, output_limit = studio.INPUT_MAX_BYTES, studio.OUTPUT_MAX_BYTES
    validate_input = staticmethod(studio.validate_input)
    validate_result = staticmethod(studio.validate_result)
    visual_input = True
    task_timeout_seconds = studio.TASK_TIMEOUT_SECONDS

    def __init__(self, client, profile_revision=studio.PROFILE_REVISION):
        super().__init__(client, profile_revision)
        require(profile_revision in {'1', studio.PROFILE_REVISION}, 'art_studio_profile_mismatch', 503)
        self.task_timeout_seconds = 600 if profile_revision == '1' else studio.TASK_TIMEOUT_SECONDS

    def preflight(self, deadline_at):
        route = super().preflight(deadline_at)
        require(route.get('engine') == 'pi', 'art_studio_pi_required', 503)
        return route

    def preflight_model_limits(self, deadline_at, model_limits):
        from agent_service.contracts import JobModelLimits
        from .scene_review_continuation import MODEL_LIMIT_CAPABILITY
        JobModelLimits.model_validate(model_limits)
        route = self.preflight(deadline_at)
        require(route.get('model_request_limits') == MODEL_LIMIT_CAPABILITY,
                'canvas_budget_model_limits_unavailable',503)
        return route


def from_env(env=None):
    env = os.environ if env is None else env
    settings = AgentSettings.from_env({
        'VIDEO_AGENT_URL': env.get('VIDEO_ART_STUDIO_AGENT_URL', ''),
        'VIDEO_AGENT_TOKEN_FILE': env.get('VIDEO_ART_STUDIO_AGENT_TOKEN_FILE', ''),
        'VIDEO_AGENT_PROFILE_REVISION': studio.PROFILE_REVISION,
    })
    if not settings:
        return None
    return StudioGateway(AgentClient(settings.base_url, settings.token, timeout=30), settings.revision)


class ArtAgent:
    def __init__(self, store, gateway, skills=None):
        self.store, self.gateway, self.skills = store, gateway, skills
        with store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS art_studio_calls (
                operation TEXT PRIMARY KEY, study TEXT NOT NULL, mode TEXT NOT NULL, input_sha TEXT NOT NULL,
                skill_sha TEXT, job TEXT, state TEXT NOT NULL, result_sha TEXT, receipt_sha TEXT)""")

    def bind(self, study, index, mode, deadline, stopping):
        require(self.gateway is not None,'art_studio_unavailable',503)
        self.gateway.preflight(deadline)
        role = 'art-review' if mode == 'artwork' else 'performance-review'
        skill = studio.REVIEWS[role]
        repository = self.skills or configured_repository()
        binding = validate_binding(repository.freeze(skill),expected_skill_id=skill)
        if mode == 'artwork':
            # Confirm the follow-up review can run before spending on a drawing.
            followup = studio.REVIEWS['performance-review']
            perform = validate_binding(repository.freeze(followup),expected_skill_id=followup)
            require(perform['catalog_sha256'] == binding['catalog_sha256'], 'art_studio_skills_changed',503)
        require(binding.get('aesthetics'), 'art_studio_skills_unavailable',503)
        return Commission(self, study, index, role, binding, deadline, stopping)


class Commission:
    style_stage = True

    def __init__(self, agent, study, index, role, binding, deadline, stopping, *, model_limits=None):
        self.agent, self.study, self.index = agent, study, index
        self.role, self.binding = role, binding
        self.reference = None
        self.deadline, self.stopping, self.sequence = deadline, stopping, 0
        self.model_limits = model_limits

    def execute(self, mode, system, task, poster):
        gateway = self.agent.gateway
        binding = self.binding if mode in studio.REVIEWS else None
        require(binding is None or mode == self.role, 'art_studio_skill_mismatch',409)
        document = studio.build_input(mode, dict(system=system,task=task),poster)
        checksum = digest(document)
        payload = {studio.INPUT_NAME:canonical_bytes(document)}
        if poster:
            payload[studio.IMAGE_NAME] = poster
        operation = f'{self.study}-{self.index}-{self.sequence}'
        self.sequence += 1
        end = min(self.deadline, time.time()+gateway.task_timeout_seconds)
        require(not self.stopping.is_set() and end > time.time(), 'art_studio_expired',409)
        refs = gateway.upload(document,payload)
        options = dict(evaluation_skill_binding=binding)
        if self.model_limits is not None:
            options['model_limits'] = self.model_limits
        admit = gateway.prepare_submission(operation,document,end,refs,**options)
        # Reserve before calling the paid endpoint. An interrupted POST can only be looked up.
        with self.agent.store.transaction() as db:
            inserted = db.execute("""INSERT OR IGNORE INTO art_studio_calls
                (operation,study,mode,input_sha,skill_sha,state) VALUES(?,?,?,?,?,'submitting')""",
                (operation,self.study,mode,checksum,binding['sha256'] if binding else None)).rowcount
            require(inserted, 'art_studio_submission_pending',409)
        try:
            job = admit()
        except ServiceError as error:
            if error.status < 500:
                self._mark(operation,None,'rejected')
                raise ServiceError('art_studio_admission_rejected',409) from error
            try:
                job = gateway.lookup(operation)
            except ServiceError as missing:
                raise ServiceError('art_studio_submission_pending',409) from missing
        job_id = job['job_id']
        self._mark(operation,job_id,'submitted')
        while job['state'] in ('queued','starting','running','cancelling'):
            if time.time() >= end or self.stopping.wait(1):
                raise ServiceError('art_studio_result_pending',409)
            job = gateway.poll(job_id)
        if job['state'] != 'completed':
            self._mark(operation,job_id,job['state'])
            raise ServiceError('art_studio_job_failed',409)
        require((job.get('pins') or {}).get('engine') == 'pi', 'art_studio_pi_required',409)
        if self.model_limits is not None:
            require(job.get('model_limits') == self.model_limits,'canvas_budget_model_limits_changed',409)
        result = gateway.collect(job_id,checksum,document)['result']
        receipt = dict(operation_id=operation,job_id=job_id,profile=studio.PROFILE,mode=mode,
                       profile_revision=gateway.profile_revision,engine='pi',
                       input_sha256=checksum,result_sha256=digest(result))
        if self.model_limits is not None:
            receipt['usage_receipt'] = {key:job.get(key) for key in
                ('job_id','stop_proven','stop_proof','attempt','usage_evidence','model_limits')}
        if poster:
            evidence = gateway.model_frame_receipt(job_id)
            require(any(r.get('model_request_completed') is True and r.get('media_type') == 'image/png'
                        and r.get('byte_length') == len(poster) and r.get('sha256') == sha256(poster).hexdigest()
                        for r in evidence['images']), 'character_review_evidence_missing',409)
            receipt['model_image_evidence'] = evidence
        if binding:
            check_review_contract(result,binding)
            receipt.update(skill_id=binding['skill_id'],skill_sha256=binding['sha256'],
                           package_sha256=binding['package_sha256'],catalog_sha256=binding['catalog_sha256'],
                           content_version=binding['content_version'],aesthetics_sha256=binding['aesthetics']['sha256'],
                           source_commit=binding['source_commit'])
        self._mark(operation,job_id,'completed',digest(result),digest(receipt))
        return result,receipt

    def _mark(self,operation,job,state,result=None,receipt=None):
        with self.agent.store.transaction() as db:
            db.execute('UPDATE art_studio_calls SET job=?,state=?,result_sha=?,receipt_sha=? WHERE operation=?',
                       (job,state,result,receipt,operation))
