"""Read the selected effects under one owner-scoped, read-only transaction."""

from __future__ import annotations

import json
import sqlite3

from agent_service.contracts import ServiceError, canonical_bytes, digest
from .learning_trials import controls


def _check(valid):
    if not valid:
        raise ServiceError('learning_candidate_evidence_changed', 409)


def _read_run(service, db, owner, identity):
    run = service.trash.visible_media_run(db, owner, identity)
    if run['state'] != 'completed':
        raise ServiceError('learning_candidate_not_completed', 409)
    # Cost and model checks only need the projection. Load full, hash-checked
    # documents for the actual render and selected review below.
    run['operations'] = [dict(row) for row in db.execute("""
        SELECT id,commission_id,stage,status,
               json_extract(document,'$.job_id') AS job_id,
               json_extract(document,'$.input_sha256') AS input_sha256,
               json_extract(document,'$.result_sha256') AS result_sha256,
               json_type(document,'$.reused_from') AS reused_from,
               json_extract(document,'$.created_at') AS created_at,
               json_extract(document,'$.updated_at') AS updated_at,
               json_extract(document,'$.agent_observation.model_request_count') AS model_requests
          FROM commissions.animation_method_commission_operations
         WHERE owner=? AND commission_id=? ORDER BY rowid""", (owner, identity))]
    return run


def _accepted(method, demo, validation, decision):
    human = decision.get('human_verification') or {}
    media = demo['media']
    return bool(decision.get('source') == 'explicit_developer_acceptance'
                and decision.get('acceptance_basis') == 'explicit_human_verification'
                and decision.get('validation_id') == validation['id']
                and decision.get('acceptance_target_sha256') == validation['acceptance_target_sha256']
                and decision.get('method_content_sha256') == method['content_sha256']
                and decision.get('demonstration_version_id') == demo['id']
                and human.get('motion_watched') is True
                and (not media.get('audio_sha256') or human.get('audio_listened') is True)
                and human.get('media_sha256', media['sha256']) == media['sha256']
                and decision.get('media_sha256', media['sha256']) == media['sha256'])


def _methods(db, owner, candidate, demonstrations):
    result = []
    for identity in candidate['method_versions']:
        row = db.execute('SELECT document FROM methods.animation_methods WHERE owner=? AND id=?',
                         (owner, identity)).fetchone()
        _check(row)
        method = json.loads(row[0])
        _check(method['owner'] == owner and method['id'] == identity)
        entry = {k: method[k] for k in ('title', 'guidance', 'applicability', 'limitations',
                                         'runtime_requirements', 'id')}
        entry.update(accepted=[], transfers=[])
        for demo in demonstrations:
            rows = db.execute("""
                SELECT v.document,a.document FROM methods.animation_method_validations v
                LEFT JOIN methods.animation_method_acceptances a
                 ON a.validation_id=v.id AND a.owner=v.owner
                WHERE v.owner=? AND v.method_version_id=? AND v.demonstration_version_id=?
                ORDER BY v.rowid""", (owner, identity, demo['id']))
            for v, a in rows:
                val = json.loads(v)
                _check(val['method_content_sha256'] == method['content_sha256']
                       and val['demonstration_content_sha256'] == demo['content_sha256']
                       and val['method_version_id'] == identity and val['demonstration_version_id'] == demo['id']
                       and digest({k: x for k, x in val.items() if k != 'acceptance_target_sha256'})
                       == val['acceptance_target_sha256'])
                if a and _accepted(method, demo, val, json.loads(a)):
                    entry['accepted'].append(val['id'])
                if val['role'] == 'transfer' and val['outcome'] == 'passed':
                    from .animation_method_store import _SUBSTANTIVE_CHANGE_FIELDS
                    if val.get('content_changes') and _SUBSTANTIVE_CHANGE_FIELDS.intersection(
                            val.get('structural_changes', {})):
                        entry['transfers'].append(val['baseline_demonstration_version_id'])
        result.append(entry)
    return result


def _cost(run, candidate, passed, total):
    ops = [op for op in run['operations'] if not op.get('reused_from') and op['status'] != 'released']
    counts = [op['model_requests'] for op in ops if op['stage'] in ('creator', 'review')]
    renders = [op for op in ops if op['stage'] == 'render']
    elapsed = round(sum(op['updated_at'] - op['created_at'] for op in renders), 3)
    calls = sum(counts) if all(type(n) is int for n in counts) else None
    files = candidate['source'].get('files', {})
    size = len(canonical_bytes(files)) if files else None
    details = [f'判据通过 {passed}/{total}', f'渲染 {len(renders)} 次，操作耗时 {elapsed} 秒',
               f'模型请求 {calls} 次' if calls is not None else '模型请求数缺证',
               f'实现 {len(files)} 个文件，约 {size / 1024:.1f} KiB' if size else '实现体积未知']
    if run['frozen'].get('review_origin'):
        details.append('本次仅补审，原始创作与渲染单独计入原委托')
    return dict(title=run['title'][:120], commission_id=run['id'], model_requests=calls,
                renders=len(renders), render_elapsed_seconds=elapsed, implementation_bytes=size,
                passed=passed, total=total, summary='。'.join(details) + '。')


def _review_evidence(op, review, candidate, render):
    """Read both the normal criterion contract and retained classified reviews."""
    cid, media = candidate['id'], candidate['media']
    document, opinion = op['input'], op['result']['review']
    binding = document.get('constraints', {}).get('effect_review')
    if binding:
        _check(binding['candidate_id'] == cid
               and binding['render_operation_id'] == render.get('artifact_operation_id', render['id'])
               and binding == review['evidence']['renderer_provenance']
               and review['evidence']['result_sha256'] == op['result_sha256']
               and review['criteria_results'] == opinion['assessments'])
        statuses = dict(satisfied='passed', violation='failed', unresolved='insufficient_evidence')
        results = [dict(criterion_id=c['criterion_id'], status=statuses[c['status']], evidence=c['reason'])
                   for c in opinion['assessments']]
        frames = [f for f in document['observation']['frames'] if f['purpose'] == 'output']
        _check(all(f['sha256'] == f['capture']['sha256'] for f in frames))
    else:
        _check(document['comparison']['candidate_id'] == cid
               and review['criteria_results'] == opinion['criteria_results'])
        results = opinion['criteria_results']
        frames = [f for f in document['observation']['frames'] if f['candidate_id'] == cid]
        _check(all(f['media_sha256'] == media['sha256'] for f in frames))
    return results, [dict(id=f['frame_id'], seconds=f['timestamp_seconds'], sha256=f['sha256']) for f in frames]


def _read_example(service, db, owner, identity):
    from .animation_method_service import _sample_engine
    run = _read_run(service, db, owner, identity)
    origin = run['frozen'].get('review_origin')
    chosen = run['frozen']['base_candidate_id'] if origin else run.get('best_candidate_id')
    candidates = service.commissions._candidates(run)
    candidate = candidates.get(chosen)
    if not candidate or candidate['technical']['status'] != 'passed':
        raise ServiceError('learning_candidate_no_sample', 409)
    cid, media = candidate['id'], candidate['media']
    source_id = candidate['commission_id']
    if origin:
        _check(source_id == origin['commission_id'])
    source = run if source_id == identity else _read_run(service, db, owner, source_id)
    actual = service.commissions._candidates(source).get(cid)
    _check(actual and actual['media'] == media and actual['operation_id'] == candidate['operation_id']
           and actual['method_versions'] == candidate['method_versions'] and actual['source'] == candidate['source'])
    render = service.commissions._operation(db, owner, candidate['operation_id'])
    _check(render['stage'] == 'render' and render['status'] == 'completed'
           and render['id'] == candidate['operation_id'] and render['owner'] == owner
           and render['result']['media'] == media and render['result']['technical']['status'] == 'passed')
    for op in source['operations']:
        if op['id'] == render['id']:
            op['result'] = render['result']
    demos = []
    for row in db.execute("""SELECT document FROM methods.animation_demonstrations
            WHERE owner=? AND json_extract(document,'$.provenance.candidate_id')=? ORDER BY rowid""", (owner, cid)):
        demo = json.loads(row[0])
        if (demo['provenance'].get('commission_id') == source_id and demo['media'] == media
                and demo['provenance'].get('render_operation_id') == candidate['operation_id']):
            demos.append(demo)
    methods = _methods(db, owner, candidate, demos)
    observed = _sample_engine(candidate, {cid: demos})
    backend = observed.get('engine')
    tools = [t['id'] for t in observed.get('authoring_tools', []) if t.get('status') == 'loaded']
    tools.extend(observed.get('drawing_libraries', []))
    tools.extend(t['id'] for t in observed.get('motion_orchestration', []))
    review = next((v for v in reversed(run['reviews']) if v['candidate_id'] == cid), None)
    frames, results, summary = [], [], '本次没有绑定该样片的审阅结论。'
    if review:
        op = service.commissions._operation(db, owner, review['operation_id'])
        _check(op['stage'] == 'review' and op['status'] == 'completed'
               and op['owner'] == owner and op['commission_id'] == identity and op['id'] == review['operation_id']
               and op['input_sha256'] == review['evidence']['input_sha256'])
        results, frames = _review_evidence(op, review, candidate, render)
        summary = review['summary'][:500]
    statuses = {row['criterion_id']: row['status'] for row in results}
    _check(len(statuses) == len(results))
    passed = sum(v == 'passed' for v in statuses.values())
    evidence = [dict(id=r['criterion_id'], status=r['status'], evidence=r['evidence'][:256]) for r in results]
    accepted = [key for m in methods for key in m['accepted']]
    example = dict(commission_id=identity, title=run['title'][:120], source_id=source_id, candidate_id=cid,
                   media_sha256=media['sha256'], seconds=media['duration_seconds'], frames=frames,
                   criteria=evidence, passed=passed, total=len(results), summary=summary,
                   human_verified=bool(accepted), accepted_validations=accepted, engine=backend,
                   tools=sorted(set(tools)), controls=controls(source, actual, db=db, owner=owner),
                   review_outcome=review['outcome'] if review else None, recheck=bool(origin))
    return dict(example=example, costs=_cost(run, actual, passed, len(results)), methods=methods,
                demos=[d['id'] for d in demos], goal=source['frozen']['goal'],
                strategy=actual.get('strategy') or actual['source'].get('strategy') or {})


def read_examples(service, owner, identities):
    with service.trash.database() as db:
        db.row_factory = sqlite3.Row
        return {identity: _read_example(service, db, owner, identity) for identity in sorted(set(identities))}
