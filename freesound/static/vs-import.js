(() => {
  const form = document.querySelector('[data-vs-import]');
  if (!form) return;

  const fileInput = form.querySelector('input[type=file]');
  const send = form.querySelector('[type=submit]');
  const clear = form.querySelector('[data-clear]');
  const cancel = form.querySelector('[data-cancel]');
  const status = form.querySelector('[data-status]');
  const progress = form.querySelector('[data-progress]');
  const describe = form.querySelector('[data-describe]');
  const notes = form.querySelector('[data-notes]');
  const csrf = form.querySelector('[name=csrfmiddlewaretoken]').value;
  const pending = ['queued', 'processing'];
  let job;
  let controller;
  let timer;
  let checkingStatus = false;
  let canceling = false;

  const rules = JSON.parse(document.getElementById('vs-archive-rules').textContent);
  const inspection = form.querySelector('[data-inspection]');
  let inspecting = false;

  // Read only the end records and bounded central directory. The worker validates all audio.
  async function zipDirectory(file) {
    const read = async (offset, size) => {
      if (offset < 0 || offset + size > file.size) throw new Error('invalidZip');
      return new DataView(await file.slice(offset, offset + size).arrayBuffer());
    };
    const head = await read(0, 4);
    if (head.getUint32(0, true) !== 0x04034b50) throw new Error('invalidZip');
    const start = Math.max(0, file.size - 65535 - 22 - 20);
    const tail = await read(start, file.size - start);
    let end = tail.byteLength - 22;
    while (end >= 0 && (tail.getUint32(end, true) !== 0x06054b50 ||
      end + 22 + tail.getUint16(end + 20, true) !== tail.byteLength)) end--;
    if (end < 0 || tail.getUint32(end + 4, true) ||
      tail.getUint16(end + 8, true) !== tail.getUint16(end + 10, true)) throw new Error('invalidZip');
    let count = tail.getUint16(end + 10, true);
    let length = tail.getUint32(end + 12, true);
    let offset = tail.getUint32(end + 16, true);
    let boundary = start + end;
    if (end >= 20 && tail.getUint32(end - 20, true) === 0x07064b50) {
      if (tail.getUint32(end - 16, true) || tail.getUint32(end - 4, true) !== 1) throw new Error('invalidZip');
      boundary = Number(tail.getBigUint64(end - 12, true));
      const record = await read(boundary, 56);
      if (record.getUint32(0, true) !== 0x06064b50 || record.getUint32(16, true) ||
          record.getUint32(20, true) || record.getBigUint64(24, true) !== record.getBigUint64(32, true)) {
        throw new Error('invalidZip');
      }
      count = Number(record.getBigUint64(32, true));
      length = Number(record.getBigUint64(40, true));
      offset = Number(record.getBigUint64(48, true));
    }
    if (!count || count > rules.maxEntries || !length || length > rules.maxIndex) throw new Error('index');
    if (offset + length !== boundary) throw new Error('invalidZip');
    return {count, view: await read(offset, length)};
  }

  async function inspectZip(file) {
    const {count, view} = await zipDirectory(file);
    const names = new Set();
    const unsupported = [];
    const displayName = path => {
      const safe = path.replace(/[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/g, '�');
      return safe.length > 100 ? '…' + safe.slice(-100) : safe;
    };
    const utf8 = new TextDecoder('utf-8', {fatal: true});
    const legacy = new TextDecoder('windows-1252');
    const encoder = new TextEncoder();
    let total = 0, notes = 0, ignored = 0, pos = 0;
    for (let i = 0; i < count; i++) {
      if (pos + 46 > view.byteLength || view.getUint32(pos, true) !== 0x02014b50) throw new Error('invalidZip');
      const flags = view.getUint16(pos + 8, true);
      const method = view.getUint16(pos + 10, true);
      const size = view.getUint32(pos + 24, true);
      const nameLength = view.getUint16(pos + 28, true);
      const extra = view.getUint16(pos + 30, true);
      const comment = view.getUint16(pos + 32, true);
      const mode = view.getUint8(pos + 5) === 3 ? view.getUint32(pos + 38, true) >>> 28 : 0;
      if (!nameLength || nameLength > 768 || pos + 46 + nameLength + extra + comment > view.byteLength) {
        throw new Error('invalidZip');
      }
      const unsupportedFormat = (flags & 1) || ![0, 8].includes(method) || view.getUint16(pos + 34, true);
      const bytes = new Uint8Array(view.buffer, pos + 46, nameLength);
      const path = (flags & 2048 ? utf8 : legacy).decode(bytes).normalize('NFC');
      pos += 46 + nameLength + extra + comment;
      const directory = path.endsWith('/');
      const parts = (directory ? path.slice(0, -1) : path).split('/');
      if (unsupportedFormat || (mode && mode !== (directory ? 4 : 8)) || (directory && size) ||
          encoder.encode(path).length > 768 || parts.some(part => !part ||
          /^[ .]|[ .]$|[<>:"\\|?*\x00-\x1f\x7f]/.test(part) ||
          rules.reserved.includes(part.split('.')[0].toUpperCase())) ||
          (!directory && encoder.encode(parts.at(-1)).length > 180)) {
        unsupported.push(displayName(path));
        continue;
      }
      if (directory) continue;
      const name = parts.at(-1);
      const key = name.toLowerCase();
      const ext = key.includes('.') ? key.split('.').pop() : '';
      total += size;
      if (size > rules.maxFile || total > rules.maxTotal) throw new Error('size');
      if (rules.companions.includes(key)) ignored++;
      else if (ext === 'txt') {
        notes += size;
        if (notes > rules.maxText) throw new Error('size');
      } else if (rules.audio.includes(ext)) {
        if (names.has(key)) return {error: form.dataset.duplicate + ' ' + displayName(path)};
        names.add(key);
        if (!size || names.size > rules.maxTracks) throw new Error('size');
      } else unsupported.push(displayName(path));
    }
    if (pos !== view.byteLength) throw new Error('invalidZip');
    if (unsupported.length) {
      const list = unsupported.slice(0, 5).join(', ') + (unsupported.length > 5 ? ' …' : '');
      return {error: form.dataset.removeFiles + ' ' + list};
    }
    if (!names.size) throw new Error('audio');
    return {summary: form.dataset.tracksFound + ' · ' + names.size +
      (ignored ? '\n' + form.dataset.ignored + ' · ' + ignored : '')};
  }

  async function json(url, body, signal) {
    const options = body ? {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
      body: JSON.stringify(body),
    } : {};
    const response = await fetch(url, {...options, signal, cache: 'no-store'});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'failed');
    return data;
  }

  function updateControls() {
    send.disabled = Boolean(!job || controller || checkingStatus || inspecting || canceling ||
      job.error === 'transport' || pending.includes(job.state));
    fileInput.disabled = send.disabled;
    clear.hidden = fileInput.disabled || !fileInput.files.length;
    send.disabled = send.disabled || !fileInput.files.length;
    cancel.disabled = checkingStatus || inspecting || canceling;
    cancel.hidden = job?.state !== 'uploading';
  }

  const tone = form.querySelector('[data-tone]');
  const fileLabel = form.querySelector('[data-file]');
  let keyTimer;
  let generation = 0;
  function displayKey(data, token, attempts = 0) {
    if (token !== generation) return;
    const result = data.tone || {};
    if (result.state === 'estimated') {
      const {key, keyName, keyNote} = window.vsKey(result.key, window.gettext || (s => s));
      tone.textContent = key ? form.dataset.estimate + ': ' + keyName(0) + ' (' + keyNote(0) +
        (key[3] === 'min' ? 'm' : '') + ')' : form.dataset.unknown;
    } else if (result.state === 'pending' && attempts < 60) {
      tone.textContent = form.dataset.pendingKey;
      keyTimer = setTimeout(async () => {
        try {
          displayKey(await json(data.url), token, attempts + 1);
        } catch {
          if (token === generation) tone.textContent = form.dataset.later;
        }
      }, 5000);
    } else {
      tone.textContent = result.state === 'uncertain' ? form.dataset.unknown : form.dataset.later;
    }
  }
  function clearResult() {
    clearTimeout(keyTimer);
    generation++;
    tone.textContent = '';
    inspection.hidden = true;
    inspection.textContent = '';
    describe.hidden = notes.hidden = true;
  }
  clear.onclick = () => {
    fileInput.value = '';
    render(job);
  };
  fileInput.addEventListener('change', async () => {
    clearResult();
    const file = fileInput.files[0];
    fileLabel.textContent = file ? file.name + ' · ' + (file.size / 1e6).toFixed(2) + ' MB' : '';
    status.textContent = '';
    if (file && (!/\.(zip|rar|7z)$/i.test(file.name) || !file.size || file.size > job.max_size)) {
      status.textContent = file.size > job.max_size ? form.dataset.size : form.dataset.archive;
    } else if (file && /\.zip$/i.test(file.name)) {
      inspecting = true;
      updateControls();
      status.textContent = form.dataset.checking;
      try {
        const result = await inspectZip(file);
        status.textContent = result.error || '';
        inspection.textContent = result.summary || '';
        inspection.hidden = !result.summary;
      } catch (error) {
        status.textContent = form.dataset[error.message] || form.dataset.invalidZip;
      } finally {
        inspecting = false;
      }
    }
    if (status.textContent) {
      fileInput.value = '';
      fileLabel.textContent = '';
    }
    updateControls();
  });

  function render(data) {
    if (job?.state === 'uploading' && data.state !== 'uploading') fileInput.value = '';
    clearResult();
    job = data;
    fileLabel.textContent = data.filename ? data.filename + ' · ' + (data.size / 1e6).toFixed(2) + ' MB' : '';
    if (data.state === 'ready') displayKey(data, generation);
    updateControls();
    describe.hidden = data.state !== 'ready';
    notes.hidden = !data.notes;
    notes.querySelector('pre').textContent = data.notes || '';
    if (!controller || data.state !== 'uploading') progress.hidden = true;
    const key = data.error || (data.state === 'uploading' && !controller ? 'reselect' : data.state);
    status.textContent = data.state ? form.dataset[key] || form.dataset.failed : '';
    if (data.state === 'ready') status.textContent += ' · ' + data.tracks;
    if (data.error === 'entry' && data.unsupported_extension) {
      status.textContent = form.dataset.removeFiles + ' *.' + data.unsupported_extension;
    }
    clearTimeout(timer);
    if (pending.includes(data.state)) timer = setTimeout(refresh, 2000);
  }

  async function refresh() {
    checkingStatus = true;
    updateControls();
    try {
      render(await json(form.dataset.start));
    } catch (error) {
      status.textContent = form.dataset[error.message] || form.dataset.failed;
      if (error.message !== 'permission') timer = setTimeout(refresh, 5000);
    } finally {
      checkingStatus = false;
      updateControls();
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (send.disabled || !fileInput.files.length) return;
    clearResult();
    const file = fileInput.files[0];
    controller = new AbortController();
    const signal = controller.signal;
    updateControls();
    let uploadJob;
    try {
      const resuming = job.state === 'uploading';
      if (!file.size || file.size > job.max_size) throw new Error('size');
      if (resuming && (job.size !== file.size || job.filename !== file.name.normalize('NFC'))) {
        throw new Error('changed');
      }
      if (!window.crypto?.subtle) throw new Error('unsupported');
      status.textContent = form.dataset.checking;
      const hashes = [];
      for (let offset = 0; offset < file.size; offset += job.part_bytes) {
        const bytes = await file.slice(offset, offset + job.part_bytes).arrayBuffer();
        const hash = await window.crypto.subtle.digest('SHA-256', bytes);
        if (signal.aborted) return;
        hashes.push(Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join(''));
      }
      const resume = url => json(url, {action: 'resume', part_hashes: hashes}, signal);
      uploadJob = resuming ? await resume(job.url) :
        await json(form.dataset.start, {filename: file.name, size: file.size, part_hashes: hashes}, signal);
      render(uploadJob);
      if (uploadJob.state !== 'uploading') return;
      const received = new Set(uploadJob.received);
      const chunkFor = part => file.slice((part - 1) * uploadJob.part_bytes, part * uploadJob.part_bytes);
      let confirmed = 0;
      for (const part of received) confirmed += chunkFor(part).size;
      progress.hidden = false;
      progress.value = confirmed * 100 / file.size;
      if (received.size) status.textContent = form.dataset.resuming;
      for (let part = 1; part <= hashes.length; part += 1) {
        if (received.has(part)) continue;
        const chunk = chunkFor(part);
        for (let attempt = 0; ; attempt += 1) {
          const put = uploadJob.local ? uploadJob.url + 'part/' + part + '/' :
            (await json(uploadJob.url, {action: 'part', part}, signal)).put;
          if (!put) throw new Error('parts');
          const response = await fetch(put, {
            method: 'PUT', body: chunk, signal,
            ...(uploadJob.local ? {headers: {'X-CSRFToken': csrf}} : {credentials: 'omit'}),
          }).catch(() => null);
          if (signal.aborted) return;
          if (response?.ok) break;
          if (uploadJob.local && response?.status === 400) throw new Error((await response.json()).error);
          const current = await resume(uploadJob.url);
          if (current.state !== 'uploading') return render(current);
          if (current.received.includes(part)) break;
          if (attempt) throw new Error('parts');
        }
        confirmed += chunk.size;
        progress.value = confirmed * 100 / file.size;
        status.textContent = form.dataset.uploading + ' ' + Math.floor(progress.value) + '%';
      }
      render(await json(uploadJob.url, {action: 'complete'}, signal));
    } catch (error) {
      if (signal.aborted) return;
      const current = await json(form.dataset.start, undefined, signal).catch(() => null);
      if (signal.aborted) return;
      if (current && (!fileInput.files.length || current.state !== 'ready' || uploadJob?.id === current.id)) render(current);
      const recovered = uploadJob && current?.id === uploadJob.id && current.state !== 'uploading';
      if (!recovered) status.textContent = form.dataset[error.message] || form.dataset.failed;
    } finally {
      controller = undefined;
      updateControls();
      progress.hidden = true;
    }
  });

  cancel.addEventListener('click', async () => {
    if (job?.state !== 'uploading' || canceling) return;
    canceling = true;
    controller?.abort();
    updateControls();
    try {
      render(await json(job.url, {action: 'cancel'}));
    } catch {
      status.textContent = form.dataset.failed;
    } finally {
      canceling = false;
      updateControls();
    }
  });

  refresh();
})();
