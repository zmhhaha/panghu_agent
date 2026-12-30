import test from 'node:test';
import assert from 'node:assert/strict';
import {deflateSync} from 'node:zlib';
import {createFilmStability,pixelDifference} from '../../video_workbench/motion_renderer/film_stability.mjs';

function sample(step,count=1,channel=0) {
 const chunk=(name,raw)=>{
  const bytes=Buffer.alloc(raw.length+12);bytes.writeUInt32BE(raw.length);
  bytes.write(name,4);raw.copy(bytes,8);return bytes;
 };
 const header=Buffer.alloc(13);header.writeUInt32BE(40);header.writeUInt32BE(25,4);
 header[8]=8;header[9]=6;
 const data=Buffer.alloc(161*25);
 for(let i=0;i<count;i++)data[1+4*i+channel]=step;
 return Buffer.concat([Buffer.from('89504e470d0a1a0a','hex'),chunk('IHDR',header),
   chunk('IDAT',deflateSync(data)),chunk('IEND',Buffer.alloc(0))]);
}

test('rounding budget requires sparse, low amplitude and unchanged alpha together',()=>{
 const a=sample(0);
 assert.deepEqual(pixelDifference(a,sample(2)),{allowed:true,changed_pixels:1,max_delta:2});
 for(const b of [sample(3),sample(1,2),sample(1,1,3)])assert.equal(pixelDifference(a,b).allowed,false);
 assert.throws(()=>pixelDifference(a,a.subarray(0,20)));
});

test('reconstruction keeps both hashes and fails on a high-contrast detail',()=>{
 const policy=createFilmStability([8,8,8,8]);
 policy.repeat(8,sample(0));
 const proof=policy.repeat(8,sample(2));
 assert.notEqual(proof.reference_sha256,proof.observed_sha256);
 assert.equal(proof.max_delta,2);
 assert.throws(()=>policy.repeat(8,sample(254)),error=>{
  assert.equal(error.failure.frame,8);
  assert.equal(error.failure.comparison,'repeat');
  assert.equal(error.failure.max_delta,254);
  assert.equal(error.images.length,2);
  return true;
 });
});

test('after a late paint two further independent confirmations are required',async()=>{
 for(const sequence of [[0,123,123,123],[0,123,123,99]]) {
  let i=0;
  const page={screenshot:async()=>sample(sequence[i++]),waitForTimeout:async ms=>assert.equal(ms,100)};
  const policy=createFilmStability([1],true);
  if(sequence[3]===123) {
   assert.deepEqual(await policy.capture(page,1,{}),sample(123));
   assert.equal(policy.finish().settle_screenshots,2);
  }else await assert.rejects(policy.capture(page,1,{}),e=>e.failure.comparison==='idle'&&e.failure.frame===1);
  assert.equal(i,4);
 }
});
