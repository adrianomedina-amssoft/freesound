from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from sounds.models import Pack, Sound, VSArtist, VSExport, VSExportRequest
from sounds.multitrack import detail_url
from utils.test_helpers import create_user_and_sounds


@override_settings(ROOT_URLCONF="deployment_urls", VS_EXPORT_ENABLED=False)
class VSArtistTests(TestCase):
    fixtures = ["licenses"]

    def setUp(self):
        self.publisher = get_user_model().objects.create_user("publisher", "publisher@example.com")
        self.artist = VSArtist.objects.create(name="Fernandinho")

    def visible_pack(self, name, artist=None):
        _, (pack,), (sound,) = create_user_and_sounds(
            user=self.publisher,
            num_packs=1,
            processing_state="OK",
            moderation_state="OK",
        )
        pack.name, pack.vs_artist = name, artist
        pack.vs_r2_release = {
            "cover": "",
            "manifest": {
                "version": "a" * 32,
                "duration": 8,
                "seconds": 8,
                "gain": 1,
                "chunks": 1,
                "stems": [{"id": sound.pk, "label": "Baixo"}],
            },
        }
        pack.save(update_fields=["name", "vs_artist", "vs_r2_release"])
        return pack

    def test_retired_search_links(self):
        from fscollections.models import Collection

        pack = self.visible_pack('Único "Ao Vivo" — Fernandinho', self.artist)
        legacy_pack = quote(f'"{pack.pk}_Único \\"Ao Vivo\\" — Fernandinho"')
        public = Collection.objects.create(user=self.publisher, name="VS", public=True)
        private = Collection.objects.create(user=self.publisher, name="Private")
        for path, expected in [
            ("/browse/", "/"),
            ("/browse/packs/", "/"),
            ("/search/", "/"),
            ("/search/?s=Date+added+(newest+first)&g=1", "/"),
            ("/search/?q=%C3%9Anico+VS&g=1&next=https://example.org", "/?q=%C3%9Anico+VS"),
            ("/search/?f=username:%22publisher%22", "/people/publisher/"),
            ("/search/?f=tag:piano", "/"),
            (f"/search/?f=pack_grouping:{legacy_pack}", detail_url(pack)),
            (f'/search/?f=collection:"{public.pk}_{public.name}"', public.get_absolute_url()),
            (f'/search/?f=collection:"{private.pk}_{private.name}"', "/"),
            ("/search/?f=pack_grouping:99999999999999_x", "/"),
            ("/search/?f=username://example.org", "/"),
        ]:
            with self.subTest(path=path):
                self.assertRedirects(self.client.get(path), expected, status_code=301, fetch_redirect_response=False)
        self.assertNotContains(self.client.get("/"), 'href="/browse/"')

    @override_settings(ROOT_URLCONF="freesound.urls")
    def test_core_routes_render_catalog_and_mixer(self):
        pack = self.visible_pack("Único", self.artist)
        self.assertContains(self.client.get("/"), detail_url(pack))
        self.assertContains(self.client.get(detail_url(pack)), 'id="vs-mixer"')

    def test_personal_collection_survives_retired_directory(self):
        pack = self.visible_pack("Único", self.artist)
        self.client.force_login(get_user_model().objects.create_user("listener"))
        url = reverse("vs-interact", args=[pack.pk])
        self.assertEqual(self.client.post(url, {"action": "save-pack", "collection": "-1"}).status_code, 302)
        membership = pack.collection_memberships.get()
        page = self.client.get(detail_url(pack))
        self.assertContains(page, reverse("your-collections"))
        self.assertContains(page, 'value="remove-pack"')
        self.assertEqual(
            self.client.post(
                url,
                {
                    "action": "remove-pack",
                    "collection": membership.collection_id,
                },
            ).status_code,
            302,
        )
        self.assertFalse(pack.collection_memberships.exists())

    def test_normalized_name_blocks_duplicates_and_allows_homonyms(self):
        duplicate = VSArtist(name="  FERNÁNDINHO  ")
        with self.assertRaises(ValidationError):
            duplicate.full_clean()
        other = VSArtist(name="Fernandinho", qualifier="Banda independente")
        other.full_clean()
        other.save()
        self.assertEqual(other.normalized_name, self.artist.normalized_name)
        self.assertNotEqual(other.pk, self.artist.pk)

    def test_catalog_filters_by_identity_and_keeps_unknown_unlinked(self):
        other = VSArtist.objects.create(name="Fernandinho", qualifier="Outro intérprete")
        first = self.visible_pack("Único — Fernandinho", self.artist)
        second = self.visible_pack("Galileu — Fernandinho", self.artist)
        third = self.visible_pack("Outro louvor", other)
        unknown = self.visible_pack("Maria, Tu Sabias? — Desconhecido")
        home = reverse("vs-catalog")

        response = self.client.get(home, {"artista": self.artist.pk})
        self.assertEqual({card["pack"].pk for card in response.context["cards"]}, {first.pk, second.pk})
        self.assertContains(response, f"?artista={self.artist.pk}")
        response = self.client.get(home, {"artista": other.pk})
        self.assertEqual([card["pack"].pk for card in response.context["cards"]], [third.pk])
        response = self.client.get(home, {"q": "FERNÁNDINHO"})
        self.assertEqual({card["pack"].pk for card in response.context["cards"]}, {first.pk, second.pk, third.pk})
        response = self.client.get(home, {"q": "Único — Fernandinho"})
        self.assertEqual([card["pack"].pk for card in response.context["cards"]], [first.pk])
        response = self.client.get(home, {"q": "Outro louvor — Fernandinho (Outro intérprete)"})
        self.assertEqual([card["pack"].pk for card in response.context["cards"]], [third.pk])
        response = self.client.get(detail_url(unknown), HTTP_ACCEPT_LANGUAGE="pt-br")
        self.assertEqual(response.context["mix_card"]["artist_url"], "")
        self.assertIsNone(unknown.vs_artist_id)
        self.assertEqual(self.client.get(home, {"artista": "invalid"}).status_code, 404)

    def test_qualified_artist_name_in_catalog_and_suggestions(self):
        other = VSArtist.objects.create(name="Fernandinho", qualifier="Outro intérprete")
        self.visible_pack("Único", self.artist)
        pack = self.visible_pack("Outro louvor", other)
        params = {"q": "Fernandinho (Outro interprete)"}
        page = self.client.get(reverse("vs-catalog"), params)
        self.assertEqual([card["pack"].pk for card in page.context["cards"]], [pack.pk])
        data = self.client.get(reverse("vs-suggestions"), params).json()
        self.assertEqual([a["id"] for a in data["artists"]], [other.pk])
        self.assertEqual([s["url"] for s in data["songs"]], [detail_url(pack)])

    def test_describing_and_editing_link_an_existing_artist_without_changing_url(self):
        self.client.force_login(self.publisher)
        response = self.client.post(
            reverse("accounts-describe-pack"),
            {
                "pack-pack": "0",
                "pack-new_pack": "Único",
                "pack-vs_artist": self.artist.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        pack = Pack.objects.get(user=self.publisher, name="Único — Fernandinho")
        self.assertEqual(pack.vs_artist_id, self.artist.pk)
        url = detail_url(pack)
        edit = reverse("pack-edit", args=[self.publisher.username, pack.pk])
        response = self.client.post(edit, {"name": pack.name, "description": "", "vs_artist": ""})
        self.assertEqual(response.status_code, 302)
        pack.refresh_from_db()
        self.assertIsNone(pack.vs_artist_id)
        self.assertEqual(detail_url(pack), url)

    def test_upload_reports_a_pack_name_collision_with_a_different_artist(self):
        pack = Pack.objects.create(user=self.publisher, name="Único — Fernandinho")
        self.client.force_login(self.publisher)
        describe = reverse("accounts-describe-pack")
        response = self.client.post(
            describe,
            {
                "pack-pack": "0",
                "pack-new_pack": "Único",
                "pack-vs_artist": self.artist.pk,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("new_pack", response.context["form"].errors)
        self.assertNotIn("-describe_pack", self.client.session)
        pack.refresh_from_db()
        self.assertIsNone(pack.vs_artist_id)
        self.assertEqual(Pack.objects.filter(user=self.publisher).count(), 1)

    def test_new_song_title_keeps_a_dash_and_can_be_searched(self):
        self.client.force_login(self.publisher)
        response = self.client.post(
            reverse("accounts-describe-pack"),
            {
                "pack-pack": "0",
                "pack-new_pack": "Único — Ao Vivo",
                "pack-vs_artist": self.artist.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        pack = Pack.objects.get(user=self.publisher, name="Único — Ao Vivo — Fernandinho")
        self.assertEqual(pack.vs_title, "Único — Ao Vivo")

        _, _, (sound,) = create_user_and_sounds(user=self.publisher, processing_state="OK", moderation_state="OK")
        Sound.objects.filter(pk=sound.pk).update(pack=pack)
        pack.vs_r2_release = {
            "manifest": {
                "version": "b" * 32,
                "duration": 8,
                "seconds": 8,
                "gain": 1,
                "chunks": 1,
                "stems": [{"id": sound.pk, "label": "Baixo"}],
            },
            "cover": "",
        }
        pack.save(update_fields=["vs_r2_release"])
        response = self.client.get(reverse("vs-catalog"), {"q": "Único — Ao Vivo"})
        self.assertEqual([card["title"] for card in response.context["cards"]], ["Único — Ao Vivo"])
        response = self.client.get(reverse("vs-catalog"), {"q": "Único — Ao Vivo — Fernandinho"})
        self.assertEqual([card["title"] for card in response.context["cards"]], ["Único — Ao Vivo"])

        edit = reverse("pack-edit", args=[self.publisher.username, pack.pk])
        response = self.client.post(
            edit,
            {
                "name": "Único — Acústico — Fernandinho",
                "description": "",
                "vs_artist": self.artist.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        pack.refresh_from_db()
        self.assertEqual(pack.vs_title, "Único — Acústico")

    def test_suggestions_only_include_visible_packs(self):
        hidden_artist = VSArtist.objects.create(name="Artista em moderação")
        hidden = self.visible_pack("Ainda em moderação", hidden_artist)
        Sound.objects.filter(pack=hidden).update(moderation_state="PE")
        other_artist = VSArtist.objects.create(name="Outro intérprete")
        self.visible_pack("Outro louvor", other_artist)
        self.visible_pack("Único — Fernandinho", self.artist)
        home = reverse("vs-catalog")

        endpoint = reverse("vs-suggestions")
        for query in ("moderação", "ainda", "f"):
            response = self.client.get(endpoint, {"q": query}).json()
            self.assertEqual(response["artists"], [])
            self.assertEqual(response["songs"], [])
        self.assertNotContains(self.client.get(home), "vs-artist-filter")
        self.assertEqual(self.client.get(home, {"artista": hidden_artist.pk}).status_code, 404)
        for query in ("", "ainda"):
            self.assertEqual(self.client.get(endpoint, {"artista": hidden_artist.pk, "q": query}).status_code, 404)
            data = self.client.get(endpoint, {"artista": self.artist.pk, "q": query}).json()
            self.assertEqual(data["songs"], [])
            self.assertEqual(self.client.get(data["url"]).status_code, 200)

    def test_suggestions_with_scope_and_accents(self):
        pack = self.visible_pack("Único — Fernandinho", self.artist)
        self.visible_pack("Seu Sangue — Fernandinho", self.artist)
        self.visible_pack("Único — Outro", VSArtist.objects.create(name="Outro"))
        endpoint = reverse("vs-suggestions")
        data = self.client.get(endpoint, {"q": "FERNÁ"}).json()
        self.assertEqual(
            data["artists"], [dict(id=self.artist.pk, name="Fernandinho", count=2, url=f"/?artista={self.artist.pk}")]
        )
        self.assertEqual(len(data["songs"]), 2)
        data = self.client.get(endpoint, {"q": "unico", "artista": self.artist.pk}).json()
        self.assertFalse(data["artists"])
        self.assertEqual([s["url"] for s in data["songs"]], [detail_url(pack)])
        self.assertIn("artista=", data["url"])
        self.assertEqual(self.client.get(endpoint, {"q": "test", "artista": "bad"}).status_code, 404)

    def test_suggestions_do_not_load_artist_directory(self):
        from django.test import RequestFactory

        from sounds.multitrack import suggestions

        VSArtist.objects.bulk_create([VSArtist(name=f"Artist {i}", normalized_name=f"artist {i}") for i in range(1000)])
        for i in range(6):
            self.visible_pack(f"Song {i}", self.artist)
        request = RequestFactory().get("/vs/sugestoes/", {"q": "fern"})
        with self.assertNumQueries(4):
            response = suggestions(request)
        self.assertEqual(response.status_code, 200)

    def test_artist_count_across_batches_skips_moderated_packs(self):
        for i in range(33):
            self.visible_pack(f"Song {i}", self.artist)
        hidden = self.visible_pack("Hidden", self.artist)
        Sound.objects.filter(pack=hidden).update(moderation_state="PE")
        data = self.client.get(reverse("vs-suggestions"), {"q": "fern"}).json()
        self.assertEqual([a["count"] for a in data["artists"]], [33])
        self.assertEqual(len(data["songs"]), 5)

    def test_suggestion_limits_and_ranking(self):
        for label in ("Nova Luz", "Luz do dia", "Luz", "Luz 1", "Luz 2", "Luz 3"):
            self.visible_pack(label, VSArtist.objects.create(name=label))
        result = self.client.get(reverse("vs-suggestions"), {"q": "luz"}).json()
        self.assertEqual(len(result["artists"]), 3)
        self.assertEqual(len(result["songs"]), 5)
        self.assertEqual(result["artists"][0]["name"], "Luz")
        self.assertEqual(result["songs"][0]["title"], "Luz")

    @override_settings(VS_EXPORT_ENABLED=True)
    def test_mixer_selects_ready_export_for_signed_pitch(self):
        self.client.force_login(self.publisher)
        pack = self.visible_pack("Seu Sangue — Fernandinho", self.artist)
        ready = {}
        for shift in (1, -2):
            job = VSExport.objects.create(pack=pack, key=str(shift), state="ready", semitones=shift)
            VSExportRequest.objects.create(user=self.publisher, export=job)
            ready[shift] = reverse("vs-export-status", args=[pack.pk, job.pk])
        for query, shift in (("1", 1), ("+1", 1), ("%2B1", 1), ("-2", -2), ("-2&tom=+1", 1)):
            with self.subTest(query=query):
                page = self.client.get(detail_url(pack) + "?tom=" + query)
                self.assertEqual(page.context["ready_export_url"], ready[shift])

    def test_click_and_guide_first_without_reordering_audio_or_wave_indices(self):
        _, (pack,), tracks = create_user_and_sounds(
            user=self.publisher,
            num_packs=1,
            num_sounds=4,
            processing_state="OK",
            moderation_state="OK",
        )
        labels = ["Piano", "Guia", "Baixo", "Clique"]
        pack.vs_r2_release = {
            "prefix": "release",
            "assets": {"stems.wave": "waves"},
            "manifest": {
                "version": "a" * 32,
                "duration": 8,
                "seconds": 8,
                "gain": 1,
                "chunks": 1,
                "stems": [{"id": sound.pk, "label": label} for sound, label in zip(tracks, labels)],
            },
        }
        pack.save(update_fields=["vs_r2_release"])
        detail = self.client.get(detail_url(pack))
        self.assertEqual([s["label"] for s in detail.context["multitrack"]["stems"]], labels)
        rows = detail.context["mixer_rows"]
        self.assertEqual(
            [(idx, s["label"]) for idx, s in rows], [(3, "Clique"), (1, "Guia"), (0, "Piano"), (2, "Baixo")]
        )
        for idx, stem in rows:
            line = detail.content.decode().split(f'id="vs-stem-{stem["id"]}"')[1].split("</li>")[0]
            self.assertIn(f'data-index="{idx}"', line)

    def test_catalog_search_keeps_artist_and_mixer_has_one_seek_control(self):
        pack = self.visible_pack("Seu Sangue — Fernandinho", self.artist)
        page = self.client.get(reverse("vs-catalog"), {"q": "Sangue", "artista": self.artist.pk})
        self.assertEqual([card["pack"].pk for card in page.context["cards"]], [pack.pk])
        self.assertContains(page, 'value="Sangue"')
        self.assertContains(page, f'value="{self.artist.pk}"')
        detail = self.client.get(detail_url(pack))
        self.assertContains(detail, 'id="vs-position"', count=1)
        self.assertNotContains(detail, 'for="vs-position"')

    def test_catalog_search_matches_titles_without_accents_and_preserves_artist(self):
        first = self.visible_pack("Único — Fernandinho", self.artist)
        other = VSArtist.objects.create(name="Outro artista")
        self.visible_pack("Único — Outro artista", other)
        for query in ("Unico", "ÚNICO", "unico — Fernandinho"):
            with self.subTest(query=query):
                page = self.client.get(reverse("vs-catalog"), {"q": query, "artista": self.artist.pk})
                self.assertEqual([card["pack"].pk for card in page.context["cards"]], [first.pk])
        first.vs_song_title = "Canção — Ao Vivo"
        first.save(update_fields=["vs_song_title"])
        page = self.client.get(reverse("vs-catalog"), {"q": "cancao — ao vivo — fernandinho"})
        self.assertEqual([card["title"] for card in page.context["cards"]], ["Canção — Ao Vivo"])
