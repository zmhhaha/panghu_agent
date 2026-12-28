"""Exact custody for resuming narration modules rejected before local admission.

Validation is read-only. Original recordings, packages and child configurations
retain their identities; a receipt authorizes only a bounded author-bundle edge.
"""
from copy import deepcopy
import hashlib
import json
import math

from agent_service.contracts import ServiceError, digest

SCHEMA='video.production-module-preparation-resume.v1'
ERROR='production_run_module_preparation_resume_invalid'
FIRST_MODULE_PREFLIGHT_ERROR = 'skill_production_preflight_unavailable'
PREPARATION_ERRORS = frozenset({'film_appearance_reference_instruction_too_large', FIRST_MODULE_PREFLIGHT_ERROR})


def require(value,code=ERROR):
    from .production_run_store import require as checked
    checked(value,code,409)


def configuration_edge(before,after):
    from agent_service.profiles import video_animation_film_module as role
    require(type(before) is dict and type(after) is dict)
    for configuration in (before,after):
        require(configuration.get('sha256')==digest({k:v for k,v in configuration.items() if k!='sha256'}))
    require(role.BUNDLE_REVISION=='animation-film-module-v4'
        and after.get('bundle_manifest_sha256')==role.BUNDLE_MANIFEST_SHA256
        and before.get('bundle_manifest_sha256') in {value[1] for value in role.HISTORICAL_BUNDLES.values()})
    require({k:v for k,v in before.items() if k not in {'sha256','bundle_manifest_sha256'}}
        =={k:v for k,v in after.items() if k not in {'sha256','bundle_manifest_sha256'}},
        'production_run_module_preparation_configuration_changed')


def preparation_configuration(before, after, prefix_count, *, prepared_child=False):
    if prefix_count and not prepared_child:
        configuration_edge(before, after)
        return
    require(type(before) is dict and before == after
            and before.get('sha256') == digest({key: value for key, value in before.items() if key != 'sha256'}),
            'production_run_module_preparation_configuration_changed')


def recovery_receipt(run):
    receipts=[r for r in run.get('module_retries',[]) if r.get('schema')==SCHEMA]
    require(len(receipts)<=1)
    if not receipts:return None
    receipt=receipts[0]
    require(receipt.get('sha256')==digest({k:v for k,v in receipt.items() if k!='sha256'}))
    require(receipt['run_id']==run['id'] and receipt['owner']==run['owner']
        and receipt['project_id']==run['project_id'] and receipt['film_sha256']==run['film_sha256']
        and receipt['binding_sha256']==run['binding_sha256']
        and receipt['library_binding']==run.get('library_binding'))
    count=receipt.get('prefix_count')
    prepared_child = receipt.get('failed_before_local_admission') is False
    require(type(count) is int and 0 <= count < len(run['items'])
        and len(receipt.get('prefix',[]))==count and len(receipt.get('recordings',[]))==len(run['items'])
        and receipt.get('previous_job_id') is None
        and receipt.get('work_budget')==dict(new_recordings=0,reused_recordings=len(run['items']),
            reused_scene_modules=count,new_scene_modules=len(run['items'])-count,whole_film_renders=1)
        and receipt['previous_intent'].get('phase')=='module'
        and receipt['previous_intent'].get('index')==count
        and receipt['previous_request_sha256']==receipt['previous_intent'].get('request_sha256'))
    if prepared_child:
        require(receipt.get('previous_error') == FIRST_MODULE_PREFLIGHT_ERROR
                and receipt.get('previous_operation_id') and receipt.get('previous_operation_sha256')
                and receipt.get('stop_proof_claimed') is True)
    else:
        require((count == 0) == (receipt.get('previous_error') == FIRST_MODULE_PREFLIGHT_ERROR)
                and receipt.get('previous_operation_id') is None
                and receipt.get('failed_before_local_admission') is True
                and receipt.get('stop_proof_claimed') is False)
    preparation_configuration(receipt['source_configuration'], receipt['target_configuration'], count,
                              prepared_child=prepared_child)
    require(run['film_creation_configuration']['configuration_sha256']==receipt['target_configuration']['sha256'])
    return receipt


def child_configuration(run,phase,index=None):
    if phase == 'draft':
        from .production_export_retry import receipt as export_receipt
        exported = export_receipt(run)
        if exported is not None:
            return exported['target_configuration']['sha256']
    receipt=recovery_receipt(run)
    if receipt is not None and phase=='module' and type(index) is int and index<receipt['prefix_count']:
        return receipt['source_configuration']['sha256']
    return run['film_creation_configuration']['configuration_sha256']


def _recordings(runs,db,run):
    from .audio_store import narration_binding
    from .speech import inspect_wav
    if (run['frozen'].get('joint_plan') or {}).get('recording_adoption'):
        from .recorded_preparation_retry import _recordings as adopted_recordings
        require(not any(key.startswith('audio:') or intent.get('phase') == 'audio'
                        for key, intent in run['intents'].items()), 'production_run_audio_binding_mismatch')
        project = runs.store._project(db, run['owner'], run['project_id'])
        recordings = adopted_recordings(runs, db, run, project)
        config = runs._film_service().configuration
        _verify_same_configuration_recording_ledger(runs, run, _recording_plan(run), config, config)
        return recordings
    runs._require_recovery_recordings(db,run)
    result=[]
    for index,(item,scene) in enumerate(zip(run['items'],run['frozen']['scenes'])):
        row=db.execute('SELECT document,data,operation_id FROM audio_versions WHERE id=?',(item['audio_version_id'],)).fetchone()
        audio,data=json.loads(row[0]),bytes(row[1])
        info=inspect_wav(data)
        intent=run['intents']['audio:'+str(index)]
        record=db.execute('SELECT id,owner,project_id,scene_id,idem,document FROM audio_operations WHERE id=?',(row[2],)).fetchone()
        require(record is not None)
        child=json.loads(record[5])
        require(tuple(record[:5])==(child['id'],run['owner'],run['project_id'],item['scene_id'],intent['key'])
            and child.get('owner')==run['owner'] and child.get('input')==scene['audio_input']
            and child.get('kind')=='speech' and child.get('error') is None
            and not child.get('cancel_requested') and intent.get('active') is False
            and audio.get('operation_id')==child['id']
            and audio.get('narration')==scene['audio_input']['narration']
            and audio.get('settings')==scene['audio_input']['settings']
            and audio.get('audio_bytes')==len(data)
            and audio.get('input_sha256')==narration_binding(scene['audio_input'])
            and hashlib.sha256(data).hexdigest()==item['audio_sha256']
            and info.duration_seconds==item['audio_seconds'])
        result.append(dict(scene_id=item['scene_id'],audio_version_id=item['audio_version_id'],
            audio_sha256=item['audio_sha256'],audio_seconds=info.duration_seconds,bytes=len(data),
            input_sha256=audio['input_sha256'],operation_id=child['id'],operation_sha256=digest(child),
            version_metadata_sha256=digest(audio)))
    reconstructed=deepcopy(run);reconstructed.update(film=None,film_sha256=None)
    runs._freeze_film(reconstructed)
    require(reconstructed['film']==run['film'] and reconstructed['film_sha256']==run['film_sha256'],
        'production_run_module_preparation_clock_changed')
    return result


def _bound_module_child(db,run,intent,configuration_sha256, *, revision=False):
    row=db.execute('SELECT id,owner,project_id,scene_id,idem,request_hash,document FROM film_module_operations WHERE owner=? AND idem=?',
        (run['owner'],intent['key'])).fetchone()
    require(row is not None)
    child=json.loads(row[6]);index=intent['index'];configuration=child.get('configuration')
    identity = dict(project_id=run['project_id'], scene_id=run['items'][index]['scene_id'], request=child['request'])
    if revision:
        require(child.get('revision_evidence'))
        identity['revision_evidence_sha256'] = digest(child['revision_evidence'])
    require(tuple(row[:5])==(child.get('id'),run['owner'],run['project_id'],run['items'][index]['scene_id'],intent['key'])
        and row[5]==digest(identity)
        and child.get('owner')==run['owner'] and child.get('project_id')==run['project_id']
        and child.get('scene_id')==run['items'][index]['scene_id'] and child.get('kind')=='module'
        and child.get('request_key')==intent['key']
        and child.get('request_sha256')==intent.get('request_sha256')==digest(child['request'])
        and child.get('configuration_sha256')==configuration_sha256
        and type(configuration) is dict and configuration.get('sha256')==configuration_sha256
        and digest({k:v for k,v in configuration.items() if k!='sha256'})==configuration_sha256
        and child.get('film_sha256')==run['film_sha256']
        and child.get('stop_proven') is True
        and not child.get('cancel_requested') and not intent.get('active'))
    return child


def _module_child(db,run,intent,configuration_sha256):
    child = _bound_module_child(db, run, intent, configuration_sha256)
    require(child.get('status') == 'completed' and child.get('error') is None)
    return child


def _prepared_child(runs, db, run, intent, configuration, request):
    """Verify a stopped local operation that never claimed native submission."""
    child = _bound_module_child(db, run, intent, configuration['sha256'])
    index = intent['index']
    document = child.get('document')
    input_ref = child.get('input_ref')
    require(child.get('configuration') == configuration
            and child.get('request') == request
            and child.get('predecessor_version_id') == request['predecessor_version_id']
            and child.get('library_binding') == run.get('library_binding')
            and child.get('status') == 'failed' and child.get('error') == FIRST_MODULE_PREFLIGHT_ERROR
            and child.get('submit_attempted') is False and child.get('job_id') is None
            and child.get('version_id') is None and not child.get('resource_submit_attempted')
            and not child.get('resource_authoring') and not child.get('revision_evidence')
            and child['created_at'] <= child['finished_at'] <= child['deadline_at']
            and type(document) is dict and type(input_ref) is dict
            and input_ref.get('input_sha256') == child.get('input_sha256')
            and digest(document) == child.get('input_sha256'))
    context = document.get('film_context') or {}
    catalogue = document.get('skill_catalog') or {}
    require(context.get('film') == run['film'] and context.get('film_sha256') == run['film_sha256']
            and context.get('current_scene_index') == index
            and document.get('target') == run['module_targets'][index]
            and document.get('scene', {}).get('scene_id') == run['items'][index]['scene_id']
            and document.get('scene', {}).get('audio_sha256') == run['items'][index]['audio_sha256']
            and catalogue.get('recipient_owner') == run['owner']
            and catalogue.get('consumer_id') == 'video-film-module:' + child['id']
            and db.execute('SELECT 1 FROM film_module_versions WHERE operation_id=?', (child['id'],)).fetchone() is None)
    gateway = runs._film_service()._module_gateway(child)
    gateway.validate_input_receipt(document, input_ref)
    return child


def _verify_selected_beats(run, index, state, first, second):
    """Retain the selected review's exact verdict, including outstanding beats."""
    from .staged_preview_evidence import assess_preview, preview_binding
    binding = preview_binding(run, index)
    if not binding:
        return
    require(second.get('staged_review_binding') == binding)
    assessment, evidence = assess_preview(binding, second)
    require(evidence and assessment == state.get('staged_review') == state.get('revised_staged_review'))
    if assessment['status'] == 'passed' and assessment['action'] == 'continue':
        return
    require(assessment['status'] == 'insufficient_evidence' and assessment['action'] == 'observe_remaining_beats'
            and second.get('independent_report') and second.get('review_stage') == 'professional'
            and (second.get('review_progress') or {}).get('state') == 'completed')
    # A newly sampled gap cannot erase a beat previously flagged for repair.
    prior_binding = first.get('staged_review_binding')
    require(prior_binding and prior_binding.get('module_version_id') == first['version_id']
            and prior_binding.get('beats') == binding['beats'])
    prior, prior_evidence = assess_preview(prior_binding, first)
    require(prior_evidence and prior['action'] in {'continue', 'observe_remaining_beats', 'revise_module'})
    repairs = {b['beat_id'] for b in prior['beats'] if b['beat_status'] == 'needs_revision'}
    if repairs:
        passed = {b['beat_id'] for b in assessment['beats'] if b['beat_status'] == 'passed'}
        require(repairs <= passed and prior['selected_option_sha256'] == assessment['selected_option_sha256'])


def _redraw_receipt(run, index, state):
    if ('directed_redraw_sha256' not in state and 'directed_redraw_key' not in state
            and not any(r.get('index') == index for r in run.get('directed_redraws', ()))):
        return None
    from .production_directed_redraw import receipt_for
    require(state.get('directed_redraw_sha256') and state.get('directed_redraw_key') and state.get('preview_id')
            and not any(k.startswith('correction_retry_') for k in state))
    return receipt_for(run, index, state)


def _verify_correction_edge(db, run, index, service, parent, child, state):
    """Verify one authoring edge against its own package and sampled media."""
    from .production_correction_retry import _evidence
    item = run['items'][index]
    require(child['status'] == 'completed' and child.get('error') is None
            and child.get('version_id') and child['version_id'] != parent['version_id']
            and child['request'].get('base_module_version_id') == parent['version_id']
            and child['request']['expected_revision'] == state.get('correction_revision')
            and child['request'].get('predecessor_version_id') == parent['request'].get('predecessor_version_id')
            and child['request'].get('film') == run['film'] and child['request'].get('current_scene_index') == index)
    base = service.module_reuse_material(db, run['owner'], parent['version_id'])
    version, package = base['version'], base['package']
    require(version['operation_id'] == parent['id'] and version['scene_id'] == item['scene_id']
            and version['project_id'] == run['project_id'] and version['id'] == parent['version_id']
            and parent['document'] == package['input_document'] and parent['input_sha256'] == package['input_sha256']
            and digest(package) == version['package_sha256']
            and child['document'].get('base_module') == package['result']['module']
            and child.get('base_module_reference') == dict(version_id=version['id'],
                package_sha256=version['package_sha256'], input_sha256=package['input_sha256'],
                result_sha256=package['result_sha256']))
    _evidence(db, run, index, state, child, base_version_id=parent['version_id'])


def _selected_revision(db, run, index, original, service):
    """Follow a selected correction without replacing the original dispatch intent."""
    from .production_correction_retry import _history
    from .production_preview_choice import compare

    item = run['items'][index]
    state = item.get('shot_preview') or {}
    require(state.get('status') == 'completed' and state.get('preview_id') and state.get('revised_preview_id')
            and state.get('original_version_id') == original['version_id']
            and state.get('selected_version_id') == item['module_version_id']
            and state.get('correction_operation_id') == item['module_operation_id']
            and not state.get('revision_history') and state.get('revision_evidence'))
    adopted = (run.get('production_scope') or {}).get('adopted', {})
    if item['scene_id'] in adopted:
        require(all(adopted[item['scene_id']].get(k) == item[k]
                    for k in ('module_version_id', 'module_sha256', 'module_package_sha256')))

    if state.get('manual_selection_sha256'):
        from .production_revision_selection import verify_selected
        return verify_selected(db, run, index, original, service)

    def preview(identity, version, baseline):
        row = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                         (identity, run['owner'], run['id'])).fetchone()
        require(row and row[1])
        doc = json.loads(row[0])
        require(doc.get('id') == identity and doc.get('index') == index and doc.get('owner') == run['owner']
                and doc.get('scene_id') == item['scene_id'] and doc.get('version_id') == version
                and doc.get('project_id') == run['project_id'] and doc.get('run_id') == run['id']
                and doc.get('baseline_id') == baseline and doc.get('original_film_sha256') == run['film_sha256']
                and doc.get('status') == 'completed' and doc.get('stop_proven') is True
                and not doc.get('cancel_requested')
                and (doc.get('clip') or {}).get('sha256') == hashlib.sha256(row[1]).hexdigest())
        return doc

    first = preview(state['preview_id'], original['version_id'], None)
    second = preview(state['revised_preview_id'], item['module_version_id'], first['id'])
    choice = compare(second, first, mandatory=True)
    require(choice['improved'] and state.get('quality_comparison') == choice)
    _verify_selected_beats(run, index, state, first, second)
    key = 'shot-preview:' + first['id'] + ':correction'
    failed_id = state.get('correction_retry_source_id')
    parent, evidence_state = original, state
    redraw = _redraw_receipt(run, index, state)
    if redraw:
        from .production_directed_redraw import resolved
        # The first correction was delivered but rejected. Its code and
        # evidence can seed a redraw; both comparisons still use the original.
        require(digest(first) == redraw['original_sha256']
                and redraw['expected_revision'] == state['correction_revision']
                and resolved(run, index, state, second))
        seen_versions={original['version_id'],item['module_version_id']}
        require(len(seen_versions)==2)
        for entry in (r for r in run['directed_redraws'] if r['index']==index):
            prior = _bound_module_child(db, run, dict(index=index, key=key,
                request_sha256=entry['prior_request_sha256']), original['configuration_sha256'], revision=True)
            require(prior['id']==entry['prior_operation_id'] and digest(prior)==entry['prior_operation_sha256']
                    and prior['version_id']==entry['prior_version_id'] and prior['version_id'] not in seen_versions)
            seen_versions.add(prior['version_id'])
            rejected = preview(entry['prior_preview_id'], prior['version_id'], first['id'])
            previous = compare(rejected, first, mandatory=True)
            require(digest(rejected)==entry['prior_preview_sha256']
                    and previous==entry['previous_comparison'] and previous['improved'] is False)
            _verify_correction_edge(db,run,index,service,parent,prior,
                                    dict(evidence_state,revision_evidence=entry['prior_evidence']))
            key,parent=entry['key'],prior
            evidence_state=dict(state,preview_id=rejected['id'],original_version_id=prior['version_id'])
    elif failed_id:
        retry_key = key + ':retry:' + failed_id
        receipts = [r for r in _history(run) if r['index'] == index and r['previous_operation_id'] == failed_id]
        require(len(receipts) == 1 and receipts[0]['new_key'] == state.get('correction_retry_key') == retry_key
                and receipts[0]['previous_key'] == key)
        failed = _bound_module_child(db, run, dict(index=index, key=key,
            request_sha256=state.get('correction_retry_request_sha256')), original['configuration_sha256'], revision=True)
        require(failed['id'] == failed_id and digest(failed) == receipts[0]['previous_operation_sha256']
                and failed['status'] == 'failed' and failed.get('error') == 'agent_failed'
                and not failed.get('version_id') and digest(failed['revision_evidence']) ==
                state.get('correction_retry_evidence_sha256'))
        key = retry_key
    else:
        require(not state.get('correction_retry_key'))
    row = db.execute('SELECT document FROM film_module_operations WHERE id=? AND owner=? AND idem=?',
                     (item['module_operation_id'], run['owner'], key)).fetchone()
    require(row)
    child = _bound_module_child(db, run, dict(index=index, key=key,
        request_sha256=json.loads(row[0])['request_sha256']), original['configuration_sha256'], revision=True)
    require(child.get('version_id') == item['module_version_id'])
    if redraw:
        manifest = child['revision_evidence']
        require(child['request_sha256'] == redraw['request_sha256']
                and child['base_module_reference']['package_sha256'] == redraw['prior_package_sha256']
                and manifest['source'] == redraw['source']
                and [{k: f[k] for k in ('frame_id', 'time_seconds', 'sha256')} for f in manifest['frames']]
                == redraw['evidence'])
    if failed_id:
        require(failed['request'] == child['request'] and failed['revision_evidence'] == child['revision_evidence'])
    _verify_correction_edge(db, run, index, service, parent, child, evidence_state)
    return child


def _prefix(runs,db,run,count,source_configuration=None,*,creation=None):
    from .creative_film_module_contract import predecessor_from_package
    from .hyperframes_film_project import module_identity
    entries=[];previous=None;previous_assets={}
    for index in range(count):
        item=run['items'][index];intent=run['intents']['module:'+str(index)]
        expected = source_configuration['sha256'] if source_configuration is not None else child_configuration(run,'module',index)
        child=_module_child(db,run,intent,expected)
        configuration = source_configuration if source_configuration is not None else child['configuration']
        service = creation if creation is not None else runs._film_service()
        if child['id'] != item['module_operation_id']:
            child = _selected_revision(db, run, index, child, service)
        else:
            require(_redraw_receipt(run, index, item.get('shot_preview') or {}) is None)
        material=service.module_reuse_material(db,run['owner'],item['module_version_id'])
        version,package,assets=(material[k] for k in ('version','package','assets'))
        document,module=package['input_document'],package['result']['module'];context=document['film_context']
        require(child['configuration']==configuration
            and package['profile']['bundle_manifest_sha256']==configuration['bundle_manifest_sha256']
            and child.get('library_binding')==child['request'].get('library_binding')==run.get('library_binding')
            and version['owner']==run['owner'] and version['project_id']==run['project_id']
            and version['scene_id']==item['scene_id'] and version['operation_id']==child['id']==item['module_operation_id']
            and version['id']==child['version_id']==item['module_version_id']
            and version['film_sha256']==run['film_sha256']
            and digest(package)==version['package_sha256']==item['module_package_sha256']
            and child['document']==document and child['input_sha256']==package['input_sha256']==item['module_input_sha256']
            and context['film']==run['film'] and context['film_sha256']==run['film_sha256']
            and context['current_scene_index']==index
            and context['predecessor']==(None if previous is None else predecessor_from_package(previous))
            and document['target']==run['module_targets'][index]
            and document['scene']['scene_id']==item['scene_id']
            and document['scene']['audio_sha256']==item['audio_sha256']
            and document['constraints']['runtime_identity']==configuration['runtime_capabilities']['runtime_identity']
            and module_identity(module)==item['module_sha256'] and module['engine']==item['module_engine'])
        # A shot without a cast of its own can carry the previous shot's
        # immutable art manifest. Only resolve bytes from its verified dependency.
        if entries and entries[-1]['operation_id'] in child.get('resource_dependencies', ()):
            assets = {**previous_assets, **assets}
        require(all(name in assets and hashlib.sha256(assets[name]).hexdigest()==checksum
            for name,checksum in document['assets'].items()))
        previous_assets = {name: assets[name] for name in document['assets']}
        delivery=package['skill_delivery'];binding=run.get('library_binding')
        require(delivery['recipient_owner']==run['owner'] and delivery['consumer_id']=='video-film-module:'+child['id'])
        if binding is not None:
            require([r.get('library_binding') for r in delivery['retrieval_receipts']
                if r.get('source')=='authenticated_wikiskill_release']==[binding])
        entries.append(dict(index=index,scene_id=item['scene_id'],operation_id=child['id'],version_id=version['id'],
            operation_sha256=digest(child),version_sha256=digest(version),package_sha256=digest(package),
            input_sha256=package['input_sha256'],module_sha256=module_identity(module),
            files_sha256=deepcopy(module['files_sha256']),assets_sha256=deepcopy(document['assets'])))
        previous=package
    return entries


def _no_orphans(db,run):
    from .production_export_retry import receipt as export_receipt, verify_previous_render
    from .production_corrective_registration import lineage as corrective_registration
    exported = export_receipt(run) or corrective_registration(run)
    known={intent['key']:None for intent in run['intents'].values() if intent['phase']=='module'}
    # Corrections use a preview-scoped key outside the production-run namespace.
    # Keep the rejected author and the one permitted redraw accountable too.
    redraws = {}
    for index, item in enumerate(run['items']):
        state = item.get('shot_preview') or {}
        receipt = _redraw_receipt(run, index, state)
        if receipt:
            prior = 'shot-preview:' + receipt['preview_id'] + ':correction'
            require(prior not in redraws)
            for entry in (r for r in run['directed_redraws'] if r['index']==index):
                redraws[prior]=entry['prior_operation_id']
                prior=entry['key']
            if state.get('manual_selection_sha256'):
                from .production_revision_selection import selection_for
                state = selection_for(run, index)['previous_state']
            redraws[receipt['key']] = state.get('correction_operation_id')
    seen = set()
    for retry in run.get('module_retries',[]):
        if retry.get('schema')==SCHEMA:
            key = retry['previous_intent']['key']
            if retry['failed_before_local_admission']:
                require(db.execute('SELECT 1 FROM film_module_operations WHERE owner=? AND idem=?',
                    (run['owner'],key)).fetchone() is None)
            else:
                known[key] = retry['previous_operation_id']
            continue
        key=retry.get('previous_intent_key');require(type(key) is str)
        row=db.execute('SELECT id,owner,project_id,scene_id,idem,request_hash,document FROM film_module_operations WHERE owner=? AND idem=?',(run['owner'],key)).fetchone()
        require(row is not None);child=json.loads(row[6]);configuration=child.get('configuration')
        index=next((i for i,item in enumerate(run['items']) if item['scene_id']==retry.get('scene_id')),None)
        require(type(index) is int)
        expected_configuration=child_configuration(run,'module',index)
        require(tuple(row[:5])==(child.get('id'),run['owner'],run['project_id'],retry.get('scene_id'),key)
            and child.get('owner')==run['owner'] and child.get('project_id')==run['project_id']
            and child.get('scene_id')==retry.get('scene_id') and child.get('request_key')==key
            and row[5]==digest(dict(project_id=run['project_id'],scene_id=child['scene_id'],request=child['request']))
            and child.get('request_sha256')==digest(child['request'])
            and child.get('configuration_sha256')==expected_configuration
            and type(configuration) is dict and configuration.get('sha256')==expected_configuration
            and digest({k:v for k,v in configuration.items() if k!='sha256'})==expected_configuration)
        from .production_terminal_module_retry import SCHEMA as TERMINAL_RETRY, verify_failed_child
        if retry.get('schema') == TERMINAL_RETRY:
            verify_failed_child(db, run, retry, child)
            known[key] = child['id']
            continue
        require(child.get('id')==retry.get('previous_operation_id') and child.get('job_id')==retry.get('previous_job_id')
            and child.get('request_sha256')==retry.get('previous_request_sha256')
            and child.get('input_sha256')==retry.get('previous_input_sha256')
            and child.get('status')=='cancelled' and child.get('stop_proven') is True
            and not child.get('cancel_requested') and child.get('submit_attempted') is True
            and child.get('finished_at')==retry.get('previous_finished_at')
            and child.get('deadline_at')==retry.get('previous_deadline_at')
            and child.get('cancel_attempts')==retry.get('previous_cancel_attempts')
            and type(child.get('cancel_attempts')) is int and child['cancel_attempts']>0
            and child.get('next_cancel_at',0)>child['deadline_at']
            and child.get('version_id') is None and retry.get('stop_proven') is True
            and child['created_at']<child['deadline_at']<=child['finished_at'])
        known[key]=child['id']
    prefix='production-run:'+run['id']+':'
    for row in db.execute('SELECT id,owner,idem,document FROM film_module_operations WHERE project_id=?',
            (run['project_id'],)):
        child=json.loads(row[3])
        for key in {row[2], child.get('request_key', '')}:
            if not key.startswith('shot-preview:'):
                continue
            original, separator, suffix = key.partition(':correction')
            if not separator:
                continue
            if original + separator not in redraws:
                if not suffix.startswith(':redraw:'):
                    continue
                source = (child.get('revision_evidence') or {}).get('source', {})
                if source.get('run_id') != run['id'] and not db.execute(
                        'SELECT 1 FROM production_shot_previews WHERE id=? AND run_id=?',
                        (original[len('shot-preview:'):], run['id'])).fetchone():
                    continue
            require(key in redraws and key not in seen and row[1] == run['owner']
                    and key == row[2] == child.get('request_key') and row[0] == child.get('id')
                    and (redraws[key] is None or redraws[key] == row[0]),
                    'production_run_module_preparation_orphan_child')
            seen.add(key)
        if row[2].startswith(prefix) or child.get('request_key','').startswith(prefix):
            require(row[1]==run['owner'] and row[2] in known and (known[row[2]] is None or known[row[2]]==row[0]),
                'production_run_module_preparation_orphan_child')
    require(all(key in seen for key, identity in redraws.items() if identity is not None),
            'production_run_module_preparation_orphan_child')
    for row in db.execute('SELECT id,owner,project_id,idem,request_hash,document FROM film_render_operations WHERE project_id=?',
            (run['project_id'],)):
        child=json.loads(row[5]);request=child.get('request',{})
        if request.get('production_run_id')!=run['id'] and not row[3].startswith(prefix):continue
        if exported is not None and row[0] == exported['previous_operation_id']:
            verify_previous_render(db,run,exported)
            continue
        intent=run['intents'].get('draft');configuration=child.get('configuration')
        require(type(intent) is dict and intent.get('phase')=='draft' and intent.get('index') is None
            and child.get('kind')=='render'
            and tuple(row[:4])==(child.get('id'),run['owner'],run['project_id'],intent['key'])
            and child.get('owner')==run['owner'] and child.get('project_id')==run['project_id']
            and child.get('request_key')==intent['key']
            and row[4]==digest(dict(project_id=run['project_id'],request=request))
            and child.get('request_sha256')==intent.get('request_sha256')==digest(request)
            and request.get('production_run_id')==run['id']
            and request.get('film')==run['film'] and request.get('film_sha256')==child.get('film_sha256')==run['film_sha256']
            and request.get('module_version_ids')==[i['module_version_id'] for i in run['items']]
            and request.get('module_targets')==run['module_targets']
            and type(configuration) is dict and configuration.get('sha256')==child.get('configuration_sha256')
                ==request.get('configuration_sha256')==child_configuration(run,'draft')
            and digest({k:v for k,v in configuration.items() if k!='sha256'})==configuration['sha256']
            and child.get('status') in {'queued','submitting','running','cancelling','completed','failed','cancelled','timed_out','needs_input'}
            and (child['status'] in {'queued','submitting','running','cancelling'} or child.get('stop_proven') is True),
            'production_run_module_preparation_orphan_render')


def _recording_plan(run):
    require(not run.get('resource_authoring') and not any(run.get('prepared_resource_references',{}).values()))
    plan=run.get('resource_plan')
    if plan is None:return None
    scenes={scene['id']:scene for scene in run['frozen']['scenes']}
    from .audio_store import narration_binding
    require(type(plan) is dict and type(plan.get('nodes')) is list and len(plan['nodes'])==len(scenes))
    ids=[]
    for node in plan['nodes']:
        inputs=node.get('inputs',{});scene_id=inputs.get('scene_id');ids.append(scene_id)
        require(scene_id in scenes and node.get('kind')=='narration' and node.get('producer')=='verified-recording'
            and node.get('dependencies')==[] and inputs.get('input_sha256')==narration_binding(scenes[scene_id]['audio_input']))
    require(set(ids)==set(scenes) and len(ids)==len(set(ids)))
    return digest(plan)


def _verify_same_configuration_recording_ledger(runs, run, plan_sha256, source, target):
    # Legacy runs without a resource plan relied on the original WAV and prefix checks.
    if source != target or (plan_sha256 is None and 'resource_plan_registration' not in run):
        return
    code = 'production_run_module_recovery_resources_unverified'
    registration = run.get('resource_plan_registration')
    require(runs.resource_stage is not None and plan_sha256 is not None
            and isinstance(registration, dict) and registration.get('status') == 'registered'
            and registration.get('operation_id') == run['id']
            and registration.get('request_sha256') == plan_sha256, code)
    ledger = runs.resource_stage.ledger
    try:
        view = ledger.get(run['owner'], run['id'])
    except ServiceError as error:
        if error.code != 'resource_plan_not_found':
            raise
        raise ServiceError(code, 409) from error
    definitions = {node['id']: node for node in run['resource_plan']['nodes']}
    recordings = {item['scene_id']: item for item in run['items']}
    require(view.get('project_id') == run['project_id'] and view.get('request_sha256') == plan_sha256
            and view.get('status') == 'completed' and view.get('stop_proven') is True
            and view['usage']['attempts'] == 0 and len(definitions) == len(recordings)
            and set(view['nodes']) == set(definitions), code)
    for node_id, definition in definitions.items():
        node = view['nodes'][node_id]
        item = recordings[definition['inputs']['scene_id']]
        content = (node.get('output') or {}).get('content', {})
        require(node.get('definition') == definition and node.get('status') == 'completed'
                and node.get('stop_proven') is True and node.get('attempts') == []
                and node['task'] is None and content.get('scene_id') == item['scene_id']
                and content.get('audio_version_id') == item['audio_version_id']
                and content.get('audio_sha256') == item['audio_sha256']
                and content.get('input_sha256') == definition['inputs']['input_sha256'], code)


def inspect_preparation(runs,db,run,project):
    require(run.get('status')=='failed' and run.get('phase')=='module' and run.get('error') in PREPARATION_ERRORS
        and run.get('renderer_mode')=='hyperframes-film' and run.get('audio_mode','narration')=='narration'
        and not any(run.get(k) for k in ('draining','blocked_reason','cancel_requested','draft_render_id'))
        and run.get('finished_at') is not None
        and not any(k in run for k in ('module_reuse','audio_reuse','source_runtime_admission_receipt')),
        'production_run_module_preparation_resume_unavailable')
    require(runs._matches(run,project,db),'production_run_inputs_changed')
    require(digest(run['frozen'])==run['binding_sha256'] and digest(run['film'])==run['film_sha256'])
    require(run['module_targets']==runs._module_targets(run['id'],len(run['items'])))
    resource_plan_sha256=_recording_plan(run)
    index=next((i for i,item in enumerate(run['items']) if not item.get('module_version_id')),None)
    require(type(index) is int and 0 <= index < len(run['items']))
    failed_operation_id = run['items'][index].get('module_operation_id')
    prepared_child = failed_operation_id is not None and run['error'] == FIRST_MODULE_PREFLIGHT_ERROR
    require(prepared_child or (index == 0) == (run['error'] == FIRST_MODULE_PREFLIGHT_ERROR))
    intent=run['intents'].get('module:'+str(index))
    require(type(intent) is dict and intent.get('phase')=='module' and intent.get('index')==index
        and not intent.get('active') and type(intent.get('request')) is dict
        and set(intent['request'])=={'expected_revision'}
        and (prepared_child or failed_operation_id is None)
        and not any(item.get('module_operation_id') or item.get('module_version_id') for item in run['items'][index+1:])
        and all(name.startswith('audio:') or name.startswith('module:') for name in run['intents'])
        and not any('module:'+str(i) in run['intents'] for i in range(index+1,len(run['items']))))
    require(not any(r.get('schema')==SCHEMA for r in run.get('module_retries',[])),
        'production_run_module_preparation_resume_exhausted')
    if not prepared_child:
        require(db.execute('SELECT 1 FROM film_module_operations WHERE owner=? AND idem=?',
            (run['owner'],intent['key'])).fetchone() is None, 'production_run_module_preparation_admission_exists')
    _no_orphans(db,run)
    recordings=_recordings(runs,db,run)
    target=deepcopy(runs._film_service().configuration)
    source = target
    if index > 0:
        first=db.execute('SELECT document FROM film_module_operations WHERE owner=? AND idem=?',
            (run['owner'],run['intents']['module:0']['key'])).fetchone()
        require(first is not None)
        source=json.loads(first[0])['configuration']
    require(type(source) is dict and source.get('sha256')==run['film_creation_configuration']['configuration_sha256'],
        'production_run_module_preparation_configuration_changed')
    preparation_configuration(source, target, index, prepared_child=prepared_child)
    _verify_same_configuration_recording_ledger(runs, run, resource_plan_sha256, source, target)
    entries=_prefix(runs,db,run,index,source)
    previous_request=runs._film_module_request(run,index,intent['request']['expected_revision'])
    require(digest(previous_request)==intent.get('request_sha256'))
    failed_child = None
    if prepared_child:
        failed_child = _prepared_child(runs, db, run, intent, source, previous_request)
        require(failed_child['id'] == failed_operation_id)
    return dict(index=index,intent=deepcopy(intent),recordings=recordings,prefix=entries,
        source_configuration=source,target_configuration=target,previous_request=previous_request,
        resource_plan_sha256=resource_plan_sha256,failed_child=failed_child)


def verify_before_admission(runs,db,run):
    receipt=recovery_receipt(run)
    if receipt is None:return
    from .production_export_retry import receipt as export_receipt
    exported = export_receipt(run)
    actual = runs._film_service().configuration if exported is None else exported['source_configuration']
    require(actual==receipt['target_configuration'])
    request=runs._film_module_request(run,receipt['prefix_count'],receipt['previous_intent']['request']['expected_revision'])
    request['configuration_sha256']=receipt['source_configuration']['sha256']
    require(digest(request)==receipt['previous_request_sha256'])
    if not receipt['failed_before_local_admission']:
        failed_child = _prepared_child(runs, db, run, receipt['previous_intent'], receipt['source_configuration'], request)
        require(failed_child['id'] == receipt['previous_operation_id']
                and digest(failed_child) == receipt['previous_operation_sha256'])
    plan_sha256 = _recording_plan(run)
    require(plan_sha256 == receipt['resource_plan_sha256'])
    _verify_same_configuration_recording_ledger(
        runs, run, plan_sha256, receipt['source_configuration'], receipt['target_configuration'])
    require(_recordings(runs,db,run)==receipt['recordings']
        and _prefix(runs,db,run,receipt['prefix_count'],receipt['source_configuration'])==receipt['prefix'])
    _no_orphans(db,run)


def resume_preparation(runs,db,run,project,expected_revision,idem):
    from uuid import uuid4
    import time
    material=inspect_preparation(runs,db,run,project)
    for row in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
            (run['owner'],run['project_id'],run['id'])):
        require(not runs._unfinished(json.loads(row[0])),'production_run_in_progress')
    runs._require_idle_project_children(db,run['project_id'])
    index=material['index'];name='module:'+str(index);item=run['items'][index]
    key='production-run:'+run['id']+':'+name+':preparation:'+uuid4().hex
    request=deepcopy(material['previous_request']);request['configuration_sha256']=material['target_configuration']['sha256']
    receipt=dict(schema=SCHEMA,run_id=run['id'],owner=run['owner'],project_id=run['project_id'],
        request_id=idem,expected_revision=expected_revision,scene_id=item['scene_id'],created_at=time.time(),
        source_run_sha256=digest(run),binding_sha256=run['binding_sha256'],film_sha256=run['film_sha256'],
        library_binding=deepcopy(run.get('library_binding')),prefix_count=index,prefix=material['prefix'],
        recordings=material['recordings'],source_configuration=material['source_configuration'],
        target_configuration=material['target_configuration'],previous_intent=material['intent'],
        resource_plan_sha256=material['resource_plan_sha256'],
        previous_request_sha256=material['intent']['request_sha256'],replacement_intent_key=key,
        previous_error=run['error'],previous_finished_at=run['finished_at'],
        failed_before_local_admission=True,previous_operation_id=None,previous_job_id=None,
        stop_proof_claimed=False,work_budget=dict(new_recordings=0,reused_recordings=len(run['items']),
            reused_scene_modules=index,new_scene_modules=len(run['items'])-index,whole_film_renders=1))
    if failed_child := material['failed_child']:
        receipt.update(failed_before_local_admission=False, previous_operation_id=failed_child['id'],
                       previous_operation_sha256=digest(failed_child), stop_proof_claimed=True)
    receipt['sha256']=digest(receipt)
    run.setdefault('module_retries',[]).append(receipt)
    run['film_creation_configuration']['configuration_sha256']=material['target_configuration']['sha256']
    run['intents'][name]=dict(phase='module',index=index,key=key,request=None,active=False,
        previous_content_sha256=digest({k:v for k,v in request.items() if k!='expected_revision'}))
    item.update(status='queued',module_status='queued',module_operation_id=None,error=None)
    run.update(status='queued',error=None,finished_at=None)
    verify_before_admission(runs,db,run)
    runs._write(db,run)
    return runs.public(run,current=True)
