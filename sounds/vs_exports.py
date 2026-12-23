import hashlib
import json
import logging
import os
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile

from botocore.exceptions import BotoCoreError, ClientError
from celery import shared_task
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import connection, transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.translation import gettext
from django.views.decorators.http import require_GET, require_POST

from sounds import vs_r2
from sounds.models import (
    License,
    Pack,
    PackDownload,
    PackDownloadSound,
    Sound,
    VSDownloadQueueItem,
    VSExport,
    VSExportRequest,
)
from sounds.multitrack import archive_track_names, detail_url, manifest_for
from utils.download_limit import DownloadType, count_download_and_set_sentinel, new_download_blocked
from utils.vs_audio import CONTENT_TYPES, aac_timeline_filter

logger = logging.getLogger(__name__)
GIB = 1024**3
TTL = timedelta(days=90)
OLD_TTL = timedelta(hours=24)
NEW_FILE_GRACE = timedelta(minutes=10)
QUEUE = "vs_export_queue"
QUEUED_TTL = timedelta(minutes=130)
PROCESSING_TTL = timedelta(minutes=35)
CACHE_LOCK = 1398162777


class ExportStorageFull(Exception):
    pass


def minimum_free_bytes(volume_size):
    return (volume_size * settings.VS_EXPORT_MIN_FREE_PERCENT + 99) // 100


def export_root():
    root = Path(settings.DATA_PATH) / "vs-exports"
    root.mkdir(exist_ok=True)
    return root


def source_snapshot(pack, semitones):
    manifest = manifest_for(pack)
    if not manifest:
        raise Http404
    sounds = Sound.public.filter(pack=pack).select_related("user", "license").in_bulk()
    if set(sounds) != {stem["id"] for stem in manifest["stems"]}:
        raise Http404
    if any(sound.type not in CONTENT_TYPES for sound in sounds.values()):
        raise Http404
    if any(
        sound.license.abbreviation not in {"cc0", "by", "by-nc", License.VS_SITE_ABBREVIATION}
        for sound in sounds.values()
    ):
        raise Http404
    names = archive_track_names(pack, manifest, sounds)
    source = [
        (pk, label["label"], sounds[pk].crc, sounds[pk].filesize, sounds[pk].license_id, names[pk])
        for label in manifest["stems"]
        for pk in [label["id"]]
    ]
    profile = "mp3-cbr320-v2" if all(sound.type == "mp3" for sound in sounds.values()) else "original-formats-v1"
    key = hashlib.sha256(json.dumps([profile, pack.pk, manifest["version"], semitones, source]).encode()).hexdigest()
    return key, manifest, sounds, names


def enabled_pack(pack_id):
    if not getattr(settings, "VS_EXPORT_ENABLED", False):
        raise Http404
    return get_object_or_404(Pack, pk=pack_id, is_deleted=False)


def current_state(job, now):
    if job.state == "ready":
        if (job.cache_expires_at or job.updated + TTL) <= now:
            return "expired"
        if not job.r2_key and not (export_root() / f"{job.key}.zip").is_file():
            return "failed"
    elif job.state == "queued" and job.updated < now - QUEUED_TTL:
        return "failed"
    elif job.state == "processing" and job.updated < now - PROCESSING_TTL:
        return "failed"
    return job.state


def active_exports(now):
    return VSExport.objects.filter(
        Q(state="queued", updated__gte=now - QUEUED_TTL) | Q(state="processing", updated__gte=now - PROCESSING_TTL)
    )


def job_data(job):
    kwargs = {"pack_id": job.pack_id, "job_id": job.pk}
    state = current_state(job, timezone.now())
    data = {"state": state, "semitones": job.semitones, "status_url": reverse("vs-export-status", kwargs=kwargs)}
    data.update(tracks_done=job.tracks_done, tracks_total=job.tracks_total)
    if state == "ready":
        data["download_url"] = reverse("vs-export-download", kwargs=kwargs)
    return data


def job_json(job):
    response = JsonResponse(job_data(job))
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_GET
def user_exports(request):
    items = []
    if settings.VS_EXPORT_ENABLED:
        jobs = VSExport.objects.filter(vsexportrequest__user=request.user, pack__is_deleted=False).select_related(
            "pack"
        )
        for job in jobs.order_by("-updated", "-pk")[:30]:
            data = job_data(job)
            try:
                valid = source_snapshot(job.pack, job.semitones)[0] == job.key
            except Http404:
                valid = False
            if not valid:
                data["state"] = "expired"
                data.pop("download_url", None)
            items.append(
                {
                    **data,
                    "title": job.pack.name,
                    "pack": job.pack_id,
                    "vs_url": f"{detail_url(job.pack)}?tom={job.semitones}#download",
                }
            )
    response = JsonResponse({"items": items})
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
def create_export(request, pack_id):
    pack = enabled_pack(pack_id)
    value = request.POST.get("semitones")
    if value not in {str(i) for i in range(-6, 7) if i}:
        return JsonResponse({"message": gettext("Choose a pitch between −6 and +6 semitones.")}, status=400)
    if new_download_blocked(request, DownloadType.PACK, pack_id):
        return JsonResponse({"message": gettext("Download limit reached.")}, status=429)
    try:
        key, manifest, *_ = source_snapshot(pack, int(value))
    except Http404:
        return JsonResponse({"message": gettext("Pitch export is unavailable for this VS.")}, status=409)
    with transaction.atomic():
        # Serialize admission, including requests for different packs.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [1398162776])
        job = VSExport.objects.filter(key=key).select_for_update(no_key=True).first()
        now = timezone.now()
        state = current_state(job, now) if job else None
        if job and state == "ready" and job.r2_key:
            try:
                if vs_r2.object_metadata(job.r2_key) is None:
                    state = "failed"
                    job.r2_key = ""
                    job.state = state
                    job.save(update_fields=["r2_key", "state", "updated"])
            except (BotoCoreError, ClientError):
                return JsonResponse({"message": gettext("Could not prepare the VS export. Try again.")}, status=503)
        requests = VSExportRequest.objects.filter(user=request.user)
        if job and (state == "ready" or (state in {"queued", "processing"} and requests.filter(export=job).exists())):
            VSExportRequest.objects.get_or_create(user=request.user, export=job)
            return job_json(job)
        active = active_exports(now)
        if requests.filter(export__in=active).exists():
            return JsonResponse({"message": gettext("You already have an export in progress.")}, status=429)
        if job and state in {"queued", "processing"}:
            VSExportRequest.objects.get_or_create(user=request.user, export=job)
            return job_json(job)
        if active.count() >= 4:
            return JsonResponse({"message": gettext("The export queue is full. Try again later.")}, status=429)
        if job:
            if job.r2_key and not expire_cache_entry(job, export_root(), now):
                return JsonResponse({"message": gettext("Could not prepare the VS export. Try again.")}, status=503)
            VSExportRequest.objects.filter(export=job).delete()
            VSDownloadQueueItem.objects.filter(export=job).delete()
        job, _ = VSExport.objects.update_or_create(
            key=key,
            defaults={
                "pack": pack,
                "semitones": int(value),
                "state": "queued",
                "tracks_done": 0,
                "tracks_total": len(manifest["stems"]),
                "cache_expires_at": None,
                "last_downloaded_at": None,
                "r2_key": "",
            },
        )
        VSExportRequest.objects.get_or_create(user=request.user, export=job)
    try:
        render_export.apply_async(args=[job.pk, job.updated.isoformat()], queue=QUEUE)
    except Exception:
        logger.exception("Could not enqueue VS export %s", job.pk)
        VSExport.objects.filter(pk=job.pk, state="queued", updated=job.updated).update(state="failed")
        return JsonResponse({"message": gettext("Could not prepare the VS export. Try again.")}, status=503)
    return job_json(job)


def current_job(pack_id, job_id):
    pack = enabled_pack(pack_id)
    job = get_object_or_404(VSExport, pk=job_id, pack=pack)
    snapshot = source_snapshot(pack, job.semitones)
    if snapshot[0] != job.key:
        raise Http404
    return job, snapshot[2]


@login_required
@require_GET
def export_status(request, pack_id, job_id):
    job, _ = current_job(pack_id, job_id)
    if not VSExportRequest.objects.filter(user=request.user, export=job).exists():
        raise Http404
    return job_json(job)


@login_required
@require_GET
@transaction.atomic
def export_download(request, pack_id, job_id):
    job, sounds = current_job(pack_id, job_id)
    if not VSExportRequest.objects.filter(user=request.user, export=job).exists():
        raise Http404
    if current_state(job, timezone.now()) != "ready":
        raise Http404
    if new_download_blocked(request, DownloadType.PACK, pack_id):
        from utils.download_limit import download_limit_reached_response

        return download_limit_reached_response(request)
    from sounds import vs_download_queue, vs_edge

    if vs_edge.enabled(request.user):
        name = f"{Path(job.pack.friendly_filename()).stem} {job.semitones:+d} semitons.zip"
        return vs_edge.offer(request, job.pack, job.r2_key, name, job)

    if response := vs_download_queue.dispatch(request, job.pack, job):
        return response
    job = get_object_or_404(VSExport.objects.select_for_update(no_key=True), pk=job.pk, updated=job.updated)
    now = timezone.now()
    if current_state(job, now) != "ready":
        raise Http404
    filename = f"{Path(job.pack.friendly_filename()).stem} {job.semitones:+d} semitons.zip"
    disposition = content_disposition_header(True, filename)
    if job.r2_key:
        try:
            response = vs_r2.object_response(request, job.r2_key, "application/zip", disposition=disposition)
        except Http404:
            job.state = "failed"
            job.r2_key = ""
            job.save(update_fields=["state", "r2_key", "updated"])
            return HttpResponse(status=404, headers={"Cache-Control": "private, no-store"})
        if response.status_code >= 400:
            return response
    else:
        response = HttpResponse(content_type="application/zip")
        response["X-Accel-Redirect"] = f"/secret/vs-exports/{job.key}.zip"
    job.last_downloaded_at = now
    job.cache_expires_at = now + TTL
    job.save(update_fields=["last_downloaded_at", "cache_expires_at"])
    vs_download_queue.mark_started(request.user, job.pack, job)
    if count_download_and_set_sentinel(request, DownloadType.PACK, pack_id):
        download = PackDownload.objects.create(pack_id=pack_id, user=request.user)
        PackDownloadSound.objects.bulk_create(
            [
                PackDownloadSound(pack_download=download, sound=sound, license_id=sound.license_id)
                for sound in sounds.values()
            ]
        )
    response["Content-Disposition"] = disposition
    response["Cache-Control"] = "private, no-store"
    return response


def run(*args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180).stdout


def ffmpeg(*args):
    return run("ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-y", *map(str, args))


def probe(path):
    data = json.loads(
        run(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=sample_rate,channels,duration_ts,time_base,duration",
            "-of",
            "json",
            str(path),
        )
    )["streams"][0]
    return int(data["sample_rate"]), int(data["channels"]), float(data["duration"])


def legacy_mp3_trim(path, rate):
    packets = json.loads(
        run(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-read_intervals",
            "%+#1",
            "-show_entries",
            "packet_side_data=skip_samples",
            "-of",
            "json",
            str(path),
        )
    )["packets"]
    if any(side.get("skip_samples") for packet in packets for side in packet.get("side_data_list", [])):
        return 0
    # REAPER skips this priming delay on legacy MPEG-1 streams without gapless metadata.
    return 1105 if rate in {32000, 44100, 48000} else 0


def expire_cache_entry(job, root, now):
    try:
        if job.r2_key:
            vs_r2.client().delete_object(Bucket=vs_r2.bucket(), Key=job.r2_key)
            job.r2_key = ""
        (root / f"{job.key}.zip").unlink(missing_ok=True)
    except (OSError, BotoCoreError, ClientError):
        logger.warning("Could not remove cached VS export %s", job.pk, exc_info=True)
        return False
    job.state = "expired"
    job.updated = now
    job.save(update_fields=["state", "updated", "r2_key"])
    return True


@shared_task
@transaction.atomic
def clean_exports():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [CACHE_LOCK])
    now = timezone.now()
    root = export_root()
    cutoff = now - OLD_TTL
    ready = VSExport.objects.filter(state="ready")
    for job in (
        ready.filter(cache_expires_at__isnull=True)
        .select_related("pack")
        .order_by("pk")
        .select_for_update(of=("self",), no_key=True)
    ):
        try:
            current = source_snapshot(job.pack, job.semitones)[0] == job.key
        except Http404:
            current = False
        job.cache_expires_at = job.updated + (TTL if current else OLD_TTL)
        job.save(update_fields=["cache_expires_at"])
    for job in ready.filter(cache_expires_at__lte=now).order_by("pk").select_for_update(no_key=True):
        expire_cache_entry(job, root, now)
    ready_keys = set(ready.filter(r2_key="").values_list("key", flat=True))
    for path in root.iterdir():
        if path.suffix == ".zip" and path.stem in ready_keys:
            continue
        try:
            modified = timezone.datetime.fromtimestamp(path.stat().st_mtime, tz=cutoff.tzinfo)
        except FileNotFoundError:
            continue
        if modified < cutoff:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
    stale = VSExport.objects.exclude(state="ready").filter(updated__lt=cutoff)
    for job in stale.exclude(r2_key="").select_for_update(no_key=True):
        if expire_cache_entry(job, root, now):
            job.delete()
    stale.filter(r2_key="").delete()
    VSDownloadQueueItem.objects.filter(created__lt=cutoff).delete()
    reserve_cache_space(root, 0, 0, reclaim_partial=True)


@transaction.atomic
def reserve_cache_space(root, archive_size, free_needed, *, replacing=None, evict=True, reclaim_partial=False):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [CACHE_LOCK])
    files = {}
    for path in root.glob("*.zip"):
        if path.stem != replacing:
            try:
                files[path.stem] = path.stat().st_size
            except FileNotFoundError:
                continue
    volume = shutil.disk_usage(root)
    limit = volume.total * settings.VS_EXPORT_CACHE_PERCENT // 100
    free_needed += minimum_free_bytes(volume.total)
    available = volume.free
    cached_size = sum(files.values())
    need = max(cached_size + archive_size - limit, free_needed - available)
    if need <= 0:
        return True
    now = timezone.now()
    candidates = list(
        VSExport.objects.filter(state="ready", r2_key="", key__in=files, updated__lt=now - NEW_FILE_GRACE)
        .filter(Q(last_downloaded_at__isnull=True) | Q(last_downloaded_at__lt=now - OLD_TTL))
        .order_by(Coalesce("last_downloaded_at", "updated"), "pk")
        .select_for_update(no_key=True)
    )
    if sum(files[job.key] for job in candidates) < need and not reclaim_partial:
        return False
    if not evict and available >= free_needed:
        return True
    for job in candidates:
        if expire_cache_entry(job, root, now):
            cached_size -= files[job.key]
            if (not evict or cached_size + archive_size <= limit) and shutil.disk_usage(root).free >= free_needed:
                return True
    return False


@shared_task(soft_time_limit=1740, time_limit=1800)
def render_export(job_id, queued_at=None):
    queued = VSExport.objects.filter(pk=job_id, state="queued")
    if queued_at is not None:
        queued = queued.filter(updated=queued_at)
    if not queued.update(state="processing", updated=timezone.now()):
        return
    try:
        job = VSExport.objects.select_related("pack").get(pk=job_id)
        key, manifest, sounds, names = source_snapshot(job.pack, job.semitones)
        if key != job.key:
            raise ValueError("Export sources changed")
        clean_exports()
        root = export_root()
        release = job.pack.vs_r2_release
        if release:
            download_bytes = sum(
                track["size"]
                for track in release["tracks"]
                if track["id"] in sounds and vs_r2.matches_source(track, sounds[track["id"]])
            )
            volume = shutil.disk_usage(root)
            if volume.free < download_bytes + minimum_free_bytes(volume.total):
                raise ExportStorageFull
        with vs_r2.original_paths(job.pack, sounds, root) as originals:
            build_export(job, manifest, sounds, names, root, originals)
    except ExportStorageFull:
        VSExport.objects.filter(pk=job_id).update(state="cache_full", updated=timezone.now())
    except Exception:
        logger.exception("VS export %s failed", job_id)
        VSExport.objects.filter(pk=job_id).update(state="failed", updated=timezone.now())


def build_export(job, manifest, sounds, names, root, originals):
    job_id = job.pk
    store_in_r2 = vs_r2.enabled() and os.environ.get("FREEVS_R2_STORE_EXPORTS") != "0"
    sources = {pk: probe(str(path)) for pk, path in originals.items()}
    copied = {stem["id"] for stem in manifest["stems"] if stem["label"].strip().casefold() in {"clique", "guia"}}
    archive_bytes = {}
    scratch_bytes = {}
    for pk, (rate, channels, duration) in sources.items():
        audio_type = sounds[pk].type
        if audio_type in {"mp3", "m4a"}:
            bytes_per_second = 40000
        elif audio_type in {"wav", "aiff"}:
            bytes_per_second = rate * channels * 3
        else:
            bytes_per_second = rate * channels * 4
        archive_bytes[pk] = (sounds[pk].filesize if pk in copied else int((duration + 1) * bytes_per_second)) + 1024
        scratch_bytes[pk] = 0 if pk in copied else int(rate * channels * (duration + 1) * 11)
    # Avoid expanding 16-bit PCM beyond the ZIP limit. Keep the usual 24-bit
    # output for smaller exports and never reduce a higher precision source.
    pcm16 = set()
    if sum(archive_bytes.values()) > 2 * GIB:
        for pk, (rate, channels, duration) in sources.items():
            if pk in copied or sounds[pk].type not in {"wav", "aiff"}:
                continue
            codec = run(
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "csv=p=0",
                str(originals[pk]),
            ).strip()
            if codec in {b"pcm_s16le", b"pcm_s16be"}:
                pcm16.add(pk)
                archive_bytes[pk] = int((duration + 1) * rate * channels * 2) + 1024
    estimate = sum(archive_bytes.values())
    if estimate > 2 * GIB:
        raise ExportStorageFull
    required = estimate + max(scratch_bytes.values())
    volume = shutil.disk_usage(root)
    if store_in_r2:
        fits = volume.free >= required + minimum_free_bytes(volume.total)
    else:
        fits = reserve_cache_space(root, estimate, required, replacing=job.key, evict=False)
    if not fits:
        raise ExportStorageFull
    with TemporaryDirectory(dir=root) as directory:
        work = Path(directory)
        target = work / "export.zip"
        with ZipFile(target, "w", compression=ZIP_STORED) as archive:
            for number, stem in enumerate(manifest["stems"], 1):
                pk = stem["id"]
                volume = shutil.disk_usage(root)
                if volume.free < minimum_free_bytes(volume.total) + archive_bytes[pk] + scratch_bytes[pk]:
                    raise ExportStorageFull
                original = str(originals[pk])
                audio_type = sounds[pk].type
                decoded, shifted, encoded = work / "decoded.wav", work / "shifted.wav", work / f"track.{audio_type}"
                if pk in copied:
                    archive.write(original, names[pk])
                else:
                    trim = legacy_mp3_trim(original, sources[pk][0]) if audio_type == "mp3" else 0
                    timeline = aac_timeline_filter(original) if audio_type == "m4a" else f"atrim=start_sample={trim}"
                    ffmpeg("-i", original, "-map", "0:a:0", "-af", timeline, "-c:a", "pcm_s24le", decoded)
                    rate, channels, duration = probe(decoded)
                    frames = round(rate * duration)
                    run("rubberband", "--no-threads", "--pitch", str(job.semitones), str(decoded), str(shifted))
                    if abs(probe(shifted)[2] - duration) > 0.05:
                        raise ValueError("Unexpected shifted duration")
                    options = {
                        "mp3": (
                            "-ar",
                            rate if rate in {32000, 44100, 48000} else 44100,
                            "-c:a",
                            "libmp3lame",
                            "-b:a",
                            "320k",
                            "-write_xing",
                            "1",
                        ),
                        "m4a": ("-c:a", "aac", "-b:a", "256k"),
                        "wav": ("-c:a", "pcm_s16le" if pk in pcm16 else "pcm_s24le"),
                        "aiff": ("-c:a", "pcm_s16be" if pk in pcm16 else "pcm_s24be"),
                        "flac": ("-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"),
                    }[audio_type]
                    ffmpeg("-i", shifted, "-af", f"apad,atrim=end_sample={frames}", "-ac", channels, *options, encoded)
                    archive.write(encoded, names[pk])
                VSExport.objects.filter(pk=job.pk).update(tracks_done=number, tracks_total=len(manifest["stems"]))
                for path in (decoded, shifted, encoded):
                    path.unlink(missing_ok=True)
        with ZipFile(target) as archive:
            if archive.testzip() is not None or archive.namelist() != list(names.values()):
                raise ValueError("Invalid VS archive")
        job.pack.refresh_from_db()
        actual_size = target.stat().st_size
        if source_snapshot(job.pack, job.semitones)[0] != job.key or actual_size > 2 * GIB:
            raise ValueError("Export sources or size changed")
        if store_in_r2:
            namespace = os.environ["FREEVS_R2_EXPORT_NAMESPACE"]
            digest = vs_r2.checksum(target)
            key = f"vs-exports/{namespace}/{job.key}/{digest}.zip"
            VSExport.objects.filter(pk=job.pk).update(r2_key=key)
            vs_r2.upload_file(key, target, digest)
            job.r2_key = key
        with transaction.atomic():
            if job.r2_key:
                job.state = "ready"
                job.cache_expires_at = timezone.now() + TTL
                job.save(update_fields=["r2_key", "state", "updated", "cache_expires_at"])
                return
            if reserve_cache_space(root, actual_size, 0, replacing=job.key):
                os.replace(target, root / f"{job.key}.zip")
                job.state = "ready"
                job.cache_expires_at = timezone.now() + TTL
                job.save(update_fields=["state", "updated", "cache_expires_at"])
                return
        raise ExportStorageFull
