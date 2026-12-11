"""Owner-scoped adoption of existing registered formal-film versions."""

import json

from fastapi import Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_service.contracts import ServiceError
from .staged_draft_evidence import delivery_beat_status, require_delivery_beats


class ProductionSelectionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: str = Field(min_length=1, max_length=200)
    expected_selection_revision: int = Field(strict=True, ge=0, le=2 ** 53 - 1)


def annotate_delivery_status(db, owner, project, selection, refinements):
    runs = {row[0]: json.loads(row[1]) for row in db.execute(
        """SELECT id,document FROM production_runs WHERE owner=? AND project_id=?
           AND json_type(document, '$.staged_review')='object'""", (owner, project['id']))}
    head = (project.get('joint_plan') or {}).get('version_id')
    adopted = (selection['adopted'] or {}).get('version_id')
    for version in selection['versions']:
        run = runs.get(version['run_id'])
        if run is None or version['version_id'] == adopted:
            continue
        if run.get('joint_plan_version_id') != head:
            version['staged_delivery'] = dict(eligible=False, status='stale')
        else:
            source = {key: version[key] for key in ('run_id', 'version_id', 'sha256')}
            version['staged_delivery'] = delivery_beat_status(db, run, source, refinements)
    return selection


def register_production_selection_routes(app, *, store, sequences, identity, mutation, idempotency,
                                         require_workflow_human, require_workflow_available, refinements=None):
    @app.get('/api/projects/{project_id}/production-selection')
    @app.get('/api/v1/projects/{project_id}/production-selection')
    def read_selection(project_id: str, owner=Depends(identity)):
        with store.transaction() as db:
            project = store._project(db, owner, project_id)
            selection = sequences.production_selection(owner, project_id)
            return annotate_delivery_status(db, owner, project, selection, refinements)

    @app.post('/api/projects/{project_id}/production-selection')
    @app.post('/api/v1/projects/{project_id}/production-selection')
    def select_version(project_id: str, body: ProductionSelectionRequest, request: Request, owner=Depends(mutation),
                       key: str | None = Header(default=None, alias='Idempotency-Key')):
        request_key = idempotency(key)
        with store.transaction() as db:
            project = store._project(db, owner, project_id)
            require_workflow_available(project)
            selection = sequences.production_selection(owner, project_id)
            candidate = next((row for row in selection['versions'] if row['version_id'] == body.version_id), None)
            if project.get('workflow_mode') == 'manual':
                require_workflow_human(request)
                if project.get('workflow_needs_plan'):
                    raise ServiceError('production_workflow_replan_required', 409)
                if candidate is None:
                    raise ServiceError('production_selection_version_not_found', 404)
                runs = db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=?',
                                  (owner, project_id))
                required_plan = (project.get('joint_plan') or {}).get('version_id') if project.get('workflow_brief_generation') else None
                approved = any(
                    (run.get('sequence_registration') or {}).get('sequence_id') == candidate['sequence_id']
                    and (required_plan is None or run.get('joint_plan_version_id') == required_plan)
                    and 'review' in run.get('workflow_approved', [])
                    for run in (json.loads(row['document']) for row in runs))
                if not approved:
                    raise ServiceError('production_workflow_review_unconfirmed', 409)
            if candidate is not None:
                saved = db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id=?',
                    (owner, project_id, candidate['run_id'])).fetchone()
                run = json.loads(saved[0]) if saved else {}
                if run.get('staged_review'):
                    head = (project.get('joint_plan') or {}).get('version_id')
                    if run.get('joint_plan_version_id') != head or run.get('status') != 'completed':
                        raise ServiceError('production_run_inputs_changed', 409)
                    source = {key: candidate[key] for key in ('run_id', 'version_id', 'sha256')}
                    require_delivery_beats(db, run, source, refinements)
            updated = sequences.select_production_version(
                owner, project_id, body.version_id, body.expected_selection_revision, request_key)
            return annotate_delivery_status(db, owner, project, updated, refinements)
