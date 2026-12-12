import json
from pathlib import Path

from django.conf import settings
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_safe

from sounds.models import Pack, Sound


def preview_root():
    return Path(settings.DATA_PATH) / "multitrack"


def manifest_for(pack):
    path = preview_root() / str(pack.pk) / "manifest.json"
    if not path.is_file() or pack.is_deleted:
        return None
    manifest = json.loads(path.read_text(encoding="utf-8"))
    ids = {stem["id"] for stem in manifest["stems"]}
    if ids != set(Sound.public.filter(pack=pack).values_list("id", flat=True)):
        return None
    manifest["base"] = reverse("vs-catalog") + f"preview/{pack.pk}/{manifest['version']}/"
    return manifest


@require_safe
def catalog(request):
    query = request.GET.get("q", "").strip()[:120]
    ids = [int(p.parent.name) for p in preview_root().glob("*/manifest.json") if p.parent.name.isdecimal()]
    packs = Pack.objects.filter(pk__in=ids, is_deleted=False, name__icontains=query).select_related("user")
    return render(request, "sounds/vs_catalog.html", {"packs": [p for p in packs if manifest_for(p)], "query": query})


@require_safe
def preview(request, pack_id, version, sound_id, chunk):
    pack = Pack.objects.filter(pk=pack_id, is_deleted=False).first()
    manifest = manifest_for(pack) if pack else None
    if not manifest or version != manifest["version"] or not 0 <= chunk < manifest["chunks"]:
        raise Http404
    if sound_id not in {stem["id"] for stem in manifest["stems"]}:
        raise Http404
    relative = f"{pack_id}/{version}/{sound_id}/{chunk}.flac"
    if not (preview_root() / relative).is_file():
        raise Http404
    response = HttpResponse(content_type="audio/flac")
    response["X-Accel-Redirect"] = f"/secret/multitrack/{relative}"
    response["Cache-Control"] = "no-store"
    return response
