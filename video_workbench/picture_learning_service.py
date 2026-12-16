"""Source-preserving picture learning over the shared Agent/render boundary.

Reference reproduction and one independent changed-content check are different
works inside one project. Reads never advance execution or publish knowledge.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import re
import time

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_picture_learning as protocol
from agent_service.profiles.video_learning_source_handoff import SOURCE_HANDOFF
from .animation_creation_service import _run_lock
from .learning_capabilities import LearningCapabilitiesMixin
from .learning_strategy_service import LearningStrategyMixin
from .learning_execution_guidance import learning_execution_guidance
from .scene_space_learning_service import SceneSpaceLearningMixin
from .learning_review_service import LearningClassifiedReviewMixin
from .learning_recheck import LearningRecheckMixin
from .picture_learning_recovery import PictureSourceRecoveryMixin
from .remote_reference_service import RemoteReferenceServiceMixin, remote_reference, MAX_SOURCE_SECONDS
from .picture_learning_store import (
    PictureLearningStore, TERMINAL, UNFINISHED_SQL, identifier, new_id, owner_id, require,
)

PREFIX = '/api/picture-lab'
MAX_UPLOAD = 8 * 1024 * 1024
MAX_VISION = 2 * 1024 * 1024
REMOTE_ACTIVE = frozenset({'queued', 'starting', 'running', 'cancelling'})


def _agent_never_started(job):
    return job.get('not_started') is True and job.get('state') in {'failed', 'cancelled', 'timed_out'}


def _safe_error_details(error):
    """Expose only bounded classifier/location fields, never native error text."""
    raw=getattr(error,'details',None)
    if type(raw) is not dict:return {}
    details={}
    for key in ('phase','path','rule','reason'):
        value=raw.get(key)
        if type(value) is str and re.fullmatch(r'[A-Za-z0-9_./:-]{1,240}',value):details[key]=value
    for key in ('line','column','offset'):
        value=raw.get(key)
        if type(value) is int and 0<=value<=2**31-1:details[key]=value
    return dict(details=details) if details else {}


def _text(value, maximum, *, empty=False):
    require(type(value) is str and (empty or bool(value.strip())) and len(value) <= maximum
            and not any((ord(c) < 32 and c not in '\n\r\t') or 0xD800 <= ord(c) <= 0xDFFF
                        for c in value))
    return value


def _criteria(value):
    require(type(value) is list and len(value) <= 32)
    return [_text(item, 2000) for item in value]


def _image(raw, mime):
    # Decode rather than trusting the file extension, MIME or container header.
    from PIL import Image, UnidentifiedImageError
    require(type(raw) is bytes and 1 <= len(raw) <= MAX_UPLOAD, 'picture_learning_reference_size', 413)
    try:
        with Image.open(io.BytesIO(raw)) as image:
            require(image.format in {'PNG', 'JPEG'} and image.width * image.height <= 32_000_000
                    and 1 <= image.width <= 7680 and 1 <= image.height <= 4320,
                    'picture_learning_reference_format')
            actual = 'image/png' if image.format == 'PNG' else 'image/jpeg'
            require(mime == actual, 'picture_learning_reference_mime_mismatch')
            width, height = image.size
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise ServiceError('picture_learning_reference_format', 422) from None
    return width, height


class PictureLearningService(PictureSourceRecoveryMixin, LearningRecheckMixin, LearningClassifiedReviewMixin, SceneSpaceLearningMixin, RemoteReferenceServiceMixin, LearningCapabilitiesMixin, LearningStrategyMixin):
    protocol = protocol
    prefix = PREFIX
    store_type = PictureLearningStore
    evaluation_skill_id = 'picture-learning-review'
    start_fields = frozenset({'request_id', 'title', 'goal', 'reference_ids', 'criteria',
        'width', 'height', 'use_wikiskill', 'max_rounds', 'max_seconds', 'allow_collaboration',
        'allow_probes', 'capability_selection', 'review_contract'})

    def __init__(self, root, *, author_gateway, review_gateway, renderer,
                 library_adapter=None, resource_stage=None, remote_media_adapter=None, clock=time.time,
                 classified_review_gateway=None,evaluation_skills=None,evaluation_skill_snapshots=None):
        self.store = self.store_type(root)
        self.root = self.store.root
        self.author, self.reviewer = author_gateway, review_gateway
        self.classified_reviewer = classified_review_gateway
        self.renderer, self.library_adapter, self.clock = renderer, library_adapter, clock
        self._scene_usage_store = None
        self.resource_stage = resource_stage
        from .evaluation_skill_delivery import configured_repository
        self.evaluation_skills=configured_repository(evaluation_skills)
        self.evaluation_skill_snapshots=evaluation_skill_snapshots
        if remote_media_adapter is None:
            from .remote_reference_media import RemoteReferenceMedia
            remote_media_adapter = RemoteReferenceMedia(self.root / 'remote-preparation')
        self.remote_media = remote_media_adapter

    def _enabled(self):
        return self.author is not None and self.reviewer is not None and self.renderer is not None

    def _runtime_capabilities(self):
        capabilities = super()._runtime_capabilities()
        capabilities['execution_guidance'] = learning_execution_guidance()
        return capabilities

    def _reference(self, owner, identity):
        return self.store.read('references', owner, identity)

    def _reference_public(self, row):
        if remote_reference(row):
            return self._remote_reference_public(row)
        return {key: deepcopy(row[key]) for key in
                ('id', 'file_name', 'mime_type', 'sha256', 'width', 'height', 'created_at')} | {
                    'url': self.prefix + '/references/' + row['id'] + '/media'}

    def upload_reference(self, owner, body):
        if type(body) is dict and body.get('source_type') == 'video-url':
            return self._register_remote_reference(owner, body, picture=True)
        owner_id(owner)
        require(type(body) is dict and set(body) == {
            'request_id', 'file_name', 'mime_type', 'content_base64'})
        identifier(body['request_id'])
        existing = self.store.request(owner, 'reference', body['request_id'], body)
        if existing:
            return self._reference_public(self._reference(owner, existing))
        name = _text(body['file_name'], 240)
        require('/' not in name and '\\' not in name and name not in {'.', '..'})
        require(type(body['mime_type']) is str and body['mime_type'] in {'image/png', 'image/jpeg'})
        encoded = body['content_base64']
        require(type(encoded) is str and len(encoded) <= (MAX_UPLOAD + 2) // 3 * 4,
                'picture_learning_reference_size', 413)
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, UnicodeError):
            raise ServiceError('picture_learning_reference_encoding', 422) from None
        width, height = _image(raw, body['mime_type'])
        sha = self.store.blob(raw)
        observed_sha, observed_mime, sampling_ref = self._sample_still(owner,
            'reference-'+body['request_id'],raw,body['mime_type'],
            source=dict(reference_sha256=sha,origin='uploaded_reference'))
        row = dict(owner=owner, id=new_id(), file_name=name, mime_type=body['mime_type'],
                   sha256=sha, width=width, height=height, observed_sha256=observed_sha,
                   observed_mime_type=observed_mime, created_at=self.clock())
        if sampling_ref is not None:row['sampling_ref']=sampling_ref
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = self.store.request(owner, 'reference', body['request_id'], body, db=db)
            if existing:
                row = self._reference(owner, existing)
            else:
                self.store.put('references', row, db=db, insert=True)
                self.store.bind_request(owner, 'reference', body['request_id'], body, row['id'], db)
        return self._reference_public(row)

    # HTTP adapters can use either explicit or conventional action naming.
    reference = upload_reference

    def reference_artifact(self, owner, reference_id):
        row = self._reference(owner, reference_id)
        require(not remote_reference(row), 'remote_reference_not_stored_as_media', 409)
        self.store.read_blob(row['sha256'])
        return self.store.blob_path(row['sha256']), row['mime_type']

    def _vision_copy(self, raw, mime):
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as original:
            # Byte size alone does not bound the pixels handed to the model.
            # Large, compressible PNGs otherwise trigger an unrecorded resize
            # inside the worker and cannot match their input SHA in receipts.
            if len(raw) <= MAX_VISION and original.width <= 1920 and original.height <= 1080:
                return self.store.blob(raw), mime
            image = original.convert('RGB')
            image.thumbnail((1920, 1080))
            for quality in (95, 90, 82, 72):
                out = io.BytesIO()
                image.save(out, format='JPEG', quality=quality, optimize=True)
                encoded = out.getvalue()
                if len(encoded) <= MAX_VISION:
                    return self.store.blob(encoded), 'image/jpeg'
        raise ServiceError('picture_learning_vision_image_too_large', 413)

    def _sample_still(self, owner, operation_id, raw, mime, *, source=None, deadline_at=None,
                      retained=None):
        """Keep original and model copy as separate observations in one authority."""
        from .native_sampling import sampling_service
        sampler=sampling_service(self)
        if sampler is None:
            sha,observed_mime=retained or self._vision_copy(raw,mime)
            return sha,observed_mime,None
        source_ref=dict(provider='picture-observation',original_sha256=hashlib.sha256(raw).hexdigest(),
            original_mime=mime,context=deepcopy(source or {}))
        policy=dict(strategy='provided',max_frames=2,frame_ids=['original','model-copy'],
            transformation=dict(max_bytes=MAX_VISION,thumbnail=[1920,1080],
                jpeg_qualities=[95,90,82,72],optimize=True),
            lossless_required=retained is not None)
        def provider(actual_owner,selected_source,selected_policy,check):
            require(actual_owner==owner and selected_source==source_ref and selected_policy==policy,
                'picture_learning_sampling_binding_changed',409)
            check()
            sha,observed_mime=retained or self._vision_copy(raw,mime)
            copied=self.store.read_blob(sha)
            return dict(source=source_ref,frames=[
                dict(raw=raw,mime=mime,timestamp_seconds=0,frame_id='original',
                    evidence_kind=source_ref['context'].get('origin','retained_original'),clock_basis='static_still'),
                dict(raw=copied,mime=observed_mime,timestamp_seconds=0,frame_id='model-copy',
                    evidence_kind='model_input_observation',derived_from_sha256=source_ref['original_sha256'],
                    transformation='unchanged' if copied==raw else 'bounded_vision_copy',clock_basis='static_still')])
        sampling_id='picture-'+digest(dict(owner=owner,operation=operation_id))
        saved=sampler.prepare(owner,sampling_id,source_ref,policy,provider=provider,deadline_at=deadline_at)
        require(saved.get('status')=='completed','picture_learning_sampling_unavailable',409)
        rows=sampler.read_frames(owner,sampling_id)
        require(len(rows)==2 and rows[0]['raw']==raw and rows[0]['frame_id']=='original'
            and rows[1]['frame_id']=='model-copy','picture_learning_sampling_binding_changed',409)
        observed=rows[1]
        return self.store.blob(observed['raw']),observed['mime'],dict(operation_id=sampling_id,
            manifest_sha256=saved['manifest_sha256'])

    def _refresh_still_frozen(self, frozen, eid, owner, deadline_at):
        """Derive current model copies for a new experiment, never old inputs."""
        references = deepcopy(frozen.get('references', []))
        derivations = []
        for reference in references:
            if remote_reference(reference) or reference.get('mime_type') not in {'image/png', 'image/jpeg'}:
                continue
            original_sha = reference['sha256']
            raw = self.store.read_blob(original_sha)
            observed_sha, observed_mime, sampling_ref = self._sample_still(owner,
                'experiment-' + eid + '-reference-' + reference['id'], raw, reference['mime_type'],
                source=dict(origin='retained_reference_rederived', reference_id=reference['id'],
                    reference_sha256=original_sha, experiment_id=eid), deadline_at=deadline_at)
            reference.update(observed_sha256=observed_sha, observed_mime_type=observed_mime)
            if sampling_ref is not None:
                reference['sampling_ref'] = sampling_ref
            else:
                reference.pop('sampling_ref', None)
            derivations.append(dict(reference_id=reference['id'], original_sha256=original_sha,
                observed_sha256=observed_sha, original_mime=reference['mime_type'],
                observed_mime=observed_mime,
                transformation='unchanged' if observed_sha == original_sha else 'bounded_vision_copy',
                sampling_ref=deepcopy(sampling_ref)))
        frozen['references'] = references
        return derivations

    @staticmethod
    def _budget(body, default=None):
        default = default or {}
        rounds = body.get('max_rounds', default.get('max_rounds', 3))
        seconds = body.get('max_seconds', default.get('max_seconds', 900))
        require(type(rounds) is int and 1 <= rounds <= 8 and type(seconds) is int
                and 60 <= seconds <= 3600, 'picture_learning_budget_invalid')
        return dict(max_rounds=rounds, max_seconds=seconds)

    def _freeze_experiment_inputs(self, owner, experiment_id, body, frozen, *, prior=None):
        # Only new experiments reach this point. Technical retries replay
        # their original capability and knowledge snapshots unchanged.
        self._freeze_learning_options(body, frozen, prior=prior)
        runtime = frozen['runtime_capabilities']
        creation = frozen['capability_selection'].get('creation', [])
        if ('canvas' not in runtime.get('allowed_engines', ['html-svg', 'canvas'])
                or creation and 'canvas' not in creation):
            removed = {name for library in runtime.pop('drawing_libraries', {}).values()
                       for name in library['assets']}
            if removed:
                runtime['assets'] = {name: sha for name, sha in runtime.get('assets', {}).items()
                                     if name not in removed}
        frozen['library_binding'], frozen['knowledge_snapshot'] = self._freeze_knowledge(
            owner, experiment_id, frozen['use_wikiskill'], drawing_libraries=runtime.get('drawing_libraries', {}))

    def _freeze_knowledge(self, owner, experiment_id, enabled, *, prior=None, drawing_libraries=None):
        if prior is not None:
            return deepcopy(prior['library_binding']), deepcopy(prior['knowledge_snapshot'])
        if self.library_adapter is None:
            return dict(batch_id=experiment_id, use_wikiskill=enabled, release_id=None,
                        release_sha256=None, publisher_owner=None, release_sequence=None), None
        binding = self.library_adapter.pin(owner, experiment_id, use_wikiskill=enabled)
        if enabled and drawing_libraries is None:
            drawing_libraries = self._runtime_capabilities().get('drawing_libraries', {})
        snapshot = self.library_adapter.laboratory_snapshot(owner, binding,
            drawing_libraries=drawing_libraries) if enabled else None
        return binding, snapshot

    def start(self, owner, body):
        owner_id(owner)
        require(type(body) is dict and {'request_id', 'title', 'goal', 'reference_ids'} <= set(body)
                <= self.start_fields)
        require(self._enabled(), 'picture_learning_unavailable', 503)
        identifier(body['request_id'])
        existing = self.store.request(owner, 'project', body['request_id'], body)
        if existing:
            return self.get(owner, existing)
        from .learning_review_reliability import require_existing_review_standard
        require_existing_review_standard(body.get('review_contract'))
        _text(body['title'], 200)
        _text(body['goal'], 8000)
        refs = body['reference_ids']
        require(type(refs) is list and 1 <= len(refs) <= 4
                and all(type(item) is str for item in refs) and len(set(refs)) == len(refs))
        references = [self._reference(owner, identity) for identity in refs]
        width, height = body.get('width', 1280), body.get('height', 720)
        require(type(width) is int and 320 <= width <= 1920 and type(height) is int
                and 180 <= height <= 1080, 'picture_learning_dimensions_invalid')
        enabled = body.get('use_wikiskill', True)
        require(type(enabled) is bool)
        budget = self._budget(body)
        now, pid, eid = self.clock(), new_id(), new_id()
        intent=self.store.preparation(owner,'project',body['request_id'],
            dict(body=body,references=references,budget=budget),now=now,
            deadline_at=now+budget['max_seconds'],identities=dict(project_id=pid,experiment_id=eid))
        now=intent['created_at'];pid=intent['identities']['project_id'];eid=intent['identities']['experiment_id']
        require(self.clock()<intent['deadline_at'],'picture_learning_preparation_expired',409)
        project = dict(id=pid, owner=owner, request_id=body['request_id'], title=body['title'],
            goal=body['goal'], reference_ids=list(refs), created_at=now, updated_at=now,
            best_candidate_id=None, adopted_candidate_id=None, latest_experiment_id=eid)
        frozen = dict(goal=body['goal'], criteria=_criteria(body.get('criteria', [])),
            width=width, height=height, reference_ids=list(refs), references=references,
            feedback='', use_wikiskill=enabled,
            base_candidate_id=None, base_source=None, base_observation=None, learned_method=None,
            input_boundary='frozen_for_entire_experiment',
            runtime_capabilities=self._runtime_capabilities(), transfer_policy='manual')
        self._freeze_experiment_inputs(owner, eid, body, frozen)
        frozen.update(self._extra_frozen(owner, body, references,
            deadline_at=now + budget['max_seconds']))
        if self.protocol is protocol:
            self._refresh_still_frozen(frozen, eid, owner, now+budget['max_seconds'])
        run = self._new_experiment(owner, pid, eid, body['request_id'], 'initial', frozen,
                                   budget, now)
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = self.store.request(owner, 'project', body['request_id'], body, db=db)
            if not existing:
                self.store.put('projects', project, db=db, insert=True)
                self.store.put('experiments', run, db=db, insert=True)
                self.store.bind_request(owner, 'project', body['request_id'], body, pid, db)
        return self.get(owner, existing or pid)

    def _extra_frozen(self, owner, body, references, *, deadline_at=None):
        return self._remote_picture_frozen(references,
            deadline_at=deadline_at,observation_scope='project-'+body['request_id'])

    def _baseline_observation(self, candidate):
        return dict(sha256=candidate['observed_sha256'], suffix=candidate['observed_suffix'])

    @staticmethod
    def _new_experiment(owner, pid, eid, request_id, mode, frozen, budget, now):
        result = dict(id=eid, owner=owner, project_id=pid, request_id=request_id, mode=mode,
            frozen=frozen, frozen_sha256=digest(frozen), budget=budget,
            state='queued', stage='author', work_kind='reproduction', round=1,
            candidates=[], active_candidate_id=None, operation_ids=[], active_operation_id=None,
            best_candidate_id=None, transfer_task=None, transfer_status='not_requested',
            transfer_policy='manual',
            stop_requested=False, stop_proven=False, stop_reason=None, error=None,
            created_at=now, updated_at=now, deadline_at=now + budget['max_seconds'])
        if frozen.get('scene_space_learning') is not None:
            result['scene_space_render_budget'] = PictureLearningService._new_scene_run_budget(eid, budget['max_seconds'])
            result['scene_space_model_receipts'] = []
        return result

    def _all_candidates(self, owner, project_id):
        return [candidate for run in self.store.list('experiments', owner, project_id=project_id)
                for candidate in run['candidates']]

    def _context_candidates(self, run):
        """Read prior works by identity without adding duplicate library works.

        A technical retry keeps the prior experiment's reviewed comparison
        context. Those works remain owned by their original experiment.
        """
        identities = run.get('inherited_candidate_ids', [])
        if not identities:
            return run['candidates']
        available = {candidate['id']: candidate for candidate in
                     self._all_candidates(run['owner'], run['project_id'])}
        require(all(identity in available for identity in identities),
                'picture_learning_retry_context_missing', 409)
        return [available[identity] for identity in identities] + run['candidates']

    @staticmethod
    def _manual_transfer_method(method):
        """Keep principles, not a reproduction's source, layout or subtask plan."""
        from .scene_space_learning import transferable_scene_method, METHOD_SCHEMA
        value = transferable_scene_method(method)
        for key in ('source', 'base_source', 'references', 'reference_sources', 'reference_ids',
                    'world', 'plan', 'layout', 'resource_plan', 'learning_strategy',
                    'observed_facts', 'evidence_frame_ids'):
            value.pop(key, None)
        if (type(value.get('scene_space')) is dict
                and value['scene_space'].get('schema') != METHOD_SCHEMA):
            value.pop('scene_space')
        return value

    def _approved_transfer_candidate(self, run):
        approval = run['frozen'].get('transfer_approval')
        require(type(approval) is dict and approval.get('approve_candidate') is True
                and approval.get('owner') == run['owner']
                and approval.get('candidate_id') == run.get('best_candidate_id')
                and approval.get('candidate_id') == run['frozen'].get('base_candidate_id'),
                'picture_learning_transfer_approval_required', 409)
        candidate = next((item for item in self._context_candidates(run)
                          if item['id'] == approval.get('candidate_id')), None)
        require(candidate is not None and candidate['work_kind'] == 'reproduction'
                and self._has_picture(candidate)
                and candidate.get('source_sha256') == approval.get('source_sha256')
                and (candidate.get('media_sha256') or candidate.get('picture_sha256'))
                    == approval.get('media_sha256')
                and digest(candidate) == approval.get('candidate_sha256')
                and digest(candidate.get('method')) == approval.get('method_sha256')
                and digest(run.get('transfer_method')) == approval.get('transfer_method_sha256'),
                'picture_learning_transfer_approval_changed', 409)
        return candidate

    def _new_manual_transfer(self, owner, project_id, eid, body, now):
        require(set(body) <= {'request_id', 'mode', 'base_candidate_id', 'approve_candidate',
                            'max_rounds', 'max_seconds', 'review_contract'}, 'picture_learning_transfer_request_invalid')
        require(body.get('approve_candidate') is True,
                'picture_learning_transfer_approval_required', 409)
        require(type(body.get('base_candidate_id')) is str,
                'picture_learning_transfer_candidate_required', 409)
        identifier(body['base_candidate_id'])
        source_run, candidate = next(((origin, item)
            for origin in self.store.list('experiments', owner, project_id=project_id)
            for item in origin['candidates'] if item['id'] == body['base_candidate_id']), (None, None))
        require(candidate is not None and candidate['work_kind'] == 'reproduction',
                'picture_learning_transfer_candidate_required', 409)
        require(candidate.get('status') in {'rendered', 'reviewed'} and self._has_picture(candidate),
                'picture_learning_transfer_candidate_not_rendered', 409)
        require(type(candidate.get('method')) is dict and bool(candidate['method']),
                'picture_learning_transfer_method_required', 409)
        self.protocol.validate_source(candidate['source'])
        require(candidate['source_sha256'] == candidate['source']['source_sha256'],
                'picture_learning_transfer_approval_changed', 409)
        budget = self._budget(body, dict(max_rounds=1, max_seconds=3600))
        require(budget['max_rounds'] == 1, 'picture_learning_transfer_rounds_invalid')
        method = self._manual_transfer_method(candidate['method'])
        require(bool(method), 'picture_learning_transfer_method_required', 409)
        approval = dict(approve_candidate=True, candidate_id=candidate['id'],
            source_experiment_id=source_run['id'], source_sha256=candidate['source_sha256'],
            media_sha256=candidate.get('media_sha256') or candidate['picture_sha256'],
            candidate_sha256=digest(candidate), method_sha256=digest(candidate['method']),
            transfer_method_sha256=digest(method), owner=owner, approved_at=now,
            request_id=body['request_id'])
        frozen = deepcopy(source_run['frozen'])
        frozen.update(feedback='', use_wikiskill=False, knowledge_snapshot=None,
            base_source=None, base_observation=None, base_candidate_id=candidate['id'],
            learned_method=None, transfer_policy='manual', transfer_approval=approval,
            runtime_capabilities=self._runtime_capabilities())
        self._freeze_experiment_inputs(owner, eid, dict(allow_probes=False, allow_collaboration=False,
            review_contract=body.get('review_contract')),
            frozen, prior=source_run['frozen'])
        run = self._new_experiment(owner, project_id, eid, body['request_id'], 'transfer', frozen, budget, now)
        run.update(work_kind='transfer', stage='transfer_plan', transfer_status='planning',
            transfer_method=method, inherited_candidate_ids=[candidate['id']],
            best_candidate_id=candidate['id'], active_candidate_id=candidate['id'])
        return run

    def next_experiment(self, owner, project_id, body):
        require(type(body) is dict and {'request_id', 'mode'} <= set(body)
                <= {'request_id', 'mode', 'feedback', 'use_wikiskill', 'max_rounds', 'max_seconds',
                    'base_candidate_id', 'allow_collaboration', 'allow_probes', 'capability_selection',
                    'approve_candidate', 'review_contract'})
        identifier(body['request_id'])
        require(type(body['mode']) is str and body['mode'] in {'continue', 'fresh', 'retry', 'transfer', 'recheck'})
        require(body['mode'] == 'transfer' or 'approve_candidate' not in body)
        kind = 'experiment:' + identifier(project_id)
        existing = self.store.request(owner, kind, body['request_id'], body)
        if existing:
            return self.get(owner, project_id)
        from .learning_review_reliability import require_existing_review_standard
        require_existing_review_standard(body.get('review_contract'))
        project = self.store.read('projects', owner, project_id)
        prior = self.store.read('experiments', owner, project['latest_experiment_id'])
        require(prior['state'] in TERMINAL, 'picture_learning_experiment_active', 409)
        if body['mode'] == 'recheck':
            return self._recheck_experiment(owner, project, prior, body, kind)
        mode, now, eid = body['mode'], self.clock(), new_id()
        proposed_budget=(deepcopy(prior['budget']) if mode=='retry' else
            self._budget(body,dict(max_rounds=1,max_seconds=3600) if mode=='transfer' else prior['budget']))
        intent=self.store.preparation(owner,kind,body['request_id'],
            dict(body=body,project_id=project_id,prior_experiment_id=prior['id'],
                prior_frozen_sha256=prior['frozen_sha256'],budget=proposed_budget),now=now,
            deadline_at=now+proposed_budget['max_seconds'],identities=dict(experiment_id=eid))
        now=intent['created_at'];eid=intent['identities']['experiment_id']
        require(self.clock()<intent['deadline_at'],'picture_learning_preparation_expired',409)
        if mode == 'transfer':
            require(prior.get('stop_proven') is True, 'picture_learning_stop_unproven', 409)
        retry = mode == 'retry'
        if retry:
            require(prior['state'] in {'failed', 'cancelled'}, 'picture_learning_retry_not_applicable', 409)
            require(set(body) <= {'request_id', 'mode'}, 'picture_learning_retry_input_frozen', 409)
            # An uncertain operation is not proven stopped; retry cannot duplicate it.
            require(prior['stop_proven'], 'picture_learning_stop_unproven', 409)
            require((prior['work_kind'] != 'transfer' and prior['stage'] != 'transfer_plan')
                    or type(prior['frozen'].get('transfer_approval')) is dict,
                    'picture_learning_transfer_retry_requires_approval', 409)
            frozen, budget = deepcopy(prior['frozen']), deepcopy(prior['budget'])
        elif mode != 'transfer':
            frozen = deepcopy(prior['frozen'])
            frozen['transfer_policy'] = 'manual'
            frozen.pop('transfer_approval', None)
            frozen['feedback'] = _text(body.get('feedback', ''), 8000, empty=True)
            frozen['use_wikiskill'] = body.get('use_wikiskill', True)
            require(type(frozen['use_wikiskill']) is bool)
            frozen['runtime_capabilities'] = self._runtime_capabilities()
            self._freeze_experiment_inputs(owner, eid, body, frozen, prior=prior['frozen'] if mode == 'continue' else None)
            frozen.update(base_source=None, base_candidate_id=None, base_observation=None, learned_method=None)
            if mode == 'continue':
                chosen = body.get('base_candidate_id') or project['adopted_candidate_id'] or project['best_candidate_id']
                candidate = next((item for item in self._all_candidates(owner, project_id)
                                  if item['id'] == chosen and item['work_kind'] == 'reproduction'), None)
                require(candidate is not None, 'picture_learning_baseline_required', 409)
                require(self._has_picture(candidate), 'picture_learning_baseline_not_rendered', 409)
                frozen.update(base_candidate_id=chosen, base_source=deepcopy(candidate['source']),
                    base_observation=self._baseline_observation(candidate),
                    learned_method=deepcopy(candidate.get('method')))
            budget = self._budget(body, prior['budget'])
            self._refresh_remote_frozen(frozen, deadline_at=now + budget['max_seconds'],
                observation_scope='experiment-'+eid, allow_retained_clip=mode == 'continue')
            if self.protocol is protocol:
                self._refresh_still_frozen(frozen, eid, owner, now+budget['max_seconds'])
        run = (self._new_manual_transfer(owner, project_id, eid, body, now) if mode == 'transfer'
            else self._new_experiment(owner, project_id, eid, body['request_id'], mode, frozen, budget, now))
        if mode == 'continue' and candidate.get('resource_descriptor'):
            run['resource_baseline_descriptor'] = deepcopy(candidate['resource_descriptor'])
            run['resource_prior_review'] = deepcopy(candidate.get('review'))
        if retry:
            if prior.get('evaluation_recheck') is not None:
                run['evaluation_recheck'] = deepcopy(prior['evaluation_recheck'])
            if prior.get('source_recovery_evaluation_skill_binding') is not None:
                run['source_recovery_evaluation_skill_binding'] = deepcopy(prior['source_recovery_evaluation_skill_binding'])
                run['source_recovery'] = deepcopy(prior['source_recovery'])
            if prior.get('scene_space_render_budget') is not None:
                run['scene_space_render_budget'] = deepcopy(prior['scene_space_render_budget'])
                run['scene_space_model_receipts'] = deepcopy(prior.get('scene_space_model_receipts', []))
            run.update(round=prior['round'], work_kind=prior['work_kind'],
                       transfer_task=deepcopy(prior['transfer_task']),
                       transfer_status=prior['transfer_status'])
            if 'transfer_method' in prior:
                run['transfer_method'] = deepcopy(prior['transfer_method'])
            # Keep the actual comparison lineage without republishing every
            # old work as a candidate of the retry experiment.
            run['inherited_candidate_ids'] = list(dict.fromkeys(
                prior.get('inherited_candidate_ids', []) + [item['id'] for item in prior['candidates']
                    if (item['id'] != prior['active_candidate_id']
                        or prior['stage'] not in {'render', 'review', 'transfer_plan'})
                    and item.get('review') is not None]))
            run['best_candidate_id'] = prior['best_candidate_id']
            if prior['work_kind'] == 'transfer' and prior['stage'] == 'transfer_plan':
                run.update(stage='transfer_plan', active_candidate_id=prior['active_candidate_id'])
            original_operation = next((self.store.read('operations', owner, identity)
                for identity in reversed(prior['operation_ids'])
                if self.store.read('operations', owner, identity)['stage'] == prior['stage']
                and self.store.read('operations', owner, identity)['status'] != 'completed'), None)
            if original_operation is not None:
                require(digest(original_operation['input']) == original_operation['input_sha256'],
                        'picture_learning_retry_context_changed', 409)
                run['technical_retry_context'] = dict(source_experiment_id=prior['id'],
                    source_operation_id=original_operation['id'], stage=prior['stage'],
                    input=deepcopy(original_operation['input']),
                    input_sha256=original_operation['input_sha256'], consumed=False)
                if 'evaluation_skill_binding' in original_operation:
                    run['technical_retry_context']['evaluation_skill_binding']=deepcopy(
                        original_operation['evaluation_skill_binding'])
            # Restart the failed technical stage with its effective source and
            # frozen evidence. This is not a new artistic direction or a fresh
            # creator call when rendering/reviewing had already been reached.
            previous = next((item for item in prior['candidates']
                             if item['id'] == prior['active_candidate_id']), None)
            if previous is not None and prior['stage'] in {'render', 'review', 'transfer_plan'}:
                restored = deepcopy(previous)
                restored['retry_of_candidate_id'] = restored['id']
                restored['id'] = new_id()
                for artifact_kind, artifact in restored.get('artifacts', {}).items():
                    artifact['id'] = restored['id'] + '-' + artifact_kind
                run['candidates'].append(restored)
                run.update(active_candidate_id=restored['id'], stage=prior['stage'])
                if run['best_candidate_id'] == previous['id']:
                    run['best_candidate_id'] = restored['id']
            self._learning_restore_retry(prior, run)
            if prior.get('remote_observations'):
                run['remote_observations'] = deepcopy(prior['remote_observations'])
            if prior.get('remote_observation_pending'):
                run['remote_observation_pending'] = deepcopy(prior['remote_observation_pending'])
                run['remote_observation_pending']['operation_id'] = run['id'] + '-reference-' + str(
                    len(run.get('remote_observations', [])) + 1)
            self._restore_learning_resources(prior, run)
            if prior.get('learning_strategy') or prior.get('resource_plan'):
                run['stage'] = prior['stage']
            restore_repair = getattr(self, '_restore_render_repair', None)
            if restore_repair is not None:
                restore_repair(prior, run)
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = self.store.request(owner, kind, body['request_id'], body, db=db)
            current = self.store.read('projects', owner, project_id, db=db)
            latest = self.store.read('experiments', owner, current['latest_experiment_id'], db=db)
            require(existing is not None or latest['id'] == prior['id'] and latest['state'] in TERMINAL,
                    'picture_learning_experiment_active', 409)
            if not existing:
                self.store.put('experiments', run, db=db, insert=True)
                current.update(latest_experiment_id=eid, updated_at=now)
                self.store.put('projects', current, db=db)
                self.store.bind_request(owner, kind, body['request_id'], body, eid, db)
        return self.get(owner, project_id)

    experiment = next_experiment

    def pending(self, limit=100):
        require(type(limit) is int and 1 <= limit <= 1000)
        return self.store.pending_experiments(limit)

    def _save(self, run):
        run['updated_at'] = self.clock()
        return self.store.put('experiments', run)

    def _candidate(self, run):
        internal = self._learning_candidate(run)
        if internal is not None:
            return internal
        candidate = next((item for item in run['candidates']
                          if item['id'] == run['active_candidate_id']), None)
        if candidate is not None:
            return candidate
        # An explicit planner reads the selected historical output by identity;
        # it does not republish that work as a new candidate of this experiment.
        if (run['stage'] == 'transfer_plan'
                and run['active_candidate_id'] in run.get('inherited_candidate_ids', [])):
            return self._approved_transfer_candidate(run)
        raise ServiceError('picture_learning_candidate_missing', 409)

    def _frames(self, run, mode):
        context_candidates = self._context_candidates(run)
        frames = []
        if run['work_kind'] == 'reproduction':
            for index, ref in enumerate(run['frozen']['references']):
                if remote_reference(ref):
                    observed = run['frozen']['remote_reference_observations'][ref['id']]
                    frames += self._named_remote_frames(observed, prefix=f'reference-source-{index + 1}')
                    continue
                suffix = '.png' if ref['observed_mime_type'] == 'image/png' else '.jpg'
                frames.append(dict(frame_id=f'reference-{index + 1}', file_name=f'reference-{index + 1}{suffix}',
                    sha256=ref['observed_sha256'], purpose='reference'))
        if mode != 'create':
            candidate = self._candidate(run)
            frames.append(dict(frame_id='output-1', file_name='output-1' + candidate['observed_suffix'],
                sha256=candidate['observed_sha256'], purpose='output'))
            if run['work_kind'] == 'reproduction':
                previous = [item for item in context_candidates
                            if item['id'] != candidate['id'] and item['work_kind'] == 'reproduction'
                            and item.get('picture_sha256') and item.get('review')]
                if previous:
                    baseline = next((item for item in previous if item['id'] == run['best_candidate_id']), None)
                    baseline = baseline or max(previous, key=lambda item: item['review']['score'])
                    frames.append(dict(frame_id='baseline-1',
                        file_name='baseline-1' + baseline['observed_suffix'],
                        sha256=baseline['observed_sha256'], purpose='baseline'))
                elif run['frozen'].get('base_observation'):
                    baseline = run['frozen']['base_observation']
                    frames.append(dict(frame_id='baseline-1', file_name='baseline-1' + baseline['suffix'],
                                       sha256=baseline['sha256'], purpose='baseline'))
        elif run['work_kind'] == 'reproduction':
            # Creator sees its real previous output, not only reviewer prose.
            candidate = next((item for item in reversed(context_candidates)
                              if item.get('picture_sha256') and item['work_kind'] == 'reproduction'), None)
            if candidate:
                best = next((item for item in context_candidates if item['id'] == run['best_candidate_id']), None)
                best = best or candidate
                frames.append(dict(frame_id='baseline-1', file_name='baseline-1' + best['observed_suffix'],
                    sha256=best['observed_sha256'], purpose='baseline'))
                if candidate['id'] != best['id']:
                    frames.append(dict(frame_id='output-1', file_name='output-1' + candidate['observed_suffix'],
                        sha256=candidate['observed_sha256'], purpose='output'))
            elif run['frozen'].get('base_observation'):
                baseline = run['frozen']['base_observation']
                frames.append(dict(frame_id='baseline-1', file_name='baseline-1' + baseline['suffix'],
                                   sha256=baseline['sha256'], purpose='baseline'))
        return self._with_remote_supplemental_frames(run, frames)

    def _document(self, run, mode):
        frozen = run['frozen']
        transfer = run['work_kind'] == 'transfer'
        context_candidates = self._context_candidates(run)
        candidate = next((item for item in reversed(context_candidates)
                          if item.get('review') is not None and item['work_kind'] == 'reproduction'), None)
        best = next((item for item in context_candidates if item['id'] == run['best_candidate_id']), None)
        base = None if transfer else (best['source'] if best else candidate['source']
                                     if candidate else frozen['base_source'])
        method = run.get('transfer_method') if transfer else frozen.get('learned_method')
        approved_transfer = transfer and type(frozen.get('transfer_approval')) is dict
        planning = approved_transfer and mode == 'transfer_plan'
        goal = ('Design one changed-content validation of the selected user-approved work using '
                'its supplied self-contained method. Change geometry, layout or content meaningfully; '
                'do not reproduce the supplied work or claim the proposed test has run.' if planning
                else run['transfer_task']['goal'] if transfer else frozen['goal'])
        criteria = (['The proposed new content tests the approved technique under a substantive structural change.']
                    if planning else run['transfer_task']['criteria'] if transfer else frozen['criteria'])
        capabilities = frozen['runtime_capabilities']
        constraints = dict(width=frozen['width'], height=frozen['height'],
                           allowed_engines=capabilities.get('allowed_engines', ['html-svg', 'canvas']))
        if capabilities.get('execution_guidance') is not None:
            constraints['execution_guidance'] = deepcopy(capabilities['execution_guidance'])
        if capabilities.get('drawing_libraries'):
            from .ink_landscape_library import runtime_guidance
            constraints['drawing_libraries'] = deepcopy(capabilities['drawing_libraries'])
            constraints['drawing_library_api'] = runtime_guidance(
                constraints['drawing_libraries']['ink-landscape']['source_revision'])
        # Runtime capability metadata is supplied as data; no drawing recipe
        # is injected by the host in place of the creator's own implementation.
        if capabilities.get('runtime_identity') is not None:
            constraints['runtime_identity'] = capabilities['runtime_identity']
        constraints['transfer_policy'] = dict(mode='manual', automatic_transfer=False,
            approved=approved_transfer, approved_candidate_id=(frozen.get('transfer_approval') or {}).get('candidate_id'),
            instructions=(
                ['This changed-content validation was explicitly requested for the selected user-approved work.',
                 'For transfer_plan use only the approved output and supplied method to propose one new task. Do not create source.',
                 'For create use only the proposed new task and self-contained method; the original reference/source/layout are not available.']
                if approved_transfer else
                ['This experiment only learns and improves the reference reproduction.',
                 'In review return transfer_task=null. Do not plan, create, render or review changed-content work.',
                 'Scores, stopping recommendations and task proposals do not represent user approval. The user must select a rendered work and explicitly start validation later.']))
        assets = deepcopy(capabilities.get('assets', {}))
        document = dict(schema=self.protocol.INPUT_SCHEMA, mode=mode, project_id=run['project_id'],
            experiment_id=run['id'], work_kind=run['work_kind'], goal=goal,
            criteria=deepcopy(criteria), constraints=constraints,
            observation=dict(frames=self._frames(run, mode)), base_source=deepcopy(base),
            feedback='' if approved_transfer else frozen['feedback'],
            knowledge_snapshot=None if approved_transfer else deepcopy(frozen['knowledge_snapshot']),
            prior_review=None if approved_transfer else deepcopy(candidate['review'] if candidate else None),
            learned_method=deepcopy(method),
            knowledge_binding=deepcopy(frozen['library_binding']), assets=assets, frozen_at=run['created_at'],
            selection=dict(base_candidate_id=best['id'] if best else frozen.get('base_candidate_id'),
                           previous_review_candidate_id=candidate['id'] if candidate else None))
        document = self._scene_document(run, self._remote_document(run,
            self._learning_document(run, self._resource_document(run, document))))
        return self._classified_document(run, document) if self.protocol is protocol else document

    def _operation(self, run):
        if run['active_operation_id']:
            return self.store.read('operations', run['owner'], run['active_operation_id'])
        mode = 'create' if run['stage'] == 'author' else run['stage']
        retry_context = run.get('technical_retry_context')
        if retry_context and not retry_context['consumed'] and retry_context['stage'] == run['stage']:
            require(digest(retry_context['input']) == retry_context['input_sha256'],
                    'picture_learning_retry_context_changed', 409)
            document = deepcopy(retry_context['input'])
            document['experiment_id'] = run['id']
        else:
            document = self._document(run, mode if mode != 'render' else 'create')
            if run['stage'] == 'author':
                self._prepare_author_operation_input(document)
        self._operation_protocol(run, run['stage']).validate_input(document)
        identity = run['id'] + '-' + str(len(run['operation_ids']) + 1)
        operation = dict(id=identity, owner=run['owner'], experiment_id=run['id'], stage=run['stage'],
            status='reserved', input=document, input_sha256=digest(document), job_id=None,
            result=None, observation_receipt=None, created_at=self.clock())
        if run['stage'] in {'review','transfer_plan'} and self._classified_binding(run) is None:
            from .evaluation_skill_delivery import freeze_for_operation,submission_options
            if retry_context and not retry_context['consumed'] and retry_context['stage']==run['stage']:
                operation.update(submission_options(retry_context,skill_id=self.evaluation_skill_id))
            elif run.get('source_recovery_evaluation_skill_binding') is not None:
                operation.update(submission_options(dict(evaluation_skill_binding=
                    run['source_recovery_evaluation_skill_binding']),skill_id=self.evaluation_skill_id))
            else:
                operation['evaluation_skill_binding']=freeze_for_operation(self,run['owner'],identity,
                    self.evaluation_skill_id)
            if 'aesthetics' in operation.get('evaluation_skill_binding', {}):
                guide = document['constraints'].get('output_contract', {})
                if 'review_required' in guide:
                    guide['review_required']['aesthetics'] = 'Use the five dimensions and evidence rules in the review prompt.'
                    operation['input_sha256'] = digest(document)
                    self._operation_protocol(run, run['stage']).validate_input(document)
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self.store.put('operations', operation, db=db, insert=True)
            run['active_operation_id'] = identity
            run['operation_ids'].append(identity)
            self.store.put('experiments', run, db=db)
        return operation

    def _prepare_author_operation_input(self, document):
        document['source_handoff'] = SOURCE_HANDOFF

    def _finish_operation(self, run, operation, *, db=None):
        self.store.put('operations', operation, db=db)
        run['active_operation_id'] = None
        retry_context = run.get('technical_retry_context')
        if retry_context and retry_context['stage'] == operation['stage']:
            retry_context['consumed'] = True

    def _finish(self, run, reason, state='completed'):
        run.update(state=state, stop_reason=reason, stop_proven=True, active_operation_id=None)
        if run['transfer_status'] == 'pending':
            run['transfer_status'] = 'not_verified'
        return self._save(run)

    def _finish_agent_failure(self, run, operation, job):
        operation.update(status='failed', error='picture_learning_agent_' + job['state'])
        self._finish_operation(run, operation)
        run['error'] = dict(code=operation['error'])
        cause = job.get('error_code')
        if type(cause) is str and re.fullmatch(r'[a-z][a-z0-9_]{0,119}', cause):
            run['error']['cause'] = cause
        return self._finish(run, 'agent_failed', 'failed')

    def _agent(self, run, operation):
        if self._scene_block_diagnostic_model(run, operation):
            return
        scene_status = self._scene_run_status(run)
        if operation['stage'] == 'author' and scene_status is not None and not scene_status['can_start_render']:
            operation.update(status='cancelled', error='scene_space_render_budget_unavailable')
            self._finish_operation(run, operation)
            return self._finish(run, 'scene_space_render_budget_unavailable')
        gateway = self._classified_gateway(run, operation) or (self.author if operation['stage'] == 'author' else self.reviewer)
        active_protocol = self._operation_protocol(run, operation['stage'])
        document = operation['input']
        if operation['status'] == 'reserved':
            self._classified_preflight(run, operation, gateway)
            preflight = getattr(gateway, 'preflight', None)
            if callable(preflight):
                preflight(run['deadline_at'])
            refs = operation.get('input_refs')
            if refs is None:
                files = {active_protocol.INPUT_NAME: canonical_bytes(document)}
                files.update({frame['file_name']: self.store.read_blob(frame['sha256'])
                              for frame in document['observation']['frames']})
                from .native_sampling import sampling_service, prepare_input_frames, read_input_frames
                sampler = sampling_service(self)
                if operation.get('sampling_ref') is None:
                    reference, files = prepare_input_frames(sampler, run['owner'], operation['id'],
                        document, files, source=dict(project_id=run['project_id'], run_id=run['id'],
                            stage=operation['stage'], references=deepcopy(run['frozen'].get('references', [])),
                            reference_observation=deepcopy(run['frozen'].get('reference_observation')),
                            candidate_derivations=[dict(id=c['id'],
                                source_sha256=c.get('source_sha256'),
                                render_operation_id=c.get('render_operation_id'),
                                sampling_ref=deepcopy(c.get('sampling_ref')),
                                native_sampling_ref=deepcopy(c.get('native_sampling_ref')),
                                observation_derivation=deepcopy(c.get('observation_derivation')),
                                observation=deepcopy(c.get('observation')))
                                for c in self._context_candidates(run)]), deadline_at=run['deadline_at'])
                    if reference is not None:
                        operation['sampling_ref'] = reference
                        self.store.put('operations', operation)
                elif sampler is not None:
                    files = read_input_frames(sampler, run['owner'], operation['sampling_ref'], document, files,
                        expected_operation_id=operation['id'])
                refs = gateway.upload(document, files)
                operation['input_refs'] = deepcopy(refs)
                self.store.put('operations', operation)
            from .evaluation_skill_delivery import submission_options
            admit = gateway.prepare_submission(operation['id'], document, run['deadline_at'], refs,
                **self._classified_submission_options(run, operation),
                **submission_options(operation,skill_id=self.evaluation_skill_id))
            if not self.store.claim(run['owner'], operation['id'], now=self.clock()):
                return
            operation['status'] = 'claimed'
            # Claim committed before this one paid submission. An exception
            # keeps this original operation for lookup, never a second POST.
            try:
                job = admit()
            except Exception:
                run['state'] = 'submission_unknown'
                return
            operation.update(status='submitted', job_id=job['job_id'])
            self.store.put('operations', operation)
            return
        if operation.get('job_id'):
            job = gateway.poll(operation['job_id'])
        else:
            try:
                job = gateway.lookup(operation['id'])
            except ServiceError as error:
                if error.status == 404:
                    run['state'] = 'submission_unknown'
                    return
                raise
            if job is None:
                run['state'] = 'submission_unknown'
                return
            operation.update(status='submitted', job_id=job['job_id'])
            self.store.put('operations', operation)
        if _agent_never_started(job):
            operation['not_started'] = True
            return self._finish_agent_failure(run, operation, job)
        self._classified_job_limits(run, operation, job)
        if job['state'] in REMOTE_ACTIVE:
            return
        if job.get('stop_proven') is not True:
            run['state'] = 'submission_unknown'
            return
        self._scene_model_usage(run, operation, job)
        if job['state'] != 'completed':
            return self._finish_agent_failure(run, operation, job)
        try:
            result = gateway.collect(job['job_id'], operation['input_sha256'], document)
            active_protocol.validate_result(result, operation['input_sha256'], document)
            if 'evaluation_skill_binding' in operation:
                from agent_service.evaluation_skills import check_review_contract
                check_review_contract(result, operation['evaluation_skill_binding'])
            if run.get('evaluation_recheck') is not None:
                require(result.get('observation_request') is None,
                    'learning_recheck_new_observation_forbidden', 409)
            if operation['stage'] == 'author':
                self._validate_scene_author(run, document, result)
            receipt = gateway.model_frame_receipt(job['job_id'])
            expected = {frame['sha256'] for frame in document['observation']['frames']}
            observed = {row.get('sha256') for row in receipt.get('images', [])
                        if row.get('model_request_completed') is True}
            require(expected <= observed, 'picture_learning_frame_transport_incomplete', 409)
            from .native_sampling import sampling_service, verify_input_delivery
            sampler = sampling_service(self)
            if sampler is not None and operation.get('sampling_ref') is not None:
                files = {frame['file_name']: self.store.read_blob(frame['sha256'])
                         for frame in document['observation']['frames']}
                operation['sampling_delivery'] = verify_input_delivery(sampler, document, files, receipt)
            self._classified_result(run, operation, result, receipt)
        except ServiceError as error:
            if error.status >= 500:
                raise
            operation.update(status='failed', error=error.code)
            self._finish_operation(run, operation)
            run['error'] = dict(code=error.code, **_safe_error_details(error))
            self._finish(run, 'invalid_result', 'failed')
            return
        operation.update(status='completed', result=result, observation_receipt=receipt)
        self._finish_operation(run, operation)
        if self._complete_recheck(run, operation, result):
            return
        if self._queue_remote_observation(run, operation, result):
            return
        resource_proposed = (self._adopt_resource_proposal(run, operation, result)
            if operation['stage'] == 'author' else False)
        if operation['stage'] == 'author':
            require(run['frozen'].get('capability_selection', {}).get('creation') != ['manim']
                or resource_proposed or run.get('resource_ready'),
                'picture_learning_manim_resource_required', 409)
        if self._learning_consume_agent_result(run, operation, result):
            return
        if resource_proposed:
            run['stage'] = 'learning_resources'
            return
        if operation['stage'] == 'author':
            self._accept_learning_author(run, operation, result)
        elif operation['stage'] == 'review':
            candidate = self._candidate(run)
            candidate.update(review=deepcopy(result['review']), status='reviewed',
                             review_operation_id=operation['id'])
            if run['work_kind'] == 'transfer':
                run['transfer_status'] = 'reviewed'
                self._finish(run, 'learning_complete')
                return
            self._select_best(run)
            review = result['review']
            if candidate.get('review_decision', {}).get('passed') is True:
                run['reproduction_stop_reason'] = 'classified_required_criteria_satisfied'
                run['transfer_status'] = 'awaiting_approval'
                self._finish(run, 'reproduction_complete')
                return
            previous = [item['review']['score'] for item in self._context_candidates(run)[:-1]
                        if item['work_kind'] == 'reproduction' and item.get('review')]
            no_progress = len(previous) >= 2 and review['score'] <= max(previous[-2:])
            if (run['round'] < run['budget']['max_rounds'] and not review['stop_recommended']
                    and not no_progress and run['deadline_at'] - self.clock() >= 90):
                run.update(stage='author', round=run['round'] + 1)
                best = next((item for item in self._context_candidates(run)
                    if item['id'] == run['best_candidate_id']), candidate)
                self._next_learning_resource_cycle(run, best)
            else:
                run['reproduction_stop_reason'] = ('no_progress' if no_progress else
                    'review_recommends_stop' if review['stop_recommended'] else 'round_budget_reached')
                # Only a separate user-approved experiment can pay for a
                # changed-content plan or work. Reviewer proposals never opt in.
                run['transfer_status'] = 'awaiting_approval'
                self._finish(run, 'reproduction_complete')
        else:
            self._begin_transfer(run, result['transfer_task'])

    def _accept_learning_author(self, run, operation, result):
        """Accept a validated author result through the current source gate."""
        source = result['source']
        self._validate_learning_source(run, source)
        candidate = dict(id=new_id(), work_kind=run['work_kind'], role=run['work_kind'],
            round=run['round'], source=source, source_sha256=source['source_sha256'],
            method=deepcopy(result.get('method')), review=None, status='authored',
            created_at=self.clock(), author_operation_id=operation['id'])
        if 'sound_events' in result:
            candidate['sound_events'] = deepcopy(result['sound_events'])
        if run.get('resource_ready'):
            candidate['resource_descriptor'] = deepcopy(run['resource_context']['generated_resources'][0])
            candidate['resource_plan'] = deepcopy(run['resource_plan'])
        candidate['artifacts'] = {'source': dict(id=candidate['id'] + '-source',
            sha256=self.store.blob(canonical_bytes(source)), mime_type='application/json')}
        self._prepare_scene_candidate(run, operation, candidate)
        run['candidates'].append(candidate)
        run.update(active_candidate_id=candidate['id'], stage='render')
        return candidate

    def _select_best(self, run):
        candidates = [item for item in self._context_candidates(run) if item['work_kind'] == 'reproduction'
                      and item.get('review') is not None and self._has_picture(item)]
        if not candidates:
            return
        classified = self._classified_binding(run) is not None
        if classified:
            # A high diagnostic score cannot displace an output that actually
            # satisfies every frozen required criterion.
            candidates = [item for item in candidates if item.get('review_decision', {}).get('passed') is True] or candidates
        # Prefer an actual side-by-side judgement when supplied; scores remain
        # an internal fallback and never confer developer artistic approval.
        latest = candidates[-1]
        previous_best = next((item for item in candidates
                              if item['id'] == run.get('best_candidate_id')), None)
        preference = latest['review'].get('preferred')
        if previous_best is not None and preference == 'baseline':
            best = previous_best
        elif preference == 'output':
            best = latest
        else:
            best = max(candidates, key=lambda item: (item['review']['score'], -item['round']))
        run['best_candidate_id'] = best['id']
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            project = self.store.read('projects', run['owner'], run['project_id'], db=db)
            existing = next((item for item in self._all_candidates(run['owner'], run['project_id'])
                             if item['id'] == project['best_candidate_id']), None)
            baseline_matches_existing = (existing is not None and
                (existing['id'] == run['frozen'].get('base_candidate_id')
                 or existing['id'] in {item['id'] for item in candidates[:-1]}))
            keep_baseline = baseline_matches_existing and preference == 'baseline'
            choose_output = baseline_matches_existing and preference == 'output' and best['id'] == latest['id']
            best_passed = best.get('review_decision', {}).get('passed') is True
            existing_passed = existing is not None and existing.get('review_decision', {}).get('passed') is True
            gate_upgrade = classified and best_passed and not existing_passed
            gate_downgrade = classified and existing_passed and not best_passed
            if not keep_baseline and not gate_downgrade and (existing is None or choose_output or gate_upgrade
                    or best['review']['score'] > existing.get('review', {}).get('score', -1)):
                project['best_candidate_id'] = best['id']
            project['updated_at'] = self.clock()
            self.store.put('projects', project, db=db)

    def _begin_transfer(self, run, task):
        self._approved_transfer_candidate(run)
        if task is None:
            run['transfer_status'] = 'no_task'
            return self._finish(run, 'reproduction_complete')
        best = next((item for item in self._context_candidates(run) if item['id'] == run['best_candidate_id']), None)
        run['transfer_task'] = deepcopy(task)
        if run['deadline_at'] - self.clock() < 90 or best is None or best.get('method') is None:
            return self._finish(run, 'budget_exhausted' if run['deadline_at'] - self.clock() < 90
                                else 'method_not_available_for_transfer')
        run.update(work_kind='transfer', stage='author', transfer_status='running',
                   transfer_method=self._manual_transfer_method(best['method']))
        self._next_learning_resource_cycle(run, transfer=True)

    def _render(self, run, operation):
        candidate = self._candidate(run)
        elapsed = None
        if operation['status'] == 'reserved':
            started = time.monotonic()
            previous_prepare = operation.get('scene_space_preflight', {}).get('measured_prepare_seconds', 0)
            options = self._scene_render_options(run, operation, candidate)
            render_deadline = self._scene_admit_render(run, operation, candidate, options)
            try:
                options, render_deadline = self._scene_prepare_render(run, operation, candidate,
                    options, render_deadline, started=started)
            except Exception as error:
                failure = error if isinstance(error, ServiceError) else ServiceError('scene_space_learning_prepare_failed', 503)
                return self._scene_reject_preflight(run, operation, candidate, failure,
                    elapsed=max(0, time.monotonic() - started) + previous_prepare)
            if not self.store.claim(run['owner'], operation['id'], now=self.clock()):
                return
            operation['status'] = 'claimed'
            try:
                result = self.renderer.render(operation['id'], candidate['source'], operation['input'],
                                              deadline_at=render_deadline, **options)
            except ServiceError as error:
                if options and getattr(error, 'not_dispatched', False) is True and getattr(error, 'stop_proven', False) is True:
                    return self._scene_reject_preflight(run, operation, candidate, error,
                        elapsed=max(0, time.monotonic() - started) + previous_prepare)
                raise
            elapsed = max(0, time.monotonic() - started) + previous_prepare
        else:
            recover = getattr(self.renderer, 'recover', None) or self.renderer.lookup
            result = recover(operation['id'])
        self._scene_finish_render(run, operation, candidate, result, elapsed=elapsed)
        if not result or result.get('status') == 'unknown' or result.get('stop_proven') is not True:
            run['state'] = 'submission_unknown'
            return
        if result.get('status') != 'rendered' or result.get('technical_passed') is not True:
            operation.update(status='failed', result=result)
            self._finish_operation(run, operation)
            run['error'] = dict(code='picture_learning_render_failed')
            self._finish(run, 'render_failed', 'failed')
            return
        self._record_picture_render(run, operation, candidate, result)

    def _record_picture_render(self, run, operation, candidate, result, *, prepare_review=True):
        raw = Path(result['picture_path']).read_bytes()
        require(hashlib.sha256(raw).hexdigest() == result['sha256'],
                'picture_learning_render_changed', 409)
        width, height = _image(raw, 'image/png')
        require((width, height) == (run['frozen']['width'], run['frozen']['height'])
                == (result['width'], result['height']), 'picture_learning_render_dimensions_changed', 409)
        sha = self.store.blob(raw)
        try:
            retained=self._retain_classified_still(run,operation,candidate,raw)
            sampling_ref = None
            if prepare_review:
                observed_sha,observed_mime,sampling_ref=self._sample_still(run['owner'],operation['id'],
                    raw,'image/png',retained=retained,deadline_at=run['deadline_at'],
                    source=dict(origin='native_renderer_png',render_operation_id=operation['id'],
                        source_sha256=candidate.get('source_sha256'),
                        render_evidence_sha256=result.get('evidence_sha256')))
            else:
                # Retain evidence after the run closes without starting observation preparation.
                observed_sha, observed_mime = retained or self._vision_copy(raw, 'image/png')
        except ServiceError as error:
            self._classified_stopped_capture_failure(run, operation, result, error)
            raise
        artifacts = deepcopy(candidate.get('artifacts', {}))
        for kind, content, mime in (
            ('picture', raw, 'image/png'),
            ('source', canonical_bytes(candidate['source']), 'application/json'),
            ('receipt', Path(result['receipt_path']).read_bytes(), 'application/json')):
            artifact_id = candidate['id'] + '-' + kind
            artifacts[kind] = dict(id=artifact_id, sha256=self.store.blob(content), mime_type=mime)
        candidate.update(picture_sha256=sha, width=result['width'], height=result['height'],
            observed_sha256=observed_sha, observed_suffix='.png' if observed_mime == 'image/png' else '.jpg',
            artifacts=artifacts, status='rendered', render_operation_id=operation['id'],
            observation_derivation=dict(original_sha256=sha, observed_sha256=observed_sha,
                original_preserved=True, scope='static_only'))
        if sampling_ref is not None:candidate['sampling_ref']=sampling_ref
        operation.update(status='completed', result={key: value for key, value in result.items()
                                                     if not key.endswith('_path')})
        self._finish_operation(run, operation)
        if self._scene_complete_diagnostic(run, operation, candidate):
            return
        run['stage'] = 'review'

    def _recover_render(self, operation):
        recover = getattr(self.renderer, 'recover', None) or self.renderer.lookup
        return recover(operation['id'])

    def _stop_or_expire(self, run):
        self._cancel_remote_observation(run)
        if run['stage'] == 'learning_resources':
            if not self._advance_learning_resources(run, cancelled=True):
                return self._save(run)
        operation = (self.store.read('operations', run['owner'], run['active_operation_id'])
                     if run['active_operation_id'] else None)
        if operation and operation['status'] == 'reserved':
            if operation['stage'] == 'render' and run.get('scene_space_render_budget') is not None:
                measured = operation.get('scene_space_preflight', {}).get('measured_prepare_seconds')
                self._scene_finish_render(run, operation, self._candidate(run),
                    dict(status='failed', stop_proven=True, not_dispatched=True), elapsed=measured)
            operation['status'] = 'cancelled'
            self._finish_operation(run, operation)
        if operation and operation['status'] not in {'reserved', 'completed', 'failed', 'cancelled'}:
            if operation['stage'] == 'render':
                result = self._recover_render(operation)
                if not result or result.get('stop_proven') is not True:
                    run['state'] = 'stopping' if run['stop_requested'] else 'submission_unknown'
                    return self._save(run)
                # Keep an already completed picture even when the next review
                # cannot start. It remains visibly unreviewed.
                if result.get('status') == 'rendered':
                    if result.get('picture_path') and result.get('technical_passed') is True:
                        candidate = self._candidate(run)
                        self._scene_finish_render(run, operation, candidate, result)
                        self._record_picture_render(run, operation, candidate, result, prepare_review=False)
                    else:
                        self._render(run, operation)
                else:
                    self._scene_finish_render(run, operation, self._candidate(run), result)
                    operation.update(status='failed', result=result)
                    self._finish_operation(run, operation)
            else:
                gateway = self._classified_gateway(run, operation) or (
                    self.author if operation['stage'] == 'author' else self.reviewer)
                try:
                    job = gateway.poll(operation['job_id']) if operation.get('job_id') else gateway.lookup(operation['id'])
                except ServiceError as error:
                    if error.status >= 500 or error.status == 404:
                        run['state'] = 'stopping' if run['stop_requested'] else 'submission_unknown'
                        return self._save(run)
                    raise
                if not job:
                    return self._save(run)
                if job.get('state') in REMOTE_ACTIVE:
                    gateway.cancel(job['job_id'])
                    return self._save(run)
                if _agent_never_started(job):
                    operation.update(job_id=job['job_id'], not_started=True)
                    if not run['stop_requested']:
                        return self._finish_agent_failure(run, operation, job)
                elif job.get('stop_proven') is not True:
                    return self._save(run)
                if job.get('state') == 'completed':
                    # Read-only collection keeps work already paid for and
                    # finished. It cannot start the next render/Agent task.
                    operation['job_id'] = job['job_id']
                    self._agent(run, operation)
                else:
                    self._scene_model_usage(run, operation, job)
                    operation.update(status='cancelled', job_id=job['job_id'])
                    self._finish_operation(run, operation)
        self._cancel_remote_observation(run)
        return self._finish(run, 'developer_stopped' if run['stop_requested'] else 'budget_exhausted',
                            'cancelled' if run['stop_requested'] else 'completed')

    def advance(self, owner, experiment_id):
        run = self.store.read('experiments', owner, experiment_id)
        if run['state'] in TERMINAL:
            return self.get(owner, run['project_id'])
        lock = self.root / 'locks' / (run['id'] + '.lock')
        with _run_lock(lock) as acquired:
            if not acquired:
                return self.get(owner, run['project_id'])
            run = self.store.read('experiments', owner, experiment_id)
            if run['state'] in TERMINAL:
                return self.get(owner, run['project_id'])
            try:
                if run['stop_requested'] or self.clock() >= run['deadline_at']:
                    self._stop_or_expire(run)
                else:
                    run.update(state='running', error=None)
                    if run['work_kind'] == 'transfer' or run['stage'] == 'transfer_plan':
                        self._approved_transfer_candidate(run)
                    retry = run.get('resource_retry_pending')
                    if retry:
                        previous = self.store.read('experiments', owner, retry)
                        self.resource_stage.restore_retry(owner, run, run['resource_plan'],
                            previous, previous['resource_plan'])
                        run.pop('resource_retry_pending', None)
                    if self._resume_remote_observation(run):
                        pass
                    elif run['stage'] == 'learning_resources':
                        self._advance_learning_resources(run)
                    elif self._learning_resume_completed_author(run):
                        pass
                    else:
                        operation = self._operation(run)
                        if run['stage'] == 'render':
                            self._render(run, operation)
                        else:
                            self._agent(run, operation)
                    self._save(run)
            except ServiceError as error:
                run['error'] = dict(code=error.code, **_safe_error_details(error))
                active = (self.store.read('operations', owner, run['active_operation_id'])
                          if run['active_operation_id'] else None)
                if run['state'] in TERMINAL:
                    self._save(run)
                elif active and active['status'] not in {'reserved', 'completed', 'failed', 'cancelled'}:
                    # A definitive invalid result can finish only after the
                    # original attempt is actually stopped; otherwise reconcile.
                    run['state'] = 'submission_unknown'
                    self._save(run)
                elif error.status >= 500:
                    self._save(run)
                else:
                    self._finish(run, 'invalid_input_or_result', 'failed')
            except Exception:
                run.update(state='submission_unknown', error=dict(code='picture_learning_execution_unknown'))
                self._save(run)
        return self.get(owner, run['project_id'])

    def stop(self, owner, project_id):
        project = self.store.read('projects', owner, project_id)
        self.store.stop(owner, project['latest_experiment_id'])
        return self.get(owner, project_id)

    cancel = stop

    @staticmethod
    def _has_picture(candidate):
        return (bool(candidate.get('picture_sha256')) and bool(candidate.get('observed_sha256'))
                and candidate.get('observed_suffix') in {'.png', '.jpg'}
                and type(candidate.get('artifacts')) is dict
                and type(candidate['artifacts'].get('picture')) is dict
                and bool(candidate['artifacts']['picture'].get('id'))
                and candidate['artifacts']['picture'].get('sha256') == candidate['picture_sha256'])

    def adopt(self, owner, project_id, body):
        require(type(body) is dict and set(body) == {'candidate_id'})
        candidate = next((item for item in self._all_candidates(owner, project_id)
                          if item['id'] == body['candidate_id']
                          and item['work_kind'] == 'reproduction'), None)
        require(candidate is not None, 'picture_learning_candidate_not_found', 404)
        require(self._has_picture(candidate), 'picture_learning_candidate_not_rendered', 409)
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            project = self.store.read('projects', owner, project_id, db=db)
            latest = self.store.read('experiments', owner, project['latest_experiment_id'], db=db)
            require(latest['state'] in TERMINAL, 'picture_learning_experiment_active', 409)
            project.update(adopted_candidate_id=candidate['id'], updated_at=self.clock())
            self.store.put('projects', project, db=db)
        return self.get(owner, project_id)

    def _candidate_public(self, project_id, candidate):
        result = {key: deepcopy(value) for key, value in candidate.items()
                  if key not in {'source', 'observed_sha256', 'observed_suffix'}}
        result['engine'] = candidate['source']['engine']
        for kind, row in result.get('artifacts', {}).items():
            url = self.prefix + '/projects/' + project_id + '/artifacts/' + row['id']
            row['url'] = url
            result[kind + '_url'] = url
        return result

    def _run_public(self, run):
        result = {key: deepcopy(value) for key, value in run.items()
                  if key not in {'owner', 'frozen', 'candidates', 'operation_ids', 'transfer_method',
                                 'technical_retry_context', 'internal_attempts', 'learning_strategy',
                                 'resource_context', 'resource_draft_source', 'resource_baseline_descriptor'}}
        result['learning_progress'] = self._learning_progress(run)
        if run.get('scene_space_render_budget') is not None:
            result['scene_space_render_status'] = self._scene_run_status(run)
            result['scene_space_model_usage'] = self._scene_model_status(run)
        result['internal_attempts'] = [self._candidate_public(run['project_id'], item)
                                      for item in run.get('internal_attempts', [])]
        if run.get('resource_plan') and self.resource_stage is not None:
            result['resource_progress'] = self.resource_stage.view(run['owner'], run)
        result['frozen'] = {key: deepcopy(value) for key, value in run['frozen'].items()
                            if key not in {'knowledge_snapshot', 'base_source', 'references'}}
        result['candidates'] = [self._candidate_public(run['project_id'], item) for item in run['candidates']]
        result['operations'] = [{key: op.get(key) for key in ('id', 'stage', 'status', 'job_id', 'input_sha256')}
            for identity in run['operation_ids']
            for op in [self.store.read('operations', run['owner'], identity)]]
        return result

    def get(self, owner, project_id):
        project = self.store.read('projects', owner, project_id)
        runs = list(reversed(self.store.list('experiments', owner, project_id=project_id)))
        latest = next(run for run in runs if run['id'] == project['latest_experiment_id'])
        result = {key: deepcopy(value) for key, value in project.items() if key != 'owner'}
        result.update(schema='video.picture-learning-project.v1',
            references=[self._reference_public(self._reference(owner, identity))
                        for identity in project['reference_ids']],
            experiments=[self._run_public(run) for run in runs],
            candidates=[self._candidate_public(project_id, item) for run in runs for item in run['candidates']],
            state=latest['state'], stage=latest['stage'],
            latest_experiment_request_id=latest['request_id'],
            verification_scope='static_only', published=False)
        bridge = getattr(self, 'animation_bridge', None)
        if bridge is not None:
            result['animation_links'] = bridge.links(owner, project_id)
        return self._project_remote_references(result, latest)

    def _catalogue_project(self, db, owner, project):
        from .learning_catalog_page import project_preview
        latest = db.execute(
            "SELECT json_extract(document,'$.state'), json_extract(document,'$.request_id') "
            "FROM picture_experiments WHERE owner=? AND id=? AND project_id=?",
            (owner, project['latest_experiment_id'], project['id'])).fetchone()
        require(latest is not None, 'picture_learning_record_changed', 409)
        count = db.execute('SELECT count(*) FROM picture_experiments WHERE owner=? AND project_id=?',
                           (owner, project['id'])).fetchone()[0]
        chosen = project['adopted_candidate_id'] or project['best_candidate_id']
        preview = project_preview(db, 'picture', owner, project['id'], chosen, 'picture_sha256')
        reference = self.store.read('references', owner, project['reference_ids'][0], db=db)
        row = {key: value for key, value in project.items() if key != 'owner'}
        row.update(state=latest[0], experiments_count=count, latest_experiment_request_id=latest[1],
            reference_url=None if remote_reference(reference) else
                PREFIX + '/references/' + reference['id'] + '/media',
            preview_url=PREFIX + '/projects/' + project['id'] + '/artifacts/' + preview['artifact_id']
                if preview else None)
        return row

    def catalogue(self, owner, *, view='projects', limit=15, offset=0, q='',
                  project_id=None, reference_id=None, request_id=None):
        from .learning_catalog_page import (
            catalogue_request, catalogue_text, page_rows, register_catalogue_search, validate_catalogue_page,
        )
        owner_id(owner)
        validate_catalogue_page(limit, offset, q)
        require(view in ('projects', 'references'), 'learning_catalogue_query_invalid')
        table = 'picture_projects' if view == 'projects' else 'picture_references'
        needle = catalogue_text(q)
        query = f'SELECT rowid, document FROM {table} WHERE owner=?'
        params = (owner,)
        if needle:
            expressions = ("'$.title'", "'$.goal'") if view == 'projects' else ("'$.file_name'", "'$.source_url'")
            query += ' AND (' + ' OR '.join(
                f'instr(catalogue_text(json_extract(document,{field})),?)>0' for field in expressions) + ')'
            params += (needle,) * len(expressions)
        with self.store.db() as db:
            db.execute('BEGIN')
            register_catalogue_search(db)
            records, total = page_rows(db, query, params, limit=limit, offset=offset, order='rowid DESC')
            projects = [self._catalogue_project(db, owner, self.store.decode(row)) for row in records] if view == 'projects' else []
            references = [self._reference_public(self.store.decode(row)) for row in records] if view == 'references' else []
            counts = {name: db.execute(f'SELECT count(*) FROM picture_{name} WHERE owner=?', (owner,)).fetchone()[0]
                      for name in ('projects', 'references')}
            active_count = db.execute(
                f'SELECT count(*) FROM picture_experiments WHERE owner=? AND {UNFINISHED_SQL}',
                (owner,)).fetchone()[0]
            receipt = catalogue_request(db, 'picture', owner, request_id)
            lookup = {key: receipt[key] for key in ('request_id',) if key in receipt}
            for name, identity in (('project', receipt.get('project_id') or project_id),
                                   ('reference', receipt.get('reference_id') or reference_id)):
                if not identity:
                    continue
                stored = db.execute(f'SELECT document FROM picture_{name}s WHERE owner=? AND id=?',
                                    (owner, identity)).fetchone()
                if stored is not None:
                    document = self.store.decode(stored)
                    lookup[name] = (self._catalogue_project(db, owner, document) if name == 'project'
                                    else self._reference_public(document))
        return dict(schema='video.picture-learning-catalog.v1', enabled=self._enabled(),
            owner_key=hashlib.sha256(owner.encode('utf-8')).hexdigest(),
            availability=dict(enabled=self._enabled(), reason=None if self._enabled() else '图片创作执行器尚未配置'),
            projects=projects, limits=dict(reference_bytes=MAX_UPLOAD, reference_count=4,
                max_rounds=8, max_seconds=3600, max_width=1920, max_height=1080,
                remote_reference_duration_seconds=MAX_SOURCE_SECONDS,
                supplemental_observation_requests=4, supplemental_observation_frames=32),
            references=references, pagination=dict(offset=offset, limit=limit, total=total),
            counts=counts, active_count=active_count, lookup=lookup,
            runtime_capabilities=self._runtime_capabilities(), capabilities=dict(self._capabilities_public(),
                remote_video_reference=True, on_demand_reference_observation=True),
            verification_scope='static_only')

    catalog = catalogue

    def artifact(self, owner, project_id, artifact_id):
        self.store.read('projects', owner, project_id)
        identifier(artifact_id)
        evidence = self._reference_evidence_artifact(owner, project_id, artifact_id)
        if evidence is not None:
            return evidence
        all_works = self._all_candidates(owner, project_id) + [item
            for run in self.store.list('experiments', owner, project_id=project_id)
            for item in run.get('internal_attempts', [])]
        for candidate in all_works:
            for row in candidate.get('artifacts', {}).values():
                if row['id'] == artifact_id:
                    self.store.read_blob(row['sha256'])
                    return self.store.blob_path(row['sha256']), row['mime_type']
        raise ServiceError('picture_learning_artifact_not_found', 404)

    def inspect(self, owner, project_id, experiment_id):
        self.store.read('projects', owner, project_id)
        run = self.store.read('experiments', owner, experiment_id)
        require(run['project_id'] == project_id, 'picture_learning_not_found', 404)
        return dict(schema='video.picture-learning-input-inspection.v1', experiment_id=run['id'],
            frozen=deepcopy(run['frozen']), frozen_sha256=run['frozen_sha256'],
            operations=[self.store.read('operations', owner, identity) for identity in run['operation_ids']],
            scope='frozen_business_inputs_not_system_prompt',
            model_understanding_verified=False)

    def capture_wikiskill_records(self, owner):
        """Read a consistent picture fact snapshot for an explicit release.

        This contains source/method and actual stored comparison receipts;
        no new creative execution, visual approval or publication occurs.
        """
        records = []

        def add(identity, kind, content):
            content = deepcopy(content)
            records.append(dict(record_id=identity, kind=kind, content=content, sha256=digest(content)))

        owner_id(owner)
        with self.store.db() as db:
            # One connection/transaction gives publication a stable cut across
            # project, run and operation documents while workers may continue.
            db.execute('BEGIN')
            for row in db.execute('SELECT document FROM picture_projects WHERE owner=? ORDER BY id', (owner,)):
                project = json.loads(row['document'])
                add('picture-project:' + project['id'], 'picture_project',
                    dict(project, verification_scope='static_only',
                         artistic_acceptance='developer_adoption_is_not_global_validation'))
            for row in db.execute('SELECT document FROM picture_experiments WHERE owner=? ORDER BY id', (owner,)):
                run = json.loads(row['document'])
                add('picture-experiment:' + run['id'], 'picture_experiment',
                    {key: deepcopy(value) for key, value in run.items()
                     if key not in {'candidates', 'operation_ids'}} | {
                        'verification_scope': 'static_only',
                        'motion_verified': False, 'audio_verified': False})
                for candidate in run['candidates']:
                    add('picture-work:' + candidate['id'], 'picture_work',
                        dict(candidate, project_id=run['project_id'], experiment_id=run['id'],
                             verification_scope='static_only', motion_verified=False, audio_verified=False,
                             model_opinion_is_developer_acceptance=False))
                    from .rendering_method_description import describe_rendering_method
                    description = describe_rendering_method(candidate,
                        goal=run['frozen'].get('goal'), criteria=run['frozen'].get('criteria', []),
                        evidence_scope='static_only')
                    if description is not None:
                        add('picture-rendering-method:' + candidate['id'], 'picture_rendering_method', description)
            for row in db.execute('SELECT document FROM picture_operations WHERE owner=? ORDER BY id', (owner,)):
                op = json.loads(row['document'])
                identity = 'picture-operation:' + op['id']
                add(identity, 'picture_operation', {key: value for key, value in op.items()
                                                     if key not in {'input', 'result'}})
                add(identity + ':input', 'picture_operation_input', op['input'])
                if op.get('result') is not None:
                    add(identity + ':result', 'picture_operation_result', op['result'])
        return sorted(records, key=lambda row: row['record_id'])
