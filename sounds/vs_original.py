import hashlib
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile, ZipInfo

from django.conf import settings
from django.core.management.base import CommandError
from django.utils.translation import override

from sounds import vs_r2
from sounds.multitrack import archive_track_names
from utils.vs_audio import CONTENT_TYPES


def validate_original_archive(path, names, credits, sounds):
    readme = "_readme_and_license.txt"
    try:
        with ZipFile(path) as archive:
            if archive.namelist() != [readme, *names.values()] or archive.read(readme) != credits.encode("utf-8"):
                raise CommandError("Original ZIP contents do not match this VS.")
            for pk, name in names.items():
                entry = archive.getinfo(name)
                if (entry.file_size, f"{entry.CRC:08x}") != (sounds[pk].filesize, sounds[pk].crc):
                    raise CommandError(f"Original track {pk} changed or is corrupt.")
            if archive.testzip() is not None:
                raise CommandError("Invalid original ZIP.")
    except (BadZipFile, OSError, RuntimeError, EOFError) as error:
        raise CommandError(f"Could not validate the original ZIP: {error}") from error


def original_archive(pack, manifest, sounds):
    names = archive_track_names(pack, manifest, sounds)
    with override("en"):
        credits = pack.get_attribution(sound_qs=list(sounds.values()), archive_names=names)
    entries = [(pk, name, sounds[pk].filesize, sounds[pk].crc) for pk, name in names.items()]
    key = hashlib.sha256(json.dumps([credits, entries], ensure_ascii=False).encode()).hexdigest()
    return Path(settings.DATA_PATH) / "packs" / "vs-original" / str(pack.pk) / f"{key}.zip", names, credits


def current_r2_archive(pack, manifest, sounds, *, target=None):
    release = pack.vs_r2_release
    if not release:
        return None
    if identity := release.get("archive_identity"):
        if set(sounds) != {stem["id"] for stem in manifest["stems"]}:
            return None
        target = target or original_archive(pack, manifest, sounds)[0]
        if target.stem != identity:
            return None
    return release.get("archive") or f'{release["prefix"]}/original.zip'


def build_original_archive(pack, manifest, sounds, originals=None, destination=None):
    if any(sound.type not in CONTENT_TYPES for sound in sounds.values()):
        raise CommandError("The VS contains an unsupported original audio format.")
    target, names, credits = original_archive(pack, manifest, sounds)
    if destination is not None:
        target = destination
    if target.is_file():
        try:
            validate_original_archive(target, names, credits, sounds)
        except CommandError:
            target.unlink(missing_ok=True)
        else:
            return target
    target.parent.mkdir(parents=True, exist_ok=True)
    required = sum(sound.filesize + 1024 for sound in sounds.values()) + len(credits.encode("utf-8"))
    if shutil.disk_usage(target.parent).free < required:
        raise CommandError("Not enough free space to prepare the original ZIP.")
    with TemporaryDirectory(dir=target.parent) as staging:
        temporary = Path(staging) / "original.zip"
        with ZipFile(temporary, "w") as archive:
            archive.writestr(ZipInfo("_readme_and_license.txt"), credits)
            for pk, name in names.items():
                source = originals[pk] if originals else sounds[pk].locations("path")
                entry = ZipInfo(name)
                entry.file_size = sounds[pk].filesize
                entry.external_attr = 0o100644 << 16
                with open(source, "rb") as track, archive.open(entry, "w") as output:
                    shutil.copyfileobj(track, output)
        validate_original_archive(temporary, names, credits, sounds)
        temporary.replace(target)
    return target


def reusable_remote_archive(pack, identity, sounds):
    active = pack.vs_r2_release
    if active.get("archive_identity") != identity:
        return None
    tracks = {track["id"]: track for track in active.get("tracks", [])}
    if tracks.keys() != sounds.keys() or any(not vs_r2.matches_source(track, sounds[pk]) for pk, track in tracks.items()):
        return None
    key = active.get("archive") or ""
    if not (match := re.fullmatch(r"vs-assets/([a-f0-9]{64})/original\.zip", key)):
        return None
    remote = vs_r2.object_metadata(key)
    if remote and remote.get("ContentLength", 0) > 0 and remote.get("Metadata", {}).get("sha256") == match.group(1):
        return key, {"sha256": match.group(1), "size": remote["ContentLength"]}
    return None


def store_remote_archive(pack, manifest, sounds, release):
    target, _, _ = original_archive(pack, manifest, sounds)
    if existing := reusable_remote_archive(pack, target.stem, sounds):
        return {**release, "archive": existing[0], "archive_identity": target.stem}
    with TemporaryDirectory() as directory:
        scratch = Path(directory)
        required = 2 * sum(sound.filesize + 1024 for sound in sounds.values())
        if shutil.disk_usage(scratch).free < required:
            raise CommandError("Not enough free space to prepare the R2 original ZIP.")
        with vs_r2.original_paths(pack, sounds, directory, release=release) as originals:
            archive = build_original_archive(pack, manifest, sounds, originals, scratch / "original.zip")
            digest = vs_r2.checksum(archive)
            key = f"vs-assets/{digest}/original.zip"
            vs_r2.upload_file(key, archive, digest)
    return {**release, "archive": key, "archive_identity": target.stem}


def prune_original_archives(target):
    for path in target.parent.glob("*.zip"):
        if path != target and re.fullmatch(r"[a-f0-9]{64}", path.stem):
            path.unlink(missing_ok=True)
