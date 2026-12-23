import hmac
import json
import os
import re
import secrets
from datetime import timedelta
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from sounds.models import Pack, PackDownload, PackDownloadSound, Sound, VSExport, VSExportRequest
from utils.download_limit import DownloadType, count_download_and_set_sentinel


def configured():
    return bool(os.environ.get("FREEVS_EDGE_ORIGIN") and os.environ.get("FREEVS_EDGE_SECRET"))


def enabled(user=None):
    candidate = os.environ.get("FREEVS_EDGE_CANARY_USER", "")
    return configured() and (not candidate or getattr(user, "username", None) == candidate)


def slot(account):
    try:
        origin = urlsplit(os.environ["FREEVS_EDGE_ORIGIN"])
        if origin.scheme != "https" or not origin.hostname:
            return HttpResponse(status=503)
        connection = HTTPSConnection(origin.hostname, origin.port, timeout=4)
    except ValueError:
        return HttpResponse(status=503)
    try:
        connection.request(
            "GET",
            f"{origin.path.rstrip('/')}/status/{account}",
            headers={
                "Authorization": "Bearer " + os.environ["FREEVS_EDGE_SECRET"],
                "User-Agent": "FreeVSGospel-Django/1.0",
            },
        )
        with connection.getresponse() as response:
            return HttpResponse(
                response.read(),
                status=response.status,
                content_type="application/json",
                headers={"Cache-Control": "private, no-store"},
            )
    except (HTTPException, OSError):
        return HttpResponse(status=503)
    finally:
        connection.close()


def offer(request, pack, key, filename, export=None):
    if not key or request.method != "GET":
        return HttpResponse(status=503)
    from sounds.vs_download_queue import valid_items

    first = next(valid_items(request.user), None)
    if first and (first.pack_id, first.export_id) != (pack.pk, getattr(export, "pk", None)):
        return HttpResponse(status=429)
    code = secrets.token_urlsafe(24)
    grant = {
        "id": code,
        "account": request.user.pk,
        "pack": pack.pk,
        "export": getattr(export, "pk", None),
        "key": key,
        "filename": filename,
    }
    caches["abuse"].set(f"edge-grant:{code}", grant, 60)
    return HttpResponse(
        status=303,
        headers={
            "Location": f"{os.environ['FREEVS_EDGE_ORIGIN'].rstrip('/')}/start/{code}",
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


@csrf_exempt
@require_POST
@transaction.atomic
def control(request):
    secret = os.environ.get("FREEVS_EDGE_SECRET")
    if not configured() or not hmac.compare_digest(
        request.headers.get("Authorization", "").encode(), f"Bearer {secret}".encode()
    ):
        return HttpResponse(status=403)
    try:
        payload = json.loads(request.body)
        code = payload["id"]
        action = payload["action"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{32}", code) or action not in ("redeem", "started", "resume"):
            raise ValueError
    except (TypeError, KeyError, ValueError):
        return HttpResponse(status=400)
    cache = caches["abuse"]
    if action == "redeem":
        grant = cache.get(f"edge-grant:{code}")
        if not grant or not cache.add(f"edge-redeemed:{code}", True, 120):
            return HttpResponse(status=404)
        cache.set(f"edge-receipt:{code}", grant, 86400)
        return JsonResponse(grant, headers={"Cache-Control": "private, no-store"})
    grant = cache.get(f"edge-receipt:{code}")
    if not grant:
        return HttpResponse(status=404)
    user = get_user_model().objects.select_for_update().filter(pk=grant["account"], is_active=True).first()
    pack = Pack.objects.filter(pk=grant["pack"], is_deleted=False).first()
    if not user or not pack:
        return HttpResponse(status=404)
    started = cache.get(f"edge-started:{code}")
    if action == "resume" and not started:
        return HttpResponse(status=404)
    export = None
    if grant["export"]:
        from sounds.vs_exports import current_state, source_snapshot

        export = (
            VSExport.objects.select_for_update()
            .filter(pk=grant["export"], pack=pack, state="ready", r2_key=grant["key"])
            .first()
        )
        if not export or not VSExportRequest.objects.filter(user=user, export=export).exists():
            return HttpResponse(status=404)
        try:
            snapshot_key, *_ = source_snapshot(pack, export.semitones)
        except Http404:
            return HttpResponse(status=404)
        if current_state(export, timezone.now()) != "ready" or export.key != snapshot_key:
            return HttpResponse(status=404)
    else:
        from sounds.multitrack import manifest_for
        from sounds.vs_original import current_r2_archive

        release = pack.vs_r2_release
        manifest = manifest_for(pack) if release else None
        if not manifest:
            return HttpResponse(status=404)
        sounds = (
            Sound.public.filter(pack=pack).select_related("user", "license").in_bulk()
            if release.get("archive_identity")
            else {}
        )
        if grant["key"] != current_r2_archive(pack, manifest, sounds):
            return HttpResponse(status=404)
    if started:
        return HttpResponse(status=204)
    request.user = user
    from sounds.vs_download_queue import mark_started, valid_items

    first = next(valid_items(user), None)
    if first and (first.pack_id, first.export_id) != (pack.pk, grant["export"]):
        return HttpResponse(status=409)
    if export:
        export.last_downloaded_at = timezone.now()
        export.cache_expires_at = export.last_downloaded_at + timedelta(days=90)
        export.save(update_fields=["last_downloaded_at", "cache_expires_at"])
    mark_started(user, pack, export, original_key=grant["key"])
    if count_download_and_set_sentinel(request, DownloadType.PACK, pack.pk):
        download = PackDownload.objects.create(pack=pack, user=user)
        PackDownloadSound.objects.bulk_create(
            [
                PackDownloadSound(pack_download=download, sound=sound, license_id=sound.license_id)
                for sound in Sound.public.filter(pack=pack)
            ]
        )
    transaction.on_commit(lambda: cache.set(f"edge-started:{code}", True, 86400))
    return HttpResponse(status=204)
