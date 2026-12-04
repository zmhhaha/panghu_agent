"""Authenticated discovery and original partial-film artifacts; reads never author."""
from pathlib import Path

from fastapi import Depends
from fastapi.responses import JSONResponse, Response

from agent_service.contracts import ServiceError


def production_api_contract():
    return dict(schema='video.production-api-discovery.v1',
        documentation='/api/v1/production-api/docs',
        authentication='Use the existing video-service identity; mutations also require its write authorization.',
        routes=dict(
            project='GET /api/v1/projects/{project_id}',
            status='GET /api/v1/projects/{project_id}/production-status',
            production_selection='GET /api/v1/projects/{project_id}/production-selection',
            adopt_production_version=dict(method='POST', path='/api/v1/projects/{project_id}/production-selection',
                body_fields=['version_id', 'expected_selection_revision'],
                headers=['Idempotency-Key'], requires_human_confirmation=True),
            runs='GET /api/v1/projects/{project_id}/production-runs',
            run='GET /api/v1/production-runs/{run_id}',
            retry_preflight='GET /api/v1/production-runs/{run_id}/retry-module (read-only custody; authenticated native evidence and artifacts are checked where required)',
            retry_module=dict(method='POST',path='/api/v1/production-runs/{run_id}/retry-module',
                body={'expected_revision':'current project integer revision'},
                headers={'Idempotency-Key':'one persistent key, 8-128 letters, digits, underscore, dot, colon or hyphen'},
                supported_failures=['production_run_child_cancelled',
                    'film_appearance_reference_instruction_too_large', 'skill_production_preflight_unavailable',
                    'agent_failed', 'film_module_after_deadline'],
                first_module_preflight_constraint='The first module failed before local admission. The frozen configuration must match the live configuration and every recording must retain its verified original binding.',
                prepared_module_preflight_constraint='A locally prepared module failed before native submission. Its original request and upload receipt, completed prefix, recordings and unchanged configuration are verified. The failed operation remains in the run history.',
                terminal_failure_constraint='agent_failed is eligible only for a verified stopped native worker_output_invalid with complete usage and no artifacts, manifest, checkpoint or module version; at most one paid retry per scene.',
                late_collection_constraint='film_module_after_deadline requires the original stopped Agent job and immutable artifacts, with native completion proven before the frozen deadline. The original operation is registered with no new authoring for that shot.',
                semantics='Strict validated continuation on the same run. Preserve original recordings, completed prefix, film, creative task and library binding. A replacement child has a new consumer identity and full input hash.'),
            export_retry_preflight='GET /api/v1/production-runs/{run_id}/retry-export (read-only stopped narrated export custody; does not probe admission)',
            retry_export=dict(method='POST',path='/api/v1/production-runs/{run_id}/retry-export',
                body={'expected_revision':'current project integer revision',
                    'timeout_seconds':'explicit integer 1-3600, additionally bounded by its exact admitted policy', 'execution_mode':'streaming-png-v2'},
                headers={'Idempotency-Key':'one persistent key, 8-128 letters, digits, underscore, dot, colon or hyphen'},
                semantics='One new export on the same run after a verified stopped failure; reuse all completed modules and original recordings, frozen film and library binding; no authoring or speech. Requires independently admitted recorded-export execution.'),
            audio='GET /api/v1/audio-versions/{version_id}/audio',
            word_alignment=dict(path='/api/v1/audio-versions/{version_id}/word-alignment',
                methods=['GET', 'POST'], artifact_schema='video.word-alignment.v1'),
            start_word_keywords=dict(method='POST', path='/api/v1/projects/{project_id}/production-runs',
                body_fields=['expected_revision', 'joint_plan_version_id', 'audio_mode',
                             'reuse_audio_from_run_id', 'word_keywords'], headers=['Idempotency-Key']),
            module_package='GET /api/v1/film-module-versions/{version_id}/package',
            workspace='GET /api/v1/projects/{project_id}/production-workspace',
            git_preview_catalogue='GET /api/v1/projects/{project_id}/production-workspace/git-previews',
            start_git_preview=dict(method='POST', path='/api/v1/projects/{project_id}/production-workspace/git-previews',
                body_fields=['base_version_id', 'scene_id', 'commit_sha', 'expected_revision'],
                headers=['Idempotency-Key'], clip_fields=['start_seconds', 'end_seconds', 'media_start_seconds', 'preview_url']),
            register_git_preview=dict(method='POST',
                path='/api/v1/projects/{project_id}/production-workspace/git-previews/{preview_id}/register',
                body_fields=['expected_revision'], headers=['Idempotency-Key'], requires_human_confirmation=True,
                semantics='Starts a full export from the reviewed edit and registers the verified completed film. Poll the preview catalogue.'),
            refinement='GET /api/v1/projects/{project_id}/refinements'),
        evaluation=dict(sampling='shared visual sampler',skill='production-review',
            criteria='existing production criteria; no new aesthetic standard',
            prerequisite='A completed, stopped and verified whole-film render is required.',
            audio_scope='Recording/text/clock/encoding checks; visual samples do not establish pronunciation or listening quality.'),
        recovery_rejections='A changed input, asset, clock, ownership, configuration, active/unknown writer or unverified stop rejects before new admission.',
        release_binding='Existing batches retain their frozen WikiSkill release; publication never repins an existing film.')


def register_production_recovery_routes(app, *, identity, film_creation):
    @app.get('/api/production-api')
    @app.get('/api/v1/production-api')
    def discovery(owner=Depends(identity)):
        return production_api_contract()

    @app.get('/api/production-api/docs')
    @app.get('/api/v1/production-api/docs')
    @app.get('/api/docs')
    @app.get('/api/v1/docs')
    def documentation(owner=Depends(identity)):
        source=Path(__file__).parent/'docs'/'narrated-production-recovery.md'
        return Response(source.read_text(encoding='utf-8'),media_type='text/markdown',
                        headers={'Cache-Control':'private, no-store'})

    @app.get('/api/film-module-versions/{version_id}/package')
    @app.get('/api/v1/film-module-versions/{version_id}/package')
    def original_module_package(version_id: str,owner=Depends(identity)):
        if film_creation is None:
            raise ServiceError('film_creation_unavailable',503)
        # _version verifies the owner/project, original package and its digest.
        # It never generates a module, a render or a sampling operation.
        return JSONResponse(film_creation.module_package(owner,version_id),
                            headers={'Cache-Control':'private, no-store'})
