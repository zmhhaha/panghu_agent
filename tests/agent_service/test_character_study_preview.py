"""Exercise the workbench/preview boundary with synthetic visuals, never project assets."""
from copy import deepcopy
from hashlib import sha256

import pytest

from agent_service import film_preview_renderer as renderer
from agent_service.contracts import ServiceError
from agent_service.profiles import video_animation_film_module_mixed_contract as contract
from test_film_preview import session, write
from test_film_art_direction import render
from test_film_preview_renderer import chromium
from video_workbench.character_drawing import study_direction


ACTOR = 'modules/s1/art/character.mjs'
BRUSH = """export function draw(ctx,f,opt={}) {
  ctx.fillStyle = opt.view==='face' ? 'green' : 'blue';
  ctx.fillRect(100 + f.local_frame,100,270,350);
}"""
SCENE = """import {draw} from './art/character.mjs';
let ctx;
export function mount(root) {
  const c=document.createElement('canvas');c.width=1280;c.height=720;
  root.appendChild(c);ctx=c.getContext('2d');
}
export function renderAt(frame) {ctx.reset();draw(ctx,frame);}
export function dispose() {}
"""


def commission(preview, draft):
    context = preview.context
    context['art_direction'] = study_direction()
    core = {k: context[k] for k in contract.CORE_FIELDS | {'art_direction'}}
    contract.validate_core_task(core)
    module = draft['module']
    module['files'] = {module['entry']: SCENE, ACTOR: BRUSH}
    return core


def test_original_requires_both_views_and_current_source(chromium, session, tmp_path, monkeypatch):
    profile, preview, value = session
    commission(preview, value)
    monkeypatch.setattr(preview, '_render', renderer.render)
    first = dict(module=dict(files={ACTOR: BRUSH}))
    grid = render(preview, tmp_path, first, components=['character'])
    assert grid['painted'] == ['character']
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        preview.verify_final()
    scene = render(preview, tmp_path, value)
    assert grid['images'] != scene['images'] and not scene['needs_study']
    preview.verify_final()
    value['module']['files'][ACTOR] = BRUSH.replace('blue', 'red')
    assert render(preview, tmp_path, value)['needs_study'] == ['character']
    with pytest.raises(ServiceError, match='film_preview_art_unseen'):
        preview.verify_final()
    render(preview, tmp_path, value, components=['character'])
    preview.verify_final()
    assert preview.remaining == 0 and len(profile.film_preview_receipts) == 4
    assert preview.request(write(tmp_path, value)) == dict(error='preview_budget_exhausted')
    assert all('study.mjs' not in p for p in contract.scene_draft(
        value['module'], preview.context)['files'])


def test_original_cannot_take_pinned_input_or_ship_the_host_entry(session, tmp_path):
    _, preview, value = session
    core = commission(preview, value)
    direction = core['art_direction']
    for bad in [dict(components={'character': dict(source=BRUSH, sha256=sha256(BRUSH.encode()).hexdigest())}),
                dict(assets=[dict(direction['assets'][0], id='copy')]),
                dict(assets=direction['assets']+[dict(id='room', kind='scene', brief='x')])]:
        with pytest.raises(ServiceError, match='film_module_character_study_invalid'):
            contract.validate_core_task(dict(core, art_direction={**direction, **bad}))
    module = deepcopy(value['module'])
    module['files']['modules/s1/study.mjs'] = SCENE
    with pytest.raises(ServiceError, match='film_module_character_study_entry'):
        contract.scene_draft(module, preview.context)
    request = write(tmp_path, value)
    assert preview.request(dict(request, character_study=True))['error'] == 'preview_invalid_request'
    assert preview.remaining == 4


def test_ordinary_prop_may_still_be_named_character(session, tmp_path, monkeypatch):
    _, preview, value = session
    commission(preview, value)
    preview.context['art_direction']['assets'][0]['kind'] = 'prop'
    assert not contract.character_study(preview.context)
    def check(payload):
        assert b'character_study' not in payload
        return dict(error='preview_render_failed')
    monkeypatch.setattr(preview, '_render', check)
    assert preview.request(dict(write(tmp_path, value), components=['character'])) == dict(
        error='preview_render_failed')
