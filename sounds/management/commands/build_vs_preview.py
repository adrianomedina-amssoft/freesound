import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from sounds import vs_r2
from sounds.models import Pack, Sound
from sounds.multitrack import manifest_for, preview_root
from sounds.vs_original import build_original_archive, prune_original_archives
from sounds.vs_release import activate_release, release_files, store_release, store_track_displays
from utils.audioprocessing.color_schemes import BEASTWHOOSH_COLOR_SCHEME
from utils.audioprocessing.processing import create_wave_images

RATE = 24000
SECONDS = 8
FRAME_BYTES = 4


def encode_stem(sound, output, source_path=None):
    directory = output / str(sound.pk)
    directory.mkdir()
    total = 0
    peak = 0
    command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(source_path or sound.locations("path")),
               "-ar", str(RATE), "-ac", "2", "-f", "s16le", "pipe:1"]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as source:
        index = 0
        while pcm := source.stdout.read(RATE * SECONDS * FRAME_BYTES):
            total += len(pcm) // FRAME_BYTES
            peak = max(peak, max(abs(sample) for sample in memoryview(pcm).cast("h")))
            subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "2",
                 "-i", "pipe:0", "-c:a", "flac", str(directory / f"{index}.flac")],
                input=pcm, check=True,
            )
            index += 1
        if source.wait() or not total:
            raise CommandError(f"Could not decode sound {sound.pk}")
    label = sound.original_filename.rsplit(" \u2014 ", 1)[-1]
    return {
        "id": sound.pk, "label": label,
        "samples": total, "peak": peak / 32768,
    }


def build_mix(sounds, manifest, directory, originals=None):
    if not sounds:
        raise CommandError("Pack has no tracks")
    command = ["ffmpeg", "-nostdin", "-loglevel", "error"]
    for sound in sounds:
        command += ["-i", str(originals[sound.pk] if originals else sound.locations("path"))]
    filters = [
        f"[{i}:a]aformat=sample_fmts=s16:sample_rates={RATE}:channel_layouts=stereo[a{i}]"
        for i in range(len(sounds))
    ]
    sources = "".join(f"[a{i}]" for i in range(len(sounds)))
    filters.append(f"{sources}amix=inputs={len(sounds)}:normalize=0,volume={manifest['gain']}[mix]")
    temporary = directory / f"mix-{uuid4().hex}.mp3"
    try:
        subprocess.run(command + [
            "-filter_complex", ";".join(filters), "-map", "[mix]",
            "-c:a", "libmp3lame", "-b:a", "128k", str(temporary),
        ], check=True)
        temporary.replace(directory / "mix.mp3")
    finally:
        temporary.unlink(missing_ok=True)


def build_displays(directory):
    with TemporaryDirectory(dir=directory) as temporary:
        work = Path(temporary)
        pcm = work / "mix.wav"
        subprocess.run([
            "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(directory / "mix.mp3"),
            "-c:a", "pcm_s16le", str(pcm),
        ], check=True)
        wave, spectrum = work / "wave.png", work / "spectrum.jpg"
        create_wave_images(str(pcm), str(wave), str(spectrum), 780, 301, 2048,
                           color_scheme=BEASTWHOOSH_COLOR_SCHEME)
        wave.replace(directory / wave.name)
        spectrum.replace(directory / spectrum.name)


class Command(BaseCommand):
    help = "Build and activate synchronized previews for a published VS pack."

    def add_arguments(self, parser):
        parser.add_argument("pack_id", type=int)
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--mix-only", action="store_true")
        modes.add_argument("--displays-only", action="store_true")

    @transaction.atomic
    def handle(self, pack_id, **options):
        pack = Pack.objects.select_for_update(no_key=True).filter(pk=pack_id, is_deleted=False).first()
        sounds = list(Sound.public.filter(pack_id=pack_id, pack__is_deleted=False).select_related("user", "license").order_by("id"))
        if not sounds:
            raise CommandError("Pack has no public sounds")
        sounds_by_id = {sound.pk: sound for sound in sounds}
        if vs_r2.enabled() or pack.vs_r2_release:
            with vs_r2.original_paths(pack, sounds_by_id) as originals, TemporaryDirectory() as scratch:
                self.build_remote(pack, sounds, sounds_by_id, originals, Path(scratch), options)
            return
        directory = preview_root() / str(pack_id)
        if options["mix_only"] or options["displays_only"]:
            manifest = manifest_for(Pack.objects.get(pk=pack_id))
            if not manifest:
                raise CommandError("Pack has no current multitrack manifest")
            output = directory / manifest["version"]
            if options["mix_only"]:
                with TemporaryDirectory(dir=output) as staging:
                    work = Path(staging)
                    build_mix(sounds, manifest, work)
                    build_displays(work)
                    for name in ("mix.mp3", "wave.png", "spectrum.jpg"):
                        (work / name).replace(output / name)
            else:
                build_displays(output)
            self.stdout.write(f"Pack {pack_id}: stereo displays ready")
            return
        version = uuid4().hex
        output = directory / version
        output.mkdir(parents=True)
        temporary = directory / f"{version}.json"
        published = False
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                stems = list(pool.map(lambda sound: encode_stem(sound, output), sounds))
            lengths = {stem.pop("samples") for stem in stems}
            if len(lengths) != 1:
                raise CommandError("Stems must have equal decoded durations to share a timeline")
            samples = lengths.pop()
            peak = sum(stem.pop("peak") for stem in stems)
            manifest = {
                "version": version, "duration": samples / RATE, "seconds": SECONDS, "sample_rate": RATE,
                "chunks": (samples + RATE * SECONDS - 1) // (RATE * SECONDS),
                "gain": min(1, 0.95 / peak) if peak else 1, "stems": stems,
            }
            build_mix(sounds, manifest, output)
            build_displays(output)
            archive = build_original_archive(pack, manifest, {sound.pk: sound for sound in sounds})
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
        self.stdout.write(f"Pack {pack_id}: {len(stems)} stems, {manifest['chunks']} segments each")

    def build_remote(self, pack, sounds, sounds_by_id, originals, work, options):
        if options["mix_only"] or options["displays_only"]:
            manifest = manifest_for(pack)
            if not manifest or not pack.vs_r2_release:
                raise CommandError("Activate an R2 release first.")
            assets = dict(pack.vs_r2_release.get("assets", {}))
            mix = work / "mix.mp3"
            if options["mix_only"]:
                build_mix(sounds, manifest, work, originals)
            else:
                key = assets.get(mix.name, f'{pack.vs_r2_release["prefix"]}/preview/mix.mp3')
                vs_r2.client().download_file(vs_r2.bucket(), key, str(mix))
            build_displays(work)
            names = ("mix.mp3", "wave.png", "spectrum.jpg") if options["mix_only"] else ("wave.png", "spectrum.jpg")
            for name in names:
                path = work / name
                digest = vs_r2.checksum(path)
                key = f"vs-assets/{digest}/{name}"
                vs_r2.upload_file(key, path, digest)
                assets[name] = key
            activate_release(pack, {**pack.vs_r2_release, "assets": assets})
            return
        output = work / "preview"
        output.mkdir()
        with ThreadPoolExecutor(max_workers=4) as pool:
            stems = list(pool.map(lambda sound: encode_stem(sound, output, originals[sound.pk]), sounds))
        lengths = {stem.pop("samples") for stem in stems}
        if len(lengths) != 1:
            raise CommandError("Stems must have equal decoded durations to share a timeline.")
        samples = lengths.pop()
        peak = sum(stem.pop("peak") for stem in stems)
        manifest = {
            "version": uuid4().hex, "duration": samples / RATE, "seconds": SECONDS, "sample_rate": RATE,
            "chunks": (samples + RATE * SECONDS - 1) // (RATE * SECONDS),
            "gain": min(1, 0.95 / peak) if peak else 1, "stems": stems,
        }
        build_mix(sounds, manifest, output, originals)
        build_displays(output)
        archive = build_original_archive(pack, manifest, sounds_by_id, originals, work / "original.zip")
        manifest_path = work / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        cover = preview_root() / str(pack.pk) / "cover.jpg"
        files = release_files(manifest, output, manifest_path, originals, archive, cover)
        release, _ = store_release(manifest, files, sounds_by_id, shared_originals=True)
        if pack.vs_r2_release:
            release["cover"] = pack.vs_r2_release["cover"]
        release["track_displays"] = store_track_displays(sounds_by_id)
        activate_release(pack, release)
        self.stdout.write(f'Pack {pack.pk}: active R2 release {release["prefix"]}')
