from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from sounds.multitrack import manifest_for
from sounds.models import Pack
from sounds.vs_covers import request_cover_after_commit, save_cover


class Command(BaseCommand):
    help = "Set or remove the artwork for a published VS."

    def add_arguments(self, parser):
        parser.add_argument("pack_id", type=int)
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--image", type=Path)
        source.add_argument("--remove", action="store_true")
        source.add_argument("--auto", action="store_true")

    @transaction.atomic
    def handle(self, pack_id, image, remove, auto, **options):
        pack = Pack.objects.select_for_update().filter(pk=pack_id).first()
        if not pack or not manifest_for(pack):
            raise CommandError("VS is unavailable.")
        if auto:
            request_cover_after_commit(pack)
            return
        save_cover(pack, None if remove else image)
