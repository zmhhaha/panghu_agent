"""Non-executable, candidate-bound producer facts, separate from the source records."""

from agent_service.contracts import digest


_KINDS = {'video.manim-method-resource.v1': 'manim', 'video.python2d-frames.v1': 'python2d'}


def publication_records(records, withdrawals):
    """Filter the compiler copy only. Keep original audit and earlier releases intact."""
    if not withdrawals:
        return records

    def redact(value):
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            if any(isinstance(value.get(k), str) and value[k] in withdrawals for k in ('feedback_id', 'id')):
                return {'withdrawn': True}
            return {k: redact(v) for k, v in value.items()}
        return value

    result = []
    for row in records:
        if row['kind'] == 'feedback' and row['content']['id'] in withdrawals:
            continue
        if row['kind'] != 'feedback_withdrawal':
            content = redact(row['content'])
            if content != row['content']:
                row = dict(row, content=content, sha256=digest(content))
        result.append(row)
    return result


def producer_evidence(run, candidate, observation):
    frozen = run['frozen']
    requested = set((frozen.get('capability_selection') or {}).get('creation', []))
    adopted = set((run.get('adopted_capabilities') or {}).get('creation', []))
    author_id = (candidate.get('provenance') or {}).get('author_operation_id')
    author = next((op for op in run['operations'] if author_id and op['id'] == author_id), {})
    constraints = (author.get('input') or {}).get('constraints') or {}
    resources = constraints.get('generated_resources') or []
    binding = frozen.get('library_binding') or {}
    for producer in _KINDS.values():
        descriptors = [row for row in resources if type(row) is dict and _KINDS.get(row.get('schema')) == producer]
        loaded = observation.get('engine_status') == 'rendered' and any(
            tool['id'] == producer and tool.get('status') == 'loaded'
            for tool in observation.get('authoring_tools', []))
        if producer not in requested | adopted and not descriptors and not loaded:
            continue
        yield dict(schema='video.animation-producer-evidence.v1', producer=producer,
            commission_id=run['id'], candidate_id=candidate['id'],
            method_versions=candidate.get('method_versions', []), role=frozen.get('role', 'reference'),
            allowed_by_selection=producer in requested, selected_by_plan=producer in adopted,
            descriptor_sha256=[digest(d) for d in descriptors],
            host_engine=observation.get('engine'), host_loading='observed' if loaded else 'unverified',
            release_sha256=binding.get('release_sha256'), use_wikiskill=binding.get('use_wikiskill'),
            evidence_scope='host_load_only_not_visible_application_transfer_or_acceptance')
