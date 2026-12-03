"""Offline checks for deployment isolation, persistence and credential handling."""
from dataclasses import replace
import json

import pytest

from video_workbench.deploy.render import Settings, main, render


@pytest.fixture
def settings():
    return Settings(
        image='registry.example.com:5000/studio/video-workbench:latest',
        image_digest='sha256:' + 'a' * 64,
        release_id='abcdef123456',
        allowed_hosts=['studio.example.com'],
        proxy_namespace='identity',
        proxy_labels={'app': 'studio-proxy', 'role': 'authenticated'},
        storage_class='ceph-rbd',
    )


def resource(document, kind, namespace='video-workbench'):
    return next(item for item in document['items'] if item['kind'] == kind
                and item['metadata'].get('namespace') == namespace)


@pytest.mark.parametrize('publication_mode', [None, 'automatic', 'reviewed'])
def test_narrative_deployment_projects_asr_and_model_with_scoped_egress(settings, publication_mode):
    document = render(replace(settings, narrative_enabled=True, narrative_model='custom-guarded',
                              narrative_publication_mode=publication_mode))
    template = resource(document, 'Deployment')['spec']['template']
    assert template['metadata']['labels']['llm-client'] == 'true'
    container, = template['spec']['containers']
    env = {row['name']: row['value'] for row in container['env']}
    assert env['VIDEO_NARRATIVE_LEARNING_ENABLED'] == '1'
    assert env.get('VIDEO_NARRATIVE_PUBLICATION_MODE') == publication_mode
    assert env['VIDEO_NARRATIVE_SOURCE_DNS'] == 'alidns'
    assert env['LLM_BASE_URL'] == 'http://llm-service.llm.svc.cluster.local'
    assert env['LLM_SERVICE_TOKEN_FILE'] == '/run/secrets/video-narrative-llm/token'
    volumes = {row['name']: row for row in template['spec']['volumes']}
    assert volumes['narrative-asr']['persistentVolumeClaim'] == {'claimName': 'video-narrative-asr', 'readOnly': True}
    assert volumes['narrative-llm-token']['secret']['items'] == [{'key': 'LLM_SERVICE_TOKEN', 'path': 'token'}]
    egress, = [row['spec'] for row in document['items'] if row['metadata']['name'] == 'video-workbench-narrative-egress']
    assert egress['policyTypes'] == ['Egress']
    assert egress['podSelector']['matchLabels'] == {'app.kubernetes.io/name': 'video-workbench', 'llm-client': 'true'}
    model, media = egress['egress']
    assert model['to'] == [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'llm'}},
                           'podSelector': {'matchLabels': {'app': 'llm-service'}}}]
    assert model['ports'] == [{'protocol': 'TCP', 'port': 8000}]
    assert media['ports'] == [{'protocol': 'TCP', 'port': 443}]
    assert '198.18.0.0/15' in media['to'][0]['ipBlock']['except']
    assert all(row['metadata']['name'] != 'video-workbench-narrative-egress' for row in render(settings)['items'])
    with pytest.raises(ValueError, match='model alias'):
        render(replace(settings, narrative_enabled=True))


def test_explanation_deployment_is_explicit_and_shares_existing_agent_boundary(settings):
    original = resource(render(settings), 'Deployment')['spec']['template']['spec']
    changed = resource(render(replace(settings, explanation_enabled=True,
                              explanation_profile_revision='review-2')), 'Deployment')['spec']['template']['spec']
    before, after = original['containers'][0], changed['containers'][0]
    assert not any(e['name'].startswith('VIDEO_EXPLANATION_') for e in before['env'])
    env = {e['name']: e.get('value') for e in after['env']}
    assert env['VIDEO_EXPLANATION_ENABLED'] == '1'
    assert env['VIDEO_EXPLANATION_PROFILE_REVISION'] == 'review-2'
    assert before['volumeMounts'] == after['volumeMounts']
    assert original['volumes'] == changed['volumes']


@pytest.mark.parametrize('changes', [dict(explanation_enabled='1'),
    dict(explanation_profile_revision=''), dict(explanation_profile_revision='bad revision')])
def test_invalid_explanation_deployment_fails_before_rendering(settings, changes):
    with pytest.raises(ValueError):
        render(replace(settings, **changes))


def test_motion_uses_http_executor_without_cluster_credentials(settings):
    document = render(replace(settings, motion_enabled=True, render_enabled=True,
                              motion_executor_namespace='render-control', motion_executor_service='execute',
                              motion_token_secret='motion-caller', motion_runtime_config_map='pinned-motion'))
    pod = resource(document, 'Deployment')['spec']['template']['spec']
    container, = pod['containers']
    env = {item['name']: item['value'] for item in container['env']}
    assert env['VIDEO_MOTION_RENDER_URL'] == 'http://execute.render-control.svc.cluster.local:8001'
    assert env['VIDEO_MOTION_RENDER_TOKEN_FILE'] == '/run/secrets/video-motion/token'
    assert env['VIDEO_MOTION_RUNTIME_FILE'] == '/etc/video-motion/runtime.json'
    assert not any(key.startswith('VIDEO_MOTION_K8S_') for key in env)
    assert pod['automountServiceAccountToken'] is False
    assert not any('projected' in volume or 'hostPath' in volume for volume in pod['volumes'])
    token = next(v for v in pod['volumes'] if v['name'] == 'motion-token')
    assert token['secret']['secretName'] == 'motion-caller'
    assert token['secret']['items'] == [{'key': 'token', 'path': 'token'}]
    runtime = next(v for v in pod['volumes'] if v['name'] == 'motion-runtime')
    assert runtime['configMap']['name'] == 'pinned-motion'
    rule = resource(document, 'NetworkPolicy')['spec']['egress'][-1]
    assert rule == {'to': [{
        'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'render-control'}},
        'podSelector': {'matchLabels': {'app.kubernetes.io/name': 'video-motion-executor'}},
    }], 'ports': [{'protocol': 'TCP', 'port': 8001}]}
    assert not any(item['kind'] in {'Secret', 'Role', 'RoleBinding', 'ServiceAccount'} for item in document['items'])
    baseline = resource(render(settings), 'Deployment')['spec']['template']['spec']['containers'][0]
    assert not any(e['name'].startswith('VIDEO_MOTION_') for e in baseline['env'])


@pytest.mark.parametrize('changes', [dict(motion_enabled='1'), dict(motion_enabled=True),
    dict(motion_profile_revision='bad revision'),
    dict(motion_enabled=True, render_enabled=True, motion_executor_namespace='bad/name'),
    dict(motion_enabled=True, render_enabled=True, motion_token_secret='secret/token'),
    dict(motion_enabled=True, render_enabled=True, motion_runtime_config_map='bad/name')])
def test_invalid_motion_deployment_is_rejected(settings, changes):
    with pytest.raises(ValueError):
        render(replace(settings, **changes))


def test_process_is_opt_in_with_existing_agent_and_renderer_boundaries(settings):
    base = replace(settings, motion_enabled=True, render_enabled=True)
    before = render(base)
    after = render(replace(base, process_enabled=True, process_profile_revision='reviewed-1'))
    old = resource(before, 'Deployment')['spec']['template']['spec']
    new = resource(after, 'Deployment')['spec']['template']['spec']
    assert old['volumes'] == new['volumes']
    assert old['containers'][0]['volumeMounts'] == new['containers'][0]['volumeMounts']
    assert not any(e['name'].startswith('VIDEO_PROCESS_') for e in old['containers'][0]['env'])
    env = {e['name']: e.get('value') for e in new['containers'][0]['env']}
    assert env['VIDEO_PROCESS_ENABLED'] == '1'
    assert env['VIDEO_PROCESS_PROFILE_REVISION'] == 'reviewed-1'
    assert resource(before, 'NetworkPolicy') == resource(after, 'NetworkPolicy')


@pytest.mark.parametrize('changes', [dict(process_enabled='1'), dict(process_enabled=True),
    dict(process_profile_revision=''), dict(process_profile_revision='bad/name')])
def test_process_invalid_deployment_is_rejected(settings, changes):
    with pytest.raises(ValueError):
        render(replace(settings, **changes))


def test_sqlite_is_single_coordinator_with_durable_writable_data(settings):
    document = render(settings)
    deployment = resource(document, 'Deployment')['spec']
    pod = deployment['template']['spec']
    container, = pod['containers']
    pvc = resource(document, 'PersistentVolumeClaim')['spec']
    assert deployment['replicas'] == 1
    assert deployment['strategy'] == {'type': 'Recreate'}
    assert '--local' not in container['args']
    assert pod['securityContext']['runAsUser'] == pod['securityContext']['fsGroup'] == 10001
    assert container['securityContext']['readOnlyRootFilesystem'] is True
    data = next(volume for volume in pod['volumes'] if volume['name'] == 'data')
    assert data['persistentVolumeClaim']['claimName'] == 'video-workbench'
    assert pvc['accessModes'] == ['ReadWriteOnce']
    assert pvc['storageClassName'] == 'ceph-rbd'
    env = {item['name']: item['value'] for item in container['env']}
    assert env['VIDEO_WORKBENCH_DB'] == '/data/workbench.db'
    assert env['SERVICE_AUTH_ISSUER'] == 'https://auth.panghuer.top'
    assert env['SERVICE_AUTH_TOKENS_FILE'] == '/etc/service-auth/credentials.json'
    assert {'name': 'service-auth', 'mountPath': '/etc/service-auth', 'readOnly': True} in container['volumeMounts']
    auth = next(volume['secret'] for volume in pod['volumes'] if volume['name'] == 'service-auth')
    assert auth == {'secretName': 'service-auth-credentials', 'defaultMode': 0o440,
                    'items': [{'key': 'credentials.json', 'path': 'credentials.json'}]}
    assert {'name': 'data', 'mountPath': '/data'} in container['volumeMounts']


def test_container_gets_no_cluster_credentials_and_only_bounded_tmp(settings):
    pod = resource(render(settings), 'Deployment')['spec']['template']['spec']
    container, = pod['containers']
    assert pod['automountServiceAccountToken'] is False
    assert pod['securityContext']['runAsNonRoot'] is True
    assert pod['securityContext']['seccompProfile'] == {'type': 'RuntimeDefault'}
    assert container['securityContext']['allowPrivilegeEscalation'] is False
    assert container['securityContext']['capabilities'] == {'drop': ['ALL']}
    assert not any('hostPath' in volume for volume in pod['volumes'])
    assert not pod.get('hostNetwork')
    assert next(volume for volume in pod['volumes'] if volume['name'] == 'temporary') == {
        'name': 'temporary', 'emptyDir': {'sizeLimit': '32Mi'}}


def test_network_peers_require_both_namespace_and_pod_and_no_public_egress(settings):
    document = render(settings)
    policy = resource(document, 'NetworkPolicy')['spec']
    assert set(policy['policyTypes']) == {'Ingress', 'Egress'}
    ingress, = policy['ingress']
    proxy, dispatcher = ingress['from']
    assert proxy == {
        'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'identity'}},
        'podSelector': {'matchLabels': {'app': 'studio-proxy', 'role': 'authenticated'}},
    }
    assert dispatcher == {
        'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'oauth'}},
        'podSelector': {'matchLabels': {'app': 'service-auth-ingress'}},
    }
    assert ingress['ports'] == [{'protocol': 'TCP', 'port': 8089}]
    dns, agent = policy['egress']
    assert dns['ports'] == [{'protocol': 'UDP', 'port': 53}, {'protocol': 'TCP', 'port': 53}]
    assert dns['to'][0]['podSelector']['matchLabels'] == {'k8s-app': 'kube-dns'}
    assert agent['ports'] == [{'protocol': 'TCP', 'port': 8080}]
    assert agent['to'][0]['namespaceSelector']['matchLabels'] == {'kubernetes.io/metadata.name': 'agent-service'}
    assert agent['to'][0]['podSelector']['matchLabels']['component'] == 'api'
    assert all(set(peer) == {'namespaceSelector', 'podSelector'}
               for rule in policy['egress'] for peer in rule['to'])
    service = resource(document, 'Service')['spec']
    assert service['type'] == 'ClusterIP'
    assert not any(item['kind'] in {'Ingress', 'Secret'} for item in document['items'])
    assert all(item['metadata'].get('namespace', 'video-workbench') == 'video-workbench'
               for item in document['items'])


def test_custom_agent_target_stays_consistent_and_agent_ingress_is_opt_in(settings):
    settings = replace(settings, namespace='video-lab', agent_namespace='agent-lab',
                       agent_service='control', agent_labels={'component': 'api-lab'},
                       agent_port=8181, include_agent_ingress=True)
    document = render(settings)
    container, = resource(document, 'Deployment', 'video-lab')['spec']['template']['spec']['containers']
    env = {item['name']: item['value'] for item in container['env']}
    assert env['VIDEO_AGENT_URL'] == 'http://control.agent-lab.svc.cluster.local:8181'
    policy = resource(document, 'NetworkPolicy', 'video-lab')['spec']
    target, = policy['egress'][1]['to']
    assert target['podSelector']['matchLabels'] == {'component': 'api-lab'}
    ingress = resource(document, 'NetworkPolicy', 'agent-lab')['spec']
    assert ingress['podSelector']['matchLabels'] == target['podSelector']['matchLabels']
    assert ingress['policyTypes'] == ['Ingress']
    source, = ingress['ingress'][0]['from']
    assert source['namespaceSelector']['matchLabels'] == {'kubernetes.io/metadata.name': 'video-lab'}
    assert source['podSelector']['matchLabels'] == policy['podSelector']['matchLabels']
    assert ingress['ingress'][0]['ports'] == policy['egress'][1]['ports']


def test_probes_pass_an_allowed_host_without_identity_or_model_calls(settings):
    container, = resource(render(settings), 'Deployment')['spec']['template']['spec']['containers']
    for probe_name, path in [('startupProbe', '/healthz'), ('livenessProbe', '/healthz'),
                             ('readinessProbe', '/readyz')]:
        probe = container[probe_name]['httpGet']
        assert probe['path'] == path
        assert probe['httpHeaders'] == [{'name': 'Host', 'value': 'studio.example.com'}]
        assert probe['port'] == 'http'


def test_release_uses_latest_and_exact_digest_and_rollout_metadata(settings):
    deployment = resource(render(settings), 'Deployment')
    template = deployment['spec']['template']
    container, = template['spec']['containers']
    assert container['image'] == settings.image + '@' + settings.image_digest
    assert container['imagePullPolicy'] == 'Always'
    for metadata in (deployment['metadata'], template['metadata']):
        assert metadata['labels']['app.kubernetes.io/version'] == settings.release_id
        assert metadata['annotations']['org.opencontainers.image.digest'] == settings.image_digest
        assert metadata['annotations']['org.opencontainers.image.revision'] == settings.release_id
    changed = resource(render(replace(settings, image_digest='sha256:' + 'b' * 64)), 'Deployment')
    assert changed['spec']['template'] != template


def test_credential_is_readonly_projected_file_without_literal_secret(settings):
    settings = replace(settings, token_secret='video-caller', token_secret_key='caller-token',
                       external_secret_store='vault-backend',
                       external_secret_remote_key='secret/data/agent-service/runtime',
                       external_secret_property='VIDEO_SERVICE_TOKEN')
    document = render(settings)
    pod = resource(document, 'Deployment')['spec']['template']['spec']
    container, = pod['containers']
    env = {item['name']: item['value'] for item in container['env']}
    assert 'VIDEO_AGENT_TOKEN' not in env
    assert env['VIDEO_AGENT_TOKEN_FILE'] == '/run/secrets/video-agent/token'
    mount = next(item for item in container['volumeMounts'] if item['name'] == 'agent-token')
    assert mount['readOnly'] is True
    assert 'subPath' not in mount
    secret = next(item for item in pod['volumes'] if item['name'] == 'agent-token')['secret']
    assert secret == {'secretName': 'video-caller', 'defaultMode': 0o440,
                      'items': [{'key': 'caller-token', 'path': 'token'}]}
    external = resource(document, 'ExternalSecret')['spec']
    assert external['target'] == {'name': 'video-caller', 'creationPolicy': 'Owner'}
    assert external['data'] == [{'secretKey': 'caller-token', 'remoteRef': {
        'key': 'secret/data/agent-service/runtime', 'property': 'VIDEO_SERVICE_TOKEN'}}]
    assert not any(item['kind'] == 'Secret' for item in document['items'])


@pytest.mark.parametrize('change', [
    {'namespace': ''}, {'namespace': 'a.b'}, {'namespace': 'a' * 64},
    {'proxy_namespace': 'bad/name'}, {'proxy_labels': {}},
    {'proxy_labels': {'/app': 'proxy'}}, {'proxy_labels': {'a..b/app': 'proxy'}},
    {'proxy_labels': {'app': 'a' * 64}}, {'agent_labels': {}},
    {'allowed_hosts': []}, {'allowed_hosts': 'studio.example.com'},
    {'allowed_hosts': ['https://studio.example.com']},
    {'allowed_hosts': ['studio.example.com:8089']}, {'allowed_hosts': ['*']},
    {'allowed_hosts': ['[not-ipv6]']}, {'allowed_hosts': ['foo,bar']},
    {'image': 'registry.example.com/workbench:v1'},
    {'image': 'registry.example.com/workbench:latest@sha256:' + 'a' * 64},
    {'image': 'registry.example.com/workbench:other:latest'},
    {'image': 'registry.example.com//workbench:latest'},
    {'image': 'registry.example.com:70000/workbench:latest'},
    {'image_digest': 'sha256:' + 'A' * 64}, {'image_digest': 'sha256:abc'},
    {'release_id': 'commit/123'}, {'release_id': 'a' * 64},
    {'storage_class': ''}, {'storage_size': '0Gi'}, {'storage_size': '10; apply'},
    {'agent_port': 0}, {'agent_port': 65536}, {'agent_port': True},
    {'token_secret': 'secret/token'}, {'token_secret_key': 'bad/key'},
    {'profile_revision': 'v1\n'},
    {'external_secret_store': 'vault-backend'},
    {'external_secret_store': 'vault-backend', 'external_secret_remote_key': 'secret/data/runtime',
     'external_secret_property': 'TOKEN', 'external_secret_store_kind': 'Other'},
    {'external_secret_store': 'vault-backend', 'external_secret_remote_key': 'secret/../runtime',
     'external_secret_property': 'TOKEN'},
])
def test_invalid_or_broad_deployment_inputs_fail_closed(settings, change):
    with pytest.raises(ValueError):
        render(replace(settings, **change))


def cli_args():
    return ['--image', 'registry.example.com/video:latest', '--image-digest', 'sha256:' + 'a' * 64,
            '--release-id', 'abcdef', '--allowed-host', 'studio.example.com',
            '--proxy-namespace', 'oauth', '--proxy-label', 'app=studio-proxy',
            '--storage-class', 'ceph-rbd']


def test_cli_emits_parseable_manifest_without_files_or_cluster_access(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    main(cli_args() + ['--allowed-host', '[::1]', '--agent-label', 'custom.example.com/role=control'])
    document = json.loads(capsys.readouterr().out)
    assert list(tmp_path.iterdir()) == []
    container, = resource(document, 'Deployment')['spec']['template']['spec']['containers']
    assert next(item['value'] for item in container['env'] if item['name'] == 'VIDEO_WORKBENCH_HOSTS') == 'studio.example.com,[::1]'
    policy = resource(document, 'NetworkPolicy')['spec']
    assert policy['egress'][1]['to'][0]['podSelector']['matchLabels'] == {'custom.example.com/role': 'control'}


def test_cli_output_and_explicit_cross_namespace_policy(tmp_path):
    output = tmp_path / 'rendered' / 'workbench.json'
    main(cli_args() + ['--include-agent-ingress', '--output', str(output)])
    document = json.loads(output.read_text(encoding='utf-8'))
    assert resource(document, 'NetworkPolicy', 'agent-service')['metadata']['name'] == 'video-workbench-from-video-workbench'


@pytest.mark.parametrize('extra', [
    ['--proxy-label', 'app=another'], ['--proxy-label', 'missing-equals'],
    ['--external-secret-store', 'vault-backend'],
])
def test_invalid_cli_never_creates_partial_output(tmp_path, extra):
    output = tmp_path / 'rendered' / 'workbench.json'
    with pytest.raises(SystemExit) as exc:
        main(cli_args() + extra + ['--output', str(output)])
    assert exc.value.code == 2
    assert not output.parent.exists()


@pytest.mark.parametrize('speech_enabled,render_enabled', [
    (False, False), (True, False), (False, True), (True, True),
])
def test_media_features_are_independent_explicit_opt_ins(settings, speech_enabled, render_enabled):
    baseline = render(settings)
    document = render(replace(settings, speech_enabled=speech_enabled, render_enabled=render_enabled))
    template = resource(document, 'Deployment')['spec']['template']
    pod = template['spec']
    container, = pod['containers']
    env = {item['name']: item['value'] for item in container['env']}
    speech_env = {'VIDEO_TTS_URL', 'VIDEO_TTS_MODEL', 'VIDEO_TTS_VOICE', 'VIDEO_TTS_TOKEN_FILE'}
    assert (speech_env <= env.keys()) is speech_enabled
    assert bool(speech_env & env.keys()) is speech_enabled
    assert (template['metadata']['labels'].get('speech-client') == 'true') is speech_enabled
    assert any(volume['name'] == 'speech-token' for volume in pod['volumes']) is speech_enabled
    assert ('VIDEO_RENDER_ENABLED' in env) is render_enabled
    assert ('VIDEO_STATIC_RENDERER' in env) is render_enabled
    if render_enabled:
        assert env['VIDEO_RENDER_ENABLED'] == '1'
        assert env['VIDEO_STATIC_RENDERER'] == 'weasyprint'
    policy = resource(document, 'NetworkPolicy')['spec']
    assert len(policy['egress']) == (3 if speech_enabled else 2)
    assert pod['terminationGracePeriodSeconds'] == (150 if speech_enabled else 30)
    # Enabling one rendered manifest cannot mutate Settings or future defaults.
    assert render(settings) == baseline


def test_speech_uses_readonly_local_secret_and_only_the_selected_backend_peer(settings):
    configured = replace(settings, speech_enabled=True, speech_namespace='voice-lab',
                         speech_service='voice-api', speech_model='technical-voice',
                         speech_voice='male-v2', speech_token_secret='studio-speech-caller',
                         speech_voice_discovery=True)
    document = render(configured)
    pod = resource(document, 'Deployment')['spec']['template']['spec']
    container, = pod['containers']
    env = {item['name']: item['value'] for item in container['env']}
    assert env['VIDEO_TTS_URL'] == 'http://voice-api.voice-lab.svc.cluster.local/v1'
    assert env['VIDEO_TTS_MODEL'] == 'technical-voice'
    assert env['VIDEO_TTS_VOICE'] == 'male-v2'
    assert env['VIDEO_TTS_VOICE_DISCOVERY'] == 'true'
    assert env['VIDEO_TTS_TOKEN_FILE'] == '/run/secrets/video-speech/token'
    assert 'VIDEO_TTS_TOKEN' not in env
    mount, = [item for item in container['volumeMounts'] if item['name'] == 'speech-token']
    assert mount == {'name': 'speech-token', 'mountPath': '/run/secrets/video-speech', 'readOnly': True}
    secret, = [item['secret'] for item in pod['volumes'] if item['name'] == 'speech-token']
    assert secret == {'secretName': 'studio-speech-caller', 'defaultMode': 0o440,
                      'items': [{'key': 'token', 'path': 'token'}]}
    speech_rule = resource(document, 'NetworkPolicy')['spec']['egress'][-1]
    assert speech_rule == {'to': [{
        'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'voice-lab'}},
        'podSelector': {'matchLabels': {'app': 'speech-service'}},
    }], 'ports': [{'protocol': 'TCP', 'port': 8092}]}
    assert not any(item['kind'] in {'Secret', 'ExternalSecret'} for item in document['items'])
    assert all(item['metadata'].get('namespace', configured.namespace) == configured.namespace
               for item in document['items'])


@pytest.mark.parametrize('speech_enabled', [False, True])
def test_render_limits_stay_bounded_without_public_network_or_extra_privileges(settings, speech_enabled):
    document = render(replace(settings, speech_enabled=speech_enabled, render_enabled=True))
    pod = resource(document, 'Deployment')['spec']['template']['spec']
    container, = pod['containers']
    assert container['resources'] == {
        'requests': {'cpu': '250m', 'memory': '256Mi', 'ephemeral-storage': '128Mi'},
        'limits': {'cpu': '2', 'memory': '1536Mi', 'ephemeral-storage': '2Gi'},
    }
    assert next(volume for volume in pod['volumes'] if volume['name'] == 'temporary') == {
        'name': 'temporary', 'emptyDir': {'sizeLimit': '1Gi'}}
    assert pod['automountServiceAccountToken'] is False
    assert pod['securityContext']['runAsNonRoot'] is True
    assert pod['securityContext']['runAsUser'] == 10001
    assert pod['securityContext']['seccompProfile'] == {'type': 'RuntimeDefault'}
    assert container['securityContext'] == {
        'readOnlyRootFilesystem': True, 'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}}
    assert not any('hostPath' in volume for volume in pod['volumes'])
    assert not pod.get('hostNetwork')
    policy = resource(document, 'NetworkPolicy')['spec']
    assert policy == resource(render(replace(settings, speech_enabled=speech_enabled)), 'NetworkPolicy')['spec']
    for rule in policy['egress']:
        assert set(rule) == {'to', 'ports'}
        assert all(set(peer) == {'namespaceSelector', 'podSelector'}
                   and peer['namespaceSelector']['matchLabels'] and peer['podSelector']['matchLabels']
                   for peer in rule['to'])


@pytest.mark.parametrize('change', [
    {'speech_enabled': 1}, {'speech_enabled': 0}, {'speech_enabled': 'true'},
    {'speech_enabled': None}, {'render_enabled': 1}, {'render_enabled': 'false'},
    {'render_enabled': None}, {'speech_enabled': True, 'speech_namespace': 'bad/namespace'},
    {'speech_enabled': True, 'speech_namespace': 'voice.lab'},
    {'speech_enabled': True, 'speech_service': 'https://voice-api'},
    {'speech_enabled': True, 'speech_token_secret': 'secret/token'},
    {'speech_enabled': True, 'speech_model': ''},
    {'speech_enabled': True, 'speech_model': 'request model'},
    {'speech_enabled': True, 'speech_model': 'x' * 201},
    {'speech_enabled': True, 'speech_voice': 'male\nvoice'},
    {'speech_enabled': True, 'speech_voice': True},
])
def test_media_feature_inputs_fail_closed_without_coercion(settings, change):
    with pytest.raises(ValueError):
        render(replace(settings, **change))


def test_media_release_preserves_latest_digest_and_identity_metadata(settings):
    document = render(replace(settings, speech_enabled=True, render_enabled=True))
    deployment = resource(document, 'Deployment')
    template = deployment['spec']['template']
    container, = template['spec']['containers']
    assert container['image'] == settings.image + '@' + settings.image_digest
    assert container['image'].split('@')[0].endswith(':latest')
    assert container['imagePullPolicy'] == 'Always'
    for metadata in (deployment['metadata'], template['metadata']):
        assert metadata['annotations']['org.opencontainers.image.ref.name'] == settings.image
        assert metadata['annotations']['org.opencontainers.image.digest'] == settings.image_digest
        assert metadata['annotations']['org.opencontainers.image.revision'] == settings.release_id


def test_cli_media_flags_emit_parseable_manifest_and_no_credentials(capsys):
    main(cli_args() + ['--speech-enabled', '--render-enabled', '--speech-namespace', 'voice-lab',
                      '--speech-service', 'voice-api', '--speech-model', 'technical-voice',
                      '--speech-voice', 'male-v2', '--speech-token-secret', 'studio-speech-caller'])
    document = json.loads(capsys.readouterr().out)
    pod = resource(document, 'Deployment')['spec']['template']['spec']
    container, = pod['containers']
    env = {item['name']: item['value'] for item in container['env']}
    assert env['VIDEO_TTS_URL'] == 'http://voice-api.voice-lab.svc.cluster.local/v1'
    assert env['VIDEO_RENDER_ENABLED'] == '1'
    assert next(volume for volume in pod['volumes'] if volume['name'] == 'speech-token')['secret']['secretName'] == 'studio-speech-caller'
    assert not any(item['kind'] == 'Secret' for item in document['items'])


@pytest.mark.parametrize('extra', [
    ['--speech-enabled', '--speech-service', 'bad/name'],
    ['--speech-enabled', '--speech-token-secret', 'bad/name'],
    ['--speech-enabled', '--speech-voice', 'male voice'],
    ['--render-enabled', '--image', 'registry.example.com/video:v2'],
])
def test_invalid_media_cli_does_not_write_partial_manifest(tmp_path, extra):
    output = tmp_path / 'rendered' / 'media.json'
    with pytest.raises(SystemExit) as exc:
        main(cli_args() + extra + ['--output', str(output)])
    assert exc.value.code == 2
    assert not output.parent.exists()
