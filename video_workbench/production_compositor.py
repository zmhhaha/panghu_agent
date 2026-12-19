"""Shot-local layer preview. All inputs resolve through the owner's project."""
from bisect import bisect_right
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
import subprocess
import tempfile

from PIL import Image, ImageChops
from agent_service.contracts import ServiceError
from .production_layers import require


def mapped_frame(reference, frame):
    source = reference['source']['source_range']
    target = reference['target']
    window = target['target_range']
    require(window['start_frame'] <= frame < window['end_frame'], 'reference_outside_window')
    keys = {window['start_frame']: source['start_frame'], window['end_frame']: source['end_frame']}
    keys.update({p['target_frame']: p['source_frame'] for p in target['event_mapping']})
    times = sorted(keys)
    i = bisect_right(times, frame)
    a, b = times[i-1:i+1]
    return keys[a] + (frame-a) * (keys[b]-keys[a]) // (b-a)


def replay(db, owner, project_id, shot, key):
    row = db.execute('SELECT document FROM production_shot_references WHERE owner=? AND project_id=? AND id=?',
                     (owner, project_id, key)).fetchone()
    require(row, 'production_reference_not_found', 404)
    ref = json.loads(row[0])
    src = ref['source']
    require(src['project_id'] == project_id and
            ref['target']['shot_id'] == shot['shot_id'] and src['approval']['status'] == 'approved',
            'production_reference_not_approved', 409)
    record = db.execute('SELECT p.document,p.video,r.document FROM production_shot_previews p '
        'JOIN production_runs r ON r.id=p.run_id AND r.owner=p.owner '
        'WHERE p.owner=? AND p.run_id=? AND p.id=? AND r.project_id=?',
        (owner, src['run_id'], src['approval']['ref'], project_id)).fetchone()
    require(record and record[1], 'production_reference_preview_missing', 409)
    preview, run = json.loads(record[0]), json.loads(record[2])
    adopted = run.get('production_scope', {}).get('adopted', {}).get(preview['scene_id'], {})
    require(adopted.get('module_version_id') == preview['version_id'] == src['version_id']
            and preview['status'] == 'completed' and preview['clip']['source_sha256'] == src['input_sha256']
            and sha256(record[1]).hexdigest() == preview['clip']['sha256'],
            'production_reference_source_changed', 409)
    if ref['mode']=='frame_replay':
        require(preview['clip']['sha256']==src['mode_data']['clip_sha256'],
                'production_reference_source_changed',409)
        return ref, bytes(record[1])
    from agent_service.contracts import digest
    source_item = next((i for i in run['items'] if i['scene_id']==preview['scene_id']),{})
    overlay = source_item.get('overlay') or {}
    require(overlay.get('sha256') and overlay['sha256']==preview.get('overlay_sha256'),
            'production_reference_source_changed',409)
    actors = overlay.get('reusable',{})
    spec = src['mode_data']
    if ref['mode']=='action_replay':
        require(digest(actors)==spec['parameters_sha256'] and len(spec['anchors'])==1,
                'production_reference_parameters_changed',409)
        name = spec['anchors'][0]
    else:
        name = spec['object_id']
        require(run.get('art_lock_sha256') == spec['art_pack_sha256']
            and digest(actors.get(name)) == spec['state_sha256'],
            'production_reference_object_changed',409)
    require(name in actors, 'production_reference_actor_missing',409)
    actor = actors[name]
    stored = db.execute('SELECT frames FROM production_layer_frames WHERE owner=? AND project=? AND cache_key=?',
                         (owner,project_id,actor['cache_key'])).fetchone()
    require(stored, 'production_layer_prefab_missing',409)
    return ref, dict(actor=actor,images=json.loads(stored[0]))


def png(db, owner, pid, key):
    row = db.execute('SELECT data FROM production_animatic_assets WHERE owner=? AND project_id=? '
                     'AND sha256=? AND mime_type=?', (owner, pid, key, 'image/png')).fetchone()
    require(row and sha256(row[0]).hexdigest() == key, 'production_layer_asset_unavailable', 409)
    image = Image.open(BytesIO(row[0]), formats=['PNG'])
    require(image.width * image.height <= 4096 * 2160, 'production_layer_asset_too_large')
    return image.convert('RGBA')


def transform(track, frame):
    require(type(track) is list and 1 <= len(track) <= 128, 'layer_keys_invalid')
    last = -1
    for k in track:
        require(type(k) is list and len(k) == 6 and type(k[0]) is int and last < k[0] and
                all(type(x) in (int,float) and math.isfinite(x) and abs(x) <= 32768 for x in k)
                and 0 < k[3] <= 8 and 0 <= k[5] <= 1, 'layer_key_invalid')
        last = k[0]
    i = bisect_right([k[0] for k in track], frame)
    a, b = track[max(0,i-1)], track[min(len(track)-1,i)]
    t = (frame-a[0]) / (b[0]-a[0]) if b[0] != a[0] else 0
    return [x+(y-x)*t for x,y in zip(a[1:], b[1:])]


def compose(base, image, mask, options, frame):
    x,y,scale,rotation,opacity = transform(options.get('keys', [[0,0,0,1,0,1]]), frame)
    if mask:
        require(mask.size == image.size, 'layer_mask_size_invalid')
        image = image.copy()
        image.putalpha(ImageChops.multiply(mask.getchannel('A'), image.getchannel('A')))
    # Inverse affine map keeps intermediate buffers bounded by the viewport.
    c = math.cos(math.radians(rotation))/scale
    s = math.sin(math.radians(rotation))/scale
    cx, cy = image.width/2, image.height/2
    fg = image.transform(base.size, Image.Transform.AFFINE,
        (c,s,cx-c*(cx+x)-s*(cy+y),-s,c,cy+s*(cx+x)-c*(cy+y)), Image.Resampling.BICUBIC)
    if opacity != 1:
        fg.putalpha(fg.getchannel('A').point(lambda p: round(p*opacity)))
    mode = options.get('blend','normal')
    require(mode in ('normal','multiply','screen'), 'layer_blend_invalid')
    if mode != 'normal':
        rgb = getattr(ImageChops, mode)(base.convert('RGB'), fg.convert('RGB'))
        blended = Image.composite(rgb, fg.convert('RGB'), base.getchannel('A'))
        blended.putalpha(fg.getchannel('A'))
        fg = blended
    base.alpha_composite(fg)


def decode(video, index, crop):
    cmd = ['ffmpeg','-v','error','-nostdin','-protocol_whitelist','pipe','-f','mov','-i','pipe:0',
           '-vf',f'select=eq(n\\,{index})','-frames:v','1','-f','image2pipe','-c:v','png','-']
    raw = subprocess.run(cmd, input=video, capture_output=True, timeout=20)
    require(raw.returncode == 0 and raw.stdout, 'reference_frame_unavailable',409)
    image = Image.open(BytesIO(raw.stdout)).convert('RGBA')
    if crop:
        x,y = crop['x'],crop['y']
        r,b = x+crop['width'], y+crop['height']
        require(r<=image.width and b<=image.height, 'reference_crop_outside_frame')
        image = image.crop((x,y,r,b))
    return image


def render(layers, owner, pid, request, *, transparent=False, replacement=None):
    shot = request.get('shot')
    manifest = layers.composition(owner, pid, shot)
    require('revision_id' in request and manifest['revision_id'] == request['revision_id'],
            'production_layer_revision_changed', 409)
    start, end = request.get('start_frame'), request.get('end_frame')
    require(type(start) is int and type(end) is int and 0 <= start < end <= manifest['shot_frame_count']
            and end-start <= 1440, 'production_layer_frame_invalid')
    tracks = request.get('tracks', {})
    rows = sorted((r for r in manifest['layers'] if r['visible'] and
        request.get('solo', r['layer_id']) == r['layer_id']), key=lambda r:r['occlusion_order'])
    require(rows and len(rows) <= 16 and type(tracks) is dict and
            set(tracks) <= {r['layer_id'] for r in manifest['layers']}, 'layer_tracks_invalid')
    canvas = rows[0]['coordinate_system']
    size = tuple(canvas['viewport'][k] for k in ('width','height'))
    require(canvas['name']=='screen' and max(size)<=2160 and min(size)>=2
        and math.prod(size)<=2073600 and math.prod(size)*len(rows)<=16000000,
        'layer_render_limit')
    sources = []
    with layers.store.transaction() as db:
        for r in rows:
            opts = tracks.get(r['layer_id'], {})
            ids = [d['id'] for d in r['dependencies'] if d['kind']=='resource']
            require(r['coordinate_system']==canvas and type(opts) is dict and ids and
                    set(opts) <= {'keys','blend','loop'} and type(opts.get('loop',False)) is bool,
                    'layer_source_invalid')
            masks = r['masks']
            require(len(masks)<=1, 'layer_mask_invalid')
            mask = png(db,owner,pid,masks[0]) if masks else None
            ref = None
            if ids[0].startswith('replay:'):
                require(len(ids)==1, 'layer_source_invalid')
                original = ids[0][7:]
                swaps = request.get('reference_upgrades', {})
                require(type(swaps) is dict and type(swaps.get(original, original)) is str,
                        'production_reference_upgrade_invalid')
                ref = replay(db, owner, pid, shot, swaps.get(original, original))
                if original in swaps:
                    old = db.execute('SELECT document FROM production_shot_references '
                        'WHERE id=? AND owner=? AND project_id=?',(original,owner,pid)).fetchone()
                    require(old and json.loads(old[0])['target'] == ref[0]['target'],
                            'production_reference_target_changed',409)
            elif ids[0].startswith('prefab:'):
                if replacement and r['layer_id'] == replacement['layer_id']:
                    require(ids[0] == 'prefab:'+replacement['old'], 'production_layer_revision_changed',409)
                    ids = ['prefab:'+replacement['new']]
                require(len(ids)==1, 'layer_source_invalid')
                saved = db.execute('SELECT frames FROM production_layer_frames WHERE owner=? '
                    'AND project=? AND cache_key=?', (owner,pid,ids[0][7:])).fetchone()
                require(saved, 'production_layer_prefab_missing',409)
                ids = json.loads(saved[0])
            sources.append((r,opts,ids,mask,ref))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)
        written = 0
        for frame in range(start,end):
            base = Image.new('RGBA', size)
            for r,opts,ids,mask,ref in sources:
                span = r['frame_range']
                if not span['start_frame'] <= frame < span['end_frame']:
                    continue
                local = frame-span['start_frame']
                if ref:
                    doc, raw = ref
                    source_frame = mapped_frame(doc,frame)
                    if isinstance(raw,bytes):
                        image = decode(raw,source_frame,doc['source']['mode_data']['crop'])
                    else:
                        actor = raw['actor']
                        span = actor['frame_range']
                        require(span['start_frame']<=source_frame<span['end_frame'], 'reference_outside_window')
                        sequence = raw['images']
                        pos = source_frame-span['start_frame']
                        pos = pos%len(sequence) if actor['track'].get('loop') else min(pos,len(sequence)-1)
                        with layers.store.transaction() as db:
                            asset = png(db,owner,pid,sequence[pos])
                        image = Image.new('RGBA',size)
                        compose(image,asset,None,actor['track'],source_frame)
                else:
                    index = local % len(ids) if opts.get('loop') else min(local,len(ids)-1)
                    with layers.store.transaction() as db:
                        image = png(db, owner, pid, ids[index])
                compose(base,image,mask,opts,frame)
            target = path/f'{frame-start:04}.png'
            base.save(target)
            written += target.stat().st_size
            require(written <= 512*1024*1024, 'production_layer_workspace_limit', 409)
        if transparent:
            dest = path/'overlay.mov'
            result = subprocess.run(['ffmpeg','-nostdin','-v','error','-framerate','24','-i',
                str(path/'%04d.png'),'-c:v','png','-threads','2',str(dest)],capture_output=True,timeout=300)
            require(not result.returncode and dest.stat().st_size <= 256*1024*1024,
                    'production_layer_overlay_invalid',409)
            return dest.read_bytes()
        output = path/'preview.mp4'
        result = subprocess.run(['ffmpeg','-nostdin','-v','error','-framerate','24','-i',str(path/'%04d.png'),
            '-vf','pad=ceil(iw/2)*2:ceil(ih/2)*2','-threads','2','-pix_fmt','yuv420p','-c:v','libx264',
            '-movflags','+faststart',str(output)], capture_output=True,timeout=90)
        require(result.returncode == 0, 'production_layer_preview_failed',409)
        return output.read_bytes()
