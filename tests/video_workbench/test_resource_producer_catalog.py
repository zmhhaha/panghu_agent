"""Resource producer catalog offers only admitted and ready producers."""
import pytest

from agent_service.contracts import ServiceError
from video_workbench.resource_producer_catalog import admitted_resource_producers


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
        return dict(id=identifier, kind='animation', revision='python2d-1',
            admitted=admitted, capabilities=['python2d', 'local-frame-clock'],
            description='Admitted Python2D producer', limits=dict(max_frames=60))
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


def test_extra_admitted_producer_is_offered_with_manim():
    film = Film()
    rows = admitted_resource_producers(film, 'owner',
        extra_producers={'python2d': extra()})
    assert [row['id'] for row in rows] == ['manim', 'python2d']
    assert rows[1]['capabilities'] == ['python2d', 'local-frame-clock']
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
