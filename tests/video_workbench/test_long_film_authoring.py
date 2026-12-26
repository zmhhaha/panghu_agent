"""Long chapter authoring keeps instructions, selected evidence and library pins separate."""
from copy import deepcopy
import sqlite3

import pytest

from agent_service.contracts import ServiceError, canonical_bytes
from video_workbench.creative_inheritance import freeze, instruction
from video_workbench.film_creation_store import _fit_library_blocks, _library_block


def data():
    prefix = '保留交接、创作意图和原始说明。\nAPP-FROZEN-DRAWING-LIBRARIES\n' + 'A' * 5100
    resource = prefix + '\n\nResource: window'
    tail = '\n\nCast: retain character source'
    blocks = [name + '. ' + 'a' * size + '\nAPP-FROZEN-' + name + '\nFULL-PINS'
              for name, size in zip(('ANIME', 'THREE', 'INK', 'LAYERS'),(1200,600,3000,1200))]
    return prefix, resource, tail, blocks


def test_fitting_instructions_keep_order_and_exact_bytes():
    prefix, resource, tail, blocks = data()
    core = dict(scene=dict(instruction=resource + tail))
    _fit_library_blocks(core, prefix, resource, blocks[:], reserve=700)
    full = '\n\n'.join([prefix, *blocks[:3], 'Resource: window', blocks[3]]) + tail
    assert core['scene']['instruction'] == full
    core['scene']['instruction'] = resource + tail
    _fit_library_blocks(core, prefix, resource, blocks[:], reserve=5000, frozen_instruction=full)
    assert core['scene']['instruction'] == full


def test_long_predecessor_and_cast_keep_all_asset_pins_and_exact_required_text():
    prefix, resource, tail, blocks = data()
    tail += 'T' * 4400
    core = dict(scene=dict(instruction=resource + tail))
    _fit_library_blocks(core, prefix, resource, blocks[:], reserve=900)
    text = core['scene']['instruction']
    assert len(text) + 900 <= 16000 and text.startswith(prefix) and text.endswith(tail)
    assert 'Resource: window' in text and text.count('FULL-PINS') == 4
    core['scene']['instruction'] = resource + tail
    _fit_library_blocks(core, prefix, resource, blocks[:], reserve=900, frozen_instruction=text)
    assert text == core['scene']['instruction']


def test_never_cut_user_text_to_fit_and_keep_separate_host_blocks():
    original = '字' * 16000
    core = dict(scene=dict(instruction=original))
    def attach(task, caps):
        assert not task['scene']['instruction']
        task['scene']['instruction'] = 'Required'
        return task
    core, generated = _library_block(core, attach, {})
    assert generated == 'Required' and core['scene']['instruction'] == original
    with pytest.raises(ServiceError, match='film_authoring_instruction_too_large'):
        _fit_library_blocks(core, original, original, [generated, '', '', ''], reserve=0)


def test_24_scene_plan_selects_recent_complete_relations_and_freezes_only_once():
    run = dict(id='run', owner='owner', project_id='project', joint_plan_version_id='plan',
        creative_inheritance=True, items=[dict(scene_id=str(i)) for i in range(24)],
        frozen={'joint_plan': {'scene_adaptation': {
            'scenes': [dict(project_scene_id=str(i), segment_id=str(i)) for i in range(24)],
            'storyboard_shots': [dict(segment_id=str(i), shot_id=str(i),
                visual_description='多镜头' * 400, visual_relation='衔接动作'+str(i)) for i in range(24)]}}})
    with sqlite3.connect(':memory:') as db:
        for i in range(24):
            freeze(db, run, i)
        snapshot = deepcopy(run['items'])
        freeze(db, run, 23)
    assert snapshot == run['items']
    assert sum(len(canonical_bytes(r['creative_inheritance_context'])) for r in snapshot) < 84 * 1024
    assert snapshot[-1]['creative_inheritance_context']['planned'][0]['visual_relation'] == '衔接动作22'
    assert '衔接动作22' in instruction(run, 23)
