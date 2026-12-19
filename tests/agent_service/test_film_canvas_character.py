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
