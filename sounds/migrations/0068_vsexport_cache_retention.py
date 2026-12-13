from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sounds", "0067_vs_download_queue")]
    operations = [
        migrations.AddField("vsexport", "cache_expires_at", models.DateTimeField(db_index=True, null=True)),
        migrations.AddField("vsexport", "last_downloaded_at", models.DateTimeField(null=True)),
    ]
