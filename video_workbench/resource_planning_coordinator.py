"""One durable resource-planner child before the existing overall confirmation.

The old joint-plan-v1 result remains untouched. This coordinator attaches a
separate verified candidate sidecar and never produces media or publishes Skill.
"""
from copy import deepcopy
import time

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_resource_plan import PROFILE
from agent_service.profiles.video_resource_plan_contract import require
from .mixed_rendering import resource_contract
from .joint_plan_store import ACTIVE, TERMINAL, OUTPUT_RESERVE_BYTES, _json, _size
from .agent import _uuid, _sha, _finite_number


IMAGE_SELECTION_TIMEOUT = 120


def validate_input(document):
    return resource_contract(document).validate_input(document)


def validate_result(result, checksum, document):
    return resource_contract(document).validate_result(result, checksum, document)


def stage_profile(stage):
    document = stage.get('document')
    if document is None:
        return stage.get('profile', PROFILE)
    return 'video.resource-plan.v2' if document.get('schema_version') == 'video-resource-plan-input.v2' else PROFILE


def stopped(job, profile=PROFILE, profile_revision='1'):
    attempt, proof, pins = (job.get(key) for key in ('attempt', 'stop_proof', 'pins'))
    return (job.get('stop_proven') is True and type(attempt) is dict and _uuid(attempt.get('attempt_id'))
        and type(attempt.get('fence')) is int and attempt['fence'] >= 1
        and type(pins) is dict and pins.get('profile') == profile and pins.get('profile_revision') == profile_revision
        and type(proof) is dict and proof.get('stop_proven') is True
        and proof.get('attempt_id') == attempt['attempt_id'] and type(proof.get('fence')) is int
        and proof['fence'] == attempt['fence']
        and _sha(proof.get('request_sha256')) and _sha(proof.get('result_sha256'))
        and type(proof.get('resource_ids')) is list and 1 <= len(proof['resource_ids']) <= 64
        and all(type(value) is str and 1 <= len(value) <= 200
            and not any(ord(char) < 32 or ord(char) == 127 for char in value) for value in proof['resource_ids'])
        and len(set(proof['resource_ids'])) == len(proof['resource_ids'])
        and _finite_number(proof.get('observed_at')) and proof['observed_at'] > 0)


def image_shots(version):
    """Only offer placements from a validated staged mapping on the HyperFrames route."""
    staged = version.get('staged_adaptation') or {}
    mapping = staged.get('mapping') or {}
    rows = mapping.get('scenes') or []
    result = version.get('result') or {}
    if (not rows or mapping.get('status') != 'ready'
            or not all(scene.get('rendering_choices') for scene in result.get('scenes', []))
            or [row.get('scene_segment_id') for row in rows]
                != [s.get('segment_id') for s in result.get('scenes', [])]):
        return []
    direction = version.get('direction')
    if direction is not None:
        # Direction is compiled in scene order. Only character/guide scenes
        # conflict with prefabs in the mandatory character preview.
        tracks = direction.get('plan', {}).get('scenes', [])
        if (direction.get('sha256') != digest({k: v for k, v in direction.items() if k != 'sha256'})
                or len(tracks) != len(rows)
                or any(len(track.get('shots', [])) != len(row['shot_ids']) for track, row in zip(tracks, rows))):
            return []
        rows = [row for track, row in zip(tracks, rows)
                if track.get('actor') is False and track.get('uses') == []]
    return [dict(scene_segment_id=row['scene_segment_id'], segment_id=row['segment_id'], shot_id=shot)
            for row in rows for shot in row['shot_ids']]


class ResourcePlanningCoordinator:
    def __init__(self, joint_store, gateway, *, producer_catalog, image_revision=None, image_selector=None):
        require(gateway is not None and callable(producer_catalog), 'resource_planning_configuration_invalid')
        self.store, self.gateway, self.producer_catalog = joint_store, gateway, producer_catalog
        self.image_revision = image_revision
        self.image_selector = image_selector
        self.image_postprocess = False

    def recover(self, owner, project_id, operation_id, request, idem, *, planner_gateway=None,
                staged_technical_gateway=None):
        """Read authentic prior custody before appending one resource-only child."""
        recovery = self.store.resource_recovery_source(owner, project_id, operation_id, request, idem)
        if 'replay' in recovery:
            return recovery['replay']
        source = recovery['source']
        if request.get('recovery_mode') == 'blocked_rendering_admission':
            gateway = staged_technical_gateway if source.get('staged') is not None else planner_gateway
            require(gateway is not None, 'joint_plan_planner_unavailable', 503)
            job = gateway.poll(source['job_id'])
        else:
            job = self.gateway.poll(source['resource_planning']['job_id'])
        return self.store.recover_resources(owner, project_id, operation_id, request, idem, job,
                                            capabilities=recovery.get('capabilities'))

    def _update(self, operation_id, changes, *, terminal=None, result=None, selection=None):
        with self.store.store.transaction() as db:
            op = self.store._op(db, operation_id)
            stage = op['resource_planning']
            if op['status'] not in ACTIVE:
                return deepcopy(op)
            before_op = _size(op)
            version = self.store._version(db, op['owner'], op['version_id'])
            before_version = _size(version)
            if 'input_ref' in changes and stage.get('input_ref') is not None:
                changes = {key: value for key, value in changes.items() if key != 'input_ref'}
            if result is not None and (op['cancel_requested'] or time.time() >= op['deadline_at']):
                result = None
                terminal = 'cancelled' if op['cancel_requested'] else 'timed_out'
            stage.update(deepcopy(changes))
            if terminal is not None:
                require(terminal in TERMINAL and stage.get('stop_proven') is True,
                    'resource_planning_stop_unproven', 502)
                op.update(status=terminal, error=stage.get('error'))
                stage['status'] = terminal
            annotation = {key: deepcopy(stage[key]) for key in (
                'operation_id', 'status', 'input_sha256', 'joint_input_sha256', 'joint_result_sha256',
                'producer_catalog_sha256', 'result_sha256', 'job_id', 'stop_proven', 'error') if key in stage}
            annotation.update(profile=stage_profile(stage), origin='agent_resource_planner')
            if result is not None:
                require(terminal == 'completed' and not op['cancel_requested'], 'resource_planning_late_result', 409)
                result = validate_result(result, stage['input_sha256'], stage['document'])
                version['resource_plan'] = deepcopy(result['resource_plan'])
                annotation['raw_result'] = deepcopy(result)
                annotation['result_sha256'] = digest(result)
                stage['result_sha256'] = digest(result)
                if selection is not None:
                    plan, evidence = selection
                    if evidence['status'] == 'selected':
                        require(evidence['agent_result_sha256'] == digest(result)
                                and evidence['plan_sha256'] == digest(plan), 'image_selection_changed', 409)
                        version['resource_plan'] = deepcopy(plan)
                    annotation['image_selection'] = evidence
            version['resource_planning'] = annotation
            self.store._capacity(db, op['project_id'], extra_bytes=_size(op) - before_op + _size(version) - before_version,
                active_delta=-1 if terminal else 0,
                reserve_bytes=op.get('output_reserve_bytes', OUTPUT_RESERVE_BYTES))
            self.store._write_op(db, op)
            db.execute('UPDATE joint_plan_versions SET document=? WHERE id=? AND owner=?',
                (_json(version), version['id'], op['owner']))
            return deepcopy(op)

    def _initialize(self, operation_id):
        op = self.store.operation(operation_id)
        if op['resource_planning'].get('document') is not None:
            return op
        version = self.store.version(op['owner'], op['version_id'])
        producers = self.producer_catalog(op['owner'])
        local = self.image_selector is not None
        shots = image_shots(version) if self.image_revision else []
        if self.image_revision or any(p.get('id') == 'generated-image' for p in producers):
            from .resource_producer_catalog import with_image_producer
            producers = with_image_producer(producers, revision=None if local else self.image_revision, shots=shots)
        document = dict(schema_version=('video-resource-plan-input.v2'
            if op['document']['schema_version'] == 'video-joint-plan-input.v2' else 'video-resource-plan-input.v1'), joint_input=op['document'], joint_input_sha256=op['input_sha256'],
            joint_result=version['result'], joint_result_sha256=digest(version['result']),
            producer_catalog=producers, producer_catalog_sha256=digest(producers))
        document = validate_input(document)
        with self.store.store.transaction() as db:
            current = self.store._op(db, operation_id)
            stage = current['resource_planning']
            if current['status'] not in ACTIVE or stage.get('document') is not None:
                return current
            before = _size(current)
            stage.update(document=document, input_sha256=digest(document),
                joint_input_sha256=document['joint_input_sha256'], joint_result_sha256=document['joint_result_sha256'],
                producer_catalog_sha256=document['producer_catalog_sha256'])
            if local and shots and document['schema_version'] == 'video-resource-plan-input.v2':
                from .resource_producer_catalog import image_limit
                stage['image_offer'] = dict(revision=self.image_revision, shots_sha256=digest(shots),
                                            max_images=image_limit())
                if self.image_postprocess:
                    stage['image_offer']['postprocess'] = True
            self.store._capacity(db, current['project_id'], extra_bytes=_size(current) - before)
            self.store._write_op(db, current)
            return current

    def _select(self, op, result, *, enabled):
        """Fence the optional model POST before leaving the business transaction."""
        from .generated_image_planning import select_images
        fallback = (None, dict(status='unavailable'))
        with self.store.store.transaction() as db:
            current = self.store._op(db, op['id'])
            stage = current['resource_planning']
            now = time.time()
            if current['status'] not in ACTIVE or current['cancel_requested'] or now >= current['deadline_at']:
                return None
            if 'selection_started_at' in stage:
                # An interrupted request has an unknown outcome. Never bill a replay.
                return None if now < stage['selection_started_at'] + IMAGE_SELECTION_TIMEOUT + 30 else fallback
            timeout = min(IMAGE_SELECTION_TIMEOUT, current['deadline_at'] - now - 5)
            offer = stage['image_offer']
            if (not enabled or not self.image_selector or timeout < 1
                    or self.image_revision != offer['revision']):
                return fallback
            version = self.store._version(db, current['owner'], current['version_id'])
            shots = image_shots(version)
            if digest(shots) != offer['shots_sha256'] or digest(version['result']) != stage['joint_result_sha256']:
                return fallback
            stage['selection_started_at'] = now
            self.store._write_op(db, current)
        try:
            return select_images(stage['document'], result, current.get('staged') or {}, shots,
                                 offer['revision'], self.image_selector, timeout=timeout,
                                 max_images=offer.get('max_images', 3),
                                 postprocess=self.image_postprocess and offer.get('postprocess') is True)
        except (ServiceError, ValueError, TypeError, KeyError, OSError, RecursionError):
            return fallback

    def _claim(self, operation_id):
        with self.store.store.transaction() as db:
            op = self.store._op(db, operation_id)
            stage = op['resource_planning']
            if (op['status'] not in ACTIVE or stage['submit_attempted']
                    or op['cancel_requested'] or time.time() >= op['deadline_at']):
                return None
            stage.update(submit_attempted=True, status='submitting', stop_proven=False)
            self.store._write_op(db, op)
            return op

    def advance(self, operation_id, *, enabled=True):
        op = self.store.operation(operation_id)
        if op['status'] not in ACTIVE:
            return
        stage = op['resource_planning']
        stopping = op['cancel_requested'] or time.time() >= op['deadline_at']
        if not stage['submit_attempted'] and (stopping or not enabled):
            return self._update(operation_id, dict(stop_proven=True, error=None),
                terminal='cancelled' if op['cancel_requested'] or not enabled else 'timed_out')
        op = self._initialize(operation_id)
        stage = op['resource_planning']
        if not stage.get('job_id'):
            if not stage['submit_attempted']:
                if stage.get('input_ref') is None:
                    uploaded = self.gateway.upload(stage['document'])
                    op = self._update(operation_id, dict(input_ref=uploaded))
                    stage = op['resource_planning']
                op = self._claim(operation_id)
                if op is None:
                    return
                stage = op['resource_planning']
                try:
                    job = self.gateway.submit(stage['operation_id'], stage['document'], op['deadline_at'], input_ref=stage['input_ref'])
                except Exception:
                    return self._update(operation_id, dict(status='submission_unknown', error='resource_planning_submission_unknown'))
            else:
                try:
                    job = self.gateway.lookup(stage['operation_id'])
                except ServiceError as error:
                    return self._update(operation_id, dict(status='submission_unknown',
                        error='resource_planning_submission_unconfirmed' if error.status == 404 else error.code))
            op = self._update(operation_id, dict(job_id=job['job_id'], status='running', error=None))
            stage = op['resource_planning']
        job = self.gateway.poll(stage['job_id'])
        op = self.store.operation(operation_id)
        stage = op['resource_planning']
        stopping = op['cancel_requested'] or time.time() >= op['deadline_at']
        if job['state'] == 'completed':
            if not stopped(job, stage_profile(stage)):
                return self._update(operation_id, dict(error='resource_planning_stop_unproven'))
            if stopping:
                return self._update(operation_id, dict(stop_proven=True, error=None),
                    terminal='cancelled' if op['cancel_requested'] else 'timed_out')
            try:
                result = self.gateway.collect(stage['job_id'], stage['input_sha256'], stage['document'])
                result = validate_result(result, stage['input_sha256'], stage['document'])
            except ServiceError as error:
                if error.status >= 500 and error.code.startswith(('service_', 'http_')):
                    return self._update(operation_id, dict(error=error.code))
                return self._update(operation_id, dict(stop_proven=True, error=error.code), terminal='failed')
            selection = None
            if stage.get('image_offer'):
                selection = self._select(op, result, enabled=enabled)
                if selection is None:
                    return
            return self._update(operation_id, dict(stop_proven=True, error=None), terminal='completed',
                                result=result, selection=selection)
        if job['state'] in {'failed', 'needs_input', 'cancelled', 'timed_out', 'quarantined'}:
            if not stopped(job, stage_profile(stage)):
                return self._update(operation_id, dict(error='resource_planning_stop_unproven'))
            terminal = 'cancelled' if op['cancel_requested'] else 'timed_out' if stopping else 'failed'
            return self._update(operation_id, dict(stop_proven=True, error='resource_planning_agent_' + job['state']), terminal=terminal)
        if stopping:
            now = time.time()
            if stage['cancel_attempts'] < 4 and now >= stage['next_cancel_at']:
                delays = (2, 5, 15, 30)
                self._update(operation_id, dict(status='cancelling', cancel_attempts=stage['cancel_attempts'] + 1,
                    next_cancel_at=now + delays[stage['cancel_attempts']]))
                self.gateway.cancel(stage['job_id'])
        return None
