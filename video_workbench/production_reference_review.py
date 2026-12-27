"""A review-only comparison of an inherited shot with its actual selected precursor."""
from functools import lru_cache
from hashlib import sha256
import json
import re

from agent_service.contracts import digest, ServiceError
from agent_service.profiles.video_animation_review import MAX_FRAMES, validate_required_visual_checks
from .production_clip_review import ProductionClipReview, _clip
from .production_context_review import _evidence
from .production_review_retry import _verified_clip
from .production_sequence_store import require
from .staged_preview_evidence import assess_preview, preview_binding

ERROR = 'production_spatial_reference_unverified'


def _require(condition):
    require(condition, ERROR, 409)


def _one(rows):
    values = list(rows)
    _require(len(values) == 1)
    return values[0]


def _frames(clip):
    count = clip['duration_seconds'] * 24
    _require(abs(round(count) - count) < .0001)
    return round(count)


@lru_cache(maxsize=1)
def _cached_pair(first, second, left, right):
    from .production_review_pair import pair_media
    return pair_media(first, second, left, right)


def _paired(first, second, left, right):
    # A small clip pair is requested again on every review poll. Never pin large uploads.
    if len(first) + len(second) <= 32 * 1024 * 1024:
        return _cached_pair(first, second, left, right)
    from .production_review_pair import pair_media
    return pair_media(first, second, left, right)


def _reference(run, row, preview, shot, *, storyboard=False):
    segment = run['items'][row['index']]
    planned = segment['creative_inheritance_context']['planned']
    if storyboard:
        adopted = run['frozen']['joint_plan']
        adaptation = adopted['scene_adaptation']
        source = _one(s for s in adaptation['storyboard_shots'] if s['shot_id'] == shot)
        scene = adaptation['scenes'][preview['index']]
        _require(scene['project_scene_id'] == preview['scene_id'] and shot in scene['shot_ids']
                 and scene['segment_id'] == source['segment_id']
                 and adopted['version_id'] == run['joint_plan_version_id']
                 and row['required_visual_checks'] == run['frozen']['scenes'][row['index']]['spatial_review'])
    else:
        source = _one(p['source'] for p in planned if p['source'].get('shot_id') == shot)
        _require(source['scope'] == 'adopted_production_scene'
                 and source['candidate_version_id'] == run['joint_plan_version_id'])
    index = preview['index']
    item = run['items'][index]
    state = item['shot_preview']
    module = item['module_version_id']
    binding = preview_binding(run, index)
    _require(0 <= index < row['index'] and preview['id'] in (state['preview_id'], state.get('revised_preview_id'))
             and state['status'] == 'completed' and not state.get('error')
             and preview['version_id'] == state['selected_version_id'] == module == row['versions'][index]
             and preview['scene_id'] == item['scene_id'] and preview['owner'] == row['owner']
             and preview['run_id'] == row['run_id'] and preview['project_id'] == row['project_id']
             and preview['original_film_sha256'] == row['original_film_sha256']
             and preview['status'] == 'completed' and preview.get('stop_proven') is True
             and not preview.get('cancel_requested') and preview['staged_review_binding'] == binding)
    assessment, _ = assess_preview(binding, preview)
    beat = _one(b for b in assessment['beats'] if b['shot_id'] == shot)
    matched = _one(b for b in binding['beats'] if b['shot_id'] == shot)
    intent, clip = preview['review_intent'], preview['clip']
    ProductionClipReview._check_intent(intent)
    report = preview['review_progress']['clip']
    ids = set(beat['evidence_frame_ids'])
    _require(assessment == preview['staged_review_assessment'] and beat['beat_status'] == 'passed'
             and ids and ids <= set(beat['sampled_frame_ids']) and matched['segment_id'] == source['segment_id']
             and clip['version_id'] == preview['id'] and clip['run_id'] == row['run_id']
             and clip['source_sha256'] == preview['snapshot_sha256'] and intent['clip'] == clip
             and intent['owner'] == row['owner'] and intent['project_id'] == row['project_id']
             and intent['evaluation_skill_binding'] == row['review_intent']['evaluation_skill_binding']
             and _verified_clip(intent, report))
    refs = [dict(n=round(f['time_seconds'] * 24), sha256=f['sha256'])
            for f in report['frames'] if f['frame_id'] in ids]
    _require(len(refs) == len(ids))
    return dict(shot_id=shot, clip=clip, frames=refs, review_id=report['review_id'],
                binding_sha256=binding['sha256'], preview_sha256=digest(preview))


def prepare(db, run, row, raw, shot, *, contact_window=None):
    """Only a previous selection in this run, explicitly named by both plan and check."""
    try:
        _require(isinstance(shot, str) and re.fullmatch('[A-Za-z0-9_-]{1,100}', shot))
        state = _one(t['shot_preview'] for t in run['items'][:row['index']]
                     if any(b['shot_id'] == shot for b in
                            run['staged_review']['beats'].get(t['scene_id'], ())))
        key = ('preview_id' if state['selected_version_id'] == state['original_version_id']
               else 'revised_preview_id')
        saved = db.execute('SELECT document,video FROM production_shot_previews WHERE owner=? AND run_id=? AND id=?',
                           (row['owner'], row['run_id'], state[key])).fetchone()
        _require(saved and saved[1])
        preview = json.loads(saved[0])
        _require(preview['id'] == state[key])
        reference = _reference(run, row, preview, shot)
        if contact_window is not None:
            _require(preview['index'] + 1 == row['index'])
            reference.update(contact_window=contact_window)
        first = reference['clip']
        _require(sha256(saved[1]).hexdigest() == first['sha256'] and sha256(raw).hexdigest() == row['clip']['sha256'])
        proposal = _plan(row, reference)
        media = _paired(saved[1], raw, _frames(first), _frames(row['clip']))
        return dict(proposal, media_sha256=sha256(media).hexdigest())
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ServiceError(ERROR, 409) from exc


def _contact_samples(row, ref, now):
    """Keep all current citations. Compress only the earlier, already-passed reference."""
    prior = ref['clip']
    first, last = ref['contact_window']
    incoming = row['snapshot_manifest'].get('incoming_transition') or {}
    cuts = set(row['review_sampling'].get('action_cuts', ()))
    cuts.update(round(t * 24) for t in row.get('diagnostics', {}).get('transitions', ()))
    cuts.update(round(t * _frames(row['clip'])) for t in row.get('directed_cuts', ()))
    _require(type(first) is int and type(last) is int and 2 <= last-first < 12
             and first in now and last in now and now[0] == 0 and first >= 0
             and last < _frames(row['clip'])
             and not any(0 < n <= last for n in cuts) and not incoming
             and abs(prior['offset_seconds'] + prior['duration_seconds'] - row['clip']['offset_seconds']) < .0001)
    current = sorted(set(now).union(range(first, last+1)))
    budget = MAX_FRAMES - len(current)
    earlier = ref['frames']
    _require(len(current) > len(now) and budget >= 2 and len(earlier) >= 2
             and earlier[-1]['n'] == _frames(prior) - 1)
    if budget < len(earlier):
        earlier = [earlier[round(i * (len(earlier)-1) / (budget-1))] for i in range(budget)]
    return earlier, current


def _plan(row, reference):
    intent = row['review_intent']
    report = row['review_progress']['clip']
    values = _evidence(report, intent['frame_indices'], intent['required_visual_checks'])
    check = _one(c for c in row['required_visual_checks'] if c in intent['required_visual_checks']
                 and values[c['id']][0] == 'insufficient_evidence')
    shot, prior = reference['shot_id'], reference['clip']
    key = check['id']
    ref_name = r'(?<![A-Za-z0-9_-])' + re.escape(shot) + r'(?![A-Za-z0-9_-])'
    _require(re.search(ref_name, check['description']) and prior['run_id'] == row['run_id']
             and prior['offset_seconds'] + prior['duration_seconds'] <= row['clip']['offset_seconds'] + .0001)
    left = _frames(prior)
    earlier, now = reference['frames'], sorted(values[key][1])
    if 'contact_window' in reference:
        earlier, now = _contact_samples(row, reference, now)
    before = [f['n'] for f in earlier]
    indices = before + [left + n for n in now]
    _require(not row.get('baseline_id') and not row['review_sampling']['incomplete']
             and before and now and before[0] >= 0 and before[-1] < left
             and indices == sorted(set(indices)) and len(indices) <= MAX_FRAMES)
    hashes = {round(f['time_seconds'] * 24): f['sha256'] for f in report['frames']}
    _require(all(isinstance(h, str) and re.fullmatch('[0-9a-f]{64}', h)
                 for h in list(hashes.values()) + [f['sha256'] for f in reference['frames']]))
    ids = ['frame-%03d' % n for n in range(len(indices))]
    note = ('前段 ' + shot + ' 的参照帧为 ' + '、'.join(ids[:len(before)])
            + '，当前段待查帧为 ' + '、'.join(ids[len(before):])
            + '。请对照两组图像，逐一引用两组全部帧。只判断原检查所述关系，原检查为 '
            + check['description'].rstrip('。') + '。如依据不完整或出现损害，请据实记录。')
    return dict(reference=reference, frame_indices=indices, required_frames={key: indices},
                image_hashes=[f['sha256'] for f in earlier] + [hashes.get(n) for n in now],
                checks=validate_required_visual_checks([dict(id=key, description=note)]))


def freeze(row, proposal, deadline, *, story=False):
    previous, current = proposal['reference']['clip'], row['clip']
    fingerprint = digest([current, proposal])
    media = _clip(dict(run_id=row['run_id'], version_id='comparison-' + fingerprint[:40],
                       source_sha256=fingerprint, sha256=proposal['media_sha256'],
                       offset_seconds=0, duration_seconds=(_frames(previous) + _frames(current)) / 24))
    intent = dict(row['review_intent'], operation_id=row['id'] + '-reference', baseline=None, clip=media,
        frame_indices=proposal['frame_indices'], required_visual_checks=proposal['checks'], deadline_at=deadline,
        narration='', visual_relation='两段画面仅供跨段空间对照，不连续播放。请依据实际提供的抽帧独立判断。',
        visual_check_scope='比较参照段和当前段的可见空间关系。不得把中间略去的剧情当作跳切问题。')
    if story:
        relation = row['visual_relation']
        _require(relation.strip() and len(relation) <= 3200)
        intent.update(operation_id=row['id'] + '-reference-story', narration=row['review_intent']['narration'],
            visual_relation=intent['visual_relation'] + (
                '以下是当前段已冻结的剧情和画面关系。跨段序号按全片剧情理解，不要在单段中重复计数。'
                '文字只用于定位，不证明画面已实现。按图片独立报告问题或证据不足。\n' + relation))
    intent.pop('sha256')
    intent['sha256'] = digest(intent)
    return dict(intent=intent, plan=proposal, comparison_sha256=digest(row['review_progress']))


def media(previews, row, raw):
    extra = row['context_review']
    proposal = extra['plan']
    ref = proposal['reference']
    first = ref['clip']
    previous, other = previews.get(row['owner'], row['run_id'], first['version_id'], media=True)
    _require(digest(previous) == ref['preview_sha256'] and previous['clip'] == first
             and sha256(other).hexdigest() == first['sha256'] and sha256(raw).hexdigest() == row['clip']['sha256']
             and dict(_plan(row, ref), media_sha256=proposal['media_sha256']) == proposal
             and freeze(row, proposal, row['deadline_at'], story=_has_story(row))['intent'] == extra['intent'])
    payload = _paired(other, raw, _frames(first), _frames(row['clip']))
    _require(sha256(payload).hexdigest() == proposal['media_sha256'])
    return payload


def _has_story(row):
    return row['context_review']['intent']['operation_id'] == row['id'] + '-reference-story'


def verified(row, *, legacy_inconclusive=False):
    """The paired clock never becomes production time. Preserve the entire separate report."""
    try:
        extra = row['context_review']
        proposal, result = extra['plan'], extra['result']
        report = result['clip']
        ref = proposal['reference']
        prior = ref['clip']
        current = row['clip']
        story = _has_story(row)
        _require(not (legacy_inconclusive and story)
                 and row['review_intent']['clip'] == current and _verified_clip(row['review_intent'], row['review_progress']['clip'])
                 and proposal == dict(_plan(row, ref), media_sha256=proposal['media_sha256'])
                 and extra == dict(freeze(row, proposal, row['deadline_at'], story=story), result=result)
                 and result['state'] == 'completed' and result.get('comparison') is None
                 and _verified_clip(extra['intent'], report))
        # Newly requested positions have no old JPEG. Their authority is the
        # paired-media sampling manifest and the model image receipt.
        for frame, expected in zip(report['frames'], proposal['image_hashes'], strict=True):
            actual = frame['sha256']
            _require(re.fullmatch('[0-9a-f]{64}', actual)
                     and (expected == actual or (expected is None and 'contact_window' in ref)))
        observed = _evidence(report, proposal['frame_indices'], proposal['checks'])
        required = 'insufficient_evidence' if legacy_inconclusive else 'passed'
        _require(all(observed[k] == (required, set(ns)) for k, ns in proposal['required_frames'].items()))
        def mapped(frame):
            t = frame['time_seconds']
            start = prior['offset_seconds'] if t < prior['duration_seconds'] else current['offset_seconds'] - prior['duration_seconds']
            return dict(frame, absolute_seconds=round(start + t, 9))
        return dict(report, frames=[mapped(f) for f in report['frames']])
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, ServiceError):
        return {}


def story_recovery(row, plan, receipt, summary, spatial):
    """One legacy report omitted the frozen story. Never repeat a failure or a veto."""
    prior = row.get('context_review') or {}
    _require(not row.get('previous_reference_review') and 'contact_window' in summary
             and row.get('original_spatial_followup') == receipt.get('sha256')
             and prior.get('plan') == plan and verified(row, legacy_inconclusive=True)
             and receipt.get('intent_sha256') == prior['intent']['sha256']
             and receipt.get('previous_spatial_review') == spatial
             and all(receipt.get(k) == v for k, v in summary.items()))
    return dict(previous_context_sha256=digest(prior), previous_context_id=prior['result']['clip']['review_id'])
