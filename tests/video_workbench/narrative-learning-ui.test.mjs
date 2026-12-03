import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

import {shotSequence, timeLabel, timestampLink} from '../../video_workbench/web/learning-libraries.mjs';

test('original video timestamps retain the Bilibili part', () => {
  assert.equal(timestampLink('https://www.bilibili.com/video/BV1example/?p=2', 14.7),
    'https://www.bilibili.com/video/BV1example/?p=2&t=14');
  assert.equal(timestampLink('https://www.bilibili.com/video/BV1example/?p=2&t=14', 0),
    'https://www.bilibili.com/video/BV1example/?p=2&t=0');
  assert.equal(timestampLink('https://example.com/video.mp4', 4.5), 'https://example.com/video.mp4#t=4.5');
  assert.equal(timestampLink('javascript:alert(1)', 0), null);
  assert.equal(timestampLink('https://name:token@example.com/video', 0), null);
  assert.equal(timeLabel(2852), '47:32');
});

test('animatic preserves each shot duration while playing the supplied order', () => {
  const shots = [
    {id: 'later', start_seconds: 10, end_seconds: 11.25},
    {id: 'earlier', start_seconds: 1, end_seconds: 4},
    {id: 'invalid', start_seconds: 1, end_seconds: 1},
    {id: 'missing', start_seconds: null, end_seconds: 3},
  ];
  assert.deepEqual(shotSequence(shots).map(({id, duration}) => [id, duration]), [['later', 1.25], ['earlier', 3]]);
});

test('the workbench links to the same two independent entry paths as library navigation', () => {
  for (const name of ['index.html', 'learning-libraries.html']) {
    const html = readFileSync(new URL('../../video_workbench/web/' + name, import.meta.url), 'utf8');
    assert.match(html, /href="\/dev\/scripts\//);
    assert.match(html, /href="\/dev\/storyboards\//);
  }
});
