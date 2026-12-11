import { mutationErrorLabel } from './model.mjs';

const pathFor = id => '/api/v1/projects/' + encodeURIComponent(id) + '/production-selection';
const DRAFT_VIEW = '@draft';
const safeId = value => typeof value === 'string' && value.length > 0 && value.length <= 200
  && value !== '.' && value !== '..' && !/[^A-Za-z0-9_.:-]/.test(value);

function isSource(source) {
  return safeId(source?.version_id) && safeId(source.run_id) && safeId(source.sequence_id)
    && typeof source.sha256 === 'string' && source.sha256.length === 64 && !/[^0-9a-f]/.test(source.sha256)
    && source.video_url === '/api/v1/renders/' + encodeURIComponent(source.version_id) + '/video';
}

function sameSource(left, right) {
  return Boolean(left && right && left.version_id === right.version_id
    && left.run_id === right.run_id && left.sha256 === right.sha256 && left.sequence_id === right.sequence_id);
}

function inDeliverySequence(source, sequence) {
  return Boolean(source && (sequence === undefined || source.sequence_id === sequence));
}

function stagedDeliveryMessage(source) {
  const status = source?.staged_delivery;
  if (!status || status.eligible !== false) return '';
  if (status.status === 'stale') return '此版本对应先前采用的方案。';
  if (status.infeasible?.length) return '当前选型无法表达部分节拍，请回到联合策划发起方案微调。';
  return '还有 ' + (status.outstanding?.length ?? 0) + ' 个镜头节拍待补验，请查看审阅打磨。';
}

function readView(value, projectId) {
  if (value?.project_id !== projectId || !Number.isSafeInteger(value.revision) || value.revision < 0
      || !Array.isArray(value.versions) || !Array.isArray(value.history)) {
    throw new Error('production_selection_invalid');
  }
  const versions = value.versions.filter(isSource);
  const adopted = value.adopted === null ? null : versions.find(source => sameSource(source, value.adopted));
  if (adopted === undefined) throw new Error('production_selection_invalid');
  const history = value.history.filter(event => ['adopt', 'restore'].includes(event?.action)
    && Number.isSafeInteger(event.revision) && event.revision > 0 && event.revision <= value.revision
    && isSource(event.source));
  return { revision: value.revision, versions, adopted, history };
}

export function createProductionSelectionPanel({ document, getContext, request, refresh, notify, onError,
  onSuccess, selectPlayer, playbackTime, makeRequestKey = () => 'production-selection:' + globalThis.crypto.randomUUID() }) {
  const $ = id => document.getElementById(id);
  const field = name => $('production-selection-' + name);
  const entries = new Map();
  let pickerSignature, historySignature;
  const entryFor = id => {
    if (!entries.has(id)) entries.set(id, {
      view: null, readEpoch: null, ticket: 0, candidateId: '', side: 'candidate', seek: null, acknowledged: false,
      intent: null, busy: false, error: '', readError: '',
    });
    return entries.get(id);
  };
  function contextMatches(id, epoch) {
    const value = getContext();
    return value.project?.id === id && value.epoch === epoch;
  }
  function candidateFor(entry, sequence) {
    return entry.view?.versions.find(source => source.version_id === entry.candidateId
      && inDeliverySequence(source, sequence));
  }
  function openVersion(versionId) {
    const { project, deliverySequence } = getContext();
    const id = project?.id;
    if (!id) return;
    const entry = entryFor(id);
    if (versionId && versionId !== DRAFT_VIEW && !entry.view?.versions.some(source =>
      source.version_id === versionId && inDeliverySequence(source, deliverySequence))) return;
    entry.candidateId = versionId;
    entry.side = 'candidate';
    entry.seek = null;
    entry.acknowledged = false;
    entry.error = '';
    selectPlayer(id);
    notify();
  }
  function compare(side) {
    const { project, deliverySequence } = getContext();
    const id = project?.id;
    if (!id) return;
    const entry = entries.get(id);
    const candidate = entry && candidateFor(entry, deliverySequence);
    const adopted = entry?.view?.adopted;
    if (!candidate || !inDeliverySequence(adopted, deliverySequence) || sameSource(candidate, adopted) || entry.side === side) return;
    entry.seek = playbackTime();
    entry.side = side;
    notify();
  }
  function renderHistory(id, view) {
    const signature = JSON.stringify([id, view.history, view.versions.map(row => row.version_id)]);
    if (historySignature === signature) return;
    historySignature = signature;
    const nodes = view.history.map(event => {
      const item = document.createElement('li');
      const date = new Date(Number(event.created_at) * 1000);
      const time = Number.isFinite(date.getTime()) ? date.toLocaleString('zh-CN') + ' · ' : '';
      item.textContent = time + (event.action === 'restore' ? '恢复' : '采用') + ' ' + event.source.version_id;
      if (view.versions.some(source => sameSource(source, event.source))) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'text-button';
        button.textContent = '查看此版本';
        button.addEventListener('click', () => {
          if (getContext().project?.id === id) openVersion(event.source.version_id);
        });
        item.append(button);
      }
      return item;
    });
    field('history-items').replaceChildren(...nodes);
  }

  function render() {
    const { project, epoch, workflowView, deliverySequence } = getContext();
    const id = project?.id;
    const entry = entries.get(id);
    const view = entry?.view;
    $('production-formal-versions').hidden = !view;
    const candidate = view && candidateFor(entry, deliverySequence);
    const adopted = inDeliverySequence(view?.adopted, deliverySequence) ? view.adopted : null;
    const compareAvailable = Boolean(candidate && adopted && !sameSource(candidate, adopted));
    const playingCurrent = compareAvailable && entry.side === 'current';
    field('compare').hidden = !compareAvailable;
    field('compare-current').setAttribute('aria-pressed', String(playingCurrent));
    field('compare-candidate').setAttribute('aria-pressed', String(compareAvailable && !playingCurrent));
    field('confirmation').hidden = workflowView === 'history' || !candidate || sameSource(candidate, adopted) || playingCurrent;
    if (!view) return null;
    const versions = view.versions.filter(source => inDeliverySequence(source, deliverySequence));
    field('current').textContent = adopted ? '当前采用版本 ' + adopted.version_id
      : deliverySequence === undefined ? '尚未采用正式制作版本' : '本次制作尚未采用正式版本';
    const options = [['', adopted ? '跟随当前采用版本' : '选择正式版本'], [DRAFT_VIEW, '查看整片草稿'], ...versions.map(source => [
      source.version_id, (sameSource(source, adopted) ? '当前采用 · ' : '') + source.version_id,
    ])];
    const nextPickerSignature = JSON.stringify(options);
    const picker = field('version');
    if (nextPickerSignature !== pickerSignature) {
      picker.replaceChildren(...options.map(([id, label]) => {
        const option = document.createElement('option');
        option.value = id;
        option.textContent = label;
        return option;
      }));
      pickerSignature = nextPickerSignature;
    }
    const selectedValue = entry.candidateId === DRAFT_VIEW ? DRAFT_VIEW : candidate?.version_id ?? '';
    if (picker.value !== selectedValue) picker.value = selectedValue;
    field('picker').hidden = !versions.length;
    field('history').hidden = deliverySequence !== undefined || !view.history.length;
    renderHistory(id, view);

    const restoring = Boolean(candidate && adopted && (view.versions.indexOf(candidate) > view.versions.indexOf(adopted)
      || view.history.some(event => sameSource(event.source, candidate))));
    const blocked = stagedDeliveryMessage(candidate);
    const canApply = entry.readEpoch === epoch && !playingCurrent && !entry.intent && !entry.busy && !blocked;
    field('acknowledge').checked = canApply && entry.acknowledged;
    field('acknowledge').disabled = !canApply;
    field('acknowledge-label').textContent = candidate
      ? (restoring ? '确认恢复 ' : '确认采用 ') + candidate.version_id : '';
    field('apply').textContent = restoring ? '恢复所选版本' : '采用所选版本';
    field('apply').disabled = field('confirmation').hidden || !canApply || !entry.acknowledged;
    field('error').textContent = entry.readError || entry.error || blocked
      || (entry.busy ? '正在提交版本选择。' : entry.intent ? '提交结果待确认，正在读取采用记录。' : '');
    field('error').hidden = !field('error').textContent;
    field('retry').hidden = workflowView === 'history' || !inDeliverySequence(entry.intent?.source, deliverySequence) || entry.busy;
    field('retry').disabled = entry.readEpoch !== epoch;
    const source = entry.candidateId === DRAFT_VIEW ? null : playingCurrent ? adopted : candidate ?? adopted;
    if (!source) return null;
    return {
      source, seek: entry.seek, explicit: Boolean(candidate),
      label: sameSource(source, adopted) ? '当前采用版本' : '所选正式版本',
    };
  }

  function reconcile(entry, view) {
    if (entry.view && view.revision < entry.view.revision) return null;
    if (entry.view?.revision !== view.revision) {
      entry.acknowledged = false;
      if (entry.side === 'current' && !sameSource(entry.view?.adopted, view.adopted)) {
        entry.side = 'candidate';
        entry.seek = null;
      }
    }
    entry.view = view;
    const intent = entry.intent;
    const event = intent && view.history.find(item => item.request_key === intent.key
      && item.revision === intent.body.expected_selection_revision + 1 && sameSource(item.source, intent.source));
    if (event) {
      entry.intent = null;
      entry.error = '';
    }
    return event;
  }

  async function load(id, epoch) {
    if (!contextMatches(id, epoch)) return;
    const entry = entryFor(id);
    const ticket = ++entry.ticket;
    const current = () => contextMatches(id, epoch) && ticket === entry.ticket;
    try {
      const view = readView(await request(pathFor(id)), id);
      if (!current()) return;
      if (entry.view && view.revision < entry.view.revision) return;
      if (entry.readEpoch !== epoch) entry.acknowledged = false;
      reconcile(entry, view);
      entry.readEpoch = epoch;
      entry.readError = '';
    } catch (error) {
      if (!current()) return;
      entry.readEpoch = null;
      entry.acknowledged = false;
      if (entry.view) entry.readError = '暂时无法读取当前采用版本，请重新读取制作状态。';
      if (error?.status === 401) onError(error);
    }
    notify();
  }

  async function apply(retry = false) {
    const { project, epoch, workflowView, deliverySequence } = getContext();
    if (workflowView === 'history') return;
    const id = project?.id;
    const entry = entries.get(id);
    if (!entry?.view || entry.readEpoch !== epoch || entry.busy) return;
    if (retry) {
      if (!inDeliverySequence(entry.intent?.source, deliverySequence)) return;
    } else {
      const source = candidateFor(entry, deliverySequence);
      if (entry.intent || !entry.acknowledged || entry.side !== 'candidate' || !source
          || sameSource(source, entry.view.adopted) || stagedDeliveryMessage(source)) return;
      entry.intent = { key: makeRequestKey(), source, body: {
        version_id: source.version_id, expected_selection_revision: entry.view.revision,
      } };
    }
    const { key, body } = entry.intent;
    entry.ticket++;
    entry.busy = true;
    entry.acknowledged = false;
    entry.error = '';
    notify();
    try {
      const raw = await request(pathFor(id), { method:'POST', body, idempotencyKey:key });
      const view = readView(raw, id);
      entry.ticket++;
      const event = reconcile(entry, view);
      if (event && contextMatches(id, epoch)) {
        onSuccess(event.action === 'restore' ? '已恢复所选正式版本。' : '已采用所选正式版本。');
      }
    } catch (error) {
      if (Number.isInteger(error?.status) && error.status < 500 && ![408, 429].includes(error.status)) {
        entry.intent = null;
        entry.readEpoch = null;
        entry.error = error.status === 409 ? '采用状态已变化。请核对当前版本后重新确认。' : mutationErrorLabel(error);
      }
      if (contextMatches(id, epoch) && error?.status === 401) onError(error);
    } finally {
      entry.busy = false;
      if (getContext().project?.id === id) {
        notify();
        try { await refresh(); } catch (error) { onError(error); }
      }
    }
  }

  field('version').addEventListener('change', event => openVersion(event.target.value));
  field('compare-current').addEventListener('click', () => compare('current'));
  field('compare-candidate').addEventListener('click', () => compare('candidate'));
  field('acknowledge').addEventListener('change', event => {
    const { project, epoch } = getContext();
    const entry = entries.get(project?.id);
    if (!entry || entry.readEpoch !== epoch || entry.intent || entry.side !== 'candidate') return;
    entry.acknowledged = event.target.checked;
    notify();
  });
  field('apply').addEventListener('click', () => apply());
  field('retry').addEventListener('click', () => apply(true));

  return {
    load, render,
    visible: id => Boolean(entries.get(id)?.view?.versions.length),
    adoptedVersion: id => entries.get(id)?.view?.adopted ?? null,
    hasRefreshableOperation: id => Boolean(entries.get(id)?.intent),
    clearPlayer(id) {
      const entry = entries.get(id);
      if (!entry) return;
      entry.candidateId = DRAFT_VIEW;
      entry.side = 'candidate';
      entry.seek = null;
      entry.acknowledged = false;
    },
  };
}
