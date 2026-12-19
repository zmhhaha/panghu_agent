"""Separate pixel art and performance commissions with independent visual review."""
import json
from hashlib import sha256
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from . import character_acting as acting, character_art as art, character_rig as rig
from .animation_lab_model import ModelError, VisualModel
from .character_author import _model, _review
from .character_pixel_media import art_sheet, PICKS
from .character_rehearsal import render_rehearsal
from .production_layers import require


def design_artwork(brief, index, *, base=None, feedback=None, previous=None, client=None):
    return _commission(brief, index, base, feedback, previous, client, False)


def perform_artwork(brief, index, *, base, feedback=None, previous=None, client=None):
    require(base and base.get('kind') in ('artwork', 'performance'), 'character_approval_required', 409)
    require(base['kind'] == 'performance' or base['review']['passed'] and base['geometry']['passed'],
            'character_approval_required', 409)
    return _commission(brief, index, base, feedback, previous, client, True)


def _commission(brief, index, base, feedback, previous, client, performance):
    kind = 'performance' if performance else 'artwork'
    task = dict(brief=brief, candidate=index+1)
    image = None
    if previous:
        task['other_design'] = previous
    if base:
        image = base['poster']
        require(sha256(image).hexdigest() == base['poster_sha256']
                and digest(base['design']) == base['design_sha256'], 'character_snapshot_changed', 409)
        task.update(previous_design=base['design'], feedback=feedback)
    if performance:
        original = art.validate_artwork({k: v for k,v in base['design'].items() if k != 'acting'})
        # A restart onto a different painter must not silently redraw approved art.
        require(sha256(rig.compile_module(base['design']).encode()).hexdigest()
                == base['geometry']['module_sha256'], 'character_snapshot_changed', 409)
    author_prompt = acting.ACTING_PROMPT if performance else art.PROMPT
    review_prompt = acting.ACTING_REVIEW if performance else acting.ART_REVIEW
    calls, attempts = [], []
    model = client or VisualModel.from_env(timeout=120)
    try:
        for revision in range(2):
            try:
                value = _model(model, author_prompt, task, image, calls)
                if performance:
                    design = dict(original, acting=acting.validate_acting(value))
                else:
                    design = art.validate_artwork(value)
                    if previous:
                        require(design['art']['head'] != previous['art']['head']
                                and design['art']['body'] != previous['art']['body'],
                                'character_design_duplicate', 422)
            except (json.JSONDecodeError, ServiceError) as exc:
                if revision or getattr(exc,'status',422) != 422:
                    raise
                task['format_feedback'] = getattr(exc,'code','invalid_json')
                continue

            if performance:
                geometry = rig.geometry_report(design)
                image, video = render_rehearsal(design)
                source = rig.compile_module(design).encode()
                review_input = dict(brief=brief, feedback=feedback, frames=PICKS)
            else:
                image, video, source = art_sheet(design), b'', b''
                geometry = dict(scope='artwork_preflight', passed=True,
                                module_sha256=sha256(rig.compile_module(design).encode()).hexdigest())
                review_input = dict(brief=brief, feedback=feedback)
            review = _review(_model(model, review_prompt, review_input, image, calls))
            candidate = dict(kind=kind, id=uuid4().hex, label=('表演试演' if performance else '原画 '+'AB'[index]),
                             design=design, design_sha256=digest(design), geometry=geometry,
                             poster=image, poster_sha256=sha256(image).hexdigest(),
                             video=video, video_sha256=sha256(video).hexdigest(),
                             source=source, source_sha256=sha256(source).hexdigest(),
                             review=review, revisions=revision)
            attempts.append(candidate)
            if geometry['passed'] and review['passed']:
                break
            task.update(previous_design=design, review=review, geometry=geometry)
    except (ModelError, json.JSONDecodeError, ServiceError) as exc:
        if not attempts:
            raise
        attempts[-1]['repair_error'] = getattr(exc, 'code', 'character_revision_failed')
    finally:
        if client is None:
            model.close()
    result = attempts[-1]
    result['calls'] = calls
    result['history'] = [{k: v for k,v in row.items() if k not in ('poster','video','source')}
                         for row in attempts[:-1]]
    return result
