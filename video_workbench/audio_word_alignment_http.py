"""Read and import exact recording-bound word timing through Workbench access."""

import json

from fastapi import Depends, Request
from starlette.concurrency import run_in_threadpool

from agent_service.contracts import ServiceError
from .word_alignment import MAX_ALIGNMENT_BYTES


def register_word_alignment_routes(app, *, store, identity, mutation):
    @app.get('/api/audio-versions/{version_id}/word-alignment')
    @app.get('/api/v1/audio-versions/{version_id}/word-alignment')
    def read_alignment(version_id: str, owner=Depends(identity)):
        return store.audio_word_alignment(owner, version_id)

    @app.post('/api/audio-versions/{version_id}/word-alignment')
    @app.post('/api/v1/audio-versions/{version_id}/word-alignment')
    async def import_alignment(version_id: str, request: Request, owner=Depends(mutation)):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 2 * MAX_ALIGNMENT_BYTES:
                raise ServiceError('word_alignment_too_large', 413)
            raw.extend(chunk)
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError):
            raise ServiceError('invalid_word_alignment', 422) from None
        return await run_in_threadpool(store.import_audio_word_alignment, owner, version_id, document)
