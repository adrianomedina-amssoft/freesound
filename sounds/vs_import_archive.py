import hashlib
import re
import shutil
import stat
import time
import unicodedata
import zipfile
import zlib
from pathlib import PurePosixPath

from utils.forms import is_vs_audio
from utils.vs_audio import MAX_AUDIO_UPLOAD, UPLOAD_EXTENSIONS


MAX_ZIP_BYTES = 2_000_000_000
MAX_EXTRACTED_BYTES = 4_000_000_000
MAX_ENTRIES = 64
MAX_TRACKS = 48
MAX_TEXT_BYTES = 64 * 1024
MAX_INDEX_BYTES = 256 * 1024
BLOCK_SIZE = 1024 * 1024
MIN_FREE_BYTES = 512 * BLOCK_SIZE
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {f"{kind}{number}" for kind in ("COM", "LPT") for number in range(1, 10)}


class ImportRejected(Exception):
    pass


def check_space(path, needed):
    from sounds.vs_exports import minimum_free_bytes

    volume = shutil.disk_usage(path)
    if volume.free < needed + max(MIN_FREE_BYTES, minimum_free_bytes(volume.total)):
        raise ImportRejected("disk")


def copy_bounded(source, destination, limit, deadline):
    written = 0
    digest = hashlib.sha256()
    while block := source.read(min(BLOCK_SIZE, limit - written + 1)):
        written += len(block)
        if written > limit:
            raise ImportRejected("size")
        if time.monotonic() >= deadline:
            raise ImportRejected("timeout")
        destination.write(block)
        digest.update(block)
    return written, digest.digest()


def archive_entries(source):
    # Bound the central directory before ZipFile allocates memory for it. CPython
    # handles the regular and ZIP64 end records in the same reader.
    end = zipfile._EndRecData(source)
    if (not end or end[zipfile._ECD_DISK_NUMBER] or end[zipfile._ECD_DISK_START]
            or end[zipfile._ECD_ENTRIES_THIS_DISK] != end[zipfile._ECD_ENTRIES_TOTAL]
            or end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ENTRIES
            or not 0 < end[zipfile._ECD_SIZE] <= MAX_INDEX_BYTES):
        raise ImportRejected("index")


def entry_details(info):
    name = unicodedata.normalize("NFC", info.orig_filename)
    components = name.removesuffix("/").split("/")
    if (not name or len(name.encode()) > 768 or any(
        not part or part in {".", ".."} or part != part.strip(" .")
        or re.search(r'[<>:"\\|?*\x00-\x1f\x7f]', part)
        or part.split(".", 1)[0].upper() in RESERVED_NAMES
        for part in components
    )):
        raise ImportRejected("entry")
    mode = stat.S_IFMT(info.external_attr >> 16) if info.create_system == 3 else 0
    allowed_mode = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
    if (mode not in (0, allowed_mode) or info.flag_bits & 1
            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
        raise ImportRejected("entry")
    if info.is_dir():
        if info.file_size:
            raise ImportRejected("entry")
        return None
    filename = components[-1]
    extension = PurePosixPath(filename).suffix.lower().removeprefix(".")
    if len(filename.encode()) > 180 or extension not in [*UPLOAD_EXTENSIONS, "txt"]:
        raise ImportRejected("entry")
    return filename, extension


def extract_archive(source, destination):
    if not 0 < source.stat().st_size <= MAX_ZIP_BYTES:
        raise ImportRejected("size")
    tracks, notes, entries, names = [], [], [], set()
    total = text_total = 0
    deadline = time.monotonic() + 600
    try:
        with source.open("rb") as stream:
            archive_entries(stream)
            with zipfile.ZipFile(stream) as archive:
                if len(archive.infolist()) > MAX_ENTRIES:
                    raise ImportRejected("index")
                for info in archive.infolist():
                    details = entry_details(info)
                    if details is None:
                        continue
                    filename, extension = details
                    is_audio = extension != "txt"
                    maximum = MAX_AUDIO_UPLOAD if is_audio else MAX_TEXT_BYTES
                    if info.file_size > maximum or (is_audio and not info.file_size):
                        raise ImportRejected("size")
                    total += info.file_size
                    if is_audio:
                        if filename.casefold() in names:
                            raise ImportRejected("duplicate")
                        names.add(filename.casefold())
                        tracks.append(filename)
                    else:
                        text_total += info.file_size
                    if total > MAX_EXTRACTED_BYTES or text_total > MAX_TEXT_BYTES or len(tracks) > MAX_TRACKS:
                        raise ImportRejected("size")
                    entries.append((info, filename, is_audio))
                if not tracks:
                    raise ImportRejected("audio")
                check_space(destination, total)
                remaining = MAX_EXTRACTED_BYTES
                audio_hashes = {}
                for index, (info, filename, is_audio) in enumerate(entries):
                    target = destination / filename if is_audio else destination.parent / f"notes-{index}"
                    with archive.open(info) as compressed, target.open("xb") as output:
                        size, digest = copy_bounded(compressed, output, min(remaining, info.file_size), deadline)
                    remaining -= size
                    if size != info.file_size:
                        raise ImportRejected("size")
                    if is_audio:
                        if digest in audio_hashes:
                            raise ImportRejected("duplicate")
                        audio_hashes[digest] = filename
                        if not is_vs_audio(target, import_check=True):
                            raise ImportRejected("audio")
                    else:
                        raw = target.read_bytes()
                        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                        # PostgreSQL text cannot store embedded NULs.
                        notes.append(raw.decode(encoding, errors="replace").replace("\x00", "\ufffd"))
                        target.unlink()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError, UnicodeError, zlib.error) as error:
        raise ImportRejected("archive") from error
    return tracks, "\n\n".join(notes), {name: digest.hex() for digest, name in audio_hashes.items()}
