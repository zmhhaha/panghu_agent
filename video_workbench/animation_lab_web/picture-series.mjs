// Compare independently rendered projects, never panels within one image.
// Uses only the authenticated picture artifact URLs already on gallery cards.
const GRID = 96;
const pct = n => (100 * n).toFixed(1) + '%';
function measure(pixels) {
  if (pixels?.length !== GRID * GRID * 4) throw Error('图片样本不完整');
  const bins = new Float64Array(64), y = new Float64Array(GRID * GRID);
  let mean = 0, edges = 0, top = 0, right = 0;
  for (let i = 0; i < y.length; i++) {
    const p = 4*i, alpha = pixels[p+3]/255;
    const channel = index => pixels[p+index] * alpha + 255*(1-alpha);
    const r = channel(0), g = channel(1), b = channel(2);
    bins[(r>>6)*16 + (g>>6)*4 + (b>>6)] += 1/y.length;
    const l = y[i] = (.2126*r + .7152*g + .0722*b) / 255;
    mean += l;
    const x = i % GRID;
    top += (i < y.length / 2 ? 1 : -1) * l;
    right += (x >= GRID / 2 ? 1 : -1) * l;
    if (x) edges += Math.abs(l-y[i-1]);
    if (i >= GRID) edges += Math.abs(l-y[i-GRID]);
  }
  return {bins, mean:mean/y.length, edges:edges/(2*GRID*(GRID-1)), top:2*top/y.length, right:2*right/y.length};
}

export function compareSeries(rows) {
  if (rows.length < 2 || rows.length > 6 || rows.some(row => !row.id || !row.sha256)
      || new Set(rows.map(row=>row.id)).size !== rows.length ||
      new Set(rows.map(row=>row.sha256)).size !== rows.length) throw Error('请选择 2 至 6 个项目，每张图片必须独立且不重复');
  const samples = rows.map(row => measure(row.pixels));
  return samples.slice(1).map((s,i) => {
    const a = samples[0];
    const palette = a.bins.reduce((sum,n,k) => sum + Math.min(n,s.bins[k]),0);
    return {id:rows[i+1].id, reference:rows[0].id, palette:Math.min(1,palette),
      brightness:s.mean-a.mean, texture:s.edges-a.edges,
      top_minus_bottom:s.top-a.top, right_minus_left:s.right-a.right};
  });
}

async function read(doc, fetcher, item) {
  const response = await fetcher(item.url,{credentials:'same-origin', mode:'same-origin',redirect:'error',cache:'no-store'});
  if (!response.ok) throw Error('作品读取失败，请重新选择图片');
  const blob = await response.blob();
  if (!['image/png','image/jpeg','image/webp'].includes(blob.type) || blob.size > 32 * 1024 * 1024)
    throw Error('没有可测量的图片');
  const bytes = await crypto.subtle.digest('SHA-256',await blob.arrayBuffer());
  const sha256 = Array.from(new Uint8Array(bytes),x=>x.toString(16).padStart(2,'0')).join('');
  const bitmap = await createImageBitmap(blob);
  try {
    const canvas = doc.createElement('canvas');
    canvas.width = canvas.height = GRID;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(bitmap,0,0,GRID,GRID);
    return {...item,sha256,pixels:ctx.getImageData(0,0,GRID,GRID).data};
  } finally { bitmap.close(); }
}

export function mountSeries(doc, fetcher) {
  const anchor = doc.getElementById('picture-cards');
  if (!anchor?.before) return null;
  const make = (tag, value = '') => { const e=doc.createElement(tag); e.textContent=value; return e; };
  const panel = make('details'), badge=make('summary'), selected=make('p'), start=make('button','比较选中作品');
  const clear=make('button','清空选择'), output=make('div');
  panel.className='panel';
  start.type=clear.type='button'; start.className=clear.className='button secondary';
  panel.append(badge,make('p','从不同项目选 2 至 6 张图，首张作为参照。仅在本页计算，不触发创作或采用。'),selected,start,clear,output);
  anchor.before(panel);
  const items=new Map();
  let scope, generation=0;
  function refresh() {
    generation++;
    output.replaceChildren();
    selected.textContent=Array.from(items.values(), item=>item.title).join(' · ');
    badge.textContent='系列一致性 · 已选 '+items.size+' 张';
    start.disabled=items.size < 2;
    for (const box of anchor.querySelectorAll('[data-series-project]')) box.checked=items.has(box.dataset.seriesProject);
  }
  clear.onclick=()=>{ items.clear(); refresh(); };
  start.onclick=async()=>{
    const job=++generation;
    start.disabled=true;
    output.replaceChildren(make('p','正在读取所选作品…'));
    try {
      const rows=[];
      for (const item of Array.from(items.values())) {
        rows.push(await read(doc,fetcher,item));
        if (job!==generation) return;
      }
      const comparisons=compareSeries(rows);
      output.replaceChildren(make('p','色彩重合度按 64 个色区的面积计算。其他数值为相对首张的差值，正数表示更强。纹理按相邻亮度变化估计。'));
      const report={schema:'picture.series.v1', grid:GRID, palette_bins:64,
        samples:rows.map(({id,title,sha256,url})=>({id,title,sha256,artifact:new URL(url).pathname})), comparisons};
      const cards=make('div'); cards.className='gallery-grid'; output.append(cards);
      rows.forEach((row,i)=>{
        const article=make('article'), image=make('img'), result=comparisons[i-1];
        article.className='effect-card'; image.src=row.url; image.alt=row.title; image.className='picture-card-image';
        const original=make('a','查看原图');
        original.href=row.url; original.target='_blank'; original.rel='noopener noreferrer';
        article.append(image,make('strong',row.title),original,make('small',row.sha256.slice(0,12)));
        if (result) {
          article.append(make('p','色彩重合 '+pct(result.palette)+' · 亮度差 '+pct(result.brightness)+' · 纹理差 '+pct(result.texture)),
            make('p','上下明暗差变化 '+pct(result.top_minus_bottom)+' · 左右明暗差变化 '+pct(result.right_minus_left)));
          result.manual={};
          for (const key of ['字体与字重','材质','光线方向','配色']) {
            const label=make('label',key), control=make('select');
            for (const text of ['待核对','一致','有偏差','不适用']) control.append(make('option',text));
            result.manual[key]=control.value;
            control.onchange=()=>{ result.manual[key]=control.value; };
            label.append(control); article.append(label);
          }
        } else article.append(make('p','参照作品'));
        cards.append(article);
      });
      const save=make('button','导出本次对照记录');
      save.className='button secondary'; save.type='button';
      save.onclick=()=>{
        const link=make('a'); link.download='picture-series.json';
        const url=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:'application/json'}));
        link.href=url; link.click(); setTimeout(()=>URL.revokeObjectURL(url),1000);
      };
      output.append(make('p','请对照原图核验字形、材质和照明。测量结果不自动判定美学质量。'),save);
    } catch (error) {
      if (job===generation) output.replaceChildren(make('p',error.message));
    } finally { if (job===generation) start.disabled=items.size<2; }
  };
  return {
    owner(next) { if (scope!==next) { scope=next; items.clear(); refresh(); } },
    choose(card, project, url) {
      const name=make('label','加入系列对照'), box=make('input');
      box.type='checkbox'; box.dataset.seriesProject=project.id; box.checked=items.has(project.id);
      box.onchange=()=>{
        if (box.checked && items.size>=6) { box.checked=false; panel.open=true; return; }
        if (box.checked) items.set(project.id,{id:project.id,title:project.title,url});
        else items.delete(project.id);
        panel.open=Boolean(items.size);
        refresh();
      };
      name.className='checkbox-label'; name.prepend(box); card.append(name);
    },
  };
}
