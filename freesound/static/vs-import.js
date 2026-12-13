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
    send.disabled = Boolean(controller || checkingStatus || canceling || pending.includes(job?.state));
    fileInput.disabled = send.disabled;
    cancel.disabled = checkingStatus || canceling;
    cancel.hidden = job?.state !== 'uploading';
  }

  function render(data) {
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
      if (job?.state === 'uploading') {
        if (job.size !== file.size || job.filename !== file.name.normalize('NFC')) throw new Error('reselect');
        uploadJob = job;
        // Completion may already have reached R2 before the browser lost its response.
        try {
          render(await json(uploadJob.url, {action: 'complete'}, signal));
          return;
        } catch (error) {
          if (error.message !== 'parts') throw error;
        }
      } else {
        uploadJob = await json(form.dataset.start, {filename: file.name, size: file.size}, signal);
      }
      render(uploadJob);
      progress.hidden = false;
      progress.value = 0;
      for (let offset = 0, part = 1; offset < file.size; offset += uploadJob.part_bytes, part += 1) {
        const chunk = file.slice(offset, offset + uploadJob.part_bytes);
        const put = uploadJob.local ? uploadJob.url + 'part/' + part + '/' :
          (await json(uploadJob.url, {action: 'part', part}, signal)).put;
        if (!put) throw new Error('parts');
        const response = await fetch(put, {
          method: 'PUT', body: chunk, signal,
          ...(uploadJob.local ? {headers: {'X-CSRFToken': csrf}} : {credentials: 'omit'}),
        });
        if (!response.ok) throw new Error('parts');
        progress.value = (offset + chunk.size) * 100 / file.size;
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
