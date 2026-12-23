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

from django import forms
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils.translation import gettext_lazy

from utils.forms import HtmlCleaningCharField
from utils.recaptcha import LocalizedCaptchaField
from utils.spam import is_spam
from utils.username import get_user_by_username


class ManualUserField(forms.CharField):
    default_error_messages = {"required": gettext_lazy("Please enter a username.")}

    def clean(self, value):
        value = super().clean(value)
        try:
            return get_user_by_username(value)
        except User.DoesNotExist:  # @UndefinedVariable
            raise forms.ValidationError(gettext_lazy("We are sorry, but this username does not exist..."))


class MessageReplyForm(forms.Form):
    to = ManualUserField(label=gettext_lazy("Recipient"))
    subject = forms.CharField(label=gettext_lazy("Subject"), min_length=3, max_length=128)
    body = HtmlCleaningCharField(
        label=gettext_lazy("Message"),
        widget=forms.Textarea(attrs={"rows": 7, "class": "unsecure-image-check"}),
        help_text=HtmlCleaningCharField.make_help_text(),
    )

    def __init__(self, request, *args, **kwargs):
        self.request = request  # This is used by MessageReplyFormWithCaptcha to be able to call is_spam function
        kwargs.update(dict(label_suffix=""))
        super().__init__(*args, **kwargs)

        self.fields["to"].widget.attrs["placeholder"] = gettext_lazy("Enter a username")
        self.fields["to"].widget.attrs["data-typeahead"] = "true"
        self.fields["to"].widget.attrs["data-typeahead-suggestions-url"] = reverse("messages-username_lookup")
        self.fields["to"].widget.attrs["data-check-username-url"] = reverse("messages-username_lookup")
        self.fields["to"].widget.attrs["id"] = "username-to-field"
        self.fields["to"].widget.attrs["autocomplete"] = "off"
        self.fields["to"].widget.attrs["aria-describedby"] = "recipient-hint"
        self.fields["subject"].widget.attrs["placeholder"] = gettext_lazy("What is your message about?")
        self.fields["body"].widget.attrs["placeholder"] = gettext_lazy("Write your message here")


class MessageReplyFormWithCaptcha(MessageReplyForm):
    recaptcha = LocalizedCaptchaField(label="")

    def clean_body(self):
        body = self.cleaned_data["body"]
        if is_spam(self.request, body):
            raise forms.ValidationError(
                gettext_lazy(
                    "Your message was considered spam. If your message is not spam and the "
                    "check keeps failing, please contact the admins."
                )
            )
        return body
