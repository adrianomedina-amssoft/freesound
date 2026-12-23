import gzip
import json
import struct
import subprocess
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from django.core.management.base import CommandError

from sounds import vs_r2
from sounds.multitrack import wave_directory, wave_sources
from utils.vs_audio import aac_timeline_filter


def encode(path, count, *, instrument=True):
    trim = ["-af", aac_timeline_filter(path)] if Path(path).suffix.lower() == ".m4a" else []
    with TemporaryDirectory() as tmp:
        pcm = Path(tmp) / "wave.wav"
        subprocess.run(
            [
                "/usr/bin/ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(path),
                "-map",
                "0:a:0",
                *trim,
                "-ar",
                "24000",
                "-c:a",
                "pcm_s16le",
                str(pcm),
            ],
            check=True,
        )
        with wave.open(str(pcm), "rb") as source:
            return encode_blocks(source, count, instrument)


def encode_blocks(source, count, instrument):
    frames = source.getnframes()
    if not frames:
        raise CommandError("Invalid waveform input")
    bins = min(frames, count)
    edges = np.arange(bins + 1) * frames // bins
    window = np.hanning(1024)
    freqs = np.fft.rfftfreq(1024, 1 / 24000)
    peaks = np.empty(bins)
    colors = np.zeros(bins, dtype=np.uint8)
    for i, length in enumerate(np.diff(edges)):
        samples = np.frombuffer(source.readframes(int(length)), dtype="<i2").astype(np.float32)
        samples = samples.reshape(-1, source.getnchannels())
        # Find the loudest channel before computing colour. A mono sum can cancel a stereo hit.
        peak, channel = divmod(np.abs(samples).argmax(), source.getnchannels())
        peaks[i] = abs(samples[peak, channel]) / 32768
        if not peaks[i]:
            continue
        start = max(0, min(peak - 512, len(samples) - 1024))
        section = samples[start : start + 1024, channel]
        offset = (1024 - len(section)) // 2
        spectrum = np.abs(np.fft.rfft(section * window[offset : offset + len(section)], n=1024))
        centroid = spectrum @ freqs / (spectrum.sum() + 1e-12)
        colors[i] = round(7 * min(1, max(0, np.log10(max(1, centroid) / 100) / 2)))
    # Lift quiet instruments to at most 25% height (32x ceiling). Keep the mix ruler absolute.
    maximum = peaks.max()
    if instrument and 0 < maximum < 0.25:
        peaks *= min(32, 0.25 / maximum)
    levels = np.rint(31 * peaks).astype(np.uint8)
    # Below the first quantization step, mark only the strongest activity at level one.
    if maximum and not levels.any():
        levels[peaks >= peaks.max() / 2] = 1
    values = (levels << 3) | np.where(levels, colors, np.uint8(0))
    return struct.pack("<H", count) + values[np.arange(count) * bins // count].tobytes()


def render(manifest, mix, originals=None):
    """Encode in manifest order. The mixer may display a different order."""
    yield "main", gzip.compress(b"VS01" + encode(mix, 4096, instrument=False), mtime=0)
    if originals is not None:
        tracks = bytearray(b"VS01")
        for stem in manifest["stems"]:
            count = 4096 if stem["label"].strip().casefold() == "clique" else 2048
            tracks.extend(encode(originals[stem["id"]], count))
        yield "stems", gzip.compress(tracks, mtime=0)


def save_local(pack, manifest, mix, originals):
    base = wave_directory(pack, manifest)
    index = {"sources": wave_sources(pack, manifest)}
    base.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=base) as tmp:
        work = Path(tmp)
        for role, data in render(manifest, mix, originals):
            path = work / role
            path.write_bytes(data)
            filename = vs_r2.checksum(path) + ".wave"
            path.replace(base / filename)
            index[role] = filename
        if index["sources"] != wave_sources(pack, manifest):
            raise CommandError("Preview changed while generating waves")
        marker = work / "waves.json"
        marker.write_text(json.dumps(index))
        marker.replace(base / marker.name)


def upload_asset(path, role):
    digest = vs_r2.checksum(path)
    if path.suffix == ".wave" and path.stem != digest:
        raise CommandError("Canvas file changed. Run build_vs_waves again.")
    key = f"vs-assets/{digest}/{role}.wave"
    vs_r2.upload_file(key, path, digest)
    return key


def upload(manifest, mix, originals=None):
    with TemporaryDirectory() as tmp:
        assets = {}
        for role, data in render(manifest, mix, originals):
            path = Path(tmp) / role
            path.write_bytes(data)
            assets[role + ".wave"] = upload_asset(path, role)
        return assets
