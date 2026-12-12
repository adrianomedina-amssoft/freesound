(() => {
  const audio = document.getElementById('vs-catalog-audio');
  const status = document.getElementById('vs-catalog-status');
  let current;

  function render(button, playing) {
    const label = playing ? 'Pausar' : 'Reproduzir';
    button.textContent = label;
    button.setAttribute('aria-label', label + ' ' + button.dataset.title);
  }

  function error() {
    status.hidden = false;
    status.textContent = 'Não foi possível tocar a prévia. Tente novamente.';
  }

  audio.addEventListener('play', () => { if (current) render(current, true); });
  for (const event of ['pause', 'ended', 'error']) {
    audio.addEventListener(event, () => { if (current) render(current, false); });
  }

  document.querySelectorAll('[data-vs-mix]').forEach((button) => {
    render(button, false);
    button.disabled = false;
    button.addEventListener('click', () => {
      status.hidden = true;
      if (current === button && !audio.paused) {
        audio.pause();
        return;
      }
      if (current !== button || audio.error) {
        if (current) render(current, false);
        audio.pause();
        current = button;
        audio.src = button.dataset.vsMix;
      }
      audio.play().catch((failure) => {
        if (current === button && failure.name !== 'AbortError') error();
      });
    });
  });
})();
