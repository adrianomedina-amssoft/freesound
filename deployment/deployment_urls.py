from django.conf import settings
from django.http import Http404, HttpResponse
from django.urls import path
from django.views.i18n import JavaScriptCatalog, set_language
from pathlib import Path
import re
from freesound.urls import urlpatterns as upstream_urls
from sounds import multitrack
from utils.sound_upload import get_processing_before_describe_sound_folder

def upload_preview(request, user_id, digest, filename):
    if (
        not request.user.is_authenticated
        or not re.fullmatch(r"[a-f0-9]{32}", digest)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", filename)
        or filename in {".", ".."}
    ):
        raise Http404
    if request.user.pk != user_id:
        job = vs_import.description_job(request, request.GET.get("review_session", ""))
        if not job or job.user_id != user_id or not any(
            Path(get_processing_before_describe_sound_folder(str(track))).name == digest
            for track in vs_import.pending_tracks(job)
        ):
            raise Http404
    if not (Path(settings.PROCESSING_BEFORE_DESCRIPTION_DIR) / str(user_id) / digest / filename).is_file():
        raise Http404
    response = HttpResponse()
    del response["Content-Type"]
    response["X-Accel-Redirect"] = f"/secret/upload-previews/{user_id}/{digest}/{filename}"
    return response

from sounds import vs_download_queue, vs_edge, vs_exports, vs_import

urlpatterns = [
    path("vs/import/", vs_import.start, name="vs-import-start"),
    path("vs/import/<uuid:job_id>/", vs_import.job_status, name="vs-import-job"),
    path("vs/import/<uuid:job_id>/part/<int:number>/", vs_import.local_part, name="vs-import-part"),
    path("vs/download-queue/", vs_download_queue.queue, name="vs-download-queue"),
    path("vs/internal/edge-download/", vs_edge.control),
    path("vs/download-queue/slot/", vs_download_queue.slot, name="vs-download-slot"),
    path("vs/my-exports/", vs_exports.user_exports, name="vs-user-exports"),
    path("vs/<int:pack_id>/exports/", vs_exports.create_export, name="vs-export-create"),
    path("vs/<int:pack_id>/exports/<int:job_id>/", vs_exports.export_status, name="vs-export-status"),
    path("vs/<int:pack_id>/exports/<int:job_id>/download/", vs_exports.export_download, name="vs-export-download"),
    path("language/", set_language, name="set_language"),
    path("language/catalog.js", JavaScriptCatalog.as_view(), name="javascript-catalog"),
    path("", multitrack.catalog, name="vs-catalog"),
    path("vs/<int:pack_id>/", multitrack.detail, name="vs-detail-legacy"),
    path("vs/<int:pack_id>/interact/", multitrack.interact, name="vs-interact"),
    path("vs/<int:pack_id>/<slug:slug>/", multitrack.detail, name="vs-detail"),
    path("vs/", multitrack.legacy_catalog, name="vs-catalog-legacy"),
    path("vs/mix/<int:pack_id>/<str:version>/", multitrack.mix, name="vs-mix"),
    path("vs/mix/<int:pack_id>/<str:version>/<str:display>/", multitrack.mix, name="vs-mix-display"),
    path("vs/wave/<int:pack_id>/<str:version>/<int:sound_id>/<str:display>/",
         multitrack.track_display, name="vs-track-display"),
    path("vs/preview/<int:pack_id>/<str:version>/<int:sound_id>/<int:chunk>/", multitrack.preview),
    path("data/processing_before_description/<int:user_id>/<str:digest>/<str:filename>", upload_preview),
    *upstream_urls,
]
