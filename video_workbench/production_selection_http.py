"""Owner-scoped adoption of existing registered formal-film versions."""

import json

from fastapi import Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_service.contracts import ServiceError


class ProductionSelectionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: str = Field(min_length=1, max_length=200)
    expected_selection_revision: int = Field(strict=True, ge=0, le=2 ** 53 - 1)


def register_production_selection_routes(app, *, store, sequences, identity, mutation, idempotency,
                                         require_workflow_human, require_workflow_available):
    @app.get('/api/projects/{project_id}/production-selection')
    @app.get('/api/v1/projects/{project_id}/production-selection')
    def read_selection(project_id: str, owner=Depends(identity)):
        store.project(owner, project_id)
        return sequences.production_selection(owner, project_id)

    @app.post('/api/projects/{project_id}/production-selection')
    @app.post('/api/v1/projects/{project_id}/production-selection')
    def select_version(project_id: str, body: ProductionSelectionRequest, request: Request, owner=Depends(mutation),
                       key: str | None = Header(default=None, alias='Idempotency-Key')):
        request_key = idempotency(key)
        with store.transaction() as db:
            project = store._project(db, owner, project_id)
            require_workflow_available(project)
            if project.get('workflow_mode') == 'manual':
                require_workflow_human(request)
                if project.get('workflow_needs_plan'):
                    raise ServiceError('production_workflow_replan_required', 409)
                selection = sequences.production_selection(owner, project_id)
                candidate = next((row for row in selection['versions'] if row['version_id'] == body.version_id), None)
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
            return sequences.select_production_version(
                owner, project_id, body.version_id, body.expected_selection_revision, request_key)
