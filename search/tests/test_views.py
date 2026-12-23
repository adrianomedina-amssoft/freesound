import re

from django.contrib.auth import get_user_model
from django.templatetags.static import static
from django.test import TestCase, override_settings
from django.urls import resolve, reverse


@override_settings(ROOT_URLCONF="deployment_urls")
class PublicNavigationTests(TestCase):
    retired = (
        "/browse/tags/",
        "/browse/tags/gospel/",
        "/tagsViewSingle.php",
        "/forum/",
        "/forum/general/42/",
        "/forum/forums-search/",
        "/collections/",
        "/donate/",
        "/donations/donate/",
        "/donations/donors/",
        "/help/tshirt/",
        "/help/developers/",
        "/help/developers/history/",
        "/help/Developers/",
        "/help/TSHIRT/edit/",
        "/collections",
        "/blog/",
        "/charts/",
        "/browse/random/",
    )

    def test_bookmarks_land_on_catalog_without_legacy_parameters(self):
        for path in self.retired:
            with self.subTest(path=path):
                self.assertRedirects(
                    self.client.get(path, {"next": "/forum/", "q": "old"}),
                    "/",
                    status_code=301,
                    fetch_redirect_response=False,
                )

    def test_retired_actions_do_not_accept_posts(self):
        for path in (
            "/donations/donation-session-stripe/",
            "/donations/donation-complete-paypal/",
            "/forum/general/new-thread/",
            "/help/tshirt/edit/",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path).status_code, 405)

    def test_catalog_and_signed_in_navigation(self):
        self.check_catalog()
        user = get_user_model().objects.create_user("catalog-user")
        self.client.force_login(user)
        self.check_catalog()
        self.assertEqual(self.client.get(reverse("your-collections")).status_code, 200)
        self.assertEqual(self.client.get(reverse("account", args=[user.username])).status_code, 200)

    def check_catalog(self):
        page = self.client.get("/")
        self.assertTemplateUsed(page, "sounds/vs_catalog.html")
        for path in self.retired:
            self.assertNotContains(page, f'href="{path}"')
        self.assertContains(page, 'name="language"')
        self.assertContains(page, 'name="q"')

    def test_help_without_wiki_content_and_with_editorial_override(self):
        from wiki.models import Content, Page

        self.assertContains(self.client.get("/help/", follow=True), 'id="about-freesound"')
        self.assertTemplateUsed(self.client.get("/help/faq/"), "wiki/vs_help.html")
        page = Page.objects.create(name="faq")
        Content.objects.create(page=page, title="FAQ", body="Published instructions")
        self.assertContains(self.client.get("/help/faq/"), "Published instructions")

    def test_public_policies(self):
        for old, name in (("tos_web", "terms"), ("privacy", "privacy"), ("cookies_policy", "cookies")):
            url = reverse(name)
            self.assertRedirects(self.client.get(f"/help/{old}/"), url, status_code=301)
            response = self.client.get(url)
            self.assertContains(response, "mailto:contato@amssoft.com.br")
            self.assertContains(response, f'href="{url}" aria-current="page"', count=1)
            self.assertNotContains(response, "analytics.freesound.org")

    def test_policy_access_before_acceptance(self):
        user = get_user_model().objects.create_user("policy-reader", password="local-test-password")
        user.gdpracceptance.delete()
        self.assertTrue(self.client.login(username=user.username, password="local-test-password"))
        self.assertRedirects(self.client.get("/"), reverse("tos-acceptance"), fetch_redirect_response=False)
        for name in ("terms", "privacy", "cookies"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        page = self.client.get(reverse("tos-acceptance"))
        self.assertContains(page, reverse("terms"))
        self.assertContains(page, reverse("privacy"))

    def test_about_page_links_to_catalog(self):
        self.assertEqual(reverse("about"), "/sobre/")
        response = self.client.get(reverse("about"))
        self.assertTemplateUsed(response, "about.html")
        self.assertContains(response, 'href="/sobre/" aria-current="page"', count=1)
        self.assertContains(response, 'id="about-title"')
        self.assertContains(response, f'href="{reverse("vs-catalog")}" class="btn-primary')
        self.assertNotContains(response, "/help/faq/#about-freesound")

    def test_credits_follow_help_and_keep_original_attribution(self):
        page = self.client.get("/")
        footer = page.content.decode().split("<footer", 1)[1].split("</footer>", 1)[0]
        self.assertEqual(
            re.findall(r'href="([^"]+)"', footer),
            [
                "/sobre/",
                "/termos-de-uso/",
                "/privacidade/",
                "/cookies/",
                "/help/faq/",
                "/creditos/",
                "https://amssoft.com.br/",
            ],
        )
        self.assertNotIn("<img", footer)
        self.assertNotIn("Pompeu Fabra", footer)
        credits = self.client.get(reverse("credits"))
        self.assertTemplateUsed(credits, "credits.html")
        for item in (
            static("bw-frontend/public/upf_logo.png"),
            static("bw-frontend/public/phonos_logo.png"),
            "Universitat Pompeu Fabra",
            "Music Technology Group",
            "Phonos",
            "GNU Affero General Public License v3",
            "https://github.com/MTG/freesound/graphs/contributors",
            "Bram de Jong",
        ):
            self.assertContains(credits, item)

    def test_shared_routes_are_preserved(self):
        for path, name in (
            ("/help/privacy/", "wiki-page"),
            ("/help/tos_web/", "wiki-page"),
            ("/help/cookies_policy/", "wiki-page"),
            ("/apiv2/search/", "apiv2-sound-search"),
            ("/collections/create/", "create-collection"),
            ("/vs/import/", "vs-import-start"),
            ("/vs/1/interact/", "vs-interact"),
        ):
            with self.subTest(path=path):
                self.assertEqual(resolve(path).url_name, name)
