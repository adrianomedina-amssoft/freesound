(() => {
  const queue = document.querySelector('[data-vs-download-queue]');
  if (queue) {
    const tr = window.gettext || ((message) => message);
    const status = queue.querySelector('[data-queue-status]');
    const list = queue.querySelector('[data-queue-items]');
    const token = queue.querySelector('[name=csrfmiddlewaretoken]').value;
    let timer;
    let sequence = 0;
    let rendered;
    let submissions = Promise.resolve();
    const pending = new Set();
    const visible = () => !document.hidden && !queue.closest('[hidden]');
    async function updateQueue(intent) {
      if (!intent && (pending.size || !visible())) return;
      clearTimeout(timer);
      const current = ++sequence;
      try {
        const response = await fetch(queue.dataset.url, intent ? {
          method: 'POST', headers: { 'X-CSRFToken': token },
          body: new URLSearchParams({ pack: intent.pack, export: intent.exportId }),
        } : { cache: 'no-store' });
        if (intent?.exportId && response.status === 404 && current === sequence) {
          const message = tr("This cached ZIP is no longer available. Prepare the MP3 export again.");
          if (intent.link.href === intent.href) {
            intent.link.hidden = true;
            intent.link.removeAttribute('href');
            const exportStatus = intent.link.closest('form')?.querySelector('[data-export-status]');
            if (exportStatus) exportStatus.textContent = message;
          }
          throw new Error(message);
        }
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.message);
        let ready = false;
        let availableAt = null;
        if (data.items.length) {
          const slot = await fetch(queue.dataset.slot, { cache: 'no-store' });
          ready = slot.ok && !slot.redirected;
          if (!ready && slot.status !== 429) throw new Error();
          if (slot.status === 429) availableAt = (await slot.json().catch(() => ({}))).availableAt;
        }
        if (current !== sequence) return;
        const nextRendered = JSON.stringify([data.items, ready]);
        if (rendered !== nextRendered) list.replaceChildren(...data.items.map((item, index) => {
          const row = document.createElement('li');
          const label = item.title + (item.semitones ? ' · ' + (item.semitones > 0 ? '+' : '') + item.semitones : '');
          row.textContent = label;
          if (!index && ready) {
            const downloadLink = document.createElement('a');
            downloadLink.href = item.url;
            downloadLink.textContent = ' · ' + tr("Download");
            downloadLink.addEventListener('click', () => {
              clearTimeout(timer);
              timer = setTimeout(updateQueue, 1500);
            });
            row.append(downloadLink);
          }
          return row;
        }));
        rendered = nextRendered;
        const message = availableAt ? tr("Next download available at") + " " + new Date(availableAt).toLocaleString(document.documentElement.lang)
          : data.items.length ? ready ? tr("Next ZIP ready to download.") : tr("Waiting for the current download to finish.") : '';
        if (status.textContent !== message) status.textContent = message;
        if (intent && ready && new URL(data.items[0].url, location.href).pathname === intent.path) {
          location.assign(data.items[0].url);
        }
      } catch (error) {
        if (current === sequence) {
          list.replaceChildren();
          rendered = undefined;
          status.textContent = error.message || tr("Could not check the download queue.");
        }
      } finally {
        if (current === sequence && !pending.size && visible()) timer = setTimeout(updateQueue, 5000);
      }
    }
    document.addEventListener('click', (event) => {
      const link = event.target.closest('[data-export-download], [data-vs-original-download]');
      if (!link?.hasAttribute('href')) return;
      event.preventDefault();
      const href = link.href;
      if (pending.has(href)) return;
      const path = new URL(href).pathname;
      const intent = { link, href, path, pack: link.dataset.pack || queue.dataset.pack,
        exportId: link.matches('[data-export-download]') ? path.split('/').at(-3) : '' };
      pending.add(href);
      clearTimeout(timer);
      submissions = submissions.then(() => updateQueue(intent)).finally(() => {
        pending.delete(href);
        if (!pending.size && visible()) timer = setTimeout(updateQueue, 5000);
      });
    });
    document.querySelector('[aria-controls="download"]')?.addEventListener('click', () => requestAnimationFrame(() => updateQueue()));
    window.addEventListener('hashchange', () => requestAnimationFrame(() => updateQueue()));
    document.addEventListener('visibilitychange', () => updateQueue());
    updateQueue();
  }

})();
