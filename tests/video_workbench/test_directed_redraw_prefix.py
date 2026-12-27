"""A rejected correction can supply code and images, never a comparison baseline."""
from copy import deepcopy
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.film_revision_evidence import freeze_revision_evidence
from video_workbench.hyperframes_film_project import module_identity
from video_workbench.production_creative_revision import POLICY_REVISION
from video_workbench.production_directed_redraw import SCHEMA
from video_workbench.production_preview_choice import compare
from video_workbench.production_recording_reuse import _no_orphans, _prefix
from video_workbench.production_shot_previews import ProductionShotPreviews
from test_hyperframes_film_project import module


@pytest.fixture
def chain():
    db = sqlite3.connect(':memory:')
    db.executescript("""
        CREATE TABLE film_module_operations(id, owner, project_id, scene_id, idem, request_hash, document);
        CREATE TABLE film_render_operations(id, owner, project_id, idem, request_hash, document);
        CREATE TABLE production_shot_previews(id, owner, run_id, document, video);
        CREATE TABLE film_module_revision_frames(operation_id, owner, file_name, data);
    """)
    config = dict(bundle_manifest_sha256=digest('bundle'), runtime_capabilities=dict(runtime_identity='runtime'))
    config['sha256'] = digest(config)
    item = dict(scene_id='scene', audio_sha256=digest('audio'))
    run = dict(owner='owner', project_id='project', id='run', module_targets=[{}], items=[item],
               film={}, film_sha256=digest({}), film_creation_configuration=dict(configuration_sha256=config['sha256']))
    materials, ops, previews = {}, {}, {}
    checks = dict(recheck=[12])
    for name, parent, key in [('original', None, 'production-run:run:module:0'),
                              ('prior', 'original', 'shot-preview:original:correction'),
                              ('final', 'prior', 'shot-preview:original:correction:redraw:op-prior')]:
        version = 'version-' + name
        request = dict(expected_revision=7, current_scene_index=0, film=run['film'])
        document = dict(film_context=dict(film=run['film'], film_sha256=run['film_sha256'],
                                          current_scene_index=0, predecessor=None),
                        scene=dict(item), constraints=dict(runtime_identity='runtime'), target={}, assets={})
        op = dict(id='op-' + name, owner='owner', scene_id='scene', project_id='project', kind='module',
                  status='completed', stop_proven=True, version_id=version, request=request, request_key=key,
                  configuration=config, configuration_sha256=config['sha256'], film_sha256=run['film_sha256'])
        identity = dict(project_id='project', scene_id='scene', request=request)
        if parent:
            request['base_module_version_id'] = ops[parent]['version_id']
            base = materials[ops[parent]['version_id']]
            source = ProductionShotPreviews._correction_source(run, item, previews[parent])
            raw = bytes.fromhex('89504e470d0a1a0a') + parent.encode()
            evidence = freeze_revision_evidence(source=source, frames=[dict(frame_id=parent, time_seconds=.5,
                raw=raw, sha256=sha256(raw).hexdigest())])
            op['revision_evidence'] = evidence['manifest']
            identity['revision_evidence_sha256'] = digest(evidence['manifest'])
            for filename, data in evidence['files'].items():
                db.execute('INSERT INTO film_module_revision_frames VALUES(?,?,?,?)', (op['id'], 'owner', filename, data))
            document['base_module'] = base['package']['result']['module']
            op['base_module_reference'] = dict(version_id=ops[parent]['version_id'],
                package_sha256=digest(base['package']), input_sha256=base['package']['input_sha256'],
                result_sha256=base['package']['result_sha256'])
        op.update(input_sha256=digest(document), document=document, request_sha256=digest(request))
        ops[name] = op
        db.execute('INSERT INTO film_module_operations VALUES(?,?,?,?,?,?,?)',
                   (op['id'], 'owner', 'project', 'scene', key, digest(identity), json.dumps(op)))
        result = dict(module=module(name, 'scene', run['film_sha256']))
        package = dict(result=result, result_sha256=digest(result), input_document=document,
                       input_sha256=digest(document), profile=dict(bundle_manifest_sha256=config['bundle_manifest_sha256']),
                       skill_delivery=dict(recipient_owner='owner', consumer_id='video-film-module:' + op['id']))
        materials[version] = dict(package=package, assets={}, version=dict(id=version, owner='owner',
            operation_id=op['id'], scene_id='scene', project_id='project', film_sha256=run['film_sha256'],
            package_sha256=digest(package)))
        clip = dict(sampling_manifest_sha256=digest(name), frames=[dict(frame_id=name, time_seconds=.5)],
                    issues=[] if name == 'final' else [dict(kind='clarity', severity='major' if parent else 'minor')],
                    visual_checks=[dict(id='recheck', status='passed' if name == 'final' else 'needs_revision',
                                        frame_ids=[name])])
        progress = dict(state='completed', clip=clip)
        if parent:
            progress['comparison'] = dict(baseline=previews['original']['review_progress']['clip'],
                                          aligned_frames=[dict(time_seconds=.5)])
        preview = dict(id=name, owner='owner', project_id='project', index=0, run_id='run', scene_id='scene',
                       version_id=version, baseline_id='original' if parent else None, status='completed',
                       original_film_sha256=run['film_sha256'], stop_proven=True, creative_revision_policy=POLICY_REVISION,
                       review_progress=progress, revision_check_frames=checks, snapshot_sha256=digest('snapshot'),
                       snapshot_manifest=dict(frame_window=dict(start_frame=0, end_frame=24)),
                       clip=dict(sha256=sha256(name.encode()).hexdigest()))
        previews[name] = preview
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
                   (name, 'owner', 'run', json.dumps(preview), name.encode()))
    original, prior, final = ops.values()
    run['intents'] = {'module:0': dict(index=0, phase='module', key=original['request_key'],
                                       request_sha256=original['request_sha256'])}
    receipt = dict(schema=SCHEMA, run_id='run', index=0, preview_id='original', original_sha256=digest(previews['original']),
                   prior_operation_id=prior['id'], prior_operation_sha256=digest(prior),
                   prior_preview_id='prior', prior_preview_sha256=digest(previews['prior']),
                   prior_version_id=prior['version_id'], prior_request_sha256=prior['request_sha256'],
                   prior_package_sha256=digest(materials[prior['version_id']]['package']),
                   prior_evidence=dict(frame_ids=['original']), key=final['request_key'], expected_revision=7,
                   request_sha256=final['request_sha256'], checks=checks, source=evidence['manifest']['source'],
                   evidence=[{k: f[k] for k in ('frame_id','time_seconds','sha256')} for f in evidence['manifest']['frames']],
                   previous_comparison=compare(previews['prior'], previews['original'], mandatory=True))
    receipt['sha256'] = digest(receipt)
    run['directed_redraws'] = [receipt]
    state = dict(preview_id='original', revised_preview_id='final', selected_version_id=final['version_id'],
                 original_version_id=original['version_id'], correction_operation_id=final['id'], correction_revision=7,
                 revision_evidence=dict(frame_ids=['prior']), status='completed', directed_redraw_key=receipt['key'],
                 directed_redraw_sha256=receipt['sha256'],
                 quality_comparison=compare(previews['final'], previews['original'], mandatory=True))
    item.update(shot_preview=state, module_operation_id=final['id'], module_version_id=final['version_id'],
                module_package_sha256=digest(package), module_sha256=module_identity(result['module']),
                module_input_sha256=final['input_sha256'], module_engine=result['module']['engine'])
    service = SimpleNamespace(module_reuse_material=lambda db, owner, version: materials[version])
    yield db, run, service
    db.close()


def test_prefix_preserves_both_comparisons_and_both_deliveries(chain):
    db, run, service = chain
    before = deepcopy(run)
    _no_orphans(db, run)
    entry, = _prefix(None, db, run, 1, creation=service)
    assert entry['operation_id'] == 'op-final' and entry['version_id'] == 'version-final'
    assert run == before
    for key, value in [('original_sha256', digest('changed')), ('prior_operation_sha256', digest('changed')),
                       ('prior_request_sha256', digest('changed')), ('prior_preview_sha256', digest('changed')),
                       ('previous_comparison', dict(improved=True)), ('prior_evidence', dict(frame_ids=['prior'])),
                       ('request_sha256', digest('changed')), ('evidence', []), ('checks', dict(recheck=[0]))]:
        altered = deepcopy(run)
        r = altered['directed_redraws'][0]
        r.pop('sha256')
        r[key] = value
        r['sha256'] = digest(r)
        altered['items'][0]['shot_preview']['directed_redraw_sha256'] = r['sha256']
        with pytest.raises(ServiceError):
            _prefix(None, db, altered, 1, creation=service)


@pytest.mark.parametrize('operation', ['op-original', 'op-prior'])
def test_redraw_cannot_select_either_earlier_version(chain, operation):
    db, run, service = chain
    item = run['items'][0]
    item.update(module_operation_id=operation, module_version_id=operation.replace('op-', 'version-'))
    item['shot_preview'].update(correction_operation_id=operation, selected_version_id=item['module_version_id'])
    with pytest.raises(ServiceError):
        _prefix(None, db, run, 1, creation=service)


@pytest.mark.parametrize('target', ['original', 'prior', 'final', 'op-prior', 'op-final'])
def test_reject_changed_previews_or_author_frames(chain, target):
    db, run, service = chain
    if target.startswith('op-'):
        db.execute('UPDATE film_module_revision_frames SET data=? WHERE operation_id=?', (b'bad', target))
    else:
        db.execute('UPDATE production_shot_previews SET video=? WHERE id=?', (b'bad', target))
    with pytest.raises(ServiceError):
        _prefix(None, db, run, 1, creation=service)


def test_no_orphans_requires_exactly_the_two_author_keys(chain):
    db, run, _ = chain
    state = run['items'][0]['shot_preview']
    db.execute('UPDATE film_module_operations SET idem=? WHERE id=?', (state['directed_redraw_key'] + '-other','op-final'))
    with pytest.raises(ServiceError, match='orphan_child'):
        _no_orphans(db, run)
    db.execute('UPDATE film_module_operations SET idem=? WHERE id=?', (state['directed_redraw_key'],'op-final'))
    run.pop('directed_redraws')
    state.pop('directed_redraw_sha256')
    state.pop('directed_redraw_key')
    with pytest.raises(ServiceError, match='orphan_child'):
        _no_orphans(db, run)
