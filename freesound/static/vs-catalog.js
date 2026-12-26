(() => {
  const labels = document.currentScript.dataset;
  const cache = new Map();
  const fold = text => text.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();

  function highlight(node, text, query) {
    text = text.normalize();
    query = query.normalize();
    const start = fold(text).indexOf(fold(query));
    if (start < 0) return node.append(text);
    const mark = document.createElement('mark');
    mark.textContent = text.slice(start, start + query.length);
    node.append(text.slice(0, start), mark, text.slice(start + query.length));
  }

  function setup(input, index) {
    const list = document.createElement('div');
    list.id = 'vs-results-' + index;
    list.hidden = true;
    list.className = 'vs-suggestions';
    list.setAttribute('role', 'listbox');
    list.setAttribute('aria-label', input.placeholder);
    document.body.append(list);
    input.setAttribute('role', 'combobox');
    input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-controls', list.id);
    input.setAttribute('aria-expanded', 'false');
    const artist = input.form.elements.namedItem('artista');
    const chip = input.form.parentElement.querySelector('.vs-artist-chip');
    let timer, request, active = -1;
    const options = [];

    function close() {
      clearTimeout(timer);
      request?.abort();
      list.hidden = true;
      input.setAttribute('aria-expanded', 'false');
      input.removeAttribute('aria-activedescendant');
      options.length = 0;
      active = -1;
    }

    function position() {
      if (list.hidden) return;
      const rect = (artist || input.form.classList.contains('vs-catalog-search') ? input.form : input).getBoundingClientRect();
      const top = window.visualViewport?.offsetTop || 0;
      const bottom = top + (window.visualViewport?.height || innerHeight);
      const anchorBottom = chip ? chip.getBoundingClientRect().bottom : rect.bottom;
      const below = bottom - anchorBottom - 18;
      const above = rect.top - top - 18;
      if (rect.bottom <= top || rect.top >= bottom || Math.max(above, below) < 96) return close();
      const openAbove = below < 150 && above > below;
      const width = Math.min(Math.max(rect.width, 360), document.documentElement.clientWidth - 24);
      list.style.width = width + 'px';
      list.style.left = Math.max(12, Math.min(rect.left, innerWidth - width - 12)) + 'px';
      list.style.maxHeight = (openAbove ? above : below) + 'px';
      list.style.top = (openAbove ? rect.top - list.offsetHeight - 6 : anchorBottom + 6) + 'px';
    }

    function render(data, query) {
      list.replaceChildren();
      function heading(text) {
        const label = document.createElement('small');
        label.textContent = text;
        list.append(label);
      }
      function option(url, title, detail, cover) {
        const item = document.createElement('div');
        item.id = list.id + '-' + options.length;
        item.setAttribute('role', 'option');
        item.setAttribute('aria-selected', 'false');
        if (cover) {
          const image = new Image(38, 38);
          image.alt = '';
          image.src = cover;
          image.onerror = () => { image.onerror = null; image.src = labels.cover; };
          item.append(image);
        }
        const text = document.createElement('span');
        if (detail) {
          highlight(text, title, query);
          const subtitle = document.createElement('small');
          highlight(subtitle, detail, query);
          text.append(subtitle);
        } else text.textContent = title;
        item.append(text);
        item.onclick = () => location.assign(url);
        options.push(item);
        list.append(item);
      }
      if (data.artists.length) heading(labels.artists);
      for (const a of data.artists) option(a.url, a.name, a.count + ' ' + (a.count === 1 ? labels.song : labels.plural));
      if (data.songs.length) heading(labels.songs);
      for (const s of data.songs) option(s.url, s.title, s.artist, s.cover || labels.cover);
      if (!options.length) heading(labels.empty);
      option(data.url, labels.all);
      list.hidden = false;
      input.setAttribute('aria-expanded', 'true');
      position();
    }

    function search() {
      close();
      const query = input.value.trim();
      if (chip) chip.href = input.form.action + (query ? '?' + new URLSearchParams({q: query}) : '');
      if (query.length < 2) return;
      const params = new URLSearchParams({q: query});
      if (artist) params.set('artista', artist.value);
      const url = labels.endpoint + '?' + params;
      const hit = cache.get(url);
      if (hit && Date.now() - hit.time < 60000) return render(hit.data, query);
      timer = setTimeout(async () => {
        request = new AbortController();
        const {signal} = request;
        try {
          const response = await fetch(url, {signal});
          if (!response.ok) return;
          const data = await response.json();
          if (signal.aborted || document.activeElement !== input) return;
          if (cache.size >= 20) cache.delete(cache.keys().next().value);
          cache.set(url, {data, time: Date.now()});
          render(data, query);
        } catch {
          // The GET form remains usable offline or after cancellation.
        }
      }, 250);
    }

    list.addEventListener('mousedown', event => event.preventDefault());
    input.addEventListener('input', search);
    input.addEventListener('focus', search);
    input.addEventListener('blur', close);
    input.addEventListener('click', () => {
      if (list.hidden) search();
    });
    input.addEventListener('keydown', event => {
      if (event.isComposing) return;
      if (event.key === 'Escape' && !list.hidden) {
        event.preventDefault();
        close();
      }
      if (event.key === 'Enter' && active >= 0) {
        event.preventDefault();
        options[active].click();
      }
      if (!['ArrowUp', 'ArrowDown'].includes(event.key)) return;
      if (list.hidden) search();
      if (!options.length) return;
      event.preventDefault();
      options[active]?.setAttribute('aria-selected', 'false');
      active = (active + (event.key === 'ArrowDown' ? 1 : active < 0 ? 0 : -1) + options.length) % options.length;
      options[active].setAttribute('aria-selected', 'true');
      input.setAttribute('aria-activedescendant', options[active].id);
      options[active].scrollIntoView({block: 'nearest'});
    });
    window.addEventListener('resize', position);
    window.visualViewport?.addEventListener('resize', position);
    window.visualViewport?.addEventListener('scroll', position);
    window.addEventListener('scroll', position, {passive: true});
  }

  document.querySelectorAll('.vs-catalog-search input[name=q], .bw-nav input[name=q]').forEach(setup);
})();
