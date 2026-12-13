from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sounds", "0065_vsexport")]
    operations = [
        migrations.AddField(
            model_name="pack",
            name="vs_original_key",
            field=models.CharField(max_length=6, blank=True, default=""),
        ),
    ]
