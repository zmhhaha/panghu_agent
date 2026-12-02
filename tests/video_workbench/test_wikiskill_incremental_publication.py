"""One publisher path: source archive, exact delta, authored merge and base CAS."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from agent_service import animation_wikiskill_contract as C
from agent_service import animation_wikiskill_incremental as I
from agent_service.contracts import digest
from video_workbench.animation_wikiskill_store import AnimationWikiSkillStore
from video_workbench.animation_wikiskill_coordinator import WikiSkillCoordinator
from test_animation_wikiskill import Gateway, records, result_for, finish


class IncrementalGateway(Gateway):
    def __init__(self):
        super().__init__()
        self.contexts = {}
        self.reject_replacements = False

    def upload(self, document, files):
        C.validate_input_files(document, files, compilation_revision='4')
        contexts = [json.loads(files[row['file_name']]) for row in document['records']
                    if row['kind'] == I.CONTEXT_KIND]
        self.contexts[digest(document)] = I.reconstruct_incremental_context(contexts) if contexts else None
        self.uploads.append(deepcopy(document))
        # Fake references are used only by this fake gateway; the production
        # gateway verifies real upload identities and stopped artifact proof.
        return [dict(input_id=str(uuid4()), path=name, sha256='0' * 64, role='fixture') for name in files]

    def collect(self, job_id, checksum, document):
        assert self.poll(job_id)['document'] == document and checksum == digest(document)
        context = self.contexts[checksum]
        if context is None:
            return result_for(document)
        base, plan = context['base_release'], context['plan']
        replacements = set() if self.reject_replacements else set(plan['affected_package_ids'])
        used = {identity for item in base['index'] for identity in item['source_record_ids']}
        return dict(schema=I.PATCH_SCHEMA, plan_sha256=plan['sha256'], base_release_sha256=base['sha256'],
            current_snapshot_sha256=plan['current_snapshot']['sha256'], summary='Authored synthetic incremental update.',
            packages=[deepcopy(p) for p in base['packages'] if p['skill_id'] in replacements],
            index=[deepcopy(i) for i in base['index'] if i['skill_id'] in replacements],
            retained_package_ids=[p['skill_id'] for p in base['packages'] if p['skill_id'] not in replacements],
            removed_package_ids=[], exclusions=[dict(record_id=identity, reason='Synthetic negative source retained as evidence.')
                for identity in plan['decision_record_ids'] if identity not in used],
            limitations=[C.COMPILATION_LIMITATION])


def setup(tmp_path, values=None):
    source = records() if values is None else values
    store = AnimationWikiSkillStore(tmp_path / 'wikiskill.sqlite3', clock=lambda: 1000.)
    gateway = IncrementalGateway()
    captures = []
    def capture(owner):
        captures.append(owner)
        yield from source
    coordinator = WikiSkillCoordinator(store, gateway, capture, clock=lambda: 1000.)
    return (store, gateway, coordinator, captures), source


def start(work, request=None):
    return work[2].start('publisher', request or dict(request_id=str(uuid4())))


def test_first_full_then_unchanged_is_zero_model_and_replay_never_recaptures(tmp_path):
    work, source = setup(tmp_path)
    job = start(work)
    assert job['compiler_revision'] == '5' and job['compilation_mode'] == 'full'
    assert finish(work, job)['state'] == 'published'
    active = work[0].active('publisher')
    submissions = len(work[1].submissions)
    request = dict(request_id=str(uuid4()))
    noop = start(work, request)
    assert noop['state'] == 'published' and noop['compilation_mode'] == 'unchanged'
    assert noop['release_id'] == active['id'] and noop['no_model_request'] is True
    assert len(work[1].submissions) == submissions
    source.append(dict(record_id='later', kind='review', content=dict(state='failed')))
    count = len(work[3])
    assert start(work, request) == noop and len(work[3]) == count
    assert work[0].active('publisher') == active


def test_incremental_merge_preserves_base_files_and_archives_complete_current_sources(tmp_path):
    work, source = setup(tmp_path)
    assert finish(work, start(work))['state'] == 'published'
    old = work[0].active('publisher')
    source.append(dict(record_id='negative-result', kind='review', content=dict(state='failed', adopted=False)))
    pending = start(work)
    assert pending['compilation_mode'] == 'incremental'
    assert pending['compilation_summary']['added'] == 1
    current = finish(work, pending)
    assert current['state'] == 'published' and current['compilation_merge']['patch_sha256']
    release = work[0].active('publisher')
    assert release['sequence'] == old['sequence'] + 1
    assert release['packages'] == old['packages'] and release['index'] == old['index']
    assert release['exclusions'][0]['record_id'] == 'negative-result'
    with work[0].snapshot('publisher', release['snapshot_id'], compilation_revision='4') as frozen:
        assert {row['record_id'] for row in frozen.iter_records()} == {r['record_id'] for r in source}
    original = work[0].get_release('publisher', old['id'])
    assert original == old


def test_changed_source_cannot_keep_its_old_package_and_does_not_switch_active(tmp_path):
    work, source = setup(tmp_path)
    assert finish(work, start(work))['state'] == 'published'
    old = work[0].active('publisher')
    source[0]['content']['goal'] = 'A corrected goal requiring an authored decision.'
    work[1].reject_replacements = True
    current = finish(work, start(work))
    assert current['state'] == 'failed'
    assert 'package_partition_invalid' in current['error']['code']
    assert work[0].active('publisher') == old


def test_concurrent_activation_prevents_stale_incremental_publication(tmp_path):
    work, source = setup(tmp_path)
    assert finish(work, start(work))['state'] == 'published'
    first = work[0].active('publisher')
    source.append(dict(record_id='one-negative', kind='review', content=dict(state='failed')))
    assert finish(work, start(work))['state'] == 'published'
    second = work[0].active('publisher')
    source.append(dict(record_id='two-negative', kind='review', content=dict(state='failed')))
    pending = start(work)
    work[0].activate('publisher', dict(request_id=str(uuid4()), release_id=first['id']))
    current = finish(work, pending)
    assert current['state'] == 'failed' and current['error']['code'] == 'animation_wikiskill_base_changed'
    assert work[0].active('publisher') == first
    assert work[0].get_release('publisher', second['id']) == second


@pytest.mark.parametrize('boundary,code', [
    ('bytes', 'animation_wikiskill_snapshot_too_large'),
    ('records', 'animation_wikiskill_snapshot_record_limit'),
])
def test_context_capacity_falls_back_to_exact_frozen_source_without_recapture(tmp_path, boundary, code):
    from dataclasses import replace
    work, source = setup(tmp_path)
    assert finish(work, start(work))['state'] == 'published'
    old = work[0].active('publisher')
    source[0]['content']['goal'] = 'Corrected goal.'
    archive = work[0].archive
    archive.limits = replace(archive.limits, **({'snapshot_bytes': 4096} if boundary == 'bytes' else {'records': 2}))
    captured = len(work[3])
    pending = start(work)
    assert len(work[3]) == captured + 1
    assert pending['compilation_mode'] == 'full'
    assert pending['compilation_fallback'] == dict(reason='incremental_input_exceeds_capacity', code=code)
    assert pending['snapshot_id'] == pending['compilation_snapshot_id']
    assert pending['compilation_summary']['base_release_id'] == old['id']
    current = finish(work, pending)
    assert current['state'] == 'published' and 'compilation_merge' not in current
    assert len(work[3]) == captured + 1
    new = work[0].active('publisher')
    assert new['sequence'] == old['sequence'] + 1
    assert work[0].get_release('publisher', old['id']) == old
    with work[0].snapshot('publisher', new['snapshot_id'], compilation_revision='4') as frozen:
        assert [r['content'] for r in frozen.iter_records()] == [r['content'] for r in source]


def test_full_fallback_still_requires_frozen_active_base_and_rejects_oversized_source(tmp_path):
    from dataclasses import replace
    from agent_service.contracts import ServiceError
    work, source = setup(tmp_path)
    assert finish(work, start(work))['state'] == 'published'
    first = work[0].active('publisher')
    source.append(dict(record_id='negative', kind='review', content=dict(state='failed')))
    assert finish(work, start(work))['state'] == 'published'
    second = work[0].active('publisher')
    source[0]['content']['goal'] = 'Corrected goal.'
    work[0].archive.limits = replace(work[0].archive.limits, snapshot_bytes=4096)
    pending = start(work)
    assert pending['compilation_mode'] == 'full'
    work[0].activate('publisher', dict(request_id=str(uuid4()), release_id=first['id']))
    current = finish(work, pending)
    assert current['state'] == 'failed' and current['error']['code'] == 'animation_wikiskill_base_changed'
    assert work[0].active('publisher') == first
    before = work[0].catalogue('publisher')['jobs']
    source.append(dict(record_id='too-large', kind='review', content=dict(text='x' * 4096)))
    with pytest.raises(ServiceError, match='animation_wikiskill_snapshot_too_large'):
        start(work)
    assert work[0].catalogue('publisher')['jobs'] == before
    assert work[0].get_release('publisher', second['id']) == second


def test_more_than_2047_sources_prepare_as_archive_not_sqlite_content(tmp_path):
    values = [dict(record_id=f'fact-{i:05d}', kind='review', content=dict(number=i)) for i in range(2050)]
    work, _ = setup(tmp_path, values)
    job = start(work)
    assert job['compilation_summary']['source_records'] == 2050
    with work[0]._transaction() as db:
        snapshots = [json.loads(r[0]) for r in db.execute('SELECT document FROM wikiskill_snapshots')]
    assert len(snapshots) == 1 and snapshots[0]['record_count'] == 2050
    assert 'records' not in snapshots[0] and len(json.dumps(snapshots[0])) < 2000
    assert finish(work, job)['state'] == 'published'


def test_stream_capture_is_byte_identical_to_existing_fact_capture():
    from contextlib import contextmanager
    from types import SimpleNamespace
    import sqlite3
    from video_workbench.wikiskill_capture import iter_learning_records
    from video_workbench.picture_learning_service import PictureLearningService
    db = sqlite3.connect(':memory:'); db.row_factory = sqlite3.Row
    for table in ('projects', 'experiments', 'operations'):
        db.execute('CREATE TABLE picture_' + table + '(owner TEXT, id TEXT, document TEXT)')
    project = dict(id='project', title='Original')
    run = dict(id='experiment', project_id='project', candidates=[dict(id='candidate')],
        operation_ids=['operation'], frozen=dict(goal='Original goal', criteria=[]))
    operation = dict(id='operation', input=dict(original='source'), result=dict(value='result'))
    for table, item in (('projects', project), ('experiments', run), ('operations', operation)):
        db.execute('INSERT INTO picture_' + table + ' VALUES (?,?,?)', ('owner', item['id'], json.dumps(item)))
    db.commit()
    @contextmanager
    def connection():
        try:
            yield db
        finally:
            db.rollback()
    fake = SimpleNamespace(store=SimpleNamespace(db=connection))
    streamed = sorted(iter_learning_records(fake.store, 'owner', 'picture'), key=lambda r:r['record_id'])
    assert streamed == PictureLearningService.capture_wikiskill_records(fake, 'owner')
    db.close()
