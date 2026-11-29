"""Prepare immutable source custody and incremental compiler inputs."""
from contextlib import ExitStack

from agent_service.animation_wikiskill_contract import INPUT_SCHEMA, EVIDENCE_SCOPE, validate_input
from agent_service.animation_wikiskill_incremental import plan_incremental, iter_incremental_records


def snapshot_input(snapshot, *, note=''):
    return validate_input(dict(schema=INPUT_SCHEMA, snapshot=snapshot.header,
        records=list(snapshot.manifest_entries()), note=note, evidence_scope=EVIDENCE_SCOPE),
        compilation_revision='4')


def prepare_publication(store, capture, owner, request, clock):
    # Freeze the selected base before capture; create/publish both compare the
    # active identity. A concurrent rollback cannot silently change this base.
    base = store.active(owner)
    source_ref = store.archive.freeze(owner, capture(owner), captured_at=clock())
    with ExitStack() as stack:
        source = stack.enter_context(store.archive.open(owner, source_ref['snapshot']['id'],
            expected_sha256=source_ref['snapshot']['sha256'],
            expected_archive_sha256=source_ref['sha256']))
        plan = None
        compilation_ref = source_ref
        compilation = source
        if base is not None:
            old = store.snapshot(owner, base['snapshot_id'], compilation_revision='4')
            if hasattr(old, '__enter__'):
                old = stack.enter_context(old)
            plan = plan_incremental(base, old, source)
            if plan['requires_compilation'] or request['note']:
                compilation_ref = store.archive.freeze(owner,
                    iter_incremental_records(base, old, source, plan=plan, note=request['note'],
                        compilation_revision='4'), captured_at=clock())
                compilation = stack.enter_context(store.archive.open(owner,
                    compilation_ref['snapshot']['id'], expected_sha256=compilation_ref['snapshot']['sha256'],
                    expected_archive_sha256=compilation_ref['sha256']))
        document = snapshot_input(compilation, note=request['note'])
        return store.create_current(owner, request, source_ref, compilation_ref, document,
            base=base, plan=plan)
