import gzip
import json
import re
import struct
import subprocess
import unicodedata
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from django.core.management.base import CommandError
from PIL import Image, ImageDraw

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


def visual_instrument(label):
    name = unicodedata.normalize("NFKD", label.casefold()).encode("ascii", "ignore").decode()
    return {"click", "clique", "metronomo", "metronome", "guide", "guia"}.isdisjoint(re.findall("[a-z]+", name))


def instrumental(manifest, originals, path):
    samples = round(manifest["duration"] * 24000)
    command = ["/usr/bin/ffmpeg", "-nostdin", "-v", "error"]
    filters = []
    for stem in manifest["stems"]:
        if not visual_instrument(stem["label"]):
            continue
        source = Path(originals[stem["id"]])
        command.extend(["-i", str(source)])
        trim = aac_timeline_filter(source) + "," if source.suffix.lower() == ".m4a" else ""
        i = len(filters)
        filters.append(f"[{i}:a]{trim}aformat=sample_fmts=flt:sample_rates=24000:channel_layouts=stereo[a{i}]")
    if not filters:
        return np.zeros(4096, dtype=np.uint8), np.tile(np.array([-32768, 0], dtype="<i2"), (4096, 1))
    inputs = "".join(f"[a{i}]" for i in range(len(filters)))
    filters.append(f"{inputs}amix=inputs={len(filters)}:normalize=0,apad,atrim=end_sample={samples}[out]")
    subprocess.run(
        command + ["-filter_complex", ";".join(filters), "-map", "[out]", "-f", "f32le", str(path)], check=True
    )
    pcm = np.memmap(path, dtype="<f4", mode="r", shape=(samples, 2))
    bins = min(samples, 4096)
    edges = np.arange(bins + 1) * samples // bins
    peaks = np.zeros(bins)
    colors = np.zeros(bins, dtype=np.uint8)
    meter = np.zeros((bins, 2), dtype="<i2")
    meter[:, 0] = -32768
    freqs = np.fft.rfftfreq(4096, 1 / 24000)
    for i in range(bins):
        block = pcm[edges[i] : edges[i + 1]]
        pos, ch = divmod(np.abs(block).argmax(), 2)
        peak = peaks[i] = abs(block[pos, ch])
        if not peak:
            continue
        meter[i, 0] = round(200 * np.log10(peak))
        if len(block) < 1024:
            start = max(0, min(samples - 1024, edges[i] + pos - 512))
            block = pcm[start : start + 1024]
        window = np.hanning(len(block) + 2)[1:-1]
        spectrum = abs(np.fft.rfft(block[:, ch] * window, n=max(4096, len(block))))
        hz = freqs if len(block) <= 4096 else np.fft.rfftfreq(len(block), 1 / 24000)
        meter[i, 1] = round(hz[spectrum.argmax()])
        centroid = (spectrum * hz).sum() / (spectrum.sum() + 1e-12)
        colors[i] = round(7 * min(1, max(0, np.log10(max(1, centroid) / 100) / 2)))
    levels = np.rint(peaks * (21.7 / peaks.max())).astype(np.uint8) if peaks.any() else colors
    indexes = np.arange(4096) * bins // 4096
    return ((levels << 3) | np.where(levels, colors, np.uint8(0)))[indexes], meter[indexes]


def png(row):
    from io import BytesIO

    image = Image.new("RGBA", (len(row), 101))
    draw = ImageDraw.Draw(image)
    palette = ["#1d9fb5", "#10b69b", "#00c67a", "#00dc50", "#75d643", "#daca3c", "#ffc83a", "#ff0046"]
    for x, v in enumerate(row):
        h = round(int(v >> 3) * 50 / 31)
        if h:
            draw.line((x, 50 - h, x, 50 + h), fill=palette[v & 7])
    data = BytesIO()
    image.save(data, format="PNG")
    return data.getvalue()


def render(manifest, originals, *, stems=True):
    with TemporaryDirectory() as tmp:
        row, meter = instrumental(manifest, originals, Path(tmp) / "mix.raw")
    yield "main", gzip.compress(b"VS01" + struct.pack("<H", 4096) + row.tobytes(), mtime=0)
    yield "meter", gzip.compress(b"VM01" + meter.tobytes(), mtime=0)
    yield "png", png(row)
    if stems:
        tracks = bytearray(b"VS01")
        for stem in manifest["stems"]:
            count = 4096 if stem["label"].strip().casefold() == "clique" else 2048
            tracks.extend(encode(originals[stem["id"]], count))
        yield "stems", gzip.compress(tracks, mtime=0)


def save_local(pack, manifest, originals):
    base = wave_directory(pack, manifest)
    index = {"sources": wave_sources(pack, manifest)}
    base.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=base) as tmp:
        work = Path(tmp)
        for role, data in render(manifest, originals):
            path = work / role
            path.write_bytes(data)
            filename = vs_r2.checksum(path) + (".png" if role == "png" else ".wave")
            path.replace(base / filename)
            index[role] = filename
        if index["sources"] != wave_sources(pack, manifest):
            raise CommandError("Preview changed while generating waves")
        marker = work / "waves.json"
        marker.write_text(json.dumps(index))
        marker.replace(base / marker.name)


def upload_asset(path, role):
    digest = vs_r2.checksum(path)
    if path.suffix in {".wave", ".png"} and path.stem != digest:
        raise CommandError("Canvas file changed. Run build_vs_waves again.")
    key = f"vs-assets/{digest}/" + ("wave.png" if role == "png" else role + ".wave")
    vs_r2.upload_file(key, path, digest)
    return key


def upload(manifest, originals, *, stems=True):
    with TemporaryDirectory() as tmp:
        assets = {}
        for role, data in render(manifest, originals, stems=stems):
            path = Path(tmp) / role
            path.write_bytes(data)
            assets["wave.png" if role == "png" else role + ".wave"] = upload_asset(path, role)
        return assets
