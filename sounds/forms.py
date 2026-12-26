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


import re

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.signing import BadSignature, SignatureExpired
from django.db.models import Q
from django.forms import ModelForm, Textarea, TextInput
from django.utils.text import format_lazy
from django.utils.timezone import now
from django.utils.translation import gettext_lazy

from sounds.models import Flag, License, Pack, Sound, VSArtist
from utils.encryption import sign_with_timestamp, unsign_with_timestamp
from utils.forms import CommaSeparatedIdField, HtmlCleaningCharField, TagField
from utils.turnstile import TurnstileField


def _remix_form_clean_sources_helper(cleaned_data):
    sources = re.sub("[^0-9,]", "", cleaned_data["sources"])
    sources = re.sub(",+", ",", sources)
    sources = re.sub("^,+", "", sources)
    sources = re.sub(",+$", "", sources)
    if len(sources) > 0:
        sources = {int(source) for source in sources.split(",")}
    else:
        sources = set()
    return sources


class RemixForm(forms.Form):
    sources = forms.CharField(min_length=1, widget=forms.widgets.HiddenInput(), required=False)

    def __init__(self, sound, *args, **kwargs):
        self.sound = sound
        super().__init__(*args, **kwargs)

    def clean_sources(self):
        return _remix_form_clean_sources_helper(self.cleaned_data)

    def save(self):
        new_sources = self.cleaned_data["sources"]
        self.sound.change_sources_and_propagate(new_sources)


class PackChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, pack):
        return pack.name


def _pack_form_clean_pack_helper(cleaned_data):
    if (
        "pack" not in cleaned_data
        or cleaned_data["pack"] == ""
        or str(cleaned_data["pack"]) == PackForm.NO_PACK_CHOICE_VALUE
    ):
        # No pack selected
        return None
    elif str(cleaned_data["pack"]) == PackForm.NEW_PACK_CHOICE_VALUE:
        # We need to return something different than for "no pack option" so we can disambiguate in the clean method
        return False
    try:
        pack = Pack.objects.get(id=cleaned_data["pack"])
    except Pack.DoesNotExist:
        raise forms.ValidationError(gettext_lazy("The selected pack object does not exist."))
    return pack


def _pack_form_clean_helper(cleaned_data):
    if "pack" in cleaned_data and cleaned_data["pack"] is False:
        # This corresponds to the option "new pack"
        if "new_pack" not in cleaned_data or not cleaned_data["new_pack"].strip():
            raise forms.ValidationError({"new_pack": ["A name is required for creating a new pack."]})
    return cleaned_data


def vs_artist_choice():
    return forms.ModelChoiceField(
        queryset=VSArtist.objects.all(),
        required=False,
        label=gettext_lazy("Artist or band"),
        empty_label=gettext_lazy("Unknown artist"),
    )


class PackForm(forms.Form):
    NO_PACK_CHOICE_VALUE = "-1"
    NEW_PACK_CHOICE_VALUE = "0"

    pack = forms.ChoiceField(label=gettext_lazy("Select a pack for this sound:"), choices=[], required=False)
    new_pack = forms.CharField(
        widget=forms.TextInput(attrs={"placeholder": gettext_lazy("Fill in the name for the new pack")}),
        required=False,
        min_length=5,
        label="",
    )

    def __init__(self, pack_choices, *args, with_vs_artist=False, **kwargs):
        super().__init__(*args, **kwargs)
        if with_vs_artist:
            self.fields["vs_artist"] = vs_artist_choice()
            self.fields["new_pack"].widget.attrs["placeholder"] = gettext_lazy("Song title")
        pack_choices = pack_choices.extra(select={"lower_name": "lower(name)"}).order_by("lower_name")
        self.fields["pack"].choices = [
            (self.NO_PACK_CHOICE_VALUE, gettext_lazy("--- No pack ---")),
            (self.NEW_PACK_CHOICE_VALUE, gettext_lazy("Create a new pack...")),
        ] + ([(pack.id, pack.name) for pack in pack_choices] if pack_choices else [])
        # The attrs below are used so that some elements of the dropdown are displayed in gray and to enable
        # pre-selecting options using keyboard
        self.fields["pack"].widget.attrs = {
            "data-grey-items": f"{self.NO_PACK_CHOICE_VALUE},{self.NEW_PACK_CHOICE_VALUE}",
            "data-select-with-keyboard": True,
        }

    def clean_pack(self):
        return _pack_form_clean_pack_helper(self.cleaned_data)

    def clean(self):
        data = _pack_form_clean_helper(self.cleaned_data)
        if "vs_artist" in self.fields and data.get("pack") is False and data.get("new_pack"):
            data["vs_song_title"] = data["new_pack"]
            artist = data.get("vs_artist")
            if artist:
                data["new_pack"] = f"{data['new_pack']} — {artist}"
            if len(data["new_pack"]) > Pack._meta.get_field("name").max_length:
                self.add_error("new_pack", gettext_lazy("The pack name is too long."))
        return data


class PackEditForm(ModelForm):
    # data-grid-value names the id list the grid editor writes into the field on submit
    added_sounds = CommaSeparatedIdField(
        widget=forms.widgets.HiddenInput(attrs={"data-grid-value": "added"}),
        required=False,
    )

    removed_sounds = CommaSeparatedIdField(
        widget=forms.widgets.HiddenInput(attrs={"data-grid-value": "removed"}),
        required=False,
    )

    description = HtmlCleaningCharField(
        widget=forms.Textarea(attrs={"cols": 80, "rows": 10}),
        help_text=HtmlCleaningCharField.make_help_text(),
        required=False,
    )

    def __init__(self, *args, with_vs_artist=False, **kwargs):
        super().__init__(*args, **kwargs)
        if with_vs_artist and (not self.is_bound or self.add_prefix("vs_artist") in self.data):
            self.fields["vs_artist"] = vs_artist_choice()
            self.fields["vs_artist"].initial = self.instance.vs_artist_id

    def clean(self):
        cleaned_data = super().clean()
        title = self.instance.vs_song_title
        if title is not None and "name" in self.changed_data and "name" in cleaned_data:
            stored_name = self.instance.name
            suffix = stored_name[len(title) :] if stored_name.startswith(f"{title} — ") else ""
            cleaned_data["vs_song_title"] = cleaned_data["name"].removesuffix(suffix)
        # Ids in both lists cancel out, so validate what the save will actually add
        added = cleaned_data.get("added_sounds", set()) - cleaned_data.get("removed_sounds", set())
        owned = set(Sound.objects.filter(id__in=added, user=self.instance.user).values_list("id", flat=True))
        if added - owned:
            self.add_error(
                "added_sounds", forms.ValidationError(gettext_lazy("You can only add your own sounds to a pack."))
            )
        else:
            cleaned_data["added_sounds"] = added
        return cleaned_data

    def save(self, force_insert=False, force_update=False, commit=True):
        pack = super().save(commit=False)
        fields = ["name", "description", "last_updated"]
        for field in ("vs_artist", "vs_song_title"):
            if field in self.cleaned_data:
                setattr(pack, field, self.cleaned_data[field])
                fields.append(field)
        removed = self.cleaned_data["removed_sounds"]
        added = self.cleaned_data["added_sounds"]
        affected_packs = [pack]

        for sound in Sound.objects.filter(id__in=removed, pack=pack):
            sound.pack = None
            sound.mark_index_dirty(commit=True)
        for sound in Sound.objects.filter(id__in=added).exclude(pack=pack):
            if sound.pack:
                affected_packs.append(sound.pack)
            sound.pack = pack
            sound.mark_index_dirty(commit=True)

        if commit:
            pack.last_updated = now()
            pack.save(update_fields=fields)
        for affected_pack in affected_packs:
            affected_pack.process()
        return pack

    class Meta:
        model = Pack
        fields = (
            "name",
            "description",
        )
        widgets = {
            "name": TextInput(),
            "description": Textarea(attrs={"rows": 5, "cols": 50}),
        }


def _license_form_clean_license_helper(cleaned_data):
    if "3.0" in cleaned_data["license"].name_with_version:
        raise forms.ValidationError(
            gettext_lazy("We are in the process of removing 3.0 licences, please choose the 4.0 equivalent.")
        )
    return cleaned_data["license"]


def description_licenses(*, hide_old=False, allow_vs_site=False):
    choices = Q(name__istartswith="Attribution") | Q(name__istartswith="Creative")
    if allow_vs_site:
        choices |= Q(abbreviation=License.VS_SITE_ABBREVIATION)
    licenses = License.objects.filter(choices)
    return licenses.exclude(deed_url__contains="3.0") if hide_old else licenses


class LicenseForm(forms.Form):
    license_qs = description_licenses()
    license = forms.ModelChoiceField(queryset=license_qs, required=True)

    def __init__(self, *args, hide_old_license_versions=False, allow_vs_site=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.license_qs = description_licenses(hide_old=hide_old_license_versions, allow_vs_site=allow_vs_site)
        self.fields["license"].queryset = self.license_qs
        valid_licenses = ", ".join([f'"{name}"' for name in list(self.license_qs.values_list("name", flat=True))])
        self.fields["license"].error_messages.update(
            {"invalid_choice": "Invalid license. Should be one of %s" % valid_licenses}
        )

    def clean_license(self):
        return _license_form_clean_license_helper(self.cleaned_data)


class FlagForm(forms.Form):
    email = forms.EmailField(
        label=gettext_lazy("Email"),
        required=True,
        error_messages={
            "required": gettext_lazy("Required, please enter your email address."),
            "invalid": gettext_lazy("Your email address appears to be invalid, please check if it's correct."),
        },
    )
    reason_type = forms.ChoiceField(
        choices=[(code, gettext_lazy(label)) for code, label in Flag.REASON_TYPE_CHOICES],
        label=gettext_lazy("Reason type"),
        widget=forms.Select(attrs={"data-native-select": ""}),
    )
    reason = forms.CharField(widget=forms.Textarea, label=gettext_lazy("Reason"))
    turnstile = TurnstileField("sound_flag")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].widget.attrs["placeholder"] = gettext_lazy("Your email")
        self.fields["reason"].widget.attrs["placeholder"] = gettext_lazy(
            "Write here comments about why this sound is being flagged"
        )

    def save(self):
        f = Flag()
        f.reason_type = self.cleaned_data["reason_type"]
        f.reason = self.cleaned_data["reason"]
        f.email = self.cleaned_data["email"]
        return f


class DeleteSoundForm(forms.Form):
    encrypted_link = forms.CharField(widget=forms.HiddenInput())

    def clean_encrypted_link(self):
        data = self.cleaned_data["encrypted_link"]
        if not data:
            raise PermissionDenied
        try:
            sound_id = unsign_with_timestamp(str(self.sound_id), data, max_age=10)
        except SignatureExpired:
            raise forms.ValidationError(gettext_lazy("Time expired"))
        except BadSignature:
            raise PermissionDenied
        sound_id = int(sound_id)
        if sound_id != self.sound_id:
            raise PermissionDenied
        return data

    def __init__(self, *args, **kwargs):
        self.sound_id = int(kwargs.pop("sound_id"))
        encrypted_link = sign_with_timestamp(self.sound_id)
        kwargs["initial"] = {"encrypted_link": encrypted_link}
        super().__init__(*args, **kwargs)


class SoundEditAndDescribeForm(forms.Form):
    license_field_size = "small"  # Used to show the small license field UI with this form
    file_full_path = None
    name = forms.CharField(
        label=gettext_lazy("Name"),
        max_length=512,
        min_length=5,
        widget=forms.TextInput(attrs={"size": 65, "class": "inputText"}),
    )
    bst_category = forms.ChoiceField(
        choices=settings.BST_SUBCATEGORY_CHOICES,
        help_text=gettext_lazy("Choose the category and subcategory that best describe this track."),
        error_messages={"invalid_choice": gettext_lazy("Please select a valid category and a subcategory.")},
        required=True,
    )
    tags = TagField(
        label=gettext_lazy("Tags"),
        widget=forms.Textarea(attrs={"cols": 80, "rows": 3}),
        help_text=gettext_lazy(
            "Enter at least three tags separated by spaces or commas. Use unaccented letters and numbers. Join words with hyphens, as in electric-guitar."
        ),
    )
    description = HtmlCleaningCharField(
        label=gettext_lazy("Description"),
        widget=forms.Textarea(attrs={"cols": 80, "rows": 10, "class": "unsecure-image-check"}),
        help_text=format_lazy(
            "{} {}",
            gettext_lazy("Use a timestamp such as #1:07 to add a playback shortcut."),
            HtmlCleaningCharField.make_help_text(),
        ),
    )
    is_explicit = forms.BooleanField(required=False, label=gettext_lazy("The sound contains explicit content"))
    license_qs = description_licenses()
    license = forms.ModelChoiceField(
        label=gettext_lazy("License"), queryset=license_qs, required=True, widget=forms.RadioSelect()
    )
    pack = forms.ChoiceField(label=gettext_lazy("Select a pack for this sound:"), choices=[], required=False)
    new_pack = forms.CharField(
        widget=forms.TextInput(attrs={"placeholder": gettext_lazy("Fill in the name for the new pack")}),
        required=False,
        min_length=5,
        label="",
    )
    remove_geotag = forms.BooleanField(required=False, label=gettext_lazy("Remove geolocation data"))
    lat = forms.FloatField(
        min_value=-90,
        max_value=90,
        required=False,
        widget=forms.NumberInput(attrs={"placeholder": gettext_lazy("-90 to 90")}),
        error_messages={
            "min_value": gettext_lazy("Latitude must be between -90 and 90."),
            "max_value": gettext_lazy("Latitude must be between -90 and 90."),
        },
        label=gettext_lazy("Latitude"),
    )
    lon = forms.FloatField(
        min_value=-180,
        max_value=180,
        required=False,
        widget=forms.NumberInput(attrs={"placeholder": gettext_lazy("-180 to 180")}),
        error_messages={
            "min_value": gettext_lazy("Longitude must be between -180 and 180."),
            "max_value": gettext_lazy("Longitude must be between -180 and 180."),
        },
        label=gettext_lazy("Longitude"),
    )
    zoom = forms.IntegerField(
        min_value=11,
        max_value=19,
        widget=forms.NumberInput(attrs={"placeholder": gettext_lazy("11 to 19")}),
        error_messages={"min_value": gettext_lazy("The zoom value should be at least 11.")},
        required=False,
        label=gettext_lazy("Zoom"),
    )
    sources = forms.CharField(min_length=1, widget=forms.widgets.HiddenInput(), required=False)

    def __init__(self, *args, **kwargs):
        kwargs.update(dict(label_suffix=""))
        self.file_full_path = kwargs.pop("file_full_path", None)
        explicit_disable = kwargs.pop("explicit_disable", False)
        hide_old_license_versions = kwargs.pop("hide_old_license_versions", False)
        allow_vs_site = kwargs.pop("allow_vs_site", False)
        user_packs = kwargs.pop("user_packs", False)
        super().__init__(*args, **kwargs)
        self.fields["is_explicit"].widget.attrs["class"] = "bw-checkbox"
        self.fields["remove_geotag"].widget.attrs["class"] = "bw-checkbox"
        self.fields["license"].widget.attrs["class"] = "bw-radio"

        # Disable is_explicit field if is already marked
        self.initial["is_explicit"] = explicit_disable
        self.fields["is_explicit"].disabled = explicit_disable

        # Prepare license field
        self.license_qs = description_licenses(hide_old=hide_old_license_versions, allow_vs_site=allow_vs_site)
        self.fields["license"].queryset = self.license_qs
        valid_licenses = ", ".join([f'"{name}"' for name in list(self.license_qs.values_list("name", flat=True))])
        self.fields["license"].error_messages.update(
            {
                "invalid_choice": gettext_lazy("Invalid license. Choose one of these options: %(licenses)s.")
                % {"licenses": valid_licenses}
            }
        )

        # Prepare pack field
        if user_packs:
            user_packs = user_packs.extra(select={"lower_name": "lower(name)"}).order_by("lower_name")
        else:
            user_packs = []
        self.fields["pack"].choices = [
            (PackForm.NO_PACK_CHOICE_VALUE, gettext_lazy("--- No pack ---")),
            (PackForm.NEW_PACK_CHOICE_VALUE, gettext_lazy("Create a new pack...")),
        ] + ([(pack.id, pack.name) for pack in user_packs] if user_packs else [])
        # The attrs below are used so that some elements of the dropdown are displayed in gray and to enable
        # pre-selecting options using keyboard
        self.fields["pack"].widget.attrs = {
            "data-grey-items": f"{PackForm.NO_PACK_CHOICE_VALUE},{PackForm.NEW_PACK_CHOICE_VALUE}",
            "data-select-with-keyboard": True,
        }

    def clean(self):
        data = self.cleaned_data
        data = _pack_form_clean_helper(self.cleaned_data)
        if not data.get("remove_geotag"):
            lat = data.get("lat", False)
            lon = data.get("lon", False)
            zoom = data.get("zoom", False)
            if (not (lat and lon and zoom)) and (not (not lat and not lon and not zoom)):
                # If at least one of the three fields is present but some are missing (and we're not "removing"
                # the geotag), then show "required field" errors where appropriate
                validation_errors_dict = {}
                if not lat and "lat" not in self.errors:
                    validation_errors_dict["lat"] = [gettext_lazy("This field is required.")]
                if not lon and "lon" not in self.errors:
                    validation_errors_dict["lon"] = [gettext_lazy("This field is required.")]
                if not zoom and "zoom" not in self.errors:
                    validation_errors_dict["zoom"] = [gettext_lazy("This field is required.")]
                raise forms.ValidationError(validation_errors_dict)
        return data

    def clean_license(self):
        return _license_form_clean_license_helper(self.cleaned_data)

    def clean_sources(self):
        return _remix_form_clean_sources_helper(self.cleaned_data)

    def clean_pack(self):
        return _pack_form_clean_pack_helper(self.cleaned_data)


class SoundCSVDescriptionForm(SoundEditAndDescribeForm):
    """
    This is the form that we use to validate sound metadata provided via CSV bulk description.
    This form inherits from SoundEditAndDescribeForm as it contains the same fields, except for the pack field for which we
    use a new "pack_name" field as we can use simpler logic because we don't show existing user packs before hand.
    """

    pack_name = forms.CharField(min_length=5, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].required = False  # Make sound name not required
        self.fields["bst_category"].error_messages.update(
            {
                "invalid_choice": gettext_lazy(
                    "Please use a valid BST subcategory ID. See bulk describe instructions for more details."
                )
            }
        )
