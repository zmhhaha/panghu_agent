"""Offline director context, matching component studies and real browser scene draws."""
from copy import deepcopy
from hashlib import sha256

import pytest

from agent_service import film_preview_renderer as renderer, skill_tools
from agent_service.animation_skills_contract import freeze_skill_catalog
from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_film_module_mixed_contract as contract
from agent_service.registry import ToolEnvironment
from test_film_preview import event, session, write
from test_film_preview_renderer import chromium
from test_mixed_rendering_contracts import module_document, raw_result


ROOM = 'modules/s1/art/room.mjs'
PEN = 'modules/s1/art/pen.mjs'
SCENE = """
    import {draw as room} from './art/room.mjs';
    import {draw as pen} from './art/pen.mjs';
    let ctx;
    export function mount(root){
      const c = document.createElement('canvas'); c.width=1280; c.height=720;
      root.appendChild(c); ctx=c.getContext('2d');
    }
    export function renderAt(f){
      room(ctx,f);
      if(f.local_frame>=12) {ctx.save();ctx.scale(2,2);pen(ctx,f);ctx.restore();}
    }
    export function dispose(){}
"""
BACKGROUND = "export function draw(c){c.fillStyle='skyblue';c.fillRect(0,0,1280,720)}"
PROP = "export function draw(c,f){c.fillStyle='tomato';c.fillRect(90+f.local_frame,30,20,290)}"


def direction():
    return dict(style='hand drawn', continuity='preserve lighting and scale',
        scene_plan=dict(action='reach for the pen', blocking='stage the hands in front of the desk',
            shots=[dict(at=0, camera='wide'), dict(at=.5, camera='insert')]),
        assets=[dict(id='room', kind='scene', brief='window'), dict(id='pen', kind='prop', brief='pen')],
        components={})


def document(*, inherited=False):
    value = module_document('canvas')
    core = {k: value[k] for k in contract.CORE_FIELDS}
    core['art_direction'] = direction()
    if inherited:
        core['art_direction']['components']['room'] = dict(
            source=BACKGROUND, sha256=sha256(BACKGROUND.encode()).hexdigest())
    catalog = freeze_skill_catalog([], recipient_owner='author', consumer_id='module',
            task_sha256=digest(core), allowed_engines=['canvas'])
    return dict(schema=contract.INPUT_SCHEMA, **core, skill_catalog=catalog)


def draft(context):
    result = raw_result(context, 'canvas', ['canvas'])
    module = result['module']
    module['files'].update({module['entry']: SCENE, PEN: PROP})
    if not context['art_direction']['components']:
        module['files'][ROOM] = BACKGROUND
    return result


def test_inheritance_materializes_exact_source_and_direction_is_signed():
    context = document(inherited=True)
    raw = draft(context)
    result = contract.normalize_agent_result(raw, context, tool_evidence_sha256='a'*64)
    assert ROOM not in raw['module']['files']
    assert result['module']['files'][ROOM] == BACKGROUND
    assert contract.validate_result(result, digest(context), context,
        read_package_sha256s=set(), tool_evidence_sha256='a'*64) == result
    raw['module']['files'][ROOM] = 'export function draw(){}'
    with pytest.raises(ServiceError, match='art_changed'):
        contract.normalize_agent_result(raw, context, tool_evidence_sha256='a'*64)
    del result['module']['files'][PEN], result['module']['files_sha256'][PEN]
    with pytest.raises(ServiceError, match='art_missing'):
        contract.validate_module(result['module'], context=context)
    context['art_direction']['scene_plan']['shots'][1]['camera'] = 'side'
    with pytest.raises(ServiceError, match='catalog_binding_mismatch'):
        contract.validate_input(context)


@pytest.mark.parametrize('change', [
    lambda d: d['scene_plan']['shots'][0].update(at=.1),
    lambda d: d['scene_plan']['shots'][1].update(at=0),
    lambda d: d['scene_plan']['shots'][1].update(at=1),
    lambda d: d['scene_plan']['shots'][1].update(at=True),
    lambda d: d['scene_plan'].update(duration=1.5),
    lambda d: d['assets'][1].update(id='room'),
    lambda d: d['assets'][1].update(id='../test'),
    lambda d: d['components']['room'].update(source='changed'),
    lambda d: d['components'].update(other=d['components']['room']),
])
def test_reject_clock_or_identifier_or_source_drift(change):
    context = document(inherited=True)
    change(context['art_direction'])
    with pytest.raises(ServiceError, match='film_module_art_'):
        contract.validate_input(context)


def render(preview, path, value, **kwargs):
    request = dict(write(path, value), frames=[4, 12], **kwargs)
    result = preview.request(request)
    assert 'images' in result, result
    preview.observe(event(request, result))
    return result


def test_real_study_isolated_from_episode_and_matched_to_exact_source(chromium, session, tmp_path, monkeypatch):
    _, preview, _ = session
    preview.context = document()
    monkeypatch.setattr(preview, '_render', renderer.render)
    value = draft(preview.context)
    # No scene entry is needed for early source sketches.
    study = dict(module=dict(files={ROOM: BACKGROUND, PEN: PROP}))
    assert render(preview, tmp_path, study, components=['room','pen'])['painted'] == ['room','pen']
    scene = render(preview, tmp_path, value)
    assert scene['painted'] == ['room','pen'] and scene['needs_study'] == []
    preview.verify_final()
    changed = deepcopy(value)
    changed['module']['files'][PEN] = PROP.replace('tomato', 'purple')
    assert render(preview, tmp_path, changed)['needs_study'] == ['pen']
    with pytest.raises(ServiceError, match='art_unseen'):
        preview.verify_final()
    render(preview, tmp_path, changed, components=['pen'])
    preview.verify_final()
    write(tmp_path, value)
    preview.verify_final()


def test_real_study_never_substitutes_scene_and_import_or_blank_draw_is_insufficient(
        chromium, session, tmp_path, monkeypatch):
    _, preview, _ = session
    preview.context = document(inherited=True)
    monkeypatch.setattr(preview, '_render', renderer.render)
    value = draft(preview.context)
    assert render(preview, tmp_path, value, components=['pen'])['painted'] == ['pen']
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        preview.verify_final()
    for inactive in (True, False):
        failed = deepcopy(value)
        if inactive:
            entry = failed['module']['entry']
            failed['module']['files'][entry] = SCENE.replace('pen(ctx,f);', '')
        else:
            failed['module']['files'][PEN] = 'export function draw(ctx){ctx.fillRect(1500,0,10,10)}'
        assert render(preview, tmp_path, failed)['painted'] == ['room']
        with pytest.raises(ServiceError, match='art_not_drawn'):
            preview.verify_final()
    render(preview, tmp_path, value)
    preview.verify_final()


def test_studies_cannot_use_unassigned_paths_or_forge_receipts(session, tmp_path, monkeypatch):
    _, preview, _ = session
    preview.context = document()
    request = write(tmp_path, draft(preview.context))
    for components in ([], ['pen','pen'], ['../room'], ['x'], [True], None, 'pen'):
        assert preview.request(dict(request, components=components))['error'] == 'preview_invalid_request'
    assert preview.remaining == 4
    reply = preview.request(dict(request, components=['room']))
    with pytest.raises(ServiceError, match='receipt_mismatch'):
        preview.observe(event(request, reply))
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        preview.verify_final()


@pytest.mark.parametrize('historical', ['original_preview', 'previous_preview'])
def test_original_preview_registry_entry_remains_readable_but_cannot_run_new_code(historical):
    data = dict(name=skill_tools.FILM_PREVIEW_ENVIRONMENT_NAME,
        tools=sorted(skill_tools.TOOL_SCOPE.union(skill_tools.FILM_PREVIEW_TOOLS)),
        capabilities=['video-animation-film-module-output.v2'], image_digest='sha256:'+'a'*64,
        runtime_revision='1')
    prior = skill_tools.skill_tools_environment_revision(data, **{historical: True})
    if historical == 'previous_preview':
        extensions = dict(skill_tools._PREVIEW_FILES, **{'film_preview_extension.mjs':
            'c243e73501097ded09f79a62c3b57d917fbd47124215fc9c0c460a09c7ffecbf'})
        assert prior == 'skills-' + skill_tools.digest(dict(environment=data, extensions=extensions))
    assert prior != skill_tools.skill_tools_environment_revision(data)
    old = ToolEnvironment.model_validate(dict(data, revision=prior))
    with pytest.raises(ValueError, match='extension_integrity'):
        skill_tools.verified_skill_tools_extensions(old)
    with pytest.raises(ValueError, match='Film preview requires'):
        ToolEnvironment.model_validate(dict(data, revision='skills-' + '0' * 64))
