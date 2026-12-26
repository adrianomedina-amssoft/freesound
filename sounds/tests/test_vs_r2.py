import gzip
import hashlib
import json
import os
import zlib
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from botocore.exceptions import ClientError
from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fscollections.models import Collection
from sounds import multitrack, vs_r2
from sounds.models import CollectionPack, Pack, Sound, VSArtist, VSExport, VSExportRequest
from sounds.vs_exports import clean_exports, ffmpeg, render_export, reserve_cache_space
from sounds.vs_original import build_original_archive
from sounds.vs_release import adopt_release, release_files, validate_archive_index, verify_release_objects
from utils.test_helpers import create_user_and_sounds


class AutomaticCoverTests(TestCase):
    def setUp(self):
        self.publisher = get_user_model().objects.create_user("free-vs-gospel", "publisher@example.com")
        self.pack = Pack.objects.create(
            user=self.publisher,
            name="Único — Fernandinho",
            vs_r2_release={"cover": ""},
            vs_artist=VSArtist.objects.create(name="Fernandinho"),
        )

    def test_extreme_cover_dimensions_do_not_replace_existing_artwork(self):
        from PIL import Image

        from sounds.vs_covers import save_cover

        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "1").mkdir()
            previous = root / "1" / "cover.jpg"
            previous.write_bytes(b"previous")
            image = root / "source.png"
            Image.new("RGB", (1, 2048)).save(image)
            with patch("sounds.multitrack.preview_root", return_value=root), self.assertRaises(CommandError):
                save_cover(SimpleNamespace(pk=1, vs_r2_release={}), image)
            self.assertEqual(previous.read_bytes(), b"previous")

    def test_uploaded_cover_keeps_both_edges_on_square_canvas(self):
        from PIL import Image

        from sounds.vs_covers import save_cover

        for width, height in ((320, 160), (160, 320), (320, 320)):
            with self.subTest(shape=(width, height)), TemporaryDirectory() as folder:
                root = Path(folder)
                pack = SimpleNamespace(pk=1, vs_r2_release={})
                (root / "1").mkdir()
                image = Image.new("RGB", (width, height), "white")
                image.paste("red", (0, 0, width // 8, height // 8))
                image.paste("blue", (width * 7 // 8, height * 7 // 8, width, height))
                image.save(root / "source.png")
                with patch("sounds.multitrack.preview_root", return_value=root):
                    save_cover(pack, root / "source.png")
                with Image.open(root / "1" / "cover.jpg") as result:
                    self.assertEqual(result.size, (640, 640))
                    x, y = (160 if width < height else 0), (160 if height < width else 0)
                    self.assertGreater(result.getpixel((x + 16, y + 16))[0], 220)
                    self.assertLess(result.getpixel((x + 16, y + 16))[1], 40)
                    self.assertGreater(result.getpixel((623 - x, 623 - y))[2], 220)
                    self.assertLess(result.getpixel((623 - x, 623 - y))[1], 40)

    def test_applies_approved_r2_cover_and_respects_ownership_change(self):
        from PIL import Image

        from sounds.vs_covers import find_vs_cover

        image = BytesIO()
        Image.new("RGB", (640, 640), "blue").save(image, "JPEG")
        data = image.getvalue()
        key = f"vs-assets/{hashlib.sha256(data).hexdigest()}/cover.jpg"
        catalog = {"1": {"key": key, "source": "approved source", "original": True}}
        track = {"trackId": 1, "trackName": "Único (Live)", "artistName": "Fernandinho"}
        with (
            patch.dict(os.environ, {"FREEVS_APPROVED_COVERS": json.dumps(catalog), "FREEVS_R2_BUCKET": "test"}),
            patch("sounds.vs_r2.enabled", return_value=True),
            patch("sounds.multitrack.manifest_for", return_value={"version": "a" * 32}),
            patch("sounds.vs_r2.client") as storage,
            patch("sounds.vs_covers.requests.get") as search,
        ):
            search.return_value.json.return_value = {"results": [track]}
            storage.return_value.get_object.return_value = {"Body": BytesIO(data)}
            find_vs_cover.run(self.pack.pk)
            self.pack.refresh_from_db()
            self.assertEqual(self.pack.vs_r2_release["cover"], key)
            self.assertEqual(self.pack.vs_r2_release["cover_source"], "approved source")
            storage.return_value.upload_file.assert_not_called()
            find_vs_cover.run(self.pack.pk)
            self.assertEqual(search.call_count, 1)

            self.pack.vs_r2_release = {"cover": ""}
            self.pack.save(update_fields=["vs_r2_release"])
            new_owner = get_user_model().objects.create_user("new-cover-owner")

            def change_owner(*args, **kwargs):
                Pack.objects.filter(pk=self.pack.pk).update(user=new_owner)
                return search.return_value

            search.side_effect = change_owner
            storage.return_value.get_object.return_value = {"Body": BytesIO(data)}
            find_vs_cover.run(self.pack.pk)
            self.pack.refresh_from_db()
            self.assertEqual(self.pack.vs_r2_release["cover"], "")
            self.assertEqual(storage.return_value.put_object.call_count, 1)
        self.assertEqual(find_vs_cover.queue, "async_tasks_queue")

    def test_pack_processing_preserves_new_cover(self):
        Pack.objects.filter(pk=self.pack.pk).update(vs_r2_release={"cover": "new-cover"})
        self.pack.process()
        self.pack.refresh_from_db()
        self.assertEqual(self.pack.vs_r2_release["cover"], "new-cover")

    def test_owner_can_upload_and_remove_cover(self):
        from PIL import Image

        user = get_user_model().objects.create_user("manual-publisher")
        pack = Pack.objects.create(user=user, name="Manual — Artist")
        image = BytesIO()
        Image.new("RGB", (16, 16), "blue").save(image, "PNG")
        url = reverse("pack-edit", args=[user.username, pack.pk])
        self.client.force_login(user)
        with (
            TemporaryDirectory() as directory,
            override_settings(DATA_PATH=directory),
            patch(
                "sounds.multitrack.manifest_for",
                return_value={"version": "a" * 32},
            ),
        ):
            cover = Path(directory) / "multitrack" / str(pack.pk) / "cover.jpg"
            cover.parent.mkdir(parents=True)
            response = self.client.post(
                url,
                {
                    "vs_cover_action": "1",
                    "vs_cover": SimpleUploadedFile("cover.png", image.getvalue()),
                },
            )
            self.assertEqual(response.status_code, 302)
            with Image.open(cover) as saved:
                self.assertEqual(saved.size, (640, 640))
            response = self.client.post(url, {"vs_cover_action": "1", "vs_cover_remove": "1"})
            self.assertEqual(response.status_code, 302)
            self.assertFalse(cover.exists())

    def test_other_publishers_never_query(self):
        from sounds.vs_covers import find_vs_cover

        admin = get_user_model().objects.create_superuser("cover-admin", "admin@example.com", "unused")
        pack = Pack.objects.create(user=admin, name="Único — Fernandinho")
        with patch("sounds.vs_covers.requests.get") as search:
            find_vs_cover.run(pack.pk)
        search.assert_not_called()

    def test_ambiguous_versions_require_an_approved_original(self):
        from sounds.vs_covers import approved_match

        tracks = [
            {"trackId": 1, "trackName": "Único (Live)", "artistName": "Fernandinho"},
            {"trackId": 2, "trackName": "Único (Ao Vivo no Mineirão)", "artistName": "Fernandinho"},
        ]
        cover = {"key": "approved-cover", "source": "artist"}
        self.assertIsNone(approved_match("Unico", "Fernandinho", tracks, {"1": cover}))
        self.assertIsNone(approved_match("Unico", "Fernandinho", tracks[:1], {"1": cover}))
        self.assertEqual(approved_match("Unico (Live)", "Fernandinho", tracks, {"1": cover}), cover)
        original = {**cover, "original": True}
        self.assertEqual(approved_match("Unico", "Fernandinho", tracks, {"1": original}), original)


class R2MediaTests(SimpleTestCase):
    def test_changed_track_cannot_be_served_from_a_previous_zip(self):
        from django.http import Http404

        track = {"id": 9, "md5": "old", "crc": "old", "size": 10, "original": "a.wav", "sha256": "old"}
        pack = SimpleNamespace(vs_r2_release={"archive": "a.zip", "archive_index": {"a.wav": 50}, "tracks": [track]})
        sound = SimpleNamespace(pk=9, pack_id=1, pack=pack, md5="new", crc="new", filesize=12)
        with self.assertRaises(Http404):
            vs_r2.track_key(sound)

    @patch("sounds.vs_r2.object_metadata")
    def test_head_checks_indexed_file_exists(self, metadata):
        source = vs_r2.StoredTrack("original.zip", 40, 200, "abcdef")
        request = self.factory.head("/track", HTTP_RANGE="bytes=10-19")
        for size, expected in ((None, 404), (120, 502), (350, 200)):
            with self.subTest(size=size):
                metadata.return_value = {"ContentLength": size} if size else None
                response = vs_r2.object_response(request, source, "audio/wav")
                self.assertEqual(response.status_code, expected)
                if expected == 200:
                    self.assertNotIn("Content-Range", response)
                    self.assertEqual(response["Content-Length"], "200")

    def test_zip_index_boundaries_and_legacy_key(self):
        release = {"prefix": "vs-staging/test", "tracks": [{"original": n, "size": 128} for n in ("a", "b")]}
        self.assertEqual(vs_r2.track_source(release, release["tracks"][0]), "vs-staging/test/a")
        validate_archive_index({**release, "archive_index": {"a": 35, "b": 200}}, 400)
        for index in ({"a": 35, "b": 52}, {"a": 35, "b": 300}, {"a": 35}, {"a": 35, "b": False}):
            with self.subTest(index=index), self.assertRaises(CommandError):
                validate_archive_index({**release, "archive_index": index}, 400)

    def setUp(self):
        self.factory = RequestFactory()
        self.metadata = {"ContentLength": 100, "ETag": '"current"'}

    @patch("accounts.views.copy_uploaded_file_to_mirror_locations")
    @patch("accounts.views.tasks.process_before_description.delay")
    @patch("sounds.vs_r2.upload_file")
    @override_settings(ALLOWED_AUDIOFILE_EXTENSIONS=["mp3"])
    def test_upload_stays_on_local_disk_until_catalog_publication(self, store, process, mirror):
        from accounts.views import handle_uploaded_file

        with TemporaryDirectory() as directory, override_settings(UPLOADS_PATH=directory):
            path = Path(directory) / "42" / "test.mp3"
            self.assertTrue(handle_uploaded_file(42, SimpleUploadedFile("test.mp3", b"test audio")))
            self.assertEqual(path.read_bytes(), b"test audio")
            store.assert_not_called()
            process.assert_called_with(audio_file_path=str(path))

    @patch.dict(os.environ, {"FREEVS_R2_BUCKET": "catalog", "FREEVS_R2_ACCELERATE": "1"})
    @patch("sounds.vs_r2.client")
    def test_accelerated_unsatisfiable_range_is_rejected_before_signing(self, client):
        client.return_value.head_object.return_value = self.metadata
        request = self.factory.get("/", HTTP_RANGE="bytes=100-")
        response = vs_r2.object_response(request, "original.zip", "application/zip", disposition="attachment")
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response.headers["Content-Range"], "bytes */100")
        self.assertEqual(response["Cache-Control"], "private, no-store")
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
        self.assertEqual(
            vs_r2.requested_range(self.factory.get("/", HTTP_RANGE="bytes=-10"), self.metadata), "bytes=90-99"
        )

    @patch("sounds.vs_r2.client")
    def test_replaced_original_is_read_from_local_processing_file(self, client):
        with TemporaryDirectory() as work:
            path = Path(work) / "original.mp3"
            content = b"new audio"
            path.write_bytes(content)
            sound = SimpleNamespace(
                md5="stable", crc=f"{zlib.crc32(content):08x}", filesize=len(content), locations=lambda _: str(path)
            )
            pack = SimpleNamespace(
                vs_r2_release={
                    "tracks": [{"id": 1, "md5": "stable", "crc": "old", "size": 50}],
                }
            )
            with vs_r2.original_paths(pack, {1: sound}) as paths:
                self.assertEqual(paths[1], path)
            client.assert_not_called()
            path.write_bytes(b"older audio")
            with self.assertRaisesRegex(ValueError, "differs from"):
                with vs_r2.original_paths(pack, {1: sound}):
                    pass

    @patch("sounds.vs_r2.object_metadata")
    def test_release_with_missing_chunk_cannot_be_activated(self, head):
        names = (
            "preview/manifest.json",
            "original.zip",
            "preview/mix.mp3",
            "preview/wave.png",
            "preview/spectrum.jpg",
            "originals/01.mp3",
            "preview/5/0.flac",
        )
        inventory = {name: {"sha256": "a" * 64, "size": 100} for name in names}
        head.side_effect = lambda key: (
            None if key.endswith(".flac") else {"Metadata": {"sha256": "a" * 64}, "ContentLength": 100}
        )
        release = {
            "prefix": "vs-staging/release",
            "cover": "",
            "manifest": {"chunks": 1},
            "tracks": [{"source_id": 5, "original": "originals/01.mp3", "sha256": "a" * 64, "size": 100}],
        }
        with self.assertRaisesRegex(CommandError, "preview/5/0.flac"):
            verify_release_objects(release, inventory)


@override_settings(ROOT_URLCONF="deployment_urls")
class R2PreviewRefreshTests(TestCase):
    fixtures = ["licenses"]

    def setUp(self):
        _, packs, sounds = create_user_and_sounds(
            num_sounds=1,
            num_packs=1,
            type="mp3",
            processing_state="OK",
            moderation_state="OK",
        )
        self.pack = packs[0]
        self.sound = sounds[0]
        self.pack.vs_r2_release = {
            "prefix": "release",
            "manifest": {
                "version": "a" * 32,
                "duration": 8,
                "seconds": 8,
                "gain": 1,
                "chunks": 1,
                "stems": [{"id": self.sound.pk, "label": "Baixo"}],
            },
            "tracks": [
                {
                    "id": self.sound.pk,
                    "md5": self.sound.md5,
                    "crc": self.sound.crc,
                    "size": self.sound.filesize,
                }
            ],
        }
        self.pack.save(update_fields=["vs_r2_release"])

    def test_canvas_invalidates_replaced_mix_and_rejects_damaged_files(self):
        release = self.pack.vs_r2_release
        release["tracks"][0]["sha256"] = "e" * 64
        self.pack.save(update_fields=["vs_r2_release"])
        manifest = release["manifest"]
        with TemporaryDirectory() as root, self.settings(DATA_PATH=root):
            base = multitrack.wave_directory(self.pack, manifest)
            base.mkdir(parents=True)
            data = b"test"
            name = hashlib.sha256(data).hexdigest() + ".wave"
            (base / name).write_bytes(data)
            index = {"sources": multitrack.wave_sources(self.pack, manifest), "main": name, "stems": "a" * 64 + ".wave"}
            (base / "waves.json").write_text(json.dumps(index))
            url = multitrack.vs_cards([self.pack])[0]["waves"]["main"]
            self.assertEqual(self.client.get(url).content, data)
            collection = Collection.objects.create(user=self.pack.user, name="Canvas", public=True)
            CollectionPack.objects.create(collection=collection, pack=self.pack)
            self.assertContains(self.client.get(collection.get_absolute_url()), f'data-vs-wave="{url}"')
            (base / name).write_bytes(b"damaged")
            self.assertEqual(self.client.get(url).status_code, 404)
            release["assets"] = {"mix.mp3": "new-mix"}
            self.assertEqual(multitrack.local_waves(self.pack, manifest), {})

    def test_local_canvas_stays_out_of_r2_and_expires_after_mix_rebuild(self):
        manifest = self.pack.vs_r2_release["manifest"]
        self.pack.vs_r2_release = {}
        with TemporaryDirectory() as root, self.settings(DATA_PATH=root):
            output = multitrack.preview_root() / str(self.pack.pk) / manifest["version"]
            output.mkdir(parents=True)
            mix = output / "mix.mp3"
            mix.write_bytes(b"first")
            before = multitrack.wave_sources(self.pack, manifest)
            mix.write_bytes(b"second")
            self.assertNotEqual(before, multitrack.wave_sources(self.pack, manifest))
            self.assertFalse(multitrack.wave_directory(self.pack, manifest).is_relative_to(output))
            for name in ("waves.json", "old.wave", "wave.png"):
                (output / name).touch()
            files = release_files({"stems": []}, output, output.parent / "manifest.json", {}, None, None)
            self.assertEqual(set(files), {"preview/manifest.json", "preview/mix.mp3"})

    @patch("sounds.vs_r2.original_paths", side_effect=FileNotFoundError)
    @patch("sounds.management.commands.build_vs_preview.Command.build_remote")
    def test_displays_only_preserves_release_without_originals(self, build_remote, original_paths):
        with self.assertRaises(FileNotFoundError):
            call_command("build_vs_preview", self.pack.pk, displays_only=True)
        original_paths.assert_called_once()
        build_remote.assert_not_called()

    @patch("sounds.vs_r2.original_paths", side_effect=FileNotFoundError)
    def test_mix_only_requires_full_refresh_when_an_original_changes(self, original_paths):
        self.sound.filesize += 2
        self.sound.save(update_fields=["filesize"])
        with self.assertRaisesRegex(CommandError, "Rebuild the full preview"):
            call_command("build_vs_preview", self.pack.pk, mix_only=True)
        with self.assertRaisesRegex(CommandError, "Rebuild the full preview"):
            call_command("build_vs_waves", self.pack.pk)
        original_paths.assert_not_called()


@override_settings(ROOT_URLCONF="deployment_urls")
class R2PublicationTests(TestCase):
    fixtures = ["licenses"]

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(DATA_PATH=directory, SOUNDS_PATH=directory, DISPLAYS_PATH=directory))
        self.enterContext(patch.dict(os.environ, {"FREEVS_R2_ENABLED": "1", "FREEVS_R2_BUCKET": "catalog"}))
        self.enterContext(patch("sounds.vs_r2.client", return_value=self))
        self.objects = {}
        self.uploads = []
        self.fail_zip = False
        self.modified = timezone.now().replace(microsecond=0)
        _, (self.pack,), (self.sound,) = create_user_and_sounds(
            num_packs=1,
            type="wav",
            processing_state="OK",
            moderation_state="OK",
        )
        self.path = Path(self.sound.locations("path"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.write_original(440)

    def write_original(self, frequency, duration=1.3):
        ffmpeg("-y", "-f", "lavfi", "-i", f"sine=f={frequency}:d={duration}:r=44100", self.path)
        data = self.path.read_bytes()
        self.sound.filesize = len(data)
        self.sound.crc = f"{zlib.crc32(data):08x}"
        self.sound.save(update_fields=["filesize", "crc"])

    def head_object(self, *, Key, **kwargs):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        data, metadata = self.objects[Key]
        return {
            "ContentLength": len(data),
            "Metadata": metadata,
            "LastModified": self.modified,
            "ETag": f'"{hashlib.sha256(data).hexdigest()}"',
        }

    def put_object(self, *, Key, Body, **kwargs):
        self.objects[Key] = (Body, {})

    def upload_file(self, filename, bucket, key, *, ExtraArgs):
        if self.fail_zip and key.endswith("/original.zip"):
            raise OSError("interrupted R2 upload")
        self.uploads.append(key)
        self.objects[key] = (Path(filename).read_bytes(), ExtraArgs["Metadata"])

    def get_object(self, *, Key, Range=None, **kwargs):
        metadata = self.head_object(Key=Key)
        data = self.objects[Key][0]
        result = {}
        if Range:
            start, end = map(int, Range.removeprefix("bytes=").split("-"))
            result["ContentRange"] = f"bytes {start}-{end}/{len(data)}"
            data = data[start : end + 1]
        return {**metadata, **result, "Body": BytesIO(data), "ContentLength": len(data)}

    def download_file(self, bucket, key, filename):
        Path(filename).write_bytes(self.objects[key][0])

    def test_stored_zip_only_and_relative_ranges(self):
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        release = self.pack.vs_r2_release
        self.assertTrue(release["archive_index"])
        self.assertFalse(any(k.startswith("vs-originals/") or "/originals/" in k for k in self.uploads))
        source = vs_r2.track_source(release, release["tracks"][0])
        expected = self.path.read_bytes()
        self.path.unlink()
        with vs_r2.original_paths(self.pack, {self.sound.pk: self.sound}) as paths:
            self.assertEqual(paths[self.sound.pk].read_bytes(), expected)
        request = RequestFactory().get("/track", HTTP_RANGE="bytes=1-21")
        response = vs_r2.object_response(request, source, "audio/wav")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], f"bytes 1-21/{len(expected)}")
        self.assertEqual(b"".join(response.streaming_content), expected[1:22])

    def test_sync_upgrades_an_existing_release_without_rebuilding_audio(self):
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        original = self.pack.vs_r2_release
        expected = original.pop("assets")
        self.pack.save(update_fields=["vs_r2_release"])
        with self.assertRaisesRegex(CommandError, "build_vs_waves"):
            call_command("stage_vs_r2", self.pack.pk, sync_displays=True)
        self.assertEqual(Pack.objects.get(pk=self.pack.pk).vs_r2_release, original)
        call_command("build_vs_waves", self.pack.pk)
        previous = list(self.uploads)
        call_command("stage_vs_r2", self.pack.pk, sync_displays=True)
        self.pack.refresh_from_db()
        active = self.pack.vs_r2_release
        self.assertEqual(self.uploads, previous)
        self.assertEqual(active["assets"], expected)
        self.assertEqual(active["manifest"], original["manifest"])
        self.assertEqual(active["archive"], original["archive"])

    def test_canvas_is_published_with_preview_and_preserved_on_mix_refresh(self):
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        release = self.pack.vs_r2_release
        urls = multitrack.wave_urls(self.pack, release["manifest"])
        self.assertIn("wave.png", release["assets"])
        self.assertEqual(set(urls), {"main", "stems", "meter"})
        for role, url in urls.items():
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Encoding"], "gzip")
            self.assertIn("public", response["Cache-Control"])
            raw = gzip.decompress(b"".join(response.streaming_content))
            if role == "meter":
                self.assertEqual(raw[:4], b"VM01")
                self.assertEqual(len(raw), 16388)
                continue
            self.assertEqual(raw[:4], b"VS01")
            self.assertEqual(len(raw), 6 + (4096 if role == "main" else 2048))
        call_command("build_vs_preview", self.pack.pk, mix_only=True)
        self.pack.refresh_from_db()
        self.assertEqual(release["assets"]["stems.wave"], self.pack.vs_r2_release["assets"]["stems.wave"])

    def test_only_current_public_media_revision_is_cacheable(self):
        from PIL import Image

        from sounds.vs_release import activate_release

        call_command("build_vs_preview", self.pack.pk)
        cover = self.path.parent / "cover.png"
        Image.new("RGB", (80, 80), "red").save(cover)
        call_command("set_vs_cover", self.pack.pk, image=cover)
        self.pack.refresh_from_db()
        url = reverse("vs-detail", args=[self.pack.pk, "pack"])
        page = self.client.get(url, follow=True)
        card = page.context["mix_card"]
        manifest = page.context["multitrack"]
        segment = f"{manifest['base']}{self.sound.pk}/0/?v={manifest['preview_revision']}"
        for asset in (
            card["cover"],
            card["wave"],
            card["waves"]["meter"],
            card["mix"],
            manifest["stems"][0]["wave"],
            segment,
        ):
            with self.subTest(url=asset):
                response = self.client.head(asset)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Cache-Control"], "public, max-age=300, s-maxage=900")

        self.assertNotIn("public", page.get("Cache-Control", ""))
        response = self.client.get(card["mix"], HTTP_RANGE="bytes=1-6")
        self.assertEqual(response.status_code, 206)
        self.assertTrue(response["Content-Range"].startswith("bytes 1-6/"))
        self.assertEqual(len(b"".join(response.streaming_content)), 6)
        self.assertIn("public", response["Cache-Control"])
        response = self.client.get(card["mix"], HTTP_RANGE="bytes=999999999-")
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response["Cache-Control"], "private, no-store")

        Image.new("RGB", (80, 80), "blue").save(cover)
        call_command("set_vs_cover", self.pack.pk, image=cover)
        self.pack.refresh_from_db()
        mix_data = b"new rendered preview"
        digest = hashlib.sha256(mix_data).hexdigest()
        mix_key = f"vs-assets/{digest}/mix.ogg"
        self.objects[mix_key] = (mix_data, {"sha256": digest})
        activate_release(
            self.pack, {**self.pack.vs_r2_release, "assets": {**self.pack.vs_r2_release["assets"], "mix.ogg": mix_key}}
        )

        updated = self.client.get(url, follow=True).context["mix_card"]
        for asset in ("cover", "mix"):
            self.assertNotEqual(updated[asset], card[asset])
            self.assertIn("public", self.client.head(updated[asset])["Cache-Control"])
            self.assertEqual(self.client.head(card[asset])["Cache-Control"], "private, no-store")
        self.assertEqual(self.client.head(card["wave"].split("?")[0])["Cache-Control"], "private, no-store")
        self.assertEqual(self.client.head(card["wave"] + "&extra=1")["Cache-Control"], "private, no-store")

        self.pack.is_deleted = True
        self.pack.save(update_fields=["is_deleted"])
        hidden = self.client.head(updated["cover"])
        self.assertEqual(hidden.status_code, 404)
        self.assertNotIn("public", hidden.get("Cache-Control", ""))

    def test_versioned_media_revalidates_before_reading_the_object(self):
        call_command("build_vs_preview", self.pack.pk)
        page = self.client.get(reverse("vs-detail", args=[self.pack.pk, "pack"]), follow=True)
        url = page.context["mix_card"]["mix"]
        head = self.client.head(url)
        etag = head["ETag"]
        modified = head["Last-Modified"]
        with patch.object(self, "get_object", wraps=self.get_object) as read:
            for method, headers in (
                (self.client.get, {"HTTP_IF_NONE_MATCH": f"W/{etag}", "HTTP_RANGE": "bytes=0-5"}),
                (self.client.get, {"HTTP_IF_MODIFIED_SINCE": modified}),
                (self.client.head, {"HTTP_IF_NONE_MATCH": etag}),
            ):
                with self.subTest(headers=headers):
                    response = method(url, **headers)
                    self.assertEqual(response.status_code, 304)
                    self.assertEqual(response.content, b"")
                    self.assertEqual(response["ETag"], etag)
                    self.assertEqual(response["Last-Modified"], modified)
                    self.assertEqual(response["Cache-Control"], "public, max-age=300, s-maxage=900")
                    self.assertNotIn("Content-Range", response)
            read.assert_not_called()

        response = self.client.get(
            url, HTTP_IF_NONE_MATCH='"old"', HTTP_IF_MODIFIED_SINCE=modified, HTTP_RANGE="bytes=0-5"
        )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(len(b"".join(response.streaming_content)), 6)

        response = self.client.head(url.split("?")[0], HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")

        release = Pack.objects.get(pk=self.pack.pk).vs_r2_release
        archive_key = release.get("archive", f"{release['prefix']}/original.zip")
        archive_etag = self.head_object(Key=archive_key)["ETag"]
        request = RequestFactory().head("/download", HTTP_IF_NONE_MATCH=archive_etag)
        response = vs_r2.object_response(request, archive_key, "application/zip", disposition="attachment")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_rebuild_with_shorter_segments_keeps_archive_and_adoptable_cover(self):
        from PIL import Image

        from sounds.multitrack import preview_root

        self.write_original(440, duration=5.2)
        cover = preview_root() / str(self.pack.pk) / "cover.jpg"
        cover.parent.mkdir(parents=True)
        Image.new("RGB", (80, 80), "red").save(cover)
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        initial = self.pack.vs_r2_release
        initial_archive = initial.get("archive", f"{initial['prefix']}/original.zip")
        self.assertEqual(initial["manifest"]["chunks"], 1)

        with patch(
            "sounds.management.commands.build_vs_preview.build_original_archive", wraps=build_original_archive
        ) as build:
            call_command("build_vs_preview", self.pack.pk, segment_seconds=4)
        self.pack.refresh_from_db()
        rebuilt = self.pack.vs_r2_release
        self.assertNotEqual(initial["prefix"], rebuilt["prefix"])
        self.assertEqual((rebuilt["manifest"]["seconds"], rebuilt["manifest"]["chunks"]), (4, 2))
        with self.subTest("ZIP reused"):
            build.assert_not_called()
            self.assertEqual(rebuilt.get("archive"), initial_archive)
            self.assertEqual(self.uploads.count(initial_archive), 1)
        with self.subTest("Release can be adopted"):
            adopted = adopt_release(rebuilt["reference"], {self.sound.pk: self.sound})
            self.assertEqual(self.objects[adopted["cover"]][0], cover.read_bytes())

        del self.objects[initial_archive]
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        self.assertEqual(self.pack.vs_r2_release["reference"], rebuilt["reference"])
        self.assertIn(initial_archive, self.objects)

    def test_interrupted_publication_reuses_objects_and_remote_displays(self):
        self.fail_zip = True
        with self.assertRaisesRegex(OSError, "interrupted"):
            call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        self.assertFalse(self.pack.vs_r2_release)
        staged = [key for key in self.uploads if key.startswith("vs-staging/")]
        self.assertTrue(staged)

        self.fail_zip = False
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        active = self.pack.vs_r2_release
        self.assertTrue(all(key.startswith(active["prefix"] + "/") for key in staged))
        self.assertTrue(all(self.uploads.count(key) == 1 for key in staged))
        displays = active["track_displays"][str(self.sound.pk)]
        self.assertEqual(set(displays), {"wave.png"})
        self.path.unlink()
        call_command("stage_vs_r2", self.pack.pk, sync_displays=True)
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        self.assertEqual(self.pack.vs_r2_release["prefix"], active["prefix"])
        self.assertEqual(self.pack.vs_r2_release["track_displays"][str(self.sound.pk)], displays)

        self.write_original(780)
        with self.assertRaisesRegex(CommandError, "Rebuild the full preview"):
            call_command("stage_vs_r2", self.pack.pk, sync_displays=True)
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        self.assertNotEqual(self.pack.vs_r2_release["track_displays"][str(self.sound.pk)], displays)

    def prepare_adoption(self, *, cover=None):
        source_site = Site.objects.get_current()
        source_site.domain = "dev.example.com"
        source_site.save()
        call_command("build_vs_preview", self.pack.pk)
        if cover:
            call_command("set_vs_cover", self.pack.pk, image=cover)
        self.pack.refresh_from_db()
        source = self.pack.vs_r2_release
        Sound.objects.filter(pk=self.sound.pk).update(md5="different")
        _, (target,), (track,) = create_user_and_sounds(
            username="publisher",
            num_packs=1,
            type="wav",
            processing_state="OK",
            moderation_state="OK",
        )
        Sound.objects.filter(pk=track.pk).update(md5=self.sound.md5, crc=self.sound.crc, filesize=self.sound.filesize)
        source_site.domain = "production.example.com"
        source_site.save()
        Site.objects.clear_cache()
        self.addCleanup(Site.objects.clear_cache)
        return source, target, track

    def test_canvas_migration_rejects_incomplete_or_swapped_roles(self):
        call_command("build_vs_preview", self.pack.pk)
        self.pack.refresh_from_db()
        release = self.pack.vs_r2_release
        inventory = json.loads(self.objects[release["prefix"] + "/inventory.json"][0])
        main = release["assets"]["main.wave"]
        stems = release["assets"]["stems.wave"]
        for assets in ({"main.wave": main}, {"main.wave": stems, "stems.wave": main}):
            with self.assertRaisesRegex(CommandError, "Canvas"):
                verify_release_objects(
                    {**release, "assets": {"wave.png": release["assets"]["wave.png"], **assets}}, inventory
                )
        verify_release_objects({**release, "assets": {"wave.png": release["assets"]["wave.png"]}}, inventory)
        del self.objects[stems]
        with self.assertRaisesRegex(CommandError, "build_vs_waves"):
            call_command("stage_vs_r2", self.pack.pk, sync_displays=True)

    def test_adoption_uses_destination_filenames_and_reuses_index(self):
        original = self.path.read_bytes()
        source, target, track = self.prepare_adoption()

        call_command("stage_vs_r2", target.pk, adopt=source["reference"])
        target.refresh_from_db()
        active = target.vs_r2_release
        self.assertEqual(active["prefix"], source["prefix"])
        self.assertEqual(active["manifest"]["stems"][0]["id"], track.pk)
        self.assertEqual(target.vs_key_analysis, source["key_analysis"])
        for name in ("main.wave", "stems.wave"):
            self.assertEqual(active["assets"][name], source["assets"][name])
        self.assertEqual(active["track_displays"][str(track.pk)], source["track_displays"][str(self.sound.pk)])
        with ZipFile(BytesIO(self.objects[active["archive"]][0])) as archive:
            (entry,) = archive.namelist()
            self.assertTrue(entry.endswith(" - publisher.wav"))
            self.assertEqual(archive.read(entry), original)

        with patch("sounds.vs_r2.original_paths", side_effect=AssertionError("archive should be reused")):
            call_command("stage_vs_r2", target.pk, adopt=active["reference"])
            call_command("stage_vs_r2", target.pk, adopt=source["reference"])
            call_command("build_vs_original", target.pk)
        target.refresh_from_db()
        track.refresh_from_db()
        self.assertEqual(target.vs_r2_release["archive_index"], active["archive_index"])
        with vs_r2.original_paths(target, {track.pk: track}) as paths:
            self.assertEqual(paths[track.pk].read_bytes(), original)
        self.assertEqual(target.vs_r2_release["archive"], active["archive"])

        del self.objects[active["archive"]]
        call_command("stage_vs_r2", target.pk, adopt=source["reference"])
        target.refresh_from_db()
        self.assertEqual(target.vs_r2_release["archive"], active["archive"])
        self.assertIn(active["archive"], self.objects)

    def test_adoption_preserves_destination_cover_choice(self):
        from PIL import Image

        source_cover = self.path.parent / "source.png"
        destination_cover = self.path.parent / "destination.png"
        Image.new("RGB", (80, 80), "red").save(source_cover)
        Image.new("RGB", (80, 80), "blue").save(destination_cover)
        source, target, _ = self.prepare_adoption(cover=source_cover)

        call_command("stage_vs_r2", target.pk, adopt=source["reference"])
        target.refresh_from_db()
        self.assertEqual(target.vs_r2_release["cover"], source["cover"])

        call_command("set_vs_cover", target.pk, image=destination_cover)
        target.refresh_from_db()
        chosen = target.vs_r2_release["cover"]
        self.assertNotEqual(chosen, source["cover"])
        call_command("stage_vs_r2", target.pk, adopt=source["reference"])
        target.refresh_from_db()
        self.assertEqual(target.vs_r2_release["cover"], chosen)

        call_command("set_vs_cover", target.pk, remove=True)
        call_command("stage_vs_r2", target.pk, adopt=source["reference"])
        target.refresh_from_db()
        self.assertFalse(target.vs_r2_release["cover"])
        self.assertTrue(target.vs_r2_release["cover_disabled"])


@override_settings(VS_EXPORT_ENABLED=True, ROOT_URLCONF="deployment_urls")
class R2ExportRecoveryTests(TestCase):
    @override_settings(VS_EXPORT_MIN_FREE_PERCENT=15)
    def test_export_checks_r2_copy_size_before_staging_originals(self):
        user = get_user_model().objects.create_user("large-export-review")
        pack = Pack.objects.create(
            user=user,
            name="Large R2 export",
            vs_r2_release={
                "tracks": [
                    {"id": 1, "size": 120, "md5": "same", "crc": "same"},
                    {"id": 2, "size": 100, "md5": "replaced", "crc": "old"},
                ]
            },
        )
        job = VSExport.objects.create(pack=pack, key="d" * 64, semitones=-2, state="queued")
        unchanged = SimpleNamespace(filesize=120, md5="same", crc="same")
        replaced = SimpleNamespace(filesize=100, md5="replaced", crc="new")
        with (
            TemporaryDirectory() as work,
            patch("sounds.vs_exports.export_root", return_value=Path(work)),
            patch("sounds.vs_exports.clean_exports"),
            patch("sounds.vs_exports.source_snapshot", return_value=(job.key, {}, {1: unchanged, 2: replaced}, {})),
            patch("sounds.vs_r2.original_paths") as paths,
            patch("sounds.vs_exports.build_export") as build,
            patch("sounds.vs_exports.shutil.disk_usage") as usage,
        ):
            usage.return_value = SimpleNamespace(total=1000, free=269)
            render_export.run(job.pk)
            job.refresh_from_db()
            self.assertEqual(job.state, "cache_full")
            paths.assert_not_called()

            VSExport.objects.filter(pk=job.pk).update(state="queued")
            usage.return_value = SimpleNamespace(total=1000, free=270)
            render_export.run(job.pk)
            paths.assert_called_once()
            build.assert_called_once()

    @patch("sounds.vs_exports.render_export.apply_async")
    @patch("sounds.vs_r2.object_metadata", return_value=None)
    @patch("sounds.vs_exports.new_download_blocked", return_value=False)
    @patch("sounds.vs_exports.source_snapshot")
    def test_missing_ready_archive_can_be_generated_again(self, snapshot, blocked, head, enqueue):
        user = get_user_model().objects.create_user("r2-cache-review")
        pack = Pack.objects.create(user=user, name="R2 cache review")
        job = VSExport.objects.create(
            pack=pack, key="a" * 64, semitones=-2, state="ready", r2_key="vs-exports/local/missing.zip"
        )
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
        job = VSExport.objects.create(
            pack=pack, key="b" * 64, semitones=-2, state="ready", r2_key="vs-exports/local/valid.zip"
        )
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
        job = VSExport.objects.create(
            pack=pack, key="c" * 64, semitones=-2, state="failed", r2_key="vs-exports/local/partial.zip"
        )
        VSExport.objects.filter(pk=job.pk).update(updated=timezone.now() - timedelta(days=2))
        with TemporaryDirectory() as work, patch("sounds.vs_exports.export_root", return_value=Path(work)):
            clean_exports()
        self.assertFalse(VSExport.objects.filter(pk=job.pk).exists())
        client.return_value.delete_object.assert_called_once_with(Bucket="catalog", Key="vs-exports/local/partial.zip")
