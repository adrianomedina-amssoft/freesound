"""The original audio formats accepted by the VS catalog."""

import json
import subprocess
from fractions import Fraction

UPLOAD_EXTENSIONS = ["mp3", "wav", "m4a", "aiff", "aif", "flac"]
MAX_IMPORT_SECONDS = 1800
MAX_AUDIO_UPLOAD = 200_000_000
CONTENT_TYPES = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "aiff": "audio/aiff",
    "flac": "audio/flac",
}


def mix_filename(manifest):
    return "mix.ogg" if manifest.get("preview_codec") == "opus" else "mix.mp3"


def segment_extension(manifest):
    return "ogg" if manifest.get("preview_codec") == "opus" else "flac"


def aac_timeline_filter(path):
    """Trim AAC padding beyond the audio timeline declared by its M4A container."""
    result = subprocess.run(
        [
            "/usr/bin/ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=duration_ts,time_base,sample_rate",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=15,
    )
    stream = json.loads(result.stdout)["streams"][0]
    if "duration_ts" not in stream:
        return "anull"
    frames = round(stream["duration_ts"] * Fraction(stream["time_base"]) * int(stream["sample_rate"]))
    return f"atrim=end_sample={frames}"
