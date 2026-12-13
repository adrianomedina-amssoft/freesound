import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from sounds.models import Pack, Sound
from sounds.multitrack import manifest_for, preview_root
from sounds.vs_original import original_archive, validate_original_archive
from sounds.vs_release import activate_release, adopt_release, release_files, store_release, store_track_displays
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
            release = {**pack.vs_r2_release, "track_displays": store_track_displays(sounds)}
            activate_release(pack, release)
            self.stdout.write(json.dumps({"reference": release["reference"], "activated": True}))
            return
        if adopt:
            release = adopt_release(adopt, sounds)
            activate_release(pack, release)
            self.stdout.write(json.dumps({"reference": release["reference"], "activated": True}))
            return
        if pack.vs_r2_release:
            raise CommandError("Pack already has an active R2 release.")
        manifest = manifest_for(pack)
        if not manifest:
            raise CommandError("A valid, active VS preview is required.")
        preview = preview_root() / str(pack_id)
        archive, names, credits = original_archive(pack, manifest, sounds)
        originals = {pk: Path(sound.locations("path")) for pk, sound in sounds.items()}
        active = preview / manifest["version"]
        if not active.is_dir() or not (active / mix_filename(manifest)).is_file():
            raise CommandError("The active preview directory is incomplete.")
        if not archive.is_file():
            raise CommandError("The local original ZIP is missing.")
        validate_original_archive(archive, names, credits, sounds)
        files = release_files(manifest, active, preview / "manifest.json", originals, archive, preview / "cover.jpg")
        release, inventory = store_release(manifest, files, sounds, upload=upload or activate)
        if activate:
            release["track_displays"] = store_track_displays(sounds)
            activate_release(pack, release)
        self.stdout.write(json.dumps({
            "prefix": release["prefix"], "files": len(inventory),
            "bytes": sum(entry["size"] for entry in inventory.values()),
            "uploaded": upload or activate, "activated": activate, "reference": release.get("reference"),
        }))
