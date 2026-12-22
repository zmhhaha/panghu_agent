"""Pose observations bind complete Chromium scans to the submitted draft."""
import hashlib
import base64
from io import BytesIO
import json
from pathlib import Path
import tarfile
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_service import film_preview_renderer as renderer
from agent_service.contracts import ServiceError
from agent_service.film_pose import POSE_ASSET, validate_pose_report
from test_canvas_actor_lock import ASSET, SOURCE as CHARACTER_SOURCE, locked
from test_film_preview import event, session, write
from test_film_preview_renderer import chromium, scene
from test_model_proxy import execution
from test_character_delivery import send

ROOT = Path(__file__).resolve().parents[2]


SOURCE = """
import {draw} from '/project/ASSET';
import {createCharacter} from '/project/assets/film_pose.mjs';
const actor=createCharacter({id:'actor',limbs:{arm:{lengths:[80,80],anchor:[0,0],joint:[0,2.8]}}});
let ctx;
export function mount(root){const c=document.createElement('canvas');c.width=1280;c.height=720;root.appendChild(c);ctx=c.getContext('2d')}
export function renderAt(f){
  ctx.clearRect(0,0,1280,720);
  draw(ctx,f);
  const phase=f.local_frame===0?'attach':f.local_frame===23?'release':'hold';
  const p=actor.solve('arm',{root:[100,100],contact:{id:'book',point:f.local_frame===11?[999,100]:[180,100],phase}});
  const line=(c,s)=>{c.beginPath();c.moveTo(...s.a);c.lineTo(...s.b);c.lineWidth=s.radius*2;c.stroke()};
  const hand=(c,s)=>{c.beginPath();c.arc(...s.point,s.radius,0,Math.PI*2);c.fill()};
  actor.draw(p,{upper:line,lower:line,end:hand},ctx);
}
export function dispose(){}
""".replace('ASSET', ASSET)


def test_real_chromium_scans_unsampled_frames_rechecks_revision_and_binds_receipt(chromium, session, tmp_path, monkeypatch):
    actor, preview, draft = session
    locked(preview.context)
    preview.context['assets'][POSE_ASSET] = hashlib.sha256(renderer.LIBRARIES[POSE_ASSET].read_bytes()).hexdigest()
    module = draft['module']
    module['assets'] = [ASSET, POSE_ASSET]
    module['files'][module['entry']] = SOURCE
    scans = []

    def render(payload, **kwargs):
        import json
        scans.append(json.loads(payload)['pose_scan'])
        return renderer.render(payload)

    monkeypatch.setattr(preview, '_render', render)
    bad = write(tmp_path, draft)
    bad['frames'] = [0, 2, 23]
    failed = preview.request(bad)
    assert 'contact_unreachable_' in failed['error'] and failed['error'].endswith('_frame_11'), failed
    assert scans == [True]
    assert preview.request(dict(bad, frames=[1, 3])) == failed
    assert scans == [True]
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        preview.verify_final()

    module['files'][module['entry']] = SOURCE.replace('f.local_frame===11?[999,100]:[180,100]', '[180,100]')
    good = write(tmp_path, draft)
    good['frames'] = [0, 2, 23]
    reply = preview.request(good)
    assert reply['pose_report']['frames'] == 24 and not reply['pose_report']['errors'], reply
    assert scans == [True, True]
    preview.observe(event(good, reply))
    preview.verify_final()
    receipt = preview.character_receipt['pose_report']
    assert receipt['output_sha256'] == good['output_sha256']
    assert receipt['asset_sha256'] == preview.context['assets'][POSE_ASSET]
    assert (receipt['fps'], receipt['start_frame'], receipt['end_frame']) == (24, 0, 24)
    validate_pose_report(receipt, 24, bound=True)
    again = dict(good, frames=[1, 3])
    assert 'images' in preview.request(again)
    assert scans == [True, True, False]


@pytest.mark.parametrize('change', ['frames', 'error', 'fps', 'start', 'digest', 'extra'])
def test_report_validator_rejects_incomplete_or_forged_binding(change):
    report = dict(frames=24, errors=[], risks=[], events=[], schema='video.film-pose-report.v1',
                  output_sha256='a'*64, module_sha256='b'*64, asset_sha256='c'*64,
                  fps=24, start_frame=48, end_frame=72)
    if change == 'frames': report['frames'] = 23
    if change == 'error': report['errors'] = [dict(frame=24, code='missing')]
    if change == 'fps': report['fps'] = True
    if change == 'start': report['start_frame'] = 47
    if change == 'digest': report['asset_sha256'] = 'A'*64
    if change == 'extra': report['pixels'] = []
    with pytest.raises(ValueError): validate_pose_report(report, 24, bound=True)


def test_real_build_contexts_contain_the_same_pose_sources(tmp_path):
    from agent_service import build_image as agent_build
    from video_workbench import build_image as workbench_build

    paths = {}
    for target in ('pi', 'control'):
        paths[target] = tmp_path / (target + '.tar')
        agent_build.context_archive(ROOT / 'agent_service', target, paths[target])
    paths['workbench'] = tmp_path / 'workbench.tar'
    workbench_build.context_archive(ROOT, paths['workbench'])
    with tarfile.open(paths['pi']) as pi, tarfile.open(paths['control']) as control, tarfile.open(paths['workbench']) as wb:
        expected_js = (ROOT / 'video_workbench/motion_renderer/film_pose.mjs').read_bytes()
        expected_py = (ROOT / 'agent_service/film_pose.py').read_bytes()
        assert pi.extractfile('agent_service/film_preview_assets/film_pose.mjs').read() == expected_js
        assert wb.extractfile('video_workbench/motion_renderer/film_pose.mjs').read() == expected_js
        for archive in (pi, control, wb):
            assert archive.extractfile('agent_service/film_pose.py').read() == expected_py


def test_monitor_and_offline_render_same_pixels_and_hand_follows_target(chromium):
    image = pytest.importorskip('PIL.Image')
    source = """
      import {createCharacter} from '/project/assets/film_pose.mjs';
      import {draw} from '/project/ASSET';
      const a=createCharacter({id:'a',limbs:{arm:{lengths:[100,100],anchor:[0,0],joint:[0,2.8]}}});
      let ctx;
      export function mount(root){const c=document.createElement('canvas');c.width=1280;c.height=720;root.appendChild(c);ctx=c.getContext('2d')}
      export function renderAt(f){ctx.clearRect(0,0,1280,720);draw(ctx,f);ctx.fillStyle='red';ctx.strokeStyle='red';
        const p=a.solve('arm',{frame:f.local_frame,root:[200,200],target:[300+f.local_frame*5,200]});
        const line=(c,s)=>{c.beginPath();c.moveTo(...s.a);c.lineTo(...s.b);c.lineWidth=4;c.stroke()};
        const hand=(c,s)=>{c.beginPath();c.arc(...s.point,12,0,Math.PI*2);c.fill()};
        a.draw(p,{upper:line,lower:line,end:hand},ctx)}
      export function dispose(){}
    """.replace('ASSET', ASSET)
    req = scene(source, engine='canvas', assets=('film_pose.mjs',))
    req['assets'][ASSET] = hashlib.sha256(CHARACTER_SOURCE.encode()).hexdigest()
    req['module']['assets'].append(ASSET)
    req['online_characters'] = dict(required=True, sources={ASSET: CHARACTER_SOURCE}, authored=[ASSET])
    req['frames'] = [0, 10]
    monitored = renderer.render(json.dumps(req).encode())
    req['pose_scan'] = False
    offline = renderer.render(json.dumps(req).encode())
    assert 'pose_report' in monitored, monitored
    assert not monitored['pose_report']['errors'], monitored
    assert monitored['images'] == offline['images']
    pictures = [image.open(BytesIO(base64.b64decode(data))).convert('RGB') for data in monitored['images']]
    # The renderer halves the scene: the hand moves from x=150 to x=175.
    for picture, point in zip(pictures, [(150, 100), (175, 100)]):
        red, green, blue = picture.getpixel(point)
        assert red > 200 and green < 100 and blue < 100
    assert pictures[0].tobytes() != pictures[1].tobytes()


def test_dispatcher_rejects_changed_pose_receipt(execution, session, tmp_path, monkeypatch):
    from agent_service.character_delivery import KEY, host_usage, verify_delivery
    from agent_service.contracts import canonical_bytes
    from agent_service.profiles.video_animation_film_module_mixed import RESULT_NAME
    from agent_service.profiles.video_animation_film_module_mixed_contract import scene_draft

    profile, preview, draft = session
    locked(preview.context)
    preview.context['assets'][POSE_ASSET] = hashlib.sha256(renderer.LIBRARIES[POSE_ASSET].read_bytes()).hexdigest()
    draft['module']['assets'] = [ASSET, POSE_ASSET]
    original = preview._render

    def fake(payload, **kwargs):
        req = json.loads(payload)
        return dict(original(payload), character_draws={ASSET: req['frames']},
                    pose_report=dict(frames=24, errors=[], risks=[], events=[]))

    monkeypatch.setattr(preview, '_render', fake)
    request = write(tmp_path, draft)
    response = preview.request(request)
    preview.observe(event(request, response))
    preview.verify_final()
    raw = canonical_bytes(preview.context)
    task = dict(input_sha256=hashlib.sha256(raw).hexdigest())
    run = execution(task_document=task)
    job = run.store.get_job('tenant', 'business', run.envelope.job_id)
    job['request']['inputs'] = [run.store.put_input('tenant', 'business', 'formal.json', raw)]
    envelope = SimpleNamespace(profile_revision='2', job_id=run.envelope.job_id,
        attempt_id=run.envelope.attempt_id, fence=run.envelope.fence,
        request_sha256=run.envelope.request_sha256, task=task)
    usage = host_usage(SimpleNamespace(runtime=SimpleNamespace(profile=profile)), envelope, {})
    final = scene_draft(draft['module'], preview.context)
    files = [dict(name=RESULT_NAME, content=canonical_bytes(dict(module=final, **task)))]
    send(run, [response['images']])
    assert verify_delivery(run.store, job, envelope, usage, files)['pose_report']['frames'] == 24
    for field, value in [('asset_sha256', 'f'*64), ('module_sha256', 'f'*64),
                         ('output_sha256', 'f'*64), ('start_frame', 1),
                         ('errors', [dict(frame=11, code='contact_unreachable')])]:
        altered = deepcopy(usage)
        altered[KEY]['pose_report'][field] = value
        with pytest.raises(ServiceError, match='delivery_unverified'):
            verify_delivery(run.store, job, envelope, altered, files)


@pytest.mark.parametrize('surface', ['mounted', 'offscreen', 'uncomposited', 'fake'])
def test_real_canvas_and_offscreen_composite_are_distinct_from_fake_context(chromium, surface):
    source = """
      import {createCharacter} from '/project/assets/film_pose.mjs';
      import {draw} from '/project/ASSET';
      const a=createCharacter({id:'a',limbs:{arm:{lengths:[80,80],anchor:[0,0],joint:[0,2.8]}}});
      let screen, buffer, drawContext;
      export function mount(root){
        const c=document.createElement('canvas');c.width=1280;c.height=720;root.appendChild(c);
        screen=c.getContext('2d');buffer=document.createElement('canvas');buffer.width=1280;buffer.height=720;
        drawContext=SURFACE==='mounted'?screen:SURFACE==='fake'?{fillRect(){}}:buffer.getContext('2d');
      }
      export function renderAt(f){
        screen.clearRect(0,0,1280,720);
        draw(screen,f);
        const p=a.solve('arm',{frame:f.local_frame,root:[100,100],target:[180,100]});
        const paint=(c,s)=>c.fillRect(20,20,10,10);
        a.draw(p,{upper:paint,lower:paint,end:paint},drawContext);
        if(SURFACE==='offscreen')screen.drawImage(buffer,0,0);
      }
      export function dispose(){}
    """.replace('SURFACE', json.dumps(surface)).replace('ASSET', ASSET)
    req = scene(source, engine='canvas', assets=('film_pose.mjs',))
    req['assets'][ASSET] = hashlib.sha256(CHARACTER_SOURCE.encode()).hexdigest()
    req['module']['assets'].append(ASSET)
    req['online_characters'] = dict(required=True, sources={ASSET: CHARACTER_SOURCE}, authored=[ASSET])
    result = renderer.render(json.dumps(req).encode())
    assert 'pose_report' in result, result
    errors = result['pose_report']['errors']
    if surface in ('fake', 'uncomposited'):
        code = 'draw_context_not_native' if surface == 'fake' else 'pose_canvas_unmounted'
        assert any(row['code'].startswith(code) for row in errors), result
    else:
        assert not errors, result
