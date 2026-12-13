from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from PIL import Image, ImageOps

from sounds.multitrack import manifest_for, preview_root
from sounds.models import Pack
from sounds import vs_r2
from sounds.vs_release import activate_release


class Command(BaseCommand):
    help = "Set or remove the artwork for a published VS."

    def add_arguments(self, parser):
        parser.add_argument("pack_id", type=int)
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--image", type=Path)
        source.add_argument("--remove", action="store_true")

    @transaction.atomic
    def handle(self, pack_id, image, remove, **options):
        pack = Pack.objects.select_for_update().filter(pk=pack_id).first()
        if not pack or not manifest_for(pack):
            raise CommandError("VS is unavailable.")
        target = preview_root() / str(pack_id) / "cover.jpg"
        if remove:
            if pack.vs_r2_release:
                activate_release(pack, {**pack.vs_r2_release, "cover": ""})
                return
            target.unlink(missing_ok=True)
            return
        try:
            with Image.open(image, formats=("JPEG", "PNG", "WEBP")) as original:
                if original.width * original.height > 20_000_000:
                    raise CommandError("Image exceeds 20 megapixels.")
                cover = ImageOps.fit(ImageOps.exif_transpose(original).convert("RGB"), (640, 640))
            if pack.vs_r2_release:
                with TemporaryDirectory() as scratch:
                    path = Path(scratch) / "cover.jpg"
                    cover.save(path, "JPEG", quality=85)
                    digest = vs_r2.checksum(path)
                    key = f"vs-assets/{digest}/cover.jpg"
                    vs_r2.upload_file(key, path, digest)
                activate_release(pack, {**pack.vs_r2_release, "cover": key})
                return
            with NamedTemporaryFile(dir=target.parent, suffix=".jpg", delete=False) as temporary:
                temporary_path = Path(temporary.name)
            try:
                cover.save(temporary_path, "JPEG", quality=85)
                temporary_path.chmod(0o644)
                temporary_path.replace(target)
            finally:
                temporary_path.unlink(missing_ok=True)
        except (OSError, Image.DecompressionBombError) as error:
            raise CommandError("Could not read or save the cover image.") from error
