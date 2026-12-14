from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sounds", "0073_pack_vs_song_title")]

    operations = [
        migrations.AddField(
            model_name="vsimport",
            name="part_hashes",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
