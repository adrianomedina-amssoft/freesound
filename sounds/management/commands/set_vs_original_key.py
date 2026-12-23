from django.core.management.base import BaseCommand, CommandError

from sounds.models import Pack


class Command(BaseCommand):
    help = "Set the original key of a VS pack, for example E:maj or Bb:min. Use an empty value to clear it."

    def add_arguments(self, parser):
        parser.add_argument("pack_id", type=int)
        notes = ("C", "C#", "Db", "D", "D#", "Eb", "E", "F", "F#", "Gb", "G", "G#", "Ab", "A", "A#", "Bb", "B")
        parser.add_argument("key", choices=["", *(f"{note}:{mode}" for note in notes for mode in ("maj", "min"))])

    def handle(self, pack_id, key, **options):
        if not Pack.objects.filter(pk=pack_id, is_deleted=False).update(
            vs_original_key=key,
            vs_key_analysis={"source": "manual"},
        ):
            raise CommandError("Active pack not found.")
