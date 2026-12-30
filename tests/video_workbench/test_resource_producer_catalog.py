"""Resource producer catalog offers only admitted and ready producers."""
import pytest

from agent_service.contracts import ServiceError
from agent_service.profiles.video_python2d_contract import CAPABILITIES, default_limits, description
from video_workbench.resource_producer_catalog import admitted_resource_producers, with_image_producer


class Film:
    def __init__(self, *, ready=True, enabled=True):
        self.enabled = enabled
        self.ready = ready
        self.preflight = []

    def readiness(self):
        if not self.ready:
            raise ServiceError('film_not_ready', 503)

    def preflight_resources(self, owner):
        self.preflight.append(owner)
        if not self.ready:
            raise ServiceError('film_not_ready', 503)


def extra(identifier='python2d', *, admitted=True, fail=False):
    def provider(owner):
        if fail:
            raise ServiceError('producer_not_ready', 503)
        limits = default_limits()
        return dict(id=identifier, kind='animation', revision='python2d-1',
            admitted=admitted, capabilities=list(CAPABILITIES),
            description=description(limits), limits=limits)
    return provider


def test_default_catalog_keeps_manim_limits_and_checks_readiness():
    film = Film()
    rows = admitted_resource_producers(film, 'owner')
    assert [row['id'] for row in rows] == ['manim']
    assert rows[0]['limits'] == dict(max_frames=60, max_width=640, max_height=360,
        renderer='cairo', latex_available=False)
    assert film.preflight == ['owner']
    assert admitted_resource_producers(Film(ready=False), 'owner') == []
    assert admitted_resource_producers(Film(enabled=False), 'owner') == []
    assert admitted_resource_producers(None, 'owner') == []


def test_images_require_explicit_live_revision_and_current_shot_offer(monkeypatch):
    monkeypatch.delenv('VIDEO_IMAGE_MAX_IMAGES', raising=False)
    base = admitted_resource_producers(Film(), 'owner')
    shots = [dict(scene_segment_id='scene-a', segment_id='source-a', shot_id='shot-a')]
    assert with_image_producer(base, revision=None, shots=shots) == base
    assert with_image_producer(base, revision='model-1', shots=[]) == base
    enabled = with_image_producer(base, revision='model-1', shots=shots)
    assert base == enabled[:-1]
    image = enabled[-1]
    assert image['id'] == 'generated-image' and image['kind'] == 'image'
    assert image['revision'] == 'model-1' and image['limits'] == dict(max_jobs=16, shots=shots)
    monkeypatch.setenv('VIDEO_IMAGE_MAX_IMAGES', '7')
    assert with_image_producer(base, revision='model-1', shots=shots)[-1]['limits']['max_jobs'] == 7
    monkeypatch.setenv('VIDEO_IMAGE_MAX_IMAGES', '17')
    with pytest.raises(ServiceError, match='generated_image_budget_invalid'):
        with_image_producer(base, revision='model-1', shots=shots)
    assert 'static-png' in image['capabilities'] and 'reference-edit' in image['capabilities']
    shots[0]['shot_id'] = 'changed'
    assert image['limits']['shots'][0]['shot_id'] == 'shot-a'
    assert with_image_producer(enabled, revision=None, shots=shots) == base
    assert admitted_resource_producers(Film(), 'owner',
        extra_producers={'generated-image': lambda owner: image}) == base


@pytest.mark.parametrize('shot', [
    {}, dict(scene_segment_id='s', segment_id='source', shot_id='../other'),
    dict(scene_segment_id='s', segment_id='source', shot_id='a', start_frame=100)])
def test_images_reject_malformed_host_offer(shot):
    with pytest.raises(ServiceError):
        with_image_producer([], revision='model-1', shots=[shot])


def test_extra_admitted_producer_is_offered_with_manim():
    film = Film()
    rows = admitted_resource_producers(film, 'owner',
        extra_producers={'python2d': extra()})
    assert [row['id'] for row in rows] == ['manim', 'python2d']
    assert rows[1]['capabilities'] == ['python2d', 'transparent-png-sequence', 'local-frame-clock']
    assert rows[1]['limits']['backends'] == ['pillow', 'skia']
    assert rows[1]['admitted'] is True
    assert rows[0]['limits']['max_frames'] == 60


def test_unready_unadmitted_missing_and_invalid_producers_are_not_offered():
    film = Film()
    rows = admitted_resource_producers(film, 'owner', extra_producers={
        'python2d': extra(),
        'not-ready': extra('not_ready', fail=True),
        'missing': lambda owner: None,
        'unadmitted': extra('unadmitted', admitted=False),
    })
    assert rows and [row['id'] for row in rows] == ['manim', 'python2d']
    with pytest.raises(ServiceError, match='resource_producer_admission_id_mismatch'):
        admitted_resource_producers(film, 'owner',
            extra_producers={'python2d': extra('other')})
    with pytest.raises(ServiceError, match='resource_producer_admission_duplicate'):
        admitted_resource_producers(film, 'owner',
            extra_producers={'manim': extra('manim')})


def test_incomplete_python2d_placeholder_is_not_admitted():
    def incomplete(owner):
        return dict(extra()(owner), capabilities=['python2d', 'local-frame-clock'], limits=dict(max_frames=60))
    assert admitted_resource_producers(None, 'owner', extra_producers={'python2d': incomplete}) == []
