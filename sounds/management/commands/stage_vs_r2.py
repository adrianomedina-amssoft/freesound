import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from sounds import vs_waves
from sounds.models import Pack, Sound
from sounds.multitrack import local_waves, manifest_for, preview_root, wave_directory
from sounds.vs_covers import request_cover_after_commit
from sounds.vs_original import build_original_archive, original_archive, store_remote_archive, validate_original_archive
from sounds.vs_release import (
    activate_release,
    adopt_release,
    release_files,
    store_release,
    store_track_displays,
    validate_wave_assets,
)
from sounds.vs_tonality import update_pack_key
from utils.vs_audio import mix_filename


class Command(BaseCommand):
    help = "Stage a local VS in R2 or activate an existing R2 release for this pack."

    def add_arguments(self, parser):
        parser.add_argument("pack_id", type=int)
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--upload", action="store_true")
        modes.add_argument("--activate", action="store_true")
        modes.add_argument("--adopt", metavar="PREFIX")
        modes.add_argument("--sync-displays", action="store_true")

    @transaction.atomic
    def handle(self, pack_id, upload=False, activate=False, adopt=None, sync_displays=False, **options):
        pack = Pack.objects.select_for_update().filter(pk=pack_id, is_deleted=False).first()
        if not pack:
            raise CommandError("Pack is unavailable.")
        sounds = Sound.public.filter(pack=pack).select_related("license", "user").in_bulk()
        if sync_displays:
            if not pack.vs_r2_release:
                raise CommandError("Pack has no active R2 release.")
            if set(sounds) != {track["id"] for track in pack.vs_r2_release["tracks"]}:
                raise CommandError("Pack tracks changed. Rebuild the full preview.")
            manifest = pack.vs_r2_release["manifest"]
            waves = local_waves(pack, manifest)
            assets = dict(pack.vs_r2_release.get("assets", {}))
            if waves and set(waves) != {"main", "stems", "meter", "png"}:
                raise CommandError("Incomplete Canvas data. Run build_vs_waves again.")
            if not waves:
                validate_wave_assets(assets, check_remote=True)
            displays = store_track_displays(sounds, pack.vs_r2_release)
            for role, filename in waves.items():
                path = wave_directory(pack, manifest) / filename
                assets["wave.png" if role == "png" else role + ".wave"] = vs_waves.upload_asset(path, role)
            release = {**pack.vs_r2_release, "track_displays": displays, "assets": assets}
            activate_release(pack, release)
            self.stdout.write(json.dumps({"reference": release["reference"], "activated": True}))
            return
        if adopt:
            release = adopt_release(adopt, sounds)
            target, _ = original_archive(pack, release["manifest"], sounds)
            if release.get("archive_identity") != target.stem:
                release = store_remote_archive(pack, release["manifest"], sounds, release)
            active = pack.vs_r2_release
            if active.get("cover") or active.get("cover_disabled"):
                release["cover"] = active["cover"]
                release["cover_source"] = active.get("cover_source", "")
                release["cover_disabled"] = active.get("cover_disabled", False)
            update_pack_key(pack, release["manifest"], None, release, adopting=sounds)
            activate_release(pack, release)
            request_cover_after_commit(pack)
            self.stdout.write(json.dumps({"reference": release["reference"], "activated": True}))
            return
        if pack.vs_r2_release:
            raise CommandError("Pack already has an active R2 release.")
        manifest = manifest_for(pack)
        if not manifest:
            raise CommandError("A valid, active VS preview is required.")
        preview = preview_root() / str(pack_id)
        archive, names = original_archive(pack, manifest, sounds)
        originals = {pk: Path(sound.locations("path")) for pk, sound in sounds.items()}
        active = preview / manifest["version"]
        if not active.is_dir() or not (active / mix_filename(manifest)).is_file():
            raise CommandError("The active preview directory is incomplete.")
        if (upload or activate) and not archive.is_file():
            archive = build_original_archive(pack, manifest, sounds)
        if not archive.is_file():
            raise CommandError("The local original ZIP is missing.")
        validate_original_archive(archive, names, sounds)
        files = release_files(manifest, active, preview / "manifest.json", originals, archive, preview / "cover.jpg")
        displays = store_track_displays(sounds) if upload or activate else None
        release, inventory = store_release(
            manifest,
            files,
            sounds,
            upload=upload or activate,
            archive_identity=archive.stem,
            track_displays=displays,
        )
        if activate:
            update_pack_key(pack, manifest, originals, release)
            activate_release(pack, release)
            request_cover_after_commit(pack)
        self.stdout.write(
            json.dumps(
                {
                    "prefix": release["prefix"],
                    "files": len(inventory),
                    "bytes": sum(entry["size"] for entry in inventory.values()),
                    "uploaded": upload or activate,
                    "activated": activate,
                    "reference": release.get("reference"),
                }
            )
        )
