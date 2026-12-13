from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("sounds", "0066_pack_vs_original_key"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.AddField("vsexport", "tracks_done", models.PositiveIntegerField(default=0)),
        migrations.AddField("vsexport", "tracks_total", models.PositiveIntegerField(default=0)),
        migrations.CreateModel(
            name="VSExportRequest",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
                ("export", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="sounds.vsexport")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("user", "export"), name="unique_vs_export_request")]},
        ),
        migrations.CreateModel(
            name="VSDownloadQueueItem",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
                ("pack", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="sounds.pack")),
                ("export", models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, to="sounds.vsexport")),
            ],
        ),
    ]
