import hashlib
import json
import logging
import os
import re
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

import requests
from botocore.exceptions import BotoCoreError, ClientError
from celery import shared_task
from django.core.management.base import CommandError
from django.db import transaction
from PIL import Image, ImageOps

from sounds import vs_r2
from sounds.models import Pack, VSArtist, normalize_vs_artist
from sounds.vs_release import activate_release

logger = logging.getLogger(__name__)
PUBLISHER = "free-vs-gospel"
MAX_BYTES = 5 * 1024 * 1024


def approved_match(title, artist, tracks, catalog):
    title, artist = normalize_vs_artist(title), normalize_vs_artist(artist)
    exact = set()
    variants = set()
    for track in tracks:
        if normalize_vs_artist(track.get("artistName", "")) != artist or not track.get("trackId"):
            continue
        track_id = str(track["trackId"])
        name = normalize_vs_artist(track.get("trackName", ""))
        base = re.split(r"\s*[(\[]", track.get("trackName", ""), maxsplit=1)[0]
        if title == name:
            exact.add(track_id)
        elif title == normalize_vs_artist(base):
            variants.add(track_id)
    if len(exact) == 1:
        return catalog.get(next(iter(exact)))
    originals = [
        catalog[track_id]
        for track_id in exact or variants
        if track_id in catalog and catalog[track_id].get("original") is True
    ]
    return originals[0] if len(originals) == 1 else None


def approved_catalog():
    try:
        entries = json.loads(os.environ.get("FREEVS_APPROVED_COVERS") or "{}")
        if isinstance(entries, dict):
            return {track_id: entry for track_id, entry in entries.items() if isinstance(entry, dict)}
    except ValueError:
        pass
    logger.error("FREEVS_APPROVED_COVERS must be a JSON object")
    return {}


def request_cover_after_commit(pack):
    if (
        pack.user.username == PUBLISHER
        and pack.vs_artist_id
        and pack.vs_r2_release
        and not pack.vs_r2_release.get("cover")
        and not pack.vs_r2_release.get("cover_disabled")
    ):
        transaction.on_commit(lambda: find_vs_cover.delay(pack.pk), robust=True)


@shared_task(queue="async_tasks_queue")
def retry_uncovered_vs():
    if vs_r2.enabled() and approved_catalog():
        packs = Pack.objects.filter(
            is_deleted=False,
            user__username=PUBLISHER,
            vs_artist__isnull=False,
            vs_r2_release__cover="",
        ).exclude(vs_r2_release__cover_disabled=True)
        for pack_id in packs.values_list("pk", flat=True).iterator():
            find_vs_cover.delay(pack_id)


@shared_task(
    queue="async_tasks_queue",
    rate_limit="10/m",
    retry_backoff=True,
    max_retries=3,
    autoretry_for=(requests.RequestException, BotoCoreError, ClientError),
)
def find_vs_cover(pack_id):
    from sounds.multitrack import manifest_for

    pack = Pack.objects.select_related("user", "vs_artist").filter(pk=pack_id, is_deleted=False).first()
    if (
        not pack
        or pack.user.username != PUBLISHER
        or not pack.vs_artist_id
        or not pack.vs_r2_release
        or pack.vs_r2_release.get("cover")
        or pack.vs_r2_release.get("cover_disabled")
        or not manifest_for(pack)
    ):
        return
    title, artist = pack.vs_title, pack.vs_artist.name
    if VSArtist.objects.filter(normalized_name=pack.vs_artist.normalized_name).exclude(pk=pack.vs_artist_id).exists():
        return
    catalog = approved_catalog()
    if not title or not artist or not catalog or not vs_r2.enabled():
        return
    response = requests.get(
        "https://itunes.apple.com/search",
        params={
            "term": f"{title} {artist}",
            "country": "BR",
            "media": "music",
            "entity": "song",
            "limit": 20,
        },
        timeout=(3, 6),
    )
    response.raise_for_status()
    entry = approved_match(title, artist, response.json().get("results", []), catalog)
    if not entry:
        logger.info("No unambiguous approved cover for VS %s", pack_id)
        return
    key = entry.get("key", "")
    if (
        not isinstance(entry.get("source"), str)
        or not entry["source"].strip()
        or not isinstance(key, str)
        or not re.fullmatch(r"vs-assets/[0-9a-f]{64}/cover\.jpg", key)
    ):
        logger.warning("Invalid approved cover reference for VS %s", pack_id)
        return
    try:
        remote = vs_r2.client().get_object(Bucket=vs_r2.bucket(), Key=key)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            logger.warning("Approved cover is missing in R2 for VS %s", pack_id)
            return
        raise
    with remote["Body"] as body:
        data = body.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != key.split("/")[1]:
        logger.warning("Approved cover differs from its R2 reference for VS %s", pack_id)
        return
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as image:
            if image.size != (640, 640):
                raise ValueError("Expected a 640x640 JPEG")
            image.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        logger.warning("Invalid approved JPEG for VS %s", pack_id)
        return
    with transaction.atomic():
        current = (
            Pack.objects.select_for_update(of=("self",))
            .select_related("user", "vs_artist")
            .filter(pk=pack_id, is_deleted=False)
            .first()
        )
        if (
            not current
            or current.user_id != pack.user_id
            or current.user.username != PUBLISHER
            or current.vs_title != title
            or current.vs_artist_id != pack.vs_artist_id
            or current.vs_artist.name != artist
            or not current.vs_r2_release
            or not manifest_for(current)
            or current.vs_r2_release.get("cover")
            or current.vs_r2_release.get("cover_disabled")
        ):
            return
        activate_release(current, {**current.vs_r2_release, "cover": key, "cover_source": entry["source"]})


def save_cover(pack, image):
    from sounds.multitrack import preview_root

    target = preview_root() / str(pack.pk) / "cover.jpg"
    if image is None:
        if pack.vs_r2_release:
            activate_release(pack, {**pack.vs_r2_release, "cover": "", "cover_source": "", "cover_disabled": True})
            return
        target.unlink(missing_ok=True)
        return
    try:
        with Image.open(image, formats=("JPEG", "PNG", "WEBP")) as original:
            if original.width * original.height > 20_000_000:
                raise CommandError("Image exceeds 20 megapixels.")
            # Keep edge lettering and portraits inside the square artwork.
            artwork = ImageOps.exif_transpose(original).convert("RGB")
            cover = ImageOps.pad(artwork, (640, 640), color=(17, 17, 29))
        if pack.vs_r2_release:
            with TemporaryDirectory() as scratch:
                path = Path(scratch) / "cover.jpg"
                cover.save(path, "JPEG", quality=85)
                digest = vs_r2.checksum(path)
                key = f"vs-assets/{digest}/cover.jpg"
                vs_r2.upload_file(key, path, digest)
            activate_release(pack, {**pack.vs_r2_release, "cover": key, "cover_source": "", "cover_disabled": False})
            return
        with NamedTemporaryFile(dir=target.parent, suffix=".jpg", delete=False) as temporary:
            temporary_path = Path(temporary.name)
        try:
            cover.save(temporary_path, "JPEG", quality=85)
            temporary_path.chmod(0o644)
            temporary_path.replace(target)
        finally:
            temporary_path.unlink(missing_ok=True)
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise CommandError("Could not read or save the cover image.") from error
