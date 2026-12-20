"""Original synthetic swatches verify the isolated character contact sheet."""
import base64
from io import BytesIO

import pytest

from agent_service import film_preview_renderer as renderer
from test_film_preview_renderer import chromium, preview, scene


ACTOR = 'modules/scene/art/character.mjs'
BOARD = 'modules/scene/study.mjs'


def study(source='export function draw(){}'):
    request = scene(engine='canvas')
    request['module'].update(entry=BOARD, files={ACTOR: source})
    request['art'] = dict(paths=[ACTOR], study=True, character_study=True)
    return request


@pytest.mark.parametrize('extra', [
    {'character_study': flag} for flag in (False, None, 1, 'true', [], {})
] + [{'study': False}, {'expression': 2}, {'entry': BOARD}])
def test_only_explicit_study_is_admitted(extra):
    req = study()
    req['art'].update(extra)
    assert preview(req) == {'error': 'preview_invalid_request'}


@pytest.mark.parametrize('paths', [
    ['modules/scene/art/prop.mjs'], [ACTOR, 'modules/scene/art/prop.mjs'],
    ['modules/other/art/character.mjs'],
])
def test_reject_arbitrary_or_extra_study_sources(paths):
    req = study()
    req['art']['paths'] = paths
    req['module']['files'] = dict.fromkeys(paths, 'export function draw(){}')
    assert preview(req) == {'error': 'preview_invalid_request'}


def test_host_entry_stays_out_of_the_author_module_and_formal_preview():
    req = study()
    resources = renderer._resources(req)
    assert renderer.ORIGIN + '/project/' + BOARD in resources
    assert list(req['module']['files']) == [ACTOR]
    req['art'] = dict(paths=[ACTOR], study=False)
    req['module']['entry'] = entry = 'modules/scene/main.mjs'
    req['module']['files'][entry] = 'export function renderAt(){}'
    formal = renderer._resources(req)
    assert renderer.ORIGIN + '/project/' + BOARD not in formal
    assert formal[renderer.ORIGIN + '/project/' + entry] == b'export function renderAt(){}'


def test_five_faces_and_one_body_use_same_frozen_frame_in_six_visible_canvases(chromium):
    image = pytest.importorskip('PIL.Image')
    req = study("""
        const cells = new Set();
        let current, slot;
        export function draw(ctx, f, options) {
          if (current !== f) { current = f; cells.clear(); slot = 0; }
          if (f.global_frame !== f.local_frame + 48 || !Object.isFrozen(f)
              || !ctx.canvas.isConnected || ctx.canvas.width !== 1280 || ctx.canvas.height !== 720
              || cells.has(ctx.canvas) || slot >= 6) throw Error();
          cells.add(ctx.canvas);
          const expected = slot < 5 ? {view:'face', expression:slot} : {view:'body'};
          if (JSON.stringify(options) !== JSON.stringify(expected)) throw Error();
          const c = 10 + 40 * slot++ + f.local_frame;
          ctx.fillStyle = 'rgb(' + c + ',' + c + ',' + c + ')';
          ctx.fillRect(0, 0, 1280, 720);
        }""")
    result = preview(req)
    assert result['art_draws'] == {ACTOR: req['frames']}
    for frame, encoded in zip(req['frames'], result['images'], strict=True):
        with image.open(BytesIO(base64.b64decode(encoded))) as img:
            assert img.size == (640, 360)
            for slot in range(6):
                center = (round((slot % 3 + .5) * 640 / 3), 120 + 120 * (slot // 3))
                assert all(abs(value - (10 + 40 * slot + frame)) < 4 for value in img.getpixel(center))


@pytest.mark.parametrize('skip', ["o.expression === 3", "o.view === 'body'"])
def test_single_missing_pose_invalidates_entire_study_even_on_later_frames(chromium, skip):
    req = study("""export function draw(ctx,f,o) {
          if (f.local_frame === 1 && (SKIP)) return;
          ctx.fillRect(0, 0, 100, 100);
        }""".replace('SKIP', skip))
    assert preview(req) == {'error': 'preview_render_failed'}


@pytest.mark.parametrize('change', ["c.style.opacity='0'", "c.getContext('2d').reset()"])
def test_later_draw_cannot_leave_an_earlier_cell_blank(chromium, change):
    req = study("""export function draw(ctx,f,o) {
          ctx.fillRect(0, 0, 100, 100);
          if (o.view === 'body') {
            const c = document.querySelector('canvas');
            CHANGE;
          }
        }""".replace('CHANGE', change))
    assert preview(req) == {'error': 'preview_render_failed'}


def test_regular_art_study_keeps_default_options_even_for_same_filename(chromium):
    req = study("""export function draw(ctx,f,o) {
          if (Object.keys(o).length || document.querySelectorAll('canvas').length !== 1) throw Error();
          ctx.fillRect(0, 0, 100, 100);
        }""")
    del req['art']['character_study']
    assert preview(req)['art_draws'] == {ACTOR: req['frames']}
