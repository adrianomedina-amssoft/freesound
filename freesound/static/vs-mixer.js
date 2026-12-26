(() => {
  // Load this same static asset in the worklet so its URL stays versioned.
  if (typeof AudioWorkletProcessor !== 'undefined') {
    registerProcessor('vs-peak', class extends AudioWorkletProcessor {
      constructor() {
        super();
        this.gain = 1;
        this.release = 1 - Math.exp(-1 / (sampleRate * 0.05));
      }

      process([input], [output]) {
        if (!input.length) return true;
        const left = input[0];
        const right = input[1] || left;
        // Sample-synchronous stereo limiting adds no delay to the pitch clock.
        for (let i = 0; i < left.length; i++) {
          const peak = Math.max(Math.abs(left[i]), Math.abs(right[i]));
          this.gain = Math.min(this.gain + (1 - this.gain) * this.release, 0.84 / peak);
          output[0][i] = left[i] * this.gain;
          output[1][i] = right[i] * this.gain;
        }
        return true;
      }
    });
    return;
  }
  const mixerURL = document.currentScript?.src;
  const tr = window.gettext || ((message) => message);
  const root = document.getElementById('vs-mixer');
  if (!root) return;
  const manifest = JSON.parse(document.getElementById('vs-manifest').textContent);
  const atEnd = value => value >= manifest.duration - 0.0001;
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
  const progress = root.querySelector('[data-preview-progress]');
  const retry = root.querySelector('[data-preview-retry]');
  const Audio = window.AudioContext || window.webkitAudioContext;
  const previews = () => Array.from(document.querySelectorAll('[data-vs-preview] audio'));
  document.addEventListener('play', (event) => {
    if (!event.target.closest?.('[data-vs-preview]')) return;
    if (active) stop();
  }, true);

  let context;
  let master;
  let outputReady;

  async function connectOutput(destination) {
    if (manifest.loudness?.version === 1) {
      try {
        await context.audioWorklet.addModule(mixerURL);
        const limiter = new AudioWorkletNode(context, 'vs-peak', { outputChannelCount: [2] });
        limiter.connect(destination);
        master.connect(limiter);
        return;
      } catch {
        master.gain.value = Math.min(manifest.gain, manifest.loudness.safe_gain);
      }
    }
    master.connect(destination);
  }
  let pitchNode;
  let pitchDelay = 0;
  let music;
  let guides;
  let playbackGate;
  const pitchControls = root.querySelector('[data-vs-pitch]');
  const pitchStatus = pitchControls?.querySelector('[data-pitch-status]');
  const fallback = root.querySelector('[data-mix-fallback]');
  // Match Django's last query value. A literal + in a URL decodes to a space.
  const shifts = pitchControls ? new URLSearchParams(location.search).getAll('tom') : [];
  const selection = shifts[shifts.length - 1];
  let pitch = /^[-+ ]?[1-6]$/.test(selection ?? '') ? Number(selection) : 0;
  let pitchReady;
  const originalPreviewNotice = () => tr("The preview uses the original key. The selected adjustment applies to the transposed ZIP.");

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
  let seekPointer = null;
  let seekDraft = null;
  let seekTimer;
  let decodedBytes = 0;
  let loadingIndex = null;
  let loadingTimer;
  let progressTimer;
  const maxDecodedBytes = 96 * 1024 * 1024;
  const maxDecodedBlocks = 3;
  const buffers = new Map();
  const playing = new Set();
  const channels = manifest.stems.map((stem) => ({
    ...stem,
    muted: false,
    row: document.getElementById('vs-stem-' + stem.id),
  }));

  function updateLoading() {
    if (!root.hasAttribute('data-preview-buffering')) return;
    const message = tr("Loading preview…");
    if (status.textContent !== message) status.textContent = message;
    if (loadingIndex < 0) return;
    const ready = buffers.get(loadingIndex)?.readyStems;
    channels.forEach((channel) => {
      channel.row.toggleAttribute('data-preview-pending', !ready?.has(channel.id));
    });
    if (!progress.hidden) {
      const plural = window.ngettext || ((one, many, count) => count === 1 ? one : many);
      const label = plural("%(ready)s of %(total)s track ready", "%(ready)s of %(total)s tracks ready", channels.length)
        .replace('%(ready)s', ready?.size ?? 0).replace('%(total)s', channels.length);
      if (progress.textContent !== label) progress.textContent = label;
    }
  }

  function clearLoading() {
    clearTimeout(loadingTimer);
    clearTimeout(progressTimer);
    loadingIndex = null;
    root.removeAttribute('data-preview-buffering');
    channels.forEach((channel) => channel.row.removeAttribute('data-preview-pending'));
    progress.hidden = true;
    retry.hidden = true;
    status.textContent = '';
  }

  function beginLoading(index) {
    if (loadingIndex === index) return;
    clearLoading();
    loadingIndex = index;
    loadingTimer = setTimeout(() => {
      root.setAttribute('data-preview-buffering', '');
      updateLoading();
    }, 200);
    if (index >= 0) progressTimer = setTimeout(() => {
      progress.hidden = false;
      updateLoading();
    }, 1000);
  }

  function showPreviewError(message) {
    clearLoading();
    status.textContent = message;
    retry.hidden = false;
  }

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

  function clock(value) {
    const whole = Math.floor(value);
    return Math.floor(whole / 60) + ':' + String(whole % 60).padStart(2, '0');
  }

  function showTime(value) {
    seek.value = value;
    root.style.setProperty("--vs-position", (100 * value / manifest.duration) + "%");
    time.textContent = clock(value);
    seek.setAttribute('aria-valuetext', time.textContent);
  }

  function updateTime(value) {
    position = Math.max(0, Math.min(value, manifest.duration));
    if (seekPointer === null && seekDraft === null) showTime(position);
  }

  function stop(keepBlock = -1) {
    if (active && anchor) updateTime(playbackPosition());
    active = false;
    if (playbackGate) {
      playbackGate.gain.cancelScheduledValues(context.currentTime);
      playbackGate.gain.setValueAtTime(0, context.currentTime);
    }
    anchor = 0;
    generation?.abort();
    clearInterval(timer);
    timer = null;
    playing.forEach((source) => source.stop());
    playing.clear();
    const keepFollowing = buffers.has(keepBlock) ? keepBlock + 1 : -1;
    for (const [index, block] of buffers) {
      if (!block.audio && (block.failed || (index !== keepBlock && index !== keepFollowing))) {
        buffers.delete(index);
        clearTimeout(block.timeout);
        block.controller.abort();
      }
    }
    clearLoading();
    setPlaying(false);
  }

  function useBlock(index, block) {
    buffers.delete(index);
    buffers.set(index, block);
  }

  function download(index, speculative = false) {
    if (buffers.has(index)) return buffers.get(index);
    const controller = new AbortController();
    const pending = { controller, audio: null, failed: false, readyStems: new Set() };
    buffers.set(index, pending);
    pending.timeout = setTimeout(() => controller.abort(), 25000);
    pending.data = channels.map(async (channel) => {
      const url = manifest.base + channel.id + '/' + index + '/' + previewRevision;
      const { signal } = controller;
      const read = async () => {
        const response = await fetch(url, { signal });
        if (!response.ok) throw Object.assign(new Error('Preview unavailable'), { status: response.status });
        return response.arrayBuffer();
      };
      try {
        return await read();
      } catch (error) {
        // Play may have claimed a speculative request before its first response.
        if (!speculative || !pending.decoding || signal.aborted || (error.status && error.status < 500)) throw error;
        return read();
      }
    });
    return pending;
  }

  function load(index, decoder = context) {
    if (index >= manifest.chunks) return;
    const pending = download(index);
    if (pending.decoding || pending.audio || pending.failed) return;
    const { controller } = pending;
    pending.decoding = true;
    clearTimeout(pending.timeout);
    pending.timeout = setTimeout(() => {
      controller.abort();
      if (decoder === context) pending.failed = true;
      else if (buffers.get(index) === pending) buffers.delete(index);
    }, 25000);
    Promise.all(pending.data.map(async (part, i) => {
      const channel = channels[i];
      const audio = await decoder.decodeAudioData(await part);
      if (!controller.signal.aborted) {
        pending.readyStems.add(channel.id);
        if (loadingIndex === index) updateLoading();
      }
      return audio;
    })).then((audio) => {
      if (buffers.get(index) !== pending) return;
      delete pending.data;
      if (controller.signal.aborted) throw new Error('Preview timed out');
      pending.audio = audio;
      pending.bytes = audio.reduce((size, buffer) => size + buffer.length * buffer.numberOfChannels * 4, 0);
      decodedBytes += pending.bytes;
      useBlock(index, pending);
      const decoded = [...buffers].filter(([, block]) => block.audio);
      let remaining = decoded.length;
      for (const [oldIndex, block] of decoded) {
        if (oldIndex === index || (decodedBytes <= maxDecodedBytes && remaining <= maxDecodedBlocks)) break;
        decodedBytes -= block.bytes;
        buffers.delete(oldIndex);
        remaining -= 1;
      }
    }).catch(() => {
      if (buffers.get(index) !== pending) return;
      controller.abort();
      if (decoder !== context) {
        buffers.delete(index);
        if (active && next === index) load(index);
      } else {
        pending.failed = true;
      }
    }).finally(() => {
      clearTimeout(pending.timeout);
      if (document.hidden && timer && next === index && buffers.get(index) === pending) tick();
    });
  }

  async function prefetch(index) {
    const block = download(index, true);
    try {
      await Promise.all(block.data);
    } catch {
      if (!block.decoding && buffers.get(index) === block) {
        buffers.delete(index);
        block.controller.abort();
      }
      return;
    } finally {
      if (!block.decoding) clearTimeout(block.timeout);
    }
    if (buffers.get(index) === block && !block.decoding) return block;
  }

  async function prepareIntro() {
    if (window.navigator?.connection?.saveData) return;
    const blocks = Math.min(manifest.chunks, Math.ceil(10 / manifest.seconds));
    for (let index = 0; index < blocks; index++) {
      if (generation || position || !root.isConnected) return;
      const block = await prefetch(index);
      if (!block || generation) return;
      // Only decode the first block before a gesture. Leave the rest compressed.
      const bytes = channels.length * manifest.seconds * manifest.sample_rate * 2 * 4;
      if (!index && bytes <= maxDecodedBytes && window.OfflineAudioContext) {
        try {
          load(index, new window.OfflineAudioContext(2, 1, manifest.sample_rate));
        } catch {
          // The live context can still decode the downloaded bytes on Play.
        }
      }
    }
  }

  function playbackPosition() {
    return Math.min(scheduledUntil, offset + Math.max(0, context.currentTime - anchor - pitchDelay));
  }

  function trackSource(source) {
    playing.add(source);
    source.onended = () => {
      source.disconnect();
      if (playing.delete(source) && document.hidden && playing.size % channels.length === 0) tick();
    };
  }

  function tick() {
    if (!active) return;
    if (anchor) {
      if (loadingIndex !== null && context.currentTime >= anchor + pitchDelay) clearLoading();
      const clock = playbackPosition();
      updateTime(clock);
      // The final ended event can arrive just before currentTime advances.
      if (atEnd(position) || (!playing.size && scheduledUntil === manifest.duration)) {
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
      showPreviewError(tr("Could not load the preview."));
      return;
    }
    const ready = pending?.audio;
    if (!ready) {
      if (!anchor) beginLoading(next);
      return;
    }
    // Hidden tabs can throttle tick(). Queue one complete block ahead on the audio clock.
    if (anchor && (document.hidden ? playing.size > channels.length : scheduledUntil - position > 0.6)) return;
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
      source.start(anchor + segmentStart - offset, timeInChunk, end - segmentStart);
      trackSource(source);
    });
    if (pitchDelay && end === manifest.duration) {
      // The last source ends before the pitch processor finishes its audible tail.
      const tail = context.createConstantSource();
      tail.offset.value = 0;
      tail.connect(context.destination);
      tail.start();
      tail.stop(anchor + end - offset + pitchDelay);
      trackSource(tail);
    }
    scheduledUntil = end;
    useBlock(next, pending);
    next += 1;
    // One extra pass also schedules an already decoded block after resume.
    if (document.hidden && playing.size === channels.length) tick();
    else if (document.hidden && next < manifest.chunks && !buffers.has(next) && !window.navigator?.connection?.saveData) {
      prefetch(next);
    }
  }

  function createContext() {
    if (manifest.sample_rate) {
      try {
        return new Audio({ sampleRate: manifest.sample_rate });
      } catch (error) {
        if (error.name !== 'NotSupportedError') throw error;
      }
    }
    return new Audio();
  }

  function start(skipPitch = false) {
    if (position >= manifest.duration) updateTime(0);
    if (!context) {
      try {
        context = createContext();
      } catch {
        showPreviewError(tr("Could not start audio."));
        return;
      }
      master = context.createGain();
      master.gain.value = manifest.gain;
      if (pitchControls) {
        playbackGate = context.createGain();
        playbackGate.gain.value = 0;
        playbackGate.connect(context.destination);
        music = context.createGain();
        music.connect(master);
        guides = context.createGain();
        guides.connect(master);
      }
      outputReady = connectOutput(playbackGate || context.destination);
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
    scheduledUntil = position;
    next = Math.floor(position / manifest.seconds);
    beginLoading(next);
    load(next);
    context.resume().then(async () => {
      await outputReady;
      if (pitchControls && !skipPitch && !controller.signal.aborted) await applyPitch(controller);
      if (controller.signal.aborted) return;
      anchor = 0;
      timer = setInterval(tick, 60);
      tick();
    }).catch(() => {
      if (!controller.signal.aborted) {
        stop();
        showPreviewError(tr("Could not start audio."));
      }
    });
  }

  if (pitchControls) {
    const symbol = pitchControls.querySelector('[data-pitch-symbol]');
    const announcement = pitchControls.querySelector('[data-pitch-announcement]');
    const {key, keyName, keyNote} = window.vsKey(pitchControls.dataset.originalKey, tr);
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
      const label = keyName(pitch);
      reset.textContent = pitch ? label + ' · ' + signedShift(pitch) : label;
      symbol.textContent = key ? keyNote(pitch) + (key[3] === 'min' ? 'm' : '') : '—';
      const spoken = pitch ? label + ', ' + semitones(pitch) : label;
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
    const capability = root.querySelector('[data-preview-capability]');
    capability.textContent = fallback
      ? tr("Stereo preview. Mute and Solo are unavailable in this browser.")
      : tr("This browser does not support multitrack preview.");
    capability.hidden = false;
    if (!fallback) return;
    fallback.addEventListener('play', () => {
      if (!fallback.paused) {
        setPlaying(true);
        beginLoading(-1);
      }
    });
    for (const name of ['waiting', 'seeking']) fallback.addEventListener(name, () => {
      if (!fallback.paused) beginLoading(-1);
    });
    fallback.addEventListener('playing', clearLoading);
    fallback.addEventListener('seeked', () => {
      if (!fallback.seeking && fallback.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA) clearLoading();
    });
    for (const name of ['pause', 'ended']) fallback.addEventListener(name, () => {
      if (!fallback.paused && !fallback.ended) return;
      if (retry.hidden) clearLoading();
      setPlaying(false);
    });
    fallback.addEventListener('error', () => {
      setPlaying(false);
      showPreviewError(tr("Could not play the stereo preview."));
    });
    fallback.addEventListener('timeupdate', () => updateTime(fallback.currentTime));
  }
  seek.disabled = false;
  play.disabled = false;
  const stopButton = root.querySelector('[data-stop]');
  const loopButton = root.querySelector('[data-loop]');
  if (stopButton) {
    stopButton.disabled = false;
    stopButton.addEventListener('click', () => {
      clearSeekDraft();
      clearLoading();
      if (!Audio) {
        fallback.pause();
        fallback.currentTime = 0;
      } else {
        stop();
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
  const meter = graph?.querySelector('[data-meter]');
  if (meter) {
    let data, loading, ratio;
    const db = new Intl.NumberFormat(document.documentElement.lang || undefined, {
      minimumFractionDigits: 1, maximumFractionDigits: 1
    });

    function display() {
      if (ratio === undefined || !data) return;
      const offset = 4 + 4 * Math.min(4095, Math.floor(ratio * 4096));
      const peak = data.getInt16(offset, true);
      const hz = data.getUint16(offset + 2, true);
      const level = peak === -32768 ? '−∞' : db.format(peak / 10);
      meter.textContent = clock(ratio * manifest.duration) + ' · ' + level + ' dBFS · ' + (hz || '—') + ' Hz';
      meter.hidden = false;
      const space = graph.clientWidth - meter.offsetWidth;
      meter.style.left = Math.max(0, Math.min(space, ratio * graph.clientWidth - meter.offsetWidth / 2)) + 'px';
    }

    async function inspect(value) {
      ratio = Math.max(0, Math.min(1, value));
      if (data) return display();
      if (loading) return;
      loading = true;
      try {
        const response = await fetch(meter.dataset.meter, {signal: AbortSignal.timeout(10000)});
        if (!response.ok) return;
        const view = new DataView(await response.arrayBuffer());
        if (view.byteLength !== 4 + 4096 * 4 || view.getUint32(0) !== 0x564d3031) return; // VM01
        data = view;
        display();
      } catch {
        // Measurements are optional. Seeking remains available.
      }
    }

    function hide() {
      ratio = undefined;
      meter.hidden = true;
      if (!data) loading = false;
    }
    function point(event) {
      const box = graph.getBoundingClientRect();
      if (event.isPrimary && box.width) inspect((event.clientX - box.left) / box.width);
    }
    graph.addEventListener('pointerdown', point);
    graph.addEventListener('pointermove', point);
    graph.addEventListener('pointerleave', hide);
    graph.addEventListener('pointercancel', hide);
    graph.addEventListener('pointerup', event => { if (event.pointerType === 'touch') hide(); });
    seek.addEventListener('input', () => inspect(Number(seek.value) / manifest.duration));
    seek.addEventListener('blur', hide);
    window.addEventListener('blur', hide);
  }
  play.addEventListener('click', () => {
    const draft = seekDraft;
    clearSeekDraft();
    if (!Audio) {
      if (draft !== null) {
        fallback.currentTime = draft;
        updateTime(fallback.currentTime);
      }
      if (!fallback.paused && !fallback.error) fallback.pause();
      else {
        if (fallback.error) {
          fallback.load();
          fallback.currentTime = position;
        }
        beginLoading(-1);
        fallback.play().catch((error) => {
          if (error.name !== 'AbortError' && loadingIndex === -1) {
            setPlaying(false);
            showPreviewError(tr("Could not play the stereo preview."));
          }
        });
      }
      return;
    }
    const wasPlaying = active;
    if (wasPlaying) stop();
    updateTime(draft ?? position);
    if (!wasPlaying) {
      previews().forEach((audio) => audio.pause());
      start();
    }
  });
  retry.addEventListener('click', () => {
    play.focus({ preventScroll: true });
    play.click();
  });
  function clearSeekDraft() {
    clearTimeout(seekTimer);
    seekPointer = null;
    seekDraft = null;
  }

  function jump(value) {
    clearSeekDraft();
    if (!Audio) {
      fallback.currentTime = Math.max(0, Math.min(value, manifest.duration));
      updateTime(fallback.currentTime);
      return;
    }
    const resume = active;
    stop(value < manifest.duration ? Math.floor(value / manifest.seconds) : -1);
    updateTime(value);
    if (resume && position < manifest.duration) start();
  }

  function commitSeek() {
    if (seekDraft !== null) jump(seekDraft);
    else {
      clearSeekDraft();
      showTime(position);
    }
  }

  seek.addEventListener('pointerdown', (event) => {
    if (!event.isPrimary || event.button !== 0) return;
    clearTimeout(seekTimer);
    seekPointer = event.pointerId;
  });
  function previewSeek() {
    const value = Number(seek.value);
    seekDraft = atEnd(value) ? manifest.duration : value;
    showTime(seekDraft);
    if (seekPointer !== null) return;
    clearTimeout(seekTimer);
    seekTimer = setTimeout(commitSeek, 140);
  }
  seek.addEventListener('input', previewSeek);
  // A continuous range reaches the exact end. Keep fine adjustments on the keyboard.
  seek.addEventListener('keydown', (event) => {
    if (seek.step !== 'any' || event.altKey || event.ctrlKey || event.metaKey) return;
    const delta = { ArrowLeft: -0.1, ArrowDown: -0.1, ArrowRight: 0.1, ArrowUp: 0.1 }[event.key];
    if (!delta) return;
    event.preventDefault();
    seek.value = Number(seek.value) + delta;
    previewSeek();
  });
  window.addEventListener('pointerup', (event) => {
    if (event.pointerId === seekPointer) seekTimer = setTimeout(commitSeek, 0);
  }, true);
  window.addEventListener('pointercancel', (event) => {
    if (event.pointerId !== seekPointer) return;
    clearSeekDraft();
    showTime(position);
  }, true);
  window.addEventListener('blur', () => {
    clearSeekDraft();
    showTime(position);
  });
  root.querySelectorAll('[data-wave-seek]').forEach((wave) => {
    wave.addEventListener('click', (event) => {
      if (event.target === seek) return;
      if (event.detail === 0) {
        seek.focus();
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
  window.addEventListener('pagehide', () => stop());
  prepareIntro();
  document.addEventListener('visibilitychange', () => {
    if (active && timer) tick();
  });
})();
