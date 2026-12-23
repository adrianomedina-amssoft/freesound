import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from sounds import vs_tonality as tonal
from sounds.models import Pack, VSImport


class TonalityTests(SimpleTestCase):
    def test_all_roots_and_modes_from_pcm(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "piano.wav"
            time = np.arange(tonal.RATE * 5) / tonal.RATE
            for root, note in enumerate(tonal.NOTES):
                for mode, third in [("maj", 4), ("min", 3)]:
                    with self.subTest(note=note, mode=mode):
                        hz = 220 * 2 ** ((root - 9) / 12)
                        samples = sum(
                            weight * np.sin(2 * np.pi * time * hz * 2 ** (interval / 12))
                            for weight, interval in [(1, 0), (0.7, third), (0.8, 7)]
                        )
                        with wave.open(str(path), "wb") as output:
                            output.setparams((1, 2, tonal.RATE, 0, "NONE", "not compressed"))
                            output.writeframes((samples * 10000).astype("<i2").tobytes())
                        inputs = tonal.analysis_inputs([(1, "Piano", "a" * 64)])
                        self.assertEqual(tonal.detect({1: path}, *inputs)["key"], f"{note}:{mode}")

    def test_ambiguous_sections_and_silence(self):
        c = np.zeros((48, 12))
        c[:, [0, 4, 7]] = [0.45, 0.25, 0.30]
        for data in (np.zeros_like(c), np.ones_like(c), c[:3], np.vstack([c, np.roll(c, 6, axis=1)])):
            self.assertEqual(tonal.estimate([data])["key"], "")
        tracks = [(name, "/missing") for name in ("02 Clique.wav", "Guia", "DRUMS", "percussão", "Click_01")]
        _, selected = tonal.analysis_inputs((i, name, "a" * 64) for i, (name, _) in enumerate(tracks))
        self.assertEqual(selected, [])

    def test_selection_follows_instruments_and_ignores_environment_ids(self):
        tracks = [(i, f"Piano {i}", str(i) * 64) for i in range(9)]
        digest, selected = tonal.analysis_inputs(tracks)
        self.assertEqual(len(selected), 8)
        self.assertEqual(digest, tonal.analysis_inputs((i + 10, name, sha) for i, name, sha in reversed(tracks))[0])
        for label in ("Guia", "Baixo", "Voz"):
            self.assertNotEqual(digest, tonal.analysis_inputs([(0, label, tracks[0][2]), *tracks[1:]])[0])

    def test_conflicting_vocal_can_be_confirmed_without_redecoding(self):
        triad = np.zeros((60, 12))
        triad[:, [7, 10, 2]] = [0.45, 0.25, 0.30]
        voice = np.zeros_like(triad)
        voice[:10, 11] = 1
        self.assertEqual(tonal.estimate([triad, triad, voice])["key"], "")
        tracks = [(1, "Baixo", "a" * 64), (2, "Teclado", "b" * 64)]
        digests = set()
        for label, expected in [("Voz", "G:min"), ("Vocals", "G:min"), ("Outra", "")]:
            digest, selected = tonal.analysis_inputs(tracks + [(3, label, "c" * 64)])
            digests.add(digest)
            with patch.object(tonal, "chroma", side_effect=[triad, triad, voice]) as decoder:
                result = tonal.detect({1: "b", 2: "t", 3: "v"}, digest, selected)
                self.assertEqual(result["key"], expected)
                self.assertEqual(decoder.call_count, 3)
        self.assertEqual(len(digests), 2)
        for check in ([voice], [np.roll(triad, 2, axis=1)], [triad, triad, voice]):
            self.assertEqual(tonal.estimate([triad, triad, voice], instruments=check)["key"], "")
        voice[:20, 11] = 1
        self.assertEqual(tonal.estimate([triad, triad, voice], instruments=[triad])["key"], "")

    def test_decoder_failure_is_retriable(self):
        with self.assertLogs(tonal.logger, level="WARNING"):
            self.assertEqual(tonal.detect({1: "/missing.wav"}, "digest", [(1, tonal.HARMONY)]), {})


class KeyStorageTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner")
        self.pack = Pack.objects.create(user=self.owner, name="Music")
        self.release = {"tracks": [{"id": 1, "sha256": "b" * 64}, {"id": 2, "sha256": "a" * 64}]}
        self.manifest = {"stems": [{"id": 1, "label": "Piano"}, {"id": 2, "label": "Guia"}]}
        digest, _ = tonal.analysis_inputs([(1, "Piano", "b" * 64), (2, "Guia", "a" * 64)])
        self.analysis = dict(
            version=tonal.VERSION, signature=digest, key="C:maj", source="automatic", confidence="high"
        )
        VSImport.objects.create(
            user=self.owner,
            state="ready",
            filename="music.zip",
            source="local",
            size=50,
            expires=timezone.now(),
            key_analysis=self.analysis,
        )

    @patch("sounds.vs_tonality.chroma", return_value=np.zeros((10, 12)))
    def test_reuse_replacement_and_manual_protection(self, decode):
        tonal.update_pack_key(self.pack, self.manifest, {}, self.release)
        self.assertEqual(self.pack.vs_original_key, "C:maj")
        self.assertEqual(self.release["key_analysis"], self.analysis)
        decode.assert_not_called()
        self.release["tracks"][0]["sha256"] = "c" * 64
        tonal.update_pack_key(self.pack, self.manifest, {1: "changed"}, self.release)
        self.assertEqual(self.pack.vs_original_key, "")
        decode.assert_called_once_with("changed", False)
        call_command("set_vs_original_key", self.pack.pk, "Ab:min")
        self.pack.refresh_from_db()
        tonal.update_pack_key(self.pack, {}, {}, self.release)
        self.assertEqual(self.pack.vs_original_key, "Ab:min")

    def test_invalid_release_and_cache_are_ignored(self):
        for invalid in (None, {"key": "Z:maj"}, {"confidence": "low"}, {"source": "manual"}, {"version": 1}):
            value = {**self.analysis, **invalid} if invalid else invalid
            self.release["key_analysis"] = value
            self.pack.vs_key_analysis = value if value and value.get("source") == "automatic" else {}
            self.pack.vs_original_key = ""
            tonal.update_pack_key(self.pack, self.manifest, {}, self.release)
            self.assertEqual(self.release["key_analysis"], self.analysis)
            self.assertEqual(self.pack.vs_original_key, "C:maj")

    @patch("sounds.vs_tonality.detect", return_value={"key": "G:maj", "confidence": "high"})
    def test_owner_scope_and_existing_keys(self, analyze):
        user = User.objects.create_user("other", "other@example.invalid")
        other = Pack.objects.create(user=user, name="VS", vs_original_key="F:maj")
        tonal.update_pack_key(other, {}, {}, self.release)
        analyze.assert_not_called()
        other.vs_original_key = ""
        tonal.update_pack_key(other, self.manifest, {}, self.release)
        analyze.assert_called_once()
        self.assertEqual(other.vs_original_key, "G:maj")
