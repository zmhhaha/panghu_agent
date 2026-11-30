"""Owner-scoped adoption of existing registered formal-film versions."""

from fastapi import Depends, Header
from pydantic import BaseModel, ConfigDict, Field


class ProductionSelectionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: str = Field(min_length=1, max_length=200)
    expected_selection_revision: int = Field(strict=True, ge=0, le=2 ** 53 - 1)


def register_production_selection_routes(app, *, store, sequences, identity, mutation, idempotency):
    @app.get('/api/projects/{project_id}/production-selection')
    @app.get('/api/v1/projects/{project_id}/production-selection')
    def read_selection(project_id: str, owner=Depends(identity)):
        store.project(owner, project_id)
        return sequences.production_selection(owner, project_id)

    @app.post('/api/projects/{project_id}/production-selection')
    @app.post('/api/v1/projects/{project_id}/production-selection')
    def select_version(project_id: str, body: ProductionSelectionRequest, owner=Depends(mutation),
                       key: str | None = Header(default=None, alias='Idempotency-Key')):
        request_key = idempotency(key)
        with store.transaction() as db:
            store._project(db, owner, project_id)
            return sequences.select_production_version(
                owner, project_id, body.version_id, body.expected_selection_revision, request_key)
