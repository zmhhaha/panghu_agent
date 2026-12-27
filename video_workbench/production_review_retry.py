"""Recover one stopped professional comparison without redrawing either shot."""
import hashlib
import json
import time

from agent_service.contracts import digest
from .production_clip_review import ProductionClipReview, _media_bytes
from .production_correction_retry import require

HISTORY = 'professional_review_retries'
SCHEMA = 'video.professional-review-retry.v1'
REVIEW_SECONDS = 1199
LEGACY_SECONDS = 599


def _seconds(receipt):
    value = receipt.get('review_seconds', LEGACY_SECONDS)
    require(value in (LEGACY_SECONDS, REVIEW_SECONDS))
    return value


def history(run):
    rows = run.get(HISTORY, [])
    for entry in rows:
        require(entry['schema'] == SCHEMA and entry['run_id'] == run['id']
                and entry['sha256'] == digest({k: v for k, v in entry.items() if k != 'sha256'}))
    return rows


def inspect_review(db, run, index, child, *, recordings, prefix):
    """The common correction preflight already proves the base, frames and recordings."""
    item = run['items'][index]
    state = item['shot_preview']
    preview_id = state['revised_preview_id']
    # Closed per-attempt budgets require a separate settlement policy.
    require(not state.get('revision_attempt_id') and not state.get('revision_remaining'))
    previous = [r for r in history(run) if r['preview_id'] == preview_id]
    record = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                        (preview_id, run['owner'], run['id'])).fetchone()
    require(record and record[1])
    row = json.loads(record[0])
    require(row['id'] == preview_id and row['baseline_id'] == state['preview_id']
            and row['owner'] == run['owner'] and row['project_id'] == run['project_id']
            and row['project_revision'] == state['correction_revision']
            and row['run_id'] == run['id'] and row['original_film_sha256'] == run['film_sha256']
            and row['index'] == index and row['scene_id'] == item['scene_id']
            and row['version_id'] == child['version_id'] != item['module_version_id']
            and row.get('stop_proven') is True
            and not row.get('cancel_requested')
            and row.get('review_stage') == 'professional' and row.get('independent_report')
            and row.get('review_intent') and row.get('review_progress'))
    intent, progress = row['review_intent'], row['review_progress']
    ProductionClipReview._check_intent(intent)
    key = ProductionClipReview._identity(intent, 'clip')
    base = json.loads(db.execute('SELECT document FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                                (state['preview_id'], run['owner'], run['id'])).fetchone()[0])
    require(intent['owner'] == row['owner'] and intent['project_id'] == row['project_id']
            and intent['clip'] == row['clip'] and intent['baseline'] == base['clip']
            and row['clip']['sha256'] == hashlib.sha256(record[1]).hexdigest()
            and intent.get('frame_indices') == row.get('review_sampling', {}).get('frame_indices')
            and intent.get('frame_indices'))
    if row.get('disputed_strength_review'):
        receipt = _strength_receipt(row, base, state, previous, recordings, prefix, disputed=True)
        _check_assessments(run, index, state, base, row)
        return row, None, _selection(row, base, receipt, child)
    if row.get('full_strength_review'):
        receipt = _strength_receipt(row, base, state, previous, recordings, prefix, full=True)
        _check_assessments(run, index, state, base, row)
        return row, None, _selection(row, base, receipt, child)
    if row.get('strength_review'):
        require(not any(t.get('full_strength_review') for t in previous))
        receipt = _strength_receipt(row, base, state, previous, recordings, prefix)
        _check_assessments(run, index, state, base, row)
        from .production_strength_review import full_plan
        proposal = full_plan(row, base)
        if proposal:
            return row, proposal, None
        choice = _selection(row, base, receipt, child)
        return row, None, choice
    if (row['status']=='failed' and row.get('error')=='animation_observation_image_budget'
            and state.get('directed_redraw_sha256')
            and (row.get('context_review') or {}).get('plan',{}).get('paired_grid')):
        from .production_revision_grid import recover
        return recover(db, run, row, record[1], previous, prefix, recordings)
    if row.get('status') == 'completed':
        from .production_context_review import expanded_plan, plan as context_plan
        from .production_strength_review import MISSING, plan, disputed_plan
        from .production_preview_choice import compare
        if row.get('context_review'):
            if not row.get('expanded_context_review') and _uncertain_context(row):
                prior = [r for r in previous if r.get('context_review')]
                require(len(prior) == 1 and not any(r.get('expanded_context') for r in previous))
                receipt = prior[0]
                extra = row['context_review']
                require(receipt['index'] == index and receipt['version_id'] == row['version_id']
                        and receipt['expected_revision'] == row['project_revision']
                        and receipt['prefix_sha256'] == digest(prefix) and receipt['recordings_sha256'] == digest(recordings)
                        and receipt['operation_id'] == extra['intent']['operation_id']
                        and receipt['previous_review_id'] == progress['clip']['review_id']
                        and receipt['plan_sha256'] == digest(extra['plan'])
                        and extra['intent']['deadline_at'] == row['deadline_at'] == receipt['resumed_at'] + _seconds(receipt))
                proposal = expanded_plan(row)
                require(proposal and set(proposal['frame_indices']) - set(extra['plan']['frame_indices']))
                return row, proposal, None
            require(verified_context(row))
        elif context := (dict(required_frames={c['id']:[] for c in row['required_visual_checks']})
                         if row.get('paired_recheck') else expanded_plan(row) or context_plan(row)):
            require(not any(r.get('context_review') for r in previous)
                    and progress.get('state') == 'completed'
                    and progress.get('comparison', {}).get('aligned_frames')
                    and _verified_clip(intent, progress['clip']))
            if state.get('directed_redraw_sha256'):
                from .production_revision_grid import prepare
                context = prepare(db, run, row, record[1], context)
            return row, context, None
        require(not row.get('disputed_strength_review')
                and not any(r.get('strength_review') or r.get('disputed_strength') for r in previous)
                and progress.get('state') == 'completed'
                and state.get('quality_comparison', {}).get('reason') == MISSING
                and compare(row, base, mandatory=True)['reason'] == MISSING)
        proposal = plan(row, base)
        if not proposal:
            _check_assessments(run, index, state, base, row)
            if disputed := disputed_plan(row, base):
                return row, dict(disputed=disputed), None
        require(proposal)
        return row, proposal, None
    if progress.get('target') == 'baseline':
        _check_baseline_timeout(row, previous, recordings, prefix)
        return row, None, None
    require(row.get('status') == 'timed_out'
            and progress.get('state') == 'timed_out' and progress.get('stop_proven') is True
            and progress.get('target') == 'clip' and progress.get('sampling_id') == 'clip-sample-' + key
            and progress.get('review_id') == 'clip-review-' + key)
    if previous:
        # Only a stopped first-side timeout can be reopened once more. Do not
        # discard a completed side or start a second overlapping comparison.
        require(len(previous) == 1)
        _check_first_timeout(row, previous[0], recordings, prefix)
    else:
        require(not row.get('review_recovery') and intent['operation_id'] in (preview_id, preview_id + '-retry'))
    return row, None, None


def _freeze_context(row, proposal, deadline):
    if proposal.get('paired_grid'):
        from .production_revision_grid import freeze
        return freeze(row, proposal, deadline)
    intent = dict(row['review_intent'], operation_id=row['id'] + '-context', baseline=None, deadline_at=deadline,
                  frame_indices=proposal['frame_indices'], required_visual_checks=proposal['checks'],
                  visual_check_scope='只核对补查项目。保留各镜头的可见边界，按本批实际画面取证。')
    intent.pop('sha256')
    intent['sha256'] = digest(intent)
    return dict(intent=intent, plan=proposal, comparison_sha256=digest(row['review_progress']))


def _freeze_expanded(row, proposal, deadline):
    extra = _freeze_context(row, proposal, deadline)
    extra['intent'] = _window(extra['intent'], deadline, row['id'] + '-other-shots')
    extra['previous_sha256'] = digest(row['context_review'])
    return extra


def _bound_context(row, proposal, *, expanded=False):
    extra = row.get('expanded_context_review' if expanded else 'context_review') or {}
    result = extra.get('result') or {}
    report = result.get('clip') or {}
    intent = extra.get('intent') or {}
    freeze = _freeze_expanded if expanded else _freeze_context
    if (not proposal or result.get('state') != 'completed' or not intent or result.get('comparison') is not None
            or row['review_intent'].get('clip') != row.get('clip')
            or dict(freeze(row, proposal, intent.get('deadline_at')), result=result) != extra
            or not _verified_clip(row['review_intent'], row['review_progress']['clip'])
            or not _verified_clip(intent, report)):
        return {}
    return report


def _uncertain_context(row):
    """A second context request needs actual missing evidence, never a negative result."""
    from .production_context_review import plan
    proposal = plan(row)
    report = _bound_context(row, proposal)
    checks = report.get('visual_checks') or []
    return (checks and report.get('issues') == []
            and all(a['status'] != 'visible_harm' for a in report.get('aesthetics', {}).values())
            and len(checks) == len(proposal['checks'])
            and {c['id'] for c in checks} == set(proposal['required_frames'])
            and all(c['status'] == 'insufficient_evidence' for c in checks))


def verified_context(row):
    if (row.get('context_review') or {}).get('plan', {}).get('paired_grid'):
        from .production_revision_grid import verified
        return verified(row)
    """Keep historical single-gap and multi-shot evidence independently verifiable."""
    from .production_context_review import plan, passed, expanded_plan, expanded_passed
    if row.get('original_spatial_followup'):
        if row.get('coverage_review'):
            from .production_coverage_review import verified
            return verified(row)
        if (row.get('context_review') or {}).get('plan', {}).get('reference'):
            from .production_reference_review import verified
            return verified(row)
        from .production_context_review import original_plan, original_passed
        contact = (row.get('context_review') or {}).get('plan', {}).get('contact_frames')
        proposal = original_plan(row, contact_frames=contact)
        report = _bound_context(row, proposal)
        return report if report and original_passed(row, proposal, report) else {}
    if row.get('expanded_context_review'):
        if not _uncertain_context(row):
            return {}
        proposal = expanded_plan(row)
        report = _bound_context(row, proposal, expanded=True)
        return report if report and expanded_passed(row, proposal, report) else {}
    proposal = plan(row)
    if report := _bound_context(row, proposal):
        return report if passed(row, proposal, report) else {}
    initial = {k:v for k,v in row.items() if k != 'context_review'}
    proposal = expanded_plan(initial)
    report = _bound_context(row, proposal)
    return report if report and expanded_passed(initial, proposal, report) else {}


def _verified_clip(intent, clip):
    """Check that the saved result is for this exact revision, clock and skill pair."""
    key = ProductionClipReview._identity(intent, 'clip')
    source = {k: intent['clip'][k] for k in ('run_id', 'version_id', 'sha256')}
    binding = intent['evaluation_skill_binding']
    return (clip.get('state') == 'completed' and clip.get('stop_proven') is True
            and clip.get('source') == source and clip.get('sampling_id') == 'clip-sample-' + key
            and clip.get('review_id') == 'clip-review-' + key
            and clip.get('model_frame_receipt_sha256') and clip.get('sampling_manifest_sha256')
            and clip.get('evaluation_skill_sha256') == binding['sha256']
            and clip.get('aesthetics_skill_sha256') == binding['aesthetics']['sha256']
            and [round(f['time_seconds'] * 24) for f in clip.get('frames', ())] == intent['frame_indices'])


def _baseline_id(identity, old):
    """Stable, bounded IDs for the baseline, its legacy migration and empty responses."""
    if old['review_progress']['state'] == 'failed':
        count = 1
        while 'previous_baseline' in old:
            old = old['previous_baseline']
            count += old['review_progress']['state'] == 'failed'
            require(count <= 2)
        return identity + '-baseline-failed-' + str(count)
    return identity + ('-baseline-extended' if 'previous_baseline' in old else '-baseline')


def _check_baseline_timeout(row, previous, recordings, prefix):
    """Prove the retained revision and the whole stopped baseline chain."""
    recovery = row.get('review_recovery') or {}
    progress = row['review_progress']
    failed = row['status'] == 'failed'
    if failed:
        require(not progress.get('error') and not row.get('error')
                and set(progress) <= {'state', 'review_id', 'sampling_id', 'target', 'stop_proven', 'error'}
                and sum(bool(r.get('empty_baseline')) for r in previous) < 2)
    else:
        require(row['status'] == 'timed_out')
    if 'previous_baseline' in recovery:
        # A pre-upgrade short-window baseline can migrate exactly once. Prove
        # the original timeout chain and retained report before any new call.
        require(2 <= len(previous) <= 5 and set(recovery) == {
            'previous', 'clip', 'baseline_intent', 'previous_baseline', 'retained_clip_sha256'})
        receipt, old = previous[-1], recovery['previous_baseline']
        require(receipt.get('baseline_only') and (failed or _seconds(receipt) == LEGACY_SECONDS)
                and bool(receipt.get('empty_baseline')) == (old['review_progress']['state'] == 'failed')
                and receipt['index'] == row['index'] and receipt['version_id'] == row['version_id']
                and receipt['expected_revision'] == row['project_revision']
                and receipt['previous_sha256'] == digest(old)
                and receipt['prefix_sha256'] == digest(prefix) and receipt['recordings_sha256'] == digest(recordings)
                and receipt['operation_id'] == _baseline_id(row['id'], old)
                and receipt['previous_review_id'] == old['review_progress']['review_id']
                and old['stop_proven'] is True and old['review_intent'] == row['review_intent']
                and old['review_progress']['target'] == 'baseline'
                and receipt['retained_clip_sha256'] == recovery['retained_clip_sha256'] == digest(recovery['clip']))
        prior = dict(previous=recovery['previous'], clip=recovery['clip'], baseline_intent=old['baseline_intent'])
        if 'previous_baseline' in old:
            prior.update(previous_baseline=old['previous_baseline'], retained_clip_sha256=digest(recovery['clip']))
        _check_baseline_timeout(dict(row, status=old['review_progress']['state'], error=old.get('error'),
                                     review_progress=old['review_progress'], review_recovery=prior,
                                     deadline_at=old['deadline_at']), previous[:-1], recordings, prefix)
        progress = row['review_progress']
        other = recovery['baseline_intent']
        key = ProductionClipReview._identity(other, 'baseline')
        require(row['deadline_at'] == receipt['resumed_at'] + _seconds(receipt)
                and other == _window(row['review_intent'], row['deadline_at'], receipt['operation_id'])
                and row['status'] == progress.get('state') and progress.get('stop_proven') is True
                and progress.get('sampling_id') == 'clip-sample-' + key
                and progress.get('review_id') == 'clip-review-' + key)
        return
    require(set(recovery) == {'previous', 'clip', 'baseline_intent'}
            and len(previous) in (1, 2)
            and not any(r.get('baseline_only') or r.get('strength_review') or r.get('selection_only')
                        for r in previous))
    receipt = previous[-1]
    old, intent = recovery['previous'], row['review_intent']
    prior = old['review_intent']
    ProductionClipReview._check_intent(prior)
    if len(previous) == 2:
        _check_first_timeout(dict(row, review_recovery=old['review_recovery'], review_intent=prior,
                                  deadline_at=old['deadline_at']), previous[0], recordings, prefix)
    require(receipt['index'] == row['index'] and receipt['version_id'] == row['version_id']
            and receipt['expected_revision'] == row['project_revision']
            and receipt['prefix_sha256'] == digest(prefix) and receipt['recordings_sha256'] == digest(recordings)
            and receipt['operation_id'] == row['id'] + ('-resume-2' if len(previous) == 2 else '-resume')
            and receipt['previous_sha256'] == digest(old) and old['stop_proven'] is True
            and receipt['previous_review_id'] == old['review_progress']['review_id']
            and row['deadline_at'] == receipt['resumed_at'] + 2 * _seconds(receipt) + 22
            and intent == _window(prior, receipt['resumed_at'] + _seconds(receipt), receipt['operation_id'])
            and _verified_clip(intent, recovery['clip']))
    other, progress = recovery['baseline_intent'], row['review_progress']
    key = ProductionClipReview._identity(other, 'baseline')
    require(other == _window(intent, other['deadline_at'], intent['operation_id'])
            and receipt['resumed_at'] < other['deadline_at'] <= row['deadline_at']
            and progress.get('state') == row['status'] and progress.get('stop_proven') is True
            and progress.get('sampling_id') == 'clip-sample-' + key
            and progress.get('review_id') == 'clip-review-' + key)


def _check_first_timeout(row, receipt, recordings, prefix):
    recovery = row.get('review_recovery') or {}
    require(set(recovery) == {'previous'} and not receipt.get('strength_review')
            and not receipt.get('selection_only') and receipt['index'] == row['index']
            and receipt['version_id'] == row['version_id'] and receipt['expected_revision'] == row['project_revision']
            and receipt['prefix_sha256'] == digest(prefix) and receipt['recordings_sha256'] == digest(recordings)
            and receipt['operation_id'] == row['id'] + '-resume'
            and receipt['previous_sha256'] == digest(recovery['previous']))
    original = recovery['previous']['review_intent']
    ProductionClipReview._check_intent(original)
    old = recovery['previous']['review_progress']
    previous_key = ProductionClipReview._identity(original, 'clip')
    require(original['operation_id'] in (row['id'], row['id'] + '-retry')
            and recovery['previous']['stop_proven'] is True and old.get('stop_proven') is True
            and old.get('state') == 'timed_out' and old.get('target') == 'clip'
            and old.get('review_id') == receipt['previous_review_id'] == 'clip-review-' + previous_key
            and old.get('sampling_id') == 'clip-sample-' + previous_key
            and row['deadline_at'] == receipt['resumed_at'] + 2 * _seconds(receipt) + 22
            and row['review_intent'] == _window(original, receipt['resumed_at'] + _seconds(receipt), receipt['operation_id']))


def _strength_receipt(row, base, state, previous, recordings, prefix, *, disputed=False, full=False):
    from .production_strength_review import DISPUTE, FULL_MISSING, MISSING, disputed_plan, freeze, plan

    reason = FULL_MISSING if full else DISPUTE if disputed else MISSING

    require(not any(r.get('selection_only') for r in previous)
            and state.get('quality_comparison') == dict(improved=False, reason=reason)
            and all(p.get('status') == 'completed' and p.get('stop_proven') is True
                    and not p.get('cancel_requested') and p['review_progress'].get('state') == 'completed'
                    for p in (row, base)))
    receipts = [r for r in previous if r.get('strength_review') or r.get('disputed_strength')]
    require(len(receipts) == 1)
    receipt = receipts[0]
    require(receipt.get('disputed_strength' if disputed else 'strength_review') is True)
    extra = row['disputed_strength_review' if disputed else 'strength_review']
    intent = extra.get('intent') or {}
    result = extra.get('result') or {}
    proposal = disputed_plan(row, base) if disputed else plan(row, base)
    freeze_review = _freeze_disputed if disputed else freeze
    require(proposal and receipt['index'] == row['index'] and receipt['version_id'] == row['version_id']
            and receipt['expected_revision'] == row['project_revision']
            and receipt['prefix_sha256'] == digest(prefix) and receipt['recordings_sha256'] == digest(recordings)
            and receipt['plan_sha256'] == digest(proposal)
            and receipt['previous_review_id'] == row['review_progress']['clip']['review_id']
            and receipt['operation_id'] == intent.get('operation_id') == row['id'] + ('-disputed' if disputed else '-strengths')
            and intent.get('deadline_at') == receipt['resumed_at'] + _seconds(receipt)
            and (full or row['deadline_at'] == intent['deadline_at'])
            and extra == dict(freeze_review(row, proposal, intent['deadline_at']), result=result)
            and result.get('state') == 'completed' and (result.get('clip') or {}).get('stop_proven') is True)
    if full:
        final = [r for r in previous if r.get('full_strength_review')]
        require(len(final) == 1 and final[0] == previous[-1] and receipt != final[0])
        final = final[0]
        complete = row['full_strength_review']
        require(all(final[k] == receipt[k] for k in ('index', 'version_id', 'expected_revision',
                    'prefix_sha256', 'recordings_sha256'))
                and final['prior_strength_sha256'] == digest(extra)
                and final['previous_review_id'] == result['clip']['review_id']
                and final['plan_sha256'] == digest(complete['plan'])
                and final['operation_id'] == complete['intent']['operation_id'] == row['id'] + '-full-strengths'
                and final['resumed_at'] + _seconds(final) == row['deadline_at'] == complete['intent']['deadline_at']
                and _verified_clip(intent, result['clip']))
        return final
    return receipt


def _selection(row, base, receipt, child):
    """Re-evaluate a closed, authenticated citation check once, without new work."""
    from .production_preview_choice import compare
    choice = compare(row, base, mandatory=True)
    require(choice.get('improved') is True)
    if receipt.get('full_strength_review'):
        report = row['full_strength_review']['result']['clip']
        require(choice['after'] < choice['before'] and choice.get('advisory_dimensions')
                and choice['full_strength_review_id'] == report['review_id'])
    elif receipt.get('disputed_strength'):
        report = row['disputed_strength_review']['result']['clip']
        axis, = choice['advisory_dimensions']
        require(choice['after'] < choice['before'] and choice['disputed_review_id'] == report['review_id']
                and report['aesthetics'][axis]['status'] == 'advisory')
    else:
        require(choice.get('followup_issue_ids')
                and choice.get('followup_review_id') == row['strength_review']['result']['clip']['review_id'])
    return dict(comparison=choice, prior_sha256=digest(base), revised_sha256=digest(row),
                operation_sha256=digest(child), strength_sha256=receipt['sha256'])


def _freeze_full_strength(row, proposal, deadline):
    from .production_strength_review import freeze
    extra = freeze(row, proposal, deadline)
    extra['intent'] = _window(extra['intent'], deadline, row['id'] + '-full-strengths')
    extra['prior_strength_sha256'] = digest(row['strength_review'])
    return extra


def verified_full_strength(row, base):
    from .production_strength_review import full_confirmed, full_plan
    extra = row.get('full_strength_review') or {}
    intent, result = extra.get('intent') or {}, extra.get('result') or {}
    proposal = extra.get('plan')
    return (proposal and (not base or full_plan(row, base) == proposal)
            and extra == dict(_freeze_full_strength(row, proposal, row['deadline_at']), result=result)
            and _verified_clip(intent, result.get('clip') or {}) and full_confirmed(row, base))


def _freeze_disputed(row, proposal, deadline):
    from .production_strength_review import freeze
    extra = freeze(row, proposal, deadline)
    extra['intent'] = _window(extra['intent'], deadline, row['id'] + '-disputed')
    return extra


def verified_dispute(row, base):
    from .production_strength_review import disputed_confirmed
    extra = row.get('disputed_strength_review') or {}
    intent, result = extra.get('intent') or {}, extra.get('result') or {}
    return (base and not row.get('strength_review') and not row.get('full_strength_review')
            and extra.get('plan') and extra == dict(
                _freeze_disputed(row, extra['plan'], row['deadline_at']), result=result)
            and _verified_clip(intent, result.get('clip') or {}) and disputed_confirmed(row, base))


def _check_assessments(run, index, state, first, second):
    from .production_shot_previews import _spatial_review
    from .staged_preview_evidence import assess_preview, preview_binding
    required = run['frozen']['scenes'][index].get('spatial_review', [])
    if required:
        spatial = _spatial_review(second, required)
        require(spatial['status'] == 'passed' and spatial == state.get('spatial_review'))
    if 'staged_review' in run:
        require(first.get('staged_review_binding') == preview_binding(run, index))
        before, _ = assess_preview(first['staged_review_binding'], first)
        after, _ = assess_preview(second['staged_review_binding'], second)
        needed = {b['beat_id'] for b in before['beats'] if b['beat_status'] == 'needs_revision'}
        passed = {b['beat_id'] for b in after['beats'] if b['beat_status'] == 'passed'}
        require(before == state.get('staged_review') and after == state.get('revised_staged_review')
                and after['selected_option_sha256'] == before['selected_option_sha256']
                and after['action'] in {'continue', 'observe_remaining_beats'} and needed <= passed)


def retained_selection(previews, run, index, item):
    """Read both already-rendered previews. A missing row must not reserve a new preview."""
    from .production_correction_retry import correction_key
    from .production_preview_choice import compare
    state = item['shot_preview']
    receipts = [r for r in history(run) if r['sha256'] == state['selection_receipt_sha256']]
    require(len(receipts) == 1)
    receipt = receipts[0]
    require(receipt.get('selection_only') and receipt['index'] == index
            and receipt['preview_id'] == state.get('revised_preview_id'))
    first, _ = previews.get(run['owner'], run['id'], state['preview_id'], media=True)
    second, _ = previews.get(run['owner'], run['id'], receipt['preview_id'], media=True)
    with previews.store.transaction() as db:
        record = db.execute('SELECT document FROM film_module_operations WHERE owner=? AND project_id=? AND idem=?',
                            (run['owner'], run['project_id'], correction_key(state, first['id']))).fetchone()
    require(record)
    child = json.loads(record[0])
    proof = receipt['selection']
    require(child and child['id'] == state['correction_operation_id']
            and digest(child) == proof['operation_sha256']
            and digest(first) == proof['prior_sha256'] and digest(second) == proof['revised_sha256']
            and compare(second, first, mandatory=True) == proof['comparison']
            and proof['comparison']['improved'] is True)
    _check_assessments(run, index, state, first, second)
    return first, child, second


def _resume_selection(runs, db, run, material, expected_revision, idem):
    index, row = material['index'], material['review']
    state = run['items'][index]['shot_preview']
    receipt = dict(schema=SCHEMA, request_id=idem, expected_revision=expected_revision,
                   run_id=run['id'], index=index, preview_id=row['id'], version_id=row['version_id'],
                   selection_only=True, selection=material['selection'], previous_finished_at=run['finished_at'],
                   previous_comparison=state['quality_comparison'], resumed_at=time.time())
    receipt['sha256'] = digest(receipt)
    run.setdefault(HISTORY, []).append(receipt)
    state.update(status='comparing', error=None, selection_receipt_sha256=receipt['sha256'])
    run.update(status='queued', error=None, finished_at=None)
    runs._write(db, run)
    return runs.public(run, current=True)


def _window(intent, deadline, operation_id):
    value = dict(intent, operation_id=operation_id, deadline_at=deadline)
    value.pop('sha256')
    value['sha256'] = digest(value)
    return value


def resume_review(runs, db, run, material, expected_revision, idem):
    if material.get('selection'):
        return _resume_selection(runs, db, run, material, expected_revision, idem)
    row, index = material['review'], material['index']
    state = run['items'][index]['shot_preview']
    now = time.time()
    strength = material.get('strength_plan')
    dispute = (strength or {}).get('disputed')
    full = bool(strength and row.get('strength_review'))
    context = material.get('context_plan')
    expanded = bool(context and row.get('context_review'))
    old = {key: row[key] for key in ('deadline_at', 'stop_proven', 'review_progress', 'review_intent',
        'staged_review_assessment', 'staged_review_evidence', 'error', 'review_retry_error') if key in row}
    old['comparison'] = state.pop('quality_comparison', None)
    new_id = row['id'] + ('-strengths' if strength else '-resume')
    baseline_only = old['review_progress'].get('target') == 'baseline'
    if dispute:
        new_id = row['id'] + '-disputed'
    elif full:
        new_id = row['id'] + '-full-strengths'
    elif expanded:
        new_id = row['id'] + '-other-shots'
    elif context:
        new_id = row['id'] + ('-compact' if context.get('paired_grid',{}).get('tile_width')==192 else '-context')
    elif baseline_only:
        old['baseline_intent'] = row['review_recovery']['baseline_intent']
        if 'previous_baseline' in row['review_recovery']:
            old['previous_baseline'] = row['review_recovery']['previous_baseline']
        new_id = _baseline_id(row['id'], old)
    elif not strength and row.get('review_recovery'):
        # The previous receipt authenticates the nested, original timeout.
        old['review_recovery'] = row['review_recovery']
        new_id += '-2'
    receipt = dict(schema=SCHEMA, request_id=idem, expected_revision=expected_revision, run_id=run['id'],
                   index=index, preview_id=row['id'], version_id=row['version_id'], previous_sha256=digest(old),
                   previous_review_id=old['review_progress']['clip']['review_id']
                   if strength or context else old['review_progress']['review_id'], previous_finished_at=run['finished_at'],
                   operation_id=new_id, resumed_at=now, recordings_sha256=digest(material['recordings']),
                   prefix_sha256=digest(material['prefix']), review_seconds=REVIEW_SECONDS)
    if dispute:
        receipt.update(disputed_strength=True, plan_sha256=digest(dispute))
    elif full:
        receipt.update(full_strength_review=True, plan_sha256=digest(strength),
                       previous_review_id=row['strength_review']['result']['clip']['review_id'],
                       prior_strength_sha256=digest(row['strength_review']))
    elif strength:
        receipt.update(strength_review=True, plan_sha256=digest(strength))
    if expanded:
        receipt.update(expanded_context=True, plan_sha256=digest(context),
                       previous_review_id=row['context_review']['result']['clip']['review_id'],
                       prior_context_sha256=digest(row['context_review']))
    elif context:
        receipt.update(context_review=True, plan_sha256=digest(context))
        if oversize := row.get('oversize_context_review'):
            receipt.update(prior_context_sha256=digest(oversize),
                           previous_review_id=oversize['result']['review_id'])
    if baseline_only:
        receipt.update(baseline_only=True, retained_clip_sha256=digest(row['review_recovery']['clip']))
        if row['status'] == 'failed':
            receipt['empty_baseline'] = True
    receipt['sha256'] = digest(receipt)
    run.setdefault(HISTORY, []).append(receipt)
    if dispute:
        row.update(status='reviewing', stop_proven=False, deadline_at=now + REVIEW_SECONDS,
                   disputed_strength_review=_freeze_disputed(row, dispute, now + REVIEW_SECONDS))
    elif full:
        row.update(status='reviewing', stop_proven=False, deadline_at=now + REVIEW_SECONDS,
                   full_strength_review=_freeze_full_strength(row, strength, now + REVIEW_SECONDS))
    elif expanded:
        row.update(status='reviewing', stop_proven=False, deadline_at=now + REVIEW_SECONDS,
                   expanded_context_review=_freeze_expanded(row, context, now + REVIEW_SECONDS))
    elif context:
        row.update(status='reviewing', stop_proven=False, deadline_at=now + REVIEW_SECONDS,error=None,
                   context_review=_freeze_context(row, context, now + REVIEW_SECONDS))
    elif baseline_only:
        recovery = row['review_recovery']
        recovery.update(previous_baseline=old, retained_clip_sha256=receipt['retained_clip_sha256'],
                        baseline_intent=_window(row['review_intent'], now + REVIEW_SECONDS, new_id))
        row.update(status='reviewing', stop_proven=False, deadline_at=now + REVIEW_SECONDS, error=None,
                   review_progress=dict(state='review_ready', target='baseline'))
    elif strength:
        from .production_strength_review import freeze
        row.update(status='reviewing', stop_proven=False, deadline_at=now + REVIEW_SECONDS,
                   strength_review=freeze(row, strength, now + REVIEW_SECONDS))
    else:
        for key in old:
            row.pop(key, None)
        row.update(status='reviewing', review_recovery=dict(previous=old), deadline_at=now + 2 * REVIEW_SECONDS + 22,
                   review_intent=_window(old['review_intent'], now + REVIEW_SECONDS, new_id))
    from .production_shot_previews import ProductionShotPreviews
    ProductionShotPreviews._save(db, row)
    for key in ('error', 'revised_staged_review', 'spatial_review'):
        state.pop(key, None)
    state['status'] = 'comparing'
    run.update(status='queued', error=None, finished_at=None)
    runs._write(db, run)
    return runs.public(run, current=True)


def advance_comparison(review, row, raw, baseline):
    """Persist the clip result and baseline deadline before submitting the second side."""
    intent = row['review_intent']
    review._check_intent(intent)
    recovery = row['review_recovery']
    clip = recovery.get('clip')
    if clip is None:
        result = review._advance_clip(intent, 'clip', intent['clip'], _media_bytes(raw, intent['clip']), submit=True)
        if result['state'] != 'completed':
            return dict(result, target='clip')
        # IDs are derived from operation and label. A distinct immutable
        # deadline on the baseline label keeps cancellation and lookup stable.
        deadline = min(row['deadline_at'], time.time() + REVIEW_SECONDS)
        recovery.update(clip=result, baseline_intent=_window(intent, deadline, intent['operation_id']))
        return dict(state='review_ready', target='baseline')
    other = recovery['baseline_intent']
    review._check_intent(other)
    operation_id = intent['operation_id']
    if 'previous_baseline' in recovery:
        operation_id = _baseline_id(row['id'], recovery['previous_baseline'])
        require(other['deadline_at'] == row['deadline_at'] and _verified_clip(intent, clip)
                and digest(clip) == recovery['retained_clip_sha256'])
    require(other == _window(intent, other['deadline_at'], operation_id))
    result = review._advance_clip(other, 'baseline', other['baseline'],
                                  _media_bytes(baseline, other['baseline']), submit=True)
    if result['state'] != 'completed':
        return dict(result, target='baseline')
    return dict(state='completed', clip=clip, comparison=review._comparison(clip, result))
