import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.cache import caches
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from django.views.decorators.http import require_GET, require_http_methods
from redis.exceptions import RedisError

from sounds.models import Pack, Sound, VSDownloadQueueItem, VSExportRequest
from sounds.multitrack import manifest_for
from sounds.vs_original import current_r2_archive, original_archive
from utils.vs_audio import CONTENT_TYPES


def items_for(user):
    return VSDownloadQueueItem.objects.filter(
        user=user, created__gt=timezone.now() - timedelta(hours=24), pack__is_deleted=False
    ).order_by("pk")


def has_supported_originals(pack):
    manifest = manifest_for(pack)
    if not manifest:
        return False
    sounds = Sound.public.filter(pack=pack).select_related("user", "license").in_bulk()
    if set(sounds) != {stem["id"] for stem in manifest["stems"]} or any(
        sound.type not in CONTENT_TYPES for sound in sounds.values()
    ):
        return False
    if pack.vs_r2_release:
        return bool(current_r2_archive(pack, manifest, sounds))
    return original_archive(pack, manifest, sounds)[0].is_file()


def valid_items(user):
    from sounds.vs_exports import current_job, current_state

    now = timezone.now()
    for item in items_for(user).select_related("pack__user", "export"):
        try:
            if item.export_id:
                job, _ = current_job(item.pack_id, item.export_id)
                if current_state(job, now) != "ready":
                    continue
            elif not has_supported_originals(item.pack):
                continue
        except Http404:
            continue
        yield item


def resume_key(user, export, original_key):
    if export:
        return f"vs-transfer-started:{user.pk}:{export.pk}:{export.updated.isoformat()}"
    if original_key:
        return f"vs-transfer-original:{user.pk}:{original_key}"


def can_resume(request, export, original_key):
    key = resume_key(request.user, export, original_key)
    if key is None or not request.headers.get("Range", "").startswith("bytes="):
        return False
    try:
        return bool(caches["abuse"].get(key))
    except RedisError:
        return False


def dispatch(request, pack, export=None, *, original_key=None):
    """Reserve the proxy slot before serving or accounting for a ZIP."""
    signed_ticket = request.headers.get("X-VS-Ticket")
    if signed_ticket:
        try:
            ticket = signing.loads(signed_ticket, salt="vs-transfer", max_age=60)
        except signing.BadSignature:
            raise Http404
        if ticket != [request.user.pk, request.path]:
            raise Http404
    head = next(valid_items(request.user), None)
    if head and (head.pack_id != pack.pk or head.export_id != getattr(export, "pk", None)):
        if not can_resume(request, export, original_key):
            return HttpResponse(gettext("Another ZIP is ahead in your download queue."), status=429)
    if signed_ticket:
        return None
    ticket = signing.dumps([request.user.pk, request.path], salt="vs-transfer")
    response = HttpResponse()
    response["X-Accel-Redirect"] = f"/secret/vs-transfer/{request.user.pk}{request.path}?ticket={ticket}"
    return response


def mark_started(user, pack, export=None, *, original_key=None):
    items_for(user).filter(pack=pack, export=export).delete()
    if key := resume_key(user, export, original_key):
        transaction.on_commit(lambda: caches["abuse"].set(key, True, 86400), robust=True)


@login_required
@require_GET
def slot(request):
    from sounds import vs_edge

    if vs_edge.enabled(request.user):
        return vs_edge.slot(request.user.pk)
    response = HttpResponse()
    response["X-Accel-Redirect"] = f"/secret/vs-slot/{request.user.pk}"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def queue(request):
    from sounds.vs_exports import current_job, current_state

    if request.method == "POST":
        get_user_model().objects.select_for_update(no_key=True).get(pk=request.user.pk)
    items = items_for(request.user)
    now = timezone.now()
    valid = list(valid_items(request.user))
    if request.method == "POST":
        pack_id = request.POST.get("pack", "")
        if not re.fullmatch(r"[0-9]{1,10}", pack_id):
            raise Http404
        pack = Pack.objects.filter(pk=pack_id, is_deleted=False).first()
        if not pack:
            raise Http404
        export = None
        if job_id := request.POST.get("export"):
            if not re.fullmatch(r"[0-9]{1,10}", job_id):
                raise Http404
            export, _ = current_job(pack.pk, job_id)
            if (
                current_state(export, now) != "ready"
                or not VSExportRequest.objects.filter(user=request.user, export=export).exists()
            ):
                raise Http404
        elif not has_supported_originals(pack):
            raise Http404
        if not any(item.pack_id == pack.pk and item.export_id == getattr(export, "pk", None) for item in valid):
            if len(valid) >= 5:
                return JsonResponse({"message": gettext("Your download queue is full.")}, status=429)
            valid.append(VSDownloadQueueItem.objects.create(user=request.user, pack=pack, export=export))
        items.exclude(pk__in=[item.pk for item in valid]).delete()
    response = JsonResponse(
        {
            "items": [
                {
                    "title": item.pack.name,
                    "semitones": item.export.semitones if item.export_id else 0,
                    "url": reverse("vs-export-download", args=[item.pack_id, item.export_id])
                    if item.export_id
                    else reverse("pack-download", args=[item.pack.user.username, item.pack_id]),
                }
                for item in valid
            ]
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response
