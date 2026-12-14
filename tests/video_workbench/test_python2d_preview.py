from hashlib import sha256
import json

from PIL import Image
from PIL.PngImagePlugin import PngInfo
import pytest

from video_workbench.python2d_preview import export_preview


@pytest.fixture
def version(tmp_path):
    folder = tmp_path / ('f' * 64)
    folder.mkdir()
    hashes = []
    size = 0
    for n in range(3):
        file = folder / f'{n}.png'
        Image.new('RGBA', (24, 16), (n*60, 120, 160, 255)).save(file)
        hashes.append(sha256(file.read_bytes()).hexdigest())
        size += file.stat().st_size
    descriptor = dict(schema='video.python2d-frames.v1',binding='b'*64,width=24,height=16,fps=24,frame_count=3,
                      hashes=hashes,chunk_size=48,encoded_bytes=size,recipe_sha256='c'*64,runtime='python2d-v1-'+'d'*64)
    placement = dict(schema='video.python2d-placement.v1',binding='b'*64,global_start_frame=100,
                     frame_count=3,project_frame_count=103)
    record = dict(scope='local_pilot_not_production_or_visual_approval',resource_version_id=folder.name,
                  descriptor=descriptor,placement=placement)
    (folder/'manifest.json').write_text(json.dumps(record))
    return folder


def test_atomic_export_preserves_last_good_preview_on_bad_hash(version):
    target = export_preview(version)
    assert target == version/'preview.html'
    original = target.read_bytes()
    assert b'createPython2DFrameLayer' in original and version.name.encode() not in original
    (version/'1.png').write_bytes(b'corrupt')
    with pytest.raises(ValueError):
        export_preview(version)
    assert target.read_bytes() == original
    assert len(list(version.iterdir())) == 5


@pytest.mark.parametrize('key,value', [
    ('resource_version_id', 'a'*64), ('scope','production'), ('descriptor.binding', '0'*64),
    ('descriptor.encoded_bytes', 4), ('descriptor.fps', 12), ('descriptor.width', True),
    ('descriptor.height', 15), ('placement.global_start_frame', -1), ('placement.project_frame_count', 102),
    ('descriptor.notes','private'), ('descriptor.runtime', '</script><script>bad()'),
])
def test_manifest_rejects_unbound_or_nonportable_metadata(version, key, value):
    file = version / 'manifest.json'
    doc = json.loads(file.read_bytes())
    prefix, _, field = key.rpartition('.')
    (doc[prefix] if prefix else doc)[field] = value
    file.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        export_preview(version)
    assert not (version/'preview.html').exists()


def test_no_private_png_metadata_even_with_matching_digest(version):
    header = PngInfo()
    header.add_text('Comment','private')
    image = version / '0.png'
    file = version / 'manifest.json'
    doc = json.loads(file.read_bytes())
    old = image.stat().st_size
    Image.new('RGBA', (24, 16)).save(image,pnginfo=header)
    doc['descriptor']['hashes'][0] = sha256(image.read_bytes()).hexdigest()
    doc['descriptor']['encoded_bytes'] += image.stat().st_size - old
    file.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        export_preview(version)


def test_offline_player_absolute_seek_and_play(version):
    api = pytest.importorskip('playwright.sync_api')
    target = export_preview(version)
    with api.sync_playwright() as p:
        from pathlib import Path
        if not Path(p.chromium.executable_path).exists():
            pytest.skip('Chromium not installed')
        browser = p.chromium.launch()
        page = browser.new_page(offline=True,viewport={'width':360,'height':520})
        page.goto(target.as_uri())
        red = "document.querySelector('canvas').getContext('2d').getImageData(0,0,1,1).data[0]"
        page.locator('#absolute').fill('101')
        page.locator('#absolute').press('Enter')
        page.wait_for_function('()=>'+red+'===60',timeout=3000)
        page.locator('#play').click()
        page.wait_for_function('()=>'+red+'===120',timeout=3000)
        assert not page.locator('#play').is_checked()
        assert page.locator('output').text_content() == ''
        browser.close()
