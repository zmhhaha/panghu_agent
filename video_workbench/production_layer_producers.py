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


def produce(assets, owner, pid, recipe):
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
        require(set(spec)=={'engine','width','height','frame_count','color','shape'} and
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
    source = (render_frame(spec,i) for i in range(spec['frame_count'])) if engine=='python2d' else browser_frames(recipe)
    try:
        frames = [assets.store_asset(owner,pid,'image/png',data)['sha256'] for data in source]
    except (ImportError,RuntimeError,OSError) as exc:
        raise ServiceError('production_layer_renderer_unavailable',503) from exc
    with assets.store.transaction() as db:
        db.execute('INSERT OR IGNORE INTO production_layer_frames VALUES (?,?,?,?)',(owner,pid,key,json.dumps(frames)))
    return dict(cache_key=key,frames=frames,hit=False)
