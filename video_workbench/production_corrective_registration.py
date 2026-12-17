"""Operator-only registration of an already completed corrective export."""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import tempfile
import time
from uuid import UUID, uuid4

from agent_service.contracts import ServiceError, canonical_bytes, digest
from .film_render_adapter import validate_film_render_result
from .hyperframes_film_execution import (
    INPUT_PREFIX, LABEL, MAX_METADATA_BYTES, MAX_MEDIA_BYTES, RESULT_FILES,
    _directory, _ordinary, _result_json_limit, verify_completed_film_output,
)
from .hyperframes_film_k8s import verify_film_media
from .hyperframes_film_project import MAX_SOURCE_FILE_BYTES
from .production_git_preview_render import _snapshot_inputs, overlay_git_source
from .production_export_retry import inspect, require, verify_previous_render
from .production_run_store import packed

SCHEMA = 'video.production-corrective-registration.v1'
INVALID = 'production_corrective_registration_invalid'
CHANGED = 'production_corrective_registration_source_changed'
FILES = RESULT_FILES | {'completed.json'}
SHA = re.compile(r'[0-9a-f]{64}\Z')
OVERLAY_FIELDS = ('scene_index entry module_id original_entry_sha256 derived_entry_sha256 '
    'original_module_sha256 derived_module_sha256 derived_snapshot_sha256')
MAX_SOURCE_OVERLAYS = 3


def _sha(value):
    return type(value) is str and SHA.fullmatch(value) is not None


def _uid(value):
    return type(value) is str and str(UUID(value)) == value


def _shape(value, fields):
    return type(value) is dict and set(value) == set(fields.split())


def _overlay_proofs(receipt):
    if 'overlay' in receipt:
        require('overlays' not in receipt, INVALID)
        return [receipt['overlay']]
    if 'overlays' in receipt:
        proofs = receipt['overlays']
        require(type(proofs) is list and 1 < len(proofs) <= MAX_SOURCE_OVERLAYS, INVALID)
        return proofs
    return []


def read_receipt(path, expected_sha256):
    path = Path(path)
    _directory(path.parent)
    raw = _ordinary(path, 1024 * 1024)
    require(_sha(expected_sha256) and hmac.compare_digest(hashlib.sha256(raw).hexdigest(),
        expected_sha256), INVALID)
    try:
        value = json.loads(raw)
        fields = 'schema source runtime job pods artifacts'
        if type(value) is dict and 'overlay' in value:
            fields += ' overlay'
        if type(value) is dict and 'overlays' in value:
            fields += ' overlays'
        require(_shape(value, fields) and value['schema'] == SCHEMA
            and raw == canonical_bytes(value), INVALID)
        source, runtime, files = value['source'], value['runtime'], value['artifacts']
        require(_shape(source, 'owner project_id run_id expected_revision run_sha256 render_id '
            'render_sha256 snapshot_sha256 film_sha256')
            and type(source['owner']) is str and 0 < len(source['owner']) <= 256
            and all(_uid(source[k]) for k in ('project_id', 'run_id', 'render_id'))
            and type(source['expected_revision']) is int and source['expected_revision'] >= 1
            and all(_sha(source[k]) for k in ('run_sha256', 'render_sha256', 'snapshot_sha256', 'film_sha256'))
            and _shape(runtime, 'image original_browser_sha256 applied_browser_sha256 entrypoint_sha256')
            and type(runtime['image']) is str and '@sha256:' in runtime['image']
            and _sha(runtime['image'].rsplit('@sha256:', 1)[1])
            and all(_sha(runtime[k]) for k in ('original_browser_sha256', 'applied_browser_sha256',
                'entrypoint_sha256'))
            and runtime['original_browser_sha256'] != runtime['applied_browser_sha256']
            and type(files) is dict and set(files) == FILES
            and all(_shape(row, 'bytes sha256') and _sha(row['sha256'])
                and type(row['bytes']) is int and 0 < row['bytes'] <= MAX_MEDIA_BYTES
                for row in files.values()), INVALID)
        proofs = _overlay_proofs(value)
        previous_index = -1
        snapshot_sha256 = source['snapshot_sha256']
        for overlay in proofs:
            require(_shape(overlay, OVERLAY_FIELDS)
                and type(overlay['scene_index']) is int and overlay['scene_index'] > previous_index
                and type(overlay['entry']) is str and overlay['entry'].startswith('project/modules/')
                and type(overlay['module_id']) is str and len(overlay['module_id']) <= 128
                and all(_sha(overlay[key]) for key in overlay if key.endswith('_sha256'))
                and overlay['original_entry_sha256'] != overlay['derived_entry_sha256']
                and overlay['original_module_sha256'] != overlay['derived_module_sha256']
                and snapshot_sha256 != overlay['derived_snapshot_sha256'], INVALID)
            previous_index = overlay['scene_index']
            snapshot_sha256 = overlay['derived_snapshot_sha256']
        require(len({proof['module_id'] for proof in proofs}) == len(proofs)
            and len({proof['entry'] for proof in proofs}) == len(proofs), INVALID)
        return value
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise ServiceError(INVALID, 409) from None


def _capture_times(termination, job_meta, deadline):
    def timestamp(value):
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        require(parsed.tzinfo is not None, INVALID)
        return parsed.timestamp()

    created = timestamp(job_meta['creationTimestamp'])
    started = timestamp(termination['startedAt'])
    finished = timestamp(termination['finishedAt'])
    require(created <= started < finished <= min(created + deadline + 1, time.time() + 5), INVALID)
    return started, finished


def _execution(receipt, snapshot):
    """Validate the authenticated API evidence captured and sealed by the operator."""
    try:
        runtime = receipt['runtime']
        snapshot_sha256 = snapshot['sha256']
        job, pods = receipt['job'], receipt['pods']
        job_meta, spec, status = job['metadata'], job['spec'], job['status']
        template = spec['template']['spec']
        pod, = pods['items']
        pod_meta, pod_spec, pod_status = pod['metadata'], pod['spec'], pod['status']
        container, = template['containers']
        running, = pod_spec['containers']
        state, = pod_status['containerStatuses']
        termination = state['state']['terminated']
        args, command = container['args'], container['command']
        mounts = {entry['mountPath']: entry for entry in container['volumeMounts']}
        job_image = runtime['image']
        timeout = spec['activeDeadlineSeconds']
        require(job['apiVersion'] == 'batch/v1' and job['kind'] == 'Job'
            and pods['kind'] in {'List', 'PodList'} and pod.get('kind', 'Pod') == 'Pod'
            and _uid(job_meta['uid']) and _uid(pod_meta['uid']) and job_meta['uid'] != pod_meta['uid']
            and job_meta['namespace'] == pod_meta['namespace']
            and not job_meta.get('deletionTimestamp') and not pod_meta.get('deletionTimestamp')
            and any(ref.get('controller') is True and ref.get('uid') == job_meta['uid']
                and ref.get('name') == job_meta['name'] and ref.get('kind') == 'Job'
                for ref in pod_meta['ownerReferences'])
            and status.get('active', 0) == status.get('failed', 0) == status.get('terminating', 0) == 0
            and status.get('succeeded') == 1
            and any(row['type'] == 'Complete' and row['status'] == 'True' for row in status['conditions'])
            and not any(row['type'] in {'Failed', 'FailureTarget'} and row['status'] == 'True'
                for row in status['conditions'])
            and spec.get('parallelism', 1) == spec.get('completions', 1) == 1 and spec['backoffLimit'] == 0
            and type(timeout) is int and 0 < timeout <= snapshot['timeout_seconds']
            and template['restartPolicy'] == pod_spec['restartPolicy'] == 'Never'
            and not any(pod_spec.get(k) for k in ('initContainers', 'ephemeralContainers'))
            and pod_status['phase'] == 'Succeeded' and state['restartCount'] == 0 and state['ready'] is False
            and state['name'] == running['name'] == container['name'] == 'renderer'
            and termination['exitCode'] == 0 and termination['reason'] == 'Completed'
            and job_image == snapshot['image'] == running['image'] == container['image']
            and state['imageID'].endswith('@' + job_image.rsplit('@', 1)[1])
            and command == running['command'] and args == running['args']
            and container['volumeMounts'] == running['volumeMounts']
            and container.get('env', []) == running.get('env', []) and not running.get('envFrom')
            and len(command) == 4 and command[:3] == ['python3', '-u', '-c']
            and hashlib.sha256(command[3].encode()).hexdigest() == runtime['entrypoint_sha256']
            and runtime['original_browser_sha256'] in command[3]
            and args == ['--expected-snapshot-sha256', snapshot_sha256, '--image', job_image]
            and job_meta['annotations'][LABEL + 'snapshot-sha256'] == snapshot_sha256
            and mounts['/input']['readOnly'] is True
            and mounts['/input']['subPath'] == INPUT_PREFIX + '/' + snapshot_sha256
            and mounts['/input']['name'] == mounts['/output']['name']
            and mounts['/output']['subPath'].startswith('hyperframes-films/diagnostics/')
            and mounts['/output'].get('readOnly', False) is False, INVALID)
        started, finished = _capture_times(termination, job_meta, timeout)
        return dict(job_uid=job_meta['uid'], pod_uid=pod_meta['uid'], started=started, finished=finished,
            namespace=job_meta['namespace'], job_name=job_meta['name'], pod_name=pod_meta['name'],
            output_subpath=mounts['/output']['subPath'], runtime=runtime, active_deadline_seconds=timeout)
    except (ValueError, AttributeError, KeyError, TypeError):
        raise ServiceError(INVALID, 409) from None


def verify_bundle(artifact_dir, snapshot, receipt, receipt_sha256):
    execution = _execution(receipt, snapshot)
    root = _directory(artifact_dir)
    releases = {key: snapshot[key] for key in ('image', 'runtime_fingerprint', 'trusted_host_sha256')}
    require(set(item.name for item in root.iterdir()) == FILES, INVALID)
    limits = {'video.mp4': MAX_MEDIA_BYTES, 'completed.json': MAX_METADATA_BYTES}
    # Verify the same immutable bytes that will be written to the managed store.
    with tempfile.TemporaryDirectory(prefix='film-corrective-') as directory:
        copy = Path(directory).resolve(strict=True)
        data = None
        for name, identity in receipt['artifacts'].items():
            raw = _ordinary(root / name, limits.get(name, _result_json_limit(snapshot)))
            require(identity == dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()), INVALID)
            (copy / name).write_bytes(raw)
            if name == 'video.mp4':
                data = raw
        job_result = verify_completed_film_output(copy, snapshot=snapshot,
            expected_snapshot_sha256=snapshot['sha256'], **releases)
        media = verify_film_media(copy / 'video.mp4', snapshot)
        require(all(media[k] == job_result['artifacts']['video.mp4'][k] for k in ('sha256', 'bytes')), INVALID)
        export = json.loads(_ordinary(copy / 'export-receipt.json', _result_json_limit(snapshot)))

    count = snapshot['clock']['frame_count']
    result = dict(**media, expected_duration_seconds=count / 24, width=snapshot['width'],
        height=snapshot['height'], fps=24, video_codec='h264', audio_codec='aac',
        audio_sample_rate=48000, audio_channels=2, silent=False, contains_narration=True, subtitles=False,
        visual_mode='hyperframes-film', snapshot_sha256=snapshot['sha256'],
        runtime_fingerprint=snapshot['runtime_fingerprint'], quality='draft',
        elapsed_seconds=execution['finished'] - execution['started'],
        film_export=dict(bundle_sha256=snapshot['bundle_sha256'], film_sha256=snapshot['film_sha256'],
            project_manifest_sha256=snapshot['project_manifest_sha256'], export_receipt_sha256=export['sha256'],
            capture_sha256=export['capture_sha256'], audio_mix_sha256=export['audio_mix_sha256'],
            job_result_sha256=job_result['sha256'], concatenated_scene_videos=False,
            corrective_registration=dict(receipt_sha256=receipt_sha256, execution_sha256=digest(execution)),
            clock=dict(fps=24, frame_count=count, sample_rate=48000, sample_count=count * 2000),
            **({'production_timeline_sha256': snapshot['production_timeline_sha256']}
               if snapshot.get('production_timeline_sha256') else {})))
    return result, data


def lineage(run):
    value = run.get('corrective_registration')
    if value is not None:
        require(type(value) is dict and value.get('schema') == SCHEMA
            and value.get('sha256') == digest({k: v for k, v in value.items() if k != 'sha256'})
            and not run.get('export_retries')
            and value.get('registered_operation_id') == run.get('draft_render_id')
            and value.get('registered_intent_key') == run['intents']['draft']['key'], INVALID)
    return value


def build_overlay(snapshot, scene_index, entry, candidate_bytes):
    """Freeze one corrected module entry through the ordinary Git overlay compiler."""
    files = _snapshot_inputs(snapshot)
    patched = overlay_git_source(snapshot, files, scene_index, entry, candidate_bytes,
        snapshot['project_revision'])
    module = json.loads(files['project/manifest.json'])['scenes'][scene_index]['module_id']
    original_modules, derived_modules = snapshot['module_sha256'], patched['module_sha256']
    untouched = ('image', 'runtime_fingerprint', 'trusted_host_sha256', 'film_sha256', 'clock',
        'width', 'height', 'project_revision', 'project_id', 'production_run_id', 'timeout_seconds',
        'recording_sha256')
    require(all(snapshot[key] == patched[key] for key in untouched)
        and derived_modules == dict(original_modules, **{module: derived_modules[module]})
        and derived_modules[module] != original_modules[module], INVALID)
    proof = dict(scene_index=scene_index, entry=entry, module_id=module,
        original_entry_sha256=hashlib.sha256(files[entry]).hexdigest(),
        derived_entry_sha256=hashlib.sha256(candidate_bytes).hexdigest(),
        original_module_sha256=original_modules[module], derived_module_sha256=derived_modules[module],
        derived_snapshot_sha256=patched['sha256'])
    return patched, proof


def build_overlays(snapshot, edits):
    """Apply the sealed allowlist in increasing scene order."""
    require(0 < len(edits) <= MAX_SOURCE_OVERLAYS, INVALID)
    proofs = []
    previous_index = -1
    for scene_index, entry, candidate_bytes in edits:
        require(type(scene_index) is int and scene_index > previous_index, INVALID)
        snapshot, proof = build_overlay(snapshot, scene_index, entry, candidate_bytes)
        proofs.append(proof)
        previous_index = scene_index
    return snapshot, proofs


def registered_overlays(operation, snapshot):
    receipt = operation.get('corrective_receipt')
    if receipt is None:
        return []
    require(digest(receipt) == operation.get('corrective_receipt_sha256'), INVALID)
    proofs = _overlay_proofs(receipt)
    if proofs:
        require(snapshot['sha256'] == proofs[-1]['derived_snapshot_sha256']
            and all(snapshot['module_sha256'].get(proof['module_id']) == proof['derived_module_sha256']
                for proof in proofs), INVALID)
    return proofs


def _original(runs, db, run, project, source):
    require(run['project_id'] == source['project_id'] and digest(run) == source['run_sha256']
        and project['revision'] == source['expected_revision']
        and run['film_sha256'] == source['film_sha256'], CHANGED)
    material = inspect(runs, db, run, project)
    old, snapshot = material['previous_operation'], material['previous_snapshot']
    require(old['id'] == source['render_id'] and digest(old) == source['render_sha256']
        and snapshot['sha256'] == source['snapshot_sha256'] and 'frame_window' not in snapshot, CHANGED)
    require(db.execute('SELECT data IS NULL FROM film_render_operations WHERE id=?',
        (old['id'],)).fetchone()[0] == 1, CHANGED)
    return old, snapshot


def _existing(db, run, value, receipt, receipt_sha256):
    require(value['receipt_sha256'] == receipt_sha256, 'production_corrective_registration_already_exists')
    verify_previous_render(db, run, value)
    row = db.execute('SELECT document, snapshot, length(data) FROM film_render_operations WHERE id=?',
        (value['registered_operation_id'],)).fetchone()
    require(row is not None, INVALID)
    operation = json.loads(row[0])
    require(operation['status'] == 'completed' and operation['stop_proven'] is True
        and operation['corrective_receipt_sha256'] == receipt_sha256
        and operation['corrective_receipt'] == receipt and digest(operation['corrective_receipt']) == receipt_sha256
        and operation['result']['sha256'] == receipt['artifacts']['video.mp4']['sha256']
        and operation['snapshot_sha256'] == json.loads(row[1])['sha256']
            == value.get('registered_snapshot_sha256', value['previous_snapshot_sha256'])
        and row[2] == receipt['artifacts']['video.mp4']['bytes'], INVALID)


def register(runs, artifact_dir, receipt_path, receipt_sha256, *, overlay_source=None):
    receipt = read_receipt(receipt_path, receipt_sha256)
    source = receipt['source']
    with runs.store.transaction() as db:
        run = runs._read(db, source['run_id'], source['owner'])
        project = runs.store._project(db, run['owner'], run['project_id'])
        value = lineage(run)
        if value is None:
            _, original_snapshot = _original(runs, db, run, project, source)
        else:
            _existing(db, run, value, receipt, receipt_sha256)

    if value is None:
        snapshot = original_snapshot
        proofs = _overlay_proofs(receipt)
        paths = overlay_source if type(overlay_source) is list else (
            [overlay_source] if overlay_source is not None else [])
        require(len(proofs) == len(paths), INVALID)
        if proofs:
            edits = []
            for proof, source_path in zip(proofs, paths, strict=True):
                path = Path(source_path)
                _directory(path.parent)
                edits.append((proof['scene_index'], proof['entry'], _ordinary(path, MAX_SOURCE_FILE_BYTES)))
            snapshot, verified_proofs = build_overlays(original_snapshot, edits)
            require(verified_proofs == proofs, INVALID)
        result, data = verify_bundle(artifact_dir, snapshot, receipt, receipt_sha256)
        result = validate_film_render_result(result, snapshot,
            runtime_fingerprint=snapshot['runtime_fingerprint'], operator_receipt_sha256=receipt_sha256)
        require(type(data) is bytes and len(data) == result['bytes']
            and hashlib.sha256(data).hexdigest() == result['sha256']
            and receipt['artifacts']['video.mp4'] == dict(bytes=result['bytes'], sha256=result['sha256']), INVALID)
        with runs.store.transaction() as db:
            run = runs._read(db, source['run_id'], source['owner'])
            project = runs.store._project(db, run['owner'], run['project_id'])
            value = lineage(run)
            if value is None:
                old, checked = _original(runs, db, run, project, source)
                require(checked == original_snapshot, CHANGED)
                for row in db.execute('SELECT document FROM production_runs WHERE project_id=? AND id<>?',
                        (run['project_id'], run['id'])):
                    require(not runs._unfinished(json.loads(row[0])), 'production_run_in_progress')
                runs._require_idle_project_children(db, run['project_id'])
                run = _append(runs, db, run, old, snapshot, result, data, receipt, receipt_sha256)
            else:
                _existing(db, run, value, receipt, receipt_sha256)

    # This is the ordinary resumable sequence registration after a completed draft.
    with runs.store.lock:
        with runs.store.transaction() as db:
            run = runs._read(db, source['run_id'], source['owner'])
        runs._recover_sequence_registration(run)
    return runs.get(source['owner'], source['run_id'])


def _append(runs, db, run, old, snapshot, result, data, receipt, receipt_sha256):
    require(db.execute('SELECT count(*) FROM film_render_operations WHERE project_id=?',
        (run['project_id'],)).fetchone()[0] < 64, 'film_creation_render_limit')
    now = time.time()
    operation_id = str(uuid4())
    key = 'production-run:' + run['id'] + ':draft:corrective:' + operation_id
    operation = {field: deepcopy(old[field]) for field in ('owner', 'project_id', 'kind', 'request_sha256',
        'request', 'duration_seconds', 'film_sha256', 'assembly_manifest',
        'configuration_sha256', 'configuration') if field in old}
    operation.update(id=operation_id, request_key=key, status='completed', error=None,
        created_at=now, finished_at=now, deadline_at=now + old['request']['timeout_seconds'],
        snapshot_sha256=snapshot['sha256'],
        stop_proven=True, submit_attempted=False, cancel_requested=False, result=result,
        corrective_receipt_sha256=receipt_sha256, corrective_receipt=receipt)
    if _overlay_proofs(receipt):
        operation.pop('assembly_manifest', None)
    fingerprint = digest(dict(project_id=run['project_id'], request=operation['request']))
    db.execute('INSERT INTO film_render_operations VALUES(?,?,?,?,?,?,?,?)',
        (operation_id, run['owner'], run['project_id'], key, fingerprint, packed(operation), packed(snapshot), data))
    previous_intent = deepcopy(run['intents']['draft'])
    value = dict(schema=SCHEMA, previous_intent=previous_intent,
        previous_operation_id=old['id'], previous_operation_sha256=digest(old),
        previous_snapshot_sha256=old['snapshot_sha256'], registered_snapshot_sha256=snapshot['sha256'],
        source_configuration=deepcopy(old['configuration']),
        registered_operation_id=operation_id, registered_intent_key=key, receipt_sha256=receipt_sha256)
    value['sha256'] = digest(value)
    run['corrective_registration'] = value
    run['intents']['draft'] = dict(previous_intent, key=key)
    run.update(status='running', finished_at=None)
    runs._sync(run, run['intents']['draft'], operation)
    require(run['status'] == 'completed', INVALID)
    from .production_recording_reuse import _no_orphans
    _no_orphans(db, run)
    runs._write(db, run)
    return run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--receipt-sha256', required=True)
    parser.add_argument('--overlay-source', type=Path, action='append')
    args = parser.parse_args()

    from .app import create_app
    try:
        authority_db = os.environ.get('VIDEO_WORKBENCH_DB')
        require(authority_db and Path(authority_db).is_file(), 'production_corrective_registration_database_missing')
        os.environ['VIDEO_TTS_VOICE_DISCOVERY'] = 'false'
        app = create_app(db_path=authority_db, background=False)
        result = register(app.state.production_run_store, args.artifacts.absolute(),
            args.receipt.absolute(), args.receipt_sha256,
            overlay_source=[path.absolute() for path in args.overlay_source or []])
    except ServiceError as error:
        parser.exit(1, error.code + '\n')
    print(json.dumps({k: result[k] for k in ('id', 'status', 'draft_render_id', 'sequence_registration')
        if k in result}, ensure_ascii=False))


if __name__ == '__main__':
    main()
