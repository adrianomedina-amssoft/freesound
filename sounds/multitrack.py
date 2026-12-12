import json
from pathlib import Path

from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseRedirect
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
    manifest["base"] = reverse("vs-catalog-legacy") + f"preview/{pack.pk}/{manifest['version']}/"
    return manifest


def vs_packs():
    ids = [int(p.parent.name) for p in preview_root().glob("*/manifest.json") if p.parent.name.isdecimal()]
    return Pack.objects.filter(pk__in=ids, is_deleted=False).select_related("user")


def vs_cards(packs):
    cards = []
    for pack in packs:
        if manifest := manifest_for(pack):
            version = manifest["version"]
            ready = (preview_root() / str(pack.pk) / version / "mix.mp3").is_file()
            cards.append({
                "pack": pack,
                "mix": reverse("vs-mix", args=[pack.pk, version]) if ready else "",
                "seconds": manifest["duration"],
                "wave": reverse("vs-mix-display", args=[pack.pk, version, "wave.png"])
                        if (preview_root() / str(pack.pk) / version / "wave.png").is_file() else "",
                "spectrum": reverse("vs-mix-display", args=[pack.pk, version, "spectrum.jpg"])
                            if (preview_root() / str(pack.pk) / version / "spectrum.jpg").is_file() else "",
                "duration": f'{int(manifest["duration"]) // 60}:{int(manifest["duration"]) % 60:02d}',
            })
    return cards


@require_safe
def catalog(request):
    query = request.GET.get("q", "").strip()[:120]
    return render(request, "sounds/vs_catalog.html", {
        "cards": vs_cards(vs_packs().filter(name__icontains=query)), "query": query,
    })


@require_safe
def legacy_catalog(request):
    query = request.GET.urlencode()
    return HttpResponseRedirect(reverse("vs-catalog") + (f"?{query}" if query else ""))


@require_safe
def mix(request, pack_id, version, display="mix.mp3"):
    content_types = {"mix.mp3": "audio/mpeg", "wave.png": "image/png", "spectrum.jpg": "image/jpeg"}
    if display not in content_types:
        raise Http404
    pack = Pack.objects.filter(pk=pack_id, is_deleted=False).first()
    manifest = manifest_for(pack) if pack else None
    if not manifest or version != manifest["version"]:
        raise Http404
    relative = f"{pack_id}/{version}/{display}"
    if not (preview_root() / relative).is_file():
        raise Http404
    response = HttpResponse(content_type=content_types[display])
    response["X-Accel-Redirect"] = f"/secret/multitrack/{relative}"
    response["Cache-Control"] = "no-store"
    return response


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
