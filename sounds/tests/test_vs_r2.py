import os
import zlib
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from sounds import vs_r2
from sounds.models import Pack, VSExport, VSExportRequest
from sounds.vs_exports import clean_exports, reserve_cache_space
from sounds.vs_release import verify_release_objects
from utils.test_helpers import create_user_and_sounds


class R2MediaTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.metadata = {"ContentLength": 100, "ETag": '"current"'}

    @patch("accounts.views.copy_uploaded_file_to_mirror_locations")
    @patch("accounts.views.tasks.process_before_description.delay")
    @patch("sounds.vs_r2.store_original")
    @override_settings(ALLOWED_AUDIOFILE_EXTENSIONS=["mp3"])
    def test_upload_stays_on_local_disk_until_catalog_publication(self, store, process, mirror):
        from accounts.views import handle_uploaded_file

        with TemporaryDirectory() as directory, override_settings(UPLOADS_PATH=directory):
            path = Path(directory) / "42" / "test.mp3"
            for enabled in ("0", "1"):
                store.reset_mock()
                with self.subTest(stage_uploads=enabled), patch.dict(
                    os.environ, {"FREEVS_R2_ENABLED": "1", "FREEVS_R2_STAGE_UPLOADS": enabled}
                ):
                    self.assertTrue(handle_uploaded_file(42, SimpleUploadedFile("test.mp3", b"test audio")))
                    self.assertEqual(path.read_bytes(), b"test audio")
                    self.assertEqual(store.call_count, int(enabled))
                    process.assert_called_with(audio_file_path=str(path))

    @patch.dict(os.environ, {"FREEVS_R2_BUCKET": "catalog", "FREEVS_R2_ACCELERATE": "1"})
    @patch("sounds.vs_r2.client")
    def test_accelerated_unsatisfiable_range_is_rejected_before_signing(self, client):
        client.return_value.head_object.return_value = self.metadata
        request = self.factory.get("/", HTTP_RANGE="bytes=100-")
        response = vs_r2.object_response(request, "original.zip", "application/zip", disposition="attachment")
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response.headers["Content-Range"], "bytes */100")
        client.return_value.generate_presigned_url.assert_not_called()

    @patch.dict(os.environ, {"FREEVS_R2_BUCKET": "catalog", "FREEVS_R2_ACCELERATE": "1"})
    @patch("sounds.vs_r2.client")
    def test_accelerated_range_uses_current_validator_and_normalizes_bounds(self, client):
        client.return_value.head_object.return_value = self.metadata
        client.return_value.generate_presigned_url.return_value = "https://example.org/catalog/original.zip?signature=1"
        for value, expected in (('"old"', "full"), ('"current"', "90-99")):
            with self.subTest(value=value):
                request = self.factory.get("/", HTTP_RANGE="bytes=90-120", HTTP_IF_RANGE=value)
                response = vs_r2.object_response(request, "original.zip", "application/zip", disposition="attachment")
                self.assertTrue(response["X-Accel-Redirect"].startswith(f"/secret/r2/{expected}/"))
        self.assertEqual(vs_r2.requested_range(self.factory.get("/", HTTP_RANGE="bytes=-10"), self.metadata), "bytes=90-99")

    @patch("sounds.vs_r2.client")
    def test_replaced_original_is_read_from_local_processing_file(self, client):
        with TemporaryDirectory() as work:
            path = Path(work) / "original.mp3"
            content = b"new audio"
            path.write_bytes(content)
            sound = SimpleNamespace(md5="stable", crc=f"{zlib.crc32(content):08x}", filesize=len(content),
                                    locations=lambda _: str(path))
            pack = SimpleNamespace(vs_r2_release={
                "tracks": [{"id": 1, "md5": "stable", "crc": "old", "size": 50}],
            })
            with vs_r2.original_paths(pack, {1: sound}) as paths:
                self.assertEqual(paths[1], path)
            client.assert_not_called()
            path.write_bytes(b"older audio")
            with self.assertRaisesRegex(ValueError, "differs from"):
                with vs_r2.original_paths(pack, {1: sound}):
                    pass

    @patch("sounds.vs_r2.object_metadata")
    def test_release_with_missing_chunk_cannot_be_activated(self, head):
        names = ("preview/manifest.json", "original.zip", "preview/mix.mp3", "preview/wave.png",
                 "preview/spectrum.jpg", "originals/01.mp3", "preview/5/0.flac")
        inventory = {name: {"sha256": "a" * 64, "size": 100} for name in names}
        head.side_effect = lambda key: (
            None if key.endswith(".flac") else {"Metadata": {"sha256": "a" * 64}, "ContentLength": 100}
        )
        release = {
            "prefix": "vs-staging/release", "cover": "", "manifest": {"chunks": 1},
            "tracks": [{"source_id": 5, "original": "originals/01.mp3", "sha256": "a" * 64, "size": 100}],
        }
        with self.assertRaisesRegex(CommandError, "preview/5/0.flac"):
            verify_release_objects(release, inventory)


@override_settings(ROOT_URLCONF="deployment_urls")
class R2PreviewRefreshTests(TestCase):
    fixtures = ["licenses"]

    def setUp(self):
        _, packs, sounds = create_user_and_sounds(
            num_sounds=1, num_packs=1, type="mp3", processing_state="OK", moderation_state="OK",
        )
        self.pack = packs[0]
        self.sound = sounds[0]
        self.pack.vs_r2_release = {
            "prefix": "release",
            "manifest": {
                "version": "a" * 32, "duration": 8, "seconds": 8, "gain": 1, "chunks": 1,
                "stems": [{"id": self.sound.pk, "label": "Baixo"}],
            },
            "tracks": [{
                "id": self.sound.pk, "md5": self.sound.md5, "crc": self.sound.crc, "size": self.sound.filesize,
            }],
        }
        self.pack.save(update_fields=["vs_r2_release"])

    @patch("sounds.vs_r2.original_paths", side_effect=FileNotFoundError)
    @patch("sounds.management.commands.build_vs_preview.Command.build_remote")
    def test_displays_only_does_not_open_originals(self, build_remote, original_paths):
        call_command("build_vs_preview", self.pack.pk, displays_only=True)
        original_paths.assert_not_called()
        build_remote.assert_called_once()

    @patch("sounds.vs_r2.original_paths", side_effect=FileNotFoundError)
    def test_mix_only_requires_full_refresh_when_an_original_changes(self, original_paths):
        self.sound.filesize += 2
        self.sound.save(update_fields=["filesize"])
        with self.assertRaisesRegex(CommandError, "Rebuild the full preview"):
            call_command("build_vs_preview", self.pack.pk, mix_only=True)
        original_paths.assert_not_called()


@override_settings(VS_EXPORT_ENABLED=True, ROOT_URLCONF="deployment_urls")
class R2ExportRecoveryTests(TestCase):
    @patch("sounds.vs_exports.render_export.apply_async")
    @patch("sounds.vs_r2.object_metadata", return_value=None)
    @patch("sounds.vs_exports.new_download_blocked", return_value=False)
    @patch("sounds.vs_exports.source_snapshot")
    def test_missing_ready_archive_can_be_generated_again(self, snapshot, blocked, head, enqueue):
        user = get_user_model().objects.create_user("r2-cache-review")
        pack = Pack.objects.create(user=user, name="R2 cache review")
        job = VSExport.objects.create(pack=pack, key="a" * 64, semitones=-2, state="ready",
                                     r2_key="vs-exports/local/missing.zip")
        VSExportRequest.objects.create(user=user, export=job)
        snapshot.return_value = (job.key, {"stems": [{"id": 1}]}, {}, {})
        self.client.force_login(user)
        response = self.client.post(reverse("vs-export-create", args=[pack.pk]), {"semitones": -2})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "queued")
        job.refresh_from_db()
        self.assertEqual(job.r2_key, "")
        self.assertEqual(VSExportRequest.objects.filter(export=job, user=user).count(), 1)
        enqueue.assert_called_once_with(args=[job.pk, job.updated.isoformat()], queue="vs_export_queue")

    @patch("sounds.vs_r2.client")
    @patch("sounds.vs_exports.shutil.disk_usage", return_value=SimpleNamespace(total=1000, free=0))
    def test_local_space_pressure_cannot_evict_remote_archive(self, disk_usage, client):
        user = get_user_model().objects.create_user("r2-quota-review")
        pack = Pack.objects.create(user=user, name="R2 quota review")
        job = VSExport.objects.create(pack=pack, key="b" * 64, semitones=-2, state="ready",
                                     r2_key="vs-exports/local/valid.zip")
        VSExport.objects.filter(pk=job.pk).update(updated=timezone.now() - timedelta(hours=1))
        with TemporaryDirectory() as work:
            root = Path(work)
            (root / f"{job.key}.zip").write_bytes(b"old local copy" * 20)
            self.assertFalse(reserve_cache_space(root, 100, 0, reclaim_partial=True))
        job.refresh_from_db()
        self.assertEqual(job.state, "ready")
        client.assert_not_called()

    @patch.dict(os.environ, {"FREEVS_R2_BUCKET": "catalog"})
    @patch("sounds.vs_r2.client")
    @patch("sounds.vs_exports.reserve_cache_space")
    def test_cleanup_deletes_archive_left_by_failed_upload_job(self, reserve, client):
        user = get_user_model().objects.create_user("r2-cleanup-review")
        pack = Pack.objects.create(user=user, name="R2 cleanup review")
        job = VSExport.objects.create(pack=pack, key="c" * 64, semitones=-2, state="failed",
                                     r2_key="vs-exports/local/partial.zip")
        VSExport.objects.filter(pk=job.pk).update(updated=timezone.now() - timedelta(days=2))
        with TemporaryDirectory() as work, patch("sounds.vs_exports.export_root", return_value=Path(work)):
            clean_exports()
        self.assertFalse(VSExport.objects.filter(pk=job.pk).exists())
        client.return_value.delete_object.assert_called_once_with(Bucket="catalog", Key="vs-exports/local/partial.zip")
