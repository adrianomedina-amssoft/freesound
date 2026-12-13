import hashlib
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from django.conf import settings
from django.core.management.base import CommandError
from django.utils.translation import override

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
            archive.writestr("_readme_and_license.txt", credits)
            for pk, name in names.items():
                archive.write(originals[pk] if originals else sounds[pk].locations("path"), name)
        validate_original_archive(temporary, names, credits, sounds)
        temporary.replace(target)
    return target


def prune_original_archives(target):
    for path in target.parent.glob("*.zip"):
        if path != target and re.fullmatch(r"[a-f0-9]{64}", path.stem):
            path.unlink(missing_ok=True)
