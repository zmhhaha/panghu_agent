"""Read the formal production workflow and link to its existing operations."""
from urllib.parse import quote

from fastapi import Depends, Query
from fastapi.responses import JSONResponse

from agent_service.contracts import ServiceError, digest
from .joint_plan_store import ACTIVE as PLANNING_ACTIVE
from .production_run_store import ACTIVE as RUN_ACTIVE
from .production_selection_http import annotate_delivery_status
from .production_sequence_store import TERMINAL as SEQUENCE_TERMINAL


def _path(part):
    return quote(part, safe='')


def _mutation(action, path, body, *, confirmation=False, idempotency=None, inputs=None):
    value = dict(action=action, method='POST', path=path, body=body,
        requires_human_confirmation=confirmation)
    if idempotency is not None:
        location, name = idempotency
        value['idempotency'] = dict(location=location, name=name)
    if inputs is not None:
        value['required_input'] = inputs
    return value


_REQUEST_KEY = ('header', 'Idempotency-Key')
_REFINEMENT_KEY = ('body', 'request_id')
_PUBLIC_API = '/api/v1'


def _summary(row, fields):
    return {key: row[key] for key in fields if key in row} if row is not None else None


def _run_links(run):
    if run is None:
        return {}
    result = {'status': _PUBLIC_API + '/production-runs/' + _path(run['id'])}
    render_id = run.get('draft_render_id')
    if (run['status'] == 'completed' or run.get('workflow_checkpoint') == 'draft') and render_id:
        result['draft_video'] = _PUBLIC_API + '/renders/' + _path(render_id) + '/video'
    items = []
    for item in run.get('items', ()):
        links = {}
        if item.get('audio_version_id'):
            links['recording'] = _PUBLIC_API + '/audio-versions/' + _path(item['audio_version_id']) + '/audio'
        if item.get('module_version_id'):
            links['module_package'] = _PUBLIC_API + '/film-module-versions/' + _path(item['module_version_id']) + '/package'
        if links:
            items.append(dict(scene_id=item['scene_id'], links=links))
    if items:
        result['scene_artifacts'] = items
    return result


def _recovery(owner, project, run, runs, enabled, narration_configured, actions):
    if run is None or run['status'] != 'failed' or not run.get('current') or run.get('draining'):
        return []
    checks = []
    run_url = _PUBLIC_API + '/production-runs/' + _path(run['id'])
    if run['phase'] == 'audio' and run.get('audio_mode', 'narration') == 'narration':
        with runs.store.transaction() as db:
            current_run = runs._read(db, run['id'], owner)
            current_project = runs.store._project(db, owner, project['id'])
            try:
                runs._narration_resume_target(db, current_run, current_project, project['revision'])
                reason = None
            except ServiceError as error:
                reason = error.code
        path = run_url + '/resume-narration'
        checks.append(dict(action='resume-narration', eligible=reason is None, reason=reason,
            expected_revision=current_project['revision'], run_sha256=digest(current_run),
            admission_readiness_checked=False))
        if enabled and narration_configured and reason is None:
            actions.append(_mutation('resume-narration', path, dict(expected_revision=project['revision']),
                idempotency=_REQUEST_KEY, inputs={'speed': dict(type='number', minimum=.25, maximum=4)}))
    for action, read in (('retry-module', runs.module_retry_preflight), ('retry-export', runs.export_retry_preflight)):
        report = read(owner, run['id'])
        exact = report['expected_revision'] == project['revision']
        eligible = exact and report['eligible']
        path = run_url + '/' + action
        reason = report.get('reason') if exact else 'revision_conflict'
        checks.append(dict(action=action, method='GET', path=path, eligible=eligible, reason=reason,
            expected_revision=report['expected_revision'], run_sha256=report['run_sha256'],
            admission_readiness_checked=report['admission_readiness_checked']))
        if enabled and eligible:
            body = dict(expected_revision=report['expected_revision'])
            inputs = None
            if action == 'retry-export':
                body['execution_mode'] = 'streaming-png-v2'
                inputs = {'timeout_seconds': dict(type='integer', minimum=1, maximum=report['maximum_timeout_seconds'])}
            actions.append(_mutation(action, path, body, idempotency=_REQUEST_KEY, inputs=inputs))
    return checks


def _refinement_actions(owner, project_id, project_url, run, adoption, refinements, sequences, enabled, actions):
    if not enabled or run is None or not run.get('current') or run['status'] != 'completed':
        return
    registration = run.get('sequence_registration') or {}
    source = registration.get('source')
    if registration.get('status') != 'registered' or not source:
        return
    if adoption is not None:
        if adoption['sequence_id'] != registration['sequence_id']:
            return
        selected = _summary(adoption, ('run_id', 'version_id', 'sha256'))
        # Git workspace results lack formal Agent refinement provenance.
        if selected != source and not any(item['sequence_id'] == registration['sequence_id']
                and (item.get('result') or {}).get('source') == selected for item in refinements):
            return
        source = selected
    try:
        known = sequences.source_for_run(owner, project_id, source['run_id'], source['version_id'])
    except ServiceError as error:
        if error.status not in {404, 409}:
            raise
        return
    if (known is None or known['source'] != source
            or known['sequence']['id'] != registration['sequence_id']):
        return
    sequence = known['sequence']
    work = sequences.operations(owner, project_id, sequence['id'])
    if (any(item['status'] not in SEQUENCE_TERMINAL for item in work)
            or any(item['sequence_id'] == sequence['id'] and item['status'] not in SEQUENCE_TERMINAL
                   for item in refinements)):
        return
    path = project_url + '/refinements'
    used = sum(item.get('kind') == 'user_requested' for item in work)
    if used < sequence['limits']['user_requested']:
        actions.append(_mutation('request_refinement', path, dict(kind='user_requested', source=source),
            confirmation=True, idempotency=_REFINEMENT_KEY, inputs={'instruction': dict(type='string')}))
    review = next((item for item in refinements if item.get('source') == source
        and 'findings' not in item and any(finding.get('id') and finding.get('requirement_item')
            and finding.get('evidence', {}).get('source') == source
            for finding in (item.get('review') or {}).get('issues', ()))), None)
    if review is not None:
        issues = [finding['id'] for finding in review['review']['issues']
            if finding.get('id') and finding.get('requirement_item')
            and finding.get('evidence', {}).get('source') == source]
        actions.append(_mutation('refine_selected_findings', path,
            dict(kind='requirements', source=source, findings=dict(review_operation_id=review['id'])),
            confirmation=True, idempotency=_REFINEMENT_KEY,
            inputs={'findings.issue_ids': dict(type='array', items=dict(enum=issues), minItems=1, maxItems=12)}))


def register_production_status_routes(app, *, store, joint, joint_workflow, runs, run_workflow,
                                      sequences, refinements, refinement_workflow, identity,
                                      narration_configured, scene_space_enabled):
    @app.get('/api/projects/{project_id}/production-status')
    @app.get('/api/v1/projects/{project_id}/production-status')
    def production_status(project_id: str, run_id: str | None = Query(default=None, max_length=100),
                          owner=Depends(identity)):
        project = store.project(owner, project_id)
        plans = joint.project(owner, project_id)
        history = runs.list(owner, project_id)
        selection = (sequences.production_selection(owner, project_id) if sequences is not None
                     else dict(project_id=project_id, revision=0, adopted=None, versions=[]))
        with store.transaction() as db:
            annotate_delivery_status(db, owner, store._project(db, owner, project_id), selection, refinements)
        adopted_source = selection['adopted']
        adopted_version_id = adopted_source['version_id'] if adopted_source is not None else None
        current_run = next((row for row in history if row.get('current')), None)
        if run_id is not None:
            run = next((row for row in history if row['id'] == run_id), None)
            if run is None:
                raise ServiceError('not_found', 404)
        else:
            run = current_run or (history[0] if history else None)
        work = refinements.list(owner, project_id) if refinements is not None else []
        active_runs = [row['id'] for row in history if runs._unfinished(row)]
        active_refinements = [row['id'] for row in work if row['status'] not in SEQUENCE_TERMINAL]
        operation = plans['operation']
        preparing = bool(operation and operation['status'] in PLANNING_ACTIVE)
        head = plans['head_version_id']
        adopted = next((row for row in plans['versions'] if row['id'] == head), None)
        adopted_admission = (adopted or {}).get('rendering_admission')
        latest_plan = plans['versions'][-1] if plans['versions'] else None
        candidate = next((row for row in reversed(plans['versions']) if row['adoptable'] and row['id'] != head), None)
        project_url = _PUBLIC_API + '/projects/' + _path(project_id)
        links = dict(project=project_url, joint_plan=project_url + '/joint-plan',
            production_runs=project_url + '/production-runs', refinements=project_url + '/refinements',
            production_selection=project_url + '/production-selection',
            **_run_links(run))
        if adopted_source is not None:
            links['adopted_video'] = adopted_source['video_url']
        actions = []
        confirmations = []
        enabled = run_workflow.enabled
        manual = project.get('workflow_mode') == 'manual'
        unattended = (project.get('workflow_automation') or {}).get('state') == 'running'
        brief_waiting = manual and not project.get('workflow_brief_confirmed')
        running = bool(active_runs or active_refinements or preparing)
        if brief_waiting:
            confirmations.append(dict(gate='brief', method='POST',
                path=project_url + '/workflow/confirm-brief'))
        if candidate is not None and not (running or unattended or brief_waiting):
            adoption = dict(expected_revision=project['revision'], version_id=candidate['id'],
                expected_head_version_id=head)
            actions.append(_mutation('adopt_plan', links['joint_plan'] + '/adopt', adoption, confirmation=True))
            confirmations.append(dict(gate='plan_adoption', version_id=candidate['id'], action='adopt_plan'))
        if (not (running or unattended or brief_waiting) and candidate is None and (adopted is None or plans['head_stale']
                or adopted_admission is not None and not adopted_admission['compatible'])
                and joint_workflow.enabled and joint_workflow.gateway is not None):
            capabilities = plans.get('rendering_capabilities')
            if capabilities is None or capabilities['available_engines']:
                actions.append(_mutation('plan', links['joint_plan'],
                    dict(expected_revision=project['revision']), idempotency=_REQUEST_KEY))
        if (enabled and adopted is not None and not plans['head_stale']
                and not (running or unattended or brief_waiting) and current_run is None):
            modes = (list(adopted_admission['audio_modes']) if adopted_admission is not None
                else (['narration', 'silent'] if scene_space_enabled else ['narration']))
            if not narration_configured:
                modes = [mode for mode in modes if mode != 'narration']
            if modes:
                body = dict(expected_revision=project['revision'], joint_plan_version_id=head)
                inputs = None
                if len(modes) == 1:
                    body['audio_mode'] = modes[0]
                else:
                    inputs = {'audio_mode': dict(type='string', enum=modes)}
                actions.append(_mutation('start_draft', links['production_runs'], body,
                    idempotency=_REQUEST_KEY, inputs=inputs))
        if run is not None and run['status'] in RUN_ACTIVE and not run.get('draining'):
            actions.append(_mutation('cancel_run', links['status'] + '/cancel', {}))
        recovery_allowed = (enabled and not preparing and not active_refinements
            and (not active_runs or run is not None and active_runs == [run['id']]))
        recovery = _recovery(owner, project, run, runs, recovery_allowed, narration_configured, actions)
        if 'draft_video' in links and run['draft_render_id'] != adopted_version_id:
            confirmations.append(dict(gate='whole_film_review', render_id=run['draft_render_id'],
                status='draft_only', method='GET', path=links['draft_video']))
        if run and run.get('workflow_checkpoint'):
            confirmations.append(dict(gate=run['workflow_checkpoint'], method='POST',
                path=links['status'] + '/workflow/confirm',
                body=dict(checkpoint=run['workflow_checkpoint'])))
        reviewed_sequences = {row.get('sequence_id') for row in history
                              if 'review' in row.get('workflow_approved', [])}
        selection_candidates = [source['version_id'] for source in selection['versions']
                                if source['version_id'] != adopted_version_id
                                and (source.get('staged_delivery') or {}).get('eligible', True)
                                and (not manual or source['sequence_id'] in reviewed_sequences)]
        if selection_candidates and not unattended:
            actions.append(_mutation('adopt_production_version', links['production_selection'],
                dict(expected_selection_revision=selection['revision']), confirmation=True,
                idempotency=_REQUEST_KEY, inputs={'version_id': dict(type='string', enum=selection_candidates)}))
        refinement_run = run
        if adopted_source is not None:
            refinement_run = next((row for row in history if row['id'] == adopted_source['run_id']), None)
        _refinement_actions(owner, project_id, project_url, refinement_run, adopted_source, work, sequences,
            refinements is not None and refinement_workflow.enabled, actions)
        if preparing:
            actions.append(dict(action='read_plan_progress', method='GET', path=links['joint_plan']))
        if run is not None and run['id'] in active_runs:
            actions.append(dict(action='read_run_progress', method='GET', path=links['status']))
        if active_refinements:
            actions.append(dict(action='read_refinement_progress', method='GET', path=links['refinements']))
        for item in work:
            source = (item.get('result') or {}).get('source')
            if (source and source['version_id'] != adopted_version_id and run is not None
                    and (item.get('source') or {}).get('run_id') == run['id']):
                confirmations.append(dict(gate='whole_film_review', render_id=source['version_id'],
                    status='draft_only', method='GET', path=_PUBLIC_API + '/renders/' + _path(source['version_id']) + '/video'))
        current = store.project(owner, project_id)
        if current['revision'] != project['revision']:
            raise ServiceError('revision_conflict', 409)
        value = dict(schema='video.production-status.v1',
            project=dict(id=project_id, revision=project['revision'], adopted_plan_version_id=head,
                **_summary(project, ('workflow_mode', 'workflow_brief_confirmed', 'workflow_automation'))),
            selection=_summary(selection, ('project_id', 'revision', 'adopted')),
            planning=dict(operation=operation, adopted_plan_stale=plans['head_stale'],
                candidate_version_id=candidate['id'] if candidate else None,
                rendering_admission=adopted_admission, latest_plan=_summary(latest_plan,
                    ('id', 'stale', 'adoptable', 'rendering_admission', 'editorial_review'))),
            run=_summary(run, ('id', 'status', 'phase', 'error', 'blocked_reason', 'current',
                'draining', 'progress', 'renderer_mode', 'audio_mode', 'draft_render_id', 'sequence_registration',
                'workflow_mode', 'workflow_stages', 'workflow_checkpoint', 'workflow_approved')),
            active_run_ids=active_runs, active_refinement_ids=active_refinements,
            refinements=[dict(_summary(item, ('id', 'status', 'phase', 'kind', 'error', 'source')),
                result_source=(item.get('result') or {}).get('source'),
                path=_PUBLIC_API + '/refinements/' + _path(item['id'])) for item in work],
            links=links, next_actions=actions, recovery=recovery, confirmations=confirmations)
        return JSONResponse(value, headers={'Cache-Control': 'private, no-store'})
