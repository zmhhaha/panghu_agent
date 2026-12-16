"""Probe a pinned method renderer and write a new, independently verified admission.

Run from the source root with python -m video_workbench.examples.admit_method_renderer.
The default checks the requests locally. Pass --execute for three isolated Docker
renders. Retain the renderer ledger and operations alongside both admission files.
The tool never switches the running service or creates a workbench experiment.
"""
import argparse
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from agent_service.contracts import canonical_bytes
from agent_service.profiles import video_animation_method as contract
from video_workbench import animejs_library, ink_landscape_library
from video_workbench.animation_creation_renderer import _plain, _write
from video_workbench.animation_method_renderer import (
    ASSET_SHA256, HYPERFRAMES_CORE_SHA256, PROJECT_RUNTIME, MethodAnimationRenderer,
)
from video_workbench.learning_drawing_libraries import executed_drawing_functions


CANVAS = """<canvas width="320" height="180"></canvas>
<script type="module">
import * as ink from './assets/ink-landscape.mjs';
const ctx=document.querySelector('canvas').getContext('2d');
window.__animationExperiment={seek(seconds){
 const x=95+seconds*190;
 const {result}=ink.createStrokeGroupDocument([{id:'ridge',strokes:[{id:'line',
   points:[{x:20,y:140},{x,y:50},{x:300,y:140}],options:{width:14}}]}],
   {width:320,height:180,seed:23});
 ink.renderCanvas(ctx,result,{paperTexture:0,clear:true});
}};
</script>"""
THREE = """<script type="module">
import * as THREE from './assets/three.module.min.js';
const renderer=new THREE.WebGLRenderer({antialias:false,preserveDrawingBuffer:true});
renderer.setSize(320,180);document.body.appendChild(renderer.domElement);
const scene=new THREE.Scene(),camera=new THREE.PerspectiveCamera(40,320/180,.1,100);
camera.position.z=5;
const box=new THREE.Mesh(new THREE.BoxGeometry(1,1,1),new THREE.MeshBasicMaterial({color:'#ffb347'}));
scene.add(box);
window.__animationExperiment={seek(seconds){
 box.rotation.y=seconds;box.position.x=seconds*2-1;renderer.render(scene,camera);
}};
</script>"""
ANIME = """<svg width="320" height="180"><circle id="dot" cx="35" cy="90" r="20" fill="#269690"/></svg>
<script type="module">
import {createFrameTimeline} from './assets/anime_timeline.mjs';
const state={x:35},timeline=createFrameTimeline({fps:24,durationFrames:24});
timeline.add(state,{x:[35,285],duration:1000});
window.__animationExperiment={seek(seconds){
 const frame=Math.round(seconds*24);
 timeline.renderAt({global_frame:frame,time:{numerator:frame,denominator:24}});
 document.querySelector('#dot').setAttribute('cx',state.x);
}};
</script>"""


def probe_input(name):
    engine, scene = {'canvas': ('canvas', CANVAS), 'three': ('three', THREE),
                     'animejs': ('html-svg', ANIME)}[name]
    html = '<!doctype html><style>body{margin:0}canvas,svg{display:block}</style><body>' + scene
    source = dict(engine=engine, files={'scene.html': html},
        strategy=dict(description='Absolute-time ' + name + ' probe', tradeoffs='Technical validation only'))
    bounds = dict(width=320, height=180, fps=24, duration_seconds=1, allowed_engines=[engine])
    if name == 'canvas':
        library = ink_landscape_library.descriptor()
        bounds.update(drawing_library='ink-landscape', drawing_libraries={'ink-landscape': library})
        assets = library['assets']
    elif name == 'animejs':
        library = animejs_library.descriptor()
        bounds.update(authoring_libraries={'animejs': library})
        assets = library['assets']
    else:
        assets = {key: ASSET_SHA256[key] for key in ('three.module.min.js', 'three.LICENSE.txt')}
    document = dict(schema=contract.INPUT_SCHEMA, mode='create', goal='Check deterministic ' + name + ' rendering',
        criteria=[dict(id='seek', description='Deterministic forward and reverse seeks', requires_motion=True)],
        methods=[], constraints=bounds, feedback='', base_source=None, reference=None, comparison=None,
        assets=assets, observation=dict(frames=[], audio_observed=False, motion_observed=False,
            limitations=['Technical probe only']))
    return source, document


def admit(*, image, assets_dir, output, render_root=None, execute=False):
    output = _plain(output)
    if output.exists():
        raise FileExistsError(output)
    root = _plain(render_root) if render_root else output / 'renderer'
    settings = dict(root=root, image=image, assets_dir=assets_dir, hyperframes=True, legacy_bridge=True)
    candidate = MethodAnimationRenderer(**settings, enabled=execute, candidate_engines=('canvas', 'three'),
        candidate_authoring_libraries=('animejs',))
    base = candidate.capabilities()
    if not {'three.module.min.js', 'three.LICENSE.txt'} <= base['assets'].keys():
        raise ValueError('Three.js assets missing')
    ink_landscape_library.read_assets()
    run = uuid4().hex
    probes = {}
    for name in ('canvas', 'three', 'animejs'):
        operation = f'method-admission-{run}-{name}'
        source, document = probe_input(name)
        request = candidate._snapshot(operation, source, document, [])['request']
        probes[name] = (operation, source, document, request)
    if not execute:
        return dict(status='preflight_only', requests={name: row[-1]['schema'] for name, row in probes.items()})

    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    evidence = {}
    for name, (operation, source, document, request) in probes.items():
        result = candidate.render(operation, source, document, sound_events=[])
        if not result or result.get('technical_passed') is not True:
            raise RuntimeError(f'{operation} failed technical validation')
        record = dict(operation_id=operation, evidence_sha256=result['technical']['evidence_sha256'])
        if name == 'canvas':
            if 'renderCanvas' not in executed_drawing_functions(result['runtime']):
                raise RuntimeError(f'{operation} did not execute renderCanvas')
            record.update(drawing_libraries=request['drawing_libraries'])
        if name == 'animejs' and result['runtime'].get('authoring_libraries') != request['authoring_libraries']:
            raise RuntimeError(f'{operation} did not load Anime.js')
        evidence[name] = record

    # The authoring admission is bound to the identity of the admitted engine set.
    engine_file = output / 'engine-admission.json'
    library_file = output / 'authoring-library-admission.json'
    identity = base['runtime_identity']
    engine_admission = dict(schema='video.animation-engine-admission.v2', assets=base['assets'],
        image_digest=identity['image_digest'], host_sha256=identity['host_sha256'],
        engine_runtime_sha256=identity['engine_runtime_sha256'],
        project_runtime_sha256=hashlib.sha256(PROJECT_RUNTIME.read_bytes()).hexdigest(),
        hyperframes_core_sha256=HYPERFRAMES_CORE_SHA256,
        evidence={key: evidence[key] for key in ('canvas', 'three')})
    _write(engine_file, canonical_bytes(engine_admission))
    admitted = MethodAnimationRenderer(**settings, engine_admission_file=engine_file).capabilities()
    authoring = {'animejs': animejs_library.descriptor()}
    _write(library_file, canonical_bytes(dict(schema='video.animation-authoring-library-admission.v1',
        runtime_identity=admitted['runtime_identity'], authoring_libraries=authoring, evidence=evidence['animejs'])))
    verified = MethodAnimationRenderer(**settings, engine_admission_file=engine_file,
        authoring_library_admission_file=library_file).capabilities()
    if (verified['allowed_engines'] != ['html-svg', 'canvas', 'three']
            or verified.get('drawing_libraries') != {'ink-landscape': ink_landscape_library.descriptor()}
            or verified.get('authoring_libraries') != authoring):
        raise RuntimeError('Admission verification incomplete')
    summary = dict(status='verified', image=image, render_root=str(root), engine_admission_file=str(engine_file),
        authoring_library_admission_file=str(library_file), evidence=evidence, capabilities=verified)
    _write(output / 'completed.json', canonical_bytes(summary))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Pinned renderer image with :latest@sha256: digest')
    parser.add_argument('--assets-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='New directory for the verified release')
    parser.add_argument('--render-root', type=Path, help='Optional candidate ledger root for the three operations')
    parser.add_argument('--execute', action='store_true', help='Run isolated renders and write admission files')
    print(json.dumps(admit(**vars(parser.parse_args())), sort_keys=True))


if __name__ == '__main__':
    main()
