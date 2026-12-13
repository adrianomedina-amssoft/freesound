(() => {
  const list = document.querySelector('[data-vs-tabs]');
  const tabs = [...list.querySelectorAll('button')];
  const panels = tabs.map((tab) => document.getElementById(tab.getAttribute('aria-controls')));
  const share = document.getElementById('vs-share-url');
  share.value = new URL(share.value, location.origin).href;

  function activate(index) {
    tabs.forEach((tab, current) => {
      const selected = current === index;
      tab.setAttribute('aria-selected', selected);
      tab.tabIndex = selected ? 0 : -1;
      tab.parentElement.classList.toggle('active', selected);
      panels[current].hidden = !selected;
    });
  }

  function restore() {
    const target = document.getElementById(location.hash.slice(1));
    const index = panels.findIndex((panel) => panel.contains(target));
    activate(Math.max(0, index));
    if (index !== -1) requestAnimationFrame(() => target.scrollIntoView());
  }

  list.setAttribute('role', 'tablist');
  list.querySelector('ul').setAttribute('role', 'presentation');
  tabs.forEach((tab, index) => {
    tab.parentElement.setAttribute('role', 'presentation');
    tab.setAttribute('role', 'tab');
    panels[index].setAttribute('role', 'tabpanel');
    panels[index].setAttribute('aria-labelledby', tab.id);
    panels[index].tabIndex = 0;
    tab.addEventListener('click', () => {
      activate(index);
      const hash = '#' + panels[index].id;
      if (location.hash !== hash) history.pushState(null, '', hash);
    });
    tab.addEventListener('keydown', (event) => {
      const next = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1 }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      const destination = tabs[(next + tabs.length) % tabs.length];
      destination.focus();
      destination.click();
    });
  });
  list.hidden = false;
  window.addEventListener('hashchange', restore);
  restore();
})();
