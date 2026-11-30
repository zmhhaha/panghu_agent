"""Incremental evidence custody, invalidation and exact retained publications."""
from copy import deepcopy
from uuid import uuid4

import pytest

from agent_service import animation_wikiskill_contract as C
from agent_service import animation_wikiskill_incremental as I
from agent_service.animation_skills_contract import build_skill_package
from agent_service.contracts import ServiceError, canonical_bytes, digest


def record(identity, content=None, kind='method'):
    content = {'fact': identity} if content is None else content
    return dict(record_id=identity, kind=kind, content=content, sha256=digest(content))


def snapshot(records, *, owner='owner'):
    return C.make_snapshot(owner, records, captured_at=1000., compilation_revision='4')


def package(identity, *, kind='expression', text='Keep the recorded observation scope.'):
    return build_skill_package(skill_id=identity, version=1, kind=kind,
        files={'SKILL.md': f'---\nname: {identity}\ndescription: Bounded authored methods.\n---\n{text}'},
        runtime_requirements={'engines': ['canvas']})


def release(source, packages=None, index=None, exclusions=None):
    packages = packages or [package('root', kind='foundation'), package('branch'), package('leaf'), package('stable')]
    index = index or [
        dict(skill_id='root', parent_skill_id=None, source_record_ids=['root-source']),
        dict(skill_id='branch', parent_skill_id='root', source_record_ids=['changed-source']),
        dict(skill_id='leaf', parent_skill_id='branch', source_record_ids=['feedback:f1']),
        dict(skill_id='stable', parent_skill_id='root', source_record_ids=['stable-source']),
    ]
    doc = C.build_input(source, compilation_revision='4')
    value = dict(schema=C.RELEASE_SCHEMA, id=str(uuid4()), owner=source['owner'], sequence=1,
        job_id=str(uuid4()), snapshot_id=source['id'], snapshot_sha256=source['sha256'],
        input_sha256=digest(doc), created_at=1000., summary='Original compiler-authored library.',
        packages=packages, index=index, exclusions=exclusions or [],
        limitations=[C.COMPILATION_LIMITATION], evidence_scope=C.EVIDENCE_SCOPE)
    return C.validate_release(dict(value, sha256=digest(value)))


@pytest.fixture
def base():
    source = snapshot([record('root-source'), record('changed-source'),
        record('feedback:f1', {'id': 'f1', 'comment': 'Use this actual feedback.'}, 'feedback'),
        record('stable-source'), record('failed-source', {'state': 'failed', 'accepted': False}),
        record('excluded-source', {'fact': 'Not adopted, still original evidence.'})])
    exclusions = [dict(record_id='failed-source', reason='An actual failed result, not an accepted method.'),
                  dict(record_id='excluded-source', reason='Original exclusion reason\nwith exact formatting.')]
    return release(source, exclusions=exclusions), source


def changed(source, *rows, remove=()):
    values = {row['record_id']: row for row in source['records'] if row['record_id'] not in remove}
    values.update({row['record_id']: row for row in rows})
    return snapshot(list(values.values()))


def patch(base_release, plan, *, retained=None, removed=(), packages=None, index=None, exclusions=()):
    replaced = set(plan['affected_package_ids']) if packages is None else {row['skill_id'] for row in packages}
    return dict(schema=I.PATCH_SCHEMA, plan_sha256=plan['sha256'], base_release_sha256=base_release['sha256'],
        current_snapshot_sha256=plan['current_snapshot']['sha256'], summary='Compiler-authored delta summary.',
        packages=[deepcopy(row) for row in base_release['packages'] if row['skill_id'] in replaced]
            if packages is None else packages,
        index=[deepcopy(row) for row in base_release['index'] if row['skill_id'] in replaced] if index is None else index,
        retained_package_ids=sorted(set(row['skill_id'] for row in base_release['packages']) - replaced - set(removed))
            if retained is None else retained,
        removed_package_ids=list(removed), exclusions=list(exclusions), limitations=[C.COMPILATION_LIMITATION])


def test_changed_record_invalidates_direct_package_and_ancestors_only(base):
    published, old = base
    current = changed(old, record('changed-source', {'fact': 'Corrected observation.'}))
    plan = I.plan_incremental(published, old, current)
    assert [row['record_id'] for row in plan['changed']] == ['changed-source']
    assert plan['affected_package_ids'] == ['branch', 'root']
    assert plan['retained_package_ids'] == ['leaf', 'stable']
    assert plan['selected_original_record_ids'] == ['changed-source', 'root-source']
    result = I.merge_incremental_patch(patch(published, plan), plan, published, old, current)
    assert result['exclusions'] == published['exclusions']
    for identity in ('leaf', 'stable'):
        assert canonical_bytes(next(row for row in result['packages'] if row['skill_id'] == identity)) == canonical_bytes(
            next(row for row in published['packages'] if row['skill_id'] == identity))
    assert result['snapshot_sha256'] == current['sha256']


def test_added_failure_can_be_excluded_without_recompiling_any_package(base):
    published, old = base
    failed = record('new-failure', {'state': 'failed', 'accepted': False, 'diagnosis': 'Actual negative evidence.'})
    current = changed(old, failed)
    plan = I.plan_incremental(published, old, current)
    assert plan['affected_package_ids'] == []
    assert plan['requires_compilation'] is True
    records = I.build_incremental_records(published, old, current, plan=plan)
    assert next(row for row in records if row['record_id'] == 'new-failure') == failed
    assert not any(row['record_id'] in {'stable-source', 'failed-source'} for row in records)
    result = I.merge_incremental_patch(patch(published, plan, exclusions=[dict(record_id='new-failure',
        reason='Preserve the observed failure as negative evidence, not a successful technique.')]), plan, published, old, current)
    assert result['packages'] == published['packages']
    assert result['exclusions'][:2] == published['exclusions']


def test_changed_exclusion_requires_a_new_explicit_decision(base):
    published, old = base
    current = changed(old, record('excluded-source', {'fact': 'Materially revised failed experiment.'}))
    plan = I.plan_incremental(published, old, current)
    with pytest.raises(ServiceError, match='coverage_incomplete'):
        I.merge_incremental_patch(patch(published, plan), plan, published, old, current)
    result = I.merge_incremental_patch(patch(published, plan, exclusions=[dict(record_id='excluded-source',
        reason='New decision on the changed evidence.')]), plan, published, old, current)
    assert result['exclusions'][0] == published['exclusions'][0]
    with pytest.raises(ServiceError, match='exclusion_not_a_new_decision'):
        I.merge_incremental_patch(patch(published, plan, exclusions=published['exclusions']), plan, published, old, current)


def test_deleted_exclusion_disappears_without_host_authored_reason(base):
    published, old = base
    current = changed(old, remove=['excluded-source'])
    plan = I.plan_incremental(published, old, current)
    assert plan['affected_package_ids'] == []
    result = I.merge_incremental_patch(patch(published, plan), plan, published, old, current)
    assert result['exclusions'] == published['exclusions'][:1]


def test_removed_source_cannot_survive_in_a_retained_or_replacement_package(base):
    published, old = base
    current = changed(old, remove=['changed-source'])
    plan = I.plan_incremental(published, old, current)
    with pytest.raises(ServiceError, match='package_partition_invalid'):
        I.merge_incremental_patch(patch(published, plan, packages=[], index=[]), plan, published, old, current)
    with pytest.raises(ServiceError, match='evidence_not_current'):
        I.merge_incremental_patch(patch(published, plan), plan, published, old, current)


def test_withdrawal_invalidates_feedback_dependents_and_preserves_negative_context(base):
    published, old = base
    withdrawal = record('feedback_withdrawal:w1', {'id': 'w1', 'feedback_id': 'f1',
        'source': 'explicit_developer_feedback_withdrawal'}, 'feedback_withdrawal')
    current = changed(old, withdrawal)
    plan = I.plan_incremental(published, old, current)
    assert plan['affected_package_ids'] == ['branch', 'leaf', 'root']
    records = I.build_incremental_records(published, old, current)
    assert {'feedback:f1', 'feedback_withdrawal:w1'} <= {row['record_id'] for row in records}
    with pytest.raises(ServiceError, match='withdrawal_context_required'):
        I.merge_incremental_patch(patch(published, plan), plan, published, old, current)
    authored = patch(published, plan)
    next(row for row in authored['index'] if row['skill_id'] == 'leaf')['source_record_ids'].append('feedback_withdrawal:w1')
    result = I.merge_incremental_patch(authored, plan, published, old, current)
    assert next(row for row in result['index'] if row['skill_id'] == 'leaf')['source_record_ids'] == ['feedback:f1', 'feedback_withdrawal:w1']
    assert result['limitations'] == [C.COMPILATION_LIMITATION]  # No host claim about prose semantics.


def test_structural_changes_require_all_relevant_ancestors_to_be_recompiled(base):
    published, old = base
    plan = I.plan_incremental(published, old, old)
    authored = patch(published, plan, removed=['leaf'], packages=[], index=[], exclusions=[
        dict(record_id='feedback:f1', reason='The authored leaf was removed.')])
    with pytest.raises(ServiceError, match='structural_ancestor_not_recompiled'):
        I.merge_incremental_patch(authored, plan, published, old, old)
    authored = patch(published, plan, removed=['leaf'],
        packages=[row for row in published['packages'] if row['skill_id'] in {'root', 'branch'}],
        index=[row for row in published['index'] if row['skill_id'] in {'root', 'branch'}],
        exclusions=[dict(record_id='feedback:f1', reason='The authored leaf was removed.')])
    result = I.merge_incremental_patch(authored, plan, published, old, old)
    assert len(result['packages']) == 3


class Archive:
    def __init__(self, value):
        self.header = {key: item for key, item in value.items() if key != 'records'}
        self.rows = {row['record_id']: row for row in value['records']}
        self.reads = []

    def __deepcopy__(self, memo):
        raise AssertionError('Never deep-copy the source archive.')

    def iter_records(self):
        yield from self.rows.values()

    def read_record(self, identity):
        self.reads.append(identity)
        return self.rows[identity]


def test_archive_adapter_and_worker_metadata_preflight_match_final_host_merge(base):
    published, old = base
    current = changed(old, record('changed-source', {'fact': 'Current actual source.'}))
    original_before = canonical_bytes(current)
    old_archive, archive = Archive(old), Archive(current)
    plan = I.plan_incremental(published, old_archive, archive)
    records = I.build_incremental_records(published, old_archive, archive, plan=plan, note='Actual publication note.')
    assert archive.reads == plan['selected_original_record_ids']
    assert canonical_bytes(current) == original_before
    context = I.reconstruct_incremental_context(records)
    assert context['plan'] == plan and context['base_release'] == published
    assert len(context['current_input']['records']) == len(current['records'])
    authored = patch(published, plan)
    diagnostic = I.preflight_incremental_patch(authored, **context)
    final = I.merge_incremental_patch(authored, plan, published, old_archive, archive,
        input_document=context['current_input'])
    assert diagnostic == final
    assert context['current_input']['note'] == 'Actual publication note.'
    assert plan['evidence_scope'] == I.SCOPE


def test_forged_plan_and_changed_archive_source_fail_closed(base):
    published, old = base
    current = changed(old, record('changed-source', {'fact': 'Changed.'}))
    plan = I.plan_incremental(published, old, current)
    forged = deepcopy(plan); forged['affected_package_ids'] = []; forged['sha256'] = digest(
        {key: value for key, value in forged.items() if key != 'sha256'})
    with pytest.raises(ServiceError, match='plan_changed'):
        I.merge_incremental_patch(patch(published, forged), forged, published, old, current)
    bad = deepcopy(current); bad['records'][0]['content']['fact'] = 'Not the frozen source.'
    with pytest.raises(ServiceError, match='record_changed'):
        I.plan_incremental(published, old, bad)


def test_no_delta_does_not_require_model_work(base):
    published, old = base
    plan = I.plan_incremental(published, old, old)
    assert plan['requires_compilation'] is False
    assert plan['selected_original_record_ids'] == []
    result = I.merge_incremental_patch(patch(published, plan), plan, published, old, old)
    assert result['packages'] == published['packages'] and result['exclusions'] == published['exclusions']


def test_thousands_of_unchanged_exclusions_need_only_one_new_authored_decision():
    old = snapshot([record('one')] + [record(f'old-{index:04}') for index in range(1850)])
    exclusions = [dict(record_id=f'old-{index:04}', reason=f'Exact original reason {index}.') for index in range(1850)]
    published = release(old, packages=[package('root', kind='foundation')],
        index=[dict(skill_id='root', parent_skill_id=None, source_record_ids=['one'])], exclusions=exclusions)
    current = changed(old, record('new-failure', {'state': 'failed'}))
    plan = I.plan_incremental(published, old, current)
    authored = patch(published, plan, exclusions=[dict(record_id='new-failure', reason='New failure, not a successful method.')])
    assert len(canonical_bytes(authored)) < 2000
    result = I.merge_incremental_patch(authored, plan, published, old, current)
    assert result['exclusions'][:1850] == exclusions
    assert len(result['exclusions']) == 1851


def test_paged_archive_and_streamed_context_never_read_all_original_bodies(base):
    published, old = base
    current = changed(old, record('changed-source', {'fact': 'Only this source changed.'}))
    class PagedArchive(Archive):
        iter_records = None
        def page(self, *, offset, limit):
            rows = list(self.rows.values())
            end = min(len(rows), offset + 2)
            return dict(records=rows[offset:end], next_offset=end if end < len(rows) else None)
    archive = PagedArchive(current)
    iterator = I.iter_incremental_records(published, Archive(old), archive)
    assert archive.reads == []
    for row in iterator:
        if row['kind'] != I.CONTEXT_KIND:
            assert archive.reads[-1] == row['record_id']
    assert archive.reads == ['changed-source', 'root-source']


def test_large_base_release_is_losslessly_split_below_record_bound():
    source = snapshot([record('one')])
    packages = [package('root', kind='foundation', text='r' * 95000)] + [
        package('example-' + str(index), text='Original authored bytes.\n' * 4000) for index in range(46)]
    index = [dict(skill_id=row['skill_id'], parent_skill_id=None if row['skill_id'] == 'root' else 'root',
                  source_record_ids=['one']) for row in packages]
    published = release(source, packages=packages, index=index)
    assert len(canonical_bytes(published)) > C.RECORD_MAX_BYTES
    records = I.build_incremental_records(published, source, source)
    assert all(len(canonical_bytes(row)) <= C.RECORD_MAX_BYTES for row in records)
    assert I.reconstruct_incremental_context(records)['base_release'] == published
    partial = records[:-1]
    with pytest.raises(ServiceError, match='context_incomplete|context_changed'):
        I.reconstruct_incremental_context(partial)
