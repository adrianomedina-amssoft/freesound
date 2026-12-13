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

from __future__ import annotations

import datetime
import random
import zlib
from tempfile import TemporaryFile
from typing import TYPE_CHECKING
from zipfile import ZipFile

from django.conf import settings
from django.http import FileResponse, HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext

if TYPE_CHECKING:
    from django.db.models import QuerySet

from donations.models import DonationsModalSettings
from sounds.models import Download, PackDownload
from utils.nginxsendfile import prepare_sendfile_arguments_for_sound_download


def download_sounds(
    licenses_file_url: str, licenses_file_content: str, sounds_list: QuerySet, download_filename: str, *, archive_names=None
) -> HttpResponse:
    """From a list of sounds generates the HttpResponse with the information of
    the wav files of the sounds and a text file with the license. This response
    is handled by mod_zipfile of nginx to generate a zip file with the content.

    Args:
        licenses_file_url: url to the sound Pack or BookmarkCategory licenses
        licenses_file_content: attributions for the different sounds in the Pack or BookmarkCategory
        sounds_list: list of sounds forming the Pack or BookmarkCategory
        download_filename: name of the zip file to be downloaded

    Returns:
        information of the wav files of the sounds and a text file with the license
    """
    from sounds import vs_edge
    if vs_edge.enabled() and any(sound.pack_id and sound.pack.vs_r2_release for sound in sounds_list):
        return HttpResponse(gettext("Download each selected VS from its own page."), status=409)

    if getattr(settings, "BUILD_DOWNLOAD_ZIP_IN_DJANGO", False):
        from sounds import vs_r2

        archive = TemporaryFile()
        try:
            with ZipFile(archive, "w") as zip_file:
                zip_file.writestr("_readme_and_license.txt", licenses_file_content)
                if archive_names is None:
                    ordered_sounds = sounds_list
                else:
                    sounds_by_id = {sound.pk: sound for sound in sounds_list}
                    ordered_sounds = (sounds_by_id[sound_id] for sound_id in archive_names)
                for sound in ordered_sounds:
                    path, name, _ = prepare_sendfile_arguments_for_sound_download(sound)
                    if archive_names is not None:
                        path = sound.locations("path")
                        name = archive_names[sound.pk]
                    if key := vs_r2.track_key(sound):
                        with zip_file.open(name, "w", force_zip64=True) as destination:
                            vs_r2.copy_track(key, destination)
                    else:
                        zip_file.write(path, name)
            archive.seek(0)
            return FileResponse(archive, as_attachment=True, filename=download_filename, content_type="application/zip")
        except Exception:
            archive.close()
            raise

    license_crc = zlib.crc32(licenses_file_content.encode("UTF-8")) & 0xFFFFFFFF
    filelist = "%02x %i %s %s\r\n" % (
        license_crc,
        len(licenses_file_content.encode("UTF-8")),
        licenses_file_url,
        "_readme_and_license.txt",
    )
    for sound in sounds_list:
        if sound.crc == "":
            continue
        _, name, url = prepare_sendfile_arguments_for_sound_download(sound)
        filelist += "%s %i %s %s\r\n" % (sound.crc, sound.filesize, url, name)
    response = HttpResponse(filelist, content_type="text/plain")
    response["X-Archive-Files"] = "zip"
    response["Content-Disposition"] = f'attachment; filename="{download_filename}"'
    return response


def download_unavailable(request):
    return render(request, "sounds/download_unavailable.html", status=503)


def should_suggest_donation(user, times_shown_in_last_day):
    """
    This method indicates when we should display the donation modal to the user. This will be based on 3 settings
    indicating how many days after a donation we show the modal again, after how many downloads we display the modal
    and for how long. The modal will be shown a maximum number of times per day.
    """
    donation_modal_settings = DonationsModalSettings.get_donation_modal_settings()

    if times_shown_in_last_day >= donation_modal_settings.max_times_display_a_day:
        # If modal has been shown more than settings.DONATION_MODAL_DISPLAY_TIMES_DAY times, don't show it again today
        return False

    if donation_modal_settings.never_show_modal_to_uploaders:
        if user.profile.num_sounds > 0:
            # Never show modal to users that have uploaded sounds
            return False

    donation_period = timezone.now() - datetime.timedelta(days=donation_modal_settings.days_after_donation)
    last_donation = user.donation_set.order_by("created").last()
    if not last_donation or last_donation.created < donation_period:
        # If there has never been a donation or last donation is older than settings.DONATION_MODAL_DAYS_AFTER_DONATION,
        # check if the number of downloads in the last settings.DONATION_MODAL_DOWNLOAD_DAYS days if bigger than
        # settings.DONATION_MODAL_DOWNLOADS_IN_PERIOD. If that is the case, show the modal.
        num_sound_downloads = Download.objects.filter(
            user=user, created__gt=timezone.now() - datetime.timedelta(days=donation_modal_settings.download_days)
        ).count()
        num_pack_downloads = PackDownload.objects.filter(
            user=user, created__gt=timezone.now() - datetime.timedelta(days=donation_modal_settings.download_days)
        ).count()
        num_downloads_in_period = num_sound_downloads + num_pack_downloads
        if num_downloads_in_period > donation_modal_settings.downloads_in_period:
            if random.random() <= donation_modal_settings.display_probability:  # noqa: S311
                return True
    return False
