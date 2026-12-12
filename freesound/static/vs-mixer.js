(() => {
  const root = document.getElementById('vs-mixer');
  if (!root) return;
  const manifest = JSON.parse(document.getElementById('vs-manifest').textContent);
  const play = root.querySelector('[data-play]');
  const playLabel = play.querySelector('[data-play-label]');
  const playIcon = play.querySelector('i');
  const setPlaying = (playing) => {
    playLabel.textContent = playing ? 'Pausar' : 'Reproduzir';
    playIcon.className = playing ? 'bw-icon-pause' : 'bw-icon-play';
  };
  const seek = root.querySelector('input[type=range]');
  const time = root.querySelector('[data-time]');
  const status = root.querySelector('[data-status]');
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) {
    status.textContent = 'A prévia multitrack não é compatível com este navegador.';
    return;
  }

  let context;
  let master;
  let generation;
  let active = false;
  let position = 0;
  let offset = 0;
  let anchor = 0;
  let scheduledUntil = 0;
  let next = 0;
  let solo = null;
  let timer;
  const buffers = new Map();
  const playing = new Set();
  const channels = manifest.stems.map((stem) => ({ ...stem, muted: false }));

  const applyMix = () => {
    channels.forEach((channel) => {
      const audible = solo === null ? !channel.muted : solo === channel.id;
      if (context) channel.gain.gain.setTargetAtTime(+audible, context.currentTime, 0.005);
      for (const [control, pressed] of [['mute', channel.muted], ['solo', solo === channel.id]]) {
        const button = root.querySelector('[data-' + control + '="' + channel.id + '"]');
        button.setAttribute('aria-pressed', pressed);
        button.classList.toggle('btn-primary', pressed);
        button.classList.toggle('btn-secondary', !pressed);
      }
    });
  };

  function updateTime(value) {
    position = Math.max(0, Math.min(value, manifest.duration));
    seek.value = position;
    root.style.setProperty("--vs-position", (100 * position / manifest.duration) + "%");
    const whole = Math.floor(position);
    time.textContent = Math.floor(whole / 60) + ':' + String(whole % 60).padStart(2, '0');
  }

  function stop() {
    active = false;
    generation?.abort();
    clearInterval(timer);
    playing.forEach((source) => source.stop());
    playing.clear();
    buffers.clear();
    setPlaying(false);
  }

  function load(index) {
    if (index >= manifest.chunks || buffers.has(index)) return;
    const controller = generation;
    const pending = { audio: null };
    buffers.set(index, pending);
    Promise.all(channels.map(async (channel) => {
      const response = await fetch(manifest.base + channel.id + '/' + index + '/', { signal: controller.signal });
      if (!response.ok) throw new Error('Preview unavailable');
      return context.decodeAudioData(await response.arrayBuffer());
    })).then((audio) => {
      if (!controller.signal.aborted) pending.audio = audio;
    }).catch(() => {
      if (controller.signal.aborted) return;
      stop();
      status.textContent = 'Não foi possível carregar a prévia. Aperte Reproduzir para tentar novamente.';
    });
  }

  function tick() {
    if (!active) return;
    if (anchor) {
      const clock = Math.min(scheduledUntil, offset + Math.max(0, context.currentTime - anchor));
      updateTime(clock);
      if (position >= manifest.duration - 0.0001) {
        stop();
        updateTime(manifest.duration);
        return;
      }
      if (clock >= scheduledUntil && context.currentTime >= anchor) anchor = 0;
    }
    if (playing.size <= channels.length) load(next);
    const ready = buffers.get(next)?.audio;
    if (!ready) {
      if (!anchor) status.textContent = 'Carregando prévia…';
      return;
    }
    if (anchor && scheduledUntil - position > 0.6) return;
    const start = Math.max(position, next * manifest.seconds);
    if (!anchor) {
      offset = start;
      anchor = context.currentTime + 0.06;
    }
    const timeInChunk = start - next * manifest.seconds;
    const end = Math.min((next + 1) * manifest.seconds, manifest.duration);
    ready.forEach((buffer, index) => {
      const source = context.createBufferSource();
      source.buffer = buffer;
      source.connect(channels[index].gain);
      source.onended = () => { playing.delete(source); source.disconnect(); };
      source.start(anchor + start - offset, timeInChunk, end - start);
      playing.add(source);
    });
    status.textContent = '';
    scheduledUntil = end;
    buffers.delete(next);
    next += 1;
  }

  function start() {
    if (position >= manifest.duration) updateTime(0);
    if (!context) {
      context = new Audio();
      master = context.createGain();
      master.gain.value = manifest.gain;
      master.connect(context.destination);
      channels.forEach((channel) => {
        channel.gain = context.createGain();
        channel.gain.gain.value = channel.muted ? 0 : 1;
        channel.gain.connect(master);
      });
      applyMix();
    }
    generation = new AbortController();
    const controller = generation;
    active = true;
    setPlaying(true);
    status.textContent = 'Carregando prévia…';
    context.resume().then(() => {
      if (controller.signal.aborted) return;
      anchor = 0;
      scheduledUntil = position;
      next = Math.floor(position / manifest.seconds);
      load(next);
      timer = setInterval(tick, 60);
    }).catch(() => {
      if (!controller.signal.aborted) {
        stop();
        status.textContent = 'Não foi possível iniciar o áudio.';
      }
    });
  }

  seek.max = manifest.duration;
  seek.disabled = false;
  play.disabled = false;
  play.addEventListener('click', () => {
    if (active) { stop(); status.textContent = ''; } else { start(); }
  });
  function jump(value) {
    const resume = active;
    stop();
    updateTime(value);
    if (resume && position < manifest.duration) start();
  }

  seek.addEventListener('input', () => jump(Number(seek.value)));
  root.querySelectorAll('[data-wave-seek]').forEach((wave) => {
    wave.addEventListener('click', (event) => {
      if (event.detail === 0) {
        seek.focus();
        return;
      }
      const box = wave.getBoundingClientRect();
      jump((event.clientX - box.left) / box.width * manifest.duration);
    });
  });
  root.querySelectorAll('[data-mute],[data-solo]').forEach((button) => {
    button.disabled = false;
    button.addEventListener('click', () => {
      if (button.dataset.mute) {
        const channel = channels.find((item) => item.id === Number(button.dataset.mute));
        channel.muted = !channel.muted;
      } else {
        const id = Number(button.dataset.solo);
        solo = solo === id ? null : id;
      }
      applyMix();
    });
  });
  applyMix();
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && active) { stop(); status.textContent = ''; }
  });
})();
