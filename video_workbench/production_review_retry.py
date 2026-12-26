"""Recover one stopped professional comparison without redrawing either shot."""
import hashlib
import json
import time

from agent_service.contracts import digest
from .production_clip_review import ProductionClipReview, _media_bytes
from .production_correction_retry import require

HISTORY = 'professional_review_retries'
SCHEMA = 'video.professional-review-retry.v1'


def history(run):
    rows = run.get(HISTORY, [])
    for entry in rows:
        require(entry['schema'] == SCHEMA and entry['run_id'] == run['id']
                and entry['sha256'] == digest({k: v for k, v in entry.items() if k != 'sha256'}))
    return rows


def inspect_review(db, run, index, child):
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
            and not row.get('cancel_requested') and not row.get('strength_review')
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
    if row.get('status') == 'completed':
        from .production_strength_review import MISSING, plan
        from .production_preview_choice import compare
        require(not any(r.get('strength_review') for r in previous)
                and progress.get('state') == 'completed'
                and state.get('quality_comparison', {}).get('reason') == MISSING
                and compare(row, base, mandatory=True)['reason'] == MISSING)
        proposal = plan(row, base)
        require(proposal)
        return row, proposal
    require(row.get('status') == 'timed_out' and not previous and not row.get('review_recovery')
            and intent['operation_id'] in (preview_id, preview_id + '-retry')
            and progress.get('state') == 'timed_out' and progress.get('stop_proven') is True
            and progress.get('target') == 'clip' and progress.get('sampling_id') == 'clip-sample-' + key
            and progress.get('review_id') == 'clip-review-' + key)
    return row, None


def _window(intent, deadline, operation_id):
    value = dict(intent, operation_id=operation_id, deadline_at=deadline)
    value.pop('sha256')
    value['sha256'] = digest(value)
    return value


def resume_review(runs, db, run, material, expected_revision, idem):
    row, index = material['review'], material['index']
    state = run['items'][index]['shot_preview']
    now = time.time()
    strength = material.get('strength_plan')
    old = {key: row[key] for key in ('deadline_at', 'stop_proven', 'review_progress', 'review_intent',
        'staged_review_assessment', 'staged_review_evidence', 'error', 'review_retry_error') if key in row}
    old['comparison'] = state.pop('quality_comparison', None)
    new_id = row['id'] + ('-strengths' if strength else '-resume')
    receipt = dict(schema=SCHEMA, request_id=idem, expected_revision=expected_revision, run_id=run['id'],
                   index=index, preview_id=row['id'], version_id=row['version_id'], previous_sha256=digest(old),
                   previous_review_id=old['review_progress']['clip']['review_id']
                   if strength else old['review_progress']['review_id'], previous_finished_at=run['finished_at'],
                   operation_id=new_id, resumed_at=now, recordings_sha256=digest(material['recordings']),
                   prefix_sha256=digest(material['prefix']))
    if strength:
        receipt.update(strength_review=True, plan_sha256=digest(strength))
    receipt['sha256'] = digest(receipt)
    run.setdefault(HISTORY, []).append(receipt)
    if strength:
        from .production_strength_review import freeze
        row.update(status='reviewing', stop_proven=False, deadline_at=now + 599,
                   strength_review=freeze(row, strength, now + 599))
    else:
        for key in old:
            row.pop(key, None)
        row.update(status='reviewing', review_recovery=dict(previous=old), deadline_at=now + 1220,
                   review_intent=_window(old['review_intent'], now + 599, new_id))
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
        deadline = min(row['deadline_at'], time.time() + 599)
        recovery.update(clip=result, baseline_intent=_window(intent, deadline, intent['operation_id']))
        return dict(state='review_ready', target='baseline')
    other = recovery['baseline_intent']
    review._check_intent(other)
    require(other == _window(intent, other['deadline_at'], intent['operation_id']))
    result = review._advance_clip(other, 'baseline', other['baseline'],
                                  _media_bytes(baseline, other['baseline']), submit=True)
    if result['state'] != 'completed':
        return dict(result, target='baseline')
    return dict(state='completed', clip=clip, comparison=review._comparison(clip, result))
