import hashlib
import mimetypes
import os
import re
import shutil
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.http import FileResponse, Http404, HttpResponse


def enabled():
    return os.environ.get("FREEVS_R2_ENABLED") == "1"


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
    digest = digest or checksum(path)
    key = f"vs-originals/{digest}.mp3"
    upload_file(key, path, digest)
    return key


@contextmanager
def original_paths(pack, sounds, directory=None):
    if not pack.vs_r2_release:
        yield {pk: Path(sound.locations("path")) for pk, sound in sounds.items()}
        return
    release = pack.vs_r2_release
    with TemporaryDirectory(dir=directory) as scratch:
        paths = {}
        for track in release["tracks"]:
            pk = track["id"]
            if pk not in sounds:
                continue
            path = Path(scratch) / f"{pk}.mp3"
            key = track.get("key") or f'{release["prefix"]}/{track["original"]}'
            client().download_file(bucket(), key, str(path))
            if checksum(path) != track["sha256"]:
                raise ValueError(f"Invalid original for sound {pk}")
            paths[pk] = path
        for pk, sound in sounds.items():
            if pk not in paths:
                paths[pk] = Path(sound.locations("path"))
        yield paths


def object_response(request, key, content_type, *, disposition=None):
    params = {"Bucket": os.environ["FREEVS_R2_BUCKET"], "Key": key}
    if disposition and request.method == "GET" and os.environ.get("FREEVS_R2_ACCELERATE") == "1":
        try:
            client().head_object(**params)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                raise Http404 from error
            return HttpResponse(status=502)
        except BotoCoreError:
            return HttpResponse(status=502)
        signed = urlsplit(client().generate_presigned_url(
            "get_object", Params={**params, "ResponseContentDisposition": disposition}, ExpiresIn=60,
        ))
        response = HttpResponse(content_type=content_type)
        response["X-Accel-Redirect"] = f"/secret/r2/{signed.hostname}{signed.path}?{signed.query}"
        response["Cache-Control"] = "private, no-store"
        return response
    requested_range = request.headers.get("Range", "")
    if (request.method != "HEAD" and not request.headers.get("If-Range")
            and re.fullmatch(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)", requested_range)):
        params["Range"] = requested_range
    try:
        if request.method == "HEAD":
            obj = client().head_object(**params)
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
    if "ContentRange" in obj:
        response["Content-Range"] = obj["ContentRange"]
    return response
