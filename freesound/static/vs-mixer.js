(() => {
  const tr = window.gettext || ((message) => message);
  const root = document.getElementById('vs-mixer');
  if (!root) return;
  const manifest = JSON.parse(document.getElementById('vs-manifest').textContent);
  const previewRevision = manifest.preview_revision ? '?v=' + manifest.preview_revision : '';
  const play = root.querySelector('[data-play]');
  const playLabel = play.querySelector('[data-play-label]');
  const playIcon = play.querySelector('i');
  const setPlaying = (playing) => {
    playLabel.textContent = playing ? tr("Pause") : tr("Play");
    playIcon.className = playing ? 'bw-icon-pause' : 'bw-icon-play';
  };
  const seek = root.querySelector('input[type=range]');
  const time = root.querySelector('[data-time]');
  const status = root.querySelector('[data-status]');
  const Audio = window.AudioContext || window.webkitAudioContext;
  const previews = () => Array.from(document.querySelectorAll('[data-vs-preview] audio'));
  document.addEventListener('play', (event) => {
    if (!event.target.closest?.('[data-vs-preview]')) return;
    if (active) stop();
  }, true);

  let context;
  let master;
  let pitchNode;
  let pitchDelay = 0;
  let music;
  let guides;
  let playbackGate;
  const pitchControls = root.querySelector('[data-vs-pitch]');
  const pitchStatus = pitchControls?.querySelector('[data-pitch-status]');
  const fallback = root.querySelector('[data-mix-fallback]');
  const selection = pitchControls ? new URLSearchParams(location.search).get('tom') : null;
  let pitch = pitchControls && /^[-+]?[1-6]$/.test(selection ?? '') ? Number(selection) : 0;
  let pitchReady;
  const originalPreviewNotice = () => tr("The preview uses the original key. The selected adjustment applies to the MP3 download.");

  async function configurePitch(controller) {
    if (!pitch) {
      if (pitchNode) await pitchNode.schedule({ semitones: 0 });
      return;
    }
    if (!context.audioWorklet) throw new Error('AudioWorklet unavailable');
    if (!pitchReady) {
      pitchReady = import(pitchControls.dataset.module).then(async ({ default: factory }) => {
        const node = await factory(context);
        await node.start();
        const latency = await node.latency();
        if (!Number.isFinite(latency) || latency < 0) throw new Error('Invalid pitch latency');
        return { node, latency };
      }).catch((error) => {
        pitchReady = undefined;
        throw error;
      });
    }
    const { node, latency } = await pitchReady;
    if (controller.signal.aborted) return;
    await node.schedule({ semitones: pitch });
    if (controller.signal.aborted) return;
    if (!pitchNode) {
      pitchNode = node;
      pitchDelay = latency;
      const delay = context.createDelay(Math.max(1, pitchDelay));
      delay.delayTime.value = pitchDelay;
      music.disconnect();
      guides.disconnect();
      music.connect(node).connect(master);
      guides.connect(delay).connect(master);
    }
  }

  async function applyPitch(controller, duringPlayback = false) {
    const requested = pitch;
    try {
      await configurePitch(controller);
      if (!controller.signal.aborted && pitch === requested) pitchStatus.textContent = '';
    } catch {
      if (controller.signal.aborted || (duringPlayback && pitch !== requested)) return;
      if (pitchNode) {
        if (duringPlayback) stop();
        music.disconnect();
        guides.disconnect();
        music.connect(master);
        guides.connect(master);
        pitchNode = undefined;
        pitchReady = undefined;
        pitchDelay = 0;
        if (duringPlayback) start(true);
      }
      pitchStatus.textContent = pitch ? originalPreviewNotice() : '';
    }
  }
  let generation;
  let active = false;
  let position = 0;
  let offset = 0;
  let anchor = 0;
  let scheduledUntil = 0;
  let next = 0;
  let solo = null;
  let looping = false;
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
    if (active && anchor) updateTime(playbackPosition());
    active = false;
    if (playbackGate) {
      playbackGate.gain.cancelScheduledValues(context.currentTime);
      playbackGate.gain.setValueAtTime(0, context.currentTime);
    }
    anchor = 0;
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
    const pending = { audio: null, failed: false };
    buffers.set(index, pending);
    Promise.all(channels.map(async (channel) => {
      const response = await fetch(manifest.base + channel.id + '/' + index + '/' + previewRevision, { signal: controller.signal });
      if (!response.ok) throw new Error('Preview unavailable');
      return context.decodeAudioData(await response.arrayBuffer());
    })).then((audio) => {
      if (!controller.signal.aborted) pending.audio = audio;
    }).catch(() => {
      if (!controller.signal.aborted) pending.failed = true;
    });
  }

  function playbackPosition() {
    return Math.min(scheduledUntil, offset + Math.max(0, context.currentTime - anchor - pitchDelay));
  }

  function tick() {
    if (!active) return;
    if (anchor) {
      const clock = playbackPosition();
      updateTime(clock);
      if (position >= manifest.duration - 0.0001) {
        stop();
        updateTime(looping ? 0 : manifest.duration);
        if (looping) start();
        return;
      }
      if (clock >= scheduledUntil && context.currentTime >= anchor) anchor = 0;
    }
    if (playing.size <= channels.length) load(next);
    const pending = buffers.get(next);
    if (!anchor && pending?.failed) {
      stop();
      status.textContent = tr("Could not load the preview. Press Play to try again.");
      return;
    }
    const ready = pending?.audio;
    if (!ready) {
      if (!anchor) status.textContent = tr("Loading preview…");
      return;
    }
    if (anchor && scheduledUntil - position > 0.6) return;
    const segmentStart = Math.max(position, next * manifest.seconds);
    if (!anchor) {
      offset = segmentStart;
      anchor = context.currentTime + 0.06;
      playbackGate?.gain.setValueAtTime(1, anchor + pitchDelay);
    }
    const timeInChunk = segmentStart - next * manifest.seconds;
    const end = Math.min((next + 1) * manifest.seconds, manifest.duration);
    ready.forEach((buffer, index) => {
      const source = context.createBufferSource();
      source.buffer = buffer;
      source.connect(channels[index].gain);
      source.onended = () => { playing.delete(source); source.disconnect(); };
      source.start(anchor + segmentStart - offset, timeInChunk, end - segmentStart);
      playing.add(source);
    });
    status.textContent = '';
    scheduledUntil = end;
    buffers.delete(next);
    next += 1;
  }

  function start(skipPitch = false) {
    if (position >= manifest.duration) updateTime(0);
    if (!context) {
      context = new Audio();
      master = context.createGain();
      master.gain.value = manifest.gain;
      if (pitchControls) {
        playbackGate = context.createGain();
        playbackGate.gain.value = 0;
        master.connect(playbackGate).connect(context.destination);
        music = context.createGain();
        music.connect(master);
        guides = context.createGain();
        guides.connect(master);
      } else {
        master.connect(context.destination);
      }
      channels.forEach((channel) => {
        channel.gain = context.createGain();
        channel.gain.gain.value = channel.muted ? 0 : 1;
        channel.gain.connect(pitchControls ? (["click", "guide"].includes(channel.icon) ? guides : music) : master);
      });
      applyMix();
    }
    generation = new AbortController();
    const controller = generation;
    active = true;
    setPlaying(true);
    status.textContent = tr("Loading preview…");
    context.resume().then(async () => {
      if (pitchControls && !skipPitch && !controller.signal.aborted) await applyPitch(controller);
      if (controller.signal.aborted) return;
      anchor = 0;
      scheduledUntil = position;
      next = Math.floor(position / manifest.seconds);
      load(next);
      timer = setInterval(tick, 60);
    }).catch(() => {
      if (!controller.signal.aborted) {
        stop();
        status.textContent = tr("Could not start audio.");
      }
    });
  }

  if (pitchControls) {
    const originalLabel = pitchControls.querySelector('[data-pitch-original]');
    const announcement = pitchControls.querySelector('[data-pitch-announcement]');
    const key = /^([A-G])([#b]?):(maj|min)$/.exec(pitchControls.dataset.originalKey);
    const naturalNotes = { C: 0, D: 2, E: 4, F: 5, G: 7, A: 9, B: 11 };
    const noteLabels = { C: tr("C"), D: tr("D"), E: tr("E"), F: tr("F"), G: tr("G"), A: tr("A"), B: tr("B") };
    const sharps = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
    const flats = ['C', 'Db', 'D', 'Eb', 'E', 'F', 'Gb', 'G', 'Ab', 'A', 'Bb', 'B'];
    const keyName = (shift) => {
      const [, letter, accidental, mode] = key;
      const index = (naturalNotes[letter] + (accidental === '#' ? 1 : accidental === 'b' ? -1 : 0) + shift + 12) % 12;
      const note = shift === 0 ? letter + accidental : (shift < 0 ? flats : sharps)[index];
      const localizedNote = noteLabels[note[0]] + ({ '#': '♯', b: '♭' }[note[1]] || '');
      const pattern = mode === 'maj' ? tr("%(note)s major") : tr("%(note)s minor");
      return pattern.replace('%(note)s', localizedNote);
    };
    const form = document.querySelector('[data-vs-export]');
    const original = document.querySelector('[data-vs-original-download]');
    const requestButton = form?.querySelector('[data-export-request]');
    const exportStatus = form?.querySelector('[data-export-status]');
    const download = form?.querySelector('[data-export-download]');
    const reset = pitchControls.querySelector('[data-pitch-reset]');
    const format = (n) => (n > 0 ? '+' : '') + n;
    const signedShift = (n) => n < 0 ? '−' + Math.abs(n) : format(n);
    const semitones = (n) => (Math.abs(n) === 1 ? tr("%(pitch)s semitone") : tr("%(pitch)s semitones"))
      .replace('%(pitch)s', signedShift(n));
    const name = (n) => tr("Download ZIP (%(adjustment)s)")
      .replace('%(adjustment)s', key ? keyName(n) + ' · ' + semitones(n) : semitones(n));
    const originalHref = original?.getAttribute('href');
    let job;
    const refresh = () => {
      const label = key ? keyName(pitch) : (pitch ? semitones(pitch) : tr("Original pitch"));
      reset.textContent = key && pitch ? label + ' · ' + signedShift(pitch) : label;
      originalLabel.hidden = !key || !pitch;
      if (key) originalLabel.textContent = tr("Original · %(key)s").replace('%(key)s', keyName(0));
      const spoken = key && pitch ? label + ', ' + semitones(pitch) : label;
      if (announcement.textContent !== spoken) announcement.textContent = spoken;
      if (!pitch) pitchStatus.textContent = '';
      else if (!Audio) pitchStatus.textContent = fallback ? originalPreviewNotice() : tr("Pitch preview unavailable in this browser.");
      if (form) {
        form.hidden = !pitch && !job;
        form.elements.semitones.value = String(pitch);
        requestButton.hidden = !pitch;
        requestButton.textContent = name(pitch);
      }
      if (original && !form) {
        const login = new URL(pitchControls.dataset.login, window.location.href);
        login.searchParams.set('next', login.searchParams.get('next').replace('?tom=0', '?tom=' + pitch));
        original.href = pitch ? login.href : originalHref;
      }
      if (original && form) original.textContent = pitch ? tr("Download originals") : tr("Download full VS");
      pitchControls.querySelectorAll('[data-pitch-step]').forEach((b) => {
        b.disabled = Math.abs(pitch + Number(b.dataset.pitchStep)) > 6;
      });
    };
    const change = (value) => {
      if (value === pitch) return;
      pitch = value;
      refresh();
      if (active) {
        if (!pitchNode) {
          stop();
          start();
        } else {
          applyPitch(generation, true);
        }
      }
    };
    reset.addEventListener('click', () => change(0));
    pitchControls.querySelectorAll('[data-pitch-step]').forEach((b) => {
      b.addEventListener('click', () => change(pitch + Number(b.dataset.pitchStep)));
    });
    if (form) {
      const key = 'vs-export:' + form.action;
      const rememberJob = (url) => {
        try {
          if (url) sessionStorage.setItem(key, url);
          else sessionStorage.removeItem(key);
        } catch {
          // The export still works when browser storage is blocked.
        }
      };
      const poll = async (url, prepared) => {
        try {
          if (!prepared) {
            const response = await fetch(url, { cache: 'no-store' });
            if (response.redirected || [401, 403, 404].includes(response.status)) {
              job = undefined;
              download.hidden = true;
              download.removeAttribute('href');
              requestButton.disabled = false;
              exportStatus.textContent = tr("Could not check VS export. Try again.");
              rememberJob(null);
              refresh();
              return;
            }
            if (!response.ok) throw new Error();
            prepared = await response.json();
          }
          job = prepared;
          let label = { queued: tr("Queued"), processing: tr("Preparing tracks"), ready: tr("Ready to download"),
            cache_full: tr("Export storage is temporarily full. Try again later."),
            failed: tr("VS export failed. Try again."), expired: tr("VS export expired. Try again.") }[job.state];
          if (job.state === 'processing' && job.tracks_total) {
            label = job.tracks_done === job.tracks_total ? tr("Validating ZIP")
              : tr("Preparing tracks (%(done)s of %(total)s)").replace('%(done)s', job.tracks_done).replace('%(total)s', job.tracks_total);
          }
          const message = format(job.semitones) + ' · ' + label;
          if (exportStatus.textContent !== message) exportStatus.textContent = message;
          download.hidden = !job.download_url;
          if (job.download_url) {
            download.href = job.download_url;
            download.textContent = name(job.semitones);
          }
          requestButton.disabled = ['queued', 'processing'].includes(job.state);
          if (requestButton.disabled) setTimeout(() => poll(url), 2500);
          refresh();
        } catch {
          download.hidden = true;
          exportStatus.textContent = tr("Connection interrupted. Checking the export again…");
          setTimeout(() => poll(url), 5000);
        }
      };
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        requestButton.disabled = true;
        download.hidden = true;
        exportStatus.textContent = tr("Submitting export request…");
        try {
          const response = await fetch(form.action, { method: 'POST', body: new FormData(form) });
          const data = await response.json();
          if (!response.ok) throw new Error(data.message);
          rememberJob(data.status_url);
          await poll(data.status_url, data);
          if (data.state === 'ready' && data.download_url) download.click();
        } catch (error) {
          exportStatus.textContent = error.message || tr("VS export failed. Try again.");
          requestButton.disabled = false;
        }
      });
      let pending = form.dataset.activeExport;
      if (!pending && !selection) {
        try { pending = sessionStorage.getItem(key); } catch { /* Storage is optional. */ }
      }
      pending ||= form.dataset.readyExport;
      if (pending) {
        rememberJob(pending);
        form.hidden = false;
        job = {};
        requestButton.disabled = true;
        exportStatus.textContent = tr("Checking export status…");
        poll(pending);
      }
    }
    refresh();
  }

  seek.max = manifest.duration;
  if (!Audio) {
    status.textContent = fallback
      ? tr("Stereo preview. Mute and Solo are unavailable in this browser.")
      : tr("This browser does not support multitrack preview.");
    if (!fallback) return;
    fallback.addEventListener('play', () => setPlaying(true));
    fallback.addEventListener('pause', () => setPlaying(false));
    fallback.addEventListener('ended', () => setPlaying(false));
    fallback.addEventListener('timeupdate', () => updateTime(fallback.currentTime));
  }
  seek.disabled = false;
  play.disabled = false;
  const stopButton = root.querySelector('[data-stop]');
  const loopButton = root.querySelector('[data-loop]');
  if (stopButton) {
    stopButton.disabled = false;
    stopButton.addEventListener('click', () => {
      if (!Audio) {
        fallback.pause();
        fallback.currentTime = 0;
      } else {
        stop();
        status.textContent = '';
      }
      updateTime(0);
    });
  }
  if (loopButton) {
    loopButton.disabled = false;
    loopButton.addEventListener('click', () => {
      looping = !looping;
      loopButton.setAttribute('aria-pressed', looping);
      if (!Audio) fallback.loop = looping;
    });
  }
  const graph = root.querySelector('.vs-main-wave');
  const image = graph?.querySelector('img');
  const spectrumButton = root.querySelector('[data-spectrum-toggle]');
  const rulerButton = root.querySelector('[data-ruler]');
  const readout = root.querySelector('[data-ruler-value]');
  let showingSpectrum = false;
  let rulerActive = false;
  let cursorHeight = 0.25;
  function updateReadout() {
    if (showingSpectrum) {
      // The spectrogram image uses the same logarithmic scale as the native player.
      const rate = manifest.sample_rate || 24000;
      const hz = 100 * Math.pow(22050 / 100, 1 - cursorHeight) * rate / 44100;
      readout.value = hz >= 1000 ? (hz / 1000).toFixed(2) + ' kHz' : hz.toFixed(1) + ' Hz';
    } else {
      const amplitude = Math.abs(1 - 2 * cursorHeight);
      readout.value = (amplitude ? (20 * Math.log10(amplitude)).toFixed(1) : '−∞') + ' dB';
    }
  }
  function measure(event) {
    const box = image.getBoundingClientRect();
    if (!box.height) return;
    cursorHeight = Math.max(0, Math.min(1, (event.clientY - box.top) / box.height));
    updateReadout();
  }
  if (image?.dataset?.spectrum && spectrumButton) {
    spectrumButton.disabled = false;
    spectrumButton.addEventListener('click', () => {
      showingSpectrum = !showingSpectrum;
      image.src = showingSpectrum ? image.dataset.spectrum : image.dataset.wave;
      spectrumButton.setAttribute('aria-pressed', showingSpectrum);
      if (rulerActive) updateReadout();
    });
  }
  if (image && rulerButton && readout) {
    rulerButton.disabled = false;
    rulerButton.addEventListener('click', () => {
      rulerActive = !rulerActive;
      rulerButton.setAttribute('aria-pressed', rulerActive);
      readout.hidden = !rulerActive;
      if (rulerActive) updateReadout();
    });
    graph.addEventListener('pointermove', (event) => {
      if (rulerActive) measure(event);
    });
  }
  play.addEventListener('click', () => {
    if (!Audio) {
      if (!fallback.paused) fallback.pause();
      else fallback.play().catch(() => { status.textContent = tr("Could not play the stereo preview."); });
    } else if (active) {
      stop();
      status.textContent = '';
    } else {
      previews().forEach((audio) => audio.pause());
      start();
    }
  });
  function jump(value) {
    if (!Audio) {
      fallback.currentTime = Math.max(0, Math.min(value, manifest.duration));
      updateTime(fallback.currentTime);
      return;
    }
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
      if (wave === graph && rulerActive) {
        measure(event);
        return;
      }
      const box = wave.getBoundingClientRect();
      jump((event.clientX - box.left) / box.width * manifest.duration);
    });
  });
  if (!Audio) return;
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
