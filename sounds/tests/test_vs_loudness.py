from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from django.core.management.base import CommandError

from sounds.management.commands.build_vs_preview import build_mix, preview_gain_db
from sounds.vs_exports import ffmpeg


class LoudnessTests(TestCase):
    def test_gain_caps(self):
        self.assertEqual(preview_gain_db(-24, -10), 8)
        self.assertEqual(preview_gain_db(-45, -20), 12)
        self.assertEqual(preview_gain_db(-20, 3), -2)

    def test_preview_and_silent_replacement(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.wav"
            track = SimpleNamespace(pk=1, type="wav")
            for codec in ("opus", None):
                ffmpeg("-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", source)
                manifest = dict(duration=3, gain=0.1, preview_codec=codec, base="/")
                build_mix([track], manifest, root, {1: source})
                info = manifest["loudness"]
                self.assertLessEqual(info["output_dbtp"], -1.5)
                self.assertAlmostEqual(info["output_lufs"], -16, delta=1)
                self.assertEqual(info["safe_gain"], 0.1)
                ffmpeg("-y", "-f", "lavfi", "-i", "anullsrc=d=3", source)
                with self.assertRaises(CommandError):
                    build_mix([track], manifest, root, {1: source})
