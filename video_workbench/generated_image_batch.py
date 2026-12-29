"""Admission, independent review and scene-specific adoption for static image nodes."""
from copy import deepcopy

import httpx

from agent_service.contracts import ServiceError, digest
from .generated_image_budget import can_generate, update_counts
from .generated_image_placement import freeze_placements
from .generated_image_store import inspect_png
from .resource_plan import require, text

IMAGE = 'generated-image'


def scene_ids(node):
    if node['producer'] == IMAGE:
        return {row['scene_id'] for row in node['placement']['placements']}
    return {node['placement']['scene_id']}


def _scope(run):
    indices = (run.get('production_scope') or {}).get('authorized_indices')
    return [run['items'][i]['scene_id'] for i in
            (range(len(run['items'])) if indices is None else indices)]


def _candidate(run, view, key):
    node = view['nodes'][key]
    output, definition = node['output'], node['definition']
    require(output and node['status'] == 'completed' and node['stop_proven']
            and output['owner'] == run['owner'] and output['project_id'] == run['project_id']
            and output['producer'] == IMAGE and output['kind'] == 'image'
            and digest(output['content']) == output['content_sha256'], 'generated_image_candidate_invalid', 409)
    content, inputs = output['content'], definition['inputs']
    parent = inputs.get('reference_node_id')
    reference = view['nodes'][parent]['output'] if parent else None
    placements = freeze_placements(run, definition['placement'], output['resource_version_id'])
    extra = {}
    if inputs.get('postprocess'):
        require(content.get('postprocess') == inputs['postprocess']
                and ('depth' in inputs['postprocess']) == ('depth_png' in content),
                'generated_image_candidate_invalid', 409)
        extra = {k: deepcopy(content[k]) for k in ('postprocess', 'depth_png') if k in content}
    return dict(node_id=key, asset_version_id=output['resource_version_id'], **extra,
        operation_id=content['operation_id'], generation_sha256=content['generation_sha256'],
        png={k: content[k] for k in ('sha256', 'width', 'height', 'bytes')},
        inputs_sha256=digest(inputs), objective=definition['objective'],
        reference_version_id=reference['resource_version_id'] if reference else None,
        reference_sha256=reference['content']['sha256'] if reference else inputs.get('reference_sha256'),
        placements=[p for p in placements if p['scene_id'] in _scope(run)])


def _review(stage, run, candidate):
    """Only a trusted server-side reviewer receives the PNGs, never a plan-supplied verdict."""
    images = stage.film_creation.images
    def read(sha):
        return images.read(run['owner'], run['project_id'], sha)
    raw = read(candidate['png']['sha256'])
    require(inspect_png(raw) == candidate['png'], 'generated_image_file_changed', 409)
    parent = read(candidate['reference_sha256']) if candidate['reference_sha256'] else None
    depth = candidate.get('depth_png')
    extra = {}
    if depth:
        extra['depth_png'] = read(depth['sha256'])
        require(inspect_png(extra['depth_png']) == depth, 'generated_image_file_changed', 409)
    result = stage.image_reviewer(candidate=deepcopy(candidate), png=raw, reference_png=parent, **extra)
    require(type(result) is dict and result.get('candidate_sha256') == digest(candidate)
            and type(result.get('passed')) is bool and result.get('seen_sha256') == candidate['png']['sha256']
            and result.get('reference_sha256') == candidate['reference_sha256'],
            'generated_image_review_unverified', 409)
    review = dict(candidate_sha256=digest(candidate), passed=result['passed'],
                seen_sha256=result['seen_sha256'], reference_sha256=candidate['reference_sha256'],
                reviewer=text(result.get('reviewer'), 200), summary=text(result.get('summary'), 2000))
    if depth:
        require(result.get('depth_sha256') == depth['sha256'], 'generated_image_review_unverified', 409)
        review['depth_sha256'] = depth['sha256']
    if not review['passed'] and result.get('corrected_prompt'):
        review['corrected_prompt'] = text(result['corrected_prompt'], 1000)
    return review


def advance_images(stage, run, workflow, permitted, admit):
    """Admit at most one ready image. Always reconcile claims, even when admission is paused."""
    owner, operation = run['owner'], run['id']
    view = stage.ledger.get(owner, operation)
    nodes = view['nodes']
    allowed = set(nodes) if permitted is None else set(permitted)
    keys = [key for key, node in nodes.items() if key in allowed and node['definition']['producer'] == IMAGE]
    if not keys:
        return workflow.advance(owner, operation, admit=admit, permitted=permitted)
    reviews = run.setdefault('image_reviews', {})
    budget = run['image_budget']
    update_counts(run, view)
    stopping = view['cancel_requested'] or run.get('cancel_requested') or run.get('draining')
    expired = stage.ledger.clock() >= view['deadline_at']
    pause = None
    ready = []
    active = False
    for key in keys:
        node = nodes[key]
        if not node['stop_proven']:
            active = True
        if node['status'] in {'blocked', 'failed'}:
            pause = dict(node_id=key, reason=node['error'] or 'generated_image_failed', retry='generation')
            break
        if node['status'] == 'completed' and not stopping:
            candidate = _candidate(run, view, key)
            checksum = digest(candidate)
            if checksum not in reviews and admit:
                try:
                    reviews[checksum] = _review(stage, run, candidate)
                except (ServiceError, OSError, ValueError, TypeError, httpx.HTTPError):
                    pause = dict(node_id=key, reason='generated_image_review_unavailable', retry='review')
                    break
            if checksum in reviews and not reviews[checksum]['passed']:
                prompt = reviews[checksum].get('corrected_prompt')
                inputs = node['definition']['inputs']
                if (prompt and prompt != inputs['prompt'] and admit and not expired and view['stop_proven']
                        and can_generate(run, view, key)
                        and sum(bool(old['output']) for old in node['history']) < budget['max_repairs']):
                    updated = stage.ledger.revise(owner, operation, {key: dict(inputs=dict(inputs, prompt=prompt))},
                        'image-repair-' + checksum, reason=reviews[checksum]['summary'])
                    return dict(updated, status='reviewing')
                pause = dict(node_id=key, reason='generated_image_review_rejected', retry='revision',
                             summary=reviews[checksum]['summary'])
                break
        elif node['status'] == 'queued':
            ready.append(key)
    permitted_now = allowed.difference(keys)
    if admit and not (pause or stopping or expired or active):
        for key in ready:
            node = nodes[key]
            if any(nodes[parent]['status'] != 'completed' or not reviews.get(
                    digest(_candidate(run, view, parent)), {}).get('passed')
                    for parent in node['definition']['dependencies']):
                continue
            adapter = stage.producers[IMAGE]
            try:
                if getattr(adapter, 'reuse', None) and adapter.reuse(owner, operation, key):
                    break
            except (ValueError, ServiceError) as error:
                pause = dict(node_id=key, reason=getattr(error, 'code', 'generated_image_file_changed'),
                             retry='revision')
                break
            if not can_generate(run, view, key):
                pause = dict(node_id=key, reason='generated_image_budget_exhausted', retry='budget')
                break
            permitted_now.add(key)
            break
    result = workflow.advance(owner, operation, admit=admit and not (pause or stopping), permitted=permitted_now)
    update_counts(run, result)
    if result['status'] in {'cancelled', 'cancelling', 'timed_out'}:
        return result
    if pause:
        return dict(result, image_pause=pause, status='paused')
    # A completed job can still lack visual acceptance. Persist the review before releasing the batch.
    for key in keys:
        current = result['nodes'][key]
        if current['status'] in {'failed', 'blocked'}:
            return dict(result, status='paused', image_pause=dict(node_id=key,
                reason=current['error'] or 'generated_image_failed', retry='generation'))
        if current['status'] == 'completed' and not reviews.get(
                digest(_candidate(run, result, key)), {}).get('passed'):
            return dict(result, status='reviewing')
    return result


def image_manifest(run, view):
    images = []
    for key in sorted(view['nodes']):
        if view['nodes'][key]['definition']['producer'] != IMAGE:
            continue
        candidate = _candidate(run, view, key)
        review = run.get('image_reviews', {}).get(digest(candidate))
        require(review and review['passed'] is True and review['candidate_sha256'] == digest(candidate)
                and review['seen_sha256'] == candidate['png']['sha256']
                and review.get('depth_sha256') == candidate.get('depth_png', {}).get('sha256'),
                'generated_image_review_required', 409)
        images.append(dict(candidate=candidate, review=deepcopy(review)))
    if images:
        return dict(schema='video.generated-image-batch.v1', project_id=run['project_id'], run_id=run['id'],
                    film_sha256=run['film_sha256'], authorized_scenes=_scope(run), images=images)
