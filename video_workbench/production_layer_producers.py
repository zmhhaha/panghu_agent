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


def browser_frames(recipe):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(offline=True)
            page.route('**/*', lambda route: route.abort())
            if recipe['engine'] == 'three':
                module = base64.b64encode(THREE.read_bytes()).decode()
                page.evaluate("async src => {window.THREE = await import('data:text/javascript;base64,' + src)}",module)
            page.evaluate(JS.read_text(encoding='utf8'), recipe)
            for i in range(recipe['frame_count']):
                yield base64.b64decode(page.evaluate('i => window.draw(i)', i),validate=True)
        finally:
            browser.close()


def remote_frames(url, recipe, count):
    import httpx
    try:
        with httpx.Client(timeout=90, trust_env=False) as client:
            result = client.post(url.rstrip('/') + '/render', json=recipe)
            result.raise_for_status()
            encoded = result.json()
            require(type(encoded) is list and len(encoded)==count, 'layer_runtime_count_invalid',502)
            return [base64.b64decode(s, validate=True) for s in encoded]
    except (ValueError,httpx.HTTPError) as exc:
        raise ServiceError('production_layer_renderer_unavailable',503) from exc


def produce(assets, owner, pid, recipe, *, worker=False):
    import os
    endpoint = None if worker else os.environ.get('VIDEO_LAYER_RUNTIME_URL')
    require(type(recipe) is dict, 'layer_prefab_recipe_invalid')
    engine = recipe.get('engine')
    require(engine in ('canvas','svg','three','python2d'), 'layer_engine_invalid')
    spec = recipe.get('recipe') if engine=='python2d' else recipe
    require(type(spec) is dict and all(type(spec.get(k)) is int and 1 <= spec[k] <= maximum
        for k,maximum in [('width',1280),('height',720),('frame_count',32)]), 'layer_prefab_size_invalid')
    if engine=='python2d':
        from .python2d_renderer import render_frame,validate_recipe
        validate_recipe(spec)
        revision = (ROOT/'python2d_renderer.py').read_bytes()
    else:
        if 'actors' in spec:
            from agent_service.layer_program import validate
            validate(spec['actors'])
        require(set(spec)-{'actors'}=={'engine','width','height','frame_count','color','shape'} and
                spec['shape'] in ('box','sphere') and type(spec['color']) is str and
                re.fullmatch('#[a-fA-F0-9]{6}',spec['color']), 'layer_prefab_recipe_invalid')
        revision = JS.read_bytes() + (THREE.read_bytes() if engine=='three' else b'')
    key = digest(dict(source=sha256(revision).hexdigest(), recipe=recipe))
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
        source = remote_frames(endpoint,recipe,spec['frame_count'])
    elif not worker and os.getenv('KUBERNETES_SERVICE_HOST'):
        raise ServiceError('production_layer_renderer_unavailable',503)
    else:
        source = (render_frame(spec,i) for i in range(spec['frame_count'])) if engine=='python2d' else browser_frames(recipe)
    try:
        frames = [assets.store_asset(owner,pid,'image/png',data)['sha256'] for data in source]
    except (ImportError,RuntimeError,OSError) as exc:
        raise ServiceError('production_layer_renderer_unavailable',503) from exc
    with assets.store.transaction() as db:
        db.execute('INSERT OR IGNORE INTO production_layer_frames VALUES (?,?,?,?)',(owner,pid,key,json.dumps(frames)))
    return dict(cache_key=key,frames=frames,hit=False)


def planned_layers(run, item):
    mapping = ((run.get('frozen') or {}).get('joint_plan') or {}).get('scene_adaptation') or {}
    return next((g.get('layer_program') for g in mapping.get('scenes', [])
                 if g.get('project_scene_id') == item['scene_id']), None)


def create_program_layers(layers, assets, owner, pid, shot, program, count):
    from agent_service.layer_program import split
    receipts = []
    for order,(role,engine,actors) in enumerate(split(program)):
        spec = dict(engine=engine,width=1280,height=720,frame_count=min(count,32),
                    color=actors[0]['color'],shape='box',actors=actors)
        prefab = produce(assets,owner,pid,spec)
        body = dict(shot=shot, shot_frame_count=count, layer=dict(
            layer_id=f'{role}-{engine}-{order}', occlusion_order=order, masks=[], anchors=[],
            coordinate_system=dict(name='screen',viewport=dict(width=1280,height=720)),
            frame_range=dict(clock='shot',start_frame=0,end_frame=count),
            dependencies=[dict(kind='resource',id='prefab:'+prefab['cache_key'])]))
        record = layers.create(owner,pid,body,'program-'+digest(body))
        receipts.append(dict(record_id=record['id'],engine=engine,role=role,hit=prefab['hit']))
    return receipts
