"""Disk snapshots preserve v1 identities and bound preparation/read memory."""
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
import tracemalloc
from uuid import uuid4

import pytest

from agent_service.animation_wikiskill_contract import make_snapshot, build_input, INPUT_NAME
from agent_service.contracts import ServiceError, canonical_bytes
from video_workbench import wikiskill_archive as module
from video_workbench.wikiskill_archive import WikiSkillArchive, ArchiveLimits, stream_snapshot_sha256


def record(key, text='original evidence'):
    return dict(record_id=key, kind='operation_result', content=dict(text=text))


def freeze(tmp_path, records=None, *, limits=None):
    archive = WikiSkillArchive(tmp_path / 'archive', limits=limits)
    rows = records if records is not None else [record('z'), record('a', '保留原件')]
    identity = str(uuid4())
    descriptor = archive.freeze('owner', iter(rows), snapshot_id=identity, captured_at=1000.)
    return archive, descriptor, rows


def test_constructor_does_not_create_or_initialize_any_store(tmp_path):
    root = tmp_path / 'not-created'
    WikiSkillArchive(root)
    assert not root.exists()
    limits = ArchiveLimits()
    assert limits.snapshot_bytes == 600 * 1024 * 1024
    assert limits.input_total_bytes == 664 * 1024 * 1024
    assert limits.record_bytes == 4 * 1024 * 1024
    assert limits.index_bytes == limits.manifest_bytes == 64 * 1024 * 1024
    assert limits.records == 65535


def test_unsorted_iterator_freezes_exact_v1_hash_and_all_original_records(tmp_path):
    archive, descriptor, rows = freeze(tmp_path)
    original = deepcopy(rows)
    expected = make_snapshot('owner', rows, snapshot_id=descriptor['snapshot']['id'], captured_at=1000.)
    assert rows == original
    assert 'records' not in descriptor and len(canonical_bytes(descriptor)) < 2048
    with archive.open('owner', expected['id'], expected_sha256=expected['sha256']) as snapshot:
        assert snapshot.header == {key: value for key, value in expected.items() if key != 'records'}
        assert list(snapshot.iter_records()) == expected['records']
        assert b''.join(snapshot.iter_snapshot_bytes()) == canonical_bytes(expected)
        assert descriptor['snapshot_bytes'] == len(canonical_bytes(expected))
        entries = list(snapshot.manifest_entries())
        assert entries == build_input(expected)['records']
        assert stream_snapshot_sha256(snapshot.header, (snapshot.read_record_bytes(e['record_id'])
                                                       for e in entries)) == expected['sha256']


def test_snapshot_identity_is_immutable_and_owner_scoped(tmp_path):
    archive, descriptor, rows = freeze(tmp_path)
    identity = descriptor['snapshot']['id']
    # Reconciliation may encounter source records in a different iteration order.
    assert archive.freeze('owner', reversed(rows), snapshot_id=identity, captured_at=1000.) == descriptor
    with pytest.raises(ServiceError, match='snapshot_changed'):
        archive.freeze('owner', [record('different')], snapshot_id=identity, captured_at=1000.)
    with pytest.raises(ServiceError) as forbidden:
        archive.open('other-owner', identity)
    assert forbidden.value.status == 404
    with pytest.raises(ServiceError, match='snapshot_changed'):
        archive.open('owner', identity, expected_sha256='a' * 64)
    with pytest.raises(ServiceError, match='descriptor_changed'):
        archive.open('owner', identity, expected_archive_sha256='a' * 64)
    with archive.open('owner', identity) as snapshot:
        copy = snapshot.header; copy['owner'] = 'forged'
        assert snapshot.header['owner'] == 'owner'
        assert list(snapshot.iter_records())[0]['record_id'] == 'a'


def test_pagination_and_delta_inputs_are_metadata_only_until_requested(tmp_path, monkeypatch):
    archive, descriptor, rows = freeze(tmp_path, [record(str(index).zfill(4)) for index in range(9)])
    expected = make_snapshot('owner', rows, snapshot_id=descriptor['snapshot']['id'], captured_at=1000.)
    with archive.open('owner', expected['id']) as snapshot:
        assert [r['record_id'] for r in snapshot.page(offset=3, limit=2)['records']] == ['0003', '0004']
        assert snapshot.page(offset=3, limit=2)['next_offset'] == 5
        assert snapshot.page(offset=8, limit=2)['next_offset'] is None
        assert snapshot.page(offset=100, limit=2)['records'] == []
        document = build_input(expected)
        chosen = deepcopy(document['records'][7]); chosen['file_name'] = 'records/000000.json'
        document['records'] = [chosen]
        reads = []; read = snapshot.read_record_bytes
        monkeypatch.setattr(snapshot, 'read_record_bytes', lambda key: (reads.append(key), read(key))[1])
        inputs = snapshot.input_files(document)
        assert isinstance(inputs, Mapping) and not isinstance(inputs, dict)
        assert reads == [] and list(inputs) == [INPUT_NAME, 'records/000000.json']
        assert inputs[INPUT_NAME] == canonical_bytes(document) and reads == []
        assert json.loads(inputs['records/000000.json'])['record_id'] == '0007'
        assert reads == ['0007']
        assert list(inputs.items())[1][1] == read('0007')
        assert reads == ['0007', '0007']  # No retained full-library byte dictionary.
        with pytest.raises(KeyError):
            inputs['records/../source.json']


@pytest.mark.parametrize('change', ['owner', 'snapshot', 'record', 'kind', 'sha256', 'bytes', 'path', 'duplicate'])
def test_inputs_reject_changed_binding_before_reading_sources(tmp_path, monkeypatch, change):
    archive, descriptor, rows = freeze(tmp_path)
    expected = make_snapshot('owner', rows, snapshot_id=descriptor['snapshot']['id'], captured_at=1000.)
    with archive.open('owner', expected['id']) as snapshot:
        doc = build_input(expected)
        if change == 'owner': doc['snapshot']['owner'] = 'other'
        elif change == 'snapshot': doc['snapshot']['sha256'] = 'f' * 64
        elif change == 'record': doc['records'][0]['record_id'] = 'unknown'
        elif change == 'kind': doc['records'][0]['kind'] = 'forged'
        elif change == 'sha256': doc['records'][0]['file_sha256'] = 'f' * 64
        elif change == 'bytes': doc['records'][0]['bytes'] += 1
        elif change == 'path': doc['records'][0]['file_name'] = '../source.json'
        else: doc['records'][1]['record_id'] = doc['records'][0]['record_id']
        monkeypatch.setattr(snapshot, 'read_record_bytes', lambda _: pytest.fail('input validation must be metadata only'))
        with pytest.raises(ServiceError):
            snapshot.input_files(doc)


def test_cancellation_and_prepare_errors_publish_no_snapshot_or_job(tmp_path):
    archive = WikiSkillArchive(tmp_path / 'archive'); identity = str(uuid4())
    class Cancelled(Exception):
        pass
    def records():
        yield record('first')
        raise Cancelled('explicit preparation cancellation')
    with pytest.raises(Cancelled):
        archive.freeze('owner', records(), snapshot_id=identity, captured_at=1000.)
    assert not archive._snapshot_path('owner', identity).exists()
    assert list((archive.root / 'preparing').iterdir()) == []
    assert not list(tmp_path.rglob('*jobs*'))
    # Already persisted evidence is a possible orphan CAS record, never deleted.
    assert any(path.is_file() for path in (archive.root / 'blobs').rglob('*'))
    identity2 = str(uuid4())
    with pytest.raises(Cancelled):
        archive.freeze('owner', [record('x')], snapshot_id=identity2,
                       check=lambda: (_ for _ in ()).throw(Cancelled()))
    assert not archive._snapshot_path('owner', identity2).exists()


@pytest.mark.parametrize('failure', ['duplicate', 'bad-sha', 'record-limit', 'record-size', 'index-size'])
def test_rejected_preparation_keeps_original_records_and_creates_no_descriptor(tmp_path, failure):
    rows = [record('a'), record('b')]; limits = ArchiveLimits()
    if failure == 'duplicate': rows = [record('a'), record('a')]
    elif failure == 'bad-sha': rows[0]['sha256'] = 'f' * 64
    elif failure == 'record-limit': limits = replace(limits, records=1)
    elif failure == 'record-size': limits = replace(limits, record_bytes=100)
    elif failure == 'index-size': limits = replace(limits, index_bytes=100)
    retained = deepcopy(rows); archive = WikiSkillArchive(tmp_path / 'archive', limits=limits)
    identity = str(uuid4())
    with pytest.raises(ServiceError):
        archive.freeze('owner', iter(rows), snapshot_id=identity, captured_at=1000.)
    assert rows == retained and not archive._snapshot_path('owner', identity).exists()


def test_complete_canonical_snapshot_boundary_includes_header_and_final_sha(tmp_path, monkeypatch):
    rows = [record('x', 'boundary')]; identity = str(uuid4())
    expected = make_snapshot('owner', rows, snapshot_id=identity, captured_at=1000.)
    boundary = len(canonical_bytes(expected))
    bad = WikiSkillArchive(tmp_path / 'too-small', limits=replace(ArchiveLimits(), snapshot_bytes=boundary-1))
    with pytest.raises(ServiceError, match='snapshot_too_large'):
        bad.freeze('owner', iter(rows), snapshot_id=identity, captured_at=1000.)
    good = WikiSkillArchive(tmp_path / 'exact', limits=replace(ArchiveLimits(), snapshot_bytes=boundary))
    assert good.freeze('owner', iter(rows), snapshot_id=identity, captured_at=1000.)['snapshot_bytes'] == boundary
    monkeypatch.setattr(module, 'MAX_SNAPSHOT_BYTES', boundary-1)
    with pytest.raises(ServiceError, match='snapshot_too_large'):
        stream_snapshot_sha256({k: v for k, v in expected.items() if k != 'records'},
                               (canonical_bytes(row) for row in expected['records']))


def test_blob_index_and_descriptor_tampering_are_detected(tmp_path):
    archive, descriptor, _ = freeze(tmp_path)
    identity = descriptor['snapshot']['id']
    with archive.open('owner', identity) as snapshot:
        entry = snapshot.record_entry('a'); blob = archive._blob(entry['file_sha256'])
        os.chmod(blob, 0o600); original = blob.read_bytes(); blob.write_bytes(original[:-1] + b'!')
        with pytest.raises(ServiceError, match='blob_changed'):
            snapshot.read_record('a')
        blob.write_bytes(original)
        index = archive._blob(descriptor['index']['sha256'])
        os.chmod(index, 0o600)
        with index.open('r+b') as stream:
            stream.seek(-1, os.SEEK_END); stream.write(b'!')
        with pytest.raises(ServiceError, match='index_changed'):
            snapshot.page()
    with pytest.raises(ServiceError, match='index_changed'):
        archive.open('owner', identity)
    path = archive._snapshot_path('owner', identity); os.chmod(path, 0o600)
    altered = json.loads(path.read_bytes()); altered['record_count'] += 1; path.write_bytes(canonical_bytes(altered))
    with pytest.raises(ServiceError, match='descriptor_changed'):
        archive.open('owner', identity)


def test_hardlinked_record_is_refused_without_dropping_original(tmp_path):
    archive, descriptor, _ = freeze(tmp_path)
    with archive.open('owner', descriptor['snapshot']['id']) as snapshot:
        entry = snapshot.record_entry('a'); path = archive._blob(entry['file_sha256'])
        linked = tmp_path / 'unexpected-hardlink'; os.link(path, linked)
        try:
            with pytest.raises(ServiceError, match='unsafe_path'):
                snapshot.read_record('a')
        finally:
            os.chmod(linked, 0o600); linked.unlink()
        assert snapshot.read_record('a')['record_id'] == 'a'


def test_symbolic_link_root_is_refused_before_any_archive_write(tmp_path):
    outside = tmp_path / 'outside'; outside.mkdir(); link = tmp_path / 'link'
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Symlink creation is unavailable on this host')
    with pytest.raises(ServiceError, match='unsafe_path'):
        WikiSkillArchive(link)
    assert list(outside.iterdir()) == []


def test_streaming_freeze_memory_does_not_scale_with_library_bytes(tmp_path):
    text = 'x' * 32768
    archive = WikiSkillArchive(tmp_path / 'archive')
    tracemalloc.start()
    try:
        descriptor = archive.freeze('owner', (record(str(i).zfill(4), text) for i in range(192)), captured_at=1000.)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert descriptor['record_bytes'] > 6 * 1024 * 1024
    assert peak < 3 * 1024 * 1024
    with archive.open('owner', descriptor['snapshot']['id']) as snapshot:
        assert snapshot.page(offset=191, limit=2)['next_offset'] is None
        assert snapshot.read_record('0191')['content']['text'] == text


def test_lazy_input_total_budget_and_caller_mutation_are_independent(tmp_path):
    archive, descriptor, rows = freeze(tmp_path)
    expected = make_snapshot('owner', rows, snapshot_id=descriptor['snapshot']['id'], captured_at=1000.)
    with archive.open('owner', expected['id']) as snapshot:
        document = build_input(expected); saved = canonical_bytes(document)
        inputs = snapshot.input_files(document)
        document['records'][0]['bytes'] = 1; document['snapshot']['owner'] = 'changed'
        assert inputs[INPUT_NAME] == saved
        assert json.loads(inputs['records/000000.json'])['record_id'] == 'a'
        archive.limits = replace(archive.limits, input_total_bytes=len(saved))
        with pytest.raises(ServiceError, match='inputs_too_large'):
            snapshot.input_files(build_input(expected))


def test_final_cancellation_after_all_cas_files_still_publishes_no_descriptor(tmp_path):
    archive = WikiSkillArchive(tmp_path / 'archive'); identity = str(uuid4())
    class Cancelled(Exception):
        pass
    def check():
        files = list((archive.root / 'blobs').glob('*/*')) if (archive.root / 'blobs').exists() else []
        if len(files) >= 3 and all(not path.name.startswith('.prepare-') for path in files):
            raise Cancelled()
    with pytest.raises(Cancelled):
        archive.freeze('owner', [record('a'), record('b')], snapshot_id=identity, captured_at=1000., check=check)
    assert not archive._snapshot_path('owner', identity).exists()
