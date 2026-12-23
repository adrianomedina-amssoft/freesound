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
import json
import math
import re
import subprocess
from os import fspath
from pathlib import Path
from tempfile import TemporaryDirectory

from django import forms
from django.conf import settings
from django.core import validators
from django.core.exceptions import ValidationError
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy

from utils.tags import clean_and_split_tags, validate_normalized_tags
from utils.text import clean_html, is_shouting
from utils.vs_audio import MAX_AUDIO_UPLOAD, MAX_IMPORT_SECONDS


def filename_has_valid_extension(filename):
    return "." in filename and filename.rsplit(".", 1)[-1].lower() in settings.ALLOWED_AUDIOFILE_EXTENSIONS


def validates_vs_audio():
    return getattr(settings, "VS_VALIDATE_AUDIO_UPLOADS", False)


def is_vs_audio(source, *, import_check=False):
    filename = getattr(source, "name", source)
    if not filename_has_valid_extension(str(filename)):
        return False
    extension = Path(filename).suffix.lower().removeprefix(".")
    container = {"mp3": "mp3", "wav": "wav", "aiff": "aiff", "aif": "aiff", "m4a": "mov", "flac": "flac"}.get(extension)
    if container is None:
        return False

    def probe(path):
        if Path(path).stat().st_size > MAX_AUDIO_UPLOAD:
            return False
        result = subprocess.run(
            [
                "/usr/bin/ffprobe",
                "-v",
                "error",
                "-max_alloc",
                "67108864",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                container,
                "-read_intervals",
                "%+#16",
                "-show_packets",
                "-show_streams",
                "-show_entries",
                "packet=stream_index:stream=index,codec_type,codec_name,sample_rate,channels,duration:"
                "stream_disposition=attached_pic:format=duration",
                "-of",
                "json",
                "-i",
                str(path),
            ],
            capture_output=True,
            timeout=15,
            check=True,
        )
        data = json.loads(result.stdout)
        streams = data.get("streams", [])
        audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
        if len(audio) != 1 or any(
            stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")
            for stream in streams
        ):
            return False
        if not any(packet["stream_index"] == audio[0]["index"] for packet in data.get("packets", [])):
            return False
        codec = audio[0].get("codec_name", "")
        expected = {"mp3": "mp3", "mov": "aac", "flac": "flac"}.get(container)
        if not (codec == expected if expected else codec.startswith("pcm_")):
            return False
        if import_check:
            stream = audio[0]
            duration = float(stream.get("duration") or data.get("format", {}).get("duration", "nan"))
            if (
                not math.isfinite(duration)
                or not 0 < duration <= MAX_IMPORT_SECONDS
                or not 1 <= int(stream.get("channels", 0)) <= 8
                or not 1 <= int(stream.get("sample_rate", 0)) <= 192000
            ):
                return False
            subprocess.run(
                [
                    "/usr/bin/ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-xerror",
                    "-max_alloc",
                    "67108864",
                    "-protocol_whitelist",
                    "file",
                    "-format_whitelist",
                    container,
                    "-threads",
                    "1",
                    "-i",
                    str(path),
                    "-map",
                    "0:a:0",
                    "-t",
                    "1",
                    "-f",
                    "null",
                    "-",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=True,
            )
        return True

    try:
        temporary_path = getattr(source, "temporary_file_path", None)
        if temporary_path:
            return probe(temporary_path())
        if not hasattr(source, "chunks"):
            return probe(source)
        if source.size > MAX_AUDIO_UPLOAD:
            return False
        with TemporaryDirectory() as directory:
            path = Path(directory) / "audio"
            try:
                with path.open("wb") as target:
                    for block in source.chunks():
                        target.write(block)
                return probe(path)
            finally:
                source.seek(0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def is_mp3_audio(source):
    upload = hasattr(source, "chunks")
    temporary = getattr(source, "temporary_file_path", None)
    probe_input = temporary() if temporary else "pipe:0" if upload else fspath(source)
    try:
        data = None
        if probe_input == "pipe:0":
            source.seek(0)
            data = source.read()
        output = subprocess.run(
            [
                "/usr/bin/ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                "mp3",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_name:format=format_name",
                "-of",
                "csv=p=0",
                "-i",
                probe_input,
            ],
            input=data,
            capture_output=True,
            timeout=15,
            check=True,
        ).stdout
        return output.splitlines() == [b"mp3", b"mp3"]
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        if probe_input == "pipe:0":
            source.seek(0)


class CommaSeparatedIdField(forms.CharField):
    """CharField that coerces a comma-separated string of ints into a set (or list)."""

    def __init__(self, *args, as_list=False, **kwargs):
        self._as_list = as_list
        super().__init__(*args, **kwargs)

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return [] if self._as_list else set()
        ids = [int(i) for i in value.replace(" ", "").split(",") if i.isdigit()]
        return list(dict.fromkeys(ids)) if self._as_list else set(ids)


class HtmlCleaningCharField(forms.CharField):
    """A field that removes disallowed HTML tags as implemented in utils.text.clean_html and checks for
    too many upper chase characters"""

    ok_tags = ["a", "img", "strong", "b", "em", "i", "u", "ul", "li", "p", "br", "blockquote", "code"]
    ok_attributes = {"a": ["href", "rel"], "img": ["src", "alt", "title"]}

    @classmethod
    def make_help_text(klass):
        return format_lazy(
            gettext_lazy("Allowed HTML tags: {tags}."), tags=", ".join(f"<code>{tag}</code>" for tag in klass.ok_tags)
        )

    def clean(self, value):
        value = super().clean(value)
        if is_shouting(value):
            raise forms.ValidationError(gettext_lazy("Please use fewer capital letters."))
        return clean_html(value, ok_tags=self.ok_tags, ok_attributes=self.ok_attributes)


class HtmlCleaningCharFieldWithCenterTag(HtmlCleaningCharField):
    ok_tags = ["a", "img", "strong", "b", "em", "i", "u", "ul", "li", "p", "br", "blockquote", "code", "center"]
    ok_attributes = {"a": ["href", "rel"], "img": ["src", "alt", "title"], "p": ["align"]}


class TagField(forms.CharField):
    """Gets the value of tags as a single string (with tags separated by spaces or commas) and cleans it to a set of
    unique tag strings"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.validators.append(
            validators.MinLengthValidator(
                3, "You should add at least 3 different tags. Tags must be separated by spaces."
            )
        )
        self.validators.append(
            validators.MaxLengthValidator(30, "There can be maximum 30 tags, please select the most relevant ones!")
        )

    def validate(self, value):
        super().validate(value)
        validate_normalized_tags(value)

    def to_python(self, value):
        value = super().to_python(value)
        alphanum_only = re.compile(r"[^ a-zA-Z0-9-,]")
        if alphanum_only.search(value):
            raise ValidationError("Tags must contain only letters a-z, digits 0-9 and hyphen.")
        return clean_and_split_tags(value)
