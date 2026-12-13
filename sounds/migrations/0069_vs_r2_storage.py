from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sounds", "0068_vsexport_cache_retention")]
    operations = [
        migrations.AddField("pack", "vs_r2_release", models.JSONField(default=dict, blank=True)),
        migrations.AddField("vsexport", "r2_key", models.CharField(max_length=255, blank=True, default="")),
    ]
