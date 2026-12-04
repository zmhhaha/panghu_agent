"""Explicit full rebuilds use actual archives and the existing full-result gates."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from agent_service import animation_wikiskill_incremental as I
from agent_service.animation_skills_contract import build_skill_package
from agent_service.animation_wikiskill_compact import COMPACT_RESULT_SCHEMA
from agent_service.compilation_large_preflight import validate_compilation_output
from agent_service.contracts import ServiceError, canonical_bytes, digest
from video_workbench import wikiskill_publication as publication
from video_workbench.animation_wikiskill_coordinator import WikiSkillCoordinator
from video_workbench.animation_wikiskill_store import validate_start
from test_animation_wikiskill import finish, result_for
from test_wikiskill_incremental_publication import setup, start


@pytest.fixture
def existing_library(tmp_path):
    work, source = setup(tmp_path)
    assert finish(work, start(work))['state'] == 'published'
    return work, source, work[0].active('publisher')


def full_request(**extra):
    return dict(request_id=str(uuid4()), mode='full', **extra)


def forbidden(*args, **kwargs):
    pytest.fail('Explicit full publication must not enter the incremental path')


def test_full_author_defers_case_index_to_the_publisher(tmp_path):
    from agent_service import animation_wikiskill_contract as contract
    from agent_service.compilation_large_preflight import check

    source = [dict(record_id='video-work:qualifying', kind=contract.ADMITTED_VIDEO_WORK_KIND, content={'score': 85}),
        dict(record_id='picture-work:source', kind='picture_work', content={'score': 65})]
    snapshot = contract.make_snapshot('publisher', source, captured_at=1000., compilation_revision='4')
    document = contract.build_input(snapshot, compilation_revision='4')
    files = contract.input_files(snapshot, document, compilation_revision='4')
    for name, raw in files.items():
        path = tmp_path / 'inputs' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    result = result_for(document)
    result['schema'] = COMPACT_RESULT_SCHEMA
    result['index'][0].pop('source_record_ids')
    result['index'][0]['source_record_ranges'] = [[0, 1]]
    result['exclusions'] = [dict(record_ranges=[[1, 2]], reason='Generic fixture exclusion')]
    output = tmp_path / 'output.json'
    output.write_bytes(canonical_bytes(result))
    report = check(tmp_path, digest(document))
    assert report['valid'] is True
    from agent_service.compilation_large_preflight import validate_compilation_output
    authored = validate_compilation_output(result, document, files)
    with pytest.raises(ServiceError, match=contract.REQUIRED_VIDEO_EVIDENCE_ERROR):
        contract.validate_result(authored, digest(document), document, compilation_revision='4',
            require_admitted_video_evidence=True)


def test_unchanged_empty_note_full_queues_and_uploads_complete_original_archive(existing_library, monkeypatch):
    work, source, old = existing_library
    store, gateway, coordinator, captures = work
    monkeypatch.setattr(publication, 'plan_incremental', forbidden)
    monkeypatch.setattr(publication, 'iter_incremental_records', forbidden)
    freeze = store.archive.freeze
    frozen = []

    def count_freeze(*args, **kwargs):
        result = freeze(*args, **kwargs)
        frozen.append(result)
        return result

    monkeypatch.setattr(store.archive, 'freeze', count_freeze)
    before = len(captures)
    pending = start(work, full_request())
    assert pending['state'] == 'queued' and pending['no_model_request'] is False
    assert pending['requested_publication_mode'] == pending['compilation_mode'] == 'full'
    assert pending['compilation_fallback'] is None
    assert pending['snapshot_id'] == pending['compilation_snapshot_id']
    assert pending['snapshot_sha256'] == pending['compilation_snapshot_sha256']
    assert len(captures) == before + 1 and len(frozen) == 1
    operation = store.operation('publisher', pending['id'])
    assert operation['incremental_plan'] is None
    assert operation['base_release'] == old
    assert operation['input_document']['note'] == ''
    assert pending['compilation_summary']['source_records'] == len(source)
    assert pending['compilation_summary']['supplied_records'] == len(source)
    assert pending['compilation_summary']['delta_counts_available'] is False
    assert all(pending['compilation_summary'][key] is None for key in ('added', 'changed', 'removed'))
    document = operation['input_document']
    assert {row['record_id'] for row in document['records']} == {row['record_id'] for row in source}
    assert all(row['kind'] != I.CONTEXT_KIND for row in document['records'])
    with store.snapshot('publisher', pending['snapshot_id'], compilation_revision='4') as actual:
        assert {row['record_id']: row['content'] for row in actual.iter_records()} == {
            row['record_id']: row['content'] for row in source}
    submissions = len(gateway.submissions)
    assert coordinator.advance('publisher', pending['id'])['state'] == 'prepared'
    assert gateway.uploads[-1] == document
    assert gateway.contexts[digest(document)] is None
    assert len(gateway.submissions) == submissions


def test_full_result_passes_existing_checker_and_replaces_library_without_patch_merge(existing_library, monkeypatch):
    work, _, old = existing_library
    store, gateway, _, _ = work
    old_bytes = canonical_bytes(old)
    checked = []
    monkeypatch.setattr(I, 'merge_incremental_patch', forbidden)

    def collect(job_id, checksum, document):
        assert gateway.poll(job_id)['document'] == document and checksum == digest(document)
        result = result_for(document)
        package = build_skill_package(skill_id='full-rebuilt-foundation', version=1, kind='foundation',
            files={'SKILL.md': '---\nname: full-rebuilt-foundation\n'
                   'description: Complete synthetic full-result validation.\n---\n'
                   'This fixture is not rendered media or artistic acceptance.'},
            runtime_requirements={'engines': ['canvas']})
        result['packages'] = [package]
        result['schema'] = COMPACT_RESULT_SCHEMA
        result['index'] = [dict(skill_id=package['skill_id'], parent_skill_id=None,
                               source_record_ranges=[[0, len(document['records'])]])]
        operation = store.operation('publisher', pending['id'])
        with store.snapshot('publisher', operation['snapshot_id'], compilation_revision='4') as source:
            result = validate_compilation_output(result, document, source.input_files(document))
        checked.append(checksum)
        return result

    monkeypatch.setattr(gateway, 'collect', collect)
    pending = start(work, full_request())
    current = finish(work, pending)
    assert current['state'] == 'published' and 'compilation_merge' not in current, current
    release = store.active('publisher')
    assert checked == [pending['input_sha256']]
    assert release['sequence'] == old['sequence'] + 1
    assert [row['skill_id'] for row in release['packages']] == ['full-rebuilt-foundation']
    published_files = release['packages'][0]['files']
    index = json.loads(published_files['references/animation-objectives.json'])
    assert index['schema'] == 'video.animation-wikiskill-objectives.v2'
    assert index['production_scope']['technique']['verified_scope'] == 'not_documented'
    assert '[动画组入口与目标索引](references/animation-group-guide.md)' in published_files['SKILL.md']
    assert canonical_bytes(store.get_release('publisher', old['id'])) == old_bytes


@pytest.mark.parametrize('proof_is_genuine', [False, True])
def test_prelaunch_failure_retries_once_from_the_same_upload(existing_library, proof_is_genuine):
    work, _, old = existing_library
    store, gateway, coordinator, captures = work
    job = start(work, full_request())
    coordinator.advance('publisher', job['id'])
    coordinator.advance('publisher', job['id'])
    original = store.operation('publisher', job['id'])
    receipt = gateway.jobs[original['operation_id']]
    receipt.update(state='failed', error_code='worker_not_created', not_started=True, usage=None,
        stop_proof={'stop_proven': False, 'not_started': proof_is_genuine}, publication_authorized=False,
        business_ref='animation-wikiskill:' + original['operation_id'],
        pins={'profile': 'video.animation-wikiskill-compile.v4', 'profile_revision': '5'},
        attempt={'attempt_id': str(uuid4()), 'fence': 1})
    reads, uploads, submits = len(captures), len(gateway.uploads), len(gateway.submissions)
    outcome = coordinator.advance('publisher', job['id'])
    assert store.active('publisher') == old
    if not proof_is_genuine:
        assert outcome['state'] == 'running' and outcome['error']['code'] == 'animation_wikiskill_writer_stop_unproven'
        assert len(gateway.submissions) == submits
        return
    assert outcome['state'] == 'prepared' and outcome['job_id'] is None
    assert outcome['prelaunch_failures'][0]['receipt'] == receipt
    fresh = store.operation('publisher', job['id'])
    assert fresh['operation_id'] != original['operation_id']
    assert all(fresh[key] == original[key] for key in ('input_refs', 'input_sha256', 'snapshot_id'))
    coordinator.advance('publisher', job['id'])
    assert len(gateway.submissions) == submits + 1
    assert len(captures) == reads and len(gateway.uploads) == uploads
    latest = gateway.jobs[fresh['operation_id']]
    latest.update(receipt, job_id=latest['job_id'], business_ref='animation-wikiskill:' + fresh['operation_id'])
    outcome = coordinator.advance('publisher', job['id'])
    assert outcome['state'] == 'failed' and len(outcome['prelaunch_failures']) == 2
    assert len(gateway.submissions) == submits + 1 and store.active('publisher') == old


@pytest.mark.parametrize('usage', [None, {'output_tokens': 1}])
def test_stopped_unused_runtime_failure_rearms_same_full_job_once(existing_library, usage):
    work, _, previous = existing_library
    store, gateway, coordinator, captures = work
    job = start(work, full_request())
    coordinator.advance('publisher', job['id'])
    coordinator.advance('publisher', job['id'])
    operation = store.operation('publisher', job['id'])
    native = gateway.jobs[operation['operation_id']]
    attempt = dict(attempt_id=str(uuid4()), fence=1)
    native.update(state='failed', business_ref='animation-wikiskill:' + operation['operation_id'],
        error_code='runtime_not_ready', not_started=False, publication_authorized=False, usage=usage,
        attempt=attempt, stop_proven=True, stop_proof=dict(attempt, stop_proven=True,
            request_sha256='a' * 64, result_sha256='b' * 64, resource_ids=['fixture-worker'], observed_at=1000.),
        pins={'profile': 'video.animation-wikiskill-compile.v4', 'profile_revision': '5'})
    assert coordinator.advance('publisher', job['id'])['state'] == 'failed'
    request = {'native_job_id': native['job_id']}
    before = len(captures), len(gateway.uploads), len(gateway.submissions)
    if usage:
        with pytest.raises(ServiceError, match='runtime_retry_invalid'):
            coordinator.retry_stopped_runtime('publisher', job['id'], request)
        assert store.active('publisher') == previous
        return
    store.clock = lambda: 2000.
    outcome = coordinator.retry_stopped_runtime('publisher', job['id'], request)
    assert outcome['state'] == 'prepared' and outcome['deadline_at'] == 2000. + 9600
    assert outcome['stopped_runtime_retry']['receipt'] == native
    assert coordinator.retry_stopped_runtime('publisher', job['id'], request) == outcome
    fresh = store.operation('publisher', job['id'])
    assert fresh['operation_id'] != operation['operation_id'] and fresh['input_refs'] == operation['input_refs']
    assert fresh['input_sha256'] == operation['input_sha256'] and fresh['snapshot_id'] == operation['snapshot_id']
    published = finish(work, outcome)
    assert published['state'] == 'published', published.get('error')
    assert (len(captures), len(gateway.uploads), len(gateway.submissions)) == (*before[:2], before[2] + 1)


@pytest.mark.parametrize('completed', [False, True])
def test_full_replay_survives_restart_without_capture_or_second_submission(existing_library, completed):
    work, _, _ = existing_library
    store, gateway, _, captures = work
    request = full_request(note='Recompile original frozen records.')
    pending = start(work, request)
    if completed:
        pending = finish(work, pending)
        assert pending['state'] == 'published'
    captures_before, submissions_before = len(captures), len(gateway.submissions)
    restarted = WikiSkillCoordinator(store, gateway, forbidden, clock=lambda: 1100.)
    assert restarted.start('publisher', request) == pending
    assert len(captures) == captures_before and len(gateway.submissions) == submissions_before
    operation = store.operation('publisher', pending['id'])
    assert operation['request_sha256'] == digest(validate_start(request))
    assert operation['requested_publication_mode'] == 'full'


@pytest.mark.parametrize('change', ['omit_mode', 'incremental_mode', 'different_note'])
def test_same_request_id_with_different_mode_or_note_conflicts_before_recapture(existing_library, change):
    work, _, _ = existing_library
    request = full_request(note='Original full intent.')
    start(work, request)
    changed = dict(request)
    if change == 'omit_mode':
        changed.pop('mode')
    elif change == 'incremental_mode':
        changed['mode'] = 'incremental'
    else:
        changed['note'] = 'A different intent.'
    captures_before = len(work[3])
    with pytest.raises(ServiceError, match='animation_wikiskill_request_conflict'):
        start(work, changed)
    assert len(work[3]) == captures_before


def test_omitted_mode_retains_historical_request_fingerprint_and_noop(existing_library):
    work, _, old = existing_library
    request = dict(request_id=str(uuid4()))
    original_normalized = dict(request_id=request['request_id'], note='')
    assert validate_start(request) == original_normalized
    noop = start(work, request)
    operation = work[0].operation('publisher', noop['id'])
    assert operation['request_sha256'] == digest(original_normalized)
    assert 'mode' not in validate_start(request)
    assert noop['state'] == 'published' and noop['no_model_request'] is True
    assert noop['release_id'] == old['id'] and noop['compilation_mode'] == 'unchanged'


@pytest.mark.parametrize('mode', [None, True, 0, [], {}, '', 'FULL', 'delta'])
def test_invalid_mode_creates_no_job_and_does_not_capture(existing_library, mode):
    work, _, old = existing_library
    store, gateway, _, captures = work
    before = store.catalogue('publisher')
    captured, submitted = len(captures), len(gateway.submissions)
    with pytest.raises(ServiceError, match='animation_wikiskill_publication_mode_invalid'):
        start(work, dict(request_id=str(uuid4()), mode=mode))
    assert store.catalogue('publisher') == before and store.active('publisher') == old
    assert len(captures) == captured and len(gateway.submissions) == submitted


def test_explicit_full_completion_still_checks_active_base_cas(existing_library):
    work, _, first = existing_library
    store = work[0]
    assert finish(work, start(work, full_request()))['state'] == 'published'
    second = store.active('publisher')
    pending = start(work, full_request())
    store.activate('publisher', dict(request_id=str(uuid4()), release_id=first['id']))
    current = finish(work, pending)
    assert current['state'] == 'failed'
    assert current['error']['code'] == 'animation_wikiskill_base_changed'
    assert store.active('publisher') == first
    assert store.get_release('publisher', second['id']) == second


def test_base_changed_during_full_capture_creates_no_new_job(existing_library):
    work, source, first = existing_library
    store, _, coordinator, _ = work
    assert finish(work, start(work, full_request()))['state'] == 'published'
    before = store.catalogue('publisher')['jobs']

    def capture(owner):
        store.activate(owner, dict(request_id=str(uuid4()), release_id=first['id']))
        yield from source

    coordinator.capture = capture
    with pytest.raises(ServiceError, match='animation_wikiskill_base_changed'):
        start(work, full_request())
    assert store.catalogue('publisher')['jobs'] == before
    assert store.active('publisher') == first


@pytest.mark.parametrize('failure', ['bad_snapshot', 'missing_coverage', 'incremental_patch'])
def test_invalid_full_result_keeps_old_active_and_creates_no_release(existing_library, monkeypatch, failure):
    work, _, old = existing_library
    store, gateway, _, _ = work
    releases = store.list_recent('publisher')

    def collect(job_id, checksum, document):
        if failure == 'incremental_patch':
            return dict(schema=I.PATCH_SCHEMA)
        result = result_for(document)
        if failure == 'bad_snapshot':
            result['snapshot_sha256'] = '0' * 64
        else:
            result['index'][0]['source_record_ids'].pop()
        return result

    monkeypatch.setattr(gateway, 'collect', collect)
    current = finish(work, start(work, full_request()))
    assert current['state'] == 'failed'
    assert store.active('publisher') == old and store.list_recent('publisher') == releases
    assert 'compilation_merge' not in current


@pytest.mark.parametrize('mismatch', ['plan', 'fallback', 'incremental_mode', 'incomplete_manifest'])
def test_store_rejects_full_intent_binding_mismatches_before_job_creation(existing_library, mismatch):
    work, source_rows, base = existing_library
    store = work[0]
    source = store.archive.freeze('publisher', source_rows, captured_at=1000.)
    with store.archive.open('publisher', source['snapshot']['id']) as frozen:
        document = publication.snapshot_input(frozen)
    plan, fallback, mode = None, None, 'full'
    if mismatch == 'plan':
        plan = {}
    elif mismatch == 'fallback':
        fallback = dict(reason='incremental_input_exceeds_capacity', code='animation_wikiskill_snapshot_too_large')
    elif mismatch == 'incremental_mode':
        mode = 'incremental'
    else:
        document = deepcopy(document)
        document['records'].pop()
    before = store.catalogue('publisher')['jobs']
    with pytest.raises(ServiceError, match='animation_wikiskill_input_binding_mismatch'):
        store.create_current('publisher', full_request(), source, source, document,
            base=base, plan=plan, compilation_mode=mode, compilation_fallback=fallback)
    assert store.catalogue('publisher')['jobs'] == before
    assert store.active('publisher') == base
