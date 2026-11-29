"""Oversized retained PNGs get an explicit, bounded model observation."""
from copy import deepcopy
import hashlib
import io
from types import SimpleNamespace

from PIL import Image

from video_workbench.picture_learning_service import PictureLearningService, MAX_VISION
from video_workbench.visual_sampling import VisualSamplingService


def png(size):
    stream = io.BytesIO()
    Image.new('RGB', size, '#e9e7db').save(stream, format='PNG')
    return stream.getvalue()


def service_at(root):
    sampler = VisualSamplingService(root / 'sampling')
    service = PictureLearningService(root / 'picture', author_gateway=None, review_gateway=None,
        renderer=SimpleNamespace(sampling_service=sampler))
    return service, sampler


def test_compressible_tall_png_is_derived_before_model_transport(tmp_path):
    service, sampler = service_at(tmp_path)
    raw = png((1500, 2100))
    assert len(raw) < MAX_VISION
    observed_sha, observed_mime, reference = service._sample_still('owner', 'tall-reference',
        raw, 'image/png', source=dict(origin='uploaded_reference'))
    rows = sampler.read_frames('owner', reference['operation_id'])
    assert rows[0]['raw'] == raw and rows[0]['frame_id'] == 'original'
    assert rows[1]['frame_id'] == 'model-copy' and rows[1]['mime'] == observed_mime == 'image/jpeg'
    assert rows[1]['raw'] == service.store.read_blob(observed_sha)
    assert rows[1]['derived_from_sha256'] == hashlib.sha256(raw).hexdigest()
    assert rows[1]['transformation'] == 'bounded_vision_copy'
    with Image.open(io.BytesIO(rows[1]['raw'])) as image:
        assert image.size == (771, 1080)
    assert len(rows[1]['raw']) <= MAX_VISION
    manifest = sampler.get('owner', reference['operation_id'])
    assert manifest['policy']['transformation']['thumbnail'] == [1920, 1080]


def test_small_png_keeps_original_bytes_and_unchanged_derivation(tmp_path):
    service, sampler = service_at(tmp_path)
    raw = png((1280, 720))
    checksum, mime, reference = service._sample_still('owner', 'small-reference', raw, 'image/png')
    rows = sampler.read_frames('owner', reference['operation_id'])
    assert checksum == hashlib.sha256(raw).hexdigest() and mime == 'image/png'
    assert [row['raw'] for row in rows] == [raw, raw]
    assert rows[1]['transformation'] == 'unchanged'


def test_new_frozen_reference_rederives_without_changing_history(tmp_path):
    service, sampler = service_at(tmp_path)
    raw = png((1500, 2100))
    original_sha = service.store.blob(raw)
    row = dict(id='retained-reference', owner='owner', file_name='original.png',
        mime_type='image/png', sha256=original_sha, width=1500, height=2100,
        observed_sha256=original_sha, observed_mime_type='image/png', created_at=1)
    service.store.put('references', row, insert=True)
    old_frozen = dict(references=[deepcopy(row)])
    new_frozen = deepcopy(old_frozen)
    service._refresh_still_frozen(new_frozen, 'new-attempt', 'owner', None)
    derived = new_frozen['references'][0]
    assert service.store.read('references', 'owner', row['id']) == row
    assert old_frozen == dict(references=[row])
    assert derived['sha256'] == original_sha and derived['observed_sha256'] != original_sha
    rows = sampler.read_frames('owner', derived['sampling_ref']['operation_id'])
    assert rows[0]['raw'] == raw
    assert rows[1]['derived_from_sha256'] == original_sha
    assert hashlib.sha256(rows[1]['raw']).hexdigest() == derived['observed_sha256']
    first = deepcopy(new_frozen)
    service._refresh_still_frozen(new_frozen, 'new-attempt', 'owner', None)
    assert new_frozen == first
