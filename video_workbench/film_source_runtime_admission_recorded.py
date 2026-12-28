"""Execution-only authority for exact recorded modules on one original run.

This operator-owned policy does not replace the author configuration, authorize
an author, alter a package, reuse the unrelated twelve-scene policy, or create
technical evidence. Actual execution evidence must be independently collected.
"""
from copy import deepcopy
import hashlib
import math
import re

from agent_service.contracts import canonical_bytes,digest
from agent_service.profiles.video_animation_film_module_contract import validate_author_film
from .animation_runtime_capabilities import validate_runtime_capabilities
from .hyperframes_film_browser import HOST_NAMES
from .hyperframes_film_limits import EXPLICIT_SHORT_STREAM_MAX_TIMEOUT_SECONDS
from .hyperframes_film_snapshot import _release

SCHEMA='video.film-recorded-export-admission.v1'
RECEIPT_SCHEMA='video.film-recorded-export-receipt.v1'
CONFIGURATION_SCHEMA='video.film-recorded-export-configuration.v1'
SCOPE='exact-completed-recorded-module-film-export-only'
CAPTURE_MODE='streaming-png-v2'
BUDGET=dict(new_scene_modules=0,new_recordings=0,whole_film_renders=1,
    max_timeout_seconds=EXPLICIT_SHORT_STREAM_MAX_TIMEOUT_SECONDS)
EVIDENCE_FIELDS=frozenset({'runtime_delta','short_stream_completion','cancellation',
    'source_determinism','source_inventory'})
MODULE_FIELDS=frozenset({'scene_id','operation_id','version_id','package_sha256',
    'input_sha256','result_sha256','module_sha256','configuration_sha256'})
RECORDING_FIELDS=frozenset({'scene_id','audio_version_id','audio_sha256','audio_seconds','bytes',
    'input_sha256','operation_id','operation_sha256','version_metadata_sha256'})
SOURCE_FIELDS=frozenset({'owner','project_id','run_id','run_sha256','binding_sha256','film_sha256',
    'film','library_binding','render_id','snapshot_sha256','render_operation_sha256','configuration',
    'configurations','runtime_identity','execution_admission_sha256','modules','recordings'})
TARGET_FIELDS=frozenset({'image','runtime_identity','runtime_fingerprint','trusted_host_sha256',
    'runtime_capabilities','execution_admission_sha256'})
MAX_BYTES=512*1024


def require(value,code='film_recorded_export_admission_invalid'):
    from .film_source_runtime_admission import require as checked
    checked(value,code)


def exact(a,b):return canonical_bytes(a)==canonical_bytes(b)
def checksum(value):require(type(value) is str and re.fullmatch('[0-9a-f]{64}',value) is not None)
def identifier(value):require(type(value) is str and 0<len(value)<=100)
def is_policy(value):return type(value) is dict and value.get('schema')==SCHEMA


def author_configuration(value):
    """Validate old author bytes, retaining an old policy as inert history."""
    from .film_source_runtime_admission import _configuration,validate_policy as original_policy,SCHEMA as OLD_SCHEMA
    require(type(value) is dict and value.get('sha256')==digest({k:v for k,v in value.items() if k!='sha256'}))
    normalized=deepcopy(value);historical=normalized.pop('source_runtime_admission',None)
    if historical is not None:
        require(type(historical) is dict and historical.get('schema')==OLD_SCHEMA)
        original_policy(historical)
    normalized['sha256']=digest({k:v for k,v in normalized.items() if k!='sha256'})
    _configuration(normalized)
    return deepcopy(value)


def validate_policy(value):
    require(type(value) is dict and set(value)=={'schema','status','scope','source','target',
        'host_delta','capture_mode','budget','evidence','sha256'} and value.get('schema')==SCHEMA
        and value['status']=='admitted' and value['scope']==SCOPE and value['capture_mode']==CAPTURE_MODE
        and type(value['budget']) is dict and set(value['budget'])==set(BUDGET)
        and all(type(value['budget'][key]) is int for key in BUDGET)
        and all(value['budget'][key]==BUDGET[key] for key in ('new_scene_modules','new_recordings','whole_film_renders'))
        and len(canonical_bytes(value))<=MAX_BYTES
        and value['sha256']==digest({k:v for k,v in value.items() if k!='sha256'}))
    source,target=value['source'],value['target']
    require(type(source) is dict and set(source)==SOURCE_FIELDS and type(target) is dict and set(target)==TARGET_FIELDS)
    for name in ('owner','project_id','run_id','render_id'):identifier(source[name])
    for name in ('run_sha256','binding_sha256','film_sha256','snapshot_sha256','render_operation_sha256',
                 'execution_admission_sha256'):checksum(source[name])
    checksum(target['execution_admission_sha256'])
    configuration=author_configuration(source['configuration'])
    before=configuration['runtime_capabilities']['runtime_identity']
    require(exact(before,source['runtime_identity'])
        and before['admission_id']=='hyperframes-film-execution-v1@'+source['execution_admission_sha256'])
    runtime,hosts=_release(target['runtime_fingerprint'],target['image'],target['trusted_host_sha256'])
    caps=validate_runtime_capabilities(target['runtime_capabilities']);after=caps['runtime_identity']
    require(exact(target['runtime_identity'],after)
        and after['admission_id']=='hyperframes-film-execution-v1@'+target['execution_admission_sha256']
        and after['image_digest']==runtime['image_digest']!=before['image_digest']
        and after['engine_runtime_sha256']==before['engine_runtime_sha256']==runtime['engine_runtime_sha256']
        and after['host_sha256']==digest(hosts)
        and exact({k:v for k,v in configuration['runtime_fingerprint'].items() if k!='image_digest'},
                  {k:v for k,v in runtime.items() if k!='image_digest'})
        and exact({k:v for k,v in configuration['runtime_capabilities'].items() if k!='runtime_identity'},
                  {k:v for k,v in caps.items() if k!='runtime_identity'}))
    original_hosts=configuration['trusted_host_sha256']
    require(set(original_hosts)==set(hosts)==HOST_NAMES and exact(value['host_delta'],[
        dict(file=name,source_sha256=original_hosts[name],target_sha256=hosts[name])
        for name in sorted(HOST_NAMES) if original_hosts[name]!=hosts[name]]))
    configurations=source['configurations']
    require(type(configurations) is dict and 1<=len(configurations)<=24
        and exact(configurations.get(configuration['sha256']),configuration))
    from agent_service.profiles.video_animation_film_module import HISTORICAL_BUNDLES
    admitted_bundles={row[1] for row in HISTORICAL_BUNDLES.values()}
    for key,item in configurations.items():
        checksum(key);item=author_configuration(item)
        require(key==item['sha256'] and item['bundle_manifest_sha256'] in admitted_bundles
            and exact({k:v for k,v in item.items() if k not in {'sha256','bundle_manifest_sha256'}},
                      {k:v for k,v in configuration.items() if k not in {'sha256','bundle_manifest_sha256'}}))
    film=source['film'];validate_author_film(film,source['film_sha256'],explicit=False)
    count=len(film['scenes'])
    require(1<=count<=24 and 0<film['total_seconds']<=configuration['max_seconds']
        and film['project_id']==source['project_id'] and film['content_binding_sha256']==source['binding_sha256']
        and all(row.get('clock_source')!='silent' for row in film['scenes']))
    library=source['library_binding']
    require(library is None or type(library) is dict)
    if library is not None:
        require(library.get('use_wikiskill') is True and type(library.get('release_sequence')) is int and library['release_sequence']>0)
        checksum(library.get('release_sha256'));identifier(library.get('release_id'))
    from .hyperframes_film_limits import LEGACY_MAX_FRAMES,MAX_TIMEOUT_SECONDS
    maximum=EXPLICIT_SHORT_STREAM_MAX_TIMEOUT_SECONDS if round(film['total_seconds']*24)<=LEGACY_MAX_FRAMES else MAX_TIMEOUT_SECONDS
    require(type(value['budget']['max_timeout_seconds']) is int and 1<=value['budget']['max_timeout_seconds']<=maximum)
    modules,recordings=source['modules'],source['recordings']
    require(type(modules) is list and type(recordings) is list and len(modules)==len(recordings)==count)
    for index,(module,audio,scene) in enumerate(zip(modules,recordings,film['scenes'])):
        require(type(module) is dict and set(module)==MODULE_FIELDS
            and type(audio) is dict and set(audio)==RECORDING_FIELDS)
        for key in ('scene_id','operation_id','version_id'):identifier(module[key])
        for key in MODULE_FIELDS-{'scene_id','operation_id','version_id'}:checksum(module[key])
        for key in ('scene_id','operation_id','audio_version_id'):identifier(audio[key])
        for key in ('audio_sha256','input_sha256','operation_sha256','version_metadata_sha256'):checksum(audio[key])
        require(module['scene_id']==audio['scene_id']==scene['scene_id']
            and module['configuration_sha256'] in configurations
            and type(audio['bytes']) is int and audio['bytes']>44
            and type(audio['audio_seconds']) in (int,float) and math.isfinite(audio['audio_seconds'])
            and audio['audio_seconds']>0 and audio['audio_seconds']==scene['audio_seconds']
            and audio['audio_sha256']==scene['audio_sha256'] and audio['audio_version_id']==scene['audio_version_id'])
    for rows,key in ((modules,'scene_id'),(modules,'operation_id'),(modules,'version_id'),
                     (recordings,'audio_version_id'),(recordings,'operation_id')):
        require(len({row[key] for row in rows})==count)
    evidence=value['evidence'];require(type(evidence) is dict and set(evidence)==EVIDENCE_FIELDS)
    for row in evidence.values():
        require(type(row) is dict and set(row)=={'reference','sha256'} and type(row['reference']) is str
            and 0<len(row['reference'])<=200 and re.fullmatch(r'[A-Za-z0-9_-]+\.json',row['reference']))
        checksum(row['sha256'])
    return deepcopy(value)


def execution_configuration(policy):
    policy=validate_policy(policy)
    value=dict(schema=CONFIGURATION_SCHEMA,author_configuration_sha256=policy['source']['configuration']['sha256'],
        policy_sha256=policy['sha256'],capture_mode=CAPTURE_MODE,**deepcopy(policy['target']))
    value['sha256']=digest(value)
    return value


def validate_target_configuration(policy,configuration,*,execution_admission_sha256=None):
    policy=validate_policy(policy)
    require(exact(configuration,execution_configuration(policy)),'film_recorded_export_target_configuration_mismatch')
    if execution_admission_sha256 is not None:
        require(execution_admission_sha256==policy['target']['execution_admission_sha256'])
    return policy


def validate_source_run(policy,run):
    policy=validate_policy(policy);source=policy['source']
    require(type(run) is dict and run.get('id')==source['run_id'] and digest(run)==source['run_sha256']
        and run.get('owner')==source['owner'] and run.get('project_id')==source['project_id']
        and run.get('status')=='failed' and run.get('phase')=='draft'
        and not any(run.get(key) for key in ('draining','blocked_reason','cancel_requested'))
        and run.get('renderer_mode')=='hyperframes-film' and run.get('audio_mode','narration')=='narration'
        and run.get('draft_render_id')==source['render_id']
        and run.get('render_snapshot_sha256') in (None,source['snapshot_sha256'])
        and exact(run.get('film'),source['film']) and run.get('film_sha256')==source['film_sha256']
        and exact(run.get('library_binding'),source['library_binding'])
        and run.get('binding_sha256')==source['binding_sha256']==digest(run.get('frozen'))
        and run.get('film_creation_configuration',{}).get('configuration_sha256')==source['configuration']['sha256'],
        'film_recorded_export_source_mismatch')
    items=run.get('items');require(type(items) is list and len(items)==len(source['modules']))
    for item,module,audio in zip(items,source['modules'],source['recordings']):
        require(item.get('status')==item.get('module_status')=='completed'
            and all(item.get(k)==module[v] for k,v in (('scene_id','scene_id'),('module_operation_id','operation_id'),
                ('module_version_id','version_id'),('module_package_sha256','package_sha256'),
                ('module_input_sha256','input_sha256'),('module_sha256','module_sha256')))
            and all(item.get(k)==audio[k] for k in ('scene_id','audio_version_id','audio_sha256','audio_seconds'))
            and item.get('audio_operation_id')==audio['operation_id'],'film_recorded_export_source_mismatch')
    return policy


def _receipt(policy,target_run_id,configuration_sha256,key):
    source=policy['source'];require(target_run_id==source['run_id'])
    checksum(configuration_sha256)
    require(type(key) is str and re.fullmatch('production-run:'+re.escape(target_run_id)+r':draft:retry:[0-9a-f]{32}',key),
        'film_recorded_export_intent_required')
    value=dict(schema=RECEIPT_SCHEMA,policy_sha256=policy['sha256'],source_run_id=source['run_id'],
        source_run_sha256=source['run_sha256'],source_snapshot_sha256=source['snapshot_sha256'],
        source_render_operation_sha256=source['render_operation_sha256'],source_configuration_sha256=source['configuration']['sha256'],
        source_runtime_identity=deepcopy(source['runtime_identity']),target_runtime_identity=deepcopy(policy['target']['runtime_identity']),
        target_run_id=target_run_id,target_configuration_sha256=configuration_sha256,owner=source['owner'],
        project_id=source['project_id'],film_sha256=source['film_sha256'],export_intent_key=key,capture_mode=CAPTURE_MODE,
        module_package_sha256s=[row['package_sha256'] for row in source['modules']],
        module_configuration_sha256s=[row['configuration_sha256'] for row in source['modules']],
        recording_sha256s=[row['audio_sha256'] for row in source['recordings']],reused_scene_modules=len(source['modules']),**policy['budget'])
    value['sha256']=digest(value)
    return value


def make_receipt(policy,source_run,target_run_id,configuration,*,export_intent_key):
    policy=validate_target_configuration(policy,configuration);validate_source_run(policy,source_run)
    return _receipt(policy,target_run_id,configuration['sha256'],export_intent_key)


def validate_receipt(policy,receipt,*,target_run_id,target_configuration_sha256,film_sha256=None,export_intent_key=None):
    policy=validate_policy(policy);require(type(receipt) is dict)
    key=receipt.get('export_intent_key') if export_intent_key is None else export_intent_key
    require(exact(receipt,_receipt(policy,target_run_id,target_configuration_sha256,key))
        and target_configuration_sha256==execution_configuration(policy)['sha256']
        and (film_sha256 is None or film_sha256==policy['source']['film_sha256']),
        'film_recorded_export_receipt_mismatch')
    return deepcopy(receipt)


def validate_packages(policy,receipt,packages,*,film,module_targets,target_run_id,target_configuration_sha256):
    from .creative_film_module_contract import validate_module_package
    from .hyperframes_film_project import module_identity
    policy=validate_policy(policy);source=policy['source']
    validate_receipt(policy,receipt,target_run_id=target_run_id,target_configuration_sha256=target_configuration_sha256,
        film_sha256=digest(film))
    require(exact(film,source['film']) and type(packages) is list and len(packages)==len(module_targets)==len(source['modules']))
    for index,(package,row) in enumerate(zip(packages,source['modules'])):
        package=validate_module_package(package);document=package['input_document']
        require(digest(package)==row['package_sha256'] and package['input_sha256']==row['input_sha256']
            and package['result_sha256']==row['result_sha256']
            and exact(document['constraints']['runtime_identity'],source['runtime_identity'])
            and document['scene']['scene_id']==row['scene_id']
            and document['film_context']['current_scene_index']==index and exact(document['film_context']['film'],film)
            and exact(document['target'],module_targets[index])
            and document['skill_catalog']['recipient_owner']==source['owner']
            and package['profile']['bundle_manifest_sha256']==source['configurations'][row['configuration_sha256']]['bundle_manifest_sha256']
            and module_identity(package['result']['module'])==row['module_sha256'],
            'film_recorded_export_package_scope_mismatch')
    return deepcopy(source['runtime_identity'])


def validate_recordings(policy,recordings):
    from .speech import inspect_wav
    policy=validate_policy(policy);require(type(recordings) is list and len(recordings)==len(policy['source']['recordings']))
    for raw,expected in zip(recordings,policy['source']['recordings']):
        require(type(raw) is dict and raw.get('scene_id')==expected['scene_id']
            and raw.get('audio_version_id')==expected['audio_version_id']
            and raw.get('sha256')==expected['audio_sha256'] and type(raw.get('data')) is bytes
            and len(raw['data'])==expected['bytes'] and hashlib.sha256(raw['data']).hexdigest()==expected['audio_sha256']
            and inspect_wav(raw['data']).duration_seconds==expected['audio_seconds'],
            'film_recorded_export_recording_scope_mismatch')
    return True
