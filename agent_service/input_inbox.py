"""Host-owned, single-attempt input inbox for the existing capsule protocol.

Only bounded individual files cross the binary channel. The manifest is
metadata, and a complete inbox is not native execution or stop evidence.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
from uuid import uuid4

from .contracts import ExecutionEnvelope, ServiceError, canonical_bytes


@dataclass
class InboxUpload:
    index: int
    path: Path
    stream: object
    checksum: object
    size: int = 0


class InputInbox:
    """Methods are serialized by WorkerHost's guard; one upload at a time."""
    def __init__(self, control_dir):
        self.db = Path(control_dir) / 'input-inbox.sqlite'
        self.root = Path(control_dir) / 'input-inbox'
        self.envelope = None
        self.request_sha256 = None
        self.lease_expires_at = None
        self.active = None

    def initialize(self):
        if self.root.exists() or self.root.is_symlink():
            info = self.root.lstat()
            if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                    or getattr(info, 'st_file_attributes', 0) & 0x400
                    or os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
                raise RuntimeError('Unsafe input inbox')
        self.root.mkdir(mode=0o700, exist_ok=True)
        with closing(sqlite3.connect(self.db)) as con:
            with con:
                con.execute('CREATE TABLE IF NOT EXISTS manifest (id INTEGER PRIMARY KEY CHECK(id=1), '
                            'envelope TEXT NOT NULL, request_sha256 TEXT NOT NULL, lease_expires_at REAL NOT NULL)')
                con.execute('CREATE TABLE IF NOT EXISTS files (ordinal INTEGER PRIMARY KEY, size INTEGER NOT NULL)')
                row = con.execute('SELECT envelope,request_sha256,lease_expires_at FROM manifest WHERE id=1').fetchone()
        self.db.chmod(0o600)
        if row is not None:
            self.envelope = ExecutionEnvelope.model_validate_json(row[0])
            self.request_sha256, self.lease_expires_at = row[1:]
        return row is not None

    def bind(self, envelope):
        request_sha256 = envelope.request_sha256
        if self.envelope is not None:
            if self.request_sha256 != request_sha256:
                raise ServiceError('execution_conflict', 409)
            self.renew(envelope.attempt_id, envelope.fence, envelope.lease_expires_at)
        else:
            with closing(sqlite3.connect(self.db)) as con:
                with con:
                    con.execute('INSERT INTO manifest VALUES(1,?,?,?)',
                        (canonical_bytes(envelope.model_dump()).decode(), request_sha256, envelope.lease_expires_at))
            self.envelope, self.request_sha256 = envelope, request_sha256
            self.lease_expires_at = envelope.lease_expires_at
        return self.status(envelope.attempt_id)

    def matching(self, attempt_id):
        if self.envelope is None or self.envelope.attempt_id != attempt_id:
            raise ServiceError('staged_input_missing', 404)

    def status(self, attempt_id):
        self.matching(attempt_id)
        with closing(sqlite3.connect(self.db)) as con:
            rows = con.execute('SELECT ordinal FROM files ORDER BY ordinal').fetchall()
        received = [row[0] for row in rows]
        return dict(attempt_id=attempt_id, request_sha256=self.request_sha256,
                    received=received, complete=len(received) == len(self.envelope.inputs))

    def renew(self, attempt_id, fence, expires_at):
        self.matching(attempt_id)
        if fence != self.envelope.fence:
            raise ServiceError('worker_lease_rejected', 409)
        # A delayed exact retry cannot roll back a newer committed heartbeat.
        expires_at = max(expires_at, self.lease_expires_at)
        with closing(sqlite3.connect(self.db)) as con:
            with con:
                con.execute('UPDATE manifest SET lease_expires_at=? WHERE id=1', (expires_at,))
        self.lease_expires_at = expires_at

    def open(self, attempt_id, index):
        self.matching(attempt_id)
        if self.active is not None:
            raise ServiceError('staged_upload_in_progress', 409)
        if type(index) is not int or not 0 <= index < len(self.envelope.inputs):
            raise ServiceError('invalid_inputs', 422)
        path = self.root / ('upload-' + str(uuid4()) + '.tmp')
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        upload = InboxUpload(index, path, os.fdopen(descriptor, 'wb'), hashlib.sha256())
        self.active = upload
        return upload

    def write(self, upload, chunk):
        if self.active is not upload:
            raise ServiceError('staged_upload_missing', 409)
        expected = self.envelope.inputs[upload.index]
        upload.size += len(chunk)
        if upload.size > min(expected.size, self.envelope.max_input_bytes):
            raise ServiceError('input_size_limit', 413)
        upload.checksum.update(chunk)
        upload.stream.write(chunk)

    def finish(self, upload):
        if self.active is not upload:
            raise ServiceError('staged_upload_missing', 409)
        expected = self.envelope.inputs[upload.index]
        if upload.size != expected.size or upload.checksum.hexdigest() != expected.sha256:
            raise ServiceError('file_integrity_invalid', 422)
        upload.stream.flush()
        os.fsync(upload.stream.fileno())
        upload.stream.close()
        target = self.root / expected.input_id
        with closing(sqlite3.connect(self.db)) as con:
            old = con.execute('SELECT size FROM files WHERE ordinal=?', (upload.index,)).fetchone()
            if old is not None:
                info = target.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != expected.size
                        or getattr(info, 'st_file_attributes', 0) & 0x400):
                    raise ServiceError('unsafe_input_staging', 503)
                upload.path.unlink()
            else:
                # O_EXCL prevents replacing an unexplained file after a crash.
                # Such a capsule is quarantined on restart, never readmitted.
                if target.exists() or target.is_symlink():
                    raise ServiceError('staged_input_conflict', 409)
                os.replace(upload.path, target)
                target.chmod(0o400)
                with con:
                    con.execute('INSERT INTO files VALUES(?,?)', (upload.index, expected.size))
        self.active = None
        return dict(index=upload.index, sha256=expected.sha256, size=expected.size)

    def abort(self, upload):
        if self.active is upload:
            upload.stream.close()
            if upload.path.exists():
                upload.path.unlink()
            self.active = None

    def require_complete(self, envelope):
        self.matching(envelope.attempt_id)
        if self.request_sha256 != envelope.request_sha256 or self.active is not None:
            raise ServiceError('execution_conflict', 409)
        status = self.status(envelope.attempt_id)
        if not status['complete']:
            raise ServiceError('staged_inputs_incomplete', 409)
        for file in envelope.inputs:
            try:
                info = (self.root / file.input_id).lstat()
            except FileNotFoundError:
                raise ServiceError('staged_inputs_incomplete', 409) from None
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != file.size
                    or getattr(info, 'st_file_attributes', 0) & 0x400
                    or os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
                raise ServiceError('unsafe_input_staging', 503)

    def cleanup(self):
        """Remove only this private inbox. No native/usage proof is produced."""
        if self.active is not None:
            self.abort(self.active)
        if not self.root.exists():
            return
        info = self.root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & 0x400
                or os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
            raise ServiceError('unsafe_input_staging', 503)
        for target in self.root.iterdir():
            item = target.lstat()
            if (not stat.S_ISREG(item.st_mode) or item.st_nlink != 1
                    or getattr(item, 'st_file_attributes', 0) & 0x400
                    or os.name == 'posix' and item.st_uid != os.geteuid()):
                raise ServiceError('unsafe_input_staging', 503)
            if os.name == 'nt':
                target.chmod(0o600)
            target.unlink()
        self.root.rmdir()
