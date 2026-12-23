import hashlib
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile, ZipInfo

from django.conf import settings
from django.core.management.base import CommandError

from sounds import vs_r2
from sounds.multitrack import archive_track_names
from utils.vs_audio import CONTENT_TYPES


def validate_original_archive(path, names, sounds):
    try:
        with ZipFile(path) as archive:
            if archive.namelist() != list(names.values()):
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
    entries = [(name, sounds[pk].filesize, sounds[pk].crc, sounds[pk].license.deed_url) for pk, name in names.items()]
    key = hashlib.sha256(json.dumps(entries, ensure_ascii=False).encode()).hexdigest()
    return Path(settings.DATA_PATH) / "packs" / "vs-original" / str(pack.pk) / f"{key}.zip", names


def current_r2_archive(pack, manifest, sounds, *, target=None):
    release = pack.vs_r2_release
    if not release:
        return None
    if identity := release.get("archive_identity"):
        if set(sounds) != {stem["id"] for stem in manifest["stems"]}:
            return None
        target = target or original_archive(pack, manifest, sounds)[0]
        if target.stem != identity:
            # Old releases used a different identity. Check their original manifest
            # without requiring a rewrite of the existing catalog.
            tracks = {track["id"]: track for track in release.get("tracks", [])}
            if (
                "archive_index" in release
                or not tracks
                or tracks.keys() != sounds.keys()
                or any(
                    not vs_r2.matches_source(tracks[pk], sound) or tracks[pk]["license"] != sound.license.deed_url
                    for pk, sound in sounds.items()
                )
            ):
                return None
    return release.get("archive") or f"{release['prefix']}/original.zip"


def build_original_archive(pack, manifest, sounds, originals=None, destination=None):
    if any(sound.type not in CONTENT_TYPES for sound in sounds.values()):
        raise CommandError("The VS contains an unsupported original audio format.")
    target, names = original_archive(pack, manifest, sounds)
    if destination is not None:
        target = destination
    if target.is_file():
        try:
            validate_original_archive(target, names, sounds)
        except CommandError:
            target.unlink(missing_ok=True)
        else:
            return target
    target.parent.mkdir(parents=True, exist_ok=True)
    required = sum(sound.filesize + 1024 for sound in sounds.values())
    if shutil.disk_usage(target.parent).free < required:
        raise CommandError("Not enough free space to prepare the original ZIP.")
    with TemporaryDirectory(dir=target.parent) as staging:
        temporary = Path(staging) / "original.zip"
        with ZipFile(temporary, "w") as archive:
            for pk, name in names.items():
                source = originals[pk] if originals else sounds[pk].locations("path")
                entry = ZipInfo(name)
                entry.file_size = sounds[pk].filesize
                entry.external_attr = 0o100644 << 16
                with open(source, "rb") as track, archive.open(entry, "w") as output:
                    shutil.copyfileobj(track, output)
        validate_original_archive(temporary, names, sounds)
        temporary.replace(target)
    return target


def index_archive(path, tracks):
    """Index the official ZIP, in manifest order, before making it authoritative."""
    index = {}
    with ZipFile(path) as archive:
        entries = archive.infolist()
        if not entries or len(entries) != len(tracks):
            raise CommandError("Unexpected VS archive contents.")
        for entry, track in zip(entries, tracks, strict=True):
            if entry.compress_type != 0 or entry.file_size != track["size"] or f"{entry.CRC:08x}" != track["crc"]:
                raise CommandError("Invalid stored track in VS archive.")
            digest = hashlib.sha256()
            with archive.open(entry) as source:
                # ZipFile has consumed the actual local header, including ZIP64 and UTF-8 names.
                offset = archive.fp.tell()
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(block)
            if digest.hexdigest() != track["sha256"]:
                raise CommandError("Original checksum mismatch in VS archive.")
            index[track["original"]] = offset
    return index


def reusable_remote_archive(pack, identity, sounds):
    active = pack.vs_r2_release
    if active.get("archive_identity") != identity:
        return None
    tracks = {track["id"]: track for track in active.get("tracks", [])}
    if tracks.keys() != sounds.keys() or any(
        not vs_r2.matches_source(track, sounds[pk]) for pk, track in tracks.items()
    ):
        return None
    key = active.get("archive") or ""
    if not (match := re.fullmatch(r"vs-assets/([a-f0-9]{64})/original\.zip", key)):
        return None
    remote = vs_r2.object_metadata(key)
    if remote and remote.get("ContentLength", 0) > 0 and remote.get("Metadata", {}).get("sha256") == match.group(1):
        return key, {"sha256": match.group(1), "size": remote["ContentLength"]}
    return None


def store_remote_archive(pack, manifest, sounds, release):
    target, _ = original_archive(pack, manifest, sounds)
    existing = reusable_remote_archive(pack, target.stem, sounds)
    # Offsets belong to one specific ZIP, including its filenames.
    if existing:
        reused = {**release, "archive": existing[0], "archive_identity": target.stem}
        if "archive_index" not in release or existing[0] == release.get("archive"):
            return reused
        active = pack.vs_r2_release
        if active_index := active.get("archive_index"):
            positions = {(t["id"], t["sha256"]): active_index[t["original"]] for t in active["tracks"]}
            if all((t["id"], t["sha256"]) in positions for t in release["tracks"]):
                reused["archive_index"] = {t["original"]: positions[t["id"], t["sha256"]] for t in release["tracks"]}
                return reused
    with TemporaryDirectory() as directory:
        scratch = Path(directory)
        required = 2 * sum(sound.filesize + 1024 for sound in sounds.values())
        if shutil.disk_usage(scratch).free < required:
            raise CommandError("Not enough free space to prepare the R2 original ZIP.")
        with vs_r2.original_paths(pack, sounds, directory, release=release) as originals:
            archive = build_original_archive(pack, manifest, sounds, originals, scratch / "original.zip")
            if release.get("archive_index"):
                by_id = {track["id"]: track for track in release["tracks"]}
                ordered = [by_id[stem["id"]] for stem in manifest["stems"]]
                release = {**release, "archive_index": index_archive(archive, ordered)}
            digest = vs_r2.checksum(archive)
            key = f"vs-assets/{digest}/original.zip"
            vs_r2.upload_file(key, archive, digest)
    return {**release, "archive": key, "archive_identity": target.stem}


def prune_original_archives(target):
    for path in target.parent.glob("*.zip"):
        if path != target and re.fullmatch(r"[a-f0-9]{64}", path.stem):
            path.unlink(missing_ok=True)
