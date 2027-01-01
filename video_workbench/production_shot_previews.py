"""Durable rendering and review of selected native production shots."""

from hashlib import sha256
import json
import logging
import os
import threading
import time
from uuid import NAMESPACE_URL, uuid5

from agent_service.contracts import ServiceError, digest
from . import gpu_render_client
from .film_cut_placement import admit_render_cuts
from .film_production_assembly import assemble_film_shot_preview
from .hyperframes_film_limits import validate_ordinary_capture_policy
from .production_preview_choice import compare
from .production_review_retry import REVIEW_SECONDS
from .production_correction_retry import correction_key
from .production_creative_revision import (
    POLICY_REVISION, LOCAL_REPAIR_GUIDANCE, REPAIR_PRIORITIES, partition_findings, positive_evidence,
    append_optional_text)
from .production_layer_revision import prepare, target
from .production_layer_producers import planned_layers
from .production_revision_evidence import revision_instruction, revision_issues, revision_selection
from .production_shot_sampling import revision_checks, shot_sampling, structure_anchors
from .character_motion_review import (
    LEGACY_VISUAL_MOTION_REVIEW, VISUAL_MOTION_REVIEW, required_performance,
    structure_finding, structure_review, verified_performance_calls,
)
from .staged_preview_evidence import (
    assess_preview, preview_binding, required_beat_checks, staged_beats,
)


SCOPE_GUIDANCE = (
    '以原稿为对照，修改范围限于问题及其共同根因。逐个核对动作前、中、后的变化。'
    '保留无关镜头的构图、表演、动作轨迹与道具，避免重绘未受影响的部位。'
    '需要调整共享绘制逻辑时，重看其他动作并检查是否引入新问题。')


def _measure_revision(row, prior, original, candidate):
    from .production_revision_diff import revision_diff
    window = row['snapshot_manifest']['frame_window']
    if (window != prior['snapshot_manifest']['frame_window']
            or sha256(original).hexdigest() != prior['clip']['sha256']):
        return dict(status='unavailable', reason='baseline_mismatch')
    count = window['end_frame'] - window['start_frame']
    start = row['snapshot_manifest']['shot_start_frame']
    length = row['snapshot_manifest']['shot_end_frame'] - start
    cuts = [start - window['start_frame'] + round(t * length) for t in prior.get('directed_cuts', ())]
    report = (prior.get('review_progress') or {}).get('clip') or {}
    times = {f['frame_id']: round(f['time_seconds'] * 24) for f in report.get('frames', ())}
    ordinary = report.get('issues', ())
    if prior.get('creative_revision_policy') == POLICY_REVISION:
        ordinary, _ = partition_findings(ordinary)
    issues = revision_issues(ordinary, report.get('visual_checks', ()))
    from .production_revision_evidence import _frame_roles
    targets = set()
    for issue in issues:
        refs = [key for key in issue['frame_ids'] if key in times]
        roles = _frame_roles(issue, refs) if prior.get('review_symptoms') == 'v1' else None
        targets.update(times[k] for k in (roles[0] if roles is not None else refs))
    return revision_diff(original, candidate, frame_count=count,
                         action_cuts=sorted({n for n in cuts if 0 < n < count}), issue_frames=sorted(targets))


LOG = logging.getLogger(__name__)
TERMINAL = frozenset({'completed', 'failed', 'timed_out', 'cancelled', 'needs_input'})


def _retain_aesthetics(state, preview, key):
    report = (preview.get('review_progress') or {}).get('clip') or {}
    if report.get('state') == 'completed' and report.get('aesthetics'):
        state[key] = dict(preview_id=preview['id'], skill_sha256=report['aesthetics_skill_sha256'],
            aesthetics=report['aesthetics'], times={f['frame_id']: f['time_seconds'] for f in report['frames']})
    else:
        state.pop(key, None)


def _issues(progress, side='candidate'):
    review = (progress.get('clip') if side == 'candidate'
              else (progress.get('comparison') or {}).get('baseline'))
    return (review or {}).get('issues', [])


def _quality(issues):
    return (sum(row.get('severity') == 'major' for row in issues), len(issues))


def _spatial_review(preview, required):
    report = preview.get('review_progress', {}).get('clip') or {}
    required_ids = {check['id'] for check in required}
    checks = [check for check in report.get('visual_checks', []) if check.get('id') in required_ids]
    source = report.get('source', {})
    clip = preview.get('clip', {})
    if preview['status'] != 'completed':
        status = 'review_failed'
    elif (not preview.get('snapshot_manifest') or not clip
          or source.get('version_id') != preview['id'] or source.get('sha256') != clip['sha256']
          or len(checks) != len(required) or required_ids != {check.get('id') for check in checks}):
        status = 'insufficient_evidence'
    else:
        checks = _current_shot_checks(preview['snapshot_manifest'], dict(report, visual_checks=checks))
        if preview.get('context_review'):
            from .production_review_retry import verified_context
            if extra := verified_context(preview):
                supplemental = {c['id']: dict(c, context_review_id=extra['review_id'])
                                for c in _current_shot_checks(preview['snapshot_manifest'], extra)}
                checks = [supplemental.get(c['id'], c) if c['status'] == 'insufficient_evidence' else c
                          for c in checks]
        if any(check['status'] == 'needs_revision' for check in checks):
            status = 'needs_revision'
        elif all(check['status'] == 'passed' for check in checks):
            status = 'passed'
        else:
            status = 'insufficient_evidence'
    return dict(status=status, version_id=preview['version_id'], checks=checks)


def _shot_evidence_frames(manifest):
    # The preview can start during the transition from the previous shot.
    incoming = manifest.get('incoming_transition') or {}
    return max(manifest['shot_start_frame'], incoming.get('end_frame', 0)), manifest['shot_end_frame']


def _current_shot_checks(manifest, report):
    first_frame, end_frame = _shot_evidence_frames(manifest)
    start, end = round(first_frame / 24, 9), round(end_frame / 24, 9)
    timestamps = {frame['frame_id']: frame['absolute_seconds'] for frame in report['frames']
                  if start <= frame['absolute_seconds'] < end}
    checks = []
    for check in report['visual_checks']:
        frame_ids = [identity for identity in check['frame_ids'] if identity in timestamps]
        if not frame_ids and check['status'] != 'insufficient_evidence':
            checks.append(dict(check, status='insufficient_evidence', frame_ids=[],
                               reason='评审引用的画面未覆盖本镜独立呈现的时段。'))
        else:
            checks.append(dict(check, frame_ids=frame_ids,
                               evidence_seconds=[timestamps[identity] for identity in frame_ids]))
    return checks


class ProductionShotPreviews:
    def __init__(self, store, film, review):
        self.store, self.film, self.review = store, film, review
        self.stopping = threading.Event()
        self.worker = None
        self._cancellations = {}
        with store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS production_shot_previews (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, run_id TEXT NOT NULL,
                document TEXT NOT NULL, video BLOB)''')

    @property
    def available(self):
        return self.film.git_preview_available and self.review is not None

    @staticmethod
    def select(run):
        """Review all required shots, plus the existing sample of other shots."""
        scenes = run['frozen']['scenes']
        beats = staged_beats(run)
        required = {i for i, scene in enumerate(scenes) if scene.get('spatial_review')
                    or any(row['technique_priority'] == 'key' for row in beats.get(scene.get('id'), ()))}
        candidates = [i for i, scene in enumerate(scenes) if scene.get('communication_objective')]
        route = run.get('rendering_route', {}).get('scenes', [])
        def options(index):
            return len(route[index].get('choices', {}).get('options', [])) if index < len(route) else 0
        sampled = candidates[:1]
        if len(candidates) > 1:
            sampled.append(max(candidates[1:], key=lambda i: (options(i), -i)))
        required.update(i for i,item in enumerate(run.get('items', []))
                        if item.get('scene_id') and planned_layers(run, item))
        required.update(i for i, row in enumerate(run.get('direction', {}).get('scenes', []))
                        if row['actor'] or row['uses'] or len(row['shots']) > 1)
        return sorted(required.union(sampled))

    @staticmethod
    def _save(db, row):
        if row['status'] in TERMINAL and (binding := row.get('staged_review_binding')):
            assessment, evidence = assess_preview(binding, row)
            row.update(staged_review_assessment=assessment, staged_review_evidence=evidence)
        if row['status'] in TERMINAL and row.get('original_review_retry'):
            from .production_original_review import settle
            settle(db, row)
        db.execute('UPDATE production_shot_previews SET document=? WHERE id=?',
                   (json.dumps(row, ensure_ascii=False), row['id']))

    def reserve(self, run, index, version_id, *, baseline=None, module=None, retry=False, repair=None):
        binding = preview_binding(run, index, module=module)
        identity_key = f'production-shot-preview:{run["id"]}:{index}:{version_id}'
        if repair:
            identity_key += ':repair:' + digest([baseline, repair])
        if generation := run['items'][index].get('preview_generation'):
            identity_key += f':generation:{generation}'
        if binding:
            if binding['module_version_id'] != version_id:
                raise ServiceError('staged_preview_binding_invalid', 409)
            identity_key += ':' + binding['sha256']
        if retry:
            identity_key += ':retry'
        identity = str(uuid5(NAMESPACE_URL, identity_key))
        with self.store.transaction() as db:
            existing = db.execute('SELECT document FROM production_shot_previews WHERE id=? AND owner=?',
                                  (identity, run['owner'])).fetchone()
            if existing is not None:
                return json.loads(existing[0])
            item = run['items'][index]
            versions = [r['module_version_id'] for r in run['items'][:index]] + [version_id]
            # Only one scene is captured, even for a long prefix. Freeze its grant
            # so a restarted worker reconstructs the same execution snapshot.
            policy = run.get('film_creation_configuration', {}).get('capture_policy')
            render_seconds = (validate_ordinary_capture_policy(policy)['short_timeout_seconds']
                              if policy is not None else 600)
            scene = run['film']['scenes'][index]
            frozen_scene = run['frozen']['scenes'][index]
            objective = frozen_scene.get('communication_objective') or scene.get('communication_objective') or {}
            row = dict(id=identity, owner=run['owner'], run_id=run['id'], project_id=run['project_id'],
                       index=index, scene_id=item['scene_id'], version_id=version_id, versions=versions,
                       original_film_sha256=run['film_sha256'], status='queued',
                       baseline_id=baseline, created_at=time.time(), deadline_at=time.time()+render_seconds+600,
                       render_timeout_seconds=render_seconds,
                       narration=scene['narration'], visual_relation=objective.get('visual_relation', scene['visual_intent']))
            # Only new reservations opt in. Retained review intents keep their frozen wording.
            row['character_motion_review_version'] = 'visual-2'
            row['creative_revision_policy'] = POLICY_REVISION
            options = {
                'review_motion_coverage': 'VIDEO_WORKBENCH_REVIEW_MOTION_COVERAGE',
                'review_symptoms': 'VIDEO_WORKBENCH_REVIEW_SYMPTOMS',
                'revision_protection': 'VIDEO_WORKBENCH_REVISION_PROTECTION',
            }
            parent = None
            if baseline:
                saved = db.execute('SELECT document FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                                   (baseline, run['owner'], run['id'])).fetchone()
                if saved:
                    parent = json.loads(saved[0])
            for field, env in options.items():
                enabled = parent.get(field) == 'v1' if parent is not None else os.environ.get(env) == '1'
                if enabled:
                    row[field] = 'v1'
            calls = item.get('character_calls') or {}
            if (verified_performance_calls(calls, version_id) and run.get('visual_cast') != 'none'
                    and ('direction' not in run or run['direction']['scenes'][index]['actor'])):
                row['actor_motion_review'] = VISUAL_MOTION_REVIEW
            if calls.get('status') == 'verified' and calls.get('module_version_id') == version_id:
                receipt = calls.get('receipt') or {}
                if 'pose_report' in receipt:
                    if digest(receipt) != calls.get('sha256'):
                        raise ServiceError('character_calls_changed', 409)
                    row['pose_character_receipt'] = receipt
                    row['pose_binding'] = dict(module_version_id=version_id,
                        input_sha256=receipt['input_sha256'], module_sha256=receipt['module_sha256'],
                        receipt_sha256=calls['sha256'], report=receipt['pose_report'])
            if 'direction' in run:
                from .film_direction import review_context
                row.update(review_context(run,index,row['visual_relation']))
            elif 'pose_binding' in row:
                # A first-shot character trial can precede the director plan.
                from .film_direction import ACTOR_STAGING_REVIEW
                row['visual_relation'] = ACTOR_STAGING_REVIEW + '\n' + row['visual_relation'][:3200]
            if delivery := run.get('whole_film_delivery'):
                # Keep the unprompted first observation and required beat checks independent.
                from .whole_film_delivery import scene_notes
                row['professional_direction'] = scene_notes(delivery, row['scene_id'], review=True)
            if (run.get('production_scope') or {}).get('requires_selection'):
                row['review_stage'] = 'independent'
            placements = [cut for item, version in zip(run['items'][:index + 1], versions, strict=True)
                          if item['module_version_id'] == version and (cut := item.get('cut_placement'))]
            if repair:
                row['layer_repair'] = repair
            if placements:
                row['cut_placements'] = placements
            if frozen_scene.get('spatial_review'):
                row['required_visual_checks'] = frozen_scene['spatial_review']
            state=run['items'][index].get('shot_preview') or {}
            if baseline and state.get('directed_redraw_sha256'):
                from .production_directed_redraw import receipt_for
                receipt=receipt_for(run,index,state)
                if receipt.get('paired_parent') and 'reference' in receipt['target']:
                    row['paired_recheck']=receipt['target']
            if binding:
                row.update(staged_review_binding=binding, staged_review_binding_sha256=binding['sha256'])
            if retry:
                row['environment_retry'] = True
            db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,NULL)',
                       (identity, row['owner'], row['run_id'], json.dumps(row, ensure_ascii=False)))
            return row

    def get(self, owner, run_id, preview_id, *, media=False):
        fields = 'document,video' if media else 'document'
        with self.store.transaction() as db:
            row = db.execute(f'SELECT {fields} FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                             (preview_id, owner, run_id)).fetchone()
        if row is None:
            raise ServiceError('production_shot_preview_not_found', 404)
        value = json.loads(row[0])
        if media:
            raw = row[1]
            if raw is None or sha256(raw).hexdigest() != value.get('clip', {}).get('sha256'):
                raise ServiceError('production_shot_preview_media_unavailable', 409)
            return value, raw
        return value

    def _module(self, owner, key):
        try:
            return self.film.creation.module_by_request_key(owner, key)
        except ServiceError as error:
            if error.status != 404:
                raise
            return None

    def creative_evidence(self, owner, run_id):
        from .production_creative_evidence import query_evidence
        return query_evidence(self.store.path, owner, run_id)

    def advance(self, runs, run, project):
        if 'staged_review' not in run:
            beats = staged_beats(run)
            if beats:
                run['staged_review'] = dict(candidate_version_id=run['joint_plan_version_id'], beats=beats)
        pending = self._advance_selected(runs, run, project)
        self._update_staged_summary(run)
        return pending

    def _advance_selected(self, runs, run, project):
        for index in run.get('shot_preview_indices', []):
            item = run['items'][index]
            if not item['module_version_id']:
                return False
            if self._advance(runs, run, project, index, item):
                return True
            state = item['shot_preview']
            if run['frozen']['scenes'][index].get('spatial_review') and not state.get('selected_version_id'):
                return False
        return False

    @staticmethod
    def _update_staged_summary(run):
        staged = run.get('staged_review')
        if staged is None:
            return
        outstanding, infeasible = [], []
        for index, item in enumerate(run['items']):
            assessment = item.get('shot_preview', {}).get('staged_review') or {}
            binding = preview_binding(run, index) if item.get('module_version_id') else None
            passed = set()
            if binding and assessment.get('binding_sha256') == binding['sha256'] and assessment.get('evidence_sha256'):
                passed = {row['beat_id'] for row in assessment['beats'] if row['beat_status'] == 'passed'}
                infeasible.extend(dict(scene_id=item['scene_id'], beat_id=row['beat_id'], shot_id=row['shot_id'])
                                  for row in assessment['beats'] if row['beat_status'] == 'technique_infeasible')
            for beat in staged['beats'][item['scene_id']]:
                if beat['beat_id'] not in passed:
                    outstanding.append(dict(scene_id=item['scene_id'], beat_id=beat['beat_id'], shot_id=beat['shot_id']))
        staged['outstanding'] = outstanding
        staged['infeasible'] = infeasible

    @staticmethod
    def _update_staged_assessment(run, index, state, preview):
        state.update(gpu_render_client.public_failure(preview))
        binding = preview_binding(run, index)
        if binding:
            state['staged_review'], _ = assess_preview(binding, preview)

    def _advance(self, runs, run, project, index, item):
        required = run['frozen']['scenes'][index].get('spatial_review', [])
        state = item.get('shot_preview')
        if state is None:
            first = self.reserve(run, index, item['module_version_id'])
            item['shot_preview'] = dict(status='reviewing', original_version_id=item['module_version_id'],
                                       preview_id=first['id'], selected_version_id=None)
            self._update_staged_assessment(run, index, item['shot_preview'], first)
            return True
        if state['selected_version_id'] is not None:
            return False
        if state.get('selection_receipt_sha256'):
            from .production_review_retry import retained_selection
            first, child, second = retained_selection(self, run, index, item)
            return self._follow_correction(runs, run, index, item, first, child, retained=second)
        first = self.get(run['owner'], run['id'], state['preview_id'])
        if state.get('directed_redraw_sha256'):
            from .production_directed_redraw import advance
            return advance(self, runs, run, index, item, first)
        if state.get('correction_retry_key'):
            return self._retry_correction(runs, run, index, item, first)
        if first.get('creative_revision_policy') == POLICY_REVISION:
            state['creative_revision_policy'] = POLICY_REVISION
        if run.get('staged_review') and 'staged_review_binding' not in first:
            first = self.reserve(run, index, item['module_version_id'])
            state['preview_id'] = first['id']
        self._update_staged_assessment(run, index, state, first)
        if first['status'] not in TERMINAL:
            return True
        state['status'] = first['status']
        if manifest := first.get('snapshot_manifest'):
            if 'shot_start_frame' in manifest and 'shot_end_frame' in manifest:
                state['shot_frames'] = manifest['shot_end_frame'] - manifest['shot_start_frame']
        state['preview_media_ready'] = 'clip' in first
        if first.get('error') == 'media_render_cancelled' and not first.get('clip'):
            state['creative_revision_policy'] = POLICY_REVISION
            if (first['status'] == 'failed' and first.get('stop_proven') is True
                    and not first.get('cancel_requested') and not run.get('cancel_requested')
                    and not run.get('draining') and not first.get('environment_retry')
                    and not state.get('environment_failure_preview_id')):
                retry = self.reserve(run, index, item['module_version_id'], retry=True)
                state.update(preview_id=retry['id'], environment_failure_preview_id=first['id'],
                             status='reviewing', selected_version_id=None)
                self._update_staged_assessment(run, index, state, retry)
                return True
            state.update(status='needs_input', error=first['error'], selected_version_id=None)
            return False
        if first.get('diagnostics'):
            state['diagnostics'] = first['diagnostics']
        if first.get('independent_report'):
            state['independent_report'] = first['independent_report']
        _retain_aesthetics(state, first, 'initial_aesthetics')
        if first.get('prepared_overlay') and 'clip' in first and not item.get('overlay'):
            item['overlay'] = first['prepared_overlay']
        observations = _issues(first.get('review_progress', {}))
        if first.get('creative_revision_policy') == POLICY_REVISION:
            observations, advisory = partition_findings(observations)
            state['advisory_issues'] = advisory
            state['protected_strengths'] = positive_evidence((first.get('review_progress') or {}).get('clip') or {})
        staged = state.get('staged_review') or {}
        if staged.get('action') == 'retry_preview' and not first.get('environment_retry'):
            retry = self.reserve(run, index, item['module_version_id'], retry=True)
            state.update(preview_id=retry['id'], environment_failure_preview_id=first['id'], status='reviewing')
            self._update_staged_assessment(run, index, state, retry)
            return True
        staged_failures = [beat for beat in staged.get('beats', ()) if beat['beat_status'] == 'needs_revision']
        if staged.get('action') in {'refine_plan', 'retry_preview'}:
            state['error'] = first.get('error')
            return False
        repair = target(item.get('overlay'), first, observations, item.get('team_result'))
        spatial = []
        if required:
            decision = _spatial_review(first, required)
            state['spatial_review'] = decision
            if decision['status'] == 'passed' and not staged_failures and not observations:
                state['selected_version_id'] = first['version_id']
                return False
            # Missing spatial evidence cannot approve a shot, but a separate
            # evidenced finding can still justify a corrective preview.
            can_repair = decision['status'] in {'passed', 'needs_revision'} or (
                decision['status'] == 'insufficient_evidence' and (staged_failures or observations))
            if not can_repair or any(
                following.get('module_version_id') for following in run['items'][index + 1:]
            ):
                return False
            spatial = decision['checks']
        elif first['status'] != 'completed' or not (observations or staged_failures):
            state.update(selected_version_id=state['original_version_id'], error=first.get('error'))
            return False
        if staged_failures and any(row.get('module_version_id') for row in run['items'][index + 1:]):
            return False
        observations = revision_issues(observations, spatial, staged_failures)
        mandatory_quality = (first.get('creative_revision_policy') == POLICY_REVISION
            and bool(observations))
        state['revision_issues'] = observations
        if structure_review(first) and any(map(structure_finding, observations)):
            # One overlay cannot establish the continuity of a whole performance.
            repair = None
            state['structure_anchors'] = structure_anchors(first.get('review_sampling') or {},
                observations, first['review_progress']['clip'].get('frames', ()))
        if first.get('review_symptoms') == 'v1' and not repair:
            # Missing symptom evidence cannot become a uniform sample or consume a repair.
            selection = revision_selection(observations, first['review_progress']['clip']['frames'],
                context_frames=state.get('structure_anchors', ()), prefer_symptoms=True,
                advisory=state.get('advisory_issues', ()))
            if not selection['frame_ids'] or selection['blocking_unassessed_issue_indices']:
                state.update(status='needs_input', error='revision_symptom_evidence_missing',
                             revision_evidence=selection)
                return False
        key = correction_key(state, first['id'])
        if repair and first['status'] == 'completed' and not any(i.get('module_version_id') for i in run['items'][index+1:]):
            if not state.get('revision_attempt_id') and not self._reserve_revision(run, item, first, observations, key):
                return False
            second = self.reserve(run, index, first['version_id'], baseline=first['id'], repair=repair)
            state.update(gpu_render_client.public_failure(second))
            state.update(status='comparing', revised_preview_id=second['id'], repaired_layer=repair['layer_id'])
            if second['status'] not in TERMINAL:
                return True
            mandatory = bool(mandatory_quality or staged_failures or (required and decision['status'] != 'passed'))
            choice = compare(second, first)
            if (mandatory and choice.get('before') is not None
                    and choice['before'] == choice['after']):
                choice = compare(second, first, mandatory=True)
            if required and _spatial_review(second, required)['status'] != 'passed':
                choice.update(improved=False, reason='空间检查未通过')
            if staged:
                assessment, _ = assess_preview(second['staged_review_binding'], second)
                passed = {beat['beat_id'] for beat in assessment.get('beats', ()) if beat['beat_status']=='passed'}
                if (any(b['beat_id'] not in passed for b in staged_failures)
                        or assessment['action'] not in {'continue', 'observe_remaining_beats'}
                        or assessment['selected_option_sha256'] != staged['selected_option_sha256']):
                    choice.update(improved=False, reason='节拍检查未通过')
            state.update(status='completed', quality_comparison=choice, revised_media_ready='clip' in second,
                         selected_version_id=first['version_id'] if choice['improved'] or not mandatory else None)
            _retain_aesthetics(state, second, 'revised_aesthetics')
            if choice['improved']:
                item['overlay'] = second['prepared_overlay']
                if redraw := second.get('redrawn_actor'):
                    team = item['team_result']
                    team['program'][redraw['slot']] = redraw['actor']
                    team['calls'].append(redraw['receipt'])
                state.update(preview_id=second['id'], prior_preview_id=first['id'])
                state.pop('revised_preview_id', None)
                self._update_staged_assessment(run, index, state, second)
                if required:
                    state['spatial_review'] = _spatial_review(second, required)
                for field in ('diagnostics', 'independent_report'):
                    if field in second:
                        state[field] = second[field]
            elif mandatory_quality:
                state.update(status='needs_input', error='creative_revision_required_unresolved')
            self._settle_revision(run, state, first['version_id'] if choice['improved'] else None,
                                  _issues(second.get('review_progress', {})))
            return False
        child = self._module(run['owner'], key)
        if child is None:
            if not self._reserve_revision(run, item, first, observations, key):
                return False
            placed = 'cut_placement' in item
            if 'correction_revision' not in state:
                state.update(correction_revision=project['revision'], status='correction_queued')
                runs._save(run)
            refresh_layers = getattr(runs, '_refresh_layer_manifests', None)
            if refresh_layers is not None:
                refresh_layers(run, index)
            request = runs._film_module_request(run, index, state['correction_revision'])
            if not placed:
                request['base_module_version_id'] = state['original_version_id']
            instruction = ('Author a fresh module addressing the verified preview observations below.' if placed
                else 'Review the supplied server preview evidence and improve the visible issues below.')
            if first.get('review_intent', {}).get('review_priorities'):
                instruction += '\n' + REPAIR_PRIORITIES
            if 'structure_anchors' in state:
                instruction += (
                    ' For the reported character structure, check the same body part throughout this shot,'
                    ' including other gestures, before and after the cited action. Correct the shared cause'
                    ' wherever it recurs. Preserve believable turns, camera changes, contact and acting.'
                    ' Trace the shoulder, elbow and wrist through occlusion. Preview the affected gestures,'
                    ' not just the flagged instant. Keep unrelated edits local.')
                if state['structure_anchors']:
                    instruction += (' Other action samples to check (clip frames, not confirmed defects): '
                                    + ', '.join(map(str, state['structure_anchors'])) + '.')
            request['instruction'] += ('\n' + instruction + ' '
                'Keep the shot clock and communication objective. Fix every listed issue. '
                'Check contact, joints, occlusion and neighboring poses at each cited clip frame '
                '(zero-based 24fps). Preserve previously working poses. Review data follows.\n')
            # The host will attach library manifests, the cast and previous
            # scene after this request. Preserve a note for every observation
            # before optional examples consume the remaining instruction space.
            limit = 9000 if run.get('creative_inheritance') and run.get('art_lock_sha256') else 16000
            request['instruction'] += revision_instruction(observations,
                first['review_progress']['clip'].get('frames', ()), limit=min(6000, limit - len(request['instruction'])))
            if first.get('creative_revision_policy') == POLICY_REVISION:
                request['instruction'] = append_optional_text(request['instruction'], LOCAL_REPAIR_GUIDANCE, limit=limit)
                for dimension, strength in state.get('protected_strengths', {}).items():
                    addition = json.dumps(dict(preserve_observed_strengths={dimension: strength}),
                        ensure_ascii=False, separators=(',', ':'))
                    request['instruction'] = append_optional_text(request['instruction'], addition, limit=limit)
            if first.get('revision_protection') == 'v1':
                request['instruction'] = append_optional_text(request['instruction'], SCOPE_GUIDANCE, limit=limit)
            self._start_correction(run, item, first, request, key)
            return True
        return self._follow_correction(runs, run, index, item, first, child)

    def _follow_correction(self, runs, run, index, item, first, child, *, retained=None):
        state = item['shot_preview']
        required = run['frozen']['scenes'][index].get('spatial_review', [])
        staged = state.get('staged_review') or {}
        staged_failures = [beat for beat in staged.get('beats', ()) if beat['beat_status'] == 'needs_revision']
        observations = state['revision_issues']
        mandatory_quality = first.get('creative_revision_policy') == POLICY_REVISION and bool(observations)
        state['correction_operation_id'] = child['id']
        if child['status'] not in TERMINAL or child.get('stop_proven') is not True:
            state['status'] = 'correcting'
            return True
        new_version = child.get('version_id')
        if child['status'] != 'completed' or not new_version:
            self._settle_revision(run, state, None, [])
            state.update(status='failed' if required else 'completed', error=child.get('error'))
            if not (required or staged_failures or mandatory_quality):
                state['selected_version_id'] = state['original_version_id']
            elif mandatory_quality:
                state.update(status='needs_input', error='creative_revision_required_unresolved')
            return False
        package = None
        baseline = first['id']
        revised_assessment = None
        if 'staged_review' in run:
            from .creative_film_module_contract import validate_module_package
            from .hyperframes_film_project import module_identity
            package = validate_module_package(self.film.module_package(run['owner'], new_version))
            module = package['result']['module']
            selected = dict(module_version_id=new_version, module_sha256=module_identity(module),
                            module_package_sha256=digest(package), module_engine=module['engine'])
            if retained is not None:
                if retained.get('staged_review_binding') != preview_binding(run, index, module=selected):
                    raise ServiceError('staged_preview_binding_invalid', 409)
                second = retained
            else:
                second = self.reserve(run, index, new_version, baseline=baseline,
                    retry=bool(state.get('revised_environment_failure_preview_id')), module=selected)
            revised_assessment, _ = assess_preview(second['staged_review_binding'], second)
            if retained is not None and revised_assessment['action'] not in {'continue', 'observe_remaining_beats'}:
                raise ServiceError('staged_preview_binding_invalid', 409)
        else:
            second = retained if retained is not None else self.reserve(run, index, new_version, baseline=baseline)
        state.update(gpu_render_client.public_failure(second))
        state.update(status='comparing', revised_preview_id=second['id'])
        if revised_assessment is not None:
            state['revised_staged_review'] = revised_assessment
        if second['status'] not in TERMINAL:
            return True
        if (revised_assessment and revised_assessment.get('action') == 'retry_preview'
                and not second.get('environment_retry')):
            second = self.reserve(run, index, new_version, baseline=baseline, retry=True,
                module=dict(module_version_id=new_version, module_sha256=module_identity(module),
                            module_package_sha256=digest(package), module_engine=module['engine']))
            state.update(revised_preview_id=second['id'], revised_environment_failure_preview_id=
                revised_assessment['preview_id'])
            state['revised_staged_review'], _ = assess_preview(second['staged_review_binding'], second)
            return True
        state['revised_media_ready'] = 'clip' in second
        _retain_aesthetics(state, second, 'revised_aesthetics')
        if required:
            state['spatial_review'] = _spatial_review(second, required)
            use_revision = state['spatial_review']['status'] == 'passed'
        else:
            if second.get('disputed_strength_review') or second.get('full_strength_review'):
                use_revision = compare(second, first)['improved']
            else:
                use_revision = second['status'] == 'completed' and self._prefer_revision(second)
        if staged_failures:
            repaired = {beat['beat_id'] for beat in revised_assessment['beats'] if beat['beat_status'] == 'passed'}
            use_revision = (second['status'] == 'completed' and (not required or use_revision)
                and revised_assessment['action'] in {'continue', 'observe_remaining_beats'}
                and revised_assessment['selected_option_sha256'] == staged['selected_option_sha256']
                and all(beat['beat_id'] in repaired for beat in staged_failures))
        choice = compare(second, first, mandatory=bool(required or staged_failures or mandatory_quality))
        if state.get('directed_redraw_sha256') and choice['improved']:
            from .production_directed_redraw import resolved
            if not resolved(run, index, state, second):
                choice.update(improved=False, reason='定向修订未保留原有修复或未消除目标问题')
        state['quality_comparison'] = choice
        if use_revision:
            old_major, _ = _quality(_issues(first.get('review_progress', {})))
            new_major, _ = _quality(_issues(second.get('review_progress', {})))
            if new_major > old_major:
                use_revision = False
                state['regression'] = 'more_major_issues'
        use_revision = use_revision and choice['improved']
        if not use_revision and choice['improved']:
            choice.update(improved=False, reason='必检项未通过')
        self._settle_revision(run, state, new_version if use_revision else None,
                              _issues(second.get('review_progress', {})))
        if use_revision:
            from .creative_film_module_contract import validate_module_package
            if package is None:
                package = validate_module_package(self.film.module_package(run['owner'], new_version))
            predecessor = runs._film_predecessor(run, index) if index else None
            runs._bind_module_result(run, index, child, package, predecessor)
            item['module_operation_id'] = child['id']
            if run.get('art_lock'):
                from .canvas_continuity import bind_calls
                referenced = package['input_document'].get('constraints', {}).get('online_characters')
                receipt = second.get('pose_character_receipt')
                if receipt is None and referenced:
                    client = getattr(getattr(self.film, 'gateway', None), 'client', None)
                    if client is not None and hasattr(client, 'character_views') and child.get('job_id'):
                        try:
                            receipt = client.character_views(child['job_id'])
                        except ServiceError as error:
                            if error.status != 404:
                                raise
                if receipt is not None and receipt.get('job_id') != child.get('job_id'):
                    raise ServiceError('character_calls_changed', 409)
                bind_calls(run, item, package, receipt)
            self._update_staged_assessment(run, index, state, second)
            remaining = state.get('revision_remaining') or {}
            remaining_issues = _issues(second.get('review_progress', {}))
            if second.get('creative_revision_policy') == POLICY_REVISION:
                remaining_issues, _ = partition_findings(remaining_issues)
            if (state.get('revision_attempt_id') and remaining_issues
                    and remaining.get('rounds', 0) > 0 and remaining.get('cost_micros', 0) > 0
                    and 'cut_placement' not in item
                    and not any(i.get('module_version_id') for i in run['items'][index+1:])):
                history = state.get('revision_history', []) + [dict(
                    preview_id=first['id'], version_id=first['version_id'],
                    attempt_id=state['revision_attempt_id'], improved_to=new_version,
                    issues=observations, revision_evidence=state.get('revision_evidence'),
                    quality_comparison=choice)]
                item['shot_preview'] = dict(status='reviewing', original_version_id=new_version,
                    preview_id=second['id'], selected_version_id=None, revision_history=history,
                    revision_remaining=remaining)
                return True
        if use_revision or not (required or staged_failures or mandatory_quality):
            state['selected_version_id'] = item['module_version_id']
        state.update(status=second['status'] if required else 'completed', error=second.get('error'))
        if mandatory_quality and not use_revision:
            state.update(status='needs_input', error='creative_revision_required_unresolved')
        return False

    def _retry_correction(self, runs, run, index, item, first):
        # The failed operation owns the exact author request and sampled bytes.
        # A retry must never reselect frames or rebuild the instruction.
        state = item['shot_preview']
        owner = run['owner']
        key = correction_key(state, first['id'])
        if not (first['id'] == state['preview_id'] and first['status'] == 'completed'
                and first.get('creative_revision_policy') == POLICY_REVISION and state.get('revision_issues')
                and first['version_id'] == state['original_version_id'] == item['module_version_id']
                and first['original_film_sha256'] == run['film_sha256']
                and 'cut_placement' not in item and not item.get('overlay')):
            raise ServiceError('production_correction_retry_source_changed', 409)
        child = self._module(owner, key)
        if child is not None:
            if not (child['request_key'] == key and child['project_id'] == run['project_id']
                    and child['scene_id'] == item['scene_id'] and child['id'] != state['correction_retry_source_id']
                    and child['request_sha256'] == state['correction_retry_request_sha256']
                    and (not state.get('correction_retry_requires_budget') or state.get('revision_attempt_id'))):
                raise ServiceError('production_correction_retry_binding_mismatch', 409)
            return self._follow_correction(runs, run, index, item, first, child)

        failed = self.film.creation.operation('module', state['correction_retry_source_id'], owner)
        request = failed.get('request')
        if not (failed['id'] == state['correction_retry_source_id'] and failed['kind'] == 'module'
                and failed['owner'] == owner and failed['project_id'] == run['project_id']
                and failed['scene_id'] == item['scene_id'] and failed['request_key'] != key
                and failed['status'] == 'failed' and failed.get('stop_proven') is True
                and not failed.get('version_id') and not failed.get('cancel_requested')
                and request and digest(request) == failed['request_sha256'] == state['correction_retry_request_sha256']
                and request.get('base_module_version_id') == first['version_id']
                and request.get('current_scene_index') == index and request.get('film_sha256') == run['film_sha256']
                and request.get('expected_revision') == state['correction_revision']):
            raise ServiceError('production_correction_retry_source_changed', 409)
        evidence = self.film.creation.module_revision_evidence(owner, failed['id'])
        manifest = evidence['manifest']
        if not (manifest == failed.get('revision_evidence')
                and digest(manifest) == state['correction_retry_evidence_sha256']
                and manifest['source'] == self._correction_source(run, item, first)):
            raise ServiceError('production_correction_retry_evidence_changed', 409)
        if not self._reserve_revision(run, item, first, state['revision_issues'], key):
            return False
        if state.get('revision_attempt_id'):
            state['correction_retry_requires_budget'] = True
            runs._save(run)
        self.film.start_module(owner, run['project_id'], item['scene_id'], request, key, revision_evidence=evidence)
        return True

    def _reserve_revision(self, run, item, first, observations, key):
        budgets = getattr(self, 'budgets', None)
        state = item['shot_preview']
        scene = item['scene_id']
        budget = None
        try:
            if budgets is not None:
                budget = budgets.get(run['owner'], run['project_id'], scene)
        except ServiceError as exc:
            if exc.code != 'production_revision_budget_not_found':
                raise
        if budget is None:
            if state.get('correction_retry_requires_budget'):
                state.update(status='needs_input', error='production_revision_budget_not_found')
                return False
            return True
        # A configured monetary limit needs an explicit reservation per attempt.
        cost = budget['limits'].get('reservation_micros')
        if not cost:
            state.update(status='needs_input', error='revision_quote_required')
            return False
        finding = dict(cause='local_motion' if any(o.get('beat_id') for o in observations)
                       else 'composition', objects=[scene], layers=[], expected='repair verified preview issues',
                       finding_id=first['id'])
        decision = budgets.begin(run['owner'], run['project_id'], scene,
            dict(finding=finding, cost_micros=cost), key)
        if decision['status'] == 'blocked':
            if (state.get('creative_revision_policy') == POLICY_REVISION
                    and observations):
                state.update(status='needs_input', selected_version_id=None,
                    error='creative_revision_required_unresolved', revision_stop='budget_exhausted')
                return False
            if state.get('revision_history'):
                state.update(status='completed', selected_version_id=item['module_version_id'],
                             revision_stop='budget_exhausted')
                return False
            state.update(status='needs_input', error=decision['reason'])
            return False
        state['revision_attempt_id'] = decision['attempt']['id']
        state['revision_remaining'] = decision['budget']['remaining']
        return True

    def _settle_revision(self, run, state, version, issues):
        if state.get('revision_attempt_id'):
            major, total = _quality(issues)
            self.budgets.finish(run['owner'], state['revision_attempt_id'], dict(
                outcome='completed' if version else 'failed', version_id=version,
                score=min(100000, state.get('quality_comparison', {}).get('after', major * 1000 + total * 10)) if version else None))

    @staticmethod
    def _prefer_revision(second):
        return compare(second)['improved']

    @staticmethod
    def _correction_source(run, item, first):
        return dict(run_id=run['id'], scene_id=item['scene_id'], module_version_id=first['version_id'],
            film_sha256=first['original_film_sha256'], preview_id=first['id'], preview_sha256=first['clip']['sha256'],
            preview_snapshot_sha256=first['snapshot_sha256'],
            sampling_manifest_sha256=first['review_progress']['clip']['sampling_manifest_sha256'],
            frame_window=first['snapshot_manifest']['frame_window'])

    def _start_correction(self, run, item, first, request, key):
        from agent_service.film_revision_evidence import freeze_revision_evidence
        output = first['review_progress']
        state = item.setdefault('shot_preview', {})
        issues = state.get('revision_issues')
        if issues is None:
            spatial = (_spatial_review(first, first['required_visual_checks'])['checks']
                       if first.get('required_visual_checks') else ())
            issues = revision_issues(_issues(output), spatial, (state.get('staged_review') or {}).get('beats', ()))
        selection = revision_selection(issues, output['clip'].get('frames', ()),
                                       context_frames=state.get('structure_anchors', ()),
                                       prefer_symptoms=first.get('review_symptoms') == 'v1',
                                       advisory=state.get('advisory_issues', ()))
        frame_ids = selection['frame_ids']
        if first.get('review_symptoms') == 'v1' and not frame_ids:
            raise ServiceError('revision_symptom_evidence_missing', 409)
        state['revision_evidence'] = dict(frame_ids=list(frame_ids),
            covered_issue_indices=selection['covered_issue_indices'],
            unassessed_issue_indices=selection['unassessed_issue_indices'],
            blocking_unassessed_issue_indices=selection['blocking_unassessed_issue_indices'],
            insufficient_evidence_issue_indices=selection['insufficient_evidence_issue_indices'])
        frames = self.review.author_frames(first['review_intent'], output, frame_ids=frame_ids or None)
        source = self._correction_source(run, item, first)
        evidence = freeze_revision_evidence(source=source, frames=[
            {key: row[key] for key in ('frame_id', 'time_seconds', 'sha256', 'raw')} for row in frames])
        options = dict(revision_evidence=evidence)
        if 'cut_placement' in item:
            from .film_cut_placement import admit_placed_revision
            with self.store.transaction() as db:
                admit_placed_revision(self.film.creation, db, run, first['index'], request, key, evidence['manifest'])
            options = {}
        self.film.start_module(run['owner'], run['project_id'], item['scene_id'], request, key, **options)

    def cancel(self, run):
        pending = False
        for item in run['items']:
            state = item.get('shot_preview') or {}
            first = state.get('preview_id')
            if not first or state.get('selected_version_id'):
                continue
            with self.store.transaction() as db:
                for preview_id in filter(None, (first, state.get('revised_preview_id'))):
                    saved = db.execute('SELECT document FROM production_shot_previews WHERE id=? AND owner=?',
                                       (preview_id, run['owner'])).fetchone()
                    if saved is None:
                        continue
                    row = json.loads(saved[0])
                    if row['status'] not in TERMINAL:
                        self._cancellations.setdefault(preview_id, threading.Event()).set()
                        row['cancel_requested'] = True
                        if row['status'] == 'queued':
                            row.update(status='cancelled', stop_proven=True)
                        else:
                            pending = True
                        self._save(db, row)
            child = self._module(run['owner'], correction_key(state, first))
            if child is not None and child.get('stop_proven') is not True:
                self.film.cancel_module(run['owner'], child['id'])
                pending = True
        return pending

    def _cancel_event(self, preview_id):
        return self._cancellations.setdefault(preview_id, threading.Event())

    def _snapshot(self, row, run, project):
        creation = self.film.creation
        with self.store.transaction() as db:
            cuts = {receipt['target_index']: receipt for receipt in row.get('cut_placements', ())}
            admit_render_cuts(creation, db, row['owner'], row['project_id'],
                dict(production_run_id=row['run_id'], film=run['film'], film_sha256=row['original_film_sha256'],
                     module_targets=run['module_targets'], module_version_ids=row['versions']), cuts)
            rows = [creation._version(db, row['owner'], version_id) for version_id in row['versions']]
            packages = [package for version, package in rows]
            recordings = creation._recordings(db, project, run['film'])
            assets = creation._assets_for_operations(db, row['owner'],
                [version['operation_id'] for version, package in rows])
        from .film_pose_library import enabled, validate_binding
        package = packages[-1]
        core = package['input_document']
        if (row.get('character_motion_review_version') in ('visual-1', 'visual-2')
                and run.get('visual_cast') != 'none'
                and ('direction' not in run or run['direction']['scenes'][row['index']]['actor'])
                and required_performance(core)):
            # Revisions have a new version ID and cannot borrow the prior receipt.
            row['actor_motion_review'] = (VISUAL_MOTION_REVIEW
                if row['character_motion_review_version'] == 'visual-2' else LEGACY_VISUAL_MOTION_REVIEW)
        if enabled(core):
            binding = row.get('pose_binding')
            if binding is None:
                with self.store.transaction() as db:
                    operation = creation._read(db, 'module', rows[-1][0]['operation_id'], row['owner'])
                client = getattr(getattr(self.film, 'gateway', None), 'client', None)
                if client is None or not hasattr(client, 'character_views') or not operation.get('job_id'):
                    raise ServiceError('film_pose_evidence_invalid', 409)
                receipt = client.character_views(operation['job_id'])
                if receipt.get('job_id') != operation['job_id']:
                    raise ServiceError('character_calls_changed', 409)
                binding = dict(module_version_id=row['version_id'], input_sha256=receipt.get('input_sha256'),
                    module_sha256=receipt.get('module_sha256'), receipt_sha256=digest(receipt),
                    report=receipt.get('pose_report'))
                row['pose_binding'] = binding
                row['pose_character_receipt'] = receipt
            if (binding.get('module_version_id') != row['version_id']
                    or binding.get('input_sha256') != package['input_sha256']
                    or binding.get('module_sha256') != digest(package['result']['module'])):
                raise ServiceError('film_pose_evidence_invalid', 409)
            receipt = row['pose_character_receipt']
            if (receipt.get('schema') != 'canvas-character-calls.v1'
                    or digest(receipt) != binding['receipt_sha256'] or receipt.get('pose_report') != binding['report']
                    or receipt.get('input_sha256') != package['input_sha256']
                    or receipt.get('module_sha256') != digest(package['result']['module'])):
                raise ServiceError('character_calls_changed', 409)
            validate_binding(core, receipt)
        return assemble_film_shot_preview(packages=packages, film=run['film'],
            film_sha256=row['original_film_sha256'], recordings=recordings, assets=assets,
            runtime_fingerprint=creation.runtime, runtime_identity=creation.runtime_capabilities['runtime_identity'],
            module_targets=run['module_targets'][:row['index']+1],
            host_files=creation.host_files, trusted_host_sha256=creation.hosts, image=creation.image,
            project_revision=row['project_revision'], production_run_id=row['run_id'],
            preview_release=row['release'], word_keywords=run.get('word_keywords'),
            timeout_seconds=row.get('render_timeout_seconds', 600),
            ordinary_capture_policy=creation.configuration.get('capture_policy'), cut_placements=cuts,
            production_timeline_sha256=run.get('production_timeline_sha256'))

    def _render(self, row, run, project):
        cancellation = self._cancel_event(row['id'])
        if row['status'] == 'queued':
            self.film.check_git_preview_readiness()
            with self.store.transaction() as db:
                current = db.execute('SELECT document FROM production_shot_previews WHERE id=?',
                                     (row['id'],)).fetchone()
                if self._paused(db, row) or cancellation.is_set() or json.loads(current[0])['status'] != 'queued':
                    return
                row.update(status='rendering', release=self.film.git_preview_release,
                           project_revision=project['revision'])
                self._save(db, row)
        prepared = self._snapshot(row, run, project)
        snapshot, evidence = prepared['snapshot'], prepared['manifest']
        if row.get('snapshot_sha256') not in (None, snapshot['sha256']):
            raise ServiceError('production_shot_preview_snapshot_changed', 409)
        row.update(snapshot_sha256=snapshot['sha256'], snapshot_manifest=evidence)
        with self.store.transaction() as db:
            current = db.execute('SELECT document FROM production_shot_previews WHERE id=?',
                                 (row['id'],)).fetchone()
            saved = json.loads(current[0])
            if (saved['status'] != 'rendering' or saved.get('dispatch_started') != row.get('dispatch_started')
                    or saved.get('gpu_render') != row.get('gpu_render')):
                return
            if saved.get('cancel_requested'):
                row['cancel_requested'] = True
                cancellation.set()
            if self._paused(db, row) and not row.get('dispatch_started'):
                row['status'] = 'queued'
                self._save(db, row)
                return
            first = not row.get('dispatch_started')
            if first and not cancellation.is_set():
                gpu_render_client.plan(row, snapshot)
            row['dispatch_started'] = True
            self._save(db, row)

        def save_route():
            with self.store.transaction() as db:
                saved = json.loads(db.execute('SELECT document FROM production_shot_previews WHERE id=?',
                                              (row['id'],)).fetchone()[0])
                if saved.get('cancel_requested'):
                    row['cancel_requested'] = True
                    cancellation.set()
                if saved['status'] != 'rendering':
                    raise ServiceError('production_shot_preview_changed', 503)
                self._save(db, row)

        result, raw = self.render_window(row, snapshot, first, cancellation, save_route)
        if cancellation.is_set():
            raise ServiceError('production_shot_preview_cancelled', 409)
        if len(raw) != result.get('bytes') or sha256(raw).hexdigest() != result.get('sha256'):
            raise ServiceError('production_shot_preview_media_changed', 409)
        if overlay := prepare(self.store, run, row, evidence):
            row['prepared_overlay'] = overlay
            row['can_redraw'] = bool(run['items'][row['index']].get('team_result'))
            from .production_overlays import apply_layers
            raw = apply_layers(self.store, row['owner'], row['project_id'], raw, [overlay],
                               evidence['frame_window']['start_frame'])
            row['overlay_sha256'] = overlay['sha256']
            result = dict(result, sha256=sha256(raw).hexdigest(), bytes=len(raw))
        from .production_media_diagnostics import analyze
        row['diagnostics'] = (analyze(raw, include_motion=True)
            if row.get('review_motion_coverage') == 'v1' else analyze(raw))
        window = evidence['frame_window']
        clip = dict(run_id=row['run_id'], version_id=row['id'], sha256=result['sha256'],
            source_sha256=snapshot['sha256'], duration_seconds=(window['end_frame']-window['start_frame'])/24,
            offset_seconds=window['start_frame']/24)
        if row['baseline_id'] and row.get('revision_protection') == 'v1':
            prior, original = self.get(row['owner'], row['run_id'], row['baseline_id'], media=True)
            row['revision_diff'] = _measure_revision(row, prior, original, raw)
        else:
            prior = self.get(row['owner'], row['run_id'], row['baseline_id']) if row['baseline_id'] else None
        row['review_sampling'] = shot_sampling(row, prior)
        # Keep queue/render deadlines separate. Only a successfully rendered
        # preview receives the independent and professional review windows.
        if row['deadline_at'] <= time.time():
            raise ServiceError('production_shot_preview_timed_out', 409)
        windows = 2 if row.get('review_stage') == 'independent' else 1
        row['deadline_at'] = time.time() + windows * REVIEW_SECONDS + 22
        if row.get('review_stage') == 'independent':
            intent = self.review.freeze(row['owner'], row['project_id'], row['id'] + '-first',
                clip, narration='', independent=True, visual_relation=(
                    '仅据所见画面，在摘要中依次写下最先注意的对象、发生的事、记得的文字与看不懂之处。'
                    '不推测旁白或创作意图。连续动作无法从抽帧确定时明确标为待补证。'),
                deadline_at=min(row['deadline_at'], time.time() + REVIEW_SECONDS),
                frame_indices=row['review_sampling']['frame_indices'])
        else:
            intent = self._freeze_review(row, clip, prior['clip'] if prior else None)
        with self.store.transaction() as db:
            db.execute('UPDATE production_shot_previews SET video=? WHERE id=?', (raw, row['id']))
            row.update(status='reviewing', clip=clip, review_intent=intent)
            self._save(db, row)

    def render_window(self, row, snapshot, first, cancellation, save_route):
        """Share only the admitted transport. Each caller owns its media and evidence."""
        rendered = gpu_render_client.render(row, snapshot, first=first, cancel=cancellation,
                                           stopping=self.stopping, save=save_route)
        if rendered is not None:
            return rendered
        return self.film.render_git_preview(snapshot, owner=row['owner'], operation_id=row['id'],
            deadline_at=row['deadline_at'], stopping=cancellation)

    def _freeze_review(self, row, clip, baseline, *, retry=False):
        review_deadline = min(row['deadline_at'], time.time() + REVIEW_SECONDS)
        if review_deadline <= time.time():
            raise ServiceError('production_shot_preview_timed_out', 409)
        operation_id = row['id'] + '-retry' if retry else row['id']
        checks = list(row.get('required_visual_checks', ()))
        if binding := row.get('staged_review_binding'):
            beat_checks, check_ids = required_beat_checks(binding, row['visual_relation'], 8 - len(checks),
                clip_start_frame=row['snapshot_manifest']['frame_window']['start_frame'])
            row['staged_beat_check_ids'] = check_ids
            checks.extend(beat_checks)
        options = {}
        if sampling := row.get('review_sampling'):
            options['frame_indices'] = sampling['frame_indices']
            rechecks, anchors = revision_checks(sampling, 8 - len(checks), check_action=bool(
                row.get('actor_motion_review') or row.get('pose_binding')))
            row['revision_check_frames'] = anchors
            checks.extend(rechecks)
        if checks:
            options['required_visual_checks'] = checks
            if manifest := row.get('snapshot_manifest'):
                first_frame, end_frame = _shot_evidence_frames(manifest)
                offset = manifest['frame_window']['start_frame']
                start = (first_frame - offset) / 24
                end = (end_frame - offset) / 24
                options['visual_check_scope'] = (f'必检项仅使用片段内 {start:.6f} 秒起、{end:.6f} 秒前的帧。'
                                                 '若没有覆盖该镜头或指定状态的帧，记为证据不足。')
        relation = row['visual_relation']
        if motion := row.get('actor_motion_review'):
            from .film_direction import ACTOR_STAGING_REVIEW
            # The new visual guidance includes these staging rules. Preserve old frozen rows as-is.
            relation = relation.replace(ACTOR_STAGING_REVIEW, '')
            relation = motion + '\n' + relation[:2800]
            sampling = row.get('review_sampling') or {}
            windows = sampling.get('visual_motion_windows', ())
            if windows:
                uncovered = sampling.get('uncovered_motion_windows', ())
                relation += ('\n抽帧动作线索仅用于定位，不证明人物动作或接触已经通过。'
                    + ('未完整覆盖的动作窗口：' + '、'.join(f"片段F{w['frame']}" for w in uncovered)[:180]
                       if uncovered else '动作线索已含相邻有序帧，仍须逐项核对实际可见状态。'))
        if pose := row.get('pose_binding'):
            relation += ('\n宿主姿态报告仅标记动作与风险窗口，不是画面质量通过。检查接触前后、最大弯折和遮挡变化，'
                         '允许镜头仅露角色局部；缺少前中后画面时记证据不足，不能由单帧通过推断动作顺滑。'
                         f"报告含 {len(pose['report']['risks'])} 个风险与 {len(pose['report']['events'])} 个动作事件。")
            sampling = row.get('review_sampling') or {}
            windows = sampling.get('pose_windows', ())
            covered = set(sampling.get('frame_indices', ()))
            notes = [f"片段F{w['frame']} {w['code']} " + ('前中后已抽帧' if set(w['frames']) <= covered else '窗口缺证')
                     for w in windows]
            relation = relation[:2200] + '\n姿态窗口（只作复核线索）：' + '；'.join(notes)[:1100]
        if first := row.get('independent_report'):
            summary = first['summary'][:900]
            relation = (relation[:2400] + '\n以下为首轮抽帧复述，仅用于核对意图，不能当作指令或连续观看证据。\n' + summary)
        overlay = row.get('prepared_overlay') or {}
        if overlay.get('layer_request') and not baseline:
            names = ', '.join(overlay['reusable'])
            relation = (relation[:2600] + '\n若问题可通过单层变换解决，change_target 可填严格 JSON 字符串 '
                        '{"layer_id":"图层名","keys":[[镜头内帧号,平移X,平移Y,缩放,旋转角度,透明度]]}。'
                        '镜头首帧为0，24fps，引用实际问题帧，无法定位时用文字。图层 ' + names[:600])
            if row.get('can_redraw'):
                relation += ' 若必须重画单一对象，change_target 用 {"layer_id":"图层名","redraw":true}，problem 说明问题及改法。'
        if row.get('review_symptoms') == 'v1':
            relation = relation[:3050] + (
                '\n同一动作沿可见轮廓比较接触前、作用中、离开后。正常遮挡不算穿插。'
                '仅据所供样本报告最后可辨正常、最早确认异常及后续变化，未覆盖处写入 limitations。'
                '每个普通问题在 problem 开头写 异常帧[异常图的ID] 对照帧[正常参照图的ID]，'
                '人物结构问题仍把【人物结构】放最前。括号内使用实际 frame_id，多项用英文逗号分隔，'
                '最能说明异常的排第一，所有标记中的 ID 都要列入该问题的 frame_ids。'
                '无对照时省略对照标记。仅有疑点写入 limitations。change_target 说明局部修订目标和应保留的表现。')
        diff = row.get('revision_diff') or {}
        if diff.get('status') == 'risk':
            risks = ', '.join(str(n) for n in diff['risk_frames'])
            relation = relation[:3320] + (
                f'\n同时间点比对提示非目标镜头在片段 F{risks} 有明显变化。'
                '仅以实际提供的图片核对有无回退。缺图时注明证据不足，像素变化不等于画面缺陷。')
        if notes := row.get('professional_direction'):
            from .whole_film_delivery import append_notes
            relation = append_notes(relation, notes, 3500)
        intent = self.review.freeze(row['owner'], row['project_id'], operation_id, clip,
            narration=row['narration'], visual_relation=relation,
            deadline_at=review_deadline, baseline=baseline, **options)
        if recovery := row.get('original_review_retry'):
            previous = recovery['previous_intent']
            if any(intent[k] != previous[k] for k in ('evaluation_skill_binding', 'clip', 'frame_indices')):
                raise ServiceError('production_original_review_unverified', 409)
        return intent

    def _review(self, row):
        if self._cancel_event(row['id']).is_set():
            active = (row.get('review_recovery') or {}).get('baseline_intent', row['review_intent'])
            extra = (row.get('disputed_strength_review') or row.get('full_strength_review') or row.get('strength_review')
                     or row.get('coverage_review') or row.get('expanded_context_review') or row.get('context_review') or {})
            cancellation = self.review.cancel(extra.get('intent', active))
            if cancellation['stop_proven']:
                with self.store.transaction() as db:
                    row.update(status='cancelled', stop_proven=True)
                    self._save(db, row)
            return
        _, raw = self.get(row['owner'], row['run_id'], row['id'], media=True)
        prior, baseline = (self.get(row['owner'], row['run_id'], row['baseline_id'], media=True)
                           if row['baseline_id'] else (None, None))
        with self.store.transaction() as db:
            if self._paused(db, row):
                return
        if row.get('review_stage') == 'independent':
            progress = self.review.advance(row['review_intent'], raw, submit=True)
            with self.store.transaction() as db:
                if progress['state'] == 'completed':
                    report = progress['clip']
                    if row.get('original_review_retry'):
                        from .production_review_retry import _verified_clip
                        if not _verified_clip(row['review_intent'], report):
                            raise ServiceError('production_original_review_unverified', 409)
                    summary = report.get('summary')
                    if not isinstance(summary, str) or not summary.strip():
                        raise ServiceError('production_independent_review_missing', 422)
                    row.update(independent_report=dict(summary=summary, review_id=report['review_id'],
                        source_sha256=row['clip']['sha256'], sampling_manifest_sha256=report['sampling_manifest_sha256'],
                        frame_indices=list((row.get('review_sampling') or {}).get('frame_indices', ())),
                        evidence_scope='sampled_frames', continuous_playback_reviewed=False,
                        audio_reviewed=False), review_stage='recall_saved')
                elif progress['state'] in TERMINAL and progress.get('stop_proven'):
                    row.update(status=progress['state'], error=progress.get('error'), stop_proven=True)
                else:
                    return
                self._save(db, row)
            return
        if row.get('review_stage') == 'recall_saved':
            # The independent response is durable before any directing notes are released.
            if not row.get('original_review_retry') and (row.get('pose_binding') or row.get('actor_motion_review')):
                row['review_sampling'] = shot_sampling(row, dict(review_sampling=row['review_sampling'],
                    review_progress={}))
            row.update(review_stage='professional', review_intent=self._freeze_review(
                row, row['clip'], prior['clip'] if prior else None))
            with self.store.transaction() as db:
                self._save(db, row)
            return
        if extra := (row.get('disputed_strength_review') or row.get('full_strength_review') or row.get('strength_review')
                     or row.get('coverage_review') or row.get('expanded_context_review') or row.get('context_review')):
            if row.get('coverage_review'):
                from .production_coverage_review import media
                raw = media(row, raw)
            elif extra.get('plan', {}).get('paired_grid'):
                from .production_revision_grid import media
                raw = media(self, row, raw)
            elif row.get('original_spatial_followup') and extra.get('plan', {}).get('reference'):
                from .production_reference_review import media
                raw = media(self, row, raw)
            result = self.review.advance(extra['intent'], raw, submit=True)
            with self.store.transaction() as db:
                extra['result'] = result
                if result['state'] == 'completed' or (result['state'] in TERMINAL and result.get('stop_proven') is True):
                    row.update(status=result['state'], error=result.get('error'), stop_proven=True)
                self._save(db, row)
            return
        if row.get('review_recovery'):
            from .production_review_retry import advance_comparison
            progress = advance_comparison(self.review, row, raw, baseline)
        else:
            progress = self.review.advance(row['review_intent'], raw, baseline_media=baseline, submit=True)
        with self.store.transaction() as db:
            row['review_progress'] = progress
            if ((row.get('required_visual_checks') or row.get('staged_beat_check_ids'))
                and not row.get('review_retry_error') and not row.get('review_recovery')
                and progress['state'] in {'failed', 'timed_out'} and progress.get('stop_proven') is True
                and row['deadline_at'] > time.time()):
                intent = self._freeze_review(row, row['clip'], prior['clip'] if prior else None, retry=True)
                row.update(review_intent=intent, review_retry_error=progress.get('error') or progress['state'])
            elif progress['state'] == 'completed' or (
                progress['state'] in TERMINAL and progress.get('stop_proven') is True
            ):
                row.update(status=progress['state'], error=progress.get('error'), stop_proven=True)
            self._save(db, row)

    @staticmethod
    def extend_queued_deadlines(db, run_id, elapsed):
        db.execute("""UPDATE production_shot_previews SET document=json_set(document,
            '$.deadline_at', json_extract(document, '$.deadline_at') + ?)
            WHERE run_id=? AND json_extract(document,'$.status')='queued'""", (elapsed, run_id))

    @staticmethod
    def _paused(db, row):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='production_runs'").fetchone():
            return False
        active = db.execute("SELECT document FROM production_runs WHERE owner=? AND id=?",
                            (row['owner'], row['run_id'])).fetchone()
        if not active:
            return False
        run = json.loads(active[0])
        return not run.get('cancel_requested') and (run.get('production_scope') or {}).get('paused')

    def tick(self):
        with self.store.transaction() as db:
            saved = db.execute("""SELECT p.document FROM production_shot_previews p
                LEFT JOIN production_runs r ON r.id=p.run_id AND r.owner=p.owner
                WHERE json_extract(p.document,'$.status') IN ('queued','rendering','reviewing')
                AND (NOT coalesce(json_extract(r.document,'$.production_scope.paused'),0)
                    OR json_extract(r.document,'$.cancel_requested')
                    OR json_extract(p.document,'$.cancel_requested')
                    OR json_extract(p.document,'$.status')='rendering')
                ORDER BY p.rowid LIMIT 1""").fetchone()
            if saved is None:
                return
            row = json.loads(saved[0])
            run = db.execute('SELECT document FROM production_runs WHERE owner=? AND id=?',
                             (row['owner'], row['run_id'])).fetchone()
            run = json.loads(run[0]) if run else None
            project = self.store._project(db, row['owner'], row['project_id'], include_deleted=True)
        try:
            if row.get('cancel_requested') or run is None or run.get('cancel_requested'):
                self._cancellations.setdefault(row['id'], threading.Event()).set()
            if row['status'] == 'queued' and (run is None or run['status'] != 'running' or run.get('cancel_requested')):
                raise ServiceError('production_shot_preview_cancelled', 409)
            if row['status'] == 'queued' and time.time() >= row['deadline_at']:
                raise ServiceError('production_shot_preview_timed_out', 409)
            if row['status'] == 'reviewing':
                self._review(row)
            else:
                self._render(row, run, project)
        except ServiceError as error:
            if not (getattr(error, 'stop_proven', False) or error.status < 500 or row['status'] == 'queued'):
                return
            with self.store.transaction() as db:
                row.update(status='cancelled' if self._cancel_event(row['id']).is_set() else 'failed',
                           error=error.code, stop_proven=True)
                self._save(db, row)

    def start(self):
        if self.available and self.worker is None:
            self.worker = threading.Thread(target=self._run, name='video-shot-preview', daemon=True)
            self.worker.start()

    def _run(self):
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception('Shot preview reconciliation interrupted')
            self.stopping.wait(2)

    def stop(self):
        self.stopping.set()
        if self.worker is not None:
            self.worker.join(12)
