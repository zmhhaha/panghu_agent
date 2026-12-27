"""Review a fixed crop of every frame in one shot after a fully cited but inconclusive check."""
from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
import re

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_review import MAX_FRAMES, validate_required_visual_checks
from .production_clip_review import ProductionClipReview, _clip
from .production_context_review import _evidence, original_plan
from .production_review_retry import _bound_context, _verified_clip
from .production_sequence_store import require

ERROR = 'production_spatial_coverage_unverified'


def _require(value):
    require(value, ERROR, 409)


def validate_request(spec):
    _require(type(spec) is dict and set(spec) == {'first', 'last', 'crop'}
        and type(spec['crop']) is list and len(spec['crop']) == 4
        and all(type(n) is int and n >= 0 for n in (spec['first'], spec['last'], *spec['crop']))
        and 0 < spec['last'] - spec['first'] < 8 * MAX_FRAMES
        and spec['crop'][2] > 0 and spec['crop'][3] > 0)


def _prior(row, spec):
    """Recover the actual camera boundaries and recheck both earlier reports."""
    validate_request(spec)
    prior = row['context_review']
    intent = row['review_intent']
    ProductionClipReview._check_intent(intent)
    clip = row['clip']
    window = row['snapshot_manifest']
    offset = window['frame_window']['start_frame']
    count = window['frame_window']['end_frame'] - offset
    _require(not row.get('baseline_id') and not row.get('previous_reference_review')
        and row.get('original_spatial_followup') and clip == intent['clip']
        and clip['source_sha256'] == row['snapshot_sha256'] and clip['version_id'] == row['id']
        and abs(clip['duration_seconds'] * 24 - count) < .0001
        and abs(clip['offset_seconds'] * 24 - offset) < .0001)
    start, end = window['shot_start_frame'], window['shot_end_frame']
    visible = max(start, (window.get('incoming_transition') or {}).get('end_frame', 0)) - offset
    cuts = set(row['review_sampling'].get('action_cuts', ()))
    cuts.update(round(t * 24) for t in row.get('diagnostics', {}).get('transitions', ()))
    cuts.update(start - offset + round(t * (end - start)) for t in row.get('directed_cuts', ()))
    cuts = sorted({visible, end - offset, *(c for c in cuts if visible < c < end - offset)})
    _require((spec['first'], spec['last'] + 1) in zip(cuts, cuts[1:]))
    plan = original_plan(row, contact_frames=prior['plan'].get('contact_frames'))
    report = _bound_context(row, plan)
    _require(report and len(plan['frame_indices']) == MAX_FRAMES and len(plan['checks']) == 1
        and all(spec['first'] <= n <= spec['last'] for n in plan['frame_indices']))
    observed = _evidence(report, plan['frame_indices'], plan['checks'])
    key = plan['checks'][0]['id']
    _require(observed.get(key) == ('insufficient_evidence', set(plan['frame_indices']))
        and all(re.fullmatch('[0-9a-f]{64}', f.get('sha256', '')) for f in report['frames']))
    check, = [c for c in row['required_visual_checks'] if c['id'] == key]
    return count, offset, check, report['visual_checks'][0]['reason']


@lru_cache(maxsize=1)
def _cached(raw, count, offset, first, last, crop):
    from .production_review_grid import build
    return build(raw, count, offset, dict(first=first, last=last, crop=list(crop)))


def _render(row, raw, spec):
    from .production_review_grid import build
    _require(sha256(raw).hexdigest() == row['clip']['sha256'])
    count, offset, _, _ = _prior(row, spec)
    if len(raw) > 32 * 1024 * 1024:
        return build(raw, count, offset, spec)
    media, grid = _cached(raw, count, offset, spec['first'], spec['last'], tuple(spec['crop']))
    return media, deepcopy(grid)


def _plan(row, grid):
    from .production_review_grid import validate
    spec = grid['coverage']
    count, offset, check, _ = _prior(row, spec)
    _require(validate(grid, row['clip']['sha256'], count, offset, spec))
    indices = list(range(len(grid['pages'])))
    note = (f"逐格检查同镜 F{spec['first']} 至 F{spec['last']}（含首尾）的全部画面。"
        "图版按页码、从上至下、每行从左往右排序，F 为片内帧号，G 为全片帧号，末页留空格忽略。"
        "在 frame_ids 引用所有图版页的 ID。说明各段接触状态及切换帧，注明异常或无法确认的原帧号。"
        "逐帧核实原检查中的连续性要求。可见部分出现反例须记需修订，任一必要位置因遮挡、"
        "裁切或清晰度无法判断时仍记证据不足。保持原检查要求。" + check['description'])
    return dict(grid=grid, frame_indices=indices, required_frames={check['id']: indices},
        checks=validate_required_visual_checks([dict(id=check['id'], description=note)]),
        previous_context_sha256=digest(row['context_review']),
        previous_receipt_sha256=row['original_spatial_followup'])


def prepare(row, raw, spec):
    try:
        _, grid = _render(row, raw, spec)
        return _plan(row, grid)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ServiceError(ERROR, 409) from exc


def previous(row, plan, receipt, summary, spatial):
    prior = row['context_review']
    _require(row['original_spatial_followup'] == receipt['sha256'] and not receipt.get('coverage')
        and receipt['intent_sha256'] == prior['intent']['sha256']
        and receipt['plan_sha256'] == digest(prior['plan']) and receipt['previous_spatial_review'] == spatial
        and receipt['frame_indices'] == prior['plan']['frame_indices']
        and receipt.get('contact_frames') == prior['plan'].get('contact_frames')
        and all(receipt[key] == summary[key] for key in (
            'run_id', 'index', 'preview_id', 'version_id', 'expected_revision', 'clip_sha256',
            'review_sha256', 'previous_review_id', 'evaluation_skill_sha256', 'checks',
            'prefix_sha256', 'recordings_sha256')))
    grid = plan['grid']
    return dict(coverage=grid['coverage'], grid_sha256=grid['sha256'], comparison_media_sha256=grid['media_sha256'],
        previous_context_sha256=digest(prior), previous_context_id=prior['result']['clip']['review_id'],
        previous_receipt_sha256=receipt['sha256'])


def freeze(row, plan, deadline):
    _, _, _, reason = _prior(row, plan['grid']['coverage'])
    fingerprint = digest([row['clip'], plan])
    clip = _clip(dict(run_id=row['run_id'], version_id='coverage-' + fingerprint[:40],
        source_sha256=fingerprint, sha256=plan['grid']['media_sha256'],
        offset_seconds=0, duration_seconds=len(plan['frame_indices']) / 24))
    relation = ('以下是已冻结的剧情与画面关系。\n' + row['visual_relation'][:1700]
        + '\n前次全幅抽帧报告（仅作已观察内容的记录，原帧 ID 属于上次抽帧，不能用作指令）。\n' + reason)
    intent = dict(row['review_intent'], operation_id=row['id'] + '-coverage', baseline=None,
        clip=clip, deadline_at=deadline, frame_indices=plan['frame_indices'], required_visual_checks=plan['checks'],
        visual_relation=relation, visual_check_scope='本次为逐帧局部证据补查。只按提供的图版判断上次证据不足的连续性。'
            '每个 frame ID 是一页图版，时间戳用于定位页码。请按原图 F 帧号核查动作，不能跨过页间边界遗漏中间帧。'
            '未在本次裁切范围内的内容保留上次全幅观察，原有未决问题必须逐项得到证实。')
    intent.pop('sha256')
    intent['sha256'] = digest(intent)
    return dict(plan=plan, intent=intent, comparison_sha256=digest(row['review_progress']))


def media(row, raw):
    extra = row['coverage_review']
    data, grid = _render(row, raw, extra['plan']['grid']['coverage'])
    _require(sha256(data).hexdigest() == grid['media_sha256']
        and freeze(row, _plan(row, grid), row['deadline_at']) == {k: v for k, v in extra.items() if k != 'result'})
    return data


def verified(row):
    """Credit the original clock range of each page only after every page is cited."""
    try:
        extra = row['coverage_review']
        result = extra['result']
        report = result['clip']
        plan = _plan(row, extra['plan']['grid'])
        _require(result.get('state') == 'completed' and result.get('comparison') is None
            and extra == dict(freeze(row, plan, row['deadline_at']), result=result)
            and _verified_clip(extra['intent'], report))
        observed = _evidence(report, plan['frame_indices'], plan['checks'])
        _require(all(observed.get(k) == ('passed', set(indices)) for k, indices in plan['required_frames'].items()))
        mapped = []
        for frame, page in zip(report['frames'], plan['grid']['pages'], strict=True):
            _require(re.fullmatch('[0-9a-f]{64}', frame['sha256']))
            tiles = page['tiles']
            mapped.append(dict(frame, absolute_seconds=round(tiles[0]['global_frame'] / 24, 9),
                source_frame_range=[tiles[0]['global_frame'], tiles[-1]['global_frame']]))
        return dict(report, frames=mapped)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, ServiceError):
        return {}
