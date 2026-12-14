"""Package a trusted local pilot's validated RGBA frames as a standalone player."""
from base64 import b64encode
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .python2d_resource import CHUNK, MAX_ENCODED_BYTES, MAX_FRAME_BYTES


_LAYER = Path(__file__).with_name('web') / 'python2d-frame-layer.mjs'
_HASH = re.compile(r'[0-9a-f]{64}')
_HEADER = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src blob:">
<title>Python 2D · 预览</title>
<style>
body{max-width:1280px;margin:auto;padding:16px;color:#162c2c;font:15px system-ui,sans-serif}
canvas{display:block;width:100%;height:auto;background:#e2f1f3}
section,label{display:flex;align-items:center;gap:8px}
section{padding:14px 0;gap:18px;flex-wrap:wrap}
input{font:inherit;accent-color:#05776a;cursor:pointer}
input[type=range]{flex:1;min-width:100px}input[type=number]{width:100px;padding:4px}
@media(max-width:600px){input[type=range]{order:-1;flex-basis:100%}section{gap:10px}}
</style><canvas></canvas>
<section><label><input type="checkbox" role="switch" id="play" title="播放 / 暂停">播放</label>
<input id="seek" type="range" aria-label="时间轴">
<label>帧<input id="absolute" type="number"></label>
<label>背景<input id="bg" type="color" value="#e2f1f3"></label></section>
<output role="alert"></output>
<script type="module">
"""
_PLAYER = """
const canvas=document.querySelector('canvas'), el=id=>document.getElementById(id);
const layer=createPython2DFrameLayer({canvas, descriptor, placement, readFrame:async index=>
  Uint8Array.from(atob(frames[index]), char=>char.charCodeAt(0))});
const first=placement.global_start_frame, last=first+placement.frame_count-1;
let current=first, revision=0;
function pause() {revision++;el('play').checked=false}
function fail(error) {pause();document.querySelector('output').textContent=error.message}
async function show(n) {
  if(await layer.seek(n)!==null) {
    current=n;
    el('seek').value=el('absolute').value=n;
  }
}
for (const id of ['seek','absolute']) {
  const input=el(id);
  input.min=first;input.max=last;input.value=first;
  input.addEventListener(id==='seek'?'input':'change',()=>{
    pause();
    show(input.validity.valid && input.value!==''?input.valueAsNumber:current).catch(fail);
  });
}
el('bg').oninput=e=>canvas.style.backgroundColor=e.target.value;
el('play').onchange=()=>{
  if (!el('play').checked) return pause();
  const ticket=++revision, start=current===last?first:current, time=performance.now();
  async function tick() {
    if(ticket!==revision) return;
    const target=Math.min(last,start+Math.floor((performance.now()-time)*descriptor.fps/1000));
    try {
      if(current!==target) await show(target);
      if(ticket!==revision) return;
      if(target===last) pause(); else requestAnimationFrame(tick);
    } catch(error) {fail(error)}
  }
  tick();
};
await show(first).catch(fail);
</script></html>"""


def _require(condition):
    if not condition:
        raise ValueError('python2d_preview_invalid')


def _read(path, limit):
    _require(path.is_file() and path.resolve() == path and 0 < path.stat().st_size <= limit)
    with path.open('rb') as src:
        data = src.read(limit + 1)
    _require(0 < len(data) <= limit)
    return data


def _manifest(folder):
    record = json.loads(_read(folder / 'manifest.json', 32 * 1024))
    _require(isinstance(record, dict) and set(record) == {'scope', 'resource_version_id', 'descriptor', 'placement'}
             and record['scope'] == 'local_pilot_not_production_or_visual_approval'
             and record['resource_version_id'] == folder.name)
    d, p = record['descriptor'], record['placement']
    _require(isinstance(d, dict) and set(d) == {'schema', 'binding', 'width', 'height', 'fps', 'frame_count',
                                               'chunk_size', 'encoded_bytes', 'hashes', 'recipe_sha256', 'runtime'}
             and isinstance(p, dict) and set(p) == {'schema', 'binding', 'frame_count', 'global_start_frame',
                                                     'project_frame_count'})
    _require(d['schema'] == 'video.python2d-frames.v1' and p['schema'] == 'video.python2d-placement.v1'
             and all(type(d[k]) is int for k in ('width', 'height', 'fps', 'frame_count', 'chunk_size', 'encoded_bytes'))
             and all(type(p[k]) is int for k in ('global_start_frame', 'frame_count', 'project_frame_count'))
             and 0 < d['width'] <= 1280 and 0 < d['height'] <= 720 and d['fps'] == 24 and d['chunk_size'] == CHUNK
             and 0 < d['encoded_bytes'] <= MAX_ENCODED_BYTES and isinstance(d['hashes'], list)
             and 0 < p['frame_count'] == d['frame_count'] == len(d['hashes']) <= 192
             and 0 <= p['global_start_frame'] <= p['project_frame_count'] - d['frame_count'] < 2**31
             and p['binding'] == d['binding'] and isinstance(d['runtime'], str)
             and re.fullmatch('python2d-v1-[0-9a-f]{64}', d['runtime'])
             and all(isinstance(h, str) and _HASH.fullmatch(h)
                     for h in [d['binding'], d['recipe_sha256'], *d['hashes']]))
    return d, p


def _frame(folder, descriptor, index):
    from PIL import Image
    raw = _read(folder / f'{index}.png', MAX_FRAME_BYTES)
    _require(sha256(raw).hexdigest() == descriptor['hashes'][index])
    # A standalone export must not copy ancillary text chunks or trailing data.
    _require(raw.startswith(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR') and raw[24:26] == b'\x08\x06')
    pos = 33
    while raw[pos+4:pos+8] == b'IDAT':
        pos += int.from_bytes(raw[pos:pos+4], 'big') + 12
    _require(raw[pos:] == b'\x00\x00\x00\x00IEND\xaeB`\x82')
    with Image.open(BytesIO(raw), formats=['PNG']) as image:
        _require(image.size == (descriptor['width'], descriptor['height']) and image.mode == 'RGBA')
        image.load()
    return raw


def export_preview(version_directory) -> Path:
    """Verify each frame on read and atomically install preview.html, never a partial bundle."""
    folder = Path(version_directory).absolute()
    _require(folder.is_dir() and folder.resolve() == folder and _HASH.fullmatch(folder.name))
    descriptor, placement = _manifest(folder)
    target = folder / 'preview.html'
    _require(not target.is_symlink() and target.resolve() == target)
    stream = NamedTemporaryFile(dir=folder, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(_HEADER.encode())
            stream.write(_LAYER.read_bytes())
            stream.write(b'\nconst descriptor=' + json.dumps(descriptor).encode() +
                         b',placement=' + json.dumps(placement).encode() + b',frames=[\n')
            total = 0
            for index in range(descriptor['frame_count']):
                raw = _frame(folder, descriptor, index)
                total += len(raw)
                _require(total <= descriptor['encoded_bytes'])
                stream.write(b'"' + b64encode(raw) + b'",\n')
            _require(total == descriptor['encoded_bytes'])
            stream.write(b'];\n' + _PLAYER.encode())
        tmp.replace(target)
        return target
    finally:
        tmp.unlink(missing_ok=True)
