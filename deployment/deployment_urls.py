from django.conf import settings
from django.http import Http404, HttpResponse
from django.urls import path
from pathlib import Path
import re
from freesound.urls import urlpatterns as upstream_urls
from sounds import multitrack

def upload_preview(request, user_id, digest, filename):
    if (
        not request.user.is_authenticated
        or request.user.pk != user_id
        or not re.fullmatch(r"[a-f0-9]{32}", digest)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", filename)
        or filename in {".", ".."}
    ):
        raise Http404
    if not (Path(settings.PROCESSING_BEFORE_DESCRIPTION_DIR) / str(user_id) / digest / filename).is_file():
        raise Http404
    response = HttpResponse()
    del response["Content-Type"]
    response["X-Accel-Redirect"] = f"/secret/upload-previews/{user_id}/{digest}/{filename}"
    return response

urlpatterns = [
    path("", multitrack.catalog, name="vs-catalog"),
    path("vs/", multitrack.legacy_catalog, name="vs-catalog-legacy"),
    path("vs/mix/<int:pack_id>/<str:version>/", multitrack.mix, name="vs-mix"),
    path("vs/mix/<int:pack_id>/<str:version>/<str:display>/", multitrack.mix, name="vs-mix-display"),
    path("vs/preview/<int:pack_id>/<str:version>/<int:sound_id>/<int:chunk>/", multitrack.preview),
    path("data/processing_before_description/<int:user_id>/<str:digest>/<str:filename>", upload_preview),
    *upstream_urls,
]
