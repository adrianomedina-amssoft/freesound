from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sounds", "0072_vs_artist")]

    operations = [
        migrations.AddField(
            model_name="pack",
            name="vs_song_title",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
    ]
