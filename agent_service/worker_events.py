"""Exact metadata vocabulary admitted from a Worker; no native text fields."""

NATIVE_EVENT_KINDS = frozenset({'pi_event', 'runtime_finished', 'engine_started', 'engine_progress'})
OUTPUT_FAILURE_STAGES = frozenset({'stage_inputs', 'execute_native', 'collect_output', 'release_context',
    'freeze_artifacts', 'freeze_manifest', 'sign_result', 'unknown'})
OUTPUT_FAILURE_CLASSES = frozenset({'invalid_json', 'invalid_output_contract', 'output_io_failure',
    'invalid_javascript', 'handoff_failure'})
JSON_FAILURE_REASONS = frozenset({'strict_json', 'json_syntax', 'duplicate_key', 'non_finite_number',
    'invalid_utf8'})
# Closed identifiers shared by the worker and the two event ingestion paths.
# Never forward arbitrary error codes, tool responses, filenames or native text.
FILM_PREVIEW_FAILURES = frozenset({
    'preview_invalid_draft', 'preview_invalid_request', 'preview_asset_unavailable',
    'preview_renderer_unavailable', 'preview_timeout', 'preview_load_failed',
    'preview_mount_failed', 'preview_render_failed', 'preview_dispose_failed',
    'preview_policy_blocked', 'preview_image_too_large',
})
FILM_COLLECTION_FAILURES = frozenset({
    'film_preview_final_draft_unseen', 'film_preview_receipt_mismatch', 'film_preview_unavailable',
    'film_preview_hand_target_miss', 'film_preview_pose_report_missing', 'film_preview_pose_errors',
    'film_preview_character_not_drawn', 'film_preview_art_not_drawn', 'film_preview_art_unseen',
    'film_character_delivery_unverified', 'film_module_input_binding_mismatch',
    'film_module_agent_module_invalid', 'film_module_agent_output_invalid',
    'film_module_output_too_large', 'film_module_source_budget', 'film_module_files_invalid',
    'film_module_entry_invalid', 'film_module_assets_invalid', 'film_module_resources_not_admitted',
    'film_module_result_binding_mismatch', 'film_module_strategy_invalid',
    'film_module_boundary_binding_mismatch', 'film_module_boundary_invalid',
    'film_module_retained_state_changed', 'film_module_shared_states_incomplete',
    'film_module_transform_requires_transition', 'film_module_transition_clock_invalid',
    'film_module_transition_invalid', 'film_module_transition_selected_engine_mismatch',
    'film_module_transition_states_invalid', 'rendering_selection_engine_mismatch',
    'rendering_selection_invalid', 'rendering_selection_primary_technique_missing',
    'rendering_selection_techniques_invalid', 'skill_tool_observer_unavailable',
    'animation_skill_evidence_binding_mismatch', 'animation_skill_event_invalid',
    'animation_skill_evidence_changed', 'animation_skill_production_decisions_incomplete',
    'animation_skill_production_decision_invalid', 'animation_skill_production_scene_targets_required',
    'animation_skill_production_source_anchor_missing', 'film_module_evidence_too_large',
})
JSON_LOCATION_CODES = frozenset({'json_line', 'json_column', 'json_offset'})
JAVASCRIPT_LOCATION_CODES = frozenset({'javascript_line', 'javascript_column'})
JAVASCRIPT_OUTPUT_FILE_CODES = {'/scene.html': 'scene_html', '/scene.js': 'scene_js'}


def valid_worker_payload(value):
    """Accept only fixed labels plus bounded numeric JSON source locations."""
    if type(value) is not dict or type(value.get('event')) is not str:
        return False
    kind = value['event']
    if kind in NATIVE_EVENT_KINDS:
        return set(value) == {'event'}
    if (type(value.get('phase')) is not str or value['phase'] not in OUTPUT_FAILURE_STAGES
            or type(value.get('code')) is not str):
        return False
    if kind == 'output_validation_failed':
        return set(value) == {'event', 'phase', 'code'} and value['code'] in OUTPUT_FAILURE_CLASSES
    if kind == 'output_validation_reason':
        return set(value) == {'event', 'phase', 'code'} and (
            value['code'] in JSON_FAILURE_REASONS or value['phase'] == 'collect_output'
            and value['code'] in FILM_COLLECTION_FAILURES | FILM_PREVIEW_FAILURES)
    if kind == 'output_validation_file':
        return set(value) == {'event', 'phase', 'code'} and value['code'] in JAVASCRIPT_OUTPUT_FILE_CODES.values()
    if kind == 'output_validation_location':
        return (set(value) == {'event', 'phase', 'code', 'count'}
            and value['code'] in JSON_LOCATION_CODES | JAVASCRIPT_LOCATION_CODES
            and type(value.get('count')) is int and 0 <= value['count'] <= 2**31 - 1)
    return False
