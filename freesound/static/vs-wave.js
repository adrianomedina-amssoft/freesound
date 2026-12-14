const resources = new Map();
async function decode(url) {
  const response = await fetch(url, {signal: AbortSignal.timeout(10000)});
  if (!response.ok) throw Error();
  const data = new Uint8Array(await response.arrayBuffer());
  if (String.fromCharCode(...data.slice(0, 4)) !== 'VS01') throw Error();
  const rows = [];
  for (let i = 4; i < data.length;) {
    const count = data[i] + 256 * data[i + 1];
    i += 2;
    if (![2048, 4096].includes(count) || i + count > data.length) throw Error();
    rows.push(data.subarray(i, i + count));
    i += count;
  }
  return rows;
}

const palette = ['#1d9fb5','#10b69b','#00c67a','#00dc50','#75d643','#daca3c','#ffc83a','#ff0046'];

function paint(canvas, image, row) {
  const w = image.clientWidth, h = image.clientHeight;
  if (!w || !h) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = Math.round(w * scale);
  canvas.height = Math.round(h * scale);
  canvas.style.width = w + 'px';
  canvas.style.height = h + 'px';
  const ctx = canvas.getContext('2d');
  const mid = canvas.height / 2;
  // Average coverage within each device pixel so short clicks keep their gaps.
  for (let x = 0; x < canvas.width; x++) {
    const start = Math.floor(x * row.length / canvas.width);
    const end = Math.max(start + 1, Math.floor((x+1) * row.length / canvas.width));
    let total = 0, peak = 0;
    for (let i = start; i < end; i++) {
      total += row[i] >> 3;
      if ((row[i] >> 3) > (peak >> 3)) peak = row[i];
    }
    const radius = mid * (total / (end-start) * .72 + (peak >> 3) * .28) / 31;
    ctx.fillStyle = palette[peak & 7];
    ctx.fillRect(x, mid - radius, 1, radius * 2);
  }
}

function attach(host, image) {
  const {vsWave, png, index} = host.dataset;
  const canvas = document.createElement('canvas');
  canvas.style.cssText = 'position:absolute;left:0;top:50%;transform:translateY(-50%);pointer-events:none';
  canvas.setAttribute('aria-hidden', 'true');
  const isWave = () => image.src.startsWith('data:');
  let row, failed = false;
  function fallback() {
    failed = true;
    canvas.remove();
    if (image === host) image.dataset.wave = png;
    else host.dataset.waveform = png;
    if (isWave()) image.src = png;
  }
  if (!window.ResizeObserver || !window.IntersectionObserver || !canvas.getContext('2d')) return fallback();
  const redraw = () => {
    canvas.hidden = !isWave();
    if (!canvas.hidden && row) paint(canvas, image, row);
  };
  const visible = new IntersectionObserver(async entries => {
    if (!entries.some(entry => entry.isIntersecting) || !isWave() || failed) return;
    visible.disconnect();
    try {
      if (!resources.has(vsWave)) resources.set(vsWave, decode(vsWave));
      const rows = await resources.get(vsWave);
      const expected = index === undefined ? 1 : host.closest('.vs-stems').children.length;
      if (rows.length !== expected) throw Error();
      row = rows[Number(index || 0)];
      if (!row) throw Error();
      image.after(canvas);
      redraw();
      new ResizeObserver(redraw).observe(image);
    } catch { fallback(); }
  });
  new MutationObserver(() => {
    redraw();
    if (!row && !failed && isWave()) {
      visible.disconnect();
      visible.observe(image);
    }
  }).observe(image, {attributes:true, attributeFilter:['src']});
  visible.observe(image);
}

for (const host of document.querySelectorAll('[data-vs-wave]')) {
  const find = () => host.matches('img') ? host : host.querySelector('.bw-player__img');
  if (find()) attach(host, find());
  else {
    const observer = new MutationObserver(() => {
      if (find()) {
        observer.disconnect();
        attach(host, find());
      }
    });
    observer.observe(host, {childList:true, subtree:true});
  }
}
