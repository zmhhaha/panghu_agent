import {learningLoginPath} from './learning-libraries.mjs';
import {createSoundRequest} from './sound-learning-request.mjs';

const endpoint = '/api/v1/sound-learning/pause-trials/';

export function trialMedia(url, origin, trialId, label) {
  if (typeof url !== 'string') return null;
  try {
    const parsed = new URL(url, origin);
    if (parsed.origin === origin
        && !parsed.username && !parsed.password
        && parsed.pathname === endpoint + encodeURIComponent(trialId) + '/media/' + label) return parsed.href;
  } catch {
    return null;
  }
  return null;
}

export function reviewVote(fields, answer) {
  return {
    naturalness_a: Number(fields.naturalness_a),
    naturalness_b: Number(fields.naturalness_b),
    preference: fields.preference,
    understanding_answer: answer,
    artifact_a: fields.artifact_a === 'yes',
    artifact_b: fields.artifact_b === 'yes',
    comment: fields.comment.trim(),
  };
}

async function mount(doc) {
  const get = id => doc.getElementById('pause-review-' + id);
  const status = get('status');
  if (!status) return;
  const trialId = new URL(window.location.href).searchParams.get('trial');
  const token = doc.querySelector('meta[name="learning-csrf-token"]')?.content || '';
  const request = createSoundRequest(token);
  const first = get('listen');
  const comparison = get('compare');
  const understanding = get('understanding');
  const vote = get('vote');
  const answer = get('answer');
  const a = get('a');
  const b = get('b');

  function showError(error) {
    get('error-text').textContent = error.message || '未能读取盲听任务。';
    get('error').hidden = false;
    const login = get('login');
    login.hidden = error.status !== 401;
    login.href = learningLoginPath(window.location);
  }

  function submitted() {
    first.hidden = true;
    comparison.hidden = true;
    a.pause();
    b.pause();
    status.textContent = '盲听已提交。';
  }

  let path;
  let initialAnswer;

  function showComparison(trial) {
    const media = trialMedia(trial.b_url, window.location.origin, trialId, 'b');
    if (!trial.answered || !trial.understanding_answer || !media) {
      throw new Error('未能恢复已保存的回答及录音 B。');
    }
    initialAnswer = trial.understanding_answer;
    answer.value = initialAnswer;
    answer.readOnly = true;
    understanding.querySelector('button[type="submit"]').hidden = true;
    a.pause();
    b.src = media;
    comparison.hidden = false;
  }

  try {
    if (!/^[a-zA-Z0-9_-]{1,100}$/.test(trialId || '')) throw new Error('请使用组织者提供的盲听链接。');
    path = endpoint + encodeURIComponent(trialId);
    const trial = await request(path);
    if (trial.state === 'voted' || trial.state === 'completed') return submitted();
    if (trial.state === 'closed') {
      status.textContent = '这次盲听已结束。';
      return;
    }
    const mediaA = trialMedia(trial.a_url, window.location.origin, trialId, 'a');
    if (!mediaA) throw new Error('此盲听任务的录音链接暂不可用。');
    get('question').textContent = trial.question;
    a.src = mediaA;
    if (trial.answered) showComparison(trial);
    first.hidden = false;
    status.textContent = '';
  } catch (error) {
    status.textContent = '';
    showError(error);
    return;
  }

  understanding.addEventListener('submit', async event => {
    event.preventDefault();
    if (initialAnswer || event.submitter.disabled) return;
    const draft = answer.value.trim();
    if (!draft) return showError(new Error('请先填写对 A 的理解。'));
    event.submitter.disabled = true;
    get('error').hidden = true;
    try {
      const saved = await request(path + '/answer', {understanding_answer: draft}, {includeRequestId: false});
      showComparison(saved);
      get('b-title').focus();
    } catch (error) {
      showError(error);
    } finally {
      event.submitter.disabled = false;
    }
  });

  vote.addEventListener('submit', async event => {
    event.preventDefault();
    if (!initialAnswer || event.submitter.disabled) return;
    event.submitter.disabled = true;
    get('error').hidden = true;
    try {
      const fields = Object.fromEntries(new FormData(vote));
      await request(path + '/vote', reviewVote(fields, initialAnswer), {includeRequestId: false});
      submitted();
    } catch (error) {
      showError(error);
    } finally {
      event.submitter.disabled = false;
    }
  });
}

if (typeof document !== 'undefined') mount(document);
