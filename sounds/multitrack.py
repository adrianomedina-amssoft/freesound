import hashlib
import json
import math
import re
import unicodedata
from itertools import islice
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.sites.models import Site
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Avg, Case, CharField, Func, Prefetch, Q, Value, When
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, HttpResponsePermanentRedirect, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext
from django.views.decorators.http import require_POST, require_safe

from comments.forms import CommentForm
from follow import follow_utils
from fscollections.models import Collection
from sounds import vs_r2
from sounds.models import CollectionPack, Pack, PackComment, PackRating, Sound, VSArtist, normalize_vs_artist
from utils.download_limit import user_download_limit_reached
from utils.vs_audio import mix_filename, segment_extension


def preview_root():
    return Path(settings.DATA_PATH) / "multitrack"


def manifest_for(pack):
    path = preview_root() / str(pack.pk) / "manifest.json"
    if pack.is_deleted:
        return None
    try:
        manifest = (
            pack.vs_r2_release.get("manifest") if pack.vs_r2_release else json.loads(path.read_text(encoding="utf-8"))
        )
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(manifest, dict) or not isinstance(manifest.get("version"), str):
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", manifest["version"]):
        return None
    if manifest.get("preview_codec") not in (None, "opus"):
        return None
    for key in ("duration", "seconds", "gain"):
        value = manifest.get(key)
        if type(value) not in (float, int) or not 0 < value <= 2**31 or not math.isfinite(value):
            return None
    chunks = manifest.get("chunks")
    stems = manifest.get("stems")
    if type(chunks) is not int or chunks != math.ceil(manifest["duration"] / manifest["seconds"]):
        return None
    if (
        not isinstance(stems, list)
        or not stems
        or any(
            not isinstance(stem, dict) or type(stem.get("id")) is not int or not isinstance(stem.get("label"), str)
            for stem in stems
        )
    ):
        return None
    ids = {stem["id"] for stem in stems}
    public_ids = (
        {sound.pk for sound in pack.catalog_sounds}
        if hasattr(pack, "catalog_sounds")
        else set(Sound.public.filter(pack=pack).values_list("id", flat=True))
    )
    if len(ids) != len(stems) or ids != public_ids:
        return None
    base = reverse("vs-catalog-legacy") + f"preview/{pack.pk}/{manifest['version']}/"
    return {**manifest, "base": base}


def vs_packs():
    ids = [
        int(path.parent.name)
        for path in preview_root().glob("*/manifest.json")
        if re.fullmatch(r"[0-9]{1,10}", path.parent.name)
    ]
    return Pack.objects.filter(Q(pk__in=ids) | ~Q(vs_r2_release={}), is_deleted=False).select_related(
        "user",
        "vs_artist",
    )


def media_revision(key):
    return hashlib.sha256(key.encode()).hexdigest()


def media_url(route, args, key):
    url = reverse(route, args=args)
    return f"{url}?v={media_revision(key)}" if key else url


def mix_asset_key(release, display):
    if not release:
        return ""
    if display == "cover.jpg":
        return release.get("cover", "")
    if key := release.get("assets", {}).get(display):
        return key
    prefix = release.get("prefix")
    return f"{prefix}/preview/{display}" if prefix else ""


def public_media_response(request, key, content_type, *, revision_key=None):
    versioned = request.META.get("QUERY_STRING") == f"v={media_revision(revision_key or key)}"
    response = vs_r2.object_response(request, key, content_type, revalidate=versioned)
    if versioned and response.status_code in (200, 206, 304):
        response["Cache-Control"] = "public, max-age=300, s-maxage=900"
    return response


def wave_directory(pack, manifest):
    # stage_vs_r2 publishes the entire version directory, including temporary files.
    return preview_root() / str(pack.pk) / "waves" / manifest["version"]


def wave_sources(pack, manifest):
    name = mix_filename(manifest)
    mix = mix_asset_key(pack.vs_r2_release, name)
    if not mix:
        stat = (preview_root() / str(pack.pk) / manifest["version"] / name).stat()
        mix = f"{name}:{stat.st_size}:{stat.st_mtime_ns}"
    checksums = {t["id"]: t["sha256"] for t in pack.vs_r2_release.get("tracks", [])}
    return {"mix": mix, "stems": [[s["id"], checksums.get(s["id"])] for s in manifest["stems"]]}


def local_waves(pack, manifest):
    base = wave_directory(pack, manifest)
    try:
        info = json.loads((base / "waves.json").read_text())
        if info["sources"] != wave_sources(pack, manifest):
            return {}
        return {
            role: info[role]
            for role in ("main", "stems", "meter", "png")
            if re.fullmatch(r"[a-f0-9]{64}" + (r"\.png" if role == "png" else r"\.wave"), info.get(role, ""))
            and (base / info[role]).is_file()
        }
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def wave_urls(pack, manifest):
    args = [pack.pk, manifest["version"]]
    assets = pack.vs_r2_release.get("assets", {})
    remote = {
        role: media_url("vs-mix-display", [*args, name], assets[name])
        for role in ("main", "stems", "meter")
        if (name := role + ".wave") in assets
    }
    if len(remote) == 3:
        return remote
    return {
        **remote,
        **{
            role: reverse("vs-mix-display", args=[*args, filename])
            for role, filename in local_waves(pack, manifest).items()
        },
    }


def cover_url(pack, version):
    key = mix_asset_key(pack.vs_r2_release, "cover.jpg")
    if not key and (pack.vs_r2_release or not (preview_root() / str(pack.pk) / "cover.jpg").is_file()):
        return ""
    return media_url("vs-mix-display", [pack.pk, version, "cover.jpg"], key)


def vs_cards(packs):
    cards = []
    for pack in packs:
        if manifest := manifest_for(pack):
            version = manifest["version"]
            release = pack.vs_r2_release
            mix_name = mix_filename(manifest)
            ready = bool(release) or (preview_root() / str(pack.pk) / version / mix_name).is_file()
            args = [pack.pk, version]
            waves = wave_urls(pack, manifest)
            cards.append(
                {
                    "waves": waves,
                    "pack": pack,
                    "detail_url": detail_url(pack),
                    "manifest": manifest,
                    "cover": cover_url(pack, version),
                    "title": pack.vs_title,
                    "artist": str(pack.vs_artist) if pack.vs_artist_id else gettext("Unknown artist"),
                    "artist_url": reverse("vs-catalog") + "?" + urlencode({"artista": pack.vs_artist_id})
                    if pack.vs_artist_id
                    else "",
                    "mix": media_url(
                        "vs-mix", args, mix_asset_key(release, mix_name) or str(manifest.get("loudness", ""))
                    )
                    if ready
                    else "",
                    "mix_is_opus": manifest.get("preview_codec") == "opus",
                    "seconds": manifest["duration"],
                    "wave": waves.get("png")
                    or (
                        media_url("vs-mix-display", [*args, "wave.png"], mix_asset_key(release, "wave.png"))
                        if release or (preview_root() / str(pack.pk) / version / "wave.png").is_file()
                        else ""
                    ),
                    "duration": f"{int(manifest['duration']) // 60}:{int(manifest['duration']) % 60:02d}",
                }
            )
    return cards


def detail_url(pack, anchor=""):
    slug = slugify(pack.name.replace("_", "-"))[:100].rstrip("-") or "vs"
    if slug == "interact":
        slug = "interact-vs"
    return reverse("vs-detail", args=[pack.pk, slug]) + anchor


def archive_track_names(pack, manifest, sounds, extension=None):
    def part(value, default, length):
        clean = re.sub(r'[.<>:"/\\|?*\x00-\x1f]', "-", unicodedata.normalize("NFC", value))
        return clean[:length].strip(" .") or default

    title = part(pack.vs_title, "VS", 40)
    publisher = part(pack.user.username, "publisher", 30)
    names = {}
    used = set()
    for stem in manifest["stems"]:
        sound = sounds[stem["id"]]
        label = part(stem["label"], "Track", 40)
        suffix = f" - {title} - {publisher}.{extension or sound.type}"
        name = label + suffix
        index = 2
        while name.casefold() in used:
            name = f"{label} ({index}){suffix}"
            index += 1
        names[sound.pk] = name
        used.add(name.casefold())
    return names


def collection_pack_track_ids(collection):
    return {
        stem["id"]
        for pack in Pack.objects.filter(collection_memberships__collection=collection, is_deleted=False)
        if (manifest := manifest_for(pack))
        for stem in manifest["stems"]
    }


def collection_sounds(collection):
    direct = Sound.objects.sounds_for_collection(collection.pk).order_by().values("pk")
    return (
        Sound.public.filter(Q(pk__in=direct) | Q(pk__in=collection_pack_track_ids(collection)))
        .select_related("user", "license")
        .order_by("pk")
    )


def user_collections(user):
    return Collection.objects.filter(Q(user=user) | Q(maintainers=user)).distinct()


def pack_details(request, card):
    pack = card["pack"]
    manifest = card["manifest"]
    if prefix := pack.vs_r2_release.get("prefix"):
        manifest["preview_revision"] = media_revision(prefix)
    sounds = Sound.public.filter(pack=pack).in_bulk()
    if sounds.keys() != {stem["id"] for stem in manifest["stems"]}:
        raise Http404
    # The audio manifest and Canvas rows share the published order, independent of the UI.
    rows = []
    for index, stem in enumerate(manifest["stems"]):
        sound = sounds[stem["id"]]
        stem["wave"] = sound.locations("display.wave.M.url")
        if key := pack.vs_r2_release.get("track_displays", {}).get(str(stem["id"]), {}).get("wave.png"):
            stem["wave"] = media_url("vs-track-display", [pack.pk, manifest["version"], stem["id"], "wave.png"], key)
        if 0 < sound.duration < manifest["duration"] - 0.002:
            stem["wave_width"] = f"{100 * sound.duration / manifest['duration']:.3f}"
        label = stem["label"].strip().casefold()
        stem["icon"] = (
            "strings"
            if label.startswith(("guitarra", "violão", "baixo"))
            else "keys"
            if label.startswith(("teclado", "órgão"))
            else "drums"
            if label.startswith(("bateria", "percussão"))
            else "click"
            if label == "clique"
            else "guide"
            if label == "guia"
            else "wave"
        )
        rows.append((index, stem))
    priority = {"click": 0, "guide": 1}
    rows.sort(key=lambda row: priority.get(row[1]["icon"], 2))
    formats = sorted({sound.type.upper() for sound in sounds.values()})
    rates = sorted({f"{sound.samplerate / 1000:g} kHz" for sound in sounds.values() if sound.samplerate})
    bitrates = sorted({f"{sound.bitrate} kbps" for sound in sounds.values() if sound.bitrate})
    channels = sorted({sound.channels for sound in sounds.values() if sound.channels})
    user = request.user
    export_enabled = getattr(settings, "VS_EXPORT_ENABLED", False)
    active_export_url = ""
    ready_export_url = ""
    if export_enabled and user.is_authenticated:
        from sounds.vs_exports import active_exports

        active_export = active_exports(timezone.now()).filter(pack=pack, vsexportrequest__user=user).first()
        if active_export:
            active_export_url = reverse("vs-export-status", args=[pack.pk, active_export.pk])
        else:
            from sounds.models import VSExport

            ready = VSExport.objects.filter(pack=pack, state="ready", vsexportrequest__user=user)
            selected = request.GET.get("tom", "")
            # Query strings decode a literal plus sign as a space.
            if re.fullmatch(r"[-+ ]?[1-6]", selected):
                ready = ready.filter(semitones=int(selected))
            ready_export = ready.order_by("-updated", "-pk").first()
            if ready_export:
                ready_export_url = reverse("vs-export-status", args=[pack.pk, ready_export.pk])
    collections = user_collections(user) if user.is_authenticated else Collection.objects.none()
    comments = Paginator(pack.vs_comments.select_related("user"), 15).get_page(request.GET.get("comments"))
    return {
        "pack": pack,
        "multitrack": manifest,
        "mix_card": card,
        "mixer_rows": rows,
        "export_enabled": export_enabled,
        "active_export_url": active_export_url,
        "ready_export_url": ready_export_url,
        "export_login": reverse("login") + "?" + urlencode({"next": card["detail_url"] + "?tom=0#download"}),
        "detail_url": card["detail_url"],
        "comments": comments,
        "can_moderate": user == pack.user or user.has_perm("comments.delete_comment"),
        "comment_form": CommentForm(request),
        "ratings": pack.vs_ratings.count(),
        "average": pack.vs_ratings.aggregate(average=Avg("rating"))["average"],
        "user_rating": pack.vs_ratings.filter(user=user).values_list("rating", flat=True).first()
        if user.is_authenticated
        else None,
        "collections": collections,
        "saved_collection_ids": set(
            pack.collection_memberships.filter(collection__in=collections).values_list("collection_id", flat=True)
        ),
        "formats": ", ".join(formats),
        "sample_rates": ", ".join(rates),
        "bitrates": ", ".join(bitrates),
        "channels": ", ".join(map(str, channels)),
        "original_bytes": sum(sound.filesize for sound in sounds.values()),
        "download_limit_reached": user_download_limit_reached(request) if user.is_authenticated else False,
        "is_following": user.is_authenticated and follow_utils.is_user_following_user(user, pack.user),
    }


def catalog_scope(request):
    packs = vs_packs().prefetch_related(
        Prefetch("sounds", queryset=Sound.public.only("id", "pack_id"), to_attr="catalog_sounds")
    )
    artist = None
    artist_id = request.GET.get("artista", "")
    if artist_id:
        if not artist_id.isascii() or not artist_id.isdecimal() or len(artist_id) > 10:
            raise Http404
        artist = get_object_or_404(VSArtist, pk=int(artist_id))
        packs = packs.filter(vs_artist=artist)
    return packs, artist


def qualified_artist_match(query):
    name, separator, qualifier = query.removesuffix(")").rpartition(" (")
    if not separator or not query.endswith(")"):
        return Q()
    return Q(
        vs_artist__normalized_name=normalize_vs_artist(name),
        vs_artist__normalized_qualifier=normalize_vs_artist(qualifier),
    )


def search_packs(packs, query, *, scoped=False, ranked=False):
    if not query:
        return packs
    legacy_title = Func("name", Value(" — "), Value(1), function="SPLIT_PART", output_field=CharField())
    # PostgreSQL NFD keeps punctuation and separates accents without requiring an extension.
    marks = "[\u0300-\u036f]"
    title = Func(Coalesce("vs_song_title", legacy_title), template="NORMALIZE(%(expressions)s, NFD)")
    search_title = Func(title, Value(marks), Value(""), Value("g"), function="REGEXP_REPLACE", output_field=CharField())
    plain_query = re.sub(marks, "", unicodedata.normalize("NFD", query)) or query
    match = Q(search_title__icontains=plain_query)
    normalized = normalize_vs_artist(query)
    if normalized and not scoped:
        match |= Q(vs_artist__normalized_name__contains=normalized) | qualified_artist_match(query)
    song, _, artist_name = plain_query.rpartition(" — ")
    if song and artist_name:
        artist_match = Q(vs_artist__normalized_name=normalize_vs_artist(artist_name)) | qualified_artist_match(
            artist_name
        )
        match |= Q(search_title__icontains=song) & artist_match
    packs = packs.alias(search_title=search_title).filter(match)
    if ranked:
        packs = packs.order_by(
            Case(
                When(search_title__iexact=plain_query, then=0),
                When(search_title__istartswith=plain_query, then=1),
                default=2,
            ),
            "search_title",
            "pk",
        )
    return packs


def visible_results(packs):
    for pack in packs.iterator(chunk_size=32):
        if manifest := manifest_for(pack):
            yield pack, manifest


@require_safe
def suggestions(request):
    query = request.GET.get("q", "").strip()[:120]
    params = {"q": query}
    artists, songs = [], []
    packs, artist = catalog_scope(request)
    packs = (
        packs.select_related(None)
        .select_related("vs_artist")
        .only("vs_artist", "vs_song_title", "name", "vs_r2_release", "is_deleted")
    )
    if artist:
        params["artista"] = artist.pk
    home = reverse("vs-catalog")
    if len(query) >= 2:
        name = normalize_vs_artist(query)
        if name and not artist:
            qualified = qualified_artist_match(query)
            matches = packs.filter(Q(vs_artist__normalized_name__contains=name) | qualified).order_by(
                Case(
                    When(Q(vs_artist__normalized_name=name) | qualified, then=0),
                    When(vs_artist__normalized_name__startswith=name, then=1),
                    default=2,
                ),
                "vs_artist__normalized_name",
                "vs_artist__normalized_qualifier",
                "vs_artist_id",
                "pk",
            )
            for pack, _ in visible_results(matches):
                pk = pack.vs_artist_id
                if artists and artists[-1]["id"] == pk:
                    artists[-1]["count"] += 1
                elif len(artists) == 3:
                    break
                else:
                    artists.append(
                        dict(id=pk, name=str(pack.vs_artist), count=1, url=home + "?" + urlencode({"artista": pk}))
                    )
        results = search_packs(packs, query, scoped=bool(artist), ranked=True)
        for pack, manifest in islice(visible_results(results), 5):
            songs.append(
                dict(
                    title=pack.vs_title,
                    artist=str(pack.vs_artist) if pack.vs_artist_id else gettext("Unknown artist"),
                    url=detail_url(pack),
                    cover=cover_url(pack, manifest["version"]),
                )
            )
    if artist and not songs and not any(visible_results(packs)):
        raise Http404
    return JsonResponse(dict(artists=artists, songs=songs, url=home + "?" + urlencode(params)))


@require_safe
def catalog(request):
    query = request.GET.get("q", "").strip()[:120]
    selected = request.GET.get("vs")
    if selected is not None:
        if not selected.isascii() or not selected.isdecimal() or len(selected) > 10:
            raise Http404
        cards = vs_cards(vs_packs().filter(pk=int(selected)))
        if not cards:
            raise Http404
        target = cards[0]["detail_url"]
        if "comments" in request.GET:
            target += "?" + urlencode({"comments": request.GET["comments"]})
        return HttpResponseRedirect(target)
    packs, artist = catalog_scope(request)
    cards = vs_cards(search_packs(packs, query, scoped=bool(artist)).order_by("-created", "-pk"))
    if artist and not cards and (not query or not any(visible_results(packs))):
        raise Http404
    return render(
        request,
        "sounds/vs_catalog.html",
        {
            "cards": cards,
            "query": query,
            "selected_artist": artist,
        },
    )


@require_safe
def detail(request, pack_id, slug=None):
    cards = vs_cards(Pack.objects.filter(pk=pack_id, is_deleted=False).select_related("user", "vs_artist"))
    if not cards:
        raise Http404
    card = cards[0]
    canonical_path = card["detail_url"]
    if request.path != canonical_path:
        query = request.GET.urlencode()
        target = canonical_path + (f"?{query}" if query else "")
        redirect = HttpResponsePermanentRedirect if slug is None else HttpResponseRedirect
        return redirect(target)
    context = pack_details(request, card)
    context["canonical_url"] = f"{request.scheme}://{Site.objects.get_current().domain}{canonical_path}"
    return render(request, "sounds/vs_detail.html", context)


@login_required
@require_POST
@transaction.atomic
def interact(request, pack_id):
    pack = Pack.objects.filter(pk=pack_id, is_deleted=False).first()
    if not pack or not manifest_for(pack):
        raise Http404
    user = request.user
    action = request.POST.get("action")
    anchor = "#interacoes"
    if action == "comment":
        form = CommentForm(request, request.POST)
        if form.is_valid():
            PackComment.objects.create(pack=pack, user=user, comment=form.cleaned_data["comment"])
            messages.success(request, gettext("Comment posted."))
        else:
            messages.error(request, " ".join(form.errors.get("comment", [])))
        anchor = "#comentarios"
    elif action == "delete-comment":
        selected = request.POST.get("comment", "")
        if not selected.isascii() or not selected.isdecimal() or len(selected) > 10:
            raise Http404
        comment = pack.vs_comments.filter(pk=int(selected)).first()
        if not comment:
            raise Http404
        if user not in (comment.user, pack.user) and not user.has_perm("comments.delete_comment"):
            raise PermissionDenied
        comment.delete()
        anchor = "#comentarios"
    elif action == "rating":
        value = request.POST.get("rating")
        if pack.user_id == user.pk:
            raise PermissionDenied
        if value not in {"1", "2", "3", "4", "5"}:
            raise Http404
        PackRating.objects.update_or_create(pack=pack, user=user, defaults={"rating": int(value)})
        messages.success(request, gettext("Rating saved."))
    elif action in {"save-pack", "remove-pack"}:
        selected = request.POST.get("collection", "")
        if selected == "-1" and action == "save-pack":
            collection, _ = Collection.objects.get_or_create(
                user=user,
                is_default_collection=True,
                defaults={"name": "My bookmarks"},
            )
            collection = Collection.objects.select_for_update().get(pk=collection.pk)
        elif selected.isascii() and selected.isdecimal() and len(selected) <= 10:
            collection = Collection.objects.select_for_update().filter(pk=int(selected)).first()
        else:
            raise Http404
        if not collection or not collection.user_is_owner_or_maintainer(user):
            raise PermissionDenied
        if action == "remove-pack":
            CollectionPack.objects.filter(collection=collection, pack=pack).delete()
            messages.success(request, gettext("VS removed from the collection."))
            if request.POST.get("return_to_collection") == "1":
                return HttpResponseRedirect(collection.get_absolute_url())
        elif not CollectionPack.objects.filter(collection=collection, pack=pack).exists():
            existing = set(collection_sounds(collection).values_list("pk", flat=True))
            included = set(Sound.public.filter(pack=pack).values_list("pk", flat=True))
            if len(existing | included) > settings.MAX_SOUNDS_PER_COLLECTION:
                messages.error(request, gettext("The VS exceeds the collection track limit."))
            else:
                CollectionPack.objects.create(collection=collection, pack=pack, user=user)
                messages.success(request, gettext("VS saved to the collection."))
    else:
        raise Http404
    return HttpResponseRedirect(detail_url(pack, anchor))


@require_safe
def retired_page(request):
    return HttpResponsePermanentRedirect(reverse("vs-catalog"))


@require_safe
def legacy_search(request):
    """Keep bookmarks useful without running a sound search or forwarding Solr parameters."""
    query = request.GET.get("q", "").strip()[:120]
    target = reverse("front-page")
    if query:
        target += "?" + urlencode({"q": query})
    else:
        field, _, value = request.GET.get("f", "").partition(":")
        value = value.removeprefix('"').removesuffix('"')
        if field == "username" and re.fullmatch(r"[\w.@+-]{1,150}", value):
            if get_user_model().objects.filter(username=value, is_active=True).exists():
                target = reverse("account", args=[value])
        elif field in ("pack_grouping", "collection") and (
            match := re.fullmatch(r'([0-9]{1,10})(?:_(?:[^"\\]|\\.)*)?', value)
        ):
            pk = int(match[1])
            if field == "collection":
                obj = Collection.objects.filter(pk=pk, public=True).first()
                if obj:
                    target = obj.get_absolute_url()
            else:
                pack = Pack.objects.select_related("user", "vs_artist").filter(pk=pk, is_deleted=False).first()
                if pack and Sound.public.filter(pack=pack).exists():
                    target = detail_url(pack) if manifest_for(pack) else pack.get_absolute_url()
    return HttpResponsePermanentRedirect(target)


@require_safe
def legacy_catalog(request):
    query = request.GET.urlencode()
    return HttpResponseRedirect(reverse("vs-catalog") + (f"?{query}" if query else ""))


@require_safe
def mix(request, pack_id, version, display=None):
    content_types = {
        "mix.mp3": "audio/mpeg",
        "mix.ogg": "audio/ogg",
        "wave.png": "image/png",
        "spectrum.jpg": "image/jpeg",
        "cover.jpg": "image/jpeg",
    }
    pack = Pack.objects.filter(pk=pack_id, is_deleted=False).first()
    manifest = manifest_for(pack) if pack else None
    if not manifest or version != manifest["version"]:
        raise Http404
    display = display or mix_filename(manifest)
    if display in ("main.wave", "stems.wave", "meter.wave"):
        key = pack.vs_r2_release.get("assets", {}).get(display)
        if not key:
            raise Http404
        response = public_media_response(request, key, "application/octet-stream")
        if response.status_code in (200, 206):
            response["Content-Encoding"] = "gzip"
        return response
    if display.endswith((".wave", ".png")) and display in local_waves(pack, manifest).values():
        try:
            data = (wave_directory(pack, manifest) / display).read_bytes()
        except OSError as error:
            raise Http404 from error
        if hashlib.sha256(data).hexdigest() != display.rsplit(".", 1)[0]:
            raise Http404
        if display.endswith(".png"):
            return HttpResponse(data, content_type="image/png")
        response = HttpResponse(data, content_type="application/octet-stream")
        response["Content-Encoding"] = "gzip"
        response["Cache-Control"] = "public, max-age=86400"
        return response
    if display not in content_types:
        raise Http404
    if vs_r2.prefix_for(pack, version):
        key = mix_asset_key(pack.vs_r2_release, display)
        if not key:
            raise Http404
        return public_media_response(request, key, content_types[display])
    relative = f"{pack_id}/cover.jpg" if display == "cover.jpg" else f"{pack_id}/{version}/{display}"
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
    extension = segment_extension(manifest)
    content_type = "audio/ogg" if extension == "ogg" else "audio/flac"
    if prefix := vs_r2.prefix_for(pack, version):
        if pack.vs_r2_release:
            sound_id = next(track["source_id"] for track in pack.vs_r2_release["tracks"] if track["id"] == sound_id)
        key = f"{prefix}/preview/{sound_id}/{chunk}.{extension}"
        return public_media_response(request, key, content_type, revision_key=prefix)
    relative = f"{pack_id}/{version}/{sound_id}/{chunk}.{extension}"
    if not (preview_root() / relative).is_file():
        raise Http404
    response = HttpResponse(content_type=content_type)
    response["X-Accel-Redirect"] = f"/secret/multitrack/{relative}"
    response["Cache-Control"] = "no-store"
    return response


@require_safe
def track_display(request, pack_id, version, sound_id, display):
    pack = Pack.objects.filter(pk=pack_id, is_deleted=False).first()
    manifest = manifest_for(pack) if pack else None
    if not manifest or manifest["version"] != version or sound_id not in {s["id"] for s in manifest["stems"]}:
        raise Http404
    key = pack.vs_r2_release.get("track_displays", {}).get(str(sound_id), {}).get(display)
    if not key:
        raise Http404
    return public_media_response(request, key, "image/png" if display == "wave.png" else "image/jpeg")
