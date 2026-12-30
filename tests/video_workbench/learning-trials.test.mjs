import test from 'node:test';
import assert from 'node:assert/strict';
import {mountLearningTrials, pairing} from '../../video_workbench/animation_lab_web/learning-trials.mjs';

test('pairing preserves direction and rejects partial or repeated controls', () => {
  assert.deepEqual(pairing([['after', 'before']]), {commission_ids:['after'],baseline_ids:['before']});
  assert.deepEqual(pairing([['after', '']]), {commission_ids:['after']});
  for (const rows of [[],[['a','a']], [['a','b'],['b','c']], [['a','b'],['c','']], Array(13).fill(['a',''])])
    assert.throws(() => pairing(rows));
});

class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.events = {}; }
  addEventListener(name, cb) { this.events[name] = cb; }
  removeEventListener(name) { delete this.events[name]; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this[name] = value; }
  querySelectorAll(tag) {
    const children = this.children.filter(item => item instanceof Node);
    return [...children.filter(item => item.tag === tag), ...children.flatMap(c => c.querySelectorAll(tag))];
  }
  click() { return this.events.click(); }
  pause() { this.paused = true; }
}
test('no analysis on load, blind videos on demand, explicit scoped vote only', async () => {
  const box = new Node('details'), content = new Node('div'), calls = [];
  const doc = {createElement: name => new Node(name), getElementById: id => id.endsWith('content') ? content : box};
  mountLearningTrials(doc, async (path, options) => {
    calls.push([path, options]);
    if (options) return {summary:'记录',left_title:'片甲',right_title:'片乙'};
    return {summary:'验证',blind:[{id:'pair',goal:'同一命题',left_url:'a',right_url:'b'}],calibration:{summary:'未投票'}};
  }, () => [], url => url);
  assert.equal(calls.length,0);
  box.open = true; await box.events.toggle();
  assert.deepEqual(calls,[['api/method-lab/learning/trials', undefined]]);
  assert.equal(content.querySelectorAll('video').length,0);
  const pair = content.querySelectorAll('details').find(n => n.children[0].textContent.startsWith('同题盲评'));
  pair.open=true;pair.events.toggle();
  assert.equal(content.querySelectorAll('video').length,2);
  const vote = pair.querySelectorAll('button')[0];
  pair.querySelectorAll('textarea')[0].value = ' A的停顿更清楚 ';
  await vote.click();
  assert.equal(calls[1][0],'api/method-lab/learning/vote');
  assert.deepEqual(JSON.parse(calls[1][1].body),{id:'pair',preference:'left',comment:'A的停顿更清楚'});
  assert.equal(vote.disabled,true);
  assert.equal(calls.length,2);
});
