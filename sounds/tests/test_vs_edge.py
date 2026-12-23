import json
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache.backends.locmem import LocMemCache
from django.test import RequestFactory, TestCase
from django.utils import timezone

from sounds.models import Pack, VSExport, VSExportRequest
from sounds.vs_edge import control, slot


@patch.dict(os.environ, {"FREEVS_EDGE_ORIGIN": "https://downloads.example.org", "FREEVS_EDGE_SECRET": "test-secret"})
class EdgeControlTests(TestCase):
    code = "a" * 32

    @patch("sounds.vs_edge.HTTPSConnection")
    def test_slot_requires_https_and_preserves_worker_status(self, connect):
        with patch.dict(os.environ, FREEVS_EDGE_ORIGIN="http://downloads.example.org"):
            self.assertEqual(slot(7).status_code, 503)
        connect.assert_not_called()
        response = connect.return_value.getresponse.return_value.__enter__.return_value
        response.status = 429
        response.read.return_value = b"{}"
        self.assertEqual(slot(7).status_code, 429)
        self.assertEqual(connect.return_value.request.call_args.args, ("GET", "/status/7"))
        connect.return_value.close.assert_called_once()

    def setUp(self):
        self.user = get_user_model().objects.create_user("edge-test")
        self.pack = Pack.objects.create(
            user=self.user, name="Edge test", vs_r2_release={"prefix": "pack", "archive": "current.zip"}
        )
        self.cache = LocMemCache("edge-control-tests", {})
        self.cache.clear()
        self.factory = RequestFactory()
        self.patcher = patch("sounds.vs_edge.caches", {"abuse": self.cache})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def call(self, action="started", *, key="current.zip", export=None, started=False):
        self.cache.set(
            f"edge-receipt:{self.code}",
            {
                "account": self.user.pk,
                "pack": self.pack.pk,
                "export": export,
                "key": key,
            },
        )
        if started:
            self.cache.set(f"edge-started:{self.code}", True)
        return control(
            self.factory.post(
                "/",
                json.dumps({"id": self.code, "action": action}),
                content_type="application/json",
                HTTP_AUTHORIZATION="Bearer test-secret",
            )
        )

    @patch("sounds.multitrack.manifest_for", return_value={"stems": []})
    def test_resume_validates_current_original_even_after_accounting(self, manifest):
        self.assertEqual(self.call("resume", key="replaced.zip", started=True).status_code, 404)
        self.assertEqual(self.call("resume", started=True).status_code, 204)
        self.cache.clear()
        self.assertEqual(self.call("resume").status_code, 404)

    @patch("sounds.multitrack.manifest_for", return_value={"stems": []})
    def test_started_or_resumed_grant_rejects_stale_original_zip(self, manifest):
        self.pack.vs_r2_release["archive_identity"] = "0" * 64
        self.pack.save(update_fields=["vs_r2_release"])

        self.assertEqual(self.call("started").status_code, 404)
        self.assertEqual(self.call("resume", started=True).status_code, 404)

    @patch("sounds.vs_exports.source_snapshot")
    def test_expired_or_changed_export_cannot_renew_its_cache(self, snapshot):
        expiry = timezone.now() - timedelta(seconds=10)
        export = VSExport.objects.create(
            pack=self.pack, semitones=-2, state="ready", key="a" * 64, r2_key="export.zip", cache_expires_at=expiry
        )
        VSExportRequest.objects.create(user=self.user, export=export)
        snapshot.return_value = (export.key, None, None, None)
        self.assertEqual(self.call(key=export.r2_key, export=export.pk).status_code, 404)
        export.refresh_from_db()
        self.assertEqual(export.cache_expires_at, expiry)
        self.assertIsNone(export.last_downloaded_at)

        export.cache_expires_at = timezone.now() + timedelta(hours=1)
        export.save(update_fields=["cache_expires_at"])
        snapshot.return_value = ("b" * 64, None, None, None)
        self.assertEqual(self.call("resume", key=export.r2_key, export=export.pk, started=True).status_code, 404)

    @patch("sounds.multitrack.manifest_for", return_value={"stems": []})
    @patch("sounds.vs_download_queue.valid_items")
    @patch("sounds.vs_download_queue.mark_started")
    def test_grant_cannot_jump_a_queue_changed_after_it_was_issued(self, mark_started, items, manifest):
        items.return_value = iter([SimpleNamespace(pack_id=self.pack.pk + 1, export_id=None)])
        self.assertEqual(self.call().status_code, 409)
        mark_started.assert_not_called()
