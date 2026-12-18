from io import BytesIO
import json
import struct
import subprocess
import sys

import pytest
from PIL import Image

from video_workbench import python2d_renderer as renderer


@pytest.mark.parametrize('backend', ['pillow', 'skia'])
def test_seeded_seek_masks_and_alphas(backend):
    if backend == 'skia':
        pytest.importorskip('skia')
    recipe = renderer.example_recipe(backend=backend)
    at_cut = renderer.render_frame(recipe, 96)
    assert renderer.render_frame(recipe, 95) != at_cut
    assert renderer.render_frame(recipe, 191) != at_cut
    assert renderer.render_frame(recipe, 96) == at_cut
    assert renderer.render_frame(dict(recipe, seed=5), 96) != at_cut
    image = Image.open(BytesIO(at_cut))
    assert (image.mode, image.size, image.format) == ('RGBA', (1280, 720), 'PNG')
    assert image.getpixel((0, 0)) == (0, 0, 0, 0)
    assert image.getpixel((640, 360))[3] == 255
    assert image.getpixel((230, 50))[3] == 0  # stroke extends outside clip


def test_keyframe_interpolation_and_hold():
    recipe = renderer.example_recipe(64, 32, 8)
    recipe['layers'] = [dict(kind='polygon', color=[12, 15, 44, 255],
        points=[[0, 0], [10, 0], [10, 10], [0, 10]], keys=[[1, 0, 0, 0], [5, 20, 0, 1]])]
    read = lambda frame: Image.open(BytesIO(renderer.render_frame(recipe, frame)))
    assert read(0).getbbox() is None
    assert read(3).getpixel((13, 2)) == (12, 15, 44, 128)
    assert read(3).getpixel((23, 2))[3] == 0
    assert read(7).getpixel((23, 2)) == (12, 15, 44, 255)


@pytest.mark.parametrize('patch', [dict(width=1281), dict(frame_count=193), dict(fps=30),
    dict(height=True), dict(backend='exec'), dict(source='print(1)'), dict(seed=-1)])
def test_reject_invalid_request(patch):
    with pytest.raises(ValueError):
        renderer.validate_recipe(dict(renderer.example_recipe(), **patch))


@pytest.mark.parametrize('patch', [dict(kind='script'), dict(path='../outside.png'),
    dict(keys=[[1, 0, 0, 1], [1, 2, 0, 1]]), dict(keys=[[192, 0, 0, 1]]),
    dict(keys=[[1, float('nan'), 0, 1]]), dict(color=[255]*5), dict(clip=[[0, 1]]),
    dict(count=512), dict(period=0), dict(points=[[0, 0], [0, 0]])])
def test_reject_invalid_layer(patch):
    recipe = renderer.example_recipe()
    recipe['layers'][-1].update(patch)
    with pytest.raises(ValueError):
        renderer.validate_recipe(recipe)


def _cli(data, *args):
    return subprocess.run([sys.executable, '-B', '-m', 'video_workbench.python2d_renderer', *args],
                          input=data, capture_output=True, timeout=30)


def test_chunk_protocol_matches_single_frame_at_boundary():
    recipe = renderer.example_recipe(128, 72)
    data = json.dumps(recipe).encode()
    frames = []
    for start in (0, 48, 96, 144):
        result = _cli(data, '--start', str(start), '--end', str(start + 48))
        assert result.returncode == 0, result.stderr
        output = BytesIO(result.stdout)
        for index in range(start, start + 48):
            n, = struct.unpack('>I', output.read(4))
            frames.append(output.read(n))
            assert frames[-1] == renderer.render_frame(recipe, index)
        assert not output.read()
    assert _cli(data, '--frame', '96').stdout == frames[96]


def test_invalid_batch_does_not_start_rendering():
    data = json.dumps(renderer.example_recipe()).encode()
    for command in [('--start', '0', '--end', '49'), ('--start', '191', '--end', '193'),
                    ('--frame', '192'), ('--frame', '-1')]:
        result = _cli(data, *command)
        assert result.returncode == 2 and not result.stdout
    duplicate = b'{"fps":24,' + data[1:]
    assert _cli(duplicate, '--frame', '0').returncode == 2


def test_layer_window_can_address_last_frame_only_in_layer_mode():
    recipe=dict(renderer.example_recipe(),frame_count=1440)
    assert renderer.render_frame(recipe,1439,layer=True).startswith(b"\x89PNG")
    with pytest.raises(ValueError):
        renderer.validate_recipe(dict(recipe,frame_count=1441),layer=True)
