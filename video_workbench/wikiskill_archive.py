"""Immutable, owner-bound WikiSkill records with bounded per-record memory.

The SQLite index contains metadata only. Canonical record bytes and the closed
index are content-addressed files; publication happens after the full snapshot
has been checked. This module creates no compilation jobs or existing Stores.
"""
from collections.abc import Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import time
from uuid import uuid4

from agent_service.animation_wikiskill_contract import INPUT_NAME, SNAPSHOT_SCHEMA, identity, uuid_identity
from agent_service.contracts import ServiceError, canonical_bytes, digest


ARCHIVE_SCHEMA = 'video.animation-wikiskill-record-archive.v1'
MAX_RECORD_BYTES = 4 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 600 * 1024 * 1024
MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_INPUT_TOTAL_BYTES = MAX_SNAPSHOT_BYTES + MAX_MANIFEST_BYTES
MAX_RECORDS = 65535
CHUNK_BYTES = 64 * 1024


def require(ok, code='animation_wikiskill_archive_invalid', status=422):
    if not ok:
        raise ServiceError(code, status)


def _sha(value):
    return type(value) is str and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _bytes(value):
    try:
        return canonical_bytes(value)
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        raise ServiceError('animation_wikiskill_json_invalid', 422) from None


def _ordinary(path, *, missing=False):
    """Reject symlinks/junctions and multiply linked immutable files."""
    path = Path(path)
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if missing:
                continue
            raise ServiceError('animation_wikiskill_archive_not_found', 404) from None
        require(not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400,
                'animation_wikiskill_archive_unsafe_path', 409)
        if part == path and stat.S_ISREG(info.st_mode):
            require(info.st_nlink == 1, 'animation_wikiskill_archive_unsafe_path', 409)
    return path


@contextmanager
def _reader(path, maximum):
    _ordinary(path)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= maximum,
                'animation_wikiskill_archive_file_invalid', 409)
        with os.fdopen(descriptor, 'rb', closefd=False) as stream:
            yield stream, info
    finally:
        os.close(descriptor)


def _file_hash(path, maximum, check=lambda: None):
    result = hashlib.sha256(); size = 0
    with _reader(path, maximum) as (stream, _):
        while raw := stream.read(CHUNK_BYTES):
            check(); result.update(raw); size += len(raw)
    return result.hexdigest(), size


def _read(path, maximum):
    with _reader(path, maximum) as (stream, _):
        return stream.read(maximum + 1)


def _fingerprint(path):
    info = _ordinary(path).stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _sync_directory(path):
    if os.name != 'posix':
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _prefix(header):
    # This is the exact sort_keys=True canonical order of the existing v1.
    return (b'{"captured_at":' + _bytes(header['captured_at']) + b',"id":' + _bytes(header['id'])
            + b',"owner":' + _bytes(header['owner']) + b',"records":[')


def _suffix(header, *, include_sha):
    return (b'],"schema":' + _bytes(SNAPSHOT_SCHEMA)
            + (b',"sha256":' + _bytes(header['sha256']) if include_sha else b'') + b'}')


def stream_snapshot_sha256(header, record_bytes_iterable):
    """Hash ordered canonical records exactly as v1, without collecting them.

    The caller validates record contents/order against its manifest. The full
    canonical snapshot, including its final SHA field, remains bounded.
    """
    require(type(header) is dict and {'schema', 'id', 'owner', 'captured_at'} <= set(header)
            <= {'schema', 'id', 'owner', 'captured_at', 'sha256'} and header['schema'] == SNAPSHOT_SCHEMA)
    identity(header['owner']); uuid_identity(header['id'])
    require(type(header['captured_at']) in (int, float) and math.isfinite(header['captured_at'])
            and header['captured_at'] > 0)
    output = hashlib.sha256(); prefix = _prefix(header); output.update(prefix)
    count = total = 0
    overhead = len(prefix) + len(_suffix(dict(header, sha256='0'*64), include_sha=True))
    for raw in record_bytes_iterable:
        require(type(raw) is bytes and 0 < len(raw) <= MAX_RECORD_BYTES,
                'animation_wikiskill_record_too_large', 413)
        count += 1; total += len(raw)
        require(count <= MAX_RECORDS, 'animation_wikiskill_snapshot_record_limit', 413)
        require(overhead + total + count - 1 <= MAX_SNAPSHOT_BYTES,
                'animation_wikiskill_snapshot_too_large', 413)
        if count > 1:
            output.update(b',')
        output.update(raw)
    require(count > 0, 'animation_wikiskill_snapshot_record_limit')
    output.update(_suffix(header, include_sha=False))
    return output.hexdigest()


def _bound_content(value, maximum):
    # Reject already-parsed oversized strings/containers before dumps() could
    # allocate a huge temporary serialization. The exact canonical cap follows.
    minimum = 0; ancestors = set()
    def walk(item):
        nonlocal minimum
        minimum += len(item) if type(item) is str else 1
        require(minimum <= maximum, 'animation_wikiskill_record_too_large', 413)
        if isinstance(item, (dict, list, tuple)):
            require(id(item) not in ancestors, 'animation_wikiskill_json_invalid')
            ancestors.add(id(item))
            try:
                for key in item:
                    if type(item) is dict:
                        walk(key); walk(item[key])
                    else:
                        walk(key)
            finally:
                ancestors.remove(id(item))
    try:
        walk(value)
    except RecursionError:
        raise ServiceError('animation_wikiskill_json_invalid', 422) from None


@dataclass(frozen=True)
class ArchiveLimits:
    record_bytes: int = MAX_RECORD_BYTES
    snapshot_bytes: int = MAX_SNAPSHOT_BYTES
    index_bytes: int = MAX_INDEX_BYTES
    manifest_bytes: int = MAX_MANIFEST_BYTES
    input_total_bytes: int = MAX_INPUT_TOTAL_BYTES
    records: int = MAX_RECORDS

    def __post_init__(self):
        require(all(type(value) is int and value > 0 for value in vars(self).values()))


class WikiSkillArchive:
    def __init__(self, root, *, limits=None):
        self.root = Path(root).absolute()
        self.limits = limits or ArchiveLimits()
        require(isinstance(self.limits, ArchiveLimits))
        # Reads/construction do not initialize or migrate a database.
        _ordinary(self.root, missing=True)

    def _directory(self, path):
        _ordinary(path, missing=True)
        path.mkdir(parents=True, exist_ok=True)
        return _ordinary(path)

    def _blob(self, sha):
        require(_sha(sha))
        return self.root / 'blobs' / sha[:2] / sha[2:]

    def _snapshot_path(self, owner, snapshot_id):
        identity(owner); uuid_identity(snapshot_id)
        return self.root / 'snapshots' / hashlib.sha256(owner.encode()).hexdigest() / (snapshot_id + '.json')

    def _put_file(self, source, checksum, size, check):
        target = self._blob(checksum)
        self._directory(target.parent)
        if target.exists():
            require(_file_hash(target, size, check) == (checksum, size),
                    'animation_wikiskill_archive_blob_changed', 409)
            return
        fd, temporary = tempfile.mkstemp(prefix='.prepare-', dir=target.parent)
        try:
            with os.fdopen(fd, 'wb') as output, _reader(source, size) as (input_stream, _):
                while chunk := input_stream.read(CHUNK_BYTES):
                    check(); output.write(chunk)
                output.flush(); os.fsync(output.fileno())
            require(_file_hash(Path(temporary), size, check) == (checksum, size),
                    'animation_wikiskill_archive_blob_changed', 409)
            try:
                os.link(temporary, target)
            except FileExistsError:
                require(_file_hash(target, size, check) == (checksum, size),
                        'animation_wikiskill_archive_blob_changed', 409)
            # Unlink the preparation hardlink before setting Windows readonly.
            os.unlink(temporary)
            os.chmod(target, 0o400)
            _sync_directory(target.parent)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _put_record(self, raw, work, check):
        path = work / 'record.json'; path.write_bytes(raw)
        checksum = hashlib.sha256(raw).hexdigest()
        self._put_file(path, checksum, len(raw), check)
        return checksum

    def freeze(self, owner, records, *, snapshot_id=None, captured_at=None, check=None):
        """Consume an iterable once; publish no descriptor on failure/cancel.

        ``check`` raises on cancellation/deadline. Unreferenced immutable CAS
        blobs may remain after preparation fails; original records are never
        removed and no job is created by this component.
        """
        identity(owner); snapshot_id = str(uuid4()) if snapshot_id is None else uuid_identity(snapshot_id)
        captured_at = time.time() if captured_at is None else captured_at
        require(type(captured_at) in (int, float) and math.isfinite(captured_at) and captured_at > 0)
        check = check or (lambda: None); require(callable(check)); check()
        header = dict(schema=SNAPSHOT_SCHEMA, id=snapshot_id, owner=owner, captured_at=captured_at)
        self._directory(self.root / 'preparing')
        with tempfile.TemporaryDirectory(prefix='snapshot-', dir=self.root / 'preparing') as directory:
            work = Path(directory); index = work / 'index.sqlite3'
            db = sqlite3.connect(index)
            count = total = 0
            try:
                db.execute('PRAGMA journal_mode=DELETE')
                db.execute('CREATE TABLE records(record_id TEXT PRIMARY KEY COLLATE BINARY, kind TEXT NOT NULL, '
                           'sha256 TEXT NOT NULL, file_sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, ordinal INTEGER)')
                db.execute('CREATE TABLE metadata(document TEXT NOT NULL)')
                for source in records:
                    check(); count += 1
                    require(count <= self.limits.records, 'animation_wikiskill_snapshot_record_limit', 413)
                    require(type(source) is dict and {'record_id', 'kind', 'content'} <= set(source)
                            <= {'record_id', 'kind', 'content', 'sha256'})
                    record_id, kind = identity(source['record_id']), identity(source['kind'])
                    require(type(source['content']) is dict, 'animation_wikiskill_record_content_invalid')
                    # Freeze just one parsed record, not a copy of the library.
                    _bound_content(source['content'], self.limits.record_bytes)
                    content_raw = _bytes(source['content'])
                    content_sha = hashlib.sha256(content_raw).hexdigest()
                    require(source.get('sha256', content_sha) == content_sha,
                            'animation_wikiskill_record_changed', 409)
                    row = dict(record_id=record_id, kind=kind, content=json.loads(content_raw), sha256=content_sha)
                    del content_raw
                    raw = _bytes(row)
                    require(len(raw) <= self.limits.record_bytes, 'animation_wikiskill_record_too_large', 413)
                    total += len(raw)
                    minimum_size = len(_prefix(header)) + total + count - 1 + len(_suffix(dict(header, sha256='0'*64), include_sha=True))
                    require(minimum_size <= self.limits.snapshot_bytes, 'animation_wikiskill_snapshot_too_large', 413)
                    file_sha = self._put_record(raw, work, check)
                    try:
                        db.execute('INSERT INTO records VALUES (?,?,?,?,?,NULL)',
                                   (record_id, kind, content_sha, file_sha, len(raw)))
                    except sqlite3.IntegrityError:
                        raise ServiceError('animation_wikiskill_duplicate_record', 409) from None
                require(count > 0, 'animation_wikiskill_snapshot_record_limit')
                snapshot_digest = hashlib.sha256(); snapshot_digest.update(_prefix(header))
                for ordinal, (record_id, file_sha, size) in enumerate(db.execute(
                        'SELECT record_id,file_sha256,bytes FROM records ORDER BY record_id COLLATE BINARY')):
                    check()
                    db.execute('UPDATE records SET ordinal=? WHERE record_id=?', (ordinal, record_id))
                    if ordinal:
                        snapshot_digest.update(b',')
                    raw = self._read_blob(file_sha, size)
                    snapshot_digest.update(raw)
                snapshot_digest.update(_suffix(header, include_sha=False))
                header['sha256'] = snapshot_digest.hexdigest()
                snapshot_bytes = len(_prefix(header)) + total + count - 1 + len(_suffix(header, include_sha=True))
                db.execute('CREATE UNIQUE INDEX records_ordinal ON records(ordinal)')
                db.execute('INSERT INTO metadata VALUES (?)', (_bytes(header).decode(),))
                db.commit()
            finally:
                db.close()
            index_sha, index_bytes = _file_hash(index, self.limits.index_bytes, check)
            self._put_file(index, index_sha, index_bytes, check)
            descriptor = dict(schema=ARCHIVE_SCHEMA, snapshot=header,
                index=dict(sha256=index_sha, bytes=index_bytes), record_count=count,
                record_bytes=total, snapshot_bytes=snapshot_bytes)
            descriptor['sha256'] = digest(descriptor)
            check()
            target = self._snapshot_path(owner, snapshot_id); self._directory(target.parent)
            raw = _bytes(descriptor); temporary = work / 'descriptor.json'
            with temporary.open('wb') as stream:
                stream.write(raw); stream.flush(); os.fsync(stream.fileno())
            check()
            try:
                os.link(temporary, target)
            except FileExistsError:
                with self.open(owner, snapshot_id) as existing:
                    require(existing.header == header, 'animation_wikiskill_snapshot_changed', 409)
                    return existing.descriptor
            temporary.unlink(); os.chmod(target, 0o400); _sync_directory(target.parent)
            return deepcopy(descriptor)

    def _read_blob(self, checksum, size):
        require(_sha(checksum) and type(size) is int and 0 < size <= self.limits.record_bytes)
        raw = _read(self._blob(checksum), size)
        require(len(raw) == size and hashlib.sha256(raw).hexdigest() == checksum,
                'animation_wikiskill_archive_blob_changed', 409)
        return raw

    def open(self, owner, snapshot_id, *, expected_sha256=None, expected_archive_sha256=None):
        """Bind the logical v1 snapshot SHA, not the descriptor's own SHA."""
        path = self._snapshot_path(owner, snapshot_id)
        value = json.loads(_read(path, 64 * 1024))
        require(type(value) is dict and set(value) == {'schema', 'snapshot', 'index', 'record_count',
                'record_bytes', 'snapshot_bytes', 'sha256'} and value['schema'] == ARCHIVE_SCHEMA)
        require(_sha(value['sha256']) and digest({k: v for k, v in value.items() if k != 'sha256'}) == value['sha256'],
                'animation_wikiskill_archive_descriptor_changed', 409)
        require(expected_archive_sha256 is None or expected_archive_sha256 == value['sha256'],
                'animation_wikiskill_archive_descriptor_changed', 409)
        header = value['snapshot']
        require(type(header) is dict and set(header) == {'schema', 'id', 'owner', 'captured_at', 'sha256'}
                and header['schema'] == SNAPSHOT_SCHEMA and header['owner'] == owner and header['id'] == snapshot_id
                and _sha(header['sha256']), 'animation_wikiskill_archive_binding_changed', 409)
        require(expected_sha256 is None or expected_sha256 == header['sha256'],
                'animation_wikiskill_snapshot_changed', 409)
        require(type(value['record_count']) is int and 1 <= value['record_count'] <= self.limits.records
                and type(value['record_bytes']) is int and value['record_bytes'] > 0
                and type(value['snapshot_bytes']) is int and 0 < value['snapshot_bytes'] <= self.limits.snapshot_bytes)
        index = value['index']
        require(type(index) is dict and set(index) == {'sha256', 'bytes'} and _sha(index['sha256'])
                and type(index['bytes']) is int and 0 < index['bytes'] <= self.limits.index_bytes)
        require(_file_hash(self._blob(index['sha256']), self.limits.index_bytes) == (index['sha256'], index['bytes']),
                'animation_wikiskill_archive_index_changed', 409)
        return ArchiveSnapshot(self, value)


class ArchiveSnapshot:
    def __init__(self, archive, descriptor):
        self.archive = archive; self._descriptor = deepcopy(descriptor)
        self._path = archive._blob(descriptor['index']['sha256']); self._identity = _fingerprint(self._path)
        self._guard = threading.RLock()
        self._db = sqlite3.connect(self._path.as_uri() + '?mode=ro&immutable=1', uri=True, check_same_thread=False)
        self._db.execute('PRAGMA query_only=ON')
        try:
            saved = self._db.execute('SELECT document FROM metadata').fetchall()
            totals = self._db.execute('SELECT COUNT(*),SUM(bytes),MIN(ordinal),MAX(ordinal) FROM records').fetchone()
            require(len(saved) == 1 and json.loads(saved[0][0]) == self.header
                    and totals == (descriptor['record_count'], descriptor['record_bytes'], 0, descriptor['record_count']-1),
                    'animation_wikiskill_archive_index_changed', 409)
        except BaseException:
            self._db.close(); raise

    @property
    def header(self):
        return deepcopy(self._descriptor['snapshot'])

    @property
    def descriptor(self):
        return deepcopy(self._descriptor)

    def close(self):
        with self._guard:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _query(self, sql, params=()):
        with self._guard:
            require(_fingerprint(self._path) == self._identity, 'animation_wikiskill_archive_index_changed', 409)
            return self._db.execute(sql, params).fetchall()

    @staticmethod
    def _entry(row):
        record_id, kind, sha, file_sha, size, ordinal = row
        return dict(record_id=record_id, kind=kind, sha256=sha, file_name=f'records/{ordinal:06d}.json',
                    file_sha256=file_sha, bytes=size)

    def manifest_entries(self):
        offset = 0
        while True:
            page = self.page(offset=offset, limit=256)
            yield from page['records']
            if page['next_offset'] is None:
                return
            offset = page['next_offset']

    def page(self, *, offset=0, limit=128):
        require(type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 1024)
        rows = self._query('SELECT * FROM records WHERE ordinal>=? ORDER BY ordinal LIMIT ?', (offset, limit))
        count = self._descriptor['record_count']; next_offset = offset + len(rows)
        return dict(records=[self._entry(row) for row in rows], total=count,
                    next_offset=next_offset if rows and next_offset < count else None)

    def record_entry(self, record_id):
        identity(record_id)
        rows = self._query('SELECT * FROM records WHERE record_id=?', (record_id,))
        require(len(rows) == 1, 'animation_wikiskill_archive_record_not_found', 404)
        return self._entry(rows[0])

    def read_record_bytes(self, record_id):
        entry = self.record_entry(record_id)
        raw = self.archive._read_blob(entry['file_sha256'], entry['bytes'])
        value = json.loads(raw)
        require(_bytes(value) == raw and set(value) == {'record_id', 'kind', 'sha256', 'content'}
                and all(value.get(key) == entry[key] for key in ('record_id', 'kind', 'sha256'))
                and type(value.get('content')) is dict and digest(value['content']) == entry['sha256'],
                'animation_wikiskill_record_changed', 409)
        return raw

    def read_record(self, record_id):
        return json.loads(self.read_record_bytes(record_id))

    def iter_records(self, record_ids=None):
        selected = (entry['record_id'] for entry in self.manifest_entries()) if record_ids is None else record_ids
        for record_id in selected:
            yield self.read_record(record_id)

    def iter_snapshot_bytes(self):
        yield _prefix(self.header)
        for index, entry in enumerate(self.manifest_entries()):
            if index:
                yield b','
            yield self.read_record_bytes(entry['record_id'])
        yield _suffix(self.header, include_sha=True)

    def input_files(self, document):
        return ArchiveInputFiles(self, document)


class ArchiveInputFiles(Mapping):
    """Each record is read and verified only when that input is requested."""
    def __init__(self, snapshot, document):
        require(type(document) is dict and document.get('snapshot') == snapshot.header
                and type(document.get('records')) is list and bool(document['records']),
                'animation_wikiskill_input_binding_mismatch', 409)
        self.snapshot = snapshot; self._document = _bytes(document)
        limits = snapshot.archive.limits
        require(len(self._document) <= limits.manifest_bytes, 'animation_wikiskill_manifest_too_large', 413)
        self._entries = {}; seen = set(); total = len(self._document)
        for ordinal, entry in enumerate(document['records']):
            require(type(entry) is dict and set(entry) == {'record_id', 'kind', 'sha256', 'file_name', 'file_sha256', 'bytes'}
                    and entry['file_name'] == f'records/{ordinal:06d}.json'
                    and entry['record_id'] not in seen, 'animation_wikiskill_input_binding_mismatch', 409)
            actual = snapshot.record_entry(entry['record_id'])
            require(all(entry[key] == actual[key] for key in ('record_id', 'kind', 'sha256', 'file_sha256', 'bytes')),
                    'animation_wikiskill_input_binding_mismatch', 409)
            self._entries[entry['file_name']] = dict(entry); seen.add(entry['record_id']); total += entry['bytes']
        require(total <= limits.input_total_bytes, 'animation_wikiskill_inputs_too_large', 413)

    def __len__(self):
        return len(self._entries) + 1

    def __iter__(self):
        yield INPUT_NAME
        yield from self._entries

    def __getitem__(self, key):
        if key == INPUT_NAME:
            return self._document
        try:
            entry = self._entries[key]
        except KeyError:
            raise KeyError(key) from None
        raw = self.snapshot.read_record_bytes(entry['record_id'])
        require(len(raw) == entry['bytes'] and hashlib.sha256(raw).hexdigest() == entry['file_sha256'],
                'animation_wikiskill_input_binding_mismatch', 409)
        return raw
