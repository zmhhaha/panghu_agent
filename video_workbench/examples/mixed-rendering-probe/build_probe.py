"""Compile bounded synthetic composition fixtures; no author, job or video creation."""
from copy import deepcopy
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from agent_service.contracts import canonical_bytes, digest
from video_workbench.hyperframes_film_browser import HOST_NAMES, compile_film_browser_bundle
from video_workbench.hyperframes_film_project import (
    FILM_CLOCK_SCHEMA, LIFECYCLE, MODULE_SCHEMA, BOUNDARY_SCHEMA, compile_film_project, module_identity)


def build_probe_bundle(runtime, *, variant='complete'):
    if variant not in {'complete', 'no-texture', 'no-svg', 'no-geometry', 'owner-overlay'}:
        raise ValueError('Unknown technical variant')
    here = Path(__file__).resolve().parent
    rows = [dict(scene_id='mixed-' + str(i), title=engine, narration='',
        visual_intent='Technical pixel and lifecycle check only', audio_version_id=None,
        audio_sha256=None, audio_seconds=0, start_seconds=i, end_seconds=i+1,
        leading_silence_seconds=0, trailing_silence_seconds=1, clock_source='silent')
        for i, engine in enumerate(('canvas', 'three', 'html-svg'))]
    film = dict(schema=FILM_CLOCK_SCHEMA, project_id='mixed-composition-technical-probe',
        joint_plan_version_id='technical-probe-1', content_binding_sha256='a'*64,
        title='Mixed composition technical fixture', script='', style='', scenes=rows,
        understanding_goal='Pixels, native contexts, stable seek and cleanup; no artistic acceptance.', total_seconds=3)
    checksum = digest(film)
    renderer = ROOT / 'video_workbench/motion_renderer'
    assets = {'assets/' + name: (renderer / 'vendor' / name).read_bytes()
        for name in ('three.module.min.js', 'three.LICENSE.txt')}
    assets['assets/film_composition.mjs'] = (renderer / 'film_composition.mjs').read_bytes()
    modules = []
    for i, (engine, filename) in enumerate(zip(('canvas', 'three', 'html-svg', 'html-svg', 'html-svg'),
            ('canvas.mjs', 'three.mjs', 'svg.mjs', 'transition.mjs', 'transition.mjs'))):
        namespace = 'mixed_' + str(i)
        entry = f'modules/{namespace}/entry.mjs'
        source = (here / filename).read_text(encoding='utf-8').replace('__VARIANT__', variant)
        used = ['assets/film_composition.mjs'] if i < 3 else []
        if engine == 'three':
            used += ['assets/three.module.min.js', 'assets/three.LICENSE.txt']
        modules.append(dict(schema=MODULE_SCHEMA, module_id=namespace, namespace=namespace,
            role='scene' if i < 3 else 'transition', scene_id=rows[i]['scene_id'] if i < 3 else None,
            film_sha256=checksum, engine=engine, entry=entry, files={entry:source},
            files_sha256={entry:hashlib.sha256(source.encode()).hexdigest()},
            lifecycle=deepcopy(LIFECYCLE), assets=used,
            states=dict(entry={'subject':{'x':0}}, exit={'subject':{'x':0}})))
    boundaries = [dict(schema=BOUNDARY_SCHEMA, from_scene_id=rows[i]['scene_id'],
        to_scene_id=rows[i+1]['scene_id'], from_module_sha256=module_identity(modules[i]),
        to_module_sha256=module_identity(modules[i+1]), at_frame=(i+1)*24,
        objects=[dict(object_id='subject', outgoing_state_sha256=digest({'x':0}),
            incoming_state_sha256=digest({'x':0}), mode='retain')],
        transition=dict(module_id=modules[i+3]['module_id'], module_sha256=module_identity(modules[i+3]),
            start_frame=(i+1)*24-2, end_frame=(i+1)*24+2)) for i in range(2)]
    project = compile_film_project(film=film, film_sha256=checksum, modules=modules,
        recordings=[], boundaries=boundaries, assets=assets, runtime_fingerprint=runtime)
    bundle = compile_film_browser_bundle(project,
        expected_project_manifest_sha256=hashlib.sha256(project['manifest.json']).hexdigest(),
        width=640, height=360, host_files={name:(renderer/name).read_bytes() for name in HOST_NAMES},
        capture_mode='streaming-png-v2')
    return bundle, hashlib.sha256(bundle['browser-manifest.json']).hexdigest()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-json', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--variant', default='complete')
    args = parser.parse_args()
    value = json.loads(args.runtime_json.read_text(encoding='utf-8'))
    runtime = value.get('runtime_fingerprint', value.get('runtime', value))
    files, checksum = build_probe_bundle(runtime, variant=args.variant)
    args.output.mkdir(parents=True, exist_ok=False)
    for name, raw in files.items():
        target = args.output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    print(json.dumps(dict(bundle_root=str(args.output), bundle_sha256=checksum,
        scope='technical_fixture_not_user_film_or_artistic_acceptance', variant=args.variant)))
