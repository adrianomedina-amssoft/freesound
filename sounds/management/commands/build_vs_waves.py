from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management.base import BaseCommand, CommandError

from sounds import vs_r2, vs_waves
from sounds.models import Pack, Sound
from sounds.multitrack import manifest_for, mix_asset_key, preview_root
from utils.vs_audio import mix_filename


class Command(BaseCommand):
    help = "Build local Canvas data for one active VS without publishing media."

    def add_arguments(self, parser):
        parser.add_argument("pack_id", type=int)

    def handle(self, pack_id, **options):
        pack = Pack.objects.get(pk=pack_id)
        manifest = manifest_for(pack)
        if not manifest:
            raise CommandError("No active preview")
        sounds = Sound.public.filter(pack=pack).in_bulk()
        if any(not vs_r2.matches_source(track, sounds[track["id"]])
               for track in pack.vs_r2_release.get("tracks", [])):
            raise CommandError("Original tracks have changed. Rebuild the full preview.")
        name = mix_filename(manifest)
        key = mix_asset_key(pack.vs_r2_release, name)
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            mix = preview_root() / str(pack.pk) / manifest["version"] / name
            if key:
                mix = work / name
                vs_r2.client().download_file(vs_r2.bucket(), key, str(mix))
            with vs_r2.original_paths(pack, sounds) as paths:
                vs_waves.save_local(pack, manifest, mix, paths)
        self.stdout.write(f"Pack {pack_id}: Canvas ready for mix and {len(sounds)} tracks")
