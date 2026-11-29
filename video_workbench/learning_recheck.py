"""Explicit new review of retained work; technical retry keeps its original meaning."""
from copy import deepcopy

from agent_service.contracts import digest
from .picture_learning_store import new_id, require


class LearningRecheckMixin:
    def _recheck_experiment(self, owner, project, prior, body, kind):
        require(set(body) == {'request_id', 'mode'}, 'learning_recheck_input_frozen', 409)
        require(prior['state'] in {'failed', 'cancelled'} and prior.get('stop_proven') is True
            and prior['stage'] == 'review', 'learning_recheck_stopped_review_required', 409)
        require(self._classified_binding(prior) is None, 'learning_recheck_original_standard_required', 409)
        candidate = next((item for item in prior['candidates'] if item['id'] == prior['active_candidate_id']), None)
        require(candidate is not None and self._has_picture(candidate), 'learning_recheck_rendered_candidate_required', 409)
        operations = [self.store.read('operations', owner, identity) for identity in reversed(prior['operation_ids'])]
        original = next((item for item in operations if item['stage'] == 'review' and item['status'] != 'completed'), None)
        require(original is not None and original['experiment_id'] == prior['id']
            and original['input'].get('mode') == 'review'
            and digest(original['input']) == original['input_sha256'], 'learning_recheck_original_input_required', 409)
        self.protocol.validate_input(original['input'])
        require(original['input']['project_id'] == project['id'], 'learning_recheck_original_input_required', 409)
        frames = original['input']['observation']['frames']
        output = {item['sha256'] for item in frames if item['purpose'] == 'output'}
        retained = ({item['sha256'] for item in candidate['observation']['frames']}
            if candidate.get('media_sha256') else {candidate['observed_sha256']})
        require(bool(output) and output <= retained, 'learning_recheck_candidate_evidence_changed', 409)
        for frame in frames:
            self.store.read_blob(frame['sha256'])
        main = candidate.get('media_sha256') or candidate['picture_sha256']
        self.store.read_blob(main)
        budget = dict(max_rounds=1, max_seconds=3600)
        now, identity = self.clock(), new_id()
        intent = self.store.preparation(owner, kind, body['request_id'], dict(body=body,
            project_id=project['id'], prior_experiment_id=prior['id'], prior_frozen_sha256=prior['frozen_sha256'],
            source_operation_id=original['id'], source_input_sha256=original['input_sha256'], budget=budget),
            now=now, deadline_at=now+3600, identities=dict(experiment_id=identity))
        identity, now = intent['identities']['experiment_id'], intent['created_at']
        require(self.clock() < intent['deadline_at'], 'picture_learning_preparation_expired', 409)
        from .evaluation_skill_delivery import freeze_for_operation
        from agent_service.evaluation_skills import receipt
        binding = freeze_for_operation(self, owner, 'recheck-'+identity, self.evaluation_skill_id)
        run = self._new_experiment(owner, project['id'], identity, body['request_id'], 'recheck',
            deepcopy(prior['frozen']), budget, now)
        restored = deepcopy(candidate)
        restored.update(id=new_id(), recheck_of_candidate_id=candidate['id'], review=None, status='rendered')
        restored.pop('review_operation_id', None)
        for artifact_kind, artifact in restored['artifacts'].items():
            artifact['id'] = restored['id']+'-'+artifact_kind
        run.update(stage='review', work_kind=prior['work_kind'], candidates=[restored],
            active_candidate_id=restored['id'], best_candidate_id=prior['best_candidate_id'],
            transfer_task=deepcopy(prior['transfer_task']), transfer_status=prior['transfer_status'],
            inherited_candidate_ids=list(dict.fromkeys(prior.get('inherited_candidate_ids', [])+
                [item['id'] for item in prior['candidates'] if item['id'] != candidate['id'] and item.get('review') is not None])))
        if prior.get('transfer_method') is not None:
            run['transfer_method'] = deepcopy(prior['transfer_method'])
        if prior.get('remote_observations'):
            run['remote_observations'] = deepcopy(prior['remote_observations'])
        run['technical_retry_context'] = dict(source_experiment_id=prior['id'], source_operation_id=original['id'],
            stage='review', input=deepcopy(original['input']), input_sha256=original['input_sha256'], consumed=False,
            evaluation_skill_binding=binding)
        old_binding = original.get('evaluation_skill_binding')
        run['evaluation_recheck'] = dict(schema='video.learning-evaluation-recheck.v1',
            source_experiment_id=prior['id'], source_operation_id=original['id'], source_candidate_id=candidate['id'],
            source_input_sha256=original['input_sha256'], source_frozen_sha256=prior['frozen_sha256'],
            source_evaluation_skill_binding_sha256=old_binding['sha256'] if old_binding is not None else None,
            evaluation_skill_binding_sha256=binding['sha256'], evaluation_skill=receipt(binding),
            source_sampling_ref=deepcopy(original.get('sampling_ref')), owner=owner, request_id=body['request_id'],
            created_at=now, budget_scope='explicit_separate_recheck_attempt',
            content_generated=False, render_requested=False, original_goal_and_criteria_preserved=True)
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = self.store.request(owner, kind, body['request_id'], body, db=db)
            current = self.store.read('projects', owner, project['id'], db=db)
            latest = self.store.read('experiments', owner, current['latest_experiment_id'], db=db)
            require(existing is not None or latest['id'] == prior['id'] and latest['state'] in {'failed', 'cancelled'}
                and latest.get('stop_proven') is True, 'learning_recheck_source_changed', 409)
            if existing is None:
                self.store.put('experiments', run, db=db, insert=True)
                current.update(latest_experiment_id=identity, updated_at=now)
                self.store.put('projects', current, db=db)
                self.store.bind_request(owner, kind, body['request_id'], body, identity, db)
        return self.get(owner, project['id'])

    def _complete_recheck(self, run, operation, result):
        if run.get('evaluation_recheck') is None or operation['stage'] != 'review':
            return False
        candidate = self._candidate(run)
        candidate.update(review=deepcopy(result['review']), status='reviewed', review_operation_id=operation['id'])
        self._select_best(run)
        run['transfer_status'] = 'reviewed' if run['work_kind'] == 'transfer' else 'awaiting_approval'
        self._finish(run, 'recheck_complete')
        return True
