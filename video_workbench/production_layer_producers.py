"""Bounded declarative preview producers. No user scripts, URLs or SVG markup."""
import base64
import json
import re
from pathlib import Path
from hashlib import sha256
from agent_service.contracts import digest, ServiceError
from .production_layers import require

ROOT = Path(__file__).parent
JS = ROOT / 'motion_renderer' / 'layer_prefab.mjs'
THREE = ROOT / 'motion_renderer' / 'vendor' / 'three.module.min.js'


FRAME_LIMIT = 24 * 60
CHUNK = 24


def browser_frames(recipe, start, end):
    from playwright.sync_api import sync_playwright, Error as BrowserError
    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(offline=True, service_workers='block')
            page.set_content('''<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-eval' data: blob:; worker-src blob:; img-src data:; connect-src 'none'">''')
            page.route('**/*', lambda route: route.abort())
            if recipe['engine'] == 'three':
                module = base64.b64encode(THREE.read_bytes()).decode()
                page.evaluate("async src => {window.threeURL='data:text/javascript;base64,'+src; window.THREE = await import(window.threeURL)}",module)
            page.evaluate(JS.read_text(encoding='utf8'), recipe)
            for i in range(start, end):
                if 'code' in recipe:
                    page.evaluate('i => window.requestFrame(i)', i)
                    page.wait_for_function('window.result !== null', timeout=6000)
                    output = page.evaluate('window.result')
                    require(type(output) is str, 'layer_program_execution_failed')
                else:
                    output = page.evaluate('i => window.draw(i)', i)
                yield base64.b64decode(output,validate=True)
        except BrowserError as exc:
            raise ServiceError('layer_program_execution_failed',422) from exc
        finally:
            browser.close()


def remote_frames(url, recipe, count, *, start=0):
    for offset in range(start, start + count, CHUNK):
        stop = min(start+count, offset+CHUNK)
        yield from _fetch(url, recipe, offset, stop)


def _fetch(url, recipe, start, end):
    import httpx
    try:
        with httpx.Client(timeout=90, trust_env=False) as client:
            result = client.post(url.rstrip('/') + '/render', json=dict(recipe=recipe, start=start, end=end))
            result.raise_for_status()
            encoded = result.json()
            require(type(encoded) is list and len(encoded)==end-start, 'layer_runtime_count_invalid',502)
            return [base64.b64decode(s, validate=True) for s in encoded]
    except (ValueError,httpx.HTTPError) as exc:
        raise ServiceError('production_layer_renderer_unavailable',503) from exc


def produce(assets, owner, pid, recipe, *, worker=False, window=None):
    import os
    endpoint = None if worker else os.environ.get('VIDEO_LAYER_RUNTIME_URL')
    require(type(recipe) is dict, 'layer_prefab_recipe_invalid')
    engine = recipe.get('engine')
    require(engine in ('canvas','svg','three','python2d'), 'layer_engine_invalid')
    spec = recipe.get('recipe') if engine=='python2d' else recipe
    require(type(spec) is dict and all(type(spec.get(k)) is int and 1 <= spec[k] <= maximum
        for k,maximum in [('width',1280),('height',720),('frame_count',FRAME_LIMIT)]), 'layer_prefab_size_invalid')
    count = spec['frame_count']
    start,end = window if window is not None else (0,count)
    require(type(start) is int and type(end) is int and 0 <= start < end <= count and
            (not worker or end-start <= (CHUNK if window is not None else 32)), 'layer_frame_window_invalid')
    if engine=='python2d':
        from .python2d_renderer import render_frame,validate_recipe
        validate_recipe(spec, layer=True)
        revision = (ROOT/'python2d_renderer.py').read_bytes()
    else:
        if 'code' in spec:
            spec = {'color':'#000000', 'shape':'box', **spec}
        if 'actors' in spec:
            from agent_service.layer_program import validate
            validate(spec['actors'])
        if 'code' in spec:
            from agent_service.layer_program import validate_code
            validate_code(spec['code'])
            require('actors' not in spec, 'layer_prefab_recipe_invalid')
        require(set(spec)-{'actors','code'}=={'engine','width','height','frame_count','color','shape'} and
                spec['shape'] in ('box','sphere') and type(spec['color']) is str and
                re.fullmatch('#[a-fA-F0-9]{6}',spec['color']), 'layer_prefab_recipe_invalid')
        revision = JS.read_bytes() + (THREE.read_bytes() if engine=='three' else b'')
    key = digest(dict(source=sha256(revision).hexdigest(), recipe=recipe, window=[start,end] if worker else None))
    with assets.store.transaction() as db:
        assets.store._project(db, owner, pid)
        db.execute('CREATE TABLE IF NOT EXISTS production_layer_frames (owner TEXT, project TEXT, cache_key TEXT, frames TEXT, PRIMARY KEY(owner,project,cache_key))')
        hit = db.execute('SELECT frames FROM production_layer_frames WHERE owner=? AND project=? AND cache_key=?',
            (owner,pid,key)).fetchone()
        if hit:
            frames = json.loads(hit[0])
            for frame in frames:
                row = db.execute('SELECT data FROM production_animatic_assets WHERE owner=? AND project_id=? AND sha256=?',
                    (owner,pid,frame)).fetchone()
                require(row and sha256(row[0]).hexdigest()==frame,'layer_cache_changed',409)
            return dict(cache_key=key,frames=frames,hit=True)
    if endpoint:
        source = remote_frames(endpoint,recipe,end-start,start=start)
    elif not worker and os.getenv('KUBERNETES_SERVICE_HOST'):
        raise ServiceError('production_layer_renderer_unavailable',503)
    else:
        source = (render_frame(spec,i,layer=True) for i in range(start,end)) if engine=='python2d' else browser_frames(recipe,start,end)
    try:
        frames = []
        written = 0
        for data in source:
            written += len(data)
            require(written <= 512*1024*1024, 'production_layer_workspace_limit', 409)
            require(data.startswith(b'\x89PNG\r\n\x1a\n') and int.from_bytes(data[16:20],'big')==spec['width']
                    and int.from_bytes(data[20:24],'big')==spec['height'],'layer_runtime_png_invalid',502)
            frames.append(assets.store_asset(owner,pid,'image/png',data)['sha256'])
        require(len(frames)==end-start,'layer_runtime_count_invalid',502)
    except (ImportError,RuntimeError,OSError) as exc:
        raise ServiceError('production_layer_renderer_unavailable',503) from exc
    with assets.store.transaction() as db:
        db.execute('INSERT OR IGNORE INTO production_layer_frames VALUES (?,?,?,?)',(owner,pid,key,json.dumps(frames)))
    return dict(cache_key=key,frames=frames,hit=False)


def planned_layers(run, item):
    if item.get('team_result'):
        return item['team_result']['program']
    mapping = ((run.get('frozen') or {}).get('joint_plan') or {}).get('scene_adaptation') or {}
    return next((g.get('layer_program') for g in mapping.get('scenes', [])
                 if g.get('project_scene_id') == item['scene_id']), None)


def create_program_layers(layers, assets, owner, pid, shot, program, count):
    from agent_service.layer_program import split
    receipts = []
    for order,(role,engine,actors) in enumerate(split(program)):
        spec = dict(engine=engine,width=1280,height=720,frame_count=count,
                    color=actors[0].get('color','#000000'),shape='box')
        if 'code' in actors[0]:
            spec['code']=actors[0]['code']
        else:
            spec['actors']=actors
        prefab = produce(assets,owner,pid,spec)
        body = dict(shot=shot, shot_frame_count=count, layer=dict(
            layer_id=f'{role}-{engine}-{order}', occlusion_order=order, masks=[], anchors=[],
            coordinate_system=dict(name='screen',viewport=dict(width=1280,height=720)),
            frame_range=dict(clock='shot',start_frame=0,end_frame=count),
            dependencies=[dict(kind='resource',id='prefab:'+prefab['cache_key'])]))
        record = layers.create(owner,pid,body,'program-'+digest(body))
        receipts.append(dict(record_id=record['id'],engine=engine,role=role,hit=prefab['hit']))
    return receipts
