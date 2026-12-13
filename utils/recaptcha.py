from urllib.parse import parse_qsl, urlencode

from django.utils.translation import get_language, gettext_lazy
from django_recaptcha.fields import ReCaptchaField
from django_recaptcha.widgets import ReCaptchaV2Checkbox


class LocalizedCaptchaWidget(ReCaptchaV2Checkbox):
    is_hidden = False

    def use_required_attribute(self, initial):
        return False

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        params = dict(parse_qsl(context["api_params"]))
        language = (get_language() or "en").lower()
        params["hl"] = "pt-BR" if language.startswith("pt") else language
        context["api_params"] = urlencode(params)
        return context


class LocalizedCaptchaField(ReCaptchaField):
    widget = LocalizedCaptchaWidget
    default_error_messages = {
        "required": gettext_lazy("Complete the reCAPTCHA verification."),
        "captcha_invalid": gettext_lazy("Error verifying reCAPTCHA, please try again."),
        "captcha_error": gettext_lazy("Error verifying reCAPTCHA, please try again."),
    }
