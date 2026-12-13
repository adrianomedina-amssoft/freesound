import os
import zlib
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from sounds import vs_r2
from sounds.models import Pack, VSExport, VSExportRequest
from sounds.vs_exports import clean_exports, reserve_cache_space
from sounds.vs_release import verify_release_objects


class R2MediaTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.metadata = {"ContentLength": 100, "ETag": '"current"'}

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
