"""Same locked module for the author sandbox and the production inventory."""
import hashlib
from copy import deepcopy

import pytest

from agent_service import film_preview_renderer as renderer
from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_film_module_mixed_contract as contract
from test_film_preview import event, session, write
from test_film_preview_renderer import chromium
from test_mixed_rendering_contracts import module_document


ASSET = 'assets/art/series/actor/character.mjs'


def identity(context, source, *, required=True):
    context['assets'][ASSET] = hashlib.sha256(source.encode()).hexdigest()
    context['constraints']['online_characters'] = dict(sources={ASSET: source}, required=required)


def test_task_binds_code_path_hashes_and_character_engine():
    doc = module_document('canvas')
    core = {name: doc[name] for name in contract.CORE_FIELDS}
    identity(core, 'export const a = 1')
    checked = contract.validate_core_task(core)
    assert digest(checked) == digest(core)
    checked['constraints']['online_characters']['sources'][ASSET] += ';'
    with pytest.raises(ServiceError, match='character_changed'):
        contract.validate_core_task(checked)
    core['constraints']['online_characters']['sources']['assets/other.mjs'] = 'not admitted'
    with pytest.raises(ServiceError, match='character_invalid'):
        contract.validate_core_task(core)
    doc = module_document('html-svg')
    core = {name: doc[name] for name in contract.CORE_FIELDS}
    identity(core, 'valid')
    with pytest.raises(ServiceError, match='character_invalid'):
        contract.validate_core_task(core)


def test_required_character_cannot_be_deferred_or_faked_by_author(session, tmp_path, monkeypatch):
    _, preview, draft = session
    identity(preview.context, 'test code')
    assert preview.request(write(tmp_path, draft))['error'] == 'preview_invalid_draft'
    draft['module']['assets'] = [ASSET]
    monkeypatch.setattr(preview, '_render', lambda _: dict(error='preview_asset_unavailable'))
    assert preview.request(write(tmp_path, draft))['error'] == 'preview_renderer_unavailable'
    with pytest.raises(ServiceError, match='draft_unseen'):
        preview.verify_final()
    other = 'assets/movie-frame.png'
    preview.context['assets'][other] = 'b'*64
    draft['module']['assets'].append(other)
    assert preview.request(write(tmp_path, draft))['error'] == 'preview_renderer_unavailable'
    with pytest.raises(ServiceError, match='draft_unseen'):
        preview.verify_final()


def test_optional_assets_do_not_require_drawing_for_unrelated_shot(session, tmp_path):
    _, preview, draft = session
    identity(preview.context, 'test code', required=False)
    request = write(tmp_path, draft)
    preview.observe(event(request, preview.request(request)))
    preview.verify_final()


def test_real_canvas_actor_requires_observed_draw_in_final_draft(chromium, session, tmp_path, monkeypatch):
    from video_workbench.character_rig import compile_module, example_design
    _, preview, draft = session
    source = compile_module(example_design())
    identity(preview.context, source)
    module = draft['module']
    module['assets'] = [ASSET]
    module['files'][module['entry']] = """
        import {drawCharacter} from '/project/ASSET';
        let ctx;
        export function mount(root){
          const c = document.createElement('canvas'); c.width = 1280; c.height = 720;
          root.appendChild(c); ctx = c.getContext('2d');
        }
        export function renderAt(f) {
          ctx.clearRect(0,0,1280,720);
          if (f.local_frame === 12) drawCharacter(ctx,{x:640,y:680,scale:4,action:'press',progress:1});
        }
        export function dispose(){}
    """.replace('ASSET', ASSET)
    monkeypatch.setattr(preview, '_render', renderer.render)
    req = write(tmp_path, draft)
    response = preview.request(req)
    assert 'images' in response, response
    forged = event(req, response)
    forged['result']['details']['character_draws'] = {ASSET: [2]}
    preview.observe(forged)
    with pytest.raises(ServiceError, match='character_not_drawn'):
        preview.verify_final()
    req = dict(write(tmp_path, draft), frames=[11, 12])
    response = preview.request(req)
    assert len(set(response['images'])) == 2
    with pytest.raises(ServiceError, match='character_not_drawn'):
        preview.verify_final()
    preview.observe(event(req, response))
    assert preview.character_draws[req['output_sha256']] == {ASSET: {12}}
    preview.verify_final()
    changed = deepcopy(draft)
    changed['module']['files'][module['entry']] += '\n'
    req2 = write(tmp_path, changed)
    preview.observe(event(req2, preview.request(req2)))
    with pytest.raises(ServiceError, match='character_not_drawn'):
        preview.verify_final()
    write(tmp_path, draft)
    preview.verify_final()


def test_reach_feedback_blocks_only_the_observed_draft(chromium, session, tmp_path, monkeypatch):
    from video_workbench.character_rig import compile_module, example_design
    _, preview, draft = session
    identity(preview.context, compile_module(example_design()))
    monkeypatch.setattr(preview, '_render', renderer.render)
    module = draft['module']
    module['assets'] = [ASSET]
    module['files'][module['entry']] = """
        import {drawCharacter} from '/project/ASSET';
        let ctx;
        export function mount(root) {
          const c = document.createElement('canvas'); c.width=1280; c.height=720;
          root.appendChild(c); ctx=c.getContext('2d');
        }
        export function renderAt(f) {
          const x = f.local_frame===4 ? 1100 : 760;
          drawCharacter(ctx,{x:640,y:620,scale:3,hands:[null,[x,400]],
            contact:f.local_frame===6,prop:[770,400]});
        }
        export function dispose() {}
    """.replace('ASSET', ASSET)
    request = write(tmp_path, draft)
    clean = dict(request, frames=[2])
    preview.observe(event(clean, preview.request(clean)))
    preview.verify_final()
    failed = dict(request, frames=[2,4,5,6])
    assert preview.request(failed) == {'error': 'preview_hand_target_miss_adjust_pose_frames_4_6'}
    assert preview.remaining == 2 and not preview.pending
    preview.observe(event(clean, preview.request(clean)))
    with pytest.raises(ServiceError, match='film_preview_hand_target_miss'):
        preview.verify_final()
    module['files'][module['entry']] = module['files'][module['entry']].replace('1100', '730').replace('770', '760')
    repaired = dict(write(tmp_path, draft), frames=failed['frames'])
    preview.observe(event(repaired, preview.request(repaired)))
    preview.verify_final()


def test_older_locked_character_with_only_a_draw_counter(chromium, session, tmp_path, monkeypatch):
    _, preview, draft = session
    identity(preview.context, """
        let count=0;
        export function characterDrawCount() { return count; }
        export function drawCharacter(ctx) { ctx.fillRect(1,1,25,25); count++; }
    """)
    module = draft['module']
    module['assets'] = [ASSET]
    module['files'][module['entry']] = """
        import {drawCharacter} from '/project/ASSET';
        let ctx;
        export function mount(root) {
          const c = document.createElement('canvas'); root.appendChild(c); ctx=c.getContext('2d');
        }
        export function renderAt() { drawCharacter(ctx); }
        export function dispose() {}
    """.replace('ASSET', ASSET)
    monkeypatch.setattr(preview, '_render', renderer.render)
    request = write(tmp_path, draft)
    preview.observe(event(request, preview.request(request)))
    preview.verify_final()


@pytest.mark.parametrize('missed', [[], [True], [9], [2,2], [4,2], ['4']])
def test_reach_feedback_accepts_only_requested_frames(session, tmp_path, monkeypatch, missed):
    _, preview, draft = session
    identity(preview.context, 'test code')
    draft['module']['assets'] = [ASSET]
    render = preview._render
    monkeypatch.setattr(preview, '_render', lambda data: dict(render(data), character_reach_errors=missed))
    assert preview.request(write(tmp_path, draft)) == {'error': 'preview_renderer_unavailable'}
    assert not preview.pending and not preview.unreachable_drafts
