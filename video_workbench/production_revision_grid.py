"""All-frame comparison with an explicitly referenced selected shot after a redraw."""
from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import tempfile

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_review import validate_required_visual_checks, MAX_FRAMES
from .animation_observation import MAX_FRAME_TOTAL_BYTES
from .production_clip_review import ProductionClipReview, _clip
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
    if target:=row.get('paired_recheck'):
        checks=row['required_visual_checks']
        require(len(checks)==2 and all(c in intent['required_visual_checks'] and c['id'] in results for c in checks)
                and not row['review_sampling']['incomplete'] and ref['shot_id']==target['reference']
                and left==target['offset'] and target['end_frame'] in row['review_sampling']['action_cuts']
                and 0<=ref['start']<left and left+target['end_frame']-ref['start']<=MAX_FRAMES*16)
        return checks,dict(first=ref['start'],last=left+target['end_frame']-1,crop=[0,0,1280,720])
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


def _fits(media, pages):
    """Check the sampler's JPEG transfer budget, not the size of the grid MP4."""
    try:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'grid.mp4').write_bytes(media)
            subprocess.run(['ffmpeg', '-v','error','-nostdin','-xerror','-i','grid.mp4','-map','0:v:0',
                            '-an','-vf',"scale='min(960,iw)':-2",'-q:v','4','-threads','1','page-%03d.jpg'],
                           cwd=root, capture_output=True, timeout=30, check=True)
            sizes = [f.stat().st_size for f in root.glob('page-*.jpg')]
            require(len(sizes)==pages and min(sizes)>0)
            return sum(sizes) <= MAX_FRAME_TOTAL_BYTES
    except (OSError, subprocess.SubprocessError) as exc:
        raise ServiceError('production_review_grid_unavailable',503) from exc


@lru_cache(maxsize=1)
def _render(first, second, n, m, start, end, *, compact=False):
    require(len(first) + len(second) <= 32 * 1024 * 1024)
    combined = pair_media(first, second, n, m)
    spec = dict(first=start,last=end,crop=[0,0,1280,720])
    data, grid = build(combined, n+m, 0, spec, columns=4, compact=compact)
    if not compact and not _fits(data, len(grid['pages'])):
        data, grid = build(combined, n+m, 0, spec, columns=4, compact=True)
        compact = True
    if compact:
        require(_fits(data, len(grid['pages'])))
    return data, grid


def _plan(row, ref, grid):
    checks, spec = _scope(row, ref)
    left, right = _frames(ref['clip']), _frames(row['clip'])
    require(validate(grid, grid['source_sha256'], left + right, 0, spec, columns=4,
                     compact=grid.get('tile_width') == 192))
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


def prepare(db, run, row, raw, default, *, compact=False):
    """Select only a storyboard view named by a missing frozen check."""
    index = row['index']
    state = run['items'][index]['shot_preview']
    active = [c for c in row['required_visual_checks'] if c['id'] in default['required_frames']]
    views = [(i,beat) for i,t in enumerate(run['items'][:index])
             for beat in run['staged_review']['beats'].get(t['scene_id'], ())
             if any(re.search(r'(?<![A-Za-z0-9_-])'+re.escape(beat['shot_id'])+r'(?![A-Za-z0-9_-])',
                              c['description']) for c in active)]
    if len(views) != 1:
        require(not row.get('paired_recheck'))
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
    _, grid = _render(saved[1], raw, first, _frames(row['clip']), spec['first'], spec['last'], compact=compact)
    plan = _plan(row, ref, deepcopy(grid))
    require(set(plan['required_frames']) == set(default['required_frames']))
    return plan


def _check_oversize(row, extra):
    plan = extra['plan']
    ref, grid = plan['reference'], plan['paired_grid']
    require(grid['tile_width']==320 and _plan(row,ref,grid)==plan)
    expected = freeze(row,plan,extra['intent']['deadline_at'])
    key = ProductionClipReview._identity(expected['intent'],'clip')
    require(extra == dict(expected, result=dict(state='failed', stop_proven=True, target='clip',
            error='animation_observation_image_budget', sampling_id='clip-sample-'+key, review_id='clip-review-'+key)))


def _check_same_frames(before, after):
    def inventory(p):
        grid = p['paired_grid']
        return (p['reference'],p['checks'],p['required_frames'],grid['source_sha256'],grid['coverage'],
                [[(t['frame'],t['source_sha256']) for t in page['tiles']] for page in grid['pages']])
    require(after['paired_grid']['tile_width']==192 and inventory(before)==inventory(after))


def recover(db, run, row, raw, previous, prefix, recordings):
    """Recover only a stopped JPEG overflow. Never reopen a delivered evaluation."""
    from .production_review_retry import _seconds
    require('oversize_context_review' not in row and not row.get('expanded_context_review')
            and row['error']=='animation_observation_image_budget' and row['status']=='failed'
            and row['stop_proven'] is True and row['review_progress']['state']=='completed')
    extra = row['context_review']
    _check_oversize(row,extra)
    receipts = [r for r in previous if r.get('context_review')]
    require(len(receipts)==1)
    receipt=receipts[0]
    require(receipt['index']==row['index'] and receipt['version_id']==row['version_id']
            and receipt['expected_revision']==row['project_revision']
            and receipt['prefix_sha256']==digest(prefix) and receipt['recordings_sha256']==digest(recordings)
            and receipt['operation_id']==extra['intent']['operation_id']
            and receipt['previous_review_id']==row['review_progress']['clip']['review_id']
            and receipt['plan_sha256']==digest(extra['plan'])
            and extra['intent']['deadline_at']==row['deadline_at']==receipt['resumed_at']+_seconds(receipt))
    proposal = prepare(db, run, row, raw, extra['plan'], compact=True)
    _check_same_frames(extra['plan'],proposal)
    copy = dict(row, oversize_context_review=extra)
    copy.pop('context_review')
    return copy,proposal,None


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
    if target:=row.get('paired_recheck'):
        relation=(f"复核先前受阻的构图与可读性。逐格检查 F{prefix+target['start_frame']}–"
                  f"F{prefix+target['region_end']} 有无遮挡动作结果的情况；F{prefix+target['begin']}–"
                  f"F{last} 能否全程看清要求的关系。仍有问题须如实指出。"+relation)
    suffix = '-compact' if plan['paired_grid']['tile_width']==192 else '-context'
    intent = dict(row['review_intent'],operation_id=row['id']+suffix,baseline=None,clip=clip,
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
    prior = row.get('oversize_context_review')
    if prior:
        _check_oversize(row,prior)
        _check_same_frames(prior['plan'],extra['plan'])
    data, grid = _render(first,raw,_frames(ref['clip']),_frames(row['clip']),spec['first'],spec['last'],
                         compact=bool(prior))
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
        if prior := row.get('oversize_context_review'):
            _check_oversize(row,prior)
            _check_same_frames(prior['plan'],proposal)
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
