import django.db.models.deletion
from django.db import migrations, models


def link_confirmed_artists(apps, schema_editor):
    Pack = apps.get_model("sounds", "Pack")
    VSArtist = apps.get_model("sounds", "VSArtist")
    alias = schema_editor.connection.alias
    for title, name in (
        ("Batendo à Porta", "fhop music"),
        ("Único", "Fernandinho"),
        ("Eu Também (100 Bilhões X)", "Get Worship"),
    ):
        packs = Pack.objects.using(alias).filter(
            user__username="free-vs-gospel", is_deleted=False, name__iexact=f"{title} — {name}",
        )
        if packs.exists():
            artist, _ = VSArtist.objects.using(alias).get_or_create(
                normalized_name=name.casefold(), normalized_qualifier="", defaults={"name": name},
            )
            packs.update(vs_artist=artist)


class Migration(migrations.Migration):
    dependencies = [("sounds", "0071_vs_import_attempts")]
    operations = [
        migrations.CreateModel(
            name="VSArtist",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=160, verbose_name="Artist name")),
                ("qualifier", models.CharField(blank=True, max_length=100, verbose_name="Distinguishing detail")),
                ("reference_url", models.URLField(blank=True, verbose_name="Official reference")),
                ("normalized_name", models.CharField(db_index=True, editable=False, max_length=320)),
                ("normalized_qualifier", models.CharField(editable=False, max_length=320)),
            ],
            options={
                "ordering": ("normalized_name", "normalized_qualifier", "pk"),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("normalized_name", "normalized_qualifier"), name="vs_artist_identity_unique",
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name="pack",
            name="vs_artist",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="packs",
                to="sounds.vsartist",
            ),
        ),
        migrations.RunPython(link_confirmed_artists, migrations.RunPython.noop),
    ]
