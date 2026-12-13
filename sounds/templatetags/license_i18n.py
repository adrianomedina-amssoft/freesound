import re

from django import template
from django.utils.html import escape
from django.utils.text import Truncator
from django.utils.translation import gettext

register = template.Library()


@register.filter
def license_preview(license):
    if not license:
        return escape(gettext("See the license listed for each track."))
    markup = license.short_summary or license.summary
    translated = re.sub(
        r">([^<>]+)<",
        lambda match: ">" + str(escape(gettext(match[1].strip()))) + "<" if match[1].strip() else match[0],
        markup,
    )
    return translated if license.short_summary else Truncator(translated).words(20, html=True, truncate="…")
