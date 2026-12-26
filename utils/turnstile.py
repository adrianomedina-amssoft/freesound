import logging
from time import monotonic

import requests
from django import forms
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.html import format_html
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger(__name__)
RESPONSE = "cf-turnstile-response"
ERROR = _("Verification failed. Please try again.")


def check_configuration():
    if settings.TURNSTILE_PRODUCTION:
        keys = (settings.TURNSTILE_SITE_KEY, settings.TURNSTILE_SECRET_KEY)
        if settings.TURNSTILE_TEST_MODE or any(
            not k.strip() or k.startswith(("1x000", "2x000", "3x000")) for k in keys
        ):
            raise ImproperlyConfigured("Configure a production Turnstile key pair for web.")


class TurnstileWidget(forms.Widget):
    def value_from_datadict(self, data, files, name):
        values = data.getlist(RESPONSE) if hasattr(data, "getlist") else [data.get(RESPONSE)]
        return values[0] if len(values) == 1 else None

    def render(self, name, value, attrs=None, renderer=None):
        language = "pt-br" if (get_language() or "").startswith("pt") else "en"
        return format_html(
            '<span data-turnstile="{}" data-sitekey="{}" data-language="{}" data-error="{}">'
            '<span data-challenge></span><span role="alert"></span>'
            '<button type="button" class="btn-secondary" hidden>{}</button></span>',
            self.attrs["action"],
            settings.TURNSTILE_SITE_KEY,
            language,
            ERROR,
            _("Try again"),
        )


class TurnstileField(forms.Field):
    default_error_messages = {"required": _("Complete the verification.")}

    def __init__(self, action):
        self.action = action
        super().__init__(label="", widget=TurnstileWidget(attrs={"action": action}))

    def validate(self, value):
        super().validate(value)
        if not isinstance(value, str) or not value.strip() or len(value) > 2048:
            raise forms.ValidationError(ERROR)
        started = monotonic()
        category = "configuration"
        try:
            if settings.TURNSTILE_SECRET_KEY and settings.TURNSTILE_SITE_KEY:
                category = "provider"
                response = requests.post(
                    "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                    data={"secret": settings.TURNSTILE_SECRET_KEY, "response": value},
                    timeout=3,
                    allow_redirects=False,
                )
                result = response.json() if response.status_code == 200 else None
                if isinstance(result, dict) and result.get("success") is True:
                    if settings.TURNSTILE_TEST_MODE and not settings.TURNSTILE_PRODUCTION:
                        valid = result.get("hostname") == "example.com" and "action" not in result
                    else:
                        valid = (
                            result.get("hostname") == settings.TURNSTILE_HOSTNAME
                            and result.get("action") == self.action
                        )
                    if valid:
                        category = "accepted"
                        return
                    category = "mismatch"
        except (requests.RequestException, ValueError):
            category = "unavailable"
        finally:
            logger.info("turnstile action=%s result=%s ms=%d", self.action, category, (monotonic() - started) * 1000)
        raise forms.ValidationError(ERROR)
