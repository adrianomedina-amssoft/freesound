set -euo pipefail
for folder in multitrack vs-exports avatars displays previews sounds packs uploads csv analysis tmp_uploads tmp_processing processing_before_description data_packs archived_data cdn_sounds _mail _cache; do
    install -d -o fsweb -g fsweb "/freesound-data/$folder"
done
chmod 700 /freesound-data/_mail
gosu fsweb python manage.py migrate --noinput
gosu fsweb python manage.py shell <<'PY'
import os
from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.core.management import call_command
from django.db import connection, transaction

with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(5329134)")
        cursor.execute("CREATE TABLE IF NOT EXISTS amssoft_freesound_bootstrap (id integer PRIMARY KEY)")
        cursor.execute("SELECT 1 FROM amssoft_freesound_bootstrap WHERE id=1")
        if not cursor.fetchone():
            call_command("loaddata", "licenses", "user_groups", "email_preference_type")
            cursor.execute("INSERT INTO amssoft_freesound_bootstrap VALUES (1)")
    Site.objects.update_or_create(id=1, defaults={"domain":"vs.amssoft.com.br","name":"Free VS Gospel"})
    users = get_user_model()
    if not users.objects.filter(username="freesound-admin").exists():
        users.objects.create_superuser("freesound-admin", "admin@amssoft.com.br", os.environ["ADMIN_PASSWORD"])
PY
for index in sounds forum; do
    if [ ! -e "/freesound-data/.indexed-$index" ]; then
        gosu fsweb python manage.py "reindex_search_engine_$index"
        touch "/freesound-data/.indexed-$index"
    fi
done
