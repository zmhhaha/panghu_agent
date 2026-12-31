"""One disposable, offline scene preview. The controller owns the UID and wall timeout.

Run as a standalone script under the image's Playwright interpreter. Only
the requested scene is present. Transitions, final capture and independent
review remain the production host's responsibility.
"""
import base64
import hashlib
import json
import math
from pathlib import Path
import re
import sys


MAX_REQUEST = 6 * 1024 * 1024
MAX_IMAGE = 128 * 1024
ORIGIN = 'http://film-preview.invalid'
PARENT = ORIGIN + '/index.html'
REALM = ORIGIN + '/realm.html'
GUARD = ORIGIN + '/guard.mjs'
ASSETS = Path(__file__).resolve().parent / 'film_preview_assets'
if not ASSETS.exists():  # Same files in a source checkout.
    ASSETS = ASSETS.parent.parent / 'video_workbench' / 'motion_renderer'
LIBRARIES = {'assets/' + name: ASSETS / 'vendor' / name for name in (
    'three.module.min.js', 'three.LICENSE.txt', 'anime_timeline.mjs', 'anime.esm.min.js', 'animejs.LICENSE.txt')}
LIBRARIES['assets/film_composition.mjs'] = ASSETS / 'film_composition.mjs'
LIBRARIES['assets/film_pose.mjs'] = ASSETS / 'film_pose.mjs'
MIME = {'mjs': 'text/javascript', 'js': 'text/javascript', 'css': 'text/css',
        'html': 'text/html', 'svg': 'image/svg+xml', 'txt': 'text/plain'}
PARENT_HTML = b'''<!doctype html><body style="margin:0;overflow:hidden;background:white">
<iframe src="/realm.html" name="scene" sandbox="allow-scripts" width="1280" height="720"
 style="border:0;transform:scale(.5);transform-origin:0 0"></iframe>'''
REALM_HTML = b'''<!doctype html><body style="margin:0;overflow:hidden">
<div id="film-module-root" style="position:relative;width:1280px;height:720px;overflow:hidden"></div>'''


class PreviewError(Exception):
    pass


def _require(ok, code='preview_invalid_request'):
    if not ok:
        raise PreviewError(code)


def _unique(pairs):
    value = dict(pairs)
    _require(len(value) == len(pairs))
    return value


def _path(name, prefix):
    _require(type(name) is str and name.startswith(prefix) and len(name) <= 200
             and re.fullmatch(r'[A-Za-z0-9_./-]+', name)
             and all(part not in ('', '.', '..') for part in name.split('/')))


def _contexts(request):
    """Match hyperframes_film.mjs active-scene contexts, including rational time."""
    start, end, frames = request['start_frame'], request['end_frame'], request['frames']
    _require(type(start) is int and type(end) is int and 0 <= start < end <= 14400
             and end - start <= 1440 and type(frames) is list and 1 <= len(frames) <= 6
             and all(type(x) is int and 0 <= x < end - start for x in frames)
             and len(frames) == len(set(frames)))
    module = request['module']
    common = {key: module[key] for key in
              ('film_sha256', 'module_id', 'namespace', 'role', 'engine', 'scene_id', 'states')}
    _require(module['role'] == 'scene' and module['engine'] in ('canvas', 'html-svg', 'three')
             and re.fullmatch('[a-z][a-z0-9_]{0,63}', module['namespace'])
             and re.fullmatch('[0-9a-f]{64}', module['film_sha256'])
             and all(type(module[key]) is str and 0 < len(module[key]) <= 100
                     for key in ('module_id', 'scene_id'))
             and type(module['states']) is dict and set(module['states']) == {'entry', 'exit'}
             and len(json.dumps(module['states'], allow_nan=False, ensure_ascii=False).encode()) <= 65536)
    result = []
    for local in frames:
        frame = start + local
        gcd = math.gcd(frame, 24)
        result.append(dict(common, start_frame=start, end_frame=end, phase='active',
                           global_frame=frame, local_frame=local,
                           time=dict(numerator=frame // gcd, denominator=24 // gcd)))
    return result


def _artboard(paths, *, character_study=False):
    """Render every selected source on a separate, full-resolution Canvas2D surface."""
    if character_study:
        # One observer wraps the shared source. Check each slot separately so
        # a successful face cannot give credit for an empty body (or vice versa).
        setup = f"import {{draw,characterDrawCount}} from '/project/{paths[0]}';\n" + """
        const count=6;
        export function renderAt(frame) {
          contexts.forEach((ctx, i) => {
            ctx.reset();
            const before = characterDrawCount();
            draw(ctx, frame, i < 5 ? {view:'face', expression:i} : {view:'body'});
            if(characterDrawCount() !== before + 1) throw Error();
          });
          // Another slot may have hidden or cleared an earlier surface.
          for(const ctx of contexts) {
            const c=ctx.canvas;
            if(!c.isConnected || c.width!==1280 || c.height!==720 ||
               !c.checkVisibility({opacityProperty:true,visibilityProperty:true}) ||
               !new Uint32Array(ctx.getImageData(0,0,1280,720).data.buffer).some(p=>p!==0))
              throw Error();
          }
        }
        """
    else:
        imports = [f"import {{draw as d{i}}} from '/project/{name}';" for i, name in enumerate(paths)]
        draws = ','.join('d' + str(i) for i in range(len(paths)))
        setup = '\n'.join(imports) + '\nconst brushes=[' + draws + """], count=brushes.length;
        export function renderAt(frame){
          contexts.forEach((ctx,i)=>{ctx.reset();brushes[i](ctx,frame,{});});
        }
        """
    return setup + """
    const contexts=[];
    export function mount(root){
      const cols=Math.ceil(Math.sqrt(count)), rows=Math.ceil(count/cols);
      for(let i=0;i<count;i++){
        const c=document.createElement('canvas');
        c.width=1280; c.height=720;
        Object.assign(c.style,{position:'absolute',width:1280/cols+'px',height:720/cols+'px',
          left:(i%cols)*1280/cols+'px',top:(Math.floor(i/cols)+(cols-rows)/2)*720/cols+'px',
          background:'#e2e5e8',outline:'1px solid #69727b'});
        root.appendChild(c); contexts.push(c.getContext('2d'));
      }
    }
    export function dispose(){for(const ctx of contexts) ctx.canvas.remove();}
    """


# Keep this probe in the preview host. The committed modules contain only author source.
# Check changes to an attached canvas, not an author-supplied "drawn" flag.
ART_PROBE = b"""
const apply=Reflect.apply, pixels=CanvasRenderingContext2D.prototype.getImageData;
const attr=(cls,key)=>Object.getOwnPropertyDescriptor(cls.prototype,key).get;
const canvasOf=attr(CanvasRenderingContext2D,'canvas'),connected=attr(Node,'isConnected');
const width=attr(HTMLCanvasElement,'width'),height=attr(HTMLCanvasElement,'height');
const bounds=Element.prototype.getBoundingClientRect, style=window.getComputedStyle;
export function instrument(brush) {
  let calls=0;
  function draw(ctx,...args) {
    const canvas=apply(canvasOf,ctx,[]), w=apply(width,canvas,[]), h=apply(height,canvas,[]);
    const rect=apply(bounds,canvas,[]), css=style(canvas);
    if(!apply(connected,canvas,[]) || !w || !h || w>4096 || h>4096 || !rect.width || !rect.height
      || rect.left>=1280 || rect.top>=720 || rect.right<=0 || rect.bottom<=0
      || css.visibility==='hidden' || css.opacity==='0') return brush(ctx,...args);
    const before=apply(pixels,ctx,[0,0,w,h]).data;
    const result=brush(ctx,...args);
    if(result && typeof result.then==='function') throw Error();
    const after=apply(pixels,ctx,[0,0,w,h]).data;
    for(let i=0;i<before.length;i++) if(before[i]!==after[i]) {calls++;break;}
    return result;
  }
  return {draw,read:()=>calls};
}
"""


def _resources(request):
    module, allowed = request['module'], request['assets']
    files, entry, names = module['files'], module['entry'], module['assets']
    art_paths = []
    if 'art' in request:
        art = request['art']
        _require(type(art) is dict and set(art) - {'character_study'} == {'paths', 'study'}
                 and type(art['study']) is bool and module['engine'] == 'canvas'
                 and type(art['paths']) is list and 1 <= len(art['paths']) <= 8
                 and type(files) is dict)
        art_paths = art['paths']
        prefix = 'modules/' + module['namespace'] + '/art/'
        _require(all(type(path) is str and path.startswith(prefix)
                 and re.fullmatch(r'[a-z][a-z0-9_-]{0,47}\.mjs', path[len(prefix):])
                 and path in files and type(files[path]) is str
                 and len(files[path].encode()) <= 128 * 1024 for path in art_paths)
                 and len(set(art_paths)) == len(art_paths) and entry not in art_paths)
        if 'character_study' in art:
            _require(art['character_study'] is True and art['study']
                     and art_paths == [prefix + 'character.mjs'])
        if art['study']:
            _require(set(files) == set(art_paths) and names == [] and 'online_characters' not in request
                     and entry == 'modules/' + module['namespace'] + '/study.mjs')
            files = {**files, entry: _artboard(art_paths, character_study='character_study' in art)}
    _require(type(files) is dict and 1 <= len(files) <= 32
             and len({name.casefold() for name in files}) == len(files)
             and entry in files and entry.endswith('.mjs')
             and type(names) is list and len(names) <= 64 and len(set(names)) == len(names)
             and type(allowed) is dict and len(allowed) <= 128)
    result = {PARENT: PARENT_HTML, REALM: REALM_HTML}
    total = 0
    for name, source in files.items():
        _path(name, 'modules/' + module['namespace'] + '/')
        _require(name.rsplit('.', 1)[-1] in ('mjs', 'js', 'css', 'html', 'svg')
                 and type(source) is str)
        raw = source.encode()
        total += len(raw)
        _require(0 < len(raw) <= 512 * 1024 and total <= 2 * 1024 * 1024)
        result[ORIGIN + '/project/' + name] = raw
    for name in art_paths:
        # Preload the observer before evaluating any authored source. Neither
        # observer nor source is looked up on disk or by client-selected URL.
        result[ORIGIN + '/project/__preview/observe.mjs'] = ART_PROBE
        internal = '/project/__preview/' + name
        result[ORIGIN + internal] = result[ORIGIN + '/project/' + name]
        result[ORIGIN + '/project/' + name] = (
            "import {instrument} from '/project/__preview/observe.mjs';\n"
            f"import {{draw as brush}} from '{internal}';\n"
            "export const {draw,read:characterDrawCount}=instrument(brush);").encode()
    for name, checksum in allowed.items():
        _path(name, 'assets/')
        _require(re.fullmatch('[0-9a-f]{64}', checksum))
    characters, authored = {}, []
    if 'online_characters' in request:
        binding = request['online_characters']
        _require(type(binding) is dict and set(binding) - {'authored'} == {'sources', 'required'}
                 and type(binding['required']) is bool and type(binding['sources']) is dict
                 and 1 <= len(binding['sources']) <= 8)
        if 'authored' in binding:
            authored = binding['authored']
            _require(type(authored) is list and len(authored) == 1 and type(authored[0]) is str
                     and set(authored) == set(binding['sources']) and binding['required']
                     and re.fullmatch(r'assets/art/canvas-author-[a-f0-9]{32}/character/character\.mjs', authored[0]))
        for key, source in binding['sources'].items():
            _path(key, 'assets/art/')
            _require(not key.startswith('assets/art/canvas-author-') or key in authored)
            _require(key.endswith('.mjs') and type(source) is str and key in allowed)
            data = source.encode()
            _require(0 < len(data) <= 128 * 1024 and hashlib.sha256(data).hexdigest() == allowed[key])
            characters[key] = data
        if binding['required']:
            _require(module['engine'] == 'canvas' and characters.keys() <= set(names))
    for name in names:
        # Never resolve author-selected paths on disk. Series assets are
        # supplied exclusively through immutable, hash-verified input bytes.
        _require(name in allowed and (name in LIBRARIES or name in characters),
                 'preview_asset_unavailable')
        raw = characters[name] if name in characters else LIBRARIES[name].read_bytes()
        _require(hashlib.sha256(raw).hexdigest() == allowed[name], 'preview_asset_unavailable')
        if name in authored:
            # Only the host supplies the counter. Do not trust any counter
            # exposed by free-form artist code or change its production bytes.
            result[ORIGIN + '/project/__preview/observe.mjs'] = ART_PROBE
            internal = '/project/__preview/' + name
            result[ORIGIN + internal] = raw
            raw = ("import {instrument} from '/project/__preview/observe.mjs';\n"
                   f"import {{draw as brush}} from '{internal}';\n"
                   "export const {draw,read:characterDrawCount}=instrument(brush);").encode()
        result[ORIGIN + '/project/' + name] = raw
    result[GUARD] = (ASSETS / 'hyperframes_film_realm_guard.mjs').read_bytes()
    return result


def _page(browser, resources, blocked):
    # Opaque child origin, no listeners or filesystem URLs. Even same-origin
    # requests are fulfilled from this finite map or aborted.
    context = browser.new_context(viewport={'width': 640, 'height': 360},
                                  accept_downloads=False, offline=True)
    context.set_default_timeout(5000)
    context.add_init_script("""
        Object.defineProperty(Navigator.prototype, 'serviceWorker', {value: undefined});
        for (const key of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'WebTransport'])
          Object.defineProperty(globalThis, key, {value: undefined});
    """)
    policies = {
        PARENT: f"default-src 'none'; style-src 'unsafe-inline'; frame-src {REALM}",
        REALM: (f"default-src 'none'; sandbox allow-scripts; script-src {GUARD} {ORIGIN}/project/; "
                f"style-src 'unsafe-inline' {ORIGIN}/project/; img-src data: {ORIGIN}/project/; "
                f"connect-src {ORIGIN}/project/; worker-src 'none'; frame-src 'none'; "
                "base-uri 'none'; form-action 'none'"),
    }
    documents = {PARENT, REALM}

    def serve(route):
        req = route.request
        url = req.url
        if (req.method != 'GET' or url not in resources
                or req.is_navigation_request() != (url in policies)
                or url in policies and url not in documents):
            blocked.add('request')
            return route.abort()
        documents.discard(url)
        headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                   'Referrer-Policy': 'no-referrer'}
        if url in policies:
            headers['Content-Security-Policy'] = policies[url]
        else:
            headers['Access-Control-Allow-Origin'] = '*'
        route.fulfill(body=resources[url], content_type=MIME[url.rsplit('.', 1)[1]] + '; charset=utf-8',
                      headers=headers)

    context.route('**/*', serve)
    page = context.new_page()
    page.on('console', lambda message: blocked.add('csp') if message.type == 'error'
            and 'content security policy' in message.text.lower() else None)
    page.goto(PARENT, wait_until='load')
    page.on('framenavigated', lambda _: blocked.add('navigation'))
    return page


# Preserve the production frame contract while Chromium scales the embedded
# scene down to 640x360. Authored code only runs inside the opaque frame.
LOAD = """async ({entry, frames, guard, required, pose, poseSources, clock}) => {
    if (window.origin !== 'null' || navigator.serviceWorker !== undefined) throw Error();
    function freeze(value) {
      if (value && typeof value === 'object') {
        for (const child of Object.values(value)) freeze(child);
        Object.freeze(value);
      }
    }
    freeze(frames);
    const root = document.getElementById('film-module-root');
    const {installFilmRealmGuard} = await import(guard);
    const observe = installFilmRealmGuard(frames[0].engine);
    const poseLibrary = clock ? await import('/project/assets/film_pose.mjs') : null;
    const counters = [];
    const sourceCounters = new Map();
    const monitor = pose ? poseLibrary.createPoseMonitor(clock.end-clock.start, {
      root, sources:poseSources, readSource:path=>sourceCounters.get(path)?.read()
    }) : null;
    function at(i) {
      if (!clock) return frames[i];
      const global = clock.start + i;
      let a=global,b=24;
      while(b) [a,b]=[b,a%b];
      const frame={...frames[0],local_frame:i,global_frame:global,
        time:{numerator:global/a,denominator:24/a}};
      freeze(frame);
      return frame;
    }
    for (const url of required) {
      const {characterDrawCount, characterReachErrorCount} = await import(url);
      if (typeof characterDrawCount !== 'function') throw Error();
      // Older locked characters and the art probe only export the draw counter.
      const counter = { read: characterDrawCount, reach: characterReachErrorCount };
      counters.push(counter);
      sourceCounters.set(new URL(url).pathname.slice('/project/'.length), counter);
    }
    const module = await import(entry);
    for (const key of ['mount', 'renderAt', 'dispose'])
      if (typeof module[key] !== 'function') throw Error();
    const poseErrors = [];
    function poseError(frame,code) { if(poseErrors.length<24) poseErrors.push({frame,code}); }
    Object.defineProperty(window, '__scene', {value: Object.freeze({
      async mount() { await module.mount(root, clock ? at(0) : frames[0]); await document.fonts.ready; },
      async render(first, last, sampled) {
        let performed;
        for (let i = first; i <= last; i++) {
        const sample = sampled && i === last;
        for (let j = 0; j < counters.length; j++) {
          const counter = counters[j];
          if (sample) counter.before = counter.read();
          counter.misses = counter.reach?.();
        }
        const frame=at(i);
        monitor?.begin(frame.local_frame);
        try { await module.renderAt(frame); }
        catch(error) {
          if (!monitor) throw error;
          poseError(frame.local_frame,'render_failed');
        }
        finally { monitor?.end(); }
        // Font readiness is stable after mount. Avoid an extra browser round trip
        // and layout/font wait for every unrequested validation frame.
        if (sample) await document.fonts.ready;
        observe();
        const draws = [];
        let missed = false;
        for (let j = 0; j < counters.length; j++) {
          const counter = counters[j];
          if (sample) draws[j] = counter.read() > counter.before;
          if (counter.reach && counter.reach() > counter.misses) missed = true;
        }
        if (monitor && missed) poseError(frame.local_frame,'hand_target_miss');
        performed = {draws, missed:sample && missed};
        }
        return performed;
      },
      finishPose() {
        if (!monitor) return null;
        const report=monitor.finish();
        return {...report,errors:[...report.errors,...poseErrors].slice(0,24)};
      },
      async dispose() { await module.dispose(); }
    })});
}"""


def _capture(browser, resources, entry, frames, required=(), *, pose=False, clock=None, pose_sources=None):
    blocked = set()
    stage = 'preview_load_failed'
    try:
        page = _page(browser, resources, blocked)
        page_errors = set()
        page.on('pageerror', lambda _: page_errors.add('error'))
        realm = page.frame(name='scene')
        realm.evaluate(LOAD, dict(entry=ORIGIN + '/project/' + entry, frames=frames, guard=GUARD,
                                   pose=pose, clock=clock, poseSources=list(required if pose_sources is None else pose_sources),
                                   required=[ORIGIN + '/project/' + name for name in required]))
        stage = 'preview_mount_failed'
        realm.evaluate('() => window.__scene.mount()')
        images, draws, missed = [], {}, []
        stage = 'preview_render_failed'
        previous = -1
        for sample, context in enumerate(frames):
            index = context['local_frame'] if clock else sample
            performed = realm.evaluate('([first,last]) => window.__scene.render(first,last,true)',
                                       [previous + 1 if clock else index, index])
            previous = index
            if performed['missed']:
                missed.append(context['local_frame'])
            for name, call in zip(required, performed['draws'], strict=True):
                if call is True:
                    draws.setdefault(name, []).append(context['local_frame'])
            for quality in (82, 60, 38):
                raw = page.screenshot(type='jpeg', quality=quality)
                if len(raw) <= MAX_IMAGE:
                    break
            _require(0 < len(raw) <= MAX_IMAGE, 'preview_image_too_large')
            images.append(base64.b64encode(raw).decode('ascii'))
        if pose and previous < clock['end'] - clock['start'] - 1:
            realm.evaluate('([first,last]) => window.__scene.render(first,last,false)',
                           [previous + 1, clock['end'] - clock['start'] - 1])
        report = realm.evaluate('() => window.__scene.finishPose()') if pose else None
        stage = 'preview_dispose_failed'
        realm.evaluate('() => window.__scene.dispose()')
        _require(not blocked, 'preview_policy_blocked')
        _require(not page_errors, 'preview_render_failed')
        result = dict(images=images, character_draws=draws) if required else {'images': images}
        if missed:
            result['character_reach_errors'] = missed
        if pose:
            result['pose_report'] = report
        return result
    except PreviewError:
        raise
    except Exception:
        raise PreviewError('preview_policy_blocked' if blocked else stage) from None


def _chromium_args(engine):
    args = ['--disable-background-networking', '--disable-accelerated-2d-canvas',
            '--host-resolver-rules=MAP * ~NOTFOUND', '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']
    # Forcing SwiftShader for plain SVG can stall screenshots on ARM workers.
    if engine == 'html-svg':
        return args + ['--disable-gpu']
    return args + ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader']


def render(raw):
    try:
        _require(len(raw) <= MAX_REQUEST)
        request = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        _require(type(request) is dict and set(request) - {'online_characters', 'art', 'pose_scan'} ==
                 {'module', 'start_frame', 'end_frame', 'frames', 'assets'})
        frames = _contexts(request)
        resources = _resources(request)
        characters = request.get('online_characters', {})
        art_paths = request.get('art', {}).get('paths', [])
        required = [*art_paths, *(characters['sources'] if characters.get('required') else ())]
        pose_enabled = (request['module']['engine'] == 'canvas' and characters.get('required') is True
                        and 'assets/film_pose.mjs' in request['assets']
                        and not request.get('art', {}).get('study', False))
        _require('pose_scan' not in request or pose_enabled and type(request['pose_scan']) is bool)
        _require(not pose_enabled or 'assets/film_pose.mjs' in request['module']['assets'])
        pose = pose_enabled and request.get('pose_scan', True)
        clock = None
        if pose_enabled:
            _require(request['frames'] == sorted(request['frames']))
            clock = dict(start=request['start_frame'], end=request['end_frame'])
    except PreviewError as exc:
        return {'error': str(exc)}
    except OSError:
        return {'error': 'preview_asset_unavailable'}
    except (KeyError, ValueError, TypeError, RecursionError, AttributeError):
        return {'error': 'preview_invalid_request'}
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as api:
            browser = api.chromium.launch(headless=True, timeout=10000,
                                          args=_chromium_args(request['module']['engine']))
            try:
                result = _capture(browser, resources, request['module']['entry'], frames, required,
                                  pose=pose, clock=clock,
                                  pose_sources=characters.get('sources', {}) if characters.get('required') else ())
                if art_paths:
                    draws = result['character_draws']
                    result['art_draws'] = {name: draws.pop(name) for name in art_paths if name in draws}
                return result
            finally:
                browser.close()
    except PreviewError as exc:
        return {'error': str(exc)}
    except Exception:
        return {'error': 'preview_renderer_unavailable'}


if __name__ == '__main__':
    print(json.dumps(render(sys.stdin.buffer.read(MAX_REQUEST + 1)), separators=(',', ':')))
