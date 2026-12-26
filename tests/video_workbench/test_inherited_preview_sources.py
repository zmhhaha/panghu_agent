from hashlib import sha256

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.production_terminal_module_retry import inherited_preview_sources, _check_retry_core


def test_inherited_cast_preview_only_expands_already_frozen_project_entries():
    key = 'assets/art/project-cast-p/yiming/character.mjs'
    raw = b'export function drawCharacter(){}'
    task = dict(art_direction={}, constraints=dict(allowed_engines=['canvas']),
                assets={key: sha256(raw).hexdigest()}, scene=dict(instruction='unchanged'))
    result = inherited_preview_sources(task, 'p', {key: raw})
    assert result['constraints']['online_characters'] == dict(required=False, sources={key: raw.decode()})
    assert inherited_preview_sources(task, 'other', {key: raw}) is task
    assert inherited_preview_sources(result, 'p', {}) is result
    _check_retry_core(result, 'p', digest(task))
    for data in ({}, {key: raw+b'!'}):
        with pytest.raises(ServiceError):
            inherited_preview_sources(task, 'p', data)
    for extra in (dict(required=True, sources={key: raw.decode()}),
                  dict(required=False, sources={key: 'other'}),
                  dict(required=False, sources={key: raw.decode(), 'foreign': 'abc'})):
        with pytest.raises(ServiceError):
            _check_retry_core(dict(result, constraints=dict(task['constraints'], online_characters=extra)), 'p', digest(task))
    with pytest.raises(ServiceError):
        _check_retry_core(dict(result, scene={}), 'p', digest(task))

def test_catalog_binds_each_task_without_accepting_skill_changes(monkeypatch):
    from video_workbench import production_terminal_module_retry as m
    key = 'assets/art/project-cast-p/yiming/character.mjs'
    raw = b'export function drawCharacter(){}'
    task = dict(art_direction={}, constraints=dict(allowed_engines=['canvas']),
                assets={key: sha256(raw).hexdigest()}, scene=dict(instruction='same'))
    new = m.inherited_preview_sources(task, 'p', {key: raw})
    original = dict(consumer_id='video-film-module:a', task_sha256=digest(task), skills=['locked'])
    old = dict(id='a', document=dict(skill_catalog=original))
    catalog = dict(original, consumer_id='video-film-module:b', task_sha256=digest(new))
    monkeypatch.setattr(m, 'core', lambda doc: new)
    monkeypatch.setattr(m, 'frozen_child', lambda *a: (old, dict(previous_core_task_sha256=digest(task))))
    def validate(c):
        m.guard_child(None, 'owner', 'p', 'scene', {}, 'key', document=dict(skill_catalog=c), operation_id='b')
    validate(catalog)
    for edit in (dict(skills=['changed']), dict(task_sha256=digest(task)), dict(consumer_id='video-film-module:a')):
        with pytest.raises(ServiceError):
            validate(dict(catalog, **edit))
