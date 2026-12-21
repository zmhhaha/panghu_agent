"""One optional, bounded follow-up on a verified, unchanged first shot."""
from hashlib import sha256
from io import BytesIO
import re
import time

from PIL import Image, ImageDraw

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE, MAX_IMAGE_BYTES, REVIEW_INPUT_NAME
from .film_production_assembly import assemble_film_shot_preview
from .production_layers import require
from .visual_sampling_http import FORMAL_SHOT, shot_sampling_layers

MAX_FRAMES = 24
RANGE = re.compile(r'(?:第\s*)?(\d{1,4})\s*帧?\s*(?:至|到|与|和|~|～|—|-)\s*第?\s*(\d{1,4})\s*帧')
POINT = re.compile(r'(?:第\s*)?(\d{1,4})\s*帧')
REQUEST = re.compile(r'请(?:再|另)?(?:补|提供|展示)|需(?:要)?补|希望补')


def _request_text(issue):
    # Reviews often describe several already verified intervals before asking
    # about a different one. Do not let those observations consume the budget.
    issue=re.sub(r'(?i)(?<![a-z0-9_])F\s*(\d{1,4})(?!\d)', r'第\1帧', issue.replace('–','-'))
    marker=REQUEST.search(issue)
    if marker:
        request=issue[marker.end():]
        if POINT.search(request) or re.search('开场|开头|起步|收尾|结尾|此后|末尾', request):
            return request
    return issue


def select_frames(windows, count, issues):
    """Treat review prose as bounded hints only. Sample on the frozen shot clock."""
    require(type(count) is int and 1 <= count <= 92 * 24, 'canvas_followup_clock_invalid', 409)
    seen = {f for group in windows.values() for f in group}
    require(seen and all(type(f) is int and 0 <= f < count for f in seen),
            'canvas_followup_clock_invalid', 409)
    require(issues and all(s.startswith('【补看】') for s in issues), 'canvas_followup_invalid', 409)
    # Include both ends, a few known anchors and fresh samples per requested interval.
    groups = [[0, count - 1]]
    requests = [_request_text(issue) for issue in issues]
    text = ' '.join(requests)
    first, last = min(seen), max(seen)
    if re.search('开场|开头|起步|起跑|察觉|最初|之前', text):
        groups.append([round(first * t) for t in (.5, .8, .25)])
    if re.search('末尾|收尾|结尾|结局|之后|此后|微笑|放松|后续|最后', text):
        groups.append([last + round((count - 1 - last) * t) for t in (.5, .85, .2)])
    for issue in requests:
        for a,b in RANGE.findall(issue):
            a,b = int(a), int(b)
            if 0 <= a < b < count:
                if b - a <= 8:
                    groups.append([n for n in range(a,b+1) if n not in seen])
                else:
                    groups.append([n for n in (a,b) if n not in seen]+[round(a+(b-a)*t) for t in (.5,.8,.94)])
        for n in POINT.findall(RANGE.sub('',issue)):
            n=int(n)
            if 0<=n<count and n not in seen:
                groups.append([n,n-1,n+1])
    gait = windows.get('gait',[])
    if len(gait)==5 and re.search('脚|步态|换步|着地|腾空',text):
        for a,b in [(gait[1],gait[2]),(gait[3],gait[4])]:
            mid=(a+b)//2
            # Keep the first known loaded pose next to the preceding landing.
            groups.append([b-1,b,mid,mid+1,mid-1,mid+2])
    if 'contact' in windows:
        contact=windows['contact']
        mid=contact[len(contact)//2]
        if re.search('伸手|俯身|迎接|触碰前|接触前|靠近|追近',text):
            groups.append([contact[0]-1,contact[0],mid,contact[0]-2,mid-1,mid+1])
        else:
            groups.append([mid,mid-1,mid+1])
    groups=[g for g in groups if g]
    # Avoid spending the full budget on the first issue.
    chosen={0,count-1}
    for i in range(max(map(len,groups))):
        for group in groups:
            if i<len(group) and len(chosen)<MAX_FRAMES and 0<=group[i]<count:
                chosen.add(group[i])
    while len(chosen)<min(count,MAX_FRAMES):
        known=sorted(seen | chosen)
        if len(known)==count:
            break
        a,b=max(zip(known,known[1:]),key=lambda pair:pair[1]-pair[0])
        chosen.add((a+b)//2)
    require(chosen-seen, 'canvas_followup_no_new_frames',409)
    return sorted(chosen)


def _prepared(studio, owner, pid, job):
    film, c = studio.film, job['commission']
    film.check_git_preview_readiness()
    creation = film.creation
    r = c['request']
    op=film.get_module(owner,job['canvas_operation_id'])
    obs=job['canvas_observations']
    require(digest(c)==job['commission_sha256'] and pid==c['project_id']==op['project_id']
            and op['status']=='completed' and op['version_id']==job['canvas_version_id']
            and op['input_sha256']==job['input_sha256'] and op['request_sha256']==digest(r)
            and op['job_id']==obs['author_job'] and op['scene_id']==c['scene_id']
            and r['configuration_sha256']==film.configuration_sha256 and r['current_scene_index']==0,
            'direction_canvas_changed',409)
    with studio.store.transaction() as db:
        p=studio.store._project(db,owner,pid)
        version,package=creation._version(db,owner,job['canvas_version_id'])
        path='modules/'+c['character_id']+'/art/character.mjs'
        require(p['revision']==r['expected_revision'] and version['operation_id']==op['id']
                and digest(package['input_document'])==job['input_sha256']
                and package['input_document']['art_direction']['character_windows']==obs['windows']
                and package['result']['module']['files_sha256'][path]==job['character_sha256'],
                'direction_canvas_changed',409)
        recordings=creation._recordings(db,p,r['film'])
        assets=creation._assets_for_operations(db,owner,[version['operation_id']])
    frozen=assemble_film_shot_preview(packages=[package],film=r['film'],film_sha256=r['film_sha256'],
        recordings=recordings,assets=assets,runtime_fingerprint=creation.runtime,
        runtime_identity=creation.runtime_capabilities['runtime_identity'],module_targets=[r['target']],
        host_files=creation.host_files,trusted_host_sha256=creation.hosts,image=creation.image,
        project_revision=r['expected_revision'],production_run_id=job['id'],preview_release=film.git_preview_release,
        ordinary_capture_policy=creation.configuration.get('capture_policy'),production_timeline_sha256=c['timeline_sha256'])
    snapshot=frozen['snapshot']
    require(snapshot['production_timeline_sha256']==c['timeline_sha256']
            and snapshot['frame_window']['start_frame']==0,'direction_canvas_changed',409)
    return snapshot


def _frames(sampler,owner,key,source,policy,raw,stopping):
    deadline=time.time()+480
    status=sampler.prepare_media(owner,key,source,policy,raw,deadline_at=deadline)
    while status['state'] in ('queued','running','cancelling'):
        if stopping.wait(1) or time.time()>=deadline:
            sampler.cancel(owner,key)
            raise ServiceError('canvas_followup_expired',409)
        status=sampler.get(owner,key)
    require(status['state']=='completed' and status.get('stop_proven') is True,
            'canvas_followup_sampling_failed',409)
    profile,doc,files,manifest=sampler.export_bundle(owner,key)
    indices=policy['frame_indices']
    stamps=doc['observation']['frames']
    require(profile==REVIEW_PACKED_PROFILE and doc['prompt_revision']=='visual-temporal-r1'
            and doc['media']['sha256']==source['media_sha256'] and doc['source_sha256']==source['film_sha256']
            and doc['goal']==policy['goal'] and len(stamps)==len(indices)
            and manifest['manifest_sha256']==status['sampling_manifest_sha256']
            and files.get('inputs/'+REVIEW_INPUT_NAME)==canonical_bytes(doc)
            and [f['sha256'] for f in manifest['frames']]==[f['sha256'] for f in stamps],
            'canvas_followup_sampling_changed',409)
    output=[]
    for n,row in zip(indices, stamps, strict=True):
        blob=files['inputs/'+row['file_name']]
        require(abs(row['time_seconds']*24-n)<1e-6 and sha256(blob).hexdigest()==row['sha256']
                and len(blob)<=MAX_IMAGE_BYTES,'canvas_followup_sampling_changed',409)
        with Image.open(BytesIO(blob)) as im:
            require(im.format in ('PNG','JPEG') and 0<im.width<=4096 and 0<im.height<=2160,
                    'canvas_followup_sampling_changed',409)
            output.append(im.convert('RGB'))
    return output,dict(sampling_id=key,manifest_sha256=manifest['manifest_sha256'],
                       image_sha256s=[row['sha256'] for row in stamps])


def sheet(indices,images):
    from .canvas_review import _png
    columns=3 if len(indices)>8 else 2
    board=Image.new('RGB',(columns*480,((len(indices)+columns-1)//columns)*296),'#172032')
    draw=ImageDraw.Draw(board)
    for i,(frame,image) in enumerate(zip(indices,images,strict=True)):
        x,y=i%columns*480,i//columns*296
        image.thumbnail((480,270))
        board.paste(image,(x+(480-image.width)//2,y+(270-image.height)//2))
        draw.text((x+6,y+274),'F '+str(frame),fill='white',font_size=16)
    return _png(board)


def generate(studio,owner,pid,job):
    require(studio.sampler is not None,'canvas_followup_unavailable',503)
    snapshot=_prepared(studio,owner,pid,job)
    count=snapshot['frame_window']['end_frame']
    review=job['canvas_review']
    indices=select_frames(job['canvas_observations']['windows'],count,review['issues'])
    shot_sampling_layers(indices)
    key='actor-'+job['id']
    from .canvas_budget import reserve,settle_render
    reserve(studio,job,'supplement:'+job['id'],tasks=0,renders=1,images=len(indices),
            seconds=snapshot['timeout_seconds'])
    result,raw=studio.film.render_git_preview(snapshot,owner=owner,operation_id=key,
        deadline_at=time.time()+snapshot['timeout_seconds'],stopping=studio.stopping)
    require(len(raw)==result['bytes'] and sha256(raw).hexdigest()==result['sha256'],
            'canvas_followup_media_changed',409)
    source=dict(owner=owner,project_id=pid,render_id=key,production_run_id=job['id'],
        media_sha256=result['sha256'],film_sha256=snapshot['sha256'],clip_offset_seconds=0)
    policy=dict(strategy=FORMAL_SHOT,frame_indices=indices,clip_id=key,review_profile=REVIEW_PACKED_PROFILE,
        source_sha256=snapshot['sha256'],goal='核对首段角色在补看窗口中的实际表演。')
    images,evidence=_frames(studio.sampler,owner,key,source,policy,raw,studio.stopping)
    settle_render(studio,job,'supplement:'+job['id'],result,frames=indices,evidence=evidence)
    data=sheet(indices,images)
    review.update(supplement_frames=indices,supplement_source=dict(evidence,
        snapshot_sha256=snapshot['sha256'],media_sha256=result['sha256'],
        timeline_sha256=job['commission']['timeline_sha256'],version_id=job['canvas_version_id'],
        context_sha256=digest(review['context'])))
    job['canvas_images']['supplement']=sha256(data).hexdigest()
    job['phase']='canvas_recheck'
    return {'supplement':data}
