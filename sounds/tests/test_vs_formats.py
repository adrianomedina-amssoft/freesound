from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile
from zlib import crc32

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.forms import validate_file_extension
from apiv2.serializers import UploadAndDescribeAudioFileSerializer
from sounds import vs_waves
from sounds.models import License, Sound, VSExport
from sounds.multitrack import detail_url, local_waves, manifest_for
from sounds.vs_exports import GIB, ExportStorageFull, build_export, ffmpeg, run, source_snapshot
from sounds.vs_original import original_archive
from sounds.vs_release import release_files, store_release
from utils.test_helpers import create_user_and_sounds
from utils.vs_audio import UPLOAD_EXTENSIONS


@override_settings(
    ROOT_URLCONF="deployment_urls", ALLOWED_AUDIOFILE_EXTENSIONS=UPLOAD_EXTENSIONS, VS_VALIDATE_AUDIO_UPLOADS=True
)
class VSFormatTests(TestCase):
    fixtures = ["licenses"]
    codecs = {"mp3": "mp3", "wav": "pcm_s24le", "m4a": "aac", "aiff": "pcm_s24be", "flac": "flac"}

    def test_canvas_preserves_quiet_and_opposite_channels_without_amplifying_silence(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "signal.wav"
            for signal, peak in (
                ("0.35*sin(2*PI*220*t)|-0.35*sin(2*PI*220*t)", 11),
                ("0.01*sin(2*PI*220*t)", 8),
                ("0", 0),
            ):
                with self.subTest(signal=signal):
                    ffmpeg("-f", "lavfi", "-i", f"aevalsrc={signal}:duration=1", path)
                    row = vs_waves.encode(path, 2048)[2:]
                    self.assertEqual(len(row), 2048)
                    self.assertEqual(max(row) >> 3, peak)
                    if peak == 8:
                        self.assertEqual(max(vs_waves.encode(path, 4096, instrument=False)[2:]) >> 3, 1)

    def prepare_pack(self, duration="9.3333", aac_duration=None):
        _, packs, sounds = create_user_and_sounds(
            num_packs=1,
            num_sounds=len(self.codecs) + 1,
            processing_state="OK",
            moderation_state="OK",
        )
        originals = {}
        formats = [("mp3", "mp3"), *self.codecs.items()]
        for index, (sound, (extension, codec)) in enumerate(zip(sounds, formats)):
            sound.type = extension
            sound.original_filename = ("Clique" if not index else f"Faixa {index}") + f".{extension}"
            path = Path(sound.locations("path"))
            path.parent.mkdir(parents=True, exist_ok=True)
            length = aac_duration if extension == "m4a" and aac_duration else duration
            ffmpeg(
                "-f",
                "lavfi",
                "-i",
                f"sine=f={440 + index * 100}:d={length}:r=44100",
                "-ac",
                "2",
                "-c:a",
                "libmp3lame" if extension == "mp3" else codec,
                path,
            )
            payload = path.read_bytes()
            upload = SimpleUploadedFile(path.name, payload, content_type="application/octet-stream")
            validate_file_extension(upload)
            self.assertEqual(upload.tell(), 0)
            sound.filesize = len(payload)
            sound.crc = f"{crc32(payload):08x}"
            sound.save(update_fields=["type", "original_filename", "filesize", "crc"])
            originals[sound.pk] = path
        with self.assertRaises(ValidationError):
            validate_file_extension(SimpleUploadedFile("renamed.m4a", originals[sounds[1].pk].read_bytes()))
        return packs[0], {sound.pk: sound for sound in sounds}, originals

    @patch("sounds.vs_r2.enabled", return_value=False)
    def test_mixed_originals_opus_preview_and_shifted_archive(self, enabled):
        with TemporaryDirectory() as directory, override_settings(DATA_PATH=directory, SOUNDS_PATH=directory):
            root = Path(directory)
            pack, sounds, originals = self.prepare_pack()
            license = License.objects.create(
                name=License.VS_SITE_NAME,
                abbreviation=License.VS_SITE_ABBREVIATION,
                is_public=False,
            )
            for sound in sounds.values():
                sound.license = license
            Sound.objects.bulk_update(sounds.values(), ["license"])
            self.assertEqual(license.abbreviated_name_with_version, License.VS_SITE_NAME)
            self.assertEqual(license.icon_name, "download")
            call_command("build_vs_preview", pack.pk)
            manifest = manifest_for(pack)
            self.assertEqual(set(local_waves(pack, manifest)), {"main", "stems", "meter", "png"})
            png = local_waves(pack, manifest)["png"]
            fallback = self.client.get(reverse("vs-mix-display", args=[pack.pk, manifest["version"], png]))
            self.assertEqual(fallback["Content-Type"], "image/png")
            self.assertTrue(fallback.content.startswith(b"\x89PNG"))
            self.assertEqual(manifest["preview_codec"], "opus")
            self.assertEqual(manifest["chunks"], 2)
            self.assertAlmostEqual(manifest["duration"], 9.333, places=4)
            preview = root / "multitrack" / str(pack.pk)
            output = preview / manifest["version"]
            self.assert_codec(output / "mix.ogg", "opus")
            for pk in sounds:
                self.assert_codec(output / str(pk) / "1.ogg", "opus")
            mix = self.client.get(reverse("vs-mix", args=[pack.pk, manifest["version"]]))
            segment = self.client.get(f"{manifest['base']}{next(iter(sounds))}/1/")
            for response in (mix, segment):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "audio/ogg")

            target, names = original_archive(pack, manifest, sounds)
            with ZipFile(target) as archive:
                self.assertEqual(archive.namelist(), list(names.values()))
                for pk, name in names.items():
                    self.assertEqual(archive.read(name), originals[pk].read_bytes())

            release, inventory = store_release(
                manifest,
                release_files(manifest, output, preview / "manifest.json", originals, target, None),
                sounds,
                upload=False,
            )
            self.assertIn("preview/mix.ogg", inventory)
            self.assertEqual(
                {Path(track["original"]).suffix for track in release["tracks"]},
                {f".{extension}" for extension in self.codecs},
            )

            key, _, _, _ = source_snapshot(pack, 2)
            export = VSExport.objects.create(pack=pack, key=key, semitones=2, state="processing")
            build_export(export, manifest, sounds, names, root, originals)
            with ZipFile(root / f"{key}.zip") as archive:
                self.assertEqual(archive.namelist(), list(names.values()))
                for pk, name in names.items():
                    adjusted = root / name
                    adjusted.write_bytes(archive.read(name))
                    self.assert_codec(adjusted, self.codecs[sounds[pk].type])
                    if sounds[pk].original_filename.startswith("Clique"):
                        self.assertEqual(adjusted.read_bytes(), originals[pk].read_bytes())
                    else:
                        self.assertNotEqual(adjusted.read_bytes(), originals[pk].read_bytes())

    @patch("sounds.vs_r2.enabled", return_value=False)
    def test_common_end_can_fall_on_a_segment_boundary(self, enabled):
        with TemporaryDirectory() as directory, override_settings(DATA_PATH=directory, SOUNDS_PATH=directory):
            pack, sounds, _ = self.prepare_pack(duration="8.0002")
            call_command("build_vs_preview", pack.pk)
            manifest = manifest_for(pack)
            self.assertEqual((manifest["duration"], manifest["chunks"]), (8, 1))
            output = Path(directory) / "multitrack" / str(pack.pk) / manifest["version"]
            for pk in sounds:
                self.assertEqual(list((output / str(pk)).iterdir()), [output / str(pk) / "0.ogg"])
            pcm = run(
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(output / "mix.ogg"),
                "-ar",
                "24000",
                "-ac",
                "2",
                "-f",
                "s16le",
                "pipe:1",
            )
            self.assertEqual(len(pcm), 8 * 24000 * 4)

    @patch("sounds.vs_r2.enabled", return_value=False)
    def test_misaligned_pack_is_not_published(self, enabled):
        with TemporaryDirectory() as directory, override_settings(DATA_PATH=directory, SOUNDS_PATH=directory):
            pack, _, _ = self.prepare_pack(duration="8", aac_duration="8.003")
            with self.assertRaisesMessage(CommandError, "equal decoded durations"):
                call_command("build_vs_preview", pack.pk)
            self.assertIsNone(manifest_for(pack))

    @patch("sounds.vs_r2.enabled", return_value=False)
    def test_padding_extends_only_the_preview_and_survives_rebuilds(self, enabled):
        with TemporaryDirectory() as directory, override_settings(DATA_PATH=directory, SOUNDS_PATH=directory):
            pack, sounds, originals = self.prepare_pack(duration="9.3333", aac_duration="1.2")
            short = next(sound for sound in sounds.values() if sound.type == "m4a")
            short.duration = 1.2
            short.save(update_fields=["duration"])
            original_bytes = originals[short.pk].read_bytes()
            call_command("build_vs_preview", pack.pk, pad_preview_tails=True, segment_seconds=4)
            manifest = manifest_for(pack)
            self.assertIs(manifest["pad_preview_tails"], True)
            self.assertEqual((manifest["seconds"], manifest["chunks"]), (4, 3))
            self.assertAlmostEqual(manifest["duration"], 9.3333, places=3)

            output = Path(directory) / "multitrack" / str(pack.pk) / manifest["version"]
            pcm = run(
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(output / str(short.pk) / "1.ogg"),
                "-ar",
                "24000",
                "-ac",
                "2",
                "-f",
                "s16le",
                "pipe:1",
            )
            self.assertEqual(pcm, bytes(4 * 24000 * 4))
            archive, names = original_archive(pack, manifest, sounds)
            with ZipFile(archive) as zip_file:
                self.assertEqual(zip_file.read(names[short.pk]), original_bytes)
            page = self.client.get(detail_url(pack))
            width = 100 * short.duration / manifest["duration"]
            self.assertContains(page, f'style="width: {width:.3f}%;"')

            call_command("build_vs_preview", pack.pk)
            rebuilt = manifest_for(pack)
            self.assertIs(rebuilt["pad_preview_tails"], True)
            self.assertEqual((rebuilt["seconds"], rebuilt["chunks"]), (4, 3))
            self.assertEqual(rebuilt["duration"], manifest["duration"])
            self.assertEqual(originals[short.pk].read_bytes(), original_bytes)
            with self.assertRaisesMessage(CommandError, "Changing segment duration requires rebuilding"):
                call_command("build_vs_preview", pack.pk, displays_only=True, segment_seconds=8)

    def test_api_upload_help_lists_only_configured_formats(self):
        help_text = UploadAndDescribeAudioFileSerializer().fields["audiofile"].help_text
        for extension in UPLOAD_EXTENSIONS:
            self.assertIn(f".{extension}", help_text)
        self.assertNotIn(".ogg", help_text)

    @patch("sounds.vs_r2.enabled", return_value=False)
    @patch("sounds.vs_exports.reserve_cache_space", return_value=True)
    @patch("sounds.vs_exports.TemporaryDirectory", side_effect=OSError("stop before rendering"))
    @patch("sounds.vs_exports.probe", return_value=(96000, 2, 825))
    def test_pcm_export_size_is_based_on_24_bit_output(self, probe, directory, reserve, r2_enabled):
        ids = range(4)
        sounds = {pk: SimpleNamespace(type="aiff" if pk % 2 else "wav", filesize=96000 * 2 * 825 * 4) for pk in ids}
        manifest = {"stems": [{"id": pk, "label": "Instrument"} for pk in ids]}
        with self.assertRaisesMessage(OSError, "stop before rendering"):
            build_export(
                SimpleNamespace(pk=1, key="test"),
                manifest,
                sounds,
                {},
                Path("."),
                {pk: Path(f"{pk}.{sounds[pk].type}") for pk in ids},
            )
        estimate = reserve.call_args.args[1]
        self.assertEqual(estimate, 4 * (96000 * 2 * 3 * 826 + 1024))
        self.assertLess(estimate, 2 * GIB)

    @patch("sounds.vs_r2.enabled", return_value=False)
    @patch("sounds.vs_exports.reserve_cache_space", return_value=True)
    @patch("sounds.vs_exports.TemporaryDirectory", side_effect=OSError("stop before rendering"))
    @patch("sounds.vs_exports.probe", return_value=(48000, 2, 450))
    @patch("sounds.vs_exports.run")
    def test_large_pcm_export_preserves_source_precision_and_limit(self, run_probe, probe, directory, reserve, enabled):
        ids = range(22)
        sounds = {pk: SimpleNamespace(type="wav", filesize=86400000) for pk in ids}
        manifest = {"stems": [{"id": pk, "label": {0: "Clique", 1: "Guia"}.get(pk, "Track")} for pk in ids]}
        paths = {pk: Path(f"{pk}.wav") for pk in ids}
        job = SimpleNamespace(pk=1, key="test")
        run_probe.return_value = b"pcm_s24le\n"
        with self.assertRaises(ExportStorageFull):
            build_export(job, manifest, sounds, {}, Path("."), paths)
        reserve.assert_not_called()
        run_probe.side_effect = [b"pcm_s24le\n"] + [b"pcm_s16le\n"] * 19
        with self.assertRaisesMessage(OSError, "stop before rendering"):
            build_export(job, manifest, sounds, {}, Path("."), paths)
        self.assertEqual(reserve.call_args.args[1], 2 * 86400000 + 48000 * 2 * 451 * (3 + 19 * 2) + 22 * 1024)

    def test_pcm_fallback_encodes_16_bit_sources_without_reducing_24_bit_tracks(self):
        # A small test limit exercises the large-pack branch with real audio.
        with (
            TemporaryDirectory() as directory,
            patch("sounds.vs_exports.GIB", 1_000_000),
            patch("sounds.vs_r2.enabled", return_value=False),
            patch("sounds.vs_exports.source_snapshot", return_value=("example",)),
        ):
            root = Path(directory)
            codecs = {1: "pcm_s16le", 2: "pcm_s16be", 3: "pcm_s24le"}
            names = {1: "Keys.wav", 2: "Bass.aiff", 3: "Drums.wav"}
            manifest = {"stems": [{"id": pk, "label": name} for pk, name in names.items()]}
            paths = {pk: root / name for pk, name in names.items()}
            for pk, path in paths.items():
                ffmpeg("-f", "lavfi", "-i", "sine=d=2:r=44100", "-ac", "2", "-c:a", codecs[pk], path)
            sounds = {pk: SimpleNamespace(type=path.suffix[1:]) for pk, path in paths.items()}
            job = Mock(pk=None, key="example", semitones=1, r2_key="")
            build_export(job, manifest, sounds, names, root, paths)
            with ZipFile(root / "example.zip") as archive:
                for pk, path in paths.items():
                    path.write_bytes(archive.read(names[pk]))
                    self.assert_codec(path, codecs[pk])

    def assert_codec(self, path, codec):
        actual = run(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "csv=p=0",
            str(path),
        )
        self.assertEqual(actual.decode().strip(), codec)


class InstrumentalTests(TestCase):
    def test_meter(self):
        import wave
        from pathlib import Path
        from tempfile import TemporaryDirectory

        import numpy as np

        from sounds import vs_waves

        for label in ("Click1", "01Clique", "guide_voice", "Guia2", "Metronome"):
            self.assertFalse(vs_waves.visual_instrument(label))
        with TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "ref.wav"
            manifest = {
                "duration": 3,
                "stems": [{"label": "Clique", "id": 1}, {"label": "Guia", "id": 2}, {"label": "Bass", "id": 3}],
            }
            for hz in (100, 440, 1000):
                signal = (16384 * np.sin(2 * np.pi * hz * np.arange(48000) / 24000)).astype("<i2")
                with wave.open(str(src), "wb") as f:
                    f.setparams((2, 2, 24000, 0, "NONE", ""))
                    f.writeframes(np.stack([signal, -signal], axis=1).tobytes())
                row, data = vs_waves.instrumental(manifest, {3: src}, root / str(hz))
                self.assertEqual(row.max() >> 3, 22)
                self.assertAlmostEqual(float(data[:2700, 0].max()) / 10, -6, delta=0.5)
                self.assertAlmostEqual(float(np.median(data[:2700, 1])), hz, delta=6)
                self.assertTrue((data[2800:, 0] == -32768).all())
                self.assertFalse(row[2800:].any())
