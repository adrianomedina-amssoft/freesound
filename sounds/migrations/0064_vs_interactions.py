import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("fscollections", "0005_unique_default_collection_per_user"),
        ("sounds", "0063_unique_active_pack_name"),
    ]

    operations = [
        migrations.CreateModel(
            name="PackComment",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("comment", models.TextField()),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("pack", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="vs_comments", to="sounds.pack")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ("-created", "-pk")},
        ),
        migrations.CreateModel(
            name="PackRating",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("rating", models.PositiveSmallIntegerField()),
                ("pack", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="vs_ratings", to="sounds.pack")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=("pack", "user"), name="unique_vs_rating"),
                models.CheckConstraint(condition=models.Q(rating__range=(1, 5)), name="valid_vs_rating"),
            ]},
        ),
        migrations.CreateModel(
            name="CollectionPack",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("collection", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="vs_memberships", to="fscollections.collection")),
                ("pack", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="collection_memberships", to="sounds.pack")),
                ("user", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("collection", "pack"), name="unique_vs_collection")]},
        ),
    ]
