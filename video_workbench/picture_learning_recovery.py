"""Explicit operator source recovery for stopped still-image failures."""
from copy import deepcopy
import re

from agent_service.contracts import canonical_bytes, digest
from .picture_learning_store import identifier, new_id, owner_id, require


class PictureSourceRecoveryMixin:
    def recover_source(self, owner, project_id, body):
        owner_id(owner); identifier(project_id)
        fields = {'request_id', 'failed_experiment_id', 'operation_id', 'operation_input_sha256',
                  'origin', 'source', 'method', 'reason'}
        require(type(body) is dict and fields <= set(body) <= fields | {'max_seconds'},
            'picture_learning_recovery_request_invalid')
        require(len(canonical_bytes(body)) <= 3*1024*1024, 'picture_learning_recovery_too_large', 413)
        for key in ('request_id', 'failed_experiment_id', 'operation_id'):
            identifier(body[key])
        def checksum(value):
            require(type(value) is str and re.fullmatch('[0-9a-f]{64}', value),
                'picture_learning_recovery_identity_invalid')
        checksum(body['operation_input_sha256'])
        require(type(body['reason']) is str and 1 <= len(body['reason'].strip()) <= 2000
            and not any(ord(char) < 32 and char not in '\n\r\t' for char in body['reason']),
            'picture_learning_recovery_reason_invalid')
        origin = body['origin']
        require(type(origin) is dict and set(origin) == {'kind', 'sha256'}
            and type(origin.get('kind')) is str
            and origin.get('kind') in {'candidate', 'author_result', 'operator_reconstruction'},
            'picture_learning_recovery_origin_invalid')
        checksum(origin['sha256'])
        kind = 'source-recovery:'+project_id
        if self.store.request(owner, kind, body['request_id'], body):
            return self.get(owner, project_id)
        require(self._enabled(), 'picture_learning_unavailable', 503)
        project = self.store.read('projects', owner, project_id)
        prior = self.store.read('experiments', owner, body['failed_experiment_id'])
        require(prior['project_id'] == project_id, 'picture_learning_not_found', 404)
        require(project['latest_experiment_id'] == prior['id'], 'picture_learning_recovery_stale', 409)
        require(prior['state'] in {'failed', 'cancelled'} and prior.get('stop_proven') is True,
            'picture_learning_recovery_stop_required', 409)
        require(prior['work_kind'] == 'reproduction' and prior['stage'] in {'author', 'render'}
            and not prior.get('resource_plan') and not prior.get('learning_strategy')
            and self._classified_binding(prior) is None, 'picture_learning_recovery_scope_unsupported', 409)
        require(body['operation_id'] in prior['operation_ids'], 'picture_learning_recovery_operation_changed', 409)
        operation = self.store.read('operations', owner, body['operation_id'])
        require(operation['experiment_id'] == prior['id'] and operation['stage'] == prior['stage']
            and operation['status'] == 'failed'
            and operation['input_sha256'] == body['operation_input_sha256'] == digest(operation['input']),
            'picture_learning_recovery_operation_changed', 409)
        previous = next((item for item in prior['candidates'] if item['id'] == prior['active_candidate_id']), None)
        if origin['kind'] == 'candidate':
            require(operation['stage'] == 'render' and previous is not None
                and previous['source_sha256'] == origin['sha256'], 'picture_learning_recovery_source_changed', 409)
            self.protocol.validate_source(previous['source'])
        elif origin['kind'] == 'author_result':
            require(operation['stage'] == 'author' and operation.get('job_id'), 'picture_learning_recovery_source_changed', 409)
            original = self.author.collect(operation['job_id'], operation['input_sha256'], operation['input'])
            self.protocol.validate_result(original, operation['input_sha256'], operation['input'])
            require(digest(original) == origin['sha256'], 'picture_learning_recovery_source_changed', 409)
        else:
            require(operation['stage'] == 'author', 'picture_learning_recovery_origin_invalid', 409)
        now, identity = self.clock(), new_id()
        budget = self._budget(dict(max_rounds=1, max_seconds=body.get('max_seconds', 3600)))
        intent = self.store.preparation(owner, kind, body['request_id'], dict(body=body,
            source_experiment_id=prior['id'], source_frozen_sha256=prior['frozen_sha256']),
            now=now, deadline_at=now+budget['max_seconds'], identities=dict(experiment_id=identity))
        identity, now = intent['identities']['experiment_id'], intent['created_at']
        require(self.clock() < intent['deadline_at'], 'picture_learning_preparation_expired', 409)
        frozen = deepcopy(prior['frozen'])
        frozen.update(runtime_capabilities=self._runtime_capabilities(), transfer_policy='manual')
        frozen.pop('transfer_approval', None)
        original_observations = [{key: deepcopy(item.get(key)) for key in
            ('id', 'sha256', 'observed_sha256', 'observed_mime_type', 'sampling_ref', 'observation_derivation')}
            for item in prior['frozen']['references']]
        derivations = self._refresh_still_frozen(frozen, identity, owner, intent['deadline_at'])
        recovered_observations = [{key: deepcopy(item.get(key)) for key in
            ('id', 'sha256', 'observed_sha256', 'observed_mime_type', 'sampling_ref', 'observation_derivation')}
            for item in frozen['references']]
        self._freeze_learning_options(dict(allow_probes=False, allow_collaboration=False), frozen, prior=prior['frozen'])
        run = self._new_experiment(owner, project_id, identity, body['request_id'], 'source_recovery', frozen, budget, now)
        inherited = [item for item in self._context_candidates(prior) if self._has_picture(item) and item.get('review')]
        run['inherited_candidate_ids'] = list(dict.fromkeys(item['id'] for item in inherited))
        if inherited:
            selected = next((item for item in inherited if item['id'] == prior['best_candidate_id']), None)
            run['best_candidate_id'] = (selected or max(inherited, key=lambda item: item['review']['score']))['id']
        if prior.get('remote_observations'):
            run['remote_observations'] = deepcopy(prior['remote_observations'])
        document = self._document(run, 'create')
        self.protocol.validate_input(document)
        source = self.protocol.validate_source(body['source'])
        method = body['method']
        require(method is None or type(method) is dict and not method.get('resource_plan')
            and not method.get('learning_strategy'), 'picture_learning_recovery_scope_unsupported', 409)
        require(not (method or {}).get('scene_space') or frozen.get('scene_space_learning') is not None,
            'picture_learning_recovery_scene_unavailable', 409)
        result = dict(schema=self.protocol.RESULT_SCHEMA, input_sha256=digest(document), mode='create',
            source=source, method=deepcopy(method), review=None, transfer_task=None)
        self.protocol.validate_result(result, digest(document), document)
        self._validate_scene_author(run, document, result)
        self._validate_learning_source(run, source)
        from .evaluation_skill_delivery import freeze_for_operation
        from agent_service.evaluation_skills import receipt
        binding = freeze_for_operation(self, owner, 'picture-source-recovery-'+identity, self.evaluation_skill_id)
        provenance = dict(schema='video.picture-learning-source-recovery.v1',
            failed_experiment_id=prior['id'], operation_id=operation['id'], operation_input_sha256=operation['input_sha256'],
            origin=deepcopy(origin), origin_verified_by_host=origin['kind'] != 'operator_reconstruction',
            operator_supplied=True, reason=body['reason'], repaired_source_sha256=source['source_sha256'],
            previous_runtime_sha256=digest(prior['frozen']['runtime_capabilities']), runtime_sha256=digest(frozen['runtime_capabilities']),
            previous_budget=deepcopy(prior['budget']), new_budget_scope='explicit_separate_recovery_attempt',
            reference_observation_derivation=dict(original=original_observations, recovered=recovered_observations,
                derivations=deepcopy(derivations),
                original_references_preserved=True, scope='explicit_new_attempt_model_copy_only'),
            evaluation_skill_binding_sha256=binding['sha256'], evaluation_skill=receipt(binding),
            model_authorship_claimed=False, created_at=now)
        run['source_recovery'] = provenance
        run['source_recovery_evaluation_skill_binding'] = binding
        synthetic = dict(id=identity+'-source-recovery', owner=owner, experiment_id=identity,
            stage='source_recovery', status='completed', input=document, input_sha256=digest(document),
            job_id=None, result=None, observation_receipt=None, created_at=now)
        candidate = self._accept_learning_author(run, synthetic, result)
        candidate.pop('author_operation_id', None)
        candidate.update(recovery_operation_id=synthetic['id'], source_recovery=deepcopy(provenance))
        run['operation_ids'] = [synthetic['id']]
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = self.store.request(owner, kind, body['request_id'], body, db=db)
            current = self.store.read('projects', owner, project_id, db=db)
            latest = self.store.read('experiments', owner, current['latest_experiment_id'], db=db)
            require(existing is not None or latest['id'] == prior['id'] and latest['state'] in {'failed', 'cancelled'}
                and latest.get('stop_proven') is True, 'picture_learning_recovery_stale', 409)
            if existing is None:
                self.store.put('experiments', run, db=db, insert=True)
                self.store.put('operations', synthetic, db=db, insert=True)
                current.update(latest_experiment_id=identity, updated_at=now)
                self.store.put('projects', current, db=db)
                self.store.bind_request(owner, kind, body['request_id'], body, identity, db)
        return self.get(owner, project_id)
