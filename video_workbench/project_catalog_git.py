"""Read and update only the project summaries on the production workspace's main branch."""

import io
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_service.contracts import ServiceError
from .production_workspace_git import _COMMIT, _REF


MAX_PROJECTS = 4096
MAX_PROJECT_BYTES = 256 * 1024
MAX_CATALOG_BYTES = 16 * 1024 * 1024
_ID = re.compile(rb'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def _validate(project_id, raw):
    if type(project_id) is not str or not _ID.fullmatch(project_id.encode('ascii', errors='replace')):
        raise ServiceError('project_catalog_path_invalid', 422)
    if type(raw) is not bytes or not raw:
        raise ServiceError('project_catalog_document_invalid', 422)
    if len(raw) > MAX_PROJECT_BYTES:
        raise ServiceError('project_catalog_too_large', 413)
    try:
        document = json.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        raise ServiceError('project_catalog_document_invalid', 422) from None
    if type(document) is not dict:
        raise ServiceError('project_catalog_document_invalid', 422)


def _read(git, root, known_head=None):
    git._initialize(root)
    tip = git._git(root, 'ls-remote', '--exit-code', '--', git.remote, _REF, allowed=(0, 2))
    if tip.returncode == 2:
        return None, {}
    if known_head and tip.stdout.split() == [known_head.encode('ascii'), _REF.encode()]:
        return known_head, None
    git._git(root, 'fetch', '--depth=1', '--no-tags', '--', git.remote, _REF)
    head = git._git(root, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}').stdout.strip().decode('ascii')

    # Include directory modes: replacing a symlink or a tree with a blob can
    # otherwise silently discard an unrelated subtree during update-index.
    listing = git._git(root, 'ls-tree', '-r', '-t', '-l', '-z', head, '--', 'projects').stdout
    entries = {}
    total = 0
    for entry in listing.split(b'\0'):
        if not entry:
            continue
        metadata, path = entry.split(b'\t', 1)
        parts = path.split(b'/', 3)
        mode, kind, identity, size = metadata.split()
        if len(parts) == 1 or (len(parts) == 2 and _ID.fullmatch(parts[1])):
            if mode != b'040000' or kind != b'tree':
                raise ServiceError('project_catalog_path_invalid', 409)
        if len(parts) != 3 or parts[2].lower() != b'project.json':
            continue
        if (not _ID.fullmatch(parts[1]) or parts[2] != b'project.json' or mode != b'100644'
                or kind != b'blob' or not _COMMIT.fullmatch(identity) or parts[1] in entries):
            raise ServiceError('project_catalog_path_invalid', 409)
        total += int(size)
        if len(entries) >= MAX_PROJECTS or int(size) > MAX_PROJECT_BYTES or total > MAX_CATALOG_BYTES:
            raise ServiceError('project_catalog_too_large', 413)
        entries[parts[1]] = (identity, int(size))

    docs = {}
    if entries:
        request = b''.join(identity + b'\n' for identity, _ in entries.values())
        blobs = io.BytesIO(git._git(root, 'cat-file', '--batch', data=request).stdout)
        for name, (identity, size) in entries.items():
            header = blobs.readline().split()
            raw = blobs.read(size)
            if (header != [identity, b'blob', str(size).encode()] or len(raw) != size or blobs.read(1) != b'\n'):
                raise ServiceError('project_catalog_blob_invalid', 409)
            project_id = name.decode('ascii')
            _validate(project_id, raw)
            docs[project_id] = raw
    return head, docs


def read_catalog(git, *, known_head=None):
    """Return (main, summaries), or (known_head, None) when the tip hasn't changed."""
    with TemporaryDirectory(prefix='video-catalog-') as root:
        return _read(git, root, known_head)


def sync_catalog(git, decide):
    """Apply one set of upserts; a concurrent writer requires a fresh decision."""
    with TemporaryDirectory(prefix='video-catalog-') as root:
        head, docs = _read(git, root)
        updates = decide(docs.copy())
        if type(updates) is not dict:
            raise ServiceError('project_catalog_document_invalid', 422)
        if len(updates) > MAX_PROJECTS:
            raise ServiceError('project_catalog_too_large', 413)
        changed = {}
        for project_id, raw in updates.items():
            _validate(project_id, raw)
            if docs.get(project_id) != raw:
                changed[project_id] = raw
        if not changed:
            return head, docs
        docs.update(changed)
        if len(docs) > MAX_PROJECTS or sum(map(len, docs.values())) > MAX_CATALOG_BYTES:
            raise ServiceError('project_catalog_too_large', 413)

        # Hash all summaries in one process without checkout, filters or paths
        # supplied by the repository. Only validated UUIDs name temporary files.
        for project_id, raw in changed.items():
            Path(root, project_id).write_bytes(raw)
        paths = ''.join(name + '\n' for name in changed).encode('ascii')
        hashes = git._git(root, 'hash-object', '-w', '--no-filters', '--stdin-paths', data=paths).stdout.splitlines()
        if len(hashes) != len(changed) or not all(_COMMIT.fullmatch(identity) for identity in hashes):
            raise ServiceError('production_workspace_git_failed', 503)
        git._git(root, 'read-tree', head or '--empty')
        targets = [f'projects/{name}/project.json'.encode('ascii') for name in changed]
        index = b''.join(b'100644 ' + identity + b'\t' + path + b'\0' for path, identity in zip(targets, hashes))
        git._git(root, 'update-index', '-z', '--index-info', data=index)
        tree = git._git(root, 'write-tree').stdout.strip().decode('ascii')
        if head:
            diff = git._git(root, 'diff-tree', '-r', '--no-renames', '--name-only', '-z', head, tree).stdout
            if sorted(diff.rstrip(b'\0').split(b'\0')) != sorted(targets):
                raise ServiceError('project_catalog_path_invalid', 409)

        # The expected tip is also the *only* parent, so a successful lease
        # always fast-forwards main (or creates it only if it was absent).
        parents = ['-p', head] if head else []
        commit = git._git(root, 'commit-tree', tree, *parents, '-m', 'Update project catalog').stdout.strip().decode()
        result = git._git(root, 'push', '--porcelain', f'--force-with-lease={_REF}:{head or ""}',
                          '--', git.remote, f'{commit}:{_REF}', allowed=(0, 1))
        if result.returncode:
            raise ServiceError('project_catalog_git_conflict', 409)
        return commit, docs
