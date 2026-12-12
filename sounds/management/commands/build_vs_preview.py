import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.core.management.base import BaseCommand, CommandError

from sounds.models import Pack, Sound
from sounds.multitrack import manifest_for, preview_root
from utils.audioprocessing.color_schemes import BEASTWHOOSH_COLOR_SCHEME
from utils.audioprocessing.processing import create_wave_images

RATE = 24000
SECONDS = 8
FRAME_BYTES = 4


def encode_stem(sound, output):
    directory = output / str(sound.pk)
    directory.mkdir()
    total = 0
    peak = 0
    command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", sound.locations("path"),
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
        "id": sound.pk, "label": label, "muted": label.casefold() in {"clique", "guia"},
        "samples": total, "peak": peak / 32768,
    }


def build_mix(sounds, manifest, directory):
    audible = {stem["id"] for stem in manifest["stems"] if not stem["muted"]}
    inputs = [sound for sound in sounds if sound.pk in audible]
    if not inputs:
        raise CommandError("Pack has no audible tracks")
    command = ["ffmpeg", "-nostdin", "-loglevel", "error"]
    for sound in inputs:
        command += ["-i", sound.locations("path")]
    filters = [
        f"[{i}:a]aformat=sample_fmts=s16:sample_rates={RATE}:channel_layouts=stereo[a{i}]"
        for i in range(len(inputs))
    ]
    sources = "".join(f"[a{i}]" for i in range(len(inputs)))
    filters.append(f"{sources}amix=inputs={len(inputs)}:normalize=0,volume={manifest['gain']}[mix]")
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

    def handle(self, pack_id, **options):
        sounds = list(Sound.public.filter(pack_id=pack_id, pack__is_deleted=False).order_by("id"))
        if not sounds:
            raise CommandError("Pack has no public sounds")
        directory = preview_root() / str(pack_id)
        if options["mix_only"] or options["displays_only"]:
            manifest = manifest_for(Pack.objects.get(pk=pack_id))
            if not manifest:
                raise CommandError("Pack has no current multitrack manifest")
            output = directory / manifest["version"]
            if options["mix_only"]:
                build_mix(sounds, manifest, output)
            build_displays(output)
            self.stdout.write(f"Pack {pack_id}: stereo displays ready")
            return
        version = uuid4().hex
        output = directory / version
        output.mkdir(parents=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            stems = list(pool.map(lambda sound: encode_stem(sound, output), sounds))
        lengths = {stem.pop("samples") for stem in stems}
        if len(lengths) != 1:
            raise CommandError("Stems must have equal decoded durations to share a timeline")
        samples = lengths.pop()
        peak = sum(stem.pop("peak") for stem in stems)
        manifest = {
            "version": version, "duration": samples / RATE, "seconds": SECONDS,
            "chunks": (samples + RATE * SECONDS - 1) // (RATE * SECONDS),
            "gain": min(1, 0.95 / peak) if peak else 1, "stems": stems,
        }
        build_mix(sounds, manifest, output)
        build_displays(output)
        temporary = directory / f"{version}.json"
        temporary.write_text(json.dumps(manifest), encoding="utf-8")
        temporary.replace(directory / "manifest.json")
        self.stdout.write(f"Pack {pack_id}: {len(stems)} stems, {manifest['chunks']} segments each")
