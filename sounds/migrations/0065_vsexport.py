from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("sounds", "0064_vs_interactions")]

    operations = [
        migrations.CreateModel(
            name="VSExport",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("key", models.CharField(max_length=64, unique=True)),
                ("semitones", models.SmallIntegerField()),
                ("state", models.CharField(default="queued", max_length=12)),
                ("updated", models.DateTimeField(auto_now=True)),
                ("pack", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="sounds.pack")),
            ],
        ),
    ]
