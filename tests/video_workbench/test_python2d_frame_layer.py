"""Real PNG decode + alpha composition. All browser responses are local fixtures."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from PIL import Image
import pytest


MODULE = Path(__file__).parents[2] / 'video_workbench/web/python2d-frame-layer.mjs'


@pytest.fixture(scope='module')
def browser():
    api = pytest.importorskip('playwright.sync_api')
    with api.sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).exists():
            pytest.skip('No locally installed Chromium')
        instance = runtime.chromium.launch()
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    tab = browser.new_page(viewport={'width': 390, 'height': 320})
    tab.route('**/*', lambda route: route.fulfill(content_type='text/javascript', path=str(MODULE))
              if route.request.url.endswith('/layer.mjs') else route.fulfill(content_type='text/html',
              body='<body style="margin:0;background:#0000ff"><canvas></canvas></body>'))
    tab.goto('https://offline.invalid/')
    frames = []
    for i in range(3):
        image = Image.new('RGBA', (40, 30))
        image.paste((255, 0, 0, 128), (10 * i, 0, 10 * i + 10, 10))
        buf = BytesIO()
        image.save(buf, 'PNG')
        frames.append(buf.getvalue())
    tab.evaluate("""async data => {
      window.create = (await import('/layer.mjs')).createPython2DFrameLayer;
      window.framesPng = data.frames.map(frame => Uint8Array.from(frame));
      window.canvas = document.querySelector('canvas');
      window.descriptor = {schema:'video.python2d-frames.v1', width:40, height:30,
        fps:24, frame_count:3, hashes:data.hashes, binding:'a'.repeat(64)};
      window.placement = {schema:'video.python2d-placement.v1', global_start_frame:47, frame_count:3,
        project_frame_count:52, binding:descriptor.binding};
      window.options = {canvas, descriptor, placement, readFrame: async n => framesPng[n]};
      window.pixel = x => Array.from(canvas.getContext('2d').getImageData(x,5,1,1).data);
    }""", dict(frames=[list(v) for v in frames], hashes=[sha256(v).hexdigest() for v in frames]))
    yield tab
    tab.close()


def test_transparent_composite_random_seek_and_end_exclusion(page):
    page.evaluate("window.layer = create(options)")
    for global_frame, expected in [(46, None), (47, 0), (49, 2), (48, 1), (47, 0), (50, None)]:
        assert page.evaluate("f => layer.seek(f)", global_frame) == expected
        screenshot = Image.open(BytesIO(page.screenshot()))
        for index in range(3):
            x = 5 + 10 * index
            assert screenshot.getpixel((x, 5)) == ((128, 0, 127) if index == expected else (0, 0, 255))
            assert page.evaluate("x => pixel(x)[3]", x) == (128 if index == expected else 0)


def test_backpressure_supersession_and_disposal(page):
    result = page.evaluate("""async () => {
      const reads=[], pending=[];
      const layer=create({...options,readFrame:index=>new Promise(resolve=>{
        reads.push(index); pending.push(()=>resolve(framesPng[index]));
      })});
      const early=layer.seek(47), stale=layer.seek(48);
      const burst=Array.from({length:40},()=>layer.seek(47));
      const last=layer.seek(49);
      const dropped=await Promise.all(burst);
      pending[1]();
      await stale;
      pending[2]();
      await last;
      pending[0]();
      await early;
      const shown=pixel(25);
      const late=layer.seek(47);
      layer.dispose();
      pending[3]();
      await late;
      return [reads, dropped.every(v=>v===null), shown, pixel(5), pixel(25)];
    }""")
    assert result == [[0, 1, 2, 0], True, [255, 0, 0, 128], [0]*4, [0]*4]


@pytest.mark.parametrize(('operation', 'reason'), [
    ("create({...options,canvas:null})", 'canvas_invalid'),
    ("create({...options,placement:{...placement,binding:'b'.repeat(64)}})", 'placement_invalid'),
    ("create({...options,placement:{...placement,project_frame_count:49}})", 'placement_invalid'),
    ("create({...options,descriptor:{...descriptor,fps:25}})", 'descriptor_invalid'),
    ("create({...options,descriptor:{...descriptor,width:41}}).seek(47)", 'frame_invalid'),
    ("create({...options,readFrame:()=>framesPng[1]}).seek(47)", 'frame_changed'),
    ("create(options).seek(48.1)", 'clock_invalid'),
    ("(async()=>{const layer=create(options); layer.dispose(); await layer.seek(47)})()", 'disposed'),
])
def test_invalid_binding_or_bytes(page, operation, reason):
    with pytest.raises(Exception, match=reason):
        page.evaluate('async () => await ' + operation)
