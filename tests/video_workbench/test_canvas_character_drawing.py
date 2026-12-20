"""Private expression studies use Pi's normal frozen canvas task and tool budget."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.character_drawing import EXPRESSION_STUDY, author_instruction, drawing_assignment
from test_film_creation_workflow import OWNER, env, module_request
from test_film_creation_revision_input import reconfigure


def test_locked_and_ordinary_scenes_get_no_new_character_assignment():
    assert not drawing_assignment({}, '2', ['canvas'], correcting=False)
    assert not drawing_assignment(dict(art_direction={'actor': True}), '2', ['canvas'], correcting=False)
    assert drawing_assignment(dict(character_drawing=True), '2', ['canvas'], correcting=False)
    text = author_instruction('自行创作')
    assert text.startswith('自行创作\n\n') and author_instruction(text) == text
    assert 'inspect_frames' in text and 'inspect_motion' in text
    assert '方一鸣' not in text and 'heroHead' not in text
    assert '初稿可以保留' in text and '先补看' in text
    assert '遮住嘴' not in text and '临时入口' not in text
    assert 'components:["character"]' in text


@pytest.mark.parametrize('extra,revision,engines,correction', [
    ({'base_module_version_id':'id'}, '2', ['canvas'], False),
    ({'art_direction':{'style':'any'}}, '2', ['canvas'], False),
    ({'art_lock':{'modules':{'cast':{'kind':'character'}}}}, '2', ['canvas'], False),
    ({'require_online_character':True}, '2', ['canvas'], False),
    ({'current_scene_index':1}, '2', ['canvas'], False),
    ({'resource_references':[{}]}, '2', ['canvas'], False),
    ({'resource_authoring':{'asset':'old'}}, '2', ['canvas'], False),
    ({'layer_manifests':[{}]}, '2', ['canvas'], False),
    ({'cross_shot_references':[{}]}, '2', ['canvas'], False),
    ({}, '1', ['canvas'], False), ({}, '2', ['html-svg'], False),
    ({}, '2', ['canvas','three'], False), ({}, '2', ['canvas'], True),
    ({'character_drawing':1}, '2', ['canvas'], False)])
def test_study_respects_existing_custody_and_tool_limits(extra,revision,engines,correction):
    with pytest.raises(ServiceError, match='film_character_drawing'):
        drawing_assignment({'character_drawing': True, **extra}, revision, engines, correcting=correction)


@pytest.mark.parametrize('instruction', [
    '请从空白创作，原创一个主角，画出表情，交付 boy.js。',
    '独立设计角色，交付可复用的独立模块，支持切换不同表情。',
    'Design an original character with five expressions in actor.mjs.',
])
def test_new_artist_brief_cannot_trigger_without_flag(instruction):
    request = dict(instruction=instruction)
    assert not drawing_assignment(request, '2', ['canvas'], correcting=False)
    for extra in [dict(character_drawing=False), dict(art_direction={'actor':False}),
                  dict(base_module_version_id='base'), dict(instruction='沿用已选人物。'+instruction)]:
        assert not drawing_assignment({**request, **extra}, '2', ['canvas'], correcting=False)
    assert not drawing_assignment(request, '1', ['canvas'], correcting=False)


def test_admit_before_freeze_and_exact_idempotent_replay(env, monkeypatch):
    caps = deepcopy(env.creation.runtime_capabilities)
    caps['allowed_engines'] = ['canvas']
    env.creation = reconfigure(env, caps=caps, profile_revision='2')
    request = dict(module_request(env), instruction='画一个原创角色。', character_drawing=True)
    before = deepcopy(request)
    def start():
        return env.creation.start_module(OWNER, env.project['id'], env.project['scenes'][0]['id'],
                                         request, 'new-character-design')
    result = start()
    assert request == before and start()['id'] == result['id']
    op = env.creation.operation('module', result['id'])
    assert op['request_sha256'] == digest(request)
    core = op['document']['core_task']
    instruction = core['scene']['instruction']
    assert instruction.startswith(request['instruction']+'\n\n'+EXPRESSION_STUDY)
    assert instruction.count(EXPRESSION_STUDY) == 1 and 'Native drawing runtime' in instruction
    assert core['base_module'] is None and not core['assets']
    art = core['art_direction']
    assert not art['components'] and len(art['assets']) == 1
    assert art['assets'][0]['kind'] == art['assets'][0]['id'] == 'character'
    assert not env.catalog_calls and not env.gateway.calls
    frozen = env.creation.prepare_module(result['id'], env.adapter)
    assert frozen['document']['art_direction'] == art
    assert frozen['document']['skill_catalog']['task_sha256'] == digest(core)
    # A retry after a prompt upgrade must use the persisted task unchanged.
    monkeypatch.setattr('video_workbench.character_drawing.EXPRESSION_STUDY', '新版指导')
    assert start()['id'] == result['id']
    assert env.creation.prepare_module(result['id'], env.adapter)['document'] == frozen['document']
    assert not env.gateway.calls


def test_client_cannot_smuggle_character_study_via_scene_plan(env):
    from video_workbench.character_drawing import study_direction
    caps = deepcopy(env.creation.runtime_capabilities)
    caps['allowed_engines'] = ['canvas']
    env.creation = reconfigure(env, caps=caps, profile_revision='2')
    request = dict(module_request(env), art_direction=study_direction())
    with pytest.raises(ServiceError, match='direction_plan_invalid'):
        env.creation.start_module(OWNER, env.project['id'], env.project['scenes'][0]['id'],
                                  request, 'forged-character-design')
    assert not env.catalog_calls and not env.gateway.calls
