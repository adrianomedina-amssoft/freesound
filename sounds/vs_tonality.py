"""Estimate a single concert key from pitched VS stems, independently of playback."""

import hashlib
import logging
import re
import subprocess
import unicodedata
from contextlib import nullcontext

import numpy as np
from scipy.fft import rfft

logger = logging.getLogger(__name__)
VERSION = 2
BASS, HARMONY, OTHER, VOCAL = range(4)
NOTES = "C C# D Eb E F F# G Ab A Bb B".split()
RATE = 8000
FRAME = RATE // 2
# Scale degrees, with extra weight for the tonic triad and the leading tone.
PROFILES = np.array(
    [
        [6, 0, 3, 0, 4, 3, 0, 5, 0, 3, 0, 2],
        [6, 0, 3, 4, 0, 3, 0, 5, 3, 0, 2, 1],
    ]
)
TEMPLATES = np.array([np.roll(row, i) for row in PROFILES for i in range(12)], dtype=float)
TEMPLATES -= TEMPLATES.mean(axis=1, keepdims=True)
TEMPLATES /= np.linalg.norm(TEMPLATES, axis=1, keepdims=True)


def priority(label):
    name = unicodedata.normalize("NFKD", label.casefold()).encode("ascii", "ignore").decode()
    words = set(re.findall("[a-z]+", name))
    if words.intersection(
        {
            "click",
            "clique",
            "metronomo",
            "metronome",
            "guide",
            "guia",
            "bateria",
            "drums",
            "drum",
            "perc",
            "percussao",
            "percussion",
            "loop",
            "kick",
            "snare",
            "fx",
            "efeitos",
        }
    ):
        return None
    if words.intersection({"bass", "baixo"}):
        return BASS
    if words.intersection({"piano", "teclado", "violao", "keys", "organ", "orgao", "guitar", "guitarra", "cordas"}):
        return HARMONY
    if words.intersection({"voz", "vozes", "vocal", "vocals", "voice", "choir", "coral"}):
        return VOCAL
    return OTHER


def chroma(path, bass):
    # Bound decoded input and FFT workspace even for highly compressed uploads.
    pcm = subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(path),
            "-t",
            "900",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-f",
            "s16le",
            "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=35,
        check=True,
    ).stdout
    frames = np.frombuffer(pcm, dtype="<i2")[: len(pcm) // (2 * FRAME) * FRAME].reshape(-1, FRAME)
    window = np.hanning(FRAME).astype(np.float32)
    result = np.zeros((len(frames), 12))
    bins = np.arange(35 if bass else 65, 270 if bass else 1200)
    notes = np.round(69 + 12 * np.log2(bins / 440)).astype(int) % 12
    for start in range(0, len(frames), 64):
        spec = np.abs(rfft(frames[start : start + 64] * window, n=RATE))
        peaks = spec[:, bins]
        mask = (
            (peaks > spec[:, bins - 1])
            & (peaks >= spec[:, bins + 1])
            & (peaks > peaks.max(axis=1, keepdims=True) * 0.18)
        )
        rows, cols = np.nonzero(mask)
        np.add.at(result, (start + rows, notes[cols]), peaks[rows, cols])
    energy = result.sum(axis=1)
    result[energy < max(1000, energy.max(initial=0) * 0.025)] = 0
    return result / np.maximum(energy[:, None], 1)


def estimate(stems, *, instruments=None):
    uncertain = {"key": "", "confidence": "low"}
    if not stems:
        return uncertain
    mix = np.zeros((max(len(data) for data in stems), 12))
    for data in stems:
        mix[: len(data)] += data
    audible = mix[mix.sum(axis=1) > 0]
    if len(audible) < 8:
        return uncertain
    audible /= audible.sum(axis=1, keepdims=True)
    sections = np.array([part.mean(axis=0) for part in np.array_split(audible, 6)])
    profile = sections.mean(axis=0)
    ending = audible[-min(8, len(audible) // 4) :].mean(axis=0)
    scores = TEMPLATES @ (0.85 * profile + 0.15 * ending)
    # A sustained final triad can resolve a relative major/minor ambiguity.
    cadence = None
    runner, best = np.argsort(scores)[-2:]
    relative = 12 + (best - 3) % 12 if best < 12 else (best + 3) % 12
    if runner == relative and scores[best] - scores[runner] < 0.015:
        for i in (best, runner):
            root = i % 12
            third = (root + (4 if i < 12 else 3)) % 12
            if ending[root] > 0.35 and ending[third] > 0.12 and ending[(root + 7) % 12] > 0.12:
                cadence = i
                scores[i] += 0.04
    best, runner = np.argsort(scores)[-2:][::-1]
    margin = float(scores[best] - scores[runner])
    support = int(np.sum(np.argmax(sections @ TEMPLATES.T, axis=1) == best))
    root = best % 12
    third = (root + (4 if best < 12 else 3)) % 12
    result = {**uncertain, "margin": round(margin, 4), "support": support}
    # A relative minor is easily mistaken for the major key of the same scale.
    consistent = support >= (6 if best >= 12 else 4) or (best == cadence and support >= 2)
    candidate = NOTES[root] + (":maj" if best < 12 else ":min")
    if margin >= 0.015 and profile[root] >= 0.09 and profile[third] >= 0.045 and profile[(root + 7) % 12] >= 0.065:
        if consistent:
            result.update(key=candidate, confidence="high")
        elif instruments and support == 5:
            # One section disagreed on a minor key. Require all six instrumental
            # sections to confirm the same key, without decoding the stems again.
            check = estimate(instruments)
            if check["key"] == candidate and check["support"] == 6:
                result.update(key=candidate, confidence="high", instrumental_support=6)
    return result


def analysis_inputs(tracks):
    """Bind the cache to the exact selection, even if local and R2 IDs differ."""
    ranked = []
    hashes = []
    for pk, label, digest in tracks:
        hashes.append(digest)
        rank = priority(label)
        if rank is not None:
            ranked.append((rank, label, digest, pk))
    selected = sorted(ranked)[:8]
    # Preserve existing cache keys when there is no vocal cross-check.
    tags = ("B", "I", "H", "V") if any(row[0] == VOCAL for row in selected) else ("B", "H", "H")
    roles = sorted(tags[rank] + digest for rank, _, digest, _ in selected)
    identity = "|".join(sorted(hashes) + roles)
    return hashlib.sha256(identity.encode()).hexdigest(), [(pk, rank) for rank, _, _, pk in selected]


def reusable(analysis, digest):
    if (
        not isinstance(analysis, dict)
        or analysis.get("version") != VERSION
        or analysis.get("signature") != digest
        or analysis.get("source") != "automatic"
    ):
        return False
    key = analysis.get("key")
    if analysis.get("confidence") == "low":
        return key == ""
    return (
        analysis.get("confidence") == "high"
        and isinstance(key, str)
        and key in (f"{note}:{mode}" for note in NOTES for mode in ("maj", "min"))
    )


def detect(paths, digest, selected):
    try:
        decoded = [(rank, chroma(paths[pk], rank == BASS)) for pk, rank in selected]
        audible = {rank for rank, data in decoded if data.any()}
        instruments = None
        if {BASS, HARMONY, VOCAL} <= audible:
            instruments = [data for rank, data in decoded if rank in (BASS, HARMONY)]
        result = estimate([data for _, data in decoded], instruments=instruments)
        return {**result, "version": VERSION, "signature": digest, "source": "automatic"}
    except (OSError, subprocess.SubprocessError, ValueError, MemoryError, FloatingPointError):
        logger.warning("VS tonal analysis unavailable", exc_info=True)
        return {}


def update_pack_key(pack, manifest, originals, release=None, *, adopting=None):
    """Called under the pack lock when publishing or adopting an entire set of stems."""
    from sounds import vs_r2
    from sounds.models import VSImport

    previous = pack.vs_key_analysis
    if previous.get("source") == "manual" or (not previous and pack.vs_original_key):
        return
    hashes = (
        {track["id"]: track["sha256"] for track in release["tracks"]}
        if release
        else {pk: vs_r2.checksum(path) for pk, path in originals.items()}
    )
    digest, selected = analysis_inputs((stem["id"], stem["label"], hashes[stem["id"]]) for stem in manifest["stems"])
    published = release.get("key_analysis") if release else None
    if reusable(previous, digest):
        analysis = previous
    elif reusable(published, digest):
        analysis = published
    else:
        analysis = (
            VSImport.objects.filter(
                user_id=pack.user_id,
                state="ready",
                key_analysis__signature=digest,
                key_analysis__version=VERSION,
            )
            .order_by("-updated")
            .values_list("key_analysis", flat=True)
            .first()
        )
        if not reusable(analysis, digest):
            sources = (
                vs_r2.original_paths(pack, adopting, release=release)
                if adopting and selected
                else nullcontext(originals)
            )
            try:
                with sources as paths:
                    analysis = detect(paths, digest, selected)
            except (OSError, ValueError, vs_r2.BotoCoreError, vs_r2.ClientError):
                logger.warning("Could not read tonal analysis sources for pack %s", pack.pk, exc_info=True)
                analysis = {}
    if analysis != previous:
        pack.vs_key_analysis = analysis
        pack.vs_original_key = analysis.get("key", "")
        pack.save(update_fields=["vs_key_analysis", "vs_original_key"])
    if release is not None:
        if analysis:
            release["key_analysis"] = analysis
        else:
            release.pop("key_analysis", None)
