import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from django.core.management.base import CommandError

from sounds import vs_r2, vs_waves
from utils.audioprocessing import get_sound_type
from utils.vs_audio import CONTENT_TYPES, mix_filename, segment_extension


def store_release(
    manifest,
    files,
    sounds,
    upload=True,
    shared_originals=False,
    *,
    archive_identity=None,
    track_displays=None,
    existing_archive=None,
    existing_index=None,
):
    manifest = {name: value for name, value in manifest.items() if name != "base"}
    inventory = {}
    if existing_archive:
        inventory["original.zip"] = existing_archive[1]
    manifest_name = "preview/manifest.json"
    for name, path in sorted(files.items()):
        if name == manifest_name and manifest["version"] is None:
            continue
        if not path.is_file():
            raise CommandError(f"Missing VS file: {name}")
        inventory[name] = {"sha256": vs_r2.checksum(path), "size": path.stat().st_size}
    if manifest["version"] is None:
        # Identical media must resolve to the same prefix after an interrupted upload.
        version_seed = json.dumps([manifest, inventory], sort_keys=True).encode()
        manifest["version"] = hashlib.sha256(version_seed).hexdigest()[:32]
        manifest_data = json.dumps(manifest, sort_keys=True).encode()
        files[manifest_name].write_bytes(manifest_data)
        inventory[manifest_name] = {"sha256": hashlib.sha256(manifest_data).hexdigest(), "size": len(manifest_data)}
    encoded = json.dumps(inventory, sort_keys=True).encode()
    tracks = []
    for index, stem in enumerate(manifest["stems"], 1):
        sound = sounds[stem["id"]]
        original = f"originals/{index:02d}.{sound.type}"
        tracks.append(
            {
                "id": sound.pk,
                "source_id": sound.pk,
                "original": original,
                "sha256": inventory[original]["sha256"],
                "md5": sound.md5,
                "crc": sound.crc,
                "size": sound.filesize,
                "license": sound.license.deed_url,
            }
        )
    prefix = "vs-staging/" + hashlib.sha256(encoded).hexdigest()
    release = {
        "prefix": prefix,
        "manifest": manifest,
        "tracks": tracks,
        "cover": f"{prefix}/cover.jpg" if "cover.jpg" in inventory else "",
    }
    if archive_identity:
        release["archive_identity"] = archive_identity
    if existing_archive:
        release["archive"] = existing_archive[0]
    elif shared_originals and "original.zip" in inventory:
        release["archive"] = f"vs-assets/{inventory['original.zip']['sha256']}/original.zip"
    if existing_archive:
        if not existing_index:
            raise CommandError("Missing index for the original ZIP.")
        release["archive_index"] = existing_index
    elif "original.zip" in files:
        from sounds.vs_original import index_archive

        release["archive_index"] = index_archive(files["original.zip"], tracks)
    if track_displays:
        release["track_displays"] = track_displays
    if "archive_index" in release:
        validate_archive_index(release, inventory["original.zip"]["size"])
    if upload:
        release["assets"] = vs_waves.upload(
            manifest,
            files["preview/" + mix_filename(manifest)],
            {track["id"]: files[track["original"]] for track in tracks},
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            uploads = []
            for name, entry in inventory.items():
                if name in release.get("archive_index", {}):
                    continue
                if name == "original.zip" and release.get("archive"):
                    if not existing_archive:
                        uploads.append(pool.submit(vs_r2.upload_file, release["archive"], files[name], entry["sha256"]))
                else:
                    uploads.append(pool.submit(vs_r2.upload_file, f"{prefix}/{name}", files[name], entry["sha256"]))
            for result in uploads:
                result.result()
        connection = vs_r2.client()
        for name, body in (("release.json", json.dumps(release).encode()), ("inventory.json", encoded)):
            connection.put_object(
                Bucket=vs_r2.bucket(), Key=f"{prefix}/{name}", Body=body, ContentType="application/json"
            )
    return release, inventory


def adopt_release(prefix, sounds):
    connection = vs_r2.client()
    release = None
    if re.fullmatch(r"vs-releases/[0-9a-f]{64}\.json", prefix):
        with connection.get_object(Bucket=vs_r2.bucket(), Key=prefix)["Body"] as body:
            descriptor = body.read()
        if hashlib.sha256(descriptor).hexdigest() != Path(prefix).stem:
            raise CommandError("Invalid R2 release checksum.")
        release = json.loads(descriptor)
        prefix = release["prefix"]
    if not re.fullmatch(r"vs-staging/[0-9a-f]{64}", prefix):
        raise CommandError("Invalid R2 release prefix.")
    objects = {}
    for name in ("inventory.json",) if release else ("inventory.json", "release.json"):
        with connection.get_object(Bucket=vs_r2.bucket(), Key=f"{prefix}/{name}")["Body"] as body:
            objects[name] = body.read()
    if hashlib.sha256(objects["inventory.json"]).hexdigest() != prefix.rsplit("/", 1)[1]:
        raise CommandError("Invalid R2 inventory checksum.")
    if release is None:
        release = json.loads(objects["release.json"])
    if release["prefix"] != prefix:
        raise CommandError("The release prefix does not match.")
    tracks = release["tracks"]
    targets = {sound.md5: sound for sound in sounds.values()}
    if len(targets) != len(tracks) or set(targets) != {track["md5"] for track in tracks}:
        raise CommandError("Local pack tracks do not match the R2 originals.")
    verify_release_objects(release, json.loads(objects["inventory.json"]))
    ids = {}
    for track in tracks:
        sound = targets[track["md5"]]
        if (sound.type, sound.filesize, sound.crc, sound.license.deed_url) != (
            Path(track["original"]).suffix.removeprefix("."),
            track["size"],
            track["crc"],
            track["license"],
        ):
            raise CommandError(f"Source or license differs for track {sound.pk}.")
        ids[track["id"]] = sound.pk
        track["id"] = sound.pk
    for stem in release["manifest"]["stems"]:
        stem["id"] = ids[stem["id"]]
    if "track_displays" in release:
        release["track_displays"] = {str(ids[int(pk)]): assets for pk, assets in release["track_displays"].items()}
    return release


def validate_wave_assets(assets, *, check_remote=False):
    names = ("main.wave", "stems.wave")
    if not check_remote and not any(name in assets for name in names):
        return  # Releases created before Canvas only contain the PNG fallback.
    for name in names:
        key = assets.get(name)
        if not isinstance(key, str) or not re.fullmatch(r"vs-assets/[0-9a-f]{64}/" + re.escape(name), key):
            raise CommandError(f"Missing or invalid Canvas asset {name}. Run build_vs_waves and sync displays.")
        if check_remote:
            metadata = vs_r2.object_metadata(key)
            if not metadata or metadata["Metadata"].get("sha256") != Path(key).parent.name:
                raise CommandError(f"Unavailable Canvas data for {name}. Run build_vs_waves again.")


def validate_archive_index(release, size):
    index = release["archive_index"]
    tracks = release["tracks"]
    if not isinstance(index, dict) or len(index) != len(tracks) or set(index) != {t["original"] for t in tracks}:
        raise CommandError("Invalid ZIP track list.")
    spans = []
    for track in tracks:
        start = index[track["original"]]
        if type(start) is not int or start < 30 or track["size"] <= 0:
            raise CommandError("Invalid ZIP track offset.")
        spans.append((start, start + track["size"]))
    previous = 0
    for start, end in sorted(spans):
        if start < previous or end > size:
            raise CommandError("Invalid ZIP track boundaries.")
        previous = end


def verify_release_objects(release, inventory):
    prefix = release["prefix"]
    manifest = release["manifest"]
    expected = {}

    def include(name, key=None):
        default_key = f"{prefix}/{name}"
        if key is None or key == default_key:
            if name not in inventory:
                raise CommandError(f"Required object is absent from the R2 inventory: {name}")
            expected[default_key] = inventory[name]
        else:
            match = re.fullmatch(r"vs-assets/([0-9a-f]{64})/[a-zA-Z0-9._-]+", key)
            if not match:
                raise CommandError("Invalid key for a replacement R2 asset.")
            expected[key] = {"sha256": match.group(1)}

    include("preview/manifest.json")
    include("original.zip", release.get("archive"))
    if release["cover"]:
        include("cover.jpg", release["cover"])
    for name in (mix_filename(manifest), "wave.png", "spectrum.jpg"):
        include(f"preview/{name}", release.get("assets", {}).get(name))
    validate_wave_assets(release.get("assets", {}))
    for name in ("main.wave", "stems.wave"):
        if key := release.get("assets", {}).get(name):
            include(name, key)
    for assets in release.get("track_displays", {}).values():
        for name, key in assets.items():
            include(name, key)
    for track in release["tracks"]:
        source = track["original"]
        entry = inventory.get(source)
        if not entry or (entry["sha256"], entry["size"]) != (track["sha256"], track["size"]):
            raise CommandError("An original track differs from the R2 inventory.")
        extension = Path(source).suffix
        if extension.removeprefix(".") not in CONTENT_TYPES:
            raise CommandError("Unsupported R2 original format.")
        original_key = f"vs-originals/{entry['sha256']}{extension}"
        if track.get("key", original_key) != original_key:
            raise CommandError("Invalid key for an R2 original track.")
        if "archive_index" not in release:
            expected[track.get("key", f"{prefix}/{source}")] = entry
        for chunk in range(manifest["chunks"]):
            include(f"preview/{track['source_id']}/{chunk}.{segment_extension(manifest)}")

    def verify(key, entry):
        remote = vs_r2.object_metadata(key)
        if (
            not remote
            or remote["Metadata"].get("sha256") != entry["sha256"]
            or ("size" in entry and remote["ContentLength"] != entry["size"])
        ):
            raise CommandError(f"R2 object is missing or failed verification: {key}")
        if "archive_index" in release and key == (release.get("archive") or f"{prefix}/original.zip"):
            validate_archive_index(release, remote["ContentLength"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = [pool.submit(verify, key, entry) for key, entry in expected.items()]
        for result in results:
            result.result()


def activate_release(pack, release):
    descriptor = json.dumps(
        {key: value for key, value in release.items() if key != "reference"}, sort_keys=True
    ).encode()
    reference = f"vs-releases/{hashlib.sha256(descriptor).hexdigest()}.json"
    vs_r2.client().put_object(
        Bucket=vs_r2.bucket(),
        Key=reference,
        Body=descriptor,
        ContentType="application/json",
    )
    release["reference"] = reference
    pack.vs_r2_release = release
    pack.save(update_fields=["vs_r2_release"])


def store_track_displays(sounds, previous=None, *, render=None):
    previous = previous or {}
    previous_tracks = {track["id"]: track for track in previous.get("tracks", [])}
    previous_displays = previous.get("track_displays", {})
    tracks = {}
    for pk, sound in sounds.items():
        old_track = previous_tracks.get(pk)
        changed = old_track is not None and not vs_r2.matches_source(old_track, sound)
        assets = dict(previous_displays.get(str(pk), {})) if old_track and not changed else {}
        paths = {
            "wave.png": Path(sound.locations("display.wave.M.path")),
            "spectrum.jpg": Path(sound.locations("display.spectral.M.path")),
        }
        if changed and render is None:
            raise CommandError(f"Original track {pk} changed. Rebuild the full preview.")
        if render and (changed or any(name not in assets and not path.is_file() for name, path in paths.items())):
            directory = render(sound)
            paths = {name: directory / name for name in paths}
        for name, path in paths.items():
            if path.is_file():
                digest = vs_r2.checksum(path)
                key = f"vs-assets/{digest}/{name}"
                vs_r2.upload_file(key, path, digest)
                assets[name] = key
        if assets:
            tracks[str(pk)] = assets
    return tracks


def release_files(manifest, output, manifest_path, originals, archive, cover):
    files = {"preview/manifest.json": manifest_path}
    if archive:
        files["original.zip"] = archive
    for path in output.rglob("*"):
        # Earlier local pilots stored their Canvas cache alongside the audio.
        if path.is_file() and path.name != "waves.json" and path.suffix != ".wave":
            files[f"preview/{path.relative_to(output).as_posix()}"] = path
    if cover and cover.is_file():
        files["cover.jpg"] = cover
    for index, stem in enumerate(manifest["stems"], 1):
        original = Path(originals[stem["id"]])
        files[f"originals/{index:02d}.{get_sound_type(str(original))}"] = original
    return files
