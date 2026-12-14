import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createProjectManagement } from '../../video_workbench/web/project-management.mjs';

const html = await readFile(new URL('../../video_workbench/web/index.html', import.meta.url), 'utf8');
class Element {
  constructor(tag = 'div') { this.tagName = tag; this.children = []; this.listeners = new Map(); this.dataset = {}; }
  set textContent(text) { this.text = String(text); this.children = []; }
  get textContent() { return [this.text ?? '', ...this.children.map(child => child.textContent)].join(''); }
  append(...items) { this.children.push(...items.flatMap(item => item.tagName === '#fragment' ? item.children : [item])); }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, callback) { this.listeners.set(name, callback); }
  async emit(name) { return this.listeners.get(name)?.({ preventDefault() {} }); }
  showModal() { this.open = true; }
  close() { this.open = false; }
}

function fixture({ catalog = false, archived = [], getArchived } = {}) {
  const nodes = new Map([...html.matchAll(/<([\w-]+)\b[^>]*\bid="([^"]+)"[^>]*>/g)]
    .map(match => [match[2], new Element(match[1])]));
  const $ = id => { assert.ok(nodes.has(id), `Missing real element ${id}`); return nodes.get(id); };
  const document = { getElementById: $, createElement: tag => new Element(tag), createDocumentFragment: () => new Element('#fragment') };
  const p = { id: 'one', title: '<img src=x onerror=alert(1)>', revision: 4, scene_count: 3 };
  const context = { project: p, projectId: p.id, epoch: 1, unsaved: false, busy: false,
    catalogEnabled: catalog, catalogStatus: 'synced', projects: [p] };
  const opened = [];
  const calls = [], removed = [], restored = [], errors = [], messages = [], pending = [];
  let active = [p], deleted = [], mode = 'ok', release;
  const request = async (path, options = {}) => {
    calls.push({ path, ...options });
    if (options.method === 'POST') {
      if (mode === 'delay') await new Promise(resolve => { release = resolve; });
      if (mode === '409') throw { status: 409, code: 'project_delete_busy' };
      if (mode !== 'unknown-unapplied') {
        if (path.endsWith('/archive')) {
          archived = active.map(row => ({ ...row, archived: true, catalog_revision: row.catalog_revision + 1 }));
          active = [];
        } else if (path.endsWith('/unarchive')) {
          active = archived.map(row => ({ ...row, archived: false, catalog_revision: row.catalog_revision + 1 }));
          archived = [];
        } else if (path.endsWith('/trash')) { active = []; deleted = [{ ...p, revision: 5, deleted_at: 123 }]; }
        else { deleted = []; active = [{ ...p, revision: 6 }]; }
      }
      if (mode.startsWith('unknown')) throw new TypeError('response lost');
      return { project: path.endsWith('/trash') ? deleted[0] : active[0] };
    }
    if (path === '/api/v1/projects?archived=true') return getArchived ? getArchived() : { projects: archived };
    return { projects: path.includes('?deleted=true') ? deleted : active };
  };
  let panel;
  panel = createProjectManagement({ document, request, getContext: () => context,
    onOpen: id => opened.push(id),
    refreshActive: async () => { context.projects = (await request('/api/v1/projects')).projects; panel.render(); },
    onChange: () => panel.render(), onPending: (id, value) => pending.push([id, value]),
    onRemoved: async (id, epoch) => { removed.push({ id, epoch }); if (context.project?.id === id) { context.project = null; context.epoch++; } },
    onRestored: async (id, epoch) => restored.push({ id, epoch }),
    onError: error => errors.push(error), onSuccess: message => messages.push(message),
  });
  panel.render();
  return { $, panel, calls, removed, restored, errors, messages, pending, context, opened,
    setMode(value) { mode = value; }, release() { release(); },
    setLists(nextActive, nextDeleted) { active = context.projects = nextActive; deleted = nextDeleted; } };
}

const historyId = '0762c615-ee30-419b-9a73-4aba349a1d17';
const historical = { id: historyId, title: '历史记录', catalog_only: true, revision: 3, catalog_revision: 8,
  stage: '历史作品', version_count: 3, cover_data: 'data:image/png;base64,AAAA',
  repository_url: `https://github.com/zmhhaha/video-production-workspace/tree/main/projects/${historyId}` };

test('catalog opens editable projects and history in the workbench without external links', async () => {
  const f = fixture({ catalog: true });
  f.setLists([historical, f.context.project], [historical]);
  f.context.catalogStatus = 'conflict'; f.panel.render();
  assert.match(f.$('project-catalog-status').textContent, /冲突/);
  const list = f.$('project-list');
  const item = list.children[0].children[0];
  assert.equal(item.tagName, 'button');
  assert.equal(item.href, undefined);
  assert.match(item.textContent, /历史作品 · 3 个版本.*只读/);
  assert.doesNotMatch(item.textContent, /GitHub/);
  assert.equal(item.children[0].src, historical.cover_data);
  await item.emit('click');
  assert.deepEqual(f.opened, [historyId]);
  await list.children[1].children[0].emit('click');
  assert.deepEqual(f.opened, [historyId, 'one']);
  for (const url of ['javascript:alert(1)', historical.repository_url + '/..',
    historical.repository_url.replace(historyId, historyId.replace('0', '1'))]) {
    f.setLists([{ ...historical, repository_url: url, cover_data: 'data:image/svg+xml;base64,AAAA' }], [historical]);
    f.panel.render();
    const item = list.children[0].children[0];
    assert.equal(item.tagName, 'button');
    assert.equal(item.href, undefined);
    assert.equal(item.children[0].tagName, 'span');
  }
  await f.$('show-project-trash').emit('click');
  assert.match(list.textContent, /回收站为空/);
});

test('archived projects can be selected without unarchiving or leaving the workbench', async () => {
  const f = fixture({ catalog: true, archived: [historical, { id: 'local', title: '已归档' }] });
  await f.$('show-archived-projects').emit('click');
  for (const row of f.$('project-list').children) {
    assert.equal(row.children[0].tagName, 'button');
    await row.children[0].emit('click');
  }
  assert.deepEqual(f.opened, [historyId, 'local']);
  assert.equal(f.calls.length, 1);
});

test('archive reconciles an interrupted response by GET only; unarchive uses the catalog revision and never opens history', async () => {
  const f = fixture({ catalog: true });
  f.setLists([historical], []); f.panel.render(); f.setMode('unknown-applied');
  const list = f.$('project-list');
  await list.children[0].children[1].emit('click');
  assert.equal(f.panel.hasUnresolvedOperation(), false);
  assert.equal(f.errors.length, 0);
  assert.match(list.textContent, /还没有项目/);
  f.setMode('ok');
  await f.$('show-archived-projects').emit('click');
  assert.equal(f.$('show-archived-projects')['aria-pressed'], 'true');
  assert.equal(list.children[0].children[1].title, '取消归档');
  await list.children[0].children[1].emit('click');
  assert.match(list.textContent, /暂无归档/);
  await f.$('show-active-projects').emit('click');
  assert.match(list.textContent, /历史记录/);
  assert.deepEqual(f.calls.filter(call => call.method === 'POST'), [
    { path: `/api/v1/projects/${historyId}/archive`, method: 'POST', body: { expected_revision: 8 } },
    { path: `/api/v1/projects/${historyId}/unarchive`, method: 'POST', body: { expected_revision: 9 } },
  ]);
  assert.ok(!f.calls.some(call => call.path.includes('deleted')));
  assert.deepEqual([...f.opened, ...f.restored, ...f.removed], []);
});

test('late archive reads cannot displace the current trash listing or leak restore actions onto history', async () => {
  let release;
  const f = fixture({ catalog: true, getArchived: () => new Promise(resolve => { release = resolve; }) });
  f.setLists([], [{ id: 'deleted', revision: 2, title: '可恢复项目' }]);
  const late = f.$('show-archived-projects').emit('click');
  await f.$('show-project-trash').emit('click');
  release({ projects: [historical] }); await late;
  assert.match(f.$('project-list').textContent, /可恢复项目/);
  assert.doesNotMatch(f.$('project-list').textContent, /历史记录/);
  assert.deepEqual(f.calls.map(call => call.path), ['/api/v1/projects?archived=true', '/api/v1/projects?deleted=true']);
});

test('delete requires confirmation, binds revision, and trash restores without regenerating media', async () => {
  const f = fixture();
  await f.$('delete-project').emit('click');
  assert.equal(f.calls.length, 0);
  assert.equal(f.$('delete-project-dialog').open, true);
  assert.equal(f.$('delete-project-name').textContent, '<img src=x onerror=alert(1)>');
  assert.equal(f.$('delete-project-name').children.length, 0, 'Project titles remain plain text');
  await f.$('cancel-delete-project').emit('click'); assert.equal(f.calls.length, 0);
  await f.$('delete-project').emit('click'); await f.$('confirm-delete-project').emit('click');
  assert.deepEqual(f.calls, [{ path: '/api/v1/projects/one/trash', method: 'POST', body: { expected_revision: 4 } }]);
  assert.deepEqual(f.removed, [{ id: 'one', epoch: 1 }]);
  assert.equal(f.$('delete-project-dialog').open, false);
  await f.$('show-project-trash').emit('click');
  assert.equal(f.$('project-count').textContent, '1');
  const restore = f.$('project-list').children[0].children[1];
  await restore.emit('click');
  assert.deepEqual(f.calls.at(-1), { path: '/api/v1/projects/one/restore', method: 'POST', body: { expected_revision: 5 } });
  assert.deepEqual(f.restored, [{ id: 'one', epoch: 2 }]);
  assert.equal(f.$('show-active-projects')['aria-pressed'], 'true');
  assert.equal(f.messages.length, 2);
});

test('busy and unsaved projects cannot delete, and cancellation never submits', async () => {
  const f = fixture();
  for (const field of ['busy', 'unsaved']) {
    f.context[field] = true; f.panel.render();
    assert.equal(f.$('delete-project').disabled, true);
    await f.$('delete-project').emit('click'); assert.equal(f.calls.length, 0);
    f.context[field] = false;
  }
  await f.$('delete-project').emit('click');
  f.context.unsaved = true;
  await f.$('confirm-delete-project').emit('click'); assert.equal(f.calls.length, 0);
  assert.match(f.errors.at(-1).message, /保存或撤销/);
});

test('lost committed write reconciles by GETs once, with no second POST or duplicate callback', async () => {
  const f = fixture(); f.setMode('unknown-applied');
  await f.$('delete-project').emit('click'); await f.$('confirm-delete-project').emit('click');
  assert.deepEqual(f.calls.map(call => [call.method ?? 'GET', call.path]), [
    ['POST', '/api/v1/projects/one/trash'], ['GET', '/api/v1/projects'], ['GET', '/api/v1/projects?deleted=true'],
  ]);
  assert.equal(f.removed.length, 1);
  assert.equal(f.errors.length, 0);
  assert.equal(f.panel.hasUnresolvedOperation(), false);
  assert.deepEqual(f.pending.at(-1), ['one', false]);
});

test('unknown outcome keeps a visible read-only recovery action and blocks duplicate writes', async () => {
  const f = fixture(); f.setMode('unknown-unapplied');
  await f.$('delete-project').emit('click'); await f.$('confirm-delete-project').emit('click');
  assert.equal(f.panel.hasUnresolvedOperation(), true);
  assert.equal(f.$('reload-project-management').hidden, false);
  assert.equal(f.$('confirm-delete-project').disabled, true);
  assert.deepEqual(f.pending.at(-1), ['one', true]);
  await f.$('confirm-delete-project').emit('click');
  await f.$('reload-project-management').emit('click');
  assert.equal(f.calls.filter(call => call.method === 'POST').length, 1);
  f.setLists([], [{ id: 'one', revision: 5 }]);
  await f.$('reload-project-management').emit('click');
  assert.equal(f.removed.length, 1);
  assert.equal(f.panel.hasUnresolvedOperation(), false);
  assert.equal(f.$('reload-project-management').hidden, true);
});

test('project switch invalidates a confirmation and in-flight success stays bound to its original identity', async () => {
  const f = fixture();
  await f.$('delete-project').emit('click'); f.context.epoch++;
  f.context.project = { id: 'two', title: 'Other project', revision: 1 };
  f.panel.render();
  assert.equal(f.$('delete-project-dialog').open, false);
  await f.$('confirm-delete-project').emit('click'); assert.equal(f.calls.length, 0);
  f.setMode('delay'); await f.$('delete-project').emit('click');
  const result = f.$('confirm-delete-project').emit('click');
  await f.$('confirm-delete-project').emit('click');
  f.context.project = { id: 'three', title: 'New selection', revision: 1 }; f.context.epoch++;
  f.release(); await result;
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].path, '/api/v1/projects/two/trash');
  assert.deepEqual(f.removed, [{ id: 'two', epoch: 2 }]);
  assert.equal(f.context.project.id, 'three');
});

test('server rejection closes stale confirmation and never cancels production work', async () => {
  const f = fixture(); f.setMode('409');
  await f.$('delete-project').emit('click'); await f.$('confirm-delete-project').emit('click');
  assert.equal(f.errors[0].code, 'project_delete_busy');
  assert.equal(f.removed.length, 0);
  assert.equal(f.$('delete-project-dialog').open, false);
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].path, '/api/v1/projects/one/trash');
});

test('a lost restore response opens the restored identity once after read-only confirmation', async () => {
  const f = fixture();
  f.setLists([], [{ id: 'one', title: 'Restorable', revision: 5, scene_count: 3, deleted_at: 123 }]);
  await f.$('show-project-trash').emit('click'); f.setMode('unknown-applied');
  await f.$('project-list').children[0].children[1].emit('click');
  assert.deepEqual(f.calls.map(call => [call.method ?? 'GET', call.path]), [
    ['GET', '/api/v1/projects?deleted=true'], ['POST', '/api/v1/projects/one/restore'],
    ['GET', '/api/v1/projects'], ['GET', '/api/v1/projects?deleted=true'],
  ]);
  assert.deepEqual(f.restored, [{ id: 'one', epoch: 1 }]);
  assert.equal(f.removed.length, 0);
  assert.equal(f.panel.hasUnresolvedOperation(), false);
});
