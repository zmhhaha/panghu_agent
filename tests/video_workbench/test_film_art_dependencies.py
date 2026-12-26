"""Frozen project art can pass through shots with no art_lock of their own."""
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.film_creation_store import FilmCreationStore


CHARACTER = 'assets/art/project-cast-demo/person/character.mjs'
OTHER = 'assets/art/project-cast-demo/extra/character.mjs'
RAW = b'export const figure = 1;'
EXPECTED = hashlib.sha256(RAW).hexdigest()
ERROR = 'film_appearance_reference_assets_changed'


@pytest.fixture
def chain():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE film_module_operations(id, owner, document)')
    db.execute('CREATE TABLE film_module_versions(id, owner, project_id, operation_id)')
    store = object.__new__(FilmCreationStore)
    calls = []

    def locked(lock):
        calls.append(lock)
        return {CHARACTER: RAW, OTHER: b'other'}

    store._art_assets_for_lock = locked
    def add(identity, prior=None, base=None, *, lock=None, owner='one', project='project',
            dependencies=None, checksum=EXPECTED, pending=False):
        request = dict(predecessor_version_id=prior and 'v-'+prior)
        if base:
            request['base_module_version_id'] = 'v-'+base
        if lock:
            request['art_lock'] = lock
        assets = {CHARACTER: checksum}
        if lock:
            assets[OTHER] = hashlib.sha256(b'other').hexdigest()
        doc = dict(assets=assets)
        if pending:
            doc = dict(schema='video.film-module-pending.v1', core_task=doc)
        op = dict(id=identity, owner=owner, project_id=project, version_id='v-'+identity,
                  document=doc, request=request, request_sha256=digest(request), status='completed',
                  input_sha256=None if pending else digest(doc),
                  resource_dependencies=dependencies if dependencies is not None else [i for i in (prior,base) if i])
        db.execute('INSERT INTO film_module_operations VALUES(?,?,?)',(identity,owner,json.dumps(op)))
        db.execute('INSERT INTO film_module_versions VALUES(?,?,?,?)',('v-'+identity,owner,project,identity))

    add('six', lock=dict(manifest_sha256='a'*64))
    add('seven', 'six')
    add('eight', 'seven')
    yield SimpleNamespace(add=add, calls=calls, store=store, db=db,
                          read=lambda *ops: store._art_assets_for_operations(db,'one',list(ops)))
    db.close()


def test_unlocked_shots_and_revisions_recover_exact_assets_without_broadening_the_manifest(chain):
    chain.add('edit', 'seven', base='eight', pending=True)
    assert chain.read('edit', 'eight') == {CHARACTER:RAW}
    assert len(chain.calls) == 1


def test_edge_custody_cannot_jump_projects_or_skip_a_missing_dependency(chain):
    chain.add('stranger', lock=dict(manifest_sha256='b'*64), project='another')
    chain.add('outsider', lock=dict(manifest_sha256='c'*64), owner='other')
    chain.add('cross-project','stranger')
    chain.add('cross-owner','outsider')
    chain.add('skipped','eight',dependencies=['six'])
    chain.add('orphan','missing')
    chain.add('cycle','cycle')
    chain.add('wrong-hash','six',checksum='0'*64)
    chain.add('changed-between','wrong-hash')
    for name in ('cross-project','cross-owner','skipped','orphan','cycle','wrong-hash','changed-between'):
        with pytest.raises(ServiceError, match=ERROR):
            chain.read(name)


def test_changed_bytes_are_rejected_even_if_the_file_name_is_unchanged(chain):
    chain.store._art_assets_for_lock = lambda lock: {CHARACTER:b'changed', OTHER:b'other'}
    with pytest.raises(ServiceError, match=ERROR):
        chain.read('eight')
