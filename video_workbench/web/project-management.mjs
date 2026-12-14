const archivePath = '/api/v1/projects?archived=true';
const trashPath = '/api/v1/projects?deleted=true';
const catalogMessages = {
  pending: 'Git 目录待同步',
  offline: 'Git 目录离线',
  conflict: 'Git 目录同步冲突',
};

function coverSource(project) {
  const data = project.cover_data;
  return typeof data === 'string' && data.length <= 160 * 1024
    && /^data:image\/(?:png|jpeg);base64,[a-zA-Z0-9+/]+={0,2}$/.test(data) ? data : null;
}

/** Project lists and reversible actions. A lost write response is reconciled with reads. */
export function createProjectManagement({ document, request, getContext, onChange,
  onRemoved, onRestored, onError, onSuccess, onPending, onOpen, refreshActive }) {
  const $ = id => document.getElementById(id);
  let view = 'active', secondary = [], loading = false, readSequence = 0;
  let intent = null, writing = false, uncertain = null;
  const node = (tag, text, className) => {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  };
  const error = message => onError({ status: 422, message, lifecycleMessage: message });
  const busyReason = () => {
    const context = getContext();
    if (writing || uncertain) return '项目管理操作尚未确认，请先重新读取状态。';
    if (!context.project || context.project.catalog_only) return '请先打开要删除的项目。';
    if (context.unsaved) return '请先保存或撤销尚未保存的修改，再删除项目。';
    if (context.busy) return '项目仍有制作任务或待确认的提交，请等待结束后再删除。';
    return '';
  };

  function catalogRow(project, context) {
    const archived = view === 'archive';
    const selected = project.id === context.projectId;
    const row = node('div', undefined, 'catalog-row');
    const item = node('button', undefined, `project-item${selected ? ' selected' : ''}`);
    item.dataset.projectId = project.id;
    item.type = 'button'; item.title = project.title;
    item.setAttribute('aria-current', String(selected));
    item.addEventListener('click', () => onOpen(project.id, project.catalog_only ? project : null));
    const cover = coverSource(project);
    if (cover) {
      const image = node('img', undefined, 'catalog-cover');
      image.alt = ''; image.loading = 'lazy';
      image.addEventListener('error', () => { image.hidden = true; });
      image.src = cover;
      item.append(image);
    }
    const label = node('span', undefined, 'project-item-text');
    const info = [project.stage, project.version_count > 0 ? `${project.version_count} 个版本`
      : !project.catalog_only && `${project.scene_count ?? 0} 个镜头`, project.catalog_pending && '待同步'];
    label.append(node('strong', project.title));
    if (info.some(Boolean)) label.append(node('small', info.filter(Boolean).join(' · ')));
    if (project.catalog_only) label.append(node('small', '只读', 'catalog-origin'));
    item.append(label);
    const action = archived ? 'unarchive' : 'archive';
    const tool = node('button', undefined, `icon-button catalog-${action}`);
    tool.type = 'button'; tool.dataset.archiveProjectId = project.id;
    tool.title = archived ? '取消归档' : '归档';
    tool.setAttribute('aria-label', `${tool.title}「${project.title}」`);
    const revision = project.catalog_revision ?? project.revision;
    tool.disabled = writing || Boolean(uncertain) || loading || !Number.isInteger(revision);
    tool.addEventListener('click', () => {
      if (tool.disabled || !getContext().catalogEnabled) return;
      return mutate({ action, projectId: project.id, revision, epoch: context.epoch });
    });
    row.append(item, tool);
    return row;
  }

  function render() {
    const context = getContext();
    if (view === 'archive' && !context.catalogEnabled) showActive();
    $('show-active-projects').setAttribute('aria-pressed', String(view === 'active'));
    $('show-archived-projects').hidden = !context.catalogEnabled;
    $('show-archived-projects').setAttribute('aria-pressed', String(view === 'archive'));
    $('show-project-trash').setAttribute('aria-pressed', String(view === 'trash'));
    const title = view === 'trash' ? '回收站' : view === 'archive' ? '归档' : '';
    $('project-list-label').textContent = title || '项目';
    $('project-list').setAttribute('aria-label', `${title}项目列表`);
    const status = $('project-catalog-status');
    status.hidden = !context.catalogEnabled || view === 'trash' || !Object.hasOwn(catalogMessages, context.catalogStatus);
    status.textContent = status.hidden ? '' : catalogMessages[context.catalogStatus];
    $('project-trash-note').hidden = view !== 'trash';
    $('reload-project-trash').hidden = view !== 'trash';
    $('reload-project-trash').disabled = loading || writing;
    const reason = busyReason();
    $('delete-project').disabled = Boolean(reason);
    $('delete-project').title = reason || '将当前项目移到回收站，可随时恢复';
    $('delete-project-note').textContent = context.project && reason ? reason : '';
    $('delete-project-note').hidden = !context.project || !reason;
    $('confirm-delete-project').disabled = writing || Boolean(uncertain) || !intent;
    $('confirm-delete-project').textContent = writing ? '正在删除…' : '移到回收站';
    $('cancel-delete-project').disabled = writing;
    $('close-delete-project').disabled = writing;
    $('reload-project-management').hidden = !uncertain;
    $('project-delete-status').textContent = uncertain
      ? '提交结果尚未确认。请重新读取状态，系统不会重复提交。' : '';
    $('project-delete-status').hidden = !uncertain;
    if (intent && !writing && !uncertain
        && (intent.projectId !== context.project?.id || intent.epoch !== context.epoch)) {
      intent = null; $('delete-project-dialog').close();
    }
    if (view === 'active' && !context.catalogEnabled) return false;
    const rows = view === 'active' ? context.projects : secondary;
    $('project-count').textContent = loading && !rows.length ? '—' : rows.length;
    const fragment = document.createDocumentFragment();
    for (const project of rows) {
      if (view !== 'trash') {
        fragment.append(catalogRow(project, context));
        continue;
      }
      const row = node('div', undefined, 'project-trash-item');
      const label = node('div', undefined, 'project-item-text');
      label.append(node('strong', project.title), node('small', `${project.scene_count ?? 0} 个镜头 · 可恢复`));
      const restore = node('button', '恢复并打开', 'text-button');
      restore.type = 'button'; restore.dataset.restoreProjectId = project.id;
      restore.disabled = writing || Boolean(uncertain);
      restore.addEventListener('click', () => restoreProject(project));
      row.append(label, restore); fragment.append(row);
    }
    if (!rows.length) {
      const empty = view === 'trash' ? '回收站为空。' : view === 'archive' ? '暂无归档项目。' : '还没有项目，从文稿开始创建。';
      fragment.append(node('p', loading ? `正在读取${title}…` : empty, 'sidebar-empty'));
    }
    $('project-list').replaceChildren(fragment);
    return true;
  }

  function showActive() {
    readSequence++; view = 'active'; secondary = []; loading = false;
  }

  async function loadSecondary(nextView = view) {
    if (nextView === 'active') return;
    const sequence = ++readSequence;
    if (nextView !== view) secondary = [];
    view = nextView;
    loading = true; onChange();
    try {
      const result = await request(view === 'trash' ? trashPath : archivePath);
      if (sequence !== readSequence) return;
      secondary = (result.projects ?? []).filter(project => view !== 'trash' || !project.catalog_only);
    } catch (failure) { if (sequence === readSequence) onError(failure); }
    finally { if (sequence === readSequence) { loading = false; onChange(); } }
  }

  function openDelete() {
    const reason = busyReason();
    if (reason) { error(reason); return; }
    const context = getContext();
    intent = { action: 'trash', projectId: context.project.id,
      revision: context.project.revision, epoch: context.epoch };
    $('delete-project-name').textContent = context.project.title;
    const options = $('project-options');
    if (options?.open) {
      options.open = false;
      $('project-options-trigger').focus();
    }
    $('delete-project-dialog').showModal(); onChange();
  }
  function closeDelete() {
    if (writing) return;
    intent = null; $('delete-project-dialog').close(); onChange();
  }

  async function finish(operation) {
    uncertain = null;
    if (operation.action === 'trash') {
      intent = null; $('delete-project-dialog').close();
      await onRemoved(operation.projectId, operation.epoch);
      onSuccess('项目已移到回收站。画面、录音和制作记录已保留，可在左侧回收站恢复。');
    } else if (operation.action === 'restore') {
      showActive();
      await onRestored(operation.projectId, operation.epoch);
      onSuccess('项目已恢复，原有画面、录音和制作记录仍在。');
    } else {
      await Promise.all([refreshActive(), loadSecondary()]);
      onSuccess(operation.action === 'archive' ? '项目已归档。' : '项目已移回我的项目。');
    }
  }

  async function reconcile(operation) {
    const archive = operation.action === 'archive' || operation.action === 'unarchive';
    const [activeResult, otherResult] = await Promise.all([
      request('/api/v1/projects'), request(archive ? archivePath : trashPath),
    ]);
    const expected = ['trash', 'archive'].includes(operation.action) ? otherResult : activeResult;
    return (expected.projects ?? []).some(project => project.id === operation.projectId
      && (archive || !project.catalog_only));
  }

  async function mutate(operation) {
    if (writing || uncertain) return;
    writing = true; onPending?.(operation.projectId, true); onChange();
    let accepted = false;
    try {
      await request(`/api/v1/projects/${encodeURIComponent(operation.projectId)}/${operation.action}`,
        { method: 'POST', body: { expected_revision: operation.revision } });
      accepted = true;
    } catch (failure) {
      // A transport failure can follow a committed write. Do not retry a POST.
      if (!Number.isInteger(failure?.status) || failure.status >= 500) {
        uncertain = operation;
        try { accepted = await reconcile(operation); }
        catch { /* Preserve the unknown outcome and expose read-only recovery. */ }
        if (!accepted) error('项目管理提交结果尚未确认，请点击“重新读取项目状态”；不会自动重复提交。');
      } else {
        intent = null; $('delete-project-dialog').close(); onError(failure);
      }
    }
    try {
      if (accepted) await finish(operation);
    } catch (failure) { onError(failure); }
    finally { writing = false; onPending?.(operation.projectId, Boolean(uncertain)); onChange(); }
  }

  async function confirmDelete() {
    if (!intent || writing || uncertain) return;
    const context = getContext();
    if (context.project?.id !== intent.projectId || context.epoch !== intent.epoch) { closeDelete(); return; }
    const reason = busyReason();
    if (reason) { error(reason); return; }
    await mutate({ ...intent });
  }
  async function restoreProject(project) {
    if (writing || uncertain || project.catalog_only) return;
    const context = getContext();
    if (context.unsaved) { error('请先保存或撤销当前项目尚未保存的修改，再恢复并打开项目。'); return; }
    await mutate({ action: 'restore', projectId: project.id, revision: project.revision, epoch: context.epoch });
  }
  async function recover() {
    if (!uncertain || writing) return;
    const operation = uncertain;
    writing = true; onPending?.(operation.projectId, true); onChange();
    try {
      if (await reconcile(operation)) await finish(operation);
      else error('暂未确认项目状态，请稍后重新读取；不会重复提交。');
    } catch (failure) { onError(failure); }
    finally { writing = false; onPending?.(operation.projectId, Boolean(uncertain)); onChange(); }
  }

  $('delete-project').addEventListener('click', openDelete);
  $('confirm-delete-project').addEventListener('click', confirmDelete);
  for (const id of ['cancel-delete-project', 'close-delete-project']) $(id).addEventListener('click', closeDelete);
  $('delete-project-dialog').addEventListener('cancel', event => {
    if (writing) event.preventDefault(); else intent = null;
  });
  $('show-active-projects').addEventListener('click', async () => {
    showActive(); onChange();
    if (getContext().catalogEnabled) await refreshActive().catch(onError);
  });
  $('show-archived-projects').addEventListener('click', () => {
    if (getContext().catalogEnabled) return loadSecondary('archive');
  });
  $('show-project-trash').addEventListener('click', () => loadSecondary('trash'));
  $('reload-project-trash').addEventListener('click', async () => {
    if (uncertain) await recover(); else await loadSecondary('trash');
  });
  $('reload-project-management').addEventListener('click', recover);
  return { render, showActive() { showActive(); onChange(); },
    refresh: () => loadSecondary(),
    hasUnresolvedOperation() { return writing || Boolean(uncertain); } };
}
