"""Run the real Pi tools against an attempt-local, synthetic preview host."""

from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest


EXTENSION = Path(__file__).resolve().parents[2] / 'agent_service' / 'film_preview_extension.mjs'


def run(script):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is required for Pi extension tests')
    # Use a short path even when the pytest checkout is deep (sockaddr_un).
    with tempfile.TemporaryDirectory() as directory:
        result = subprocess.run([node, '--input-type=module', '-e', HOST + script, EXTENSION.as_uri()],
                                cwd=Path(directory).resolve(), text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr


HOST = r"""
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import net from 'node:net';
import path from 'node:path';
const register = (await import(process.argv[1])).default;
const address = path.join(process.cwd(), '.film-preview.sock');
let endpoint = address;
if (process.platform === 'win32') {
  // Node uses named pipes for Windows IPC. Retain the fixed-path assertion.
  endpoint = '\\\\.\\pipe\\film-preview-test-' + process.pid;
  const { lstat } = fs, { createConnection } = net;
  fs.lstat = async name => name === address ? { isSocket: () => true } : lstat(name);
  net.createConnection = name => {
    assert.equal(name, address);
    return createConnection(endpoint);
  };
}
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const jpeg = (n, size = 5) => Buffer.concat([Buffer.from([255,216]), Buffer.alloc(size - 4, n),
  Buffer.from([255,217])]).toString('base64');
const first = '{"module":{"title":"日光"}}' + '\n', second = '{"module":{"title":"夕阳"}}';
await fs.mkdir('inputs');
async function clock(end, art_direction) {
  await fs.writeFile('inputs/animation-film-module-input.json', JSON.stringify({
    art_direction,
    film_context: { current_scene_index: 1, film: { scenes: [{}, { start_seconds: 73/24,
      end_seconds: end, leading_silence_seconds: 0.25, trailing_silence_seconds: 0.25 }] } }
  }));
}
await clock(121/24);
await fs.writeFile('output.json', first);
const requests = [];
let reply = async request => ({ remaining: 4 - requests.length,
  images: request.frames.map(n => jpeg(n + (request.output_sha256 === sha(first) ? 0 : 100))) });
const server = net.createServer(socket => {
  let data = '';
  socket.on('data', async chunk => {
    data += chunk;
    if (!data.includes('\n')) return;
    const request = JSON.parse(data);
    assert.deepEqual(Object.keys(request).sort(), request.components
      ? ['components','frames','output_sha256'] : ['frames','output_sha256']);
    assert.equal(request.output_sha256, sha(await fs.readFile('output.json')));
    requests.push(request);
    const value = await reply(request);
    if (value) socket.end(JSON.stringify(value) + '\n');
  });
});
await new Promise(resolve => server.listen(endpoint, resolve));
server.unref();
function session() {
  const tools = new Map();
  register({registerTool(t) { tools.set(t.name, t); }});
  assert.equal(tools.size, 6);
  for (const tool of tools.values()) assert.equal(tool.parameters.additionalProperties, false);
  return (name, args = {}, signal) => tools.get(name).execute('id', args, signal);
}
const call = session(), slot = {slot: 1};
const images = result => result.content.filter(part => part.type === 'image').map(part => part.data);
"""


def test_author_previews_revises_compares_and_restores_exact_bytes():
    run(r"""
    await assert.rejects(call('save_checkpoint', slot), /render_current_first/);
    const overview = await call('render_preview');
    assert.deepEqual(overview.details.frames, [0,16,31,47]);
    assert.equal(overview.details.output_sha256, sha(first));
    assert.equal(overview.details.remaining, 3);
    assert.match(overview.content[1].text, /global frame 73/);
    assert.match(overview.content.at(-2).text, /global frame 120/);
    const motion = await call('inspect_motion', {start_frame: 14, end_frame: 19});
    assert.deepEqual(images(motion), [14,15,16,17,18,19].map(n => jpeg(n)));
    await call('save_checkpoint', slot);
    await fs.writeFile('output.json', second);
    await assert.rejects(call('save_checkpoint', slot), /render_current_first/);
    await call('inspect_frames', {frames: [15,16,17,23]});
    await assert.rejects(call('compare_versions', {...slot,frames:[23]}), /matching_frames_required/);
    const comparison = await call('compare_versions', {...slot,frames:[15,16,17]});
    assert.deepEqual(images(comparison), [15,115,16,116,17,117].map(n => jpeg(n)));
    assert.equal(comparison.details.images_remaining, 4);
    assert.equal(comparison.details.checkpoint_sha256, sha(first));
    assert.equal(comparison.details.output_sha256, sha(second));
    await assert.rejects(call('compare_versions', {...slot,frames:[15,16,17]}), /image_budget/);
    await call('restore_checkpoint', slot);
    assert.equal(await fs.readFile('output.json', 'utf8'), first);
    assert.equal(requests.length, 3);
    await assert.rejects(session()('restore_checkpoint', slot), /empty_slot/);
    assert.deepEqual((await fs.readdir('.')).filter(n => n.includes('output')), ['output.json']);
    """)


def test_fixed_arguments_clock_links_and_source_race():
    run(r"""
    for (const frames of [[1,1], [-1], [4,3], [48], [1.5], [false], [], [0,1,2,3,4,5,6]]) {
      await assert.rejects(call('inspect_frames', {frames}), /invalid_frames/);
    }
    await assert.rejects(call('inspect_motion', {start_frame:1,end_frame:48}), /invalid_frames/);
    await assert.rejects(call('render_preview', {path:'other'}), /invalid_arguments/);
    await assert.rejects(call('restore_checkpoint', {slot:'1'}), /invalid_arguments/);
    assert.equal(requests.length, 0);
    await clock(4.05);
    await assert.rejects(session()('render_preview'), /clock_invalid/);
    await clock(74/24);
    assert.deepEqual((await session()('render_preview')).details.frames, [0]);
    await call('render_preview');
    await call('save_checkpoint', slot);
    await fs.link('output.json', 'foreign');
    await assert.rejects(call('render_preview'), /unsafe_file/);
    await assert.rejects(call('restore_checkpoint', slot), /unsafe_file/);
    await fs.unlink('output.json');
    if (process.platform !== 'win32') {
      await fs.symlink('foreign', 'output.json');
      await assert.rejects(call('restore_checkpoint', slot), /unsafe_file/);
      await assert.rejects(call('render_preview'), /unsafe_file/);
      await fs.unlink('output.json');
    }
    await fs.writeFile('output.json', second);
    reply = async ({frames}) => {
      await fs.writeFile('output.json', 'changed');
      return {remaining:1,images:frames.map(n => jpeg(n))};
    };
    await assert.rejects(call('inspect_frames', {frames:[1]}), /file_changed/);
    await assert.rejects(call('save_checkpoint', slot), /render_current_first/);
    assert.equal(await fs.readFile('foreign','utf8'), first);
    """)


def test_component_studies_compare_the_same_views_and_restore_the_original_sketch():
    run(r"""
    await clock(121/24, {assets:[{id:'room'},{id:'pen'}]});
    const ids=['room','pen'], frames=[4,8];
    const study={frames,components:ids};
    for(const components of [[],['room','room'],['../other'],['table'],['pen',false]]){
      await assert.rejects(call('inspect_frames',{frames,components}), /invalid_components/);
    }
    reply = async request => ({remaining:4-requests.length, painted:['room'], needs_study:['pen'],
      images:request.frames.map(n=>jpeg(n + (request.output_sha256 === sha(first) ? 0 : 100)))});
    const v1=await call('inspect_frames',study);
    assert.deepEqual(v1.details.components, ids);
    assert.deepEqual(v1.details.not_painted,['pen']);
    await call('save_checkpoint',slot);
    await fs.writeFile('output.json',second);
    await call('inspect_frames',study);
    const pair=await call('compare_versions',{...slot,frames});
    assert.deepEqual(images(pair),[4,104,8,108].map(n=>jpeg(n)));
    await call('inspect_frames',{frames,components:['pen','room']});
    await assert.rejects(call('compare_versions',{...slot,frames}),/matching_scope_required/);
    const scene = await call('inspect_frames',{frames});
    assert.deepEqual(scene.details.needs_study,['pen']);
    await assert.rejects(call('compare_versions',{...slot,frames}),/matching_scope_required/);
    await call('restore_checkpoint',slot);
    assert.equal(await fs.readFile('output.json','utf8'),first);
    """)


def test_actual_pi_reader_and_tool_descriptions_expose_direction_actor_and_cut_boundaries():
    run(r"""
    const tools = new Map();
    const pi = {registerTool(t){tools.set(t.name,t);}};
    register(pi);
    (await import(new URL('./read_film_revision_extension.mjs',process.argv[1]))).default(pi);
    await fs.mkdir('inputs/animation-skills');
    const art_direction={style:'coherent',continuity:'facing right',assets:[],components:{},
      scene_plan:{action:'reach',blocking:'lean',shots:[{at:0,camera:'wide'},
        {at:0.25,camera:'medium'},{at:0.75,camera:'detail'}]}};
    await clock(121/24,art_direction);
    const name='inputs/animation-film-module-input.json';
    const doc=JSON.parse(await fs.readFile(name,'utf8'));
    doc.constraints={online_characters:{required:true,sources:{
      'assets/art/cast/actor.mjs':'export function storyPose(f){return {prop:[f,30]}}'}}};
    doc.scene={instruction:'Use storyPose for the rehearsed beat'};
    await fs.writeFile(name,JSON.stringify(doc));
    const input=await tools.get('read_inputs').execute('id',{});
    assert.deepEqual(JSON.parse(input.content[0].text.split('\n')[1]),doc);
    const desc=[...tools.values()].map(t=>t.description).join('\n');
    for(const keyword of ['art_direction','scene_plan','storyPose','pose.prop']) assert.ok(desc.includes(keyword));
    const view=await call('render_preview');
    assert.deepEqual(view.details.planned_shot_starts,[0,12,36]);
    assert.deepEqual(view.details.frames,[0,11,12,35,36,47]);
    """)


def test_busy_cancel_bad_host_data_and_controlled_errors():
    run(r"""
    const cancel = new AbortController();
    const pending = new Promise(resolve => {reply = async () => {resolve();};});
    const request = call('render_preview', {}, cancel.signal);
    await pending;
    await assert.rejects(call('render_preview'), /busy/);
    cancel.abort();
    await assert.rejects(request, /cancelled/);
    await assert.rejects(call('render_preview', {}, cancel.signal), /cancelled/);
    reply = async () => ({error:'preview_policy_blocked'});
    await assert.rejects(call('render_preview'), /film_preview_policy_blocked/);
    const miss = 'preview_hand_target_miss_adjust_pose_frames_1434_1435_1436_1437_1438_1439';
    reply = async () => ({error:miss});
    await assert.rejects(call('render_preview'), {message:'film_' + miss});
    reply = async () => ({remaining:2,images:['invalid']});
    await assert.rejects(call('inspect_frames', {frames:[1]}), /bad_image/);
    reply = async () => ({remaining:2,images:[jpeg(1,131073)]});
    await assert.rejects(call('inspect_frames', {frames:[1]}), /bad_image/);
    reply = async () => ({remaining:1,images:[]});
    await assert.rejects(call('render_preview'), /bad_response/);
    await assert.rejects(call('save_checkpoint', slot), /render_current_first/);
    """)


def test_compare_counts_against_total_image_bytes():
    run(r"""
    reply = async ({frames}) => ({remaining:2,images:frames.map(n => jpeg(n,131072))});
    const args = {start_frame: 0, end_frame: 47};
    const view = await call('inspect_motion', args);
    assert.deepEqual(view.details.frames, [0,9,19,28,38,47]);
    await call('save_checkpoint', slot);
    await fs.writeFile('output.json', second);
    await call('inspect_motion', args);
    await assert.rejects(call('compare_versions', {slot:1,frames:[0,9,19]}), /image_budget/);
    await fs.writeFile('output.json', 'third');
    await assert.rejects(call('inspect_motion', args), /image_budget/);
    await assert.rejects(call('save_checkpoint', slot), /render_current_first/);
    await call('restore_checkpoint', slot);
    assert.equal(await fs.readFile('output.json', 'utf8'), first);
    """)
