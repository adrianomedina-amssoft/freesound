import hashlib
import json
import re
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from utils.vs_audio import MAX_AUDIO_UPLOAD, UPLOAD_EXTENSIONS

MAX_ZIP_BYTES = 2_000_000_000
MAX_EXTRACTED_BYTES = 4_000_000_000
MAX_ENTRIES = 64
MAX_TRACKS = 48
MAX_TEXT_BYTES = 64 * 1024
MAX_INDEX_BYTES = 256 * 1024
BLOCK_SIZE = 1024 * 1024
MIN_FREE_BYTES = 512 * BLOCK_SIZE
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{kind}{number}" for kind in ("COM", "LPT") for number in range(1, 10)
}


# Exact basenames only. These entries count towards the limits but are never extracted.
COMPANION_NAMES = frozenset(
    {
        "album.jpg",
        "album.jpeg",
        "album.png",
        "cover.jpg",
        "cover.jpeg",
        "cover.png",
        "desktop.ini",
        "thumbs.db",
        "multitrack.als",
        "mticon.icns",
        "mticon.ico",
        "project8_1.cfg",
    }
)


def archive_rules():
    return {
        "companions": sorted(COMPANION_NAMES),
        "audio": UPLOAD_EXTENSIONS,
        "maxEntries": MAX_ENTRIES,
        "maxTracks": MAX_TRACKS,
        "maxIndex": MAX_INDEX_BYTES,
        "maxFile": MAX_AUDIO_UPLOAD,
        "maxTotal": MAX_EXTRACTED_BYTES,
        "maxText": MAX_TEXT_BYTES,
        "reserved": sorted(RESERVED_NAMES),
    }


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
    if (
        not end
        or end[zipfile._ECD_DISK_NUMBER]
        or end[zipfile._ECD_DISK_START]
        or end[zipfile._ECD_ENTRIES_THIS_DISK] != end[zipfile._ECD_ENTRIES_TOTAL]
        or end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ENTRIES
        or not 0 < end[zipfile._ECD_SIZE] <= MAX_INDEX_BYTES
    ):
        raise ImportRejected("index")


def entry_details(info):
    name = unicodedata.normalize("NFC", info.orig_filename)
    components = name.removesuffix("/").split("/")
    if (
        not name
        or len(name.encode()) > 768
        or any(
            not part
            or part in {".", ".."}
            or part != part.strip(" .")
            or re.search(r'[<>:"\\|?*\x00-\x1f\x7f]', part)
            or part.split(".", 1)[0].upper() in RESERVED_NAMES
            for part in components
        )
    ):
        raise ImportRejected("entry")
    mode = stat.S_IFMT(info.external_attr >> 16) if info.create_system == 3 else 0
    allowed_mode = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
    if (
        mode not in (0, allowed_mode)
        or info.flag_bits & 1
        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
    ):
        raise ImportRejected("entry")
    if info.is_dir():
        if info.file_size:
            raise ImportRejected("entry")
        return None
    filename = components[-1]
    extension = PurePosixPath(filename).suffix.lower().removeprefix(".")
    if len(filename.encode()) > 180:
        raise ImportRejected("entry")
    if filename.lower() in COMPANION_NAMES:
        return filename, None
    if extension not in UPLOAD_EXTENSIONS and extension != "txt":
        suffix = f":{extension}" if re.fullmatch("[a-z0-9]{1,12}", extension) else ""
        raise ImportRejected("entry" + suffix)
    return filename, extension


def zip_entries(source):
    with source.open("rb") as stream:
        archive_entries(stream)
        with zipfile.ZipFile(stream) as archive:
            if len(archive.infolist()) > MAX_ENTRIES:
                raise ImportRejected("index")
            entries = (
                (details, info.file_size, lambda entry=info: archive.open(entry))
                for info in archive.infolist()
                if (details := entry_details(info))
            )
            # The directory is bounded. Check even the last member before writing any audio.
            yield from list(checked_entries(entries))


def rar_volume(header):
    if header.startswith(b"Rar!\x1a\x07\x00"):
        return bool(header[10] & 1)
    if not header.startswith(b"Rar!\x1a\x07\x01\x00"):
        raise ImportRejected("archive")
    # RAR5 main header: skip CRC, then read variable-length fields.
    data = iter(header[12:])

    def number():
        value = 0
        for shift in range(0, 64, 7):
            byte = next(data, None)
            if byte is None:
                break
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ImportRejected("archive")

    number()
    if number() != 1:
        raise ImportRejected("archive")
    flags = number()
    if flags & 1:
        number()
    if flags & 2:
        number()
    return bool(number() & 1)


def native_entries(source):
    import ctypes
    from contextlib import nullcontext

    import libarchive

    encrypted = libarchive.ffi.libarchive.archive_entry_is_encrypted
    encrypted.argtypes = [ctypes.c_void_p]
    encrypted.restype = ctypes.c_int
    with source.open("rb") as stream:
        header = stream.read(80)
    rar = source.suffix.lower() == ".rar"
    if rar:
        if len(header) < 14 or rar_volume(header):
            raise ImportRejected("archive")
    elif not header.startswith(b"7z\xbc\xaf\x27\x1c"):
        raise ImportRejected("archive")

    with libarchive.file_reader(str(source), filter_name="none") as archive:
        for index, item in enumerate(archive):
            if index >= MAX_ENTRIES:
                raise ImportRejected("index")
            if not archive.format_name.lower().startswith(b"rar" if rar else b"7-zip"):
                raise ImportRejected("archive")
            if (
                not isinstance(item.pathname, str)
                or item.linkpath
                or encrypted(item._entry_p)
                or not (item.isdir or item.isreg)
                or item.size is None
                or item.size < 0
            ):
                raise ImportRejected("entry")
            name = item.pathname
            if "\x00" in name or (not item.isdir and name.endswith("/")):
                raise ImportRejected("entry")
            info = zipfile.ZipInfo(name.rstrip("/") + "/" if item.isdir else name)
            info.file_size = item.size
            if details := entry_details(info):
                # Never pass an archive pathname to a filesystem extraction API.
                blocks = item.get_blocks(BLOCK_SIZE)
                yield details, item.size, lambda blocks=blocks: nullcontext(blocks)


def checked_entries(entries):
    names = set()
    total = text_total = 0
    for (filename, extension), size, open_entry in entries:
        total += size
        if total > MAX_EXTRACTED_BYTES or size > MAX_AUDIO_UPLOAD:
            raise ImportRejected("size")
        if extension is None:
            continue
        if extension != "txt":
            if not size:
                raise ImportRejected("size")
            if filename.casefold() in names:
                raise ImportRejected("duplicate")
            names.add(filename.casefold())
        else:
            text_total += size
        if text_total > MAX_TEXT_BYTES or len(names) > MAX_TRACKS:
            raise ImportRejected("size")
        yield (filename, extension), size, open_entry


def unpack(source, destination, native, reserve):
    tracks, notes, hashes = [], [], {}
    deadline = time.monotonic() + 600
    iterator = checked_entries(native_entries(source)) if native else zip_entries(source)
    for index, ((filename, extension), size, open_entry) in enumerate(iterator):
        audio = extension != "txt"
        if audio:
            tracks.append(filename)
        if shutil.disk_usage(destination).free < size + reserve:
            raise ImportRejected("disk")
        target = destination / filename if audio else destination.parent / f"notes-{index}"
        with open_entry() as data, target.open("xb") as output:
            if native:
                sha = hashlib.sha256()
                written = 0
                for block in data:
                    written += len(block)
                    if written > size:
                        raise ImportRejected("size")
                    if time.monotonic() >= deadline:
                        raise ImportRejected("timeout")
                    output.write(block)
                    sha.update(block)
                digest = sha.digest()
            else:
                written, digest = copy_bounded(data, output, size, deadline)
        if size != written:
            raise ImportRejected("size")
        if audio:
            if digest.hex() in hashes.values():
                raise ImportRejected("duplicate")
            hashes[filename] = digest.hex()
        else:
            raw = target.read_bytes()
            encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
            notes.append(raw.decode(encoding, errors="replace").replace("\x00", "\ufffd"))
            target.unlink()
    if not tracks:
        raise ImportRejected("audio")
    return tracks, "\n\n".join(notes), hashes


def extract_archive(source, destination):
    from sounds.vs_exports import minimum_free_bytes
    from utils.forms import is_vs_audio

    reserve = max(MIN_FREE_BYTES, minimum_free_bytes(shutil.disk_usage(destination).total))
    if not 0 < source.stat().st_size <= MAX_ZIP_BYTES:
        raise ImportRejected("size")
    try:
        if source.suffix.lower() == ".zip":
            with source.open("rb") as stream:
                if stream.read(4) != b"PK\x03\x04":
                    raise ImportRejected("archive")
            result = unpack(source, destination, False, reserve)
        elif source.suffix.lower() in {".rar", ".7z"}:
            child = subprocess.run(
                [sys.executable, "-m", "sounds.vs_import_archive", str(source), str(destination), str(reserve)],
                capture_output=True,
                timeout=600,
                check=True,
            )
            result = json.loads(child.stdout)
            if isinstance(result, str):
                raise ImportRejected(result)
        else:
            raise ImportRejected("archive")
    except subprocess.TimeoutExpired as error:
        raise ImportRejected("timeout") from error
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        RuntimeError,
        EOFError,
        NotImplementedError,
        UnicodeError,
        zlib.error,
        subprocess.CalledProcessError,
        json.JSONDecodeError,
    ) as error:
        raise ImportRejected("archive") from error
    for name in result[0]:
        if not is_vs_audio(destination / name, import_check=True):
            raise ImportRejected("audio")
    return tuple(result)


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (768 * BLOCK_SIZE,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        print(json.dumps(unpack(Path(sys.argv[1]), Path(sys.argv[2]), True, int(sys.argv[3]))))
    except ImportRejected as exc:
        print(json.dumps(str(exc)))
