import hashlib
import mimetypes
import os
import re
import shutil
import zlib
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.http import FileResponse, Http404, HttpResponse
from django.utils.cache import get_conditional_response
from django.utils.http import http_date

from utils.audioprocessing import get_sound_type
from utils.vs_audio import CONTENT_TYPES


def enabled():
    return os.environ.get("FREEVS_R2_ENABLED") == "1"


def stage_uploads():
    return enabled() and os.environ.get("FREEVS_R2_STAGE_UPLOADS") != "0"


def prefix_for(pack, version):
    release = pack.vs_r2_release
    if release and release["manifest"]["version"] == version:
        return release["prefix"]
    return None


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


@lru_cache(maxsize=1)
def client():
    account = os.environ["FREEVS_R2_ACCOUNT_ID"]
    return boto3.client(
        "s3", endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        region_name="auto", aws_access_key_id=os.environ["FREEVS_R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["FREEVS_R2_SECRET_ACCESS_KEY"],
        config=Config(s3={"addressing_style": "path"}),
    )


def bucket():
    return os.environ["FREEVS_R2_BUCKET"]


def object_metadata(key):
    try:
        return client().head_object(Bucket=bucket(), Key=key)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        return None


def matches_source(track, sound):
    return (track["md5"], track["crc"], track["size"]) == (sound.md5, sound.crc, sound.filesize)


def track_key(sound):
    if not sound.pack_id or not (release := sound.pack.vs_r2_release):
        return None
    for track in release["tracks"]:
        if track["id"] == sound.pk:
            return track.get("key") or f'{release["prefix"]}/{track["original"]}'
    return None


def copy_track(key, destination):
    with client().get_object(Bucket=bucket(), Key=key)["Body"] as source:
        shutil.copyfileobj(source, destination)


def upload_file(key, path, digest=None):
    digest = digest or checksum(path)
    connection = client()
    try:
        obj = connection.head_object(Bucket=bucket(), Key=key)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        connection.upload_file(str(path), bucket(), key, ExtraArgs={
            "ContentType": mimetypes.guess_type(path)[0] or "application/octet-stream",
            "Metadata": {"sha256": digest},
        })
        obj = connection.head_object(Bucket=bucket(), Key=key)
    if obj["ContentLength"] != path.stat().st_size or obj["Metadata"].get("sha256") != digest:
        raise ValueError(f"R2 object differs from the source: {key}")


def store_original(path, digest=None):
    path = Path(path)
    audio_type = get_sound_type(str(path))
    if audio_type not in CONTENT_TYPES:
        raise ValueError("Unsupported VS audio format.")
    digest = digest or checksum(path)
    key = f"vs-originals/{digest}.{audio_type}"
    upload_file(key, path, digest)
    return key


@contextmanager
def original_paths(pack, sounds, directory=None, *, release=None):
    release = pack.vs_r2_release if release is None else release
    if not release:
        yield {pk: Path(sound.locations("path")) for pk, sound in sounds.items()}
        return
    with TemporaryDirectory(dir=directory) as scratch:
        paths = {}
        for track in release["tracks"]:
            pk = track["id"]
            if pk not in sounds or not matches_source(track, sounds[pk]):
                continue
            path = Path(scratch) / f"{pk}.{sounds[pk].type}"
            key = track.get("key") or f'{release["prefix"]}/{track["original"]}'
            client().download_file(bucket(), key, str(path))
            if checksum(path) != track["sha256"]:
                raise ValueError(f"Invalid original for sound {pk}")
            paths[pk] = path
        for pk, sound in sounds.items():
            if pk not in paths:
                source = Path(sound.locations("path"))
                crc = 0
                size = 0
                with source.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        size += len(block)
                        crc = zlib.crc32(block, crc)
                if (f"{crc:08x}", size) != (sound.crc, sound.filesize):
                    raise ValueError(f"Replacement original differs from the metadata for sound {pk}")
                paths[pk] = source
        yield paths


def requested_range(request, metadata):
    """Return a single normalized range, or None for a full response."""
    if request.method != "GET":
        return None
    value = request.headers.get("If-Range")
    if value:
        modified = metadata.get("LastModified")
        if value != metadata.get("ETag") and (not modified or value != http_date(modified.timestamp())):
            return None
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", request.headers.get("Range", ""))
    if not match or not any(match.groups()):
        return None
    low, high = match.groups()
    size = metadata["ContentLength"]
    start = int(low) if low else max(0, size - int(high))
    end = min(int(high), size - 1) if low and high else size - 1
    if start >= size or start > end:
        raise ValueError("Unsatisfiable byte range.")
    return f"bytes={start}-{end}"


def object_response(request, key, content_type, *, disposition=None, revalidate=False):
    params = {"Bucket": bucket(), "Key": key}
    accelerate = disposition and request.method == "GET" and os.environ.get("FREEVS_R2_ACCELERATE") == "1"
    conditional = revalidate and (request.headers.get("If-None-Match") or request.headers.get("If-Modified-Since"))
    metadata = None
    try:
        if accelerate or request.method == "HEAD" or request.headers.get("Range") or conditional:
            metadata = object_metadata(key)
            if metadata is None:
                raise Http404
            if conditional:
                etag = metadata.get("ETag")
                modified = metadata.get("LastModified")
                last_modified = int(modified.timestamp()) if modified is not None else None
                response = get_conditional_response(request, etag=etag, last_modified=last_modified)
                if response is not None:
                    response["Cache-Control"] = "private, no-store"
                    if response.status_code == 304:
                        if etag:
                            response["ETag"] = etag
                        if last_modified is not None:
                            response["Last-Modified"] = http_date(last_modified)
                    return response
            try:
                byte_range = requested_range(request, metadata)
            except ValueError:
                response = HttpResponse(status=416)
                response["Content-Range"] = f'bytes */{metadata["ContentLength"]}'
                response["Cache-Control"] = "private, no-store"
                return response
            if accelerate:
                signed = urlsplit(client().generate_presigned_url(
                    "get_object", Params={**params, "ResponseContentDisposition": disposition}, ExpiresIn=60,
                ))
                selector = byte_range.removeprefix("bytes=") if byte_range else "full"
                response = HttpResponse(content_type=content_type)
                response["X-Accel-Redirect"] = f"/secret/r2/{selector}/{signed.hostname}{signed.path}?{signed.query}"
                response["Cache-Control"] = "private, no-store"
                return response
            if byte_range:
                params["Range"] = byte_range
        if request.method == "HEAD":
            obj = metadata
            response = HttpResponse(content_type=content_type)
        else:
            obj = client().get_object(**params)
            response = FileResponse(
                obj["Body"], content_type=content_type, status=206 if "ContentRange" in obj else 200
            )
    except ClientError as error:
        status = error.response["ResponseMetadata"]["HTTPStatusCode"]
        if status == 404:
            raise Http404 from error
        return HttpResponse(status=416 if status == 416 else 502)
    except BotoCoreError:
        return HttpResponse(status=502)
    response["Content-Length"] = obj["ContentLength"]
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, no-store"
    if "ETag" in obj:
        response["ETag"] = obj["ETag"]
    if "LastModified" in obj:
        response["Last-Modified"] = http_date(obj["LastModified"].timestamp())
    if "ContentRange" in obj:
        response["Content-Range"] = obj["ContentRange"]
    return response
