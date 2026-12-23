import base64
import hashlib
import io
import json
import time
import wave
import zlib
from datetime import timedelta
from pathlib import Path
from shutil import move
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

import boto3
import numpy as np
from botocore.config import Config
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.response import StreamingBody
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from sounds import vs_import
from sounds.models import License, Pack, Sound, VSArtist, VSImport
from sounds.vs_import_archive import ImportRejected, copy_bounded, extract_archive
from utils.sound_upload import get_processing_before_describe_sound_folder


def archive(*, names=("Pasta/Baixo.wav", "Pasta/Teclado.wav"), note="Créditos", duplicate=False):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(1600))
    packed = io.BytesIO()
    with ZipFile(packed, "w", ZIP_DEFLATED) as output:
        for index, name in enumerate(names):
            output.writestr(name, audio.getvalue()[:-1] + bytes([0 if duplicate else index]))
        output.writestr("Creditos.txt", note.encode() if isinstance(note, str) else note)
    return packed.getvalue(), audio.getvalue()


def native_samples(root):
    import libarchive

    # WinRAR 5 format, two synthetic mono WAVs (800 samples each).
    rar = base64.b64decode(
        "UmFyIRoHAQDz4YLrCwEFBwAGAQGAgIAAJM7sZSECAwvAAATsDCDGg7TsgAMABTEud2F2CgMClOYz8UCM3QHFoj0lVDL6M4tD"
        "c4GuJItDAbWhboEGtrmAO9SYy1f444OP5V4PZbnAicADdtX51JxBRzSsl31FrwXkyQqs3fPQIdHYgyECAwvAAATsDCDE0Bf3"
        "gAMABTIud2F2CgMCx/4z8UCM3QHFoj0lVDL6M4tDc4GuJItDAbWhboEGtrmAO9SYy1f444OP5V4PZbnAicADdtX51JxBRzSs"
        "l31FrwXkyQqs3/PQHXdWUQMFBAA="
    )
    (root / "one.rar").write_bytes(rar)
    with libarchive.file_writer(str(root / "two.7z"), "7zip") as writer:
        for index in (1, 2):
            sample = archive()[1][:-1] + bytes([index])
            writer.add_file_from_memory(f"{index}.wav", len(sample), sample)


@override_settings(ALLOWED_AUDIOFILE_EXTENSIONS=["wav"])
class ArchiveTests(SimpleTestCase):
    def test_known_companions_never_become_pending_files(self):
        import libarchive

        audio = archive()[1]
        files = {
            "VS/Album.JPG": b"cover",
            "VS/Desktop.ini": b"ini",
            "VS/MultiTrack.als": b"project",
            "VS/Ableton Project Info/MTicon.icns": b"icon",
            "VS/Ableton Project Info/MTicon.ico": b"icon",
            "VS/Ableton Project Info/Project8_1.cfg": b"config",
            "VS/Ableton Project Info/Thumbs.db": b"thumb",
            "VS/MultiTracks/Bass.wav": audio,
            "VS/Notas.txt": b"notes",
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with ZipFile(root / "test.zip", "w", ZIP_DEFLATED) as output:
                for name, data in files.items():
                    output.writestr(name, data)
            with libarchive.file_writer(str(root / "test.7z"), "7zip") as output:
                for name, data in files.items():
                    output.add_file_from_memory(name, len(data), data)
            for ext in ("zip", "7z"):
                folder = root / ext
                folder.mkdir()
                tracks, notes, hashes = extract_archive(root / ("test." + ext), folder)
                self.assertEqual((tracks, notes), (["Bass.wav"], "notes"))
                self.assertEqual(list(folder.iterdir()), [folder / "Bass.wav"])
                self.assertEqual(hashes["Bass.wav"], hashlib.sha256(audio).hexdigest())

    def test_companions_do_not_bypass_archive_rules(self):
        from zipfile import ZipInfo

        link = ZipInfo("Album.jpg")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        for item, reason in (
            ("Album.jpg", "audio"),
            ("../Album.jpg", "entry"),
            (link, "entry"),
            ("album.jpg.exe", "entry"),
            ("unknown.cfg", "entry"),
            ("backup.zip", "entry"),
        ):
            with self.subTest(name=item), TemporaryDirectory() as tmp:
                folder = Path(tmp) / "out"
                folder.mkdir()
                path = Path(tmp) / "test.zip"
                with ZipFile(path, "w") as output:
                    output.writestr(item, b"data")
                with self.assertRaisesRegex(ImportRejected, reason):
                    extract_archive(path, folder)
                self.assertFalse(list(folder.iterdir()))

    def test_companion_counts_towards_limit(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "test.zip"
            path.write_bytes(archive()[0])
            with ZipFile(path, "a") as output:
                output.writestr("Desktop.ini", b"x" * 400)
            with patch("sounds.vs_import_archive.MAX_EXTRACTED_BYTES", 3400):
                with self.assertRaisesMessage(ImportRejected, "size"):
                    extract_archive(path, root)
            self.assertEqual(list(root.iterdir()), [path])

    def test_limit_on_last_zip_entry_rejects_before_extraction(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "music.zip"
            output = root / "tracks"
            output.mkdir()
            source.write_bytes(archive()[0])
            with patch("sounds.vs_import_archive.MAX_TRACKS", 1):
                with self.assertRaisesMessage(ImportRejected, "size"):
                    extract_archive(source, output)
            self.assertFalse(list(output.iterdir()))

    def test_rar5_and_7zip(self):

        with TemporaryDirectory() as directory:
            root = Path(directory)
            native_samples(root)
            for filename in ("one.rar", "two.7z"):
                with self.subTest(filename=filename):
                    output = root / (filename + "-out")
                    output.mkdir()
                    tracks, _, hashes = extract_archive(root / filename, output)
                    self.assertEqual(set(tracks), {"1.wav", "2.wav"})
                    self.assertEqual(hashes["1.wav"], hashlib.sha256((output / "1.wav").read_bytes()).hexdigest())
            for name in ("invalid.rar", "invalid.7z"):
                (root / name).write_bytes(archive()[0])
                with self.assertRaises(ImportRejected):
                    extract_archive(root / name, root)

    def test_7zip_rejects_unsafe_paths_and_duplicates(self):
        import libarchive

        for names, reason in (
            (["../a.wav"], "entry"),
            (["nested/a.exe"], "entry"),
            (["a.wav", "A.wav"], "duplicate"),
            (["a.wav", "b.wav"], "duplicate"),
        ):
            with self.subTest(names=names), TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "tracks").mkdir()
                with libarchive.file_writer(str(root / "x.7z"), "7zip") as writer:
                    for name in names:
                        writer.add_file_from_memory(name, 3, b"abc")
                with self.assertRaisesRegex(ImportRejected, reason):
                    extract_archive(root / "x.7z", root / "tracks")
                self.assertFalse((root / "a.wav").exists())

    def test_accepts_nested_audio_and_text_and_preserves_bytes(self):
        payload, audio = archive()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "test.zip", root / "tracks"
            source.write_bytes(payload)
            output.mkdir()
            tracks, notes, hashes = extract_archive(source, output)
            self.assertEqual(hashes["Baixo.wav"], hashlib.sha256(audio).hexdigest())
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
                    size, digest = copy_bounded(source, target, 4, time.monotonic() + 10)
                    self.assertEqual((size, digest), (length, hashlib.sha256(b"x" * length).digest()))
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
            tracks, notes, _ = extract_archive(source, output)
            self.assertEqual((tracks, notes), (["Baixo.wav", "Teclado.wav"], ""))


@override_settings(
    ROOT_URLCONF="deployment_urls",
    VS_IMPORT_STORAGE="local",
    ALLOWED_AUDIOFILE_EXTENSIONS=["wav"],
    UPLOAD_AND_DESCRIPTION_ENABLED=True,
)
class VSImportTests(TestCase):
    fixtures = ["licenses"]

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.settings = override_settings(
            UPLOADS_PATH=str(root / "uploads"),
            SOUNDS_PATH=str(root / "sounds"),
            CDN_SOUNDS_SYMLINKS_PATH=str(root / "cdn"),
            PROCESSING_BEFORE_DESCRIPTION_DIR=str(root / "processing"),
        )
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.user = User.objects.create_superuser("publisher", "test@example.invalid")
        self.client.force_login(self.user)
        self.start = reverse("vs-import-start")
        app = self.enterContext(patch("sounds.vs_import.current_app"))
        self.broker = app.connection_for_write.return_value.__enter__.return_value
        self.broker.connection_errors = (OSError,)
        self.broker.channel_errors = ()
        self.declare = self.broker.channel.return_value.__enter__.return_value.queue_declare
        self.declare.return_value.consumer_count = 1

    def post_json(self, url, payload):
        return self.client.post(url, json.dumps(payload), content_type="application/json")

    def create_job(self, size, payload=None):
        width = vs_import.PART_BYTES
        hashes = [
            hashlib.sha256(payload[i : i + width]).hexdigest() if payload else "0" * 64 for i in range(0, size, width)
        ]
        return self.post_json(self.start, {"size": size, "filename": "Música.zip", "part_hashes": hashes})

    def test_upload_methods_and_disabled_post(self):
        url = reverse("accounts-upload")
        self.assertContains(self.client.get(url), "data-vs-import")
        self.client.force_login(User.objects.create_user("ordinary"))
        response = self.client.get(url)
        self.assertContains(response, 'id="upload-form"')
        self.assertContains(response, "data-vs-import")
        with override_settings(UPLOAD_AND_DESCRIPTION_ENABLED=False):
            self.assertNotContains(self.client.get(url), 'id="upload-form"')
            self.assertEqual(self.client.post(url).status_code, 403)

    @override_settings(VS_VALIDATE_AUDIO_UPLOADS=True)
    @patch("accounts.views.handle_uploaded_file", return_value=True)
    def test_audio_limits_and_json(self, handle):
        from django.core.files.uploadedfile import SimpleUploadedFile

        audio = archive()[1]

        def send():
            return self.client.post(
                reverse("accounts-upload"),
                {
                    "files": [SimpleUploadedFile("instrument.wav", audio, "audio/wav")],
                },
                HTTP_ACCEPT="application/json",
            ).json()

        with override_settings(UPLOAD_MAX_FILE_SIZE_COMBINED=len(audio)):
            self.assertTrue(send()["errors"])
        with patch("utils.vs_audio.MAX_AUDIO_UPLOAD", len(audio) - 1):
            self.assertTrue(send()["errors"])
        handle.assert_not_called()
        with patch("utils.vs_audio.MAX_AUDIO_UPLOAD", len(audio)):
            self.assertEqual(send(), {"uploaded": ["instrument.wav"], "errors": []})
        handle.assert_called_once()

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_r2.enabled", return_value=True)
    def test_r2_publishers_are_isolated_and_permissions_rechecked(self, enabled):
        first = self.create_job(1000).json()
        other = User.objects.create_user("other")
        self.client.force_login(other)
        self.assertFalse(other.has_perm("sounds.add_pack"))
        second = self.create_job(1000).json()
        self.assertEqual(second["state"], "uploading")
        self.assertEqual(self.client.get(self.start).json()["id"], second["id"])
        self.assertEqual(self.client.get(first["url"]).status_code, 404)
        for action in ("part", "resume", "complete", "cancel"):
            self.assertEqual(self.post_json(first["url"], {"action": action}).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(second["url"]).status_code, 403)
        self.assertEqual(self.post_json(second["url"], {"action": "part", "part": 1}).status_code, 403)

    @override_settings(VS_EXPORT_ENABLED=True)
    def test_import_queue_separate_from_exports(self):
        from freesound.celery import schedule_vs_export_cleanup

        for task, args in [(vs_import.run_import, ("job",)), (vs_import.clean_imports, ())]:
            with patch.object(task, "apply_async") as submit:
                vs_import.submit(task, *args)
                submit.assert_called_once_with(args=args, queue="vs_import_queue", retry=False)
        sender = Mock()
        schedule_vs_export_cleanup(sender)
        sender.signature.assert_any_call("sounds.vs_import.clean", queue="vs_import_queue")
        sender.signature.assert_any_call("sounds.vs_exports.clean_exports", queue="vs_export_queue")

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_r2.client")
    def test_admission_requires_import_consumer(self, storage, enabled):
        self.declare.return_value.consumer_count = 0
        for error in [None, OSError(), vs_import.OperationalError()]:
            with self.subTest(error=error):
                self.declare.side_effect = error
                response = self.create_job(1024)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["error"], "queue")
                self.assertFalse(VSImport.objects.exists())
        self.declare.assert_called_with(queue="vs_import_queue", passive=True)
        storage.assert_not_called()

    @patch("sounds.vs_r2.client")
    @patch("sounds.vs_r2.bucket", return_value="test-bucket")
    def test_storage_switch_blocks_remote_operations_but_allows_cancel(self, bucket, storage):
        data = self.create_job(1000).json()
        VSImport.objects.filter(pk=data["id"]).update(source="r2", remote_id="existing")
        self.assertEqual(self.client.get(self.start).json()["error"], "transport")
        for action in ["part", "resume", "complete"]:
            with self.subTest(action=action):
                result = self.post_json(data["url"], {"action": action, "part": 1, "part_hashes": ["0" * 64]})
                self.assertEqual(result.status_code, 409)
                self.assertEqual(result.json()["error"], "transport")
        storage.assert_not_called()
        self.assertEqual(self.post_json(data["url"], {"action": "cancel"}).json()["state"], "canceled")

    @patch("general.tasks.process_before_description.apply_async")
    def test_late_previews_retry_only_undispatched_pending_tracks(self, send):
        job = self.official_pending_job()
        VSImport.objects.filter(pk=job.pk).update(updated=timezone.now() - timedelta(days=8), dispatched=1)
        send.side_effect = [vs_import.OperationalError(), None]
        vs_import.clean_imports()
        job.refresh_from_db()
        self.assertEqual(job.dispatched, 1)
        vs_import.clean_imports()
        vs_import.clean_imports()
        job.refresh_from_db()
        self.assertEqual(job.dispatched, 2)
        self.assertEqual(send.call_count, 2)
        for call in send.call_args_list:
            self.assertEqual(call.kwargs["kwargs"]["audio_file_path"], str(vs_import.destination(job) / "Clique.wav"))
        self.assertEqual(len(vs_import.pending_tracks(job)), 2)

    def test_status_only_offers_tracks_still_awaiting_description(self):
        job = self.official_pending_job()
        self.client.force_login(job.user)
        self.assertEqual(self.client.get(self.start).json()["tracks"], 2)
        first, second = vs_import.pending_tracks(job)
        first.unlink()
        VSImport.objects.create(
            user=job.user,
            filename="Done.zip",
            size=100,
            source="local",
            state="ready",
            cleaned=True,
            tracks=["Moved.wav"],
            expires=timezone.now(),
        )
        remaining = self.client.get(self.start).json()
        self.assertEqual((remaining["id"], remaining["tracks"]), (str(job.pk), 1))
        active = self.create_job(100).json()
        self.assertEqual(self.client.get(self.start).json()["id"], active["id"])
        VSImport.objects.filter(pk=active["id"]).delete()
        second.unlink()
        empty = self.client.get(self.start).json()
        self.assertEqual(empty["state"], "")
        self.assertNotIn("filename", empty)
        self.assertEqual(empty["max_size"], vs_import.MAX_ZIP_BYTES)

    def official_pending_job(self):
        user = User.objects.create_user(vs_import.CATALOG_PUBLISHER)
        job = VSImport.objects.create(
            user=user,
            filename="Tudo é Perda.zip",
            size=100,
            source="local",
            state="ready",
            cleaned=True,
            tracks=["Baixo.wav", "Clique.wav"],
            notes="Referência da gravação",
            expires=timezone.now(),
        )
        folder = vs_import.destination(job)
        folder.mkdir(parents=True)
        for index, name in enumerate(job.tracks, 1):
            with wave.open(str(folder / name), "wb") as file:
                file.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                file.writeframes(bytes([index, 0]) * 8000)
        return job

    @patch.object(Sound, "process_and_analyze")
    def test_admin_describes_the_pending_tracks_as_the_catalog_publisher(self, process):
        job = self.official_pending_job()
        publisher = job.user
        publisher.profile.is_whitelisted = True
        publisher.profile.save(update_fields=["is_whitelisted"])
        site_license = License.objects.create(name=License.VS_SITE_NAME, abbreviation=License.VS_SITE_ABBREVIATION)
        artist = VSArtist.objects.create(name="Felipe Rodrigues")
        review = reverse("accounts-describe-license") + f"?vs_import={job.pk}"
        admin_job = reverse("admin:sounds_vsimport_change", args=[job.pk])
        self.assertContains(self.client.get(admin_job), "Tudo é Perda.zip")
        self.assertContains(self.client.get(admin_job), review)
        license_step = self.client.get(review)["Location"]
        self.assertContains(self.client.get(license_step), "Referência da gravação")
        with override_settings(LANGUAGE_CODE="pt-br"):
            self.assertContains(self.client.get(license_step), License.VS_SITE_NAME)
        with override_settings(LANGUAGE_CODE="en"):
            self.assertContains(self.client.get(license_step), "Authorized use on Free VS Gospel")
        pack_step = self.client.post(license_step, {"license": site_license.pk})["Location"]
        describe_step = self.client.post(
            pack_step,
            {
                "pack-pack": "0",
                "pack-new_pack": "Tudo é Perda",
                "pack-vs_artist": artist.pk,
            },
        )["Location"]
        pack = Pack.objects.get(user=publisher, name="Tudo é Perda — Felipe Rodrigues")
        preview = Path(get_processing_before_describe_sound_folder(str(vs_import.pending_tracks(job)[0])))
        preview.mkdir(parents=True)
        (preview / "info.json").write_text('{"duration": 1, "samplerate": 8000}')
        (preview / "preview.ogg").touch()
        page = self.client.get(describe_step)
        preview_url = page.context["files_data_for_players"][0]["preview_ogg"]
        self.assertEqual(self.client.get(preview_url).status_code, 200)
        self.assertEqual(self.client.get(preview_url.split("?", 1)[0]).status_code, 404)

        data = {}
        for index, name in enumerate(job.tracks):
            data.update(
                {
                    f"{index}-audio_filename": name,
                    f"{index}-description": "Faixa do VS",
                    f"{index}-license": site_license.pk,
                    f"{index}-name": name,
                    f"{index}-bst_category": "m-si",
                    f"{index}-tags": "vs gospel faixa",
                }
            )
        with override_settings(SOUNDS_PER_DESCRIBE_ROUND=3):
            stale = self.client.post(describe_step, {**data, "0-audio_filename": "Outra faixa.wav"})
            self.assertEqual(stale.status_code, 200)
            self.assertEqual(pack.sounds.count(), 0)

            def fail_first_move(source, target):
                if Path(source).name == "Baixo.wav":
                    raise PermissionError("mock file move failure")
                return move(source, target)

            with patch("utils.sound_upload.shutil.move", side_effect=fail_first_move):
                partial = self.client.post(describe_step, data)
            self.assertRedirects(partial, describe_step, fetch_redirect_response=False)
            self.assertFalse(Sound.objects.filter(user=publisher, original_filename="Baixo.wav").exists())
            self.assertEqual(list(pack.sounds.values_list("original_filename", flat=True)), ["Clique.wav"])
            self.assertEqual([path.name for path in vs_import.pending_tracks(job)], ["Baixo.wav"])
            result = self.client.post(describe_step, data)
        self.assertRedirects(result, admin_job, fetch_redirect_response=False)
        self.assertEqual(set(pack.sounds.values_list("user_id", "license_id")), {(publisher.pk, site_license.pk)})
        self.assertEqual(pack.sounds.count(), 2)
        self.assertEqual(pack.vs_artist_id, artist.pk)
        self.assertFalse(vs_import.pending_tracks(job))
        self.assertEqual(process.call_count, 2)

    def test_normal_publisher_cannot_open_admin_review_or_select_the_admin_license(self):
        job = self.official_pending_job()
        site_license = License.objects.create(name=License.VS_SITE_NAME, abbreviation=License.VS_SITE_ABBREVIATION)
        license_step = reverse("accounts-describe-license")
        self.client.force_login(job.user)
        self.assertEqual(self.client.get(license_step, {"vs_import": job.pk}).status_code, 403)
        self.assertNotContains(self.client.get(license_step), License.VS_SITE_NAME)
        response = self.client.post(license_step, {"license": site_license.pk})
        self.assertTrue(response.context["form"].errors)

    @patch("general.tasks.process_before_description.apply_async")
    def test_old_import_keeps_notes_until_its_last_pending_track_leaves(self, send):
        job = self.official_pending_job()
        VSImport.objects.filter(pk=job.pk).update(updated=timezone.now() - timedelta(days=8))
        paths = vs_import.pending_tracks(job)
        paths[0].unlink()
        vs_import.clean_imports()
        job.refresh_from_db()
        self.assertEqual(job.notes, "Referência da gravação")
        paths[1].unlink()
        vs_import.clean_imports()
        self.assertFalse(VSImport.objects.filter(pk=job.pk).exists())

    @patch("sounds.vs_import.submit")
    @patch("general.tasks.process_before_description.apply_async")
    def test_common_account_imports_rar_and_7z_to_pending(self, previews, submit):
        root = Path(self.directory.name)
        native_samples(root)
        for name in ("one.rar", "two.7z"):
            with self.subTest(name=name):
                user = User.objects.create_user("ordinary-" + name, name + "@example.invalid")
                self.client.force_login(user)
                payload = (root / name).read_bytes()
                data = self.post_json(
                    self.start,
                    {
                        "size": len(payload),
                        "filename": name.upper(),
                        "part_hashes": [hashlib.sha256(payload).hexdigest()],
                    },
                ).json()
                part = reverse("vs-import-part", args=[data["id"], 1])
                self.assertEqual(
                    self.client.put(part, payload, content_type="application/octet-stream").status_code, 200
                )
                self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["state"], "queued")
                vs_import.run_import(data["id"])
                job = VSImport.objects.get(pk=data["id"], user=user)
                self.assertEqual((job.state, job.cleaned, job.dispatched), ("ready", True, 2))
                self.assertTrue(vs_import.object_key(job).endswith(Path(name).suffix))
                self.assertFalse(vs_import.work_path(job).exists())
                page = self.client.get(reverse("accounts-manage-sounds", args=["pending_description"]))
                for track in ("1.wav", "2.wav"):
                    self.assertContains(page, track)

    @patch("sounds.vs_import.submit")
    @patch("general.tasks.process_before_description.apply_async")
    def test_local_import_goes_to_pending_description_and_removes_source(self, previews, submit):
        payload, audio = archive()
        data = self.create_job(len(payload), payload).json()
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
        self.assertEqual(job.key_analysis["confidence"], "low")
        self.assertEqual(self.client.get(data["url"]).json()["tone"]["state"], "uncertain")
        self.assertFalse(vs_import.work_path(job).exists())
        with ZipFile(io.BytesIO(payload)) as source:
            for name in job.tracks:
                entry = source.getinfo("Pasta/" + name)
                content = (vs_import.destination(job) / name).read_bytes()
                self.assertEqual((len(content), zlib.crc32(content)), (entry.file_size, entry.CRC))
                self.assertEqual(hashlib.sha256(content).digest(), hashlib.sha256(source.read(entry)).digest())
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
    @patch("general.tasks.process_before_description.apply_async")
    def test_upload_detects_key_and_reuses_only_matching_tracks(self, previews, submit):
        from sounds.vs_tonality import update_pack_key

        payload = io.BytesIO()
        with ZipFile(payload, "w") as archive_file:
            for name, frequencies in [("Piano.wav", [220, 277.18, 329.63]), ("Guia.wav", [261, 392])]:
                stream = io.BytesIO()
                with wave.open(stream, "wb") as output:
                    output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                    time_axis = np.arange(40000) / 8000
                    signal = sum(np.sin(2 * np.pi * time_axis * hz) for hz in frequencies)
                    output.writeframes((signal * 8500).astype("<i2").tobytes())
                archive_file.writestr(name, stream.getvalue())
        body = payload.getvalue()
        job = self.create_job(len(body), body).json()
        url = reverse("vs-import-part", args=[job["id"], 1])
        self.assertEqual(self.client.put(url, body, content_type="application/octet-stream").status_code, 200)
        self.assertEqual(self.post_json(job["url"], {"action": "complete"}).json()["state"], "queued")
        vs_import.run_import(job["id"])
        saved = VSImport.objects.get(pk=job["id"])
        self.assertEqual(saved.key_analysis["key"], "A:maj")
        self.assertEqual(self.client.get(job["url"]).json()["tone"], {"state": "estimated", "key": "A:maj"})
        for analysis, expected in [({"state": "pending"}, "pending"), ({}, "unavailable")]:
            VSImport.objects.filter(pk=saved.pk).update(key_analysis=analysis)
            report = self.client.get(job["url"]).json()
            self.assertEqual(report["state"], "ready")
            self.assertEqual(report["tone"], {"state": expected})
        VSImport.objects.filter(pk=saved.pk).update(key_analysis=saved.key_analysis)
        pack = Pack.objects.create(user=self.user, name="Music")
        paths = dict(enumerate(vs_import.pending_tracks(saved)))
        manifest = {"stems": [{"id": pk, "label": path.stem} for pk, path in paths.items()]}
        with patch("sounds.vs_tonality.chroma") as decode:
            update_pack_key(pack, manifest, paths)
            decode.assert_not_called()
        pack.refresh_from_db()
        self.assertEqual(pack.vs_original_key, "A:maj")
        for stem in manifest["stems"]:
            stem["label"] = "Guia"
        update_pack_key(pack, manifest, paths)
        self.assertEqual(pack.vs_original_key, "")

    @patch("sounds.vs_import.submit")
    def test_renamed_identical_tracks_leave_no_pending_files(self, submit):
        payload, _ = archive(duplicate=True)
        data = self.create_job(len(payload), payload).json()
        part = reverse("vs-import-part", args=[data["id"], 1])
        self.assertEqual(self.client.put(part, payload, content_type="application/octet-stream").status_code, 200)
        self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["state"], "queued")
        vs_import.run_import(data["id"])
        job = VSImport.objects.get(pk=data["id"])
        self.assertEqual((job.state, job.error, job.cleaned, job.dispatched), ("failed", "duplicate", True, 0))
        self.assertFalse(vs_import.destination(job).exists())
        self.assertFalse(vs_import.work_path(job).exists())

    @patch("sounds.vs_import.submit")
    def test_failed_or_expired_import_has_no_pending_files(self, submit):
        payload, _ = archive(names=("Baixo.pdf",))
        data = self.create_job(len(payload), payload).json()
        part = reverse("vs-import-part", args=[data["id"], 1])
        self.client.put(part, payload, content_type="application/octet-stream")
        self.post_json(data["url"], {"action": "complete"})
        vs_import.run_import(data["id"])
        job = VSImport.objects.get(pk=data["id"])
        self.assertEqual((job.state, job.error), ("failed", "entry:pdf"))
        result = self.client.get(data["url"]).json()
        self.assertEqual((result["error"], result["unsupported_extension"]), ("entry", "pdf"))
        self.assertFalse(vs_import.destination(job).exists())
        self.assertFalse(vs_import.work_path(job).exists())
        expired = self.create_job(len(payload)).json()
        VSImport.objects.filter(pk=expired["id"]).update(expires=timezone.now())
        vs_import.clean_imports()
        job = VSImport.objects.get(pk=expired["id"])
        self.assertEqual((job.state, job.cleaned), ("canceled", True))

    def test_limits_and_permissions_are_server_side(self):
        self.assertEqual(self.create_job(2_000_000_001).status_code, 413)
        self.client.logout()
        self.assertEqual(self.create_job(1000).status_code, 403)
        self.client.force_login(self.user)
        for hashes in [None, [], ["bad"], ["0" * 64] * 2]:
            result = self.post_json(self.start, {"size": 10, "filename": "a.zip", "part_hashes": hashes})
            self.assertEqual(result.status_code, 400)
        response = self.create_job(2_000_000_000)
        self.assertEqual(response.status_code, 200)
        url = response.json()["url"]
        other = User.objects.create_superuser("other", "other@example.invalid")
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.post_json(url, {"action": "cancel"}).status_code, 404)
        self.assertEqual(self.post_json(url, {"action": "resume", "part_hashes": ["0" * 64] * 60}).status_code, 404)
        self.client.force_login(User.objects.create_user("customer"))
        self.assertEqual(self.create_job(1000).status_code, 200)

    @patch("sounds.vs_import.submit")
    def test_decompression_error_releases_job_and_quarantine(self, submit):
        payload, _ = archive()
        data = self.create_job(len(payload), payload).json()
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
        _, audio = archive()
        (path / "Baixo.wav").write_bytes(audio)
        vs_import.clean_imports()
        self.assertEqual(query.get().state, "ready")
        self.assertTrue((path / "Baixo.wav").is_file())
        self.assertEqual(query.get().key_analysis["confidence"], "low")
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
            "s3",
            endpoint_url="https://example.invalid",
            region_name="auto",
            aws_access_key_id="fake",
            aws_secret_access_key="fake",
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
        s3.head_object.return_value = {
            "ContentLength": data["size"],
            "Metadata": {"vs-import": data["id"].replace("-", "")},
        }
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

    @patch("sounds.vs_import.PART_BYTES", 4)
    def test_resume_local_handles_gaps_and_legacy_sessions(self):
        data = self.create_job(10, b"abcdefghij").json()
        job = VSImport.objects.get(pk=data["id"])
        body = {"action": "resume", "part_hashes": job.part_hashes}
        for part, payload in [(1, b"abcd"), (3, b"ij")]:
            url = reverse("vs-import-part", args=[job.pk, part])
            self.assertEqual(self.client.put(url, payload, content_type="application/octet-stream").status_code, 200)
        self.assertEqual(self.post_json(data["url"], body).json()["received"], [1, 3])
        self.assertEqual(self.client.put(url, b"xx", content_type="application/octet-stream").status_code, 400)
        VSImport.objects.filter(pk=job.pk).update(part_hashes=None)
        self.assertEqual(self.post_json(data["url"], body).json()["error"], "changed")
        VSImport.objects.filter(pk=job.pk).update(expires=timezone.now())
        self.assertEqual(self.post_json(data["url"], body).json()["state"], "canceled")

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_import_archive.shutil.disk_usage")
    def test_space_at_admission_and_processing(self, volume, enabled):
        volume.return_value.total = 100_000_000_000
        volume.return_value.free = 20_999_999_998
        self.assertEqual(self.create_job(1_999_999_999).status_code, 507)
        self.assertFalse(VSImport.objects.exists())
        volume.return_value.free += 1
        data = self.create_job(1_999_999_999).json()
        VSImport.objects.filter(pk=data["id"]).update(state="queued")
        volume.return_value.free -= 1
        vs_import.run_import(data["id"])
        job = VSImport.objects.get(pk=data["id"])
        self.assertEqual((job.error, job.cleaned), ("disk", True))
        self.assertFalse(vs_import.destination(job).exists())

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_import.submit")
    @patch("sounds.vs_r2.bucket", return_value="test-bucket")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_r2.client")
    def test_resume_ten_parts_and_complete_once(self, storage, enabled, bucket, submit):
        width = vs_import.PART_BYTES
        data = self.create_job(width * 10 + 7).json()
        query = VSImport.objects.filter(pk=data["id"])
        query.update(remote_id="test-upload")
        s3 = storage.return_value
        parts = [{"PartNumber": n, "Size": width, "ETag": str(n)} for n in range(1, 11)]
        s3.list_parts.return_value = {"Parts": parts}
        body = {"action": "resume", "part_hashes": ["0" * 64] * 11}
        changed = {**body, "part_hashes": ["1" * 64] + body["part_hashes"][1:]}
        self.assertEqual(self.post_json(data["url"], changed).json()["error"], "changed")
        s3.list_parts.assert_not_called()
        self.assertEqual(self.post_json(data["url"], body).json()["received"], list(range(1, 11)))
        parts.append({"PartNumber": 11, "Size": 7, "ETag": "last"})
        s3.head_object.return_value = {"ContentLength": data["size"], "Metadata": {"vs-import": query.get().pk.hex}}
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(2):
                self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["state"], "queued")
        s3.complete_multipart_upload.assert_called_once()
        submit.assert_called_once_with(vs_import.run_import, data["id"])

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_import.PART_BYTES", 100)
    @patch("sounds.vs_r2.bucket", return_value="test-bucket")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_r2.client")
    @patch("general.tasks.process_before_description.apply_async")
    def test_remote_integrity_and_cleanup_retry(self, previews, storage, enabled, bucket):
        payload, audio = archive()
        s3 = storage.return_value
        for valid in [False, True]:
            data = self.create_job(len(payload), payload).json()
            query = VSImport.objects.filter(pk=data["id"])
            query.update(remote_id="test-upload", state="queued")
            key = query.get().pk.hex
            s3.get_object.return_value = {
                "ContentLength": len(payload),
                "Metadata": {"vs-import": key},
                "Body": io.BytesIO(payload if valid else payload[:-1] + b"x"),
            }
            s3.delete_object.side_effect = [OSError(), None]
            vs_import.run_import(data["id"])
            self.assertFalse(query.get().cleaned)
            vs_import.clean_imports()
            job = query.get()
            self.assertTrue(job.cleaned)
            s3.delete_object.assert_called_with(Bucket="test-bucket", Key=f"vs-incoming/{key}.zip")
            if valid:
                self.assertEqual(job.state, "ready")
                self.assertEqual((vs_import.destination(job) / "Baixo.wav").read_bytes(), audio)
            else:
                self.assertEqual(job.error, "integrity")
                self.assertFalse(vs_import.destination(job).exists())

    @patch("general.tasks.process_before_description.apply_async")
    def test_windows_credits_survive_database_save(self, previews):
        for text, expected in [("Créditos João".encode("utf-16"), "Créditos João"), (b"A\x00B", "A�B")]:
            with self.subTest(expected=expected):
                payload, _ = archive(note=text)
                data = self.create_job(len(payload), payload).json()
                part = reverse("vs-import-part", args=[data["id"], 1])
                self.assertEqual(
                    self.client.put(part, payload, content_type="application/octet-stream").status_code, 200
                )
                self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["state"], "queued")
                vs_import.run_import(data["id"])
                job = VSImport.objects.get(pk=data["id"])
                self.assertEqual((job.state, job.notes, job.cleaned), ("ready", expected, True))
                self.assertEqual(len(vs_import.pending_tracks(job)), 2)

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_import.submit")
    @patch("sounds.vs_r2.bucket", return_value="test-bucket")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_r2.client")
    def test_completion_timeout_checks_object_before_queueing(self, storage, enabled, bucket, submit):
        data = self.create_job(1000).json()
        jobs = VSImport.objects.filter(pk=data["id"])
        jobs.update(remote_id="upload")
        s3 = storage.return_value
        s3.list_parts.return_value = {"Parts": [{"PartNumber": 1, "Size": 1000, "ETag": "ok"}]}
        s3.complete_multipart_upload.side_effect = ReadTimeoutError(endpoint_url="test")
        s3.head_object.side_effect = [
            ClientError({"Error": {"Code": "404"}}, "HeadObject"),
            {"ContentLength": 1000, "Metadata": {"vs-import": "another"}},
            {"ContentLength": 999, "Metadata": {"vs-import": jobs.get().pk.hex}},
            {"ContentLength": 1000, "Metadata": {"vs-import": jobs.get().pk.hex}},
        ]
        with self.captureOnCommitCallbacks(execute=True):
            for status in [503, 400, 400]:
                self.assertEqual(self.post_json(data["url"], {"action": "complete"}).status_code, status)
                self.assertEqual(jobs.get().state, "uploading")
            for _ in range(2):
                self.assertEqual(self.post_json(data["url"], {"action": "complete"}).json()["state"], "queued")
        submit.assert_called_once_with(vs_import.run_import, data["id"])

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_r2.bucket", return_value="test-bucket")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_r2.client")
    @patch("general.tasks.process_before_description.apply_async")
    def test_remote_read_retry_preserves_source_until_success(self, previews, storage, enabled, bucket):
        payload, _ = archive()
        data = self.create_job(len(payload), payload).json()
        jobs = VSImport.objects.filter(pk=data["id"])
        jobs.update(remote_id="upload", state="queued")
        s3 = storage.return_value
        metadata = {"ContentLength": len(payload), "Metadata": {"vs-import": jobs.get().pk.hex}}
        s3.get_object.side_effect = [
            {**metadata, "Body": StreamingBody(io.BytesIO(payload[:-1]), len(payload))},
            {**metadata, "Body": StreamingBody(io.BytesIO(payload), len(payload))},
        ]
        vs_import.run_import(data["id"])
        job = jobs.get()
        self.assertEqual((job.state, job.attempts, job.cleaned), ("queued", 1, False))
        self.assertFalse(vs_import.destination(job).exists())
        s3.delete_object.assert_not_called()
        with patch("sounds.vs_import.submit") as submit:
            vs_import.clean_imports()
            submit.assert_called_once_with(vs_import.run_import, data["id"])
        vs_import.run_import(data["id"])
        job = jobs.get()
        self.assertEqual((job.state, job.attempts, job.cleaned), ("ready", 2, True))
        self.assertEqual(len(vs_import.pending_tracks(job)), 2)
        s3.delete_object.assert_called_once()

    @override_settings(VS_IMPORT_STORAGE="r2")
    @patch("sounds.vs_r2.bucket", return_value="test-bucket")
    @patch("sounds.vs_r2.enabled", return_value=True)
    @patch("sounds.vs_r2.client")
    def test_remote_retry_budget_and_permanent_error(self, storage, enabled, bucket):
        s3 = storage.return_value
        for status, attempts in [(503, 2), (403, 1)]:
            with self.subTest(status=status):
                data = self.create_job(1000).json()
                jobs = VSImport.objects.filter(pk=data["id"])
                jobs.update(remote_id="upload", state="queued")
                s3.get_object.side_effect = ClientError(
                    {"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject"
                )
                for _ in range(3):
                    vs_import.run_import(data["id"])
                job = jobs.get()
                self.assertEqual((job.state, job.attempts, job.cleaned), ("failed", attempts, True))
                self.assertFalse(vs_import.destination(job).exists())
                s3.delete_object.assert_called_once()
                s3.reset_mock()
