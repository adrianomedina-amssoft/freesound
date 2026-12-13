import io
import json
import time
import wave
import zlib
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from sounds import vs_import
from sounds.models import VSImport
from sounds.vs_import_archive import ImportRejected, copy_bounded, extract_archive
from utils.sound_upload import get_processing_before_describe_sound_folder


def archive(*, names=("Pasta/Baixo.wav", "Pasta/Teclado.wav"), note="Créditos"):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(1600))
    packed = io.BytesIO()
    with ZipFile(packed, "w", ZIP_DEFLATED) as output:
        for name in names:
            output.writestr(name, audio.getvalue())
        output.writestr("Creditos.txt", note.encode())
    return packed.getvalue(), audio.getvalue()


@override_settings(ALLOWED_AUDIOFILE_EXTENSIONS=["wav"])
class ArchiveTests(SimpleTestCase):
    def test_accepts_nested_audio_and_text_and_preserves_bytes(self):
        payload, audio = archive()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "test.zip", root / "tracks"
            source.write_bytes(payload)
            output.mkdir()
            tracks, notes = extract_archive(source, output)
            self.assertEqual((tracks, notes), (["Baixo.wav", "Teclado.wav"], "Créditos"))
            self.assertEqual((output / "Baixo.wav").read_bytes(), audio)

    def test_rejects_unknown_file_type_and_duplicate_track_names(self):
        for names, reason in [(("a.pdf",), "entry"), (("a.wav", "Folder/A.WAV"), "duplicate")]:
            with self.subTest(reason=reason), TemporaryDirectory() as directory:
                root = Path(directory)
                source, output = root / "test.zip", root / "tracks"
                source.write_bytes(archive(names=names)[0])
                output.mkdir()
                with self.assertRaisesMessage(ImportRejected, reason):
                    extract_archive(source, output)
                self.assertFalse(list(output.iterdir()))

    def test_checks_entry_count_and_total_extracted_size_before_output(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "test.zip", root / "tracks"
            source.write_bytes(archive()[0])
            output.mkdir()
            with patch("sounds.vs_import_archive.MAX_ENTRIES", 2):
                with self.assertRaisesMessage(ImportRejected, "index"):
                    extract_archive(source, output)
            with patch("sounds.vs_import_archive.MAX_EXTRACTED_BYTES", 2000):
                with self.assertRaisesMessage(ImportRejected, "size"):
                    extract_archive(source, output)
            with patch("sounds.vs_import_archive.MAX_AUDIO_UPLOAD", 1000):
                with self.assertRaisesMessage(ImportRejected, "size"):
                    extract_archive(source, output)
            self.assertFalse(list(output.iterdir()))

    def test_copy_stops_without_writing_bytes_beyond_the_limit(self):
        for length in [3, 4, 5]:
            with self.subTest(length=length):
                source, target = io.BytesIO(b"x" * length), io.BytesIO()
                if length <= 4:
                    self.assertEqual(copy_bounded(source, target, 4, time.monotonic() + 10), length)
                    self.assertEqual(len(target.getvalue()), length)
                else:
                    with self.assertRaisesMessage(ImportRejected, "size"):
                        copy_bounded(source, target, 4, time.monotonic() + 10)
                    self.assertLessEqual(len(target.getvalue()), 4)

    def test_empty_credits_does_not_invalidate_audio(self):
        payload, _ = archive(note="")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "test.zip", root / "tracks"
            source.write_bytes(payload)
            output.mkdir()
            tracks, notes = extract_archive(source, output)
            self.assertEqual((tracks, notes), (["Baixo.wav", "Teclado.wav"], ""))


@override_settings(ROOT_URLCONF="deployment_urls", VS_IMPORT_STORAGE="local",
                   ALLOWED_AUDIOFILE_EXTENSIONS=["wav"], UPLOAD_AND_DESCRIPTION_ENABLED=True)
class VSImportTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.settings = override_settings(UPLOADS_PATH=self.directory.name)
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.user = User.objects.create_superuser("publisher", "test@example.invalid")
        self.client.force_login(self.user)
        self.start = reverse("vs-import-start")

    def post_json(self, url, payload):
        return self.client.post(url, json.dumps(payload), content_type="application/json")

    def create_job(self, size):
        return self.post_json(self.start, {"size": size, "filename": "Música.zip"})

    @patch("sounds.vs_import.submit")
    @patch("general.tasks.process_before_description.apply_async")
    def test_local_import_goes_to_pending_description_and_removes_source(self, previews, submit):
        payload, audio = archive()
        data = self.create_job(len(payload)).json()
        self.assertEqual(data["state"], "uploading")
        self.assertEqual(self.create_job(len(payload)).status_code, 409)
        part = reverse("vs-import-part", args=[data["id"], 1])
        self.assertEqual(self.client.put(part, payload[:-1], content_type="application/octet-stream").status_code, 400)
        self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["error"], "parts")
        self.assertEqual(self.client.put(part, payload, content_type="application/octet-stream").status_code, 200)
        self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["state"], "queued")
        vs_import.run_import(data["id"])
        job = VSImport.objects.get(pk=data["id"])
        self.assertEqual((job.state, job.cleaned, job.dispatched), ("ready", True, 2))
        self.assertFalse(vs_import.work_path(job).exists())
        pending = vs_import.destination(job) / "Baixo.wav"
        self.assertEqual(pending.read_bytes(), audio)
        self.assertEqual(previews.call_count, 2)
        self.assertEqual(Path(get_processing_before_describe_sound_folder(str(pending))).parent.name, str(self.user.pk))
        status = self.client.get(self.start).json()
        self.assertEqual((status["tracks"], status["notes"]), (2, "Créditos"))
        pending_page = self.client.get(reverse("accounts-manage-sounds", args=["pending_description"]))
        self.assertContains(pending_page, 'name="file2"')
        self.assertContains(pending_page, "Baixo.wav")
        self.assertContains(pending_page, "Teclado.wav")

    @patch("sounds.vs_import.submit")
    def test_failed_or_expired_import_has_no_pending_files(self, submit):
        payload, _ = archive(names=("Baixo.pdf",))
        data = self.create_job(len(payload)).json()
        part = reverse("vs-import-part", args=[data["id"], 1])
        self.client.put(part, payload, content_type="application/octet-stream")
        self.post_json(data["url"], {"action": "complete"})
        vs_import.run_import(data["id"])
        job = VSImport.objects.get(pk=data["id"])
        self.assertEqual((job.state, job.error), ("failed", "entry"))
        self.assertFalse(vs_import.destination(job).exists())
        self.assertFalse(vs_import.work_path(job).exists())
        expired = self.create_job(len(payload)).json()
        VSImport.objects.filter(pk=expired["id"]).update(expires=timezone.now())
        vs_import.clean_imports()
        job = VSImport.objects.get(pk=expired["id"])
        self.assertEqual((job.state, job.cleaned), ("canceled", True))

    def test_limits_and_permissions_are_server_side(self):
        self.assertEqual(self.create_job(2_000_000_001).status_code, 413)
        response = self.create_job(2_000_000_000)
        self.assertEqual(response.status_code, 200)
        url = response.json()["url"]
        other = User.objects.create_superuser("other", "other@example.invalid")
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.post_json(url, {"action": "cancel"}).status_code, 404)
        self.client.force_login(User.objects.create_user("customer"))
        self.assertEqual(self.create_job(1000).status_code, 403)

    @patch("sounds.vs_import.submit")
    def test_decompression_error_releases_job_and_quarantine(self, submit):
        payload, _ = archive()
        data = self.create_job(len(payload)).json()
        part = reverse("vs-import-part", args=[data["id"], 1])
        self.client.put(part, payload, content_type="application/octet-stream")
        self.post_json(data["url"], {"action": "complete"})
        with patch("zipfile.ZipExtFile.read", side_effect=zlib.error("invalid compressed data")):
            vs_import.run_import(data["id"])
        job = VSImport.objects.get(pk=data["id"])
        self.assertEqual((job.state, job.error, job.cleaned), ("failed", "archive", True))
        self.assertFalse(vs_import.work_path(job).exists())
        self.assertFalse(vs_import.destination(job).exists())
        self.assertEqual(self.create_job(1000).status_code, 200)

    @patch("sounds.vs_import.submit")
    def test_stale_worker_has_only_one_retry(self, submit):
        job_id = self.create_job(1000).json()["id"]
        query = VSImport.objects.filter(pk=job_id)
        stale = timezone.now() - vs_import.STALE_WORK - timedelta(minutes=1)
        query.update(state="processing", updated=stale, attempts=1)
        vs_import.clean_imports()
        self.assertEqual(query.get().state, "queued")
        submit.assert_called_once_with(vs_import.run_import, job_id)

        submit.reset_mock()
        query.update(state="processing", updated=stale, attempts=2)
        vs_import.clean_imports()
        job = query.get()
        self.assertEqual((job.state, job.error, job.cleaned), ("failed", "timeout", True))
        submit.assert_not_called()

    @patch("sounds.vs_import.stage_archive")
    def test_queued_session_past_expiry_never_opens_archive(self, stage):
        job_id = self.create_job(1000).json()["id"]
        query = VSImport.objects.filter(pk=job_id)
        query.update(state="queued", expires=timezone.now())
        vs_import.run_import(job_id)
        job = query.get()
        self.assertEqual((job.state, job.cleaned), ("canceled", True))
        stage.assert_not_called()

    @patch("sounds.vs_import.dispatch_previews")
    def test_expired_retry_recovers_files_already_moved_to_description(self, previews):
        job_id = self.create_job(1000).json()["id"]
        query = VSImport.objects.filter(pk=job_id)
        stale = timezone.now() - vs_import.STALE_WORK - timedelta(minutes=1)
        query.update(state="processing", updated=stale, attempts=2, expires=stale, tracks=["Baixo.wav"])
        path = vs_import.destination(query.get())
        path.mkdir(parents=True)
        (path / "Baixo.wav").write_bytes(b"validated before the interruption")
        vs_import.clean_imports()
        self.assertEqual(query.get().state, "ready")
        self.assertTrue((path / "Baixo.wav").is_file())
        self.assertTrue(previews.called)

    @patch("sounds.vs_import.submit")
    def test_canceled_session_reserves_capacity_until_cleanup(self, submit):
        job = self.create_job(1000).json()
        self.assertEqual(self.post_json(job["url"], {"action": "cancel"}).json()["state"], "canceled")
        self.assertEqual(self.create_job(1000).status_code, 409)
        vs_import.clean_imports()
        self.assertEqual(self.create_job(1000).status_code, 200)

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_import.submit")
    @patch("sounds.vs_r2.bucket", return_value="test-bucket")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_r2.client")
    def test_r2_signs_expected_size_and_checks_uploaded_parts(self, storage, enabled, bucket, submit):
        s3 = storage.return_value
        s3.create_multipart_upload.return_value = {"UploadId": "test-upload"}
        presigner = boto3.client(
            "s3", endpoint_url="https://example.invalid", region_name="auto",
            aws_access_key_id="fake", aws_secret_access_key="fake",
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
        s3.generate_presigned_url.side_effect = presigner.generate_presigned_url
        data = self.create_job(vs_import.PART_BYTES + 7).json()
        s3.create_multipart_upload.assert_not_called()
        self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["error"], "parts")
        s3.list_parts.assert_not_called()
        signed = self.post_json(data["url"], {"action": "part", "part": 2}).json()["put"]
        s3.create_multipart_upload.assert_called_once()
        self.assertIn("content-length", parse_qs(urlsplit(signed).query)["X-Amz-SignedHeaders"][0])
        self.assertEqual(s3.generate_presigned_url.call_args.kwargs["Params"]["ContentLength"], 7)
        self.assertEqual(self.post_json(data["url"], {"action": "part", "part": 3}).status_code, 400)
        s3.list_parts.return_value = {"Parts": [{"PartNumber": 1, "Size": vs_import.PART_BYTES}]}
        self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["error"], "parts")
        s3.complete_multipart_upload.assert_not_called()
        s3.list_parts.return_value["Parts"][0]["ETag"] = '"first"'
        s3.list_parts.return_value["Parts"].append({"PartNumber": 2, "Size": 7, "ETag": '"second"'})
        s3.head_object.return_value = {"ContentLength": data["size"], "Metadata": {"vs-import": data["id"].replace("-", "")}}
        self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["state"], "queued")

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_import.submit")
    @patch("sounds.vs_r2.bucket", return_value="test-bucket")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_r2.client")
    def test_r2_acknowledges_object_already_completed_after_lost_response(self, storage, enabled, bucket, submit):
        data = self.create_job(1000).json()
        VSImport.objects.filter(pk=data["id"]).update(remote_id="completed-upload")
        s3 = storage.return_value
        s3.list_parts.side_effect = ClientError({"Error": {"Code": "NoSuchUpload"}}, "ListParts")
        s3.head_object.return_value = {"ContentLength": 1000, "Metadata": {"vs-import": data["id"].replace("-", "")}}
        self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["state"], "queued")
        s3.complete_multipart_upload.assert_not_called()
