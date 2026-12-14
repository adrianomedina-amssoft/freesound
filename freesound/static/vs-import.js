(() => {
  const form = document.querySelector('[data-vs-import]');
  if (!form) return;

  const fileInput = form.querySelector('input[type=file]');
  const send = form.querySelector('[type=submit]');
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
    send.disabled = Boolean(!job || controller || checkingStatus || canceling ||
      job.error === 'transport' || pending.includes(job.state));
    fileInput.disabled = send.disabled;
    cancel.disabled = checkingStatus || canceling;
    cancel.hidden = job?.state !== 'uploading';
  }

  function render(data) {
    if (job?.state === 'uploading' && data.state !== 'uploading') fileInput.value = '';
    job = data;
    updateControls();
    describe.hidden = data.state !== 'ready';
    notes.hidden = !data.notes;
    notes.querySelector('pre').textContent = data.notes || '';
    if (!controller || data.state !== 'uploading') progress.hidden = true;
    const key = data.error || (data.state === 'uploading' && !controller ? 'reselect' : data.state);
    status.textContent = data.state ? form.dataset[key] || form.dataset.failed : '';
    clearTimeout(timer);
    if (pending.includes(data.state)) timer = setTimeout(refresh, 2000);
  }

  async function refresh() {
    checkingStatus = true;
    updateControls();
    try {
      render(await json(form.dataset.start));
    } catch (error) {
      status.textContent = form.dataset.failed;
      if (error.message !== 'permission') timer = setTimeout(refresh, 5000);
    } finally {
      checkingStatus = false;
      updateControls();
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (send.disabled || !fileInput.files.length) return;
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
      }
      render(await json(uploadJob.url, {action: 'complete'}, signal));
    } catch (error) {
      if (signal.aborted) return;
      const current = await json(form.dataset.start, undefined, signal).catch(() => null);
      if (signal.aborted) return;
      if (current) render(current);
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
