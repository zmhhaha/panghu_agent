"""Exercise the pixel compiler and the handoff from artwork to the frozen painter."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError
from video_workbench.character_art import validate_artwork, validate_authored
from video_workbench.character_rig import compile_module, rig_interface
from test_character_art import artwork


def test_tiles_are_layered_compacted_and_frozen_as_data_only():
    value = artwork()
    style = dict(mode='block', sleeve=['t', 'w', 'a'], pants=['p', 'b', 'i'])
    value['art'].update(limbStyle=style, expressions={'focus': [0, 1, 2, -1, 1, 0]})
    value['art']['head'] += [
        ['tile', -1, 1, '.hhh..a', '.hhh..a', '..hh', '.hhh'],
        ['w', 0, 1, 1, 1],
    ]
    original = deepcopy(value)
    result = validate_authored(value)
    assert original == value
    assert result['art']['drawingVersion'] == 2
    assert result['art']['head'][-3:] == [
        ['h', 0, 1, 3, 2, 1, 3, 2, 1, 0, 4, 3, 1],
        ['a', 5, 1, 1, 2],
        ['w', 0, 1, 1, 1],
    ]
    assert result['art']['limbStyle'] == style
    assert result['art']['expressions'] == original['art']['expressions']
    assert validate_artwork(result) == validate_authored(result) == result
    assert rig_interface(result)['appearance']['art'] == result['art']
    assert '"tile"' not in compile_module(result)
    with pytest.raises(ServiceError):
        validate_artwork(value)


def test_legacy_program_needs_no_rewriting():
    value = artwork()
    assert validate_authored(value) == validate_artwork(value) == value
    assert compile_module(validate_authored(value)) == compile_module(value)


def test_old_rectangle_ceiling_does_not_limit_pixel_clusters():
    value = artwork()
    value['art']['head'].append(['tile', 0, 0, *(['ha'*8, 'ah'*8] * 4)])
    result = validate_authored(value)
    assert validate_artwork(result) == result
    assert sum((len(op)-1)//4 for op in result['art']['head']) > 125


@pytest.mark.parametrize('op', [
    ['tile'], ['tile', 0, 0], ['tile', True, 0, 'i'], ['tile', 0, 0.0, 'i'],
    ['tile', 0, 0, ''], ['tile', 0, 0, '...'], ['tile', -5, 0, 'h'],
    ['tile', 0, 35, 'a', 'a'], ['tile', 35, 0, 'aa'], ['tile', 0, 0, ['s']],
    ['tile', 0, 0, 'z'], ['tile', 0, 0, 's s'], ['tile', 0, 0, 'alert()'],
    ['tile', 0, 0, 's\ni'], ['tile', 0, 0, *(['ha'*8, 'ah'*8] * 7)],
    ['tile', 0, 0, *(['ha'*8, 'ah'*8] * 6)], ['script', 0, 0, 'document'],
])
def test_invalid_tiles_and_budget_exhaustion_fail_closed(op):
    value = artwork()
    value['art']['head'].append(op)
    with pytest.raises(ServiceError, match='character_art_invalid'):
        validate_authored(value)


def test_compiled_size_is_bounded_across_parts():
    value = artwork()
    value['art']['head'] += [['tile', 0, 0, 'h']] + [['h', 21, 21, 10, 10]]*160
    with pytest.raises(ServiceError, match='drawing_budget'):
        validate_authored(value)


@pytest.mark.parametrize('update', [
    dict(mode='import'), dict(pants=['p', 'b']), dict(sleeve=['t', 'w', 't']),
    dict(pants=['z', 'b', 'i']), dict(code='run()'), dict(sleeve=[[], 'w', 'a']),
])
def test_limb_palette_is_bounded(update):
    value = artwork()
    style = dict(mode='block', sleeve=['t', 'w', 'a'], pants=['p', 'b', 'i'])
    value['art']['limbStyle'] = {**style, **update}
    with pytest.raises(ServiceError, match='limbStyle'):
        validate_authored(value)


def test_limb_colors_must_differ_even_under_aliases():
    value = artwork()
    value['art']['colors']['y'] = value['art']['colors']['t'].lower()
    value['art']['limbStyle'] = dict(mode='block', sleeve=['t', 'y', 'a'], pants=['p', 'b', 'i'])
    with pytest.raises(ServiceError, match='limbStyle_sleeve'):
        validate_authored(value)
