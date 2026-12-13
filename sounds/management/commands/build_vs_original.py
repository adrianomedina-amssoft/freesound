from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from sounds.models import Pack, Sound
from sounds.multitrack import manifest_for
from sounds.vs_original import build_original_archive, prune_original_archives
from sounds import vs_r2
from sounds.vs_release import activate_release


class Command(BaseCommand):
    help = "Prepare the original download for a published VS pack."

    def add_arguments(self, parser):
        parser.add_argument("pack_id", type=int)

    @transaction.atomic
    def handle(self, pack_id, **options):
        pack = Pack.objects.select_for_update(no_key=True).filter(pk=pack_id, is_deleted=False).first()
        manifest = manifest_for(pack) if pack else None
        if not manifest:
            raise CommandError("Pack has no current VS manifest.")
        sounds = Sound.public.filter(pack=pack).select_related("user", "license").in_bulk()
        if set(sounds) != {stem["id"] for stem in manifest["stems"]}:
            raise CommandError("The current VS tracks do not match the manifest.")
        if pack.vs_r2_release:
            with vs_r2.original_paths(pack, sounds) as originals, TemporaryDirectory() as scratch:
                target = build_original_archive(pack, manifest, sounds, originals, Path(scratch) / "original.zip")
                digest = vs_r2.checksum(target)
                key = f"vs-assets/{digest}/original.zip"
                vs_r2.upload_file(key, target, digest)
            activate_release(pack, {**pack.vs_r2_release, "archive": key})
            self.stdout.write(f"Pack {pack_id}: original ZIP ready in R2")
            return
        target = build_original_archive(pack, manifest, sounds)
        prune_original_archives(target)
        self.stdout.write(f"Pack {pack_id}: original ZIP ready ({target.stat().st_size} bytes)")
