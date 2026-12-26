import json
import math
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from sounds import vs_r2, vs_waves
from sounds.models import Pack, Sound
from sounds.multitrack import manifest_for, preview_root
from sounds.vs_covers import request_cover_after_commit
from sounds.vs_original import (
    build_original_archive,
    original_archive,
    prune_original_archives,
    reusable_remote_archive,
)
from sounds.vs_release import activate_release, release_files, store_release, store_track_displays
from sounds.vs_tonality import update_pack_key
from utils.audioprocessing import get_sound_type
from utils.audioprocessing.color_schemes import BEASTWHOOSH_COLOR_SCHEME
from utils.audioprocessing.processing import create_wave_images
from utils.vs_audio import aac_timeline_filter, mix_filename

RATE = 24000
SECONDS = 8
FRAME_BYTES = 4
MAX_END_DRIFT_SAMPLES = RATE // 500


def encode_segment(path, pcm):
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(RATE),
            "-ac",
            "2",
            "-i",
            "pipe:0",
            "-c:a",
            "libopus",
            "-b:a",
            "96k",
            "-fflags",
            "+bitexact",
            str(path),
        ],
        input=pcm,
        check=True,
    )


def encode_stem(sound, output, source_path=None, *, segment_samples, pad_tails=False):
    directory = output / str(sound.pk)
    directory.mkdir()
    total = 0
    peak = 0
    source_path = str(source_path or sound.locations("path"))
    command = ["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-i", source_path]
    if sound.type == "m4a":
        command += ["-af", aac_timeline_filter(source_path)]
    command += ["-ar", str(RATE), "-ac", "2", "-f", "s16le", "pipe:1"]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as source:
        index = 0
        while pcm := source.stdout.read(segment_samples * FRAME_BYTES):
            total += len(pcm) // FRAME_BYTES
            peak = max(peak, max(abs(sample) for sample in memoryview(pcm).cast("h")))
            if pad_tails:
                pcm = pcm.ljust(segment_samples * FRAME_BYTES, b"\0")
            encode_segment(directory / f"{index}.ogg", pcm)
            index += 1
        if source.wait() or not total:
            raise CommandError(f"Could not decode sound {sound.pk}")
    label = sound.original_filename.rsplit(" \u2014 ", 1)[-1]
    if get_sound_type(label) == sound.type:
        label = Path(label).stem
    return {
        "id": sound.pk,
        "label": label,
        "samples": total,
        "peak": peak / 32768,
    }


def build_stems(sounds, output, version, originals=None, *, seconds=SECONDS, pad_tails=False):
    segment_samples = RATE * seconds
    with ThreadPoolExecutor(max_workers=4) as pool:
        stems = list(
            pool.map(
                lambda sound: encode_stem(
                    sound,
                    output,
                    originals[sound.pk] if originals else None,
                    segment_samples=segment_samples,
                    pad_tails=pad_tails,
                ),
                sounds,
            )
        )
    shortest = min(stem["samples"] for stem in stems)
    longest = max(stem["samples"] for stem in stems)
    if not pad_tails and longest - shortest > MAX_END_DRIFT_SAMPLES:
        raise CommandError("Stems must have equal decoded durations to share a timeline.")
    samples = longest if pad_tails else shortest
    chunks = (samples + segment_samples - 1) // segment_samples
    if pad_tails and shortest <= (chunks - 1) * segment_samples:
        with TemporaryDirectory(dir=output.parent) as temporary:
            silence = Path(temporary) / "silence.ogg"
            encode_segment(silence, bytes(segment_samples * FRAME_BYTES))
            for stem in stems:
                first_missing = (stem["samples"] + segment_samples - 1) // segment_samples
                for index in range(first_missing, chunks):
                    shutil.copyfile(silence, output / str(stem["id"]) / f"{index}.ogg")
    for stem in stems:
        if stem.pop("samples") > chunks * segment_samples:
            (output / str(stem["id"]) / f"{chunks}.ogg").unlink()
    peak = sum(stem.pop("peak") for stem in stems)
    return {
        "version": version,
        "preview_codec": "opus",
        "duration": samples / RATE,
        "seconds": seconds,
        "sample_rate": RATE,
        "chunks": chunks,
        "gain": min(1, 0.95 / peak) if peak else 1,
        "stems": stems,
        **({"pad_preview_tails": True} if pad_tails else {}),
    }


def measure_mix(command, graph):
    result = subprocess.run(
        [
            *command,
            "-loglevel",
            "info",
            "-filter_complex",
            graph + ",ebur128=peak=true:framelog=verbose[meter]",
            "-map",
            "[meter]",
            "-f",
            "null",
            "-",
        ],
        check=True,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    summary = result.stderr.rsplit("Summary:", 1)[-1]
    try:
        integrated = float(re.search(r"I:\s+(\S+) LUFS", summary)[1])
        peak = float(re.search(r"Peak:\s+(\S+) dBFS", summary)[1])
    except (TypeError, ValueError) as exc:
        raise CommandError("Missing loudness measurement") from exc
    if not math.isfinite(integrated) or not math.isfinite(peak) and peak != -math.inf:
        raise CommandError("Invalid loudness measurement")
    return integrated, peak


def preview_gain_db(integrated, peak):
    # Reserve 2 dB of headroom before encoding and limit at most 3 dB.
    return min(-16 - integrated, 12, 1 - peak)


def build_mix(sounds, manifest, directory, originals=None):
    if not sounds:
        raise CommandError("Pack has no tracks")
    command = ["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error"]
    filters = []
    for i, sound in enumerate(sounds):
        path = originals[sound.pk] if originals else sound.locations("path")
        command += ["-i", str(path)]
        trim = aac_timeline_filter(path) + "," if sound.type == "m4a" else ""
        filters.append(f"[{i}:a]{trim}aformat=sample_fmts=s16:sample_rates={RATE}:channel_layouts=stereo[a{i}]")
    sources = "".join(f"[a{i}]" for i in range(len(sounds)))
    samples = round(manifest["duration"] * RATE)
    padding = "apad," if manifest.get("pad_preview_tails") else ""
    graph = ";".join(filters + [f"{sources}amix=inputs={len(sounds)}:normalize=0,{padding}atrim=end_sample={samples}"])
    target = directory / mix_filename(manifest)
    temporary = directory / f"mix-{uuid4().hex}{target.suffix}"
    codec = "libopus" if manifest.get("preview_codec") == "opus" else "libmp3lame"
    integrated, peak = measure_mix(command, graph)
    safe = manifest.get("loudness", {}).get("safe_gain", manifest["gain"])
    silent = integrated <= -70 or peak == -math.inf
    if silent and (manifest.get("base") or manifest_for(sounds[0].pack)):
        raise CommandError("Cannot normalize silent replacement")
    db = 20 * math.log10(safe) if silent else preview_gain_db(integrated, peak)
    try:
        ceiling = -2.0
        for _ in range(5):
            gain = 10 ** (db / 20)
            limiter = f"alimiter=limit={10 ** (ceiling / 20)}:level=false:latency=true"
            subprocess.run(
                [
                    *command,
                    "-y",
                    "-filter_complex",
                    f"{graph},volume={gain},{limiter}[mix]",
                    "-map",
                    "[mix]",
                    "-c:a",
                    codec,
                    "-b:a",
                    "64k",
                    "-fflags",
                    "+bitexact",
                    str(temporary),
                ],
                check=True,
            )
            after, true_peak = measure_mix(command[:4] + ["-i", str(temporary)], "[0:a]anull")
            if not silent and (after <= -70 or true_peak == -math.inf):
                raise CommandError("Encoded preview is silent")
            if true_peak <= -1.6:
                break
            if ceiling > -4:
                ceiling = max(-4, ceiling - max(0.6, true_peak + 2))
                db = min(db, ceiling + 3 - peak)
            else:
                db -= max(1.0, true_peak + 2.2)
        else:
            raise CommandError("Preview exceeds true peak ceiling")
        if not silent:
            manifest["gain"] = gain
            manifest["loudness"] = dict(
                version=1,
                safe_gain=safe,
                input_lufs=integrated,
                input_dbtp=peak,
                output_lufs=after,
                output_dbtp=true_peak,
            )
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def build_displays(directory, source):
    with TemporaryDirectory(dir=directory) as temporary:
        work = Path(temporary)
        pcm = work / "mix.wav"
        subprocess.run(
            [
                "/usr/bin/ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-i",
                str(source),
                "-c:a",
                "pcm_s16le",
                str(pcm),
            ],
            check=True,
        )
        wave, spectrum = work / "wave.png", work / "spectrum.jpg"
        create_wave_images(str(pcm), str(wave), str(spectrum), 780, 301, 2048, color_scheme=BEASTWHOOSH_COLOR_SCHEME)
        wave.replace(directory / wave.name)
        spectrum.replace(directory / spectrum.name)


class Command(BaseCommand):
    help = "Build and activate synchronized previews for a published VS pack."

    def add_arguments(self, parser):
        parser.add_argument("pack_id", type=int)
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--mix-only", action="store_true")
        modes.add_argument("--displays-only", action="store_true")
        parser.add_argument(
            "--segment-seconds",
            type=int,
            choices=(4, SECONDS),
            help="Set the duration of individual preview segments on a full build.",
        )
        parser.add_argument(
            "--pad-preview-tails",
            action="store_true",
            help="For tracks verified to start together, pad shorter previews with silence without changing originals.",
        )

    @transaction.atomic
    def handle(self, pack_id, **options):
        pack = Pack.objects.select_for_update(no_key=True).filter(pk=pack_id, is_deleted=False).first()
        sounds = list(
            Sound.public.filter(pack_id=pack_id, pack__is_deleted=False)
            .select_related("user", "license")
            .order_by("id")
        )
        if not sounds:
            raise CommandError("Pack has no public sounds")
        sounds_by_id = {sound.pk: sound for sound in sounds}
        active = manifest_for(pack)
        pad_tails = options["pad_preview_tails"] or bool(active and active.get("pad_preview_tails"))
        manifest = None
        if options["mix_only"] or options["displays_only"]:
            if options["pad_preview_tails"]:
                raise CommandError("Padding requires rebuilding the full preview.")
            if options["segment_seconds"]:
                raise CommandError("Changing segment duration requires rebuilding the full preview.")
            manifest = active
            if not manifest:
                raise CommandError("Pack has no current multitrack manifest")
        options["segment_seconds"] = options["segment_seconds"] or (4 if active and active["seconds"] == 4 else SECONDS)
        if vs_r2.enabled() or pack.vs_r2_release:
            if manifest and not pack.vs_r2_release:
                raise CommandError("Activate an R2 release first.")
            if options["mix_only"] and any(
                not vs_r2.matches_source(track, sounds_by_id[track["id"]]) for track in pack.vs_r2_release["tracks"]
            ):
                raise CommandError("Original tracks have changed. Rebuild the full preview.")
            sources = nullcontext() if options["displays_only"] else vs_r2.original_paths(pack, sounds_by_id)
            with sources as originals, TemporaryDirectory() as scratch:
                self.build_remote(pack, sounds, sounds_by_id, originals, Path(scratch), options, manifest, pad_tails)
            if not manifest:
                request_cover_after_commit(pack)
            return
        directory = preview_root() / str(pack_id)
        if manifest:
            output = directory / manifest["version"]
            if options["mix_only"]:
                with TemporaryDirectory(dir=output) as staging:
                    work = Path(staging)
                    build_mix(sounds, manifest, work)
                    build_displays(work, work / mix_filename(manifest))
                    updated = work / "manifest.json"
                    updated.write_text(json.dumps({k: v for k, v in manifest.items() if k != "base"}))
                    marker = vs_waves.wave_directory(pack, manifest) / "waves.json"
                    targets = [output / name for name in (mix_filename(manifest), "wave.png", "spectrum.jpg")]
                    backups = {}
                    for path in [*targets, marker]:
                        backup = work / ("old-" + path.name)
                        if path.exists():
                            os.link(path, backup)
                        backups[path] = backup
                    try:
                        for path in targets:
                            (work / path.name).replace(path)
                        vs_waves.save_local(
                            pack, manifest, targets[0], {s.pk: Path(s.locations("path")) for s in sounds}
                        )
                        updated.replace(directory / "manifest.json")
                    except Exception:
                        for path, backup in backups.items():
                            if backup.exists():
                                backup.replace(path)
                            else:
                                path.unlink(missing_ok=True)
                        raise
            else:
                build_displays(output, output / mix_filename(manifest))
            self.stdout.write(f"Pack {pack_id}: stereo displays ready")
            return
        version = uuid4().hex
        output = directory / version
        output.mkdir(parents=True)
        temporary = directory / f"{version}.json"
        published = False
        try:
            manifest = build_stems(
                sounds,
                output,
                version,
                seconds=options["segment_seconds"],
                pad_tails=pad_tails,
            )
            build_mix(sounds, manifest, output)
            build_displays(output, output / mix_filename(manifest))
            archive = build_original_archive(pack, manifest, {sound.pk: sound for sound in sounds})
            vs_waves.save_local(
                pack, manifest, output / mix_filename(manifest), {s.pk: Path(s.locations("path")) for s in sounds}
            )
            update_pack_key(pack, manifest, {s.pk: Path(s.locations("path")) for s in sounds})
            temporary.write_text(json.dumps(manifest), encoding="utf-8")
            temporary.replace(directory / "manifest.json")
            published = True
            prune_original_archives(archive)
        except subprocess.CalledProcessError as error:
            raise CommandError(f"Could not build preview for pack {pack_id}.") from error
        finally:
            if not published:
                temporary.unlink(missing_ok=True)
                shutil.rmtree(output)
        self.stdout.write(f"Pack {pack_id}: {len(manifest['stems'])} stems, {manifest['chunks']} segments each")

    def build_remote(self, pack, sounds, sounds_by_id, originals, work, options, manifest, pad_tails):
        if manifest:
            assets = dict(pack.vs_r2_release.get("assets", {}))
            mix = work / mix_filename(manifest)
            if options["mix_only"]:
                build_mix(sounds, manifest, work, originals)
                assets.update(vs_waves.upload(manifest, mix, None if "stems.wave" in assets else originals))
            else:
                key = assets.get(mix.name, f"{pack.vs_r2_release['prefix']}/preview/{mix.name}")
                vs_r2.client().download_file(vs_r2.bucket(), key, str(mix))
            build_displays(work, mix)
            names = (mix.name, "wave.png", "spectrum.jpg") if options["mix_only"] else ("wave.png", "spectrum.jpg")
            for name in names:
                path = work / name
                digest = vs_r2.checksum(path)
                key = f"vs-assets/{digest}/{name}"
                vs_r2.upload_file(key, path, digest)
                assets[name] = key
            updated = {k: v for k, v in manifest.items() if k != "base"}
            activate_release(pack, {**pack.vs_r2_release, "assets": assets, "manifest": updated})
            return
        output = work / "preview"
        output.mkdir()
        manifest = build_stems(
            sounds,
            output,
            None,
            originals,
            seconds=options["segment_seconds"],
            pad_tails=pad_tails,
        )
        build_mix(sounds, manifest, output, originals)
        build_displays(output, output / mix_filename(manifest))
        archive_target, _ = original_archive(pack, manifest, sounds_by_id)
        existing_index = pack.vs_r2_release.get("archive_index")
        existing_archive = reusable_remote_archive(pack, archive_target.stem, sounds_by_id) if existing_index else None
        archive = (
            None
            if existing_archive
            else build_original_archive(
                pack,
                manifest,
                sounds_by_id,
                originals,
                work / "original.zip",
            )
        )
        previous = pack.vs_r2_release
        cover_key = previous.get("cover") or ""
        cover = None
        if not previous:
            cover = preview_root() / str(pack.pk) / "cover.jpg"
        elif cover_key.startswith("vs-staging/"):
            cover = work / "cover.jpg"
            vs_r2.client().download_file(vs_r2.bucket(), cover_key, str(cover))
        files = release_files(manifest, output, work / "manifest.json", originals, archive, cover)

        def render_track(sound):
            directory = work / f"display-{sound.pk}"
            directory.mkdir()
            build_displays(directory, originals[sound.pk])
            return directory

        displays = store_track_displays(sounds_by_id, pack.vs_r2_release, render=render_track)
        release, _ = store_release(
            manifest,
            files,
            sounds_by_id,
            shared_originals=True,
            archive_identity=archive_target.stem,
            track_displays=displays,
            existing_archive=existing_archive,
            existing_index=existing_index,
        )
        if previous:
            if cover is None:
                release["cover"] = cover_key
            release["cover_source"] = previous.get("cover_source", "")
            release["cover_disabled"] = previous.get("cover_disabled", False)
        update_pack_key(pack, manifest, originals, release)
        activate_release(pack, release)
        self.stdout.write(f"Pack {pack.pk}: active R2 release {release['prefix']}")
