"""A single approved transparent overlay per scene, reused at the exact frozen film frames."""
from hashlib import sha256
from pathlib import Path
import json
import subprocess
import tempfile
from agent_service.contracts import digest, ServiceError
from .production_layers import require
from .production_shot_scope import scope_sha256


def apply_layers(store, owner, pid, raw, overlays, offset=0, *, trim_started=False):
    if not overlays:
        return raw
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        (work/'base.mp4').write_bytes(raw)
        command = ['ffmpeg','-nostdin','-v','error','-filter_complex_threads','1','-i','base.mp4']
        dimensions = subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0',
            '-show_entries','stream=width,height','-of','csv=p=0:s=x','base.mp4'],cwd=work,timeout=30)
        width,height = map(int,dimensions.strip().split(b'x'))
        filters = []
        prev = '[0:v]'
        for n, spec in enumerate(overlays, 1):
            with store.transaction() as db:
                saved = db.execute('SELECT data FROM production_overlays WHERE owner=? AND project_id=? '
                    'AND sha256=?',(owner,pid,spec['sha256'])).fetchone()
            require(saved and sha256(saved[0]).hexdigest()==spec['sha256'],'production_overlay_changed',409)
            (work/f'{n}.mov').write_bytes(saved[0])
            command += ['-i',f'{n}.mov']
            start = spec['start_frame'] - offset
            end = spec['end_frame'] - offset
            trim = ''
            if trim_started and start < 0:
                trim = f'trim=start_frame={-start},'
                start = 0
            require(0 <= start < end,'production_overlay_clock_changed',409)
            filters.append(f'[{n}:v]{trim}setpts=PTS-STARTPTS+{start}/24/TB[o{n}]')
            filters.append(f'[o{n}]scale={width}:{height}[s{n}]')
            filters.append(f"{prev}[s{n}]overlay=repeatlast=0:eof_action=pass:enable='between(n,{start},{end-1})'[v{n}]")
            prev = f'[v{n}]'
        command += ['-filter_complex',';'.join(filters),'-map',prev,'-map','0:a?',
                    '-c:a','copy','-c:v','libx264','-crf','15','-threads','2','-pix_fmt','yuv420p',
                    '-movflags','+faststart','out.mp4']
        try:
            job = subprocess.run(command, cwd=work, capture_output=True,timeout=480)
            require(job.returncode==0,'production_overlay_failed',409)
            def probe(path):
                output = subprocess.check_output(['ffprobe','-v','error','-count_packets','-show_entries',
                    'stream=codec_type,nb_read_packets,width,height,avg_frame_rate','-of','json',path],
                    cwd=work,timeout=45)
                return json.loads(output)['streams']
            require(probe('base.mp4')==probe('out.mp4'),'production_overlay_clock_changed',409)
            return (work/'out.mp4').read_bytes()
        except (OSError,subprocess.SubprocessError) as exc:
            raise ServiceError('production_overlay_failed',503) from exc


def attach(runs, owner, run_id, request):
    from .production_compositor import render
    shot = request.get('shot')
    require(type(shot) is dict and shot.get('run_id')==run_id,'production_layer_shot_invalid')
    def check(db):
        run = runs._read(db,run_id,owner)
        project = runs.store._project(db,owner,run['project_id'])
        scope = run.get('production_scope') or {}
        require(run['status']=='running' and scope.get('awaiting_decision') and not scope.get('paused')
                and scope_sha256(scope)==request.get('expected_sha256') and runs._matches(run,project,db)
                and not run.get('cancel_requested'),'production_shot_scope_changed',409)
        item = next((run['items'][i] for i in scope['authorized_indices']
                    if run['items'][i]['scene_id']==shot.get('scene_id')),None)
        require(item and item.get('module_version_id')==shot.get('version_id')
                and item['module_sha256']==shot.get('input_sha256')
                and item['scene_id'] not in scope.get('adopted',{}),'production_overlay_version_changed',409)
        state = item.get('shot_preview') or {}
        preview = state.get('revised_preview_id') if state.get('selected_version_id') != state.get(
            'original_version_id') and state.get('revised_media_ready') else state.get('preview_id')
        row = db.execute('SELECT document FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                         (preview,owner,run_id)).fetchone()
        proof = json.loads(row[0]) if row else {}
        require(proof.get('version_id')==shot['version_id'] and proof.get('snapshot_manifest'),
                'production_overlay_preview_required',409)
        return run,item,scope,proof['snapshot_manifest']
    with runs.store.transaction() as db:
        run,_,_,_ = check(db)
    pid = run['project_id']
    clear = request.get('clear') is True
    references = {}
    reusable = {}
    upgrades = request.get('reference_upgrades', {})
    require(type(upgrades) is dict, 'production_reference_upgrade_invalid')
    if not clear:
        current = runs.layer_store.composition(owner,pid,shot)
        for row in current['layers']:
            for dep in row['dependencies']:
                if row['visible'] and dep['kind']=='resource' and dep['id'].startswith('replay:'):
                    origin = dep['id'][7:]
                    references[origin] = upgrades.get(origin,origin)
                if row['visible'] and dep['kind']=='resource' and dep['id'].startswith('prefab:'):
                    reusable[row['layer_id']] = dict(cache_key=dep['id'][7:],
                        track=request.get('tracks',{}).get(row['layer_id'],{}),
                        frame_range=row['frame_range'])
        require(set(request.get('reference_upgrades',{})) <= set(references),
                'production_reference_not_used',409)
    data = None if clear else render(runs.layer_store,owner,pid,request,transparent=True)
    with runs.store.transaction() as db:
        run,item,scope,proof = check(db)
        db.execute('CREATE TABLE IF NOT EXISTS production_overlays (owner TEXT, project_id TEXT, sha256 TEXT, '
                   'data BLOB, PRIMARY KEY(owner,project_id,sha256))')
        if clear:
            item.pop('overlay',None)
            item['layers_disabled'] = True
        else:
            start,end = request['start_frame'],request['end_frame']
            require(end <= proof['shot_end_frame']-proof['shot_start_frame'],'production_overlay_clock_changed')
            sha = sha256(data).hexdigest()
            db.execute('INSERT OR IGNORE INTO production_overlays VALUES(?,?,?,?)',(owner,pid,sha,data))
            item['overlay'] = dict(sha256=sha,source=digest(request),version_id=shot['version_id'],
                references=references, reusable=reusable,
                parameters_sha256=digest(reusable),
                start_frame=proof['shot_start_frame']+start,end_frame=proof['shot_start_frame']+end)
            if not references and not request.get('solo') and reusable:
                item['overlay'].update(layer_request={k:request[k] for k in
                    ('shot','revision_id','tracks','start_frame','end_frame') if k in request},
                    layers_digest=digest(current['layers']))
        item.pop('shot_preview',None)
        if references:
            idx = run['items'].index(item)
            for neighbor in (idx-1,idx+1):
                if neighbor in scope['authorized_indices']:
                    other = run['items'][neighbor]
                    if other.get('module_version_id') and other['scene_id'] not in scope.get('adopted',{}):
                        other.pop('shot_preview',None)
                        other['preview_generation'] = other.get('preview_generation',0)+1
        item['preview_generation'] = item.get('preview_generation',0)+1
        scope.update(awaiting_decision=False,blockers=[],overlay_generation=scope.get('overlay_generation',0)+1)
        scope['batches'][-1]['state']='serving'
        runs._write(db,run)
        return runs.public(run,current=True)
