import fcntl
import json
import logging
import os
import shutil
import time
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import normalize
from uuid import UUID, uuid4

from billiard.exceptions import SoftTimeLimitExceeded
from botocore.exceptions import BotoCoreError, ClientError
from celery import shared_task
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from kombu.exceptions import OperationalError

from sounds import vs_r2
from sounds.models import VSImport
from sounds.vs_import_archive import (
    MAX_ZIP_BYTES, ImportRejected, check_space, copy_bounded, extract_archive,
)


logger = logging.getLogger(__name__)
PART_BYTES = 32 * 1024 * 1024
ACTIVE = ("uploading", "queued", "processing")
QUEUE = "vs_export_queue"
SESSION_LIFETIME = timedelta(hours=24)
STALE_WORK = timedelta(minutes=25)
MAX_SESSIONS = 4
MAX_ATTEMPTS = 2
CATALOG_PUBLISHER = "free-vs-gospel"


def storage_mode():
    mode = getattr(settings, "VS_IMPORT_STORAGE", "")
    if mode == "local" or (mode == "r2" and vs_r2.enabled()):
        return mode
    return ""


def can_import(user):
    return bool(storage_mode() and settings.UPLOAD_AND_DESCRIPTION_ENABLED and user.has_perm("sounds.add_pack"))


def work_root():
    root = Path(settings.UPLOADS_PATH) / ".vs-import"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def work_path(job):
    return work_root() / job.pk.hex


def destination(job):
    return Path(settings.UPLOADS_PATH) / str(job.user_id) / f"VS-{job.pk.hex}"


def pending_tracks(job):
    folder = destination(job)
    return [path for name in job.tracks if Path(name).name == name
            and (path := folder / name).is_file() and not path.is_symlink()]


def review_job(request, job_id, *, lock=False):
    if not settings.UPLOAD_AND_DESCRIPTION_ENABLED or not (request.user.is_staff and request.user.is_superuser):
        raise PermissionDenied
    try:
        job_id = UUID(job_id)
    except (ValueError, TypeError, AttributeError):
        raise Http404
    jobs = VSImport.objects.select_related("user")
    if lock:
        jobs = jobs.select_for_update(of=("self",))
    return get_object_or_404(jobs, pk=job_id, state="ready", user__username=CATALOG_PUBLISHER)


def description_job(request, session_key_prefix, *, lock=False):
    job_id = request.session.get(f"{session_key_prefix}-describe_vs_import")
    return review_job(request, job_id, lock=lock) if job_id else None


def object_key(job):
    return f"vs-incoming/{job.pk.hex}.zip"


def part_sizes(job):
    full, rest = divmod(job.size, PART_BYTES)
    return [PART_BYTES] * full + ([rest] if rest else [])


def r2_object(job):
    return {"Bucket": vs_r2.bucket(), "Key": object_key(job)}


def multipart(job):
    return {**r2_object(job), "UploadId": job.remote_id}


def verify_remote_size(job):
    head = vs_r2.client().head_object(**r2_object(job))
    if head["ContentLength"] != job.size or head["Metadata"].get("vs-import") != job.pk.hex:
        raise ImportRejected("size")


def complete_upload(job):
    sizes = part_sizes(job)
    if job.source == "local":
        for number, size in enumerate(sizes, 1):
            part = work_path(job) / f"{number}.part"
            if not part.is_file() or part.stat().st_size != size:
                raise ImportRejected("parts")
        return
    if not job.remote_id:
        raise ImportRejected("parts")
    client = vs_r2.client()
    try:
        result = client.list_parts(**multipart(job))
    except ClientError as error:
        if error.response["Error"]["Code"] != "NoSuchUpload":
            raise
        verify_remote_size(job)  # A completion response can be lost after R2 commits.
        return
    parts = result.get("Parts", [])
    if result.get("IsTruncated") or [(p["PartNumber"], p["Size"]) for p in parts] != list(enumerate(sizes, 1)):
        raise ImportRejected("parts")
    client.complete_multipart_upload(**multipart(job), MultipartUpload={
        "Parts": [{"PartNumber": part["PartNumber"], "ETag": part["ETag"]} for part in parts],
    })
    verify_remote_size(job)


def report(job):
    return JsonResponse({
        "id": job.pk, "filename": job.filename, "size": job.size, "state": job.state, "error": job.error,
        "tracks": len(job.tracks), "notes": job.notes if job.state == "ready" else "",
        "url": reverse("vs-import-job", args=[job.pk]),
        "part_bytes": PART_BYTES, "local": job.source == "local",
    })


@never_cache
@require_http_methods(["GET", "POST"])
def start(request):
    if not can_import(request.user):
        return JsonResponse({"error": "permission"}, status=403)
    if request.method == "GET":
        job = (VSImport.objects.filter(user=request.user, state__in=ACTIVE).first()
               or VSImport.objects.filter(user=request.user).order_by("-updated").first())
        return report(job) if job else JsonResponse({"state": ""})
    try:
        data = json.loads(request.body)
        size, filename = data["size"], normalize("NFC", data["filename"])
        name_bytes = len(filename.encode("utf-8"))
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "archive"}, status=400)
    if (not filename.lower().endswith(".zip") or not 4 < name_bytes <= 180
            or any(ord(character) < 32 or character in "/\\" for character in filename)):
        return JsonResponse({"error": "archive"}, status=400)
    if type(size) is not int or not 0 < size <= MAX_ZIP_BYTES:
        return JsonResponse({"error": "size"}, status=413)
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [74139201])
            reserved = VSImport.objects.filter(cleaned=False)
            if reserved.filter(user=request.user).exists() or reserved.count() >= MAX_SESSIONS:
                return JsonResponse({"error": "busy"}, status=409)
            job = VSImport.objects.create(user=request.user, size=size, filename=filename,
                                          source=storage_mode(), expires=timezone.now() + SESSION_LIFETIME)
            if job.source == "local":
                check_space(work_root(), size)
    except ImportRejected as error:
        return JsonResponse({"error": str(error)}, status=507)
    except (ClientError, BotoCoreError, OSError):
        logger.warning("Unable to create a VS import session", exc_info=True)
        return JsonResponse({"error": "storage"}, status=503)
    return report(job)


def submit(task, *args):
    try:
        task.apply_async(args=args, queue=QUEUE, retry=False)
    except OperationalError:
        logger.warning("VS import is waiting for the queue to recover")


@never_cache
@require_http_methods(["GET", "POST"])
def job_status(request, job_id):
    if not can_import(request.user):
        return JsonResponse({"error": "permission"}, status=403)
    if request.method == "GET":
        job = VSImport.objects.filter(pk=job_id, user=request.user).first()
        return report(job) if job else JsonResponse({"error": "missing"}, status=404)
    try:
        data = json.loads(request.body)
        action = data["action"]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "archive"}, status=400)
    signing = None
    try:
        with transaction.atomic():
            job = VSImport.objects.select_for_update().filter(pk=job_id, user=request.user).first()
            if not job:
                return JsonResponse({"error": "missing"}, status=404)
            if job.state != "uploading":
                return report(job)
            if job.expires <= timezone.now() or action == "cancel":
                job.state = "canceled"
                job.save(update_fields=["state", "updated"])
                transaction.on_commit(lambda: submit(clean_imports))
            elif action == "part" and job.source == "r2":
                number = data.get("part")
                sizes = part_sizes(job)
                if type(number) is not int or not 1 <= number <= len(sizes):
                    raise ImportRejected("parts")
                client = vs_r2.client()
                if not job.remote_id:
                    job.remote_id = client.create_multipart_upload(
                        **r2_object(job), ContentType="application/zip", Metadata={"vs-import": job.pk.hex},
                    )["UploadId"]
                    job.save(update_fields=["remote_id"])
                signing = {**multipart(job), "PartNumber": number, "ContentLength": sizes[number - 1]}
            elif action == "complete":
                complete_upload(job)
                job.state = "queued"
                job.save(update_fields=["state", "updated"])
                transaction.on_commit(lambda: submit(run_import, str(job.pk)))
            else:
                return JsonResponse({"error": "archive"}, status=400)
        if signing:
            return JsonResponse({"put": client.generate_presigned_url("upload_part", Params=signing, ExpiresIn=900)})
    except ImportRejected as error:
        return JsonResponse({"error": str(error)}, status=400)
    except (ClientError, BotoCoreError, OSError):
        logger.warning("VS import storage operation failed", exc_info=True)
        return JsonResponse({"error": "storage"}, status=503)
    return report(job)


@require_http_methods(["PUT"])
def local_part(request, job_id, number):
    if storage_mode() != "local" or not can_import(request.user):
        return JsonResponse({"error": "permission"}, status=403)
    with transaction.atomic():
        job = VSImport.objects.select_for_update().filter(pk=job_id, user=request.user, source="local").first()
        if not job or job.state != "uploading" or job.expires <= timezone.now():
            return JsonResponse({"error": "missing"}, status=404)
        sizes = part_sizes(job)
        if not 1 <= number <= len(sizes) or request.META.get("CONTENT_LENGTH") != str(sizes[number - 1]):
            return JsonResponse({"error": "parts"}, status=400)
        root = work_path(job)
        root.mkdir(exist_ok=True, mode=0o700)
        temporary = root / f"{uuid4().hex}.tmp"
        try:
            check_space(root, sizes[number - 1])
            with temporary.open("xb") as output:
                written = copy_bounded(request, output, sizes[number - 1], time.monotonic() + 120)
            if written != sizes[number - 1]:
                raise ImportRejected("parts")
            temporary.replace(root / f"{number}.part")
        except ImportRejected as error:
            return JsonResponse({"error": str(error)}, status=400)
        except OSError:
            return JsonResponse({"error": "storage"}, status=503)
        finally:
            temporary.unlink(missing_ok=True)
    return JsonResponse({"state": "uploaded"})


def stage_archive(job, archive):
    check_space(archive.parent, job.size)
    deadline = time.monotonic() + 600
    with archive.open("xb") as output:
        if job.source == "r2":
            result = vs_r2.client().get_object(**r2_object(job))
            with result["Body"] as stream:
                if result["ContentLength"] != job.size or result["Metadata"].get("vs-import") != job.pk.hex:
                    raise ImportRejected("size")
                if copy_bounded(stream, output, job.size, deadline) != job.size:
                    raise ImportRejected("size")
        else:
            for number, size in enumerate(part_sizes(job), 1):
                with (work_path(job) / f"{number}.part").open("rb") as part:
                    if copy_bounded(part, output, size, deadline) != size:
                        raise ImportRejected("size")


def clean_files(job):
    if job.source == "r2" and job.remote_id:
        client = vs_r2.client()
        try:
            client.abort_multipart_upload(**multipart(job))
        except ClientError as error:
            if error.response["Error"]["Code"] != "NoSuchUpload":
                raise
        client.delete_object(**r2_object(job))
    path = work_path(job)
    if path.is_dir():
        shutil.rmtree(path)
    VSImport.objects.filter(pk=job.pk).update(cleaned=True)


def dispatch_previews(job):
    from general.tasks import process_before_description

    for index, name in enumerate(job.tracks[job.dispatched:], job.dispatched + 1):
        path = destination(job) / name
        if path.is_file():
            process_before_description.apply_async(kwargs={"audio_file_path": str(path)}, retry=False)
        VSImport.objects.filter(pk=job.pk).update(dispatched=index)


def close_job(job, state, error=""):
    job.state = state
    job.error = error
    job.save(update_fields=["state", "error", "updated"])
    try:
        clean_files(job)
    except (BotoCoreError, ClientError, OSError):
        logger.warning("VS import %s has deferred cleanup", job.pk, exc_info=True)
    if state == "ready":
        try:
            dispatch_previews(job)
        except OperationalError:
            logger.warning("VS import %s has deferred previews", job.pk, exc_info=True)


def moved_to_description(job):
    return bool(job.tracks and destination(job).is_dir())


@shared_task(name="sounds.vs_import.run", soft_time_limit=1100, time_limit=1200)
def run_import(job_id):
    with (work_root() / ".worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # The maintenance task reschedules queued work.
        with transaction.atomic():
            job = VSImport.objects.select_for_update().filter(pk=job_id, state="queued").first()
            if not job:
                return
            job.state = "processing"
            job.attempts += 1
            job.save(update_fields=["state", "attempts", "updated"])
        if moved_to_description(job):
            close_job(job, "ready")
            return
        if job.expires <= timezone.now():
            close_job(job, "canceled")
            return
        if job.attempts > MAX_ATTEMPTS:
            close_job(job, "failed", "timeout")
            return

        target = destination(job)
        failure = ""
        try:
            work = work_path(job)
            work.mkdir(exist_ok=True, mode=0o700)
            # Keep the uploaded parts when clearing an interrupted extraction.
            for leftover in work.glob("extract-*"):
                if leftover.is_dir():
                    shutil.rmtree(leftover)
            with TemporaryDirectory(dir=work, prefix="extract-") as scratch:
                scratch = Path(scratch)
                archive = scratch / "source.zip"
                stage_archive(job, archive)
                tracks_dir = scratch / "tracks"
                tracks_dir.mkdir()
                job.tracks, job.notes = extract_archive(archive, tracks_dir)
                job.save(update_fields=["tracks", "notes"])
                target.parent.mkdir(parents=True, exist_ok=True)
                tracks_dir.replace(target)
        except ImportRejected as error:
            failure = str(error)
        except SoftTimeLimitExceeded:
            failure = "timeout"
        except (OSError, BotoCoreError, ClientError):
            logger.warning("VS import %s could not be read or written", job.pk, exc_info=True)
            failure = "storage"
        if not failure or moved_to_description(job):
            close_job(job, "ready")
        else:
            close_job(job, "failed", failure)


@shared_task(name="sounds.vs_import.clean")
def clean_imports():
    now = timezone.now()
    with (work_root() / ".worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with transaction.atomic():
            expired = VSImport.objects.select_for_update(skip_locked=True).filter(
                state__in=["uploading", "queued"], expires__lte=now,
            ).values_list("pk", flat=True)
            VSImport.objects.filter(pk__in=list(expired)).update(state="canceled", updated=now)
        for job in VSImport.objects.filter(state="processing", updated__lt=now - STALE_WORK):
            if moved_to_description(job):
                close_job(job, "ready")
            elif job.expires <= now:
                close_job(job, "canceled")
            elif job.attempts >= MAX_ATTEMPTS:
                close_job(job, "failed", "timeout")
            else:
                job.state = "queued"
                job.save(update_fields=["state", "updated"])
        for job in VSImport.objects.exclude(state__in=ACTIVE).filter(cleaned=False)[:16]:
            try:
                clean_files(job)
            except (OSError, BotoCoreError, ClientError):
                logger.warning("VS import %s cleanup deferred", job.pk, exc_info=True)
        for job in VSImport.objects.filter(state="ready", updated__gte=now - SESSION_LIFETIME):
            if job.dispatched < len(job.tracks):
                try:
                    dispatch_previews(job)
                except OperationalError:
                    break
        old = VSImport.objects.exclude(state__in=ACTIVE).filter(cleaned=True, updated__lt=now - timedelta(days=7))
        retained = [job.pk for job in old.filter(state="ready").only("id", "user_id", "tracks").iterator()
                    if pending_tracks(job)]
        old.exclude(pk__in=retained).delete()
        for path in work_root().iterdir():
            if path.is_dir() and len(path.name) == 32 and all(c in "0123456789abcdef" for c in path.name):
                if not VSImport.objects.filter(pk=path.name).exists():
                    shutil.rmtree(path)
    for pk in VSImport.objects.filter(state="queued").values_list("pk", flat=True)[:MAX_SESSIONS]:
        submit(run_import, str(pk))
