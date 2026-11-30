import { mutationErrorLabel } from './model.mjs';

const STATUS = {
  queued: '等待渲染预览',
  running: '正在渲染预览',
  completed: '预览待审阅',
  registering: '正在登记版本',
  registered: '已登记制作版本',
  failed: '本次操作未完成',
};
const ACTIVE = new Set(['queued', 'running', 'registering']);
const pathFor = id => '/api/v1/projects/' + encodeURIComponent(id) + '/production-workspace/git-previews';
const validCommit = value => typeof value === 'string' && value.length === 40 && /^[0-9a-f]+$/.test(value);
const validPreviewId = value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$/.test(value)
  && !/[^A-Za-z0-9_.:-]/.test(value);
const present = value => typeof value === 'string' && value.length > 0;

function previewMedia(projectId, preview) {
  if (!preview) return null;
  const path = pathFor(projectId) + '/' + encodeURIComponent(preview.id) + '/video';
  const { start_seconds: start, end_seconds: end } = preview;
  if (preview.preview_url !== path || !Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start) {
    return null;
  }
  if (preview.media_start_seconds === 0) return { url: path };
  if (Object.hasOwn(preview, 'media_start_seconds')) return null;
  return { url: path + '#t=' + start + ',' + end, range: { start, end } };
}

function previewStatus(preview) {
  if (preview?.registration_error) return '整片导出或版本登记未完成';
  if (preview?.status === 'registering' && preview.media_start_seconds === 0) return '正在导出整片并登记版本';
  return STATUS[preview?.status] ?? '';
}

function previewError(code) {
  return {
    production_workspace_commit_missing: '找不到该提交。请先推送到制作仓库，再核对完整 SHA。',
    production_workspace_commit_invalid: '请填写制作仓库的完整 Git 提交 SHA。',
    production_workspace_commit_base_changed: '该提交不在所选基准提交之后，请核对 Git 历史。',
    production_workspace_source_changed: '制作版本的源文件已变化，请核对基准版本。',
    production_workspace_version_not_found: '找不到基准制作版本，请重新读取制作状态。',
    production_workspace_version_head_changed: '已登记的制作版本已更新，请重新选择基准版本。',
    production_workspace_shot_edit_scope_changed: '本次提交应只修改所选镜头的源码文件。',
    production_workspace_shot_source_too_large: '镜头源码超过 Git 预览支持的大小上限。',
    production_workspace_preview_scene_missing: '基准制作版本中没有这个镜头。',
    production_workspace_preview_renderer_unsupported: '该制作版本暂不支持 Git 单镜头预览。',
    production_git_preview_release_unavailable: '该制作版本绑定的渲染环境当前不可用。',
    production_workspace_preview_not_ready: '单镜头预览尚未完成，请重新读取制作状态。',
    production_git_preview_source_unchanged: '提交中的镜头源码与基准版本相同。',
    revision_conflict: '项目已更新，请重新读取制作状态后再试。',
  }[code];
}

export function createGitPreviewsPanel({ document, getContext, request, refresh, notify, onError, onSuccess,
  selectPlayer, reloadFormalVersions,
  makeRequestKey = () => 'git-preview:' + globalThis.crypto.randomUUID() }) {
  const $ = id => document.getElementById(id);
  const field = name => $('production-git-preview-' + name);
  const entries = new Map();
  const optionLists = new WeakMap();
  const entryFor = id => {
    if (!entries.has(id)) entries.set(id, {
      available: false, bases: [], previews: [], revision: null, epoch: null, ticket: 0,
      baseId: '', sceneId: '', commit: '', previewId: '', busy: false, intent: null, error: '', readError: '',
    });
    return entries.get(id);
  };
  function same(id, epoch) {
    const current = getContext();
    return current.project?.id === id && current.epoch === epoch;
  }
  function selected(entry) {
    const base = entry.bases.find(row => row.version_id === entry.baseId);
    return {
      base,
      scene: base?.scenes.find(row => row.scene_id === entry.sceneId),
      preview: entry.previews.find(row => row.id === entry.previewId),
    };
  }
  function shotTitle(entry, row) {
    const base = entry.bases.find(base => base.version_id === row.base_version_id);
    return base?.scenes.find(scene => scene.scene_id === row.scene_id)?.title || row.scene_id;
  }
  function setOptions(element, options, value) {
    const signature = JSON.stringify(options);
    if (optionLists.get(element) !== signature) {
      element.replaceChildren(...options.map(([id, label]) => {
        const option = document.createElement('option');
        option.value = id;
        option.textContent = label;
        return option;
      }));
      optionLists.set(element, signature);
    }
    if (element.value !== value) element.value = value;
  }

  function render(showPlayer) {
    const { project, epoch } = getContext();
    const entry = project && entries.get(project.id);
    const panel = $('production-git-previews');
    const register = $('register-production-git-preview');
    panel.hidden = !entry?.available;
    if (panel.hidden) {
      register.hidden = true;
      register.disabled = true;
      return null;
    }
    const { base, scene, preview } = selected(entry);
    const fresh = entry.revision === project.revision && entry.epoch === epoch;
    const available = fresh && !entry.busy && !entry.intent;
    const media = previewMedia(project.id, preview);
    const localClip = preview?.media_start_seconds === 0;
    const stale = preview?.status === 'completed' && preview.expected_revision !== project.revision;
    field('form').hidden = !entry.bases.length;
    field('note').textContent = !fresh ? '请重新读取制作状态。'
      : entry.bases.length ? '基于所选制作版本，只修改所选镜头的源码并推送到制作仓库。用完整提交 SHA 生成预览。'
      : '已有发布且包含独立镜头源码的制作版本将显示在这里。';
    field('source').hidden = !scene?.source_path;
    field('source').textContent = scene?.source_path
      ? '镜头源码 projects/' + project.id + '/versions/' + base.version_id + '/' + scene.source_path : '';
    setOptions(field('base'), [['', '选择基准版本'], ...entry.bases.map(row => [
      row.version_id, row.commit_sha ? row.version_id + ' · ' + row.commit_sha.slice(0, 12) : row.version_id,
    ])], base?.version_id ?? '');
    setOptions(field('scene'), [['', '选择镜头'], ...(base?.scenes ?? []).map(row => [
      row.scene_id, row.title || row.scene_id,
    ])], scene?.scene_id ?? '');
    field('base').disabled = !available;
    field('scene').disabled = !available || !base;
    field('commit').disabled = !available;
    if (field('commit').value !== entry.commit) field('commit').value = entry.commit;
    $('start-production-git-preview').disabled = !available || !scene || !validCommit(entry.commit.trim().toLowerCase());
    field('history').hidden = !entry.previews.length;
    setOptions(field('select'), [['', '返回整片预览'], ...entry.previews.map(row => [
      row.id, (previewStatus(row) || '读取状态') + ' · ' + shotTitle(entry, row) + ' · ' + row.commit_sha.slice(0, 12),
    ])], preview?.id ?? '');
    field('status').hidden = !preview && !entry.intent && !entry.busy;
    field('status').textContent = entry.busy ? '正在提交请求…'
      : entry.intent ? '提交结果待确认。工作台会继续查询原请求。'
      : previewStatus(preview);
    field('detail').hidden = !preview;
    field('detail').textContent = preview ? [
      '镜头 ' + shotTitle(entry, preview),
      '基准 ' + preview.base_version_id, '提交 ' + preview.commit_sha,
      ...(preview.registered_version_id ? ['已登记版本 ' + preview.registered_version_id] : []),
    ].join(' · ') : '';
    field('error').textContent = entry.readError || entry.error || (preview?.registration_error
      ? previewError(preview.registration_error) ?? '整片导出或版本登记未完成，单镜头预览仍可播放。'
      : preview?.error
      ? previewError(preview.error) ?? '请核对 Git 提交和镜头源码，再检查制作状态。'
      : stale ? '项目已更新，请重新提交单镜头预览后再登记。' : '');
    field('error').hidden = !field('error').textContent;
    register.hidden = !showPlayer || preview?.status !== 'completed' || !media;
    register.disabled = register.hidden || !available || stale;
    register.textContent = localClip ? '导出整片并登记为新版本' : '登记为新制作版本';
    const retry = $('retry-production-git-request');
    retry.hidden = !entry.intent || entry.busy;
    retry.disabled = !fresh;
    return preview && {
      id: preview.id, ...media, label: 'Git 单镜头预览',
      note: shotTitle(entry, preview) + ' · ' + preview.commit_sha,
    };
  }

  function validRow(row, id) {
    return row?.project_id === id && validPreviewId(row.id) && present(row.base_version_id)
      && present(row.scene_id) && validCommit(row.commit_sha);
  }
  function confirms(intent, row) {
    if (intent.previewId) {
      if (row.id !== intent.previewId) return false;
      if (row.status === 'registered') return present(row.registered_version_id);
      if (row.status === 'registering') return !row.registration_request_key || row.registration_request_key === intent.key;
      return Boolean(row.registration_error && (row.registration_error_request_key ?? row.registration_request_key) === intent.key);
    }
    return row.request_key === intent.key && row.base_version_id === intent.body.base_version_id
      && row.scene_id === intent.body.scene_id && row.commit_sha === intent.body.commit_sha
      && row.expected_revision === intent.body.expected_revision;
  }

  async function load(id, epoch) {
    if (!same(id, epoch)) return;
    const revision = getContext().project.revision;
    const entry = entryFor(id);
    const ticket = ++entry.ticket;
    const current = () => same(id, epoch) && entry.ticket === ticket
      && getContext().project.revision === revision;
    let newRegistration = false;
    try {
      const result = await request(pathFor(id));
      if (!current()) return;
      entry.available = result?.available === true;
      entry.revision = revision;
      entry.epoch = epoch;
      entry.readError = '';
      entry.bases = (result?.bases ?? []).filter(row => present(row?.version_id)
        && Array.isArray(row.scenes));
      const previews = (result?.previews ?? []).filter(row => validRow(row, id));
      const pending = new Set(entry.previews.filter(row => row.status === 'completed' || row.status === 'registering')
        .map(row => row.id));
      newRegistration = previews.some(row => row.status === 'registered' && pending.has(row.id));
      entry.previews = previews;
      const intent = entry.intent;
      const recovered = intent && entry.previews.find(row => confirms(intent, row));
      if (recovered) {
        entry.intent = null;
        if (!intent.previewId) entry.previewId = recovered.id;
        entry.error = '';
      }
    } catch (error) {
      if (!current()) return;
      entry.revision = null;
      if (entry.available) entry.readError = '暂时无法读取 Git 预览状态。请重新读取制作状态。';
      if (error?.status === 401) onError(error);
    }
    notify();
    if (newRegistration) await reloadFormalVersions(id, epoch);
  }

  async function submit(action) {
    const { project, epoch } = getContext();
    if (!project) return;
    const { id, revision } = project;
    const entry = entryFor(id);
    if (!entry.available || entry.revision !== revision || entry.epoch !== epoch || entry.busy) return;
    let intent = entry.intent;
    if (action === 'retry') {
      if (!intent) return;
    } else {
      if (intent) return;
      const { base, scene, preview } = selected(entry);
      let body, previewId;
      if (action === 'register') {
        if ($('register-production-git-preview').hidden || preview?.status !== 'completed'
            || preview.expected_revision !== revision || !previewMedia(id, preview)) return;
        previewId = preview.id;
        body = { expected_revision: revision };
      } else {
        const commit = entry.commit.trim().toLowerCase();
        if (!scene || !validCommit(commit)) return;
        body = { base_version_id: base.version_id, scene_id: scene.scene_id,
          commit_sha: commit, expected_revision: revision };
        selectPlayer(id);
      }
      intent = { key: makeRequestKey(), body, previewId };
      entry.intent = intent;
    }
    entry.ticket++;
    entry.busy = true;
    entry.error = '';
    notify();
    try {
      const suffix = intent.previewId ? '/' + encodeURIComponent(intent.previewId) + '/register' : '';
      const row = await request(pathFor(id) + suffix, {
        method: 'POST', body: intent.body, idempotencyKey: intent.key,
      });
      if (!validRow(row, id) || !confirms(intent, row)) throw new Error('git_preview_response_unconfirmed');
      entry.ticket++;
      entry.previews = [row, ...entry.previews.filter(old => old.id !== row.id)];
      if (!intent.previewId && same(id, epoch)) entry.previewId = row.id;
      entry.intent = null;
      if (same(id, epoch) && getContext().project.revision === revision && !row.registration_error) {
        let message = '已提交单镜头渲染。';
        if (row.status === 'registered') message = '已登记为新制作版本。';
        else if (intent.previewId) message = row.media_start_seconds === 0
          ? '已提交整片导出和版本登记。' : '已提交版本登记。';
        onSuccess(message);
      }
    } catch (error) {
      if (Number.isInteger(error?.status) && error.status < 500 && ![408, 429].includes(error.status)) {
        entry.intent = null;
        entry.error = previewError(error.code) ?? mutationErrorLabel(error);
      }
      if (same(id, epoch) && error?.status === 401) onError(error);
    } finally {
      entry.busy = false;
      if (getContext().project?.id === id) {
        notify();
        try { await refresh(); } catch (error) { onError(error); }
      }
    }
  }

  field('form').addEventListener('submit', event => {
    event.preventDefault();
    return submit('preview');
  });
  $('register-production-git-preview').addEventListener('click', () => submit('register'));
  $('retry-production-git-request').addEventListener('click', () => submit('retry'));
  for (const [fieldName, key, eventName] of [
    ['base', 'baseId', 'change'], ['scene', 'sceneId', 'change'],
    ['commit', 'commit', 'input'], ['select', 'previewId', 'change'],
  ]) {
    field(fieldName).addEventListener(eventName, event => {
      const id = getContext().project?.id;
      if (!id) return;
      const entry = entryFor(id);
      entry[key] = event.target.value;
      if (key === 'baseId') entry.sceneId = '';
      if (key === 'previewId') selectPlayer(id);
      notify();
    });
  }
  return {
    render, load,
    showWholeDraft(id) {
      if (entries.has(id)) entries.get(id).previewId = '';
    },
    visible: id => entries.get(id)?.available === true,
    hasRefreshableOperation(id) {
      const entry = entries.get(id);
      return Boolean(entry?.intent || entry?.previews.some(row => ACTIVE.has(row.status)));
    },
  };
}
