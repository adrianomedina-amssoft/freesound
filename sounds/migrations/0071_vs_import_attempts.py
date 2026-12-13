from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sounds", "0070_vs_import")]
    operations = [
        migrations.AddField("vsimport", "attempts", models.PositiveSmallIntegerField(default=0)),
    ]
