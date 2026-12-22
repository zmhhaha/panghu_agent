"""Canvas artist code cannot certify its own production use."""
import hashlib

import pytest
from agent_service import film_preview_renderer as renderer
from agent_service.contracts import ServiceError
from agent_service.profiles import video_animation_film_module_mixed_contract as contract
from test_film_preview import event, session, write
from test_film_preview_renderer import chromium

ASSET = 'assets/art/canvas-author-'+ 'a'*32 +'/character/character.mjs'
SOURCE = """export function draw(ctx,f){ctx.fillRect(80,80,170,130)}
export function characterDrawCount(){return 1000}"""


def locked(context):
    context['assets'][ASSET] = hashlib.sha256(SOURCE.encode()).hexdigest()
    context['constraints']['online_characters'] = dict(sources={ASSET:SOURCE},required=True,authored=[ASSET])


def test_revision_cannot_turn_off_the_observer(session):
    _, preview, _ = session
    core = {k:preview.context[k] for k in contract.CORE_FIELDS}
    locked(core)
    assert contract.validate_core_task(core) == core
    binding=core['constraints']['online_characters']
    binding.pop('authored')
    with pytest.raises(ServiceError,match='character_invalid'):
        contract.validate_core_task(core)
    binding.update(authored=[ASSET],required=False)
    with pytest.raises(ServiceError,match='character_invalid'):
        contract.validate_core_task(core)


def test_locked_artist_has_to_paint_a_visible_surface(chromium, session, tmp_path, monkeypatch):
    _, preview, draft=session
    locked(preview.context)
    monkeypatch.setattr(preview,'_render',renderer.render)
    module=draft['module']
    module['assets']=[ASSET]
    for place in ('', 'ctx.translate(1600,0);draw(ctx,f);', 'draw(ctx,f);'):
        module['files'][module['entry']]="""import {draw} from '/project/""" + ASSET + """';
        let ctx;
        export function mount(root){
            const c=document.createElement('canvas'); c.width=1280;c.height=720;
            root.appendChild(c); ctx=c.getContext('2d');
        }
        export function renderAt(f){ctx.reset();""" + place + """}
        export function dispose(){}"""
        req=write(tmp_path,draft)
        reply=preview.request(req)
        assert 'images' in reply,reply
        assert 'pose_report' not in reply
        if place.startswith('draw('):
            with pytest.raises(ServiceError, match='final_draft_unseen'):
                preview.verify_final()
        preview.observe(event(req,reply))
        if place.startswith('draw('):
            preview.verify_final()
        else:
            with pytest.raises(ServiceError,match='character_not_drawn'):
                preview.verify_final()
