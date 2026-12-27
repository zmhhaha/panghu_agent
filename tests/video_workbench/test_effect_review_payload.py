import base64
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from random import Random

import pytest
from PIL import Image

from agent_service.contracts import ServiceError, canonical_bytes
from video_workbench.effect_review_payload import MAX_EVENT_BYTES, fit_review_payload


def fixture(n, width=640, height=360):
    stream = BytesIO()
    Image.frombytes('L', (width, height), Random(12).randbytes(width*height)).save(
        stream, format='JPEG', quality=85)
    raw = stream.getvalue()
    files = {f'frame-candidate-{i}.jpg': raw for i in range(n)}
    frames = [dict(file_name=name, sha256=sha256(raw).hexdigest(), frame_id=f'c{i}',
                   timestamp_seconds=(i + 1) / 24) for i, name in enumerate(files)]
    doc = dict(mode='review', observation=dict(frames=frames, audio_observed=False),
               constraints=dict(brief='山' * 445000))
    return doc, files


def serialized(doc, blobs):
    text = 'Input file: animation-method-input.json\n' + canonical_bytes(doc).decode('utf8')
    content = [dict(type='text', text=text)]
    for name, raw in blobs.items():
        content.extend([dict(type='text', text='Input file: ' + name),
                        dict(type='image', data=base64.b64encode(raw).decode(), mimeType='image/jpeg')])
    return len(canonical_bytes(dict(content=content)))


def test_overflow_keeps_all_instants_and_every_original_input():
    doc, files = fixture(16)
    saved = deepcopy(doc)
    assert sum(map(len, files.values())) < 3*1024*1024
    assert serialized(doc, files) > 4*1024*1024
    updated, out = fit_review_payload(doc, files)
    assert doc == saved and updated['constraints'] == saved['constraints']
    assert serialized(updated, out) < MAX_EVENT_BYTES
    assert len(updated['observation']['frames']) == len(out) == 16
    for row, old in zip(updated['observation']['frames'], saved['observation']['frames']):
        raw = out[row['file_name']]
        assert dict(old, sha256=sha256(raw).hexdigest()) == row
        assert Image.open(BytesIO(raw)).size == (640, 360)
        assert raw != files[row['file_name']]
    assert fit_review_payload(updated, out) == (updated, out)


def test_no_change_for_small_or_non_jpeg_input():
    doc, files = fixture(1, 32, 18)
    updated, out = fit_review_payload(doc, files)
    assert updated is doc and out is files
    doc['observation']['frames'][0]['file_name'] = 'capture.png'
    assert fit_review_payload(doc, {'capture.png': b'png'})[0] is doc


def test_escaped_text_and_invalid_inputs_fail_closed():
    doc, files = fixture(1, 32, 18)
    doc['constraints']['brief'] = '\\' * 1000000
    assert len(canonical_bytes(doc)) < 2*1024*1024
    with pytest.raises(ServiceError, match='review_payload_too_large'):
        fit_review_payload(doc, files)
    with pytest.raises(ServiceError, match='frame_changed'):
        fit_review_payload(doc, {})
    doc['observation']['frames'][0]['sha256'] = '0' * 64
    with pytest.raises(ServiceError, match='frame_changed'):
        fit_review_payload(doc, files)
