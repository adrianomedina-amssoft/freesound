import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("sounds", "0069_vs_r2_storage"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name="VSImport",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("filename", models.CharField(max_length=180)),
                ("size", models.PositiveBigIntegerField()),
                ("source", models.CharField(max_length=5)),
                ("remote_id", models.TextField(blank=True)),
                ("state", models.CharField(db_index=True, default="uploading", max_length=12)),
                ("error", models.CharField(blank=True, max_length=40)),
                ("tracks", models.JSONField(default=list)),
                ("notes", models.TextField(blank=True)),
                ("dispatched", models.PositiveSmallIntegerField(default=0)),
                ("cleaned", models.BooleanField(default=False)),
                ("expires", models.DateTimeField()),
                ("updated", models.DateTimeField(auto_now=True)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [models.UniqueConstraint(
                condition=models.Q(state__in=["uploading", "queued", "processing"]),
                fields=("user",), name="unique_active_vs_import",
            )]},
        ),
    ]
