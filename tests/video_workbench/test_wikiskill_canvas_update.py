"""Host-only Canvas publication preserves the exact prior publication."""
from pathlib import Path
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from video_workbench.animation_wikiskill_coordinator import WikiSkillCoordinator
from video_workbench.animation_wikiskill_store import AnimationWikiSkillStore
from video_workbench.ink_landscape_knowledge import _source_records, capture_ink_landscape_records
from video_workbench.ink_landscape_library import descriptor, LEGACY_REVISION
from video_workbench.wikiskill_canvas_update import update
from test_animation_wikiskill import Gateway, finish, records


class OriginalCompiler(Gateway):
    def collect(self, job_id, checksum, document):
        result = super().collect(job_id, checksum, document)
        ids = result['index'][0]['source_record_ids']
        result['index'][0]['source_record_ids'] = [key for key in ids if not key.startswith('drawing-library:')]
        result['exclusions'] = [dict(record_id=key, reason='unused') for key in ids if key.startswith('drawing-library:')]
        return result


def _baseline(tmp_path, compiler=OriginalCompiler):
    store = AnimationWikiSkillStore(tmp_path / 'releases.sqlite3', clock=lambda: 1000.)
    gateway = compiler()
    old = _source_records(descriptor(LEGACY_REVISION), {'SKILL.md': 'Legacy reference.'})
    coordinator = WikiSkillCoordinator(store, gateway, lambda _: records() + old, clock=lambda: 1000.)
    job = coordinator.start('publisher', dict(request_id=str(uuid4())))
    assert finish((store, gateway, coordinator, []), job)['state'] == 'published'
    return store, coordinator, store.active('publisher')


def test_canvas_update_preview_release_rollback_and_next_delta(tmp_path):
    store, coordinator, base = _baseline(tmp_path)
    args = store.path, base['id'], base['sha256']
    files = set(Path(tmp_path).rglob('*'))
    preview = update(*args)
    assert preview['applied'] is False and set(Path(tmp_path).rglob('*')) == files
    assert store.active('publisher') == base
    receipt = update(*args, apply=True)
    assert receipt['package_sha256'] == preview['package_sha256']
    active = store.active('publisher')
    assert active['id'] == receipt['release_id'] and active['sequence'] == base['sequence'] + 1
    assert active['packages'][:-2] == base['packages'] and active['index'][:-2] == base['index']
    assert store.get_release('publisher', base['id']) == base
    job = store.catalogue('publisher')['jobs'][0]
    assert job['id'] == active['job_id'] and job['state'] == 'published'
    assert job['compilation_mode'] == 'canvas_library_only' and job['no_model_request']
    assert not job['submission_attempted'] and job['job_id'] is None and job['remote_receipt'] is None
    with pytest.raises(ServiceError, match='base_changed'):
        update(*args, apply=True)
    coordinator.capture = lambda _: records() + capture_ink_landscape_records() + [
        dict(record_id='new-work', kind='brief', content=dict(goal='still pending'))]
    pending = coordinator.start('publisher', dict(request_id=str(uuid4())))
    assert pending['compilation_mode'] == 'incremental'
    assert pending['compilation_summary']['added'] == 1
    assert pending['compilation_summary']['removed'] == pending['compilation_summary']['changed'] == 0
    store.activate('publisher', dict(request_id=str(uuid4()), release_id=base['id']))
    assert store.active('publisher') == base


def test_canvas_update_refuses_used_documents_or_competing_job(tmp_path):
    store, _, base = _baseline(tmp_path / 'used', Gateway)
    with pytest.raises(ServiceError, match='requires_compilation'):
        update(store.path, base['id'], base['sha256'], apply=True)
    assert store.active('publisher') == base
    store, coordinator, base = _baseline(tmp_path / 'busy')
    coordinator.start('publisher', dict(request_id=str(uuid4()), mode='full'))
    with pytest.raises(ServiceError, match='publication_in_progress'):
        update(store.path, base['id'], base['sha256'], apply=True)
    assert store.active('publisher') == base
