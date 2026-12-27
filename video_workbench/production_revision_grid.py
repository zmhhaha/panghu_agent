"""All-frame comparison with an explicitly referenced selected shot after a redraw."""
from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
import json
import re

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_review import validate_required_visual_checks, MAX_FRAMES
from .production_clip_review import _clip
from .production_context_review import _evidence
from .production_correction_retry import require
from .production_directed_redraw import receipt_for, resolved
from .production_reference_review import _frames, _reference
from .production_review_retry import _verified_clip
from .production_review_grid import build, validate
from .production_review_pair import pair_media


def _scope(row, ref):
    """Only full uncut frames from the cited view through all unresolved current views."""
    current = row['clip']
    prior = ref['clip']
    left = _frames(prior)
    report = row['review_progress']['clip']
    intent = row['review_intent']
    require(row.get('baseline_id') and current == intent['clip'] and _verified_clip(intent, report)
            and prior['run_id'] == current['run_id'] == row['run_id']
            and prior['offset_seconds'] + prior['duration_seconds'] <= current['offset_seconds'] + 1e-6)
    results = _evidence(report, intent['frame_indices'], intent['required_visual_checks'])
    missing = [c for c in row['required_visual_checks'] if c in intent['required_visual_checks']
               and results[c['id']][0] == 'insufficient_evidence']
    require(missing and not row['review_sampling']['incomplete']
            and any(re.search(r'(?<![A-Za-z0-9_-])'+re.escape(ref['shot_id'])+r'(?![A-Za-z0-9_-])',
                              c['description']) for c in missing))
    cuts = sorted({0, _frames(current), *row['review_sampling']['action_cuts']})
    cited = set().union(*(results[c['id']][1] for c in missing))
    require(cited and max(cited) < cuts[-1])
    end = min(n for n in cuts if n > max(cited))
    first = ref['start']
    require(0 <= first <= min(f['n'] for f in ref['frames']) < left
            and left + end - first <= MAX_FRAMES * 16)
    return missing, dict(first=first, last=left + end - 1, crop=[0,0,1280,720])


@lru_cache(maxsize=1)
def _render(first, second, n, m, start, end):
    require(len(first) + len(second) <= 32 * 1024 * 1024)
    combined = pair_media(first, second, n, m)
    return build(combined, n + m, 0, dict(first=start,last=end,crop=[0,0,1280,720]), columns=4)


def _plan(row, ref, grid):
    checks, spec = _scope(row, ref)
    left, right = _frames(ref['clip']), _frames(row['clip'])
    require(validate(grid, grid['source_sha256'], left + right, 0, spec, columns=4))
    pages = grid['pages']
    indices = list(range(len(pages)))
    frame_ids = '、'.join('frame-%03d' % i for i in indices)
    prompts = [dict(id=check['id'], description=(
        f"逐格核对这一项，引用所有图版 {frame_ids}。逐段说明可见证据，明确动作开始和结束的格号。"
        "图版留白不计。不得把画外推测当作已见证据，疑点、缺失和损害据实说明。原检查为 " + check['description']))
        for check in checks]
    return dict(reference=ref, paired_grid=grid, frame_indices=indices,
                checks=validate_required_visual_checks(prompts),
                required_frames={c['id']:indices for c in checks})


def prepare(db, run, row, raw, default):
    """Select only a storyboard view named by a missing frozen check."""
    index = row['index']
    state = run['items'][index]['shot_preview']
    active = [c for c in row['required_visual_checks'] if c['id'] in default['required_frames']]
    views = [(i,beat) for i,t in enumerate(run['items'][:index])
             for beat in run['staged_review']['beats'].get(t['scene_id'], ())
             if any(re.search(r'(?<![A-Za-z0-9_-])'+re.escape(beat['shot_id'])+r'(?![A-Za-z0-9_-])',
                              c['description']) for c in active)]
    if len(views) != 1:
        return default
    require(receipt_for(run,index,state) and resolved(run,index,state,row))
    i, beat = views[0]
    old = run['items'][i]['shot_preview']
    identity = old['preview_id'] if old['selected_version_id'] == old['original_version_id'] else old['revised_preview_id']
    saved = db.execute('SELECT document,video FROM production_shot_previews WHERE owner=? AND run_id=? AND id=?',
                       (row['owner'],row['run_id'],identity)).fetchone()
    require(saved and saved[1])
    previous = json.loads(saved[0])
    require(previous['id'] == identity and previous['index'] == i)
    ref = _reference(run,row,previous,beat['shot_id'],storyboard=True)
    first = _frames(ref['clip'])
    ref['start'] = min(round(first*beat['start_fraction']), min(f['n'] for f in ref['frames']))
    require(sha256(saved[1]).hexdigest() == ref['clip']['sha256'] and sha256(raw).hexdigest() == row['clip']['sha256'])
    _, spec = _scope(row, ref)
    _, grid = _render(saved[1], raw, first, _frames(row['clip']), spec['first'], spec['last'])
    plan = _plan(row, ref, deepcopy(grid))
    require(set(plan['required_frames']) == set(default['required_frames']))
    return plan


def freeze(row, plan, deadline):
    ref, grid = plan['reference'], plan['paired_grid']
    prefix = _frames(ref['clip'])
    first, last = grid['coverage']['first'], grid['coverage']['last']
    fingerprint = digest([row['clip'],plan])
    clip = _clip(dict(run_id=row['run_id'],version_id='sequence-'+fingerprint[:40],
        sha256=grid['media_sha256'],source_sha256=fingerprint,offset_seconds=0,duration_seconds=len(grid['pages'])/24))
    relation = (f"图版的 F、G 均为本次对照序列帧号。F{first} 至 F{prefix-1} 是前段 {ref['shot_id']} 的参照。"
                f"从 F{prefix} 开始为当前段第 0 帧，至 F{last}。两段分别连续，段间省略内容不是跳切问题。"
                "每页四行四列，自左至右，自上而下，末页空格忽略。逐格根据图片判断，"
                "标明看得见的接触、留空和遮挡范围；画面外没有观察证据。下文是当前段剧情和画面关系。\n"
                + row['visual_relation'][:2800])
    intent = dict(row['review_intent'],operation_id=row['id']+'-context',baseline=None,clip=clip,
        frame_indices=plan['frame_indices'],required_visual_checks=plan['checks'],deadline_at=deadline,
        visual_relation=relation,visual_check_scope='每个 frame ID 是一页图版，页时间不是原片时钟。只对上述两段实际提供的画面补查。')
    intent.pop('sha256')
    intent['sha256']=digest(intent)
    return dict(intent=intent, plan=plan, comparison_sha256=digest(row['review_progress']))


def media(previews,row,raw):
    extra = row['context_review']
    ref = extra['plan']['reference']
    previous, first = previews.get(row['owner'],row['run_id'],ref['clip']['version_id'],media=True)
    require(digest(previous) == ref['preview_sha256'] and previous['clip'] == ref['clip']
            and sha256(first).hexdigest() == ref['clip']['sha256'] and sha256(raw).hexdigest() == row['clip']['sha256'])
    _, spec = _scope(row,ref)
    data, grid = _render(first,raw,_frames(ref['clip']),_frames(row['clip']),spec['first'],spec['last'])
    require(freeze(row,_plan(row,ref,grid),extra['intent']['deadline_at']) ==
            {k:v for k,v in extra.items() if k != 'result'})
    return data


def verified(row):
    try:
        extra = row['context_review']
        result = extra['result']
        report = result['clip']
        proposal = extra['plan']
        ref, grid = proposal['reference'], proposal['paired_grid']
        intent = extra['intent']
        require(result['state']=='completed' and result.get('comparison') is None
                and extra == dict(freeze(row,_plan(row,ref,grid),intent['deadline_at']),result=result)
                and _verified_clip(intent,report))
        observed = _evidence(report,proposal['frame_indices'],proposal['checks'])
        require(all(observed[k] == ('passed',set(indices)) for k,indices in proposal['required_frames'].items()))
        mapped = []
        for frame,page in zip(report['frames'],grid['pages'],strict=True):
            require(re.fullmatch('[0-9a-f]{64}',frame['sha256']))
            n = page['tiles'][-1]['frame']
            left = _frames(ref['clip'])
            timestamp = (ref['clip']['offset_seconds'] + n/24 if n < left
                         else row['clip']['offset_seconds'] + (n-left)/24)
            mapped.append(dict(frame,absolute_seconds=round(timestamp,9)))
        return dict(report,frames=mapped)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, ServiceError):
        return {}
