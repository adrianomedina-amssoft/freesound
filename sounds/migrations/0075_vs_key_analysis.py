from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sounds", "0074_vs_import_part_hashes")]

    operations = [
        migrations.AddField(model_name="pack", name="vs_key_analysis", field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name="vsimport", name="key_analysis", field=models.JSONField(blank=True, default=dict)),
    ]
