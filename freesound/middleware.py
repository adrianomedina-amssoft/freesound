#
# Freesound is (c) MUSIC TECHNOLOGY GROUP, UNIVERSITAT POMPEU FABRA
#
# Freesound is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# Freesound is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
# Authors:
#     See AUTHORS file.
#

import logging

from django.conf import settings
from django.contrib import messages
from django.http import HttpResponseRedirect
from django.middleware.locale import LocaleMiddleware
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.deprecation import MiddlewareMixin

web_logger = logging.getLogger("web")


class PublicAccountsPause(MiddlewareMixin):
    routes = {
        "login",
        "accounts-registration-modal",
        "accounts-resend-activation",
        "accounts-username-reminder",
        "accounts-activate",
        "problems-logging-in",
        "password_reset",
        "password_reset_done",
        "password_reset_confirm",
        "password_reset_complete",
    }

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not settings.PUBLIC_ACCOUNTS_PAUSED:
            return None
        request.public_accounts_paused = True
        if request.resolver_match.view_name in self.routes:
            return render(
                request, "accounts/construction.html", status=200 if request.method in {"GET", "HEAD"} else 403
            )
        return None


class SiteLocaleMiddleware(LocaleMiddleware):
    def process_request(self, request):
        if request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME) not in {"pt-br", "en"}:
            request.COOKIES[settings.LANGUAGE_COOKIE_NAME] = settings.LANGUAGE_CODE
        super().process_request(request)

    def process_response(self, request, response):
        response = super().process_response(request, response)
        patch_vary_headers(response, ("Cookie",))
        return response


def is_policy(request):
    return request.path.lower() in {
        "/termos-de-uso/",
        "/privacidade/",
        "/cookies/",
        "/help/tos_web/",
        "/help/privacy/",
        "/help/cookies_policy/",
    }


def dont_redirect(path):
    return (
        "bulklicensechange" not in path
        and "admin" not in path
        and "logout" not in path
        and "tosacceptance" not in path
        and "tos_api" not in path
        and "tos_web" not in path
        and "privacy" not in path
        and "cookies" not in path
        and "contact" not in path
    )


class BulkChangeLicenseHandler:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # check for authentication,
        # avoid infinite loop
        # allow user to logout (maybe a bit too much...)
        # don't run it for media URLs
        # N.B. probably better just to check for login in the URL
        if request.user.is_authenticated and not is_policy(request) and dont_redirect(request.get_full_path()):
            user = request.user
            if user.profile.has_old_license:
                return HttpResponseRedirect(reverse("bulk-license-change"))

        response = self.get_response(request)
        return response


class TosAcceptanceHandler:
    """Checks if the user has accepted the updates to the Terms
    of Service in 2022. This replaces the agreement to the original ToS (2013, 2fd543f3a).
    When users agree with the new terms of service, they also agree on updating the
    CC licenses to 4.0.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated and not is_policy(request) and dont_redirect(request.get_full_path()):
            if not hasattr(request.user, "gdpracceptance"):
                return HttpResponseRedirect(reverse("tos-acceptance"))

        response = self.get_response(request)
        return response


class UpdateEmailHandler:
    message = (
        "We have identified that some emails that we have sent to you didn't go through, thus it appears that "
        "your email address is not valid. Please update your email address to a working one to continue using "
        "Freesound"
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.user.is_authenticated
            and not is_policy(request)
            and "tosacceptance" not in request.get_full_path()
            and "logout" not in request.get_full_path()
            and "tos_api" not in request.get_full_path()
            and "tos_web" not in request.get_full_path()
            and "contact" not in request.get_full_path()
            and "bulklicensechange" not in request.get_full_path()
            and "resetemail" not in request.get_full_path()
        ):
            # replace with dont_redirect() and add resetemail to it after merge with gdpr_acceptance pr

            user = request.user

            if not user.profile.email_is_valid():
                messages.add_message(request, messages.INFO, self.message)
                return HttpResponseRedirect(reverse("accounts-email-reset"))

        response = self.get_response(request)
        return response
