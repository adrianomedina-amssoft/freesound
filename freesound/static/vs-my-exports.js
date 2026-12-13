(() => {
  const panel = document.querySelector('[data-my-vs-exports]');
  if (!panel) return;
  const tr = window.gettext || ((text) => text);
  const list = panel.querySelector('[data-vs-exports-items]');
  const message = panel.querySelector('[data-vs-exports-status]');
  let timer;
  let loading = false;
  let rendered;

  async function refresh() {
    clearTimeout(timer);
    if (document.hidden || loading) return;
    loading = true;
    try {
      const response = await fetch(panel.dataset.myVsExports, { cache: 'no-store' });
      if (!response.ok || response.redirected) throw new Error();
      const { items } = await response.json();
      message.textContent = items.length ? '' : tr("You have no VS export requests yet.");
      const priority = { processing: 0, queued: 0, ready: 1 };
      const byTone = new Map();
      for (const item of items) {
        const key = item.pack + ':' + item.semitones;
        const previous = byTone.get(key);
        if (!previous || (priority[item.state] ?? 2) < (priority[previous.state] ?? 2)) byTone.set(key, item);
      }
      const visibleItems = [...byTone.values()].sort((a, b) => (priority[a.state] ?? 2) - (priority[b.state] ?? 2));
      const data = JSON.stringify(visibleItems);
      if (data !== rendered) {
        list.replaceChildren(...visibleItems.map((job) => {
          const row = document.createElement('li');
          row.className = 'vs-export-row';
          const pitch = job.semitones > 0 ? '+' + job.semitones : String(job.semitones).replace('-', '−');
          let label = {
            queued: tr("Queued"), processing: tr("Preparing tracks"), ready: tr("Ready to download"),
            expired: tr("Expired"), failed: tr("Failed"),
            cache_full: tr("Export storage is temporarily full. Try again later."),
          }[job.state];
          if (job.state === 'processing' && job.tracks_total) {
            label = job.tracks_done === job.tracks_total ? tr("Validating ZIP")
              : tr("Preparing tracks (%(done)s of %(total)s)").replace('%(done)s', job.tracks_done).replace('%(total)s', job.tracks_total);
          }
          const identity = document.createElement('div');
          const title = document.createElement('a');
          title.className = 'vs-export-title';
          title.href = job.vs_url;
          title.textContent = job.title;
          const tone = document.createElement('span');
          tone.className = 'vs-export-tone text-grey';
          tone.textContent = (Math.abs(job.semitones) === 1 ? tr("%(pitch)s semitone") : tr("%(pitch)s semitones")).replace('%(pitch)s', pitch);
          identity.append(title, tone);
          const state = document.createElement('div');
          state.className = 'vs-export-state';
          state.textContent = label;
          if (job.state === 'processing' && job.tracks_total) {
            const progress = document.createElement('progress');
            progress.max = job.tracks_total;
            progress.value = job.tracks_done;
            progress.setAttribute('aria-label', label);
            state.append(progress);
          }
          row.append(identity, state);
          if (job.download_url) {
            const link = document.createElement('a');
            link.className = 'btn-secondary vs-export-action';
            link.href = job.download_url;
            link.dataset.exportDownload = '';
            link.dataset.pack = job.pack;
            link.textContent = tr("Download MP3");
            row.append(link);
          } else if ((priority[job.state] ?? 2) === 2) {
            const retry = document.createElement('a');
            retry.className = 'vs-export-action';
            retry.href = job.vs_url;
            retry.textContent = tr("Open VS");
            row.append(retry);
          }
          return row;
        }));
        rendered = data;
      }
      if (!document.hidden) {
        const active = items.some((job) => job.state === 'queued' || job.state === 'processing');
        timer = setTimeout(refresh, active ? 4000 : 30000);
      }
    } catch {
      message.textContent = tr("Could not check MP3 export. Try again.");
      timer = setTimeout(refresh, 10000);
    } finally {
      loading = false;
    }
  }
  document.addEventListener('visibilitychange', refresh);
  refresh();
})();
