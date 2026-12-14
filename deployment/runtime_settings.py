import os

from utils.vs_audio import UPLOAD_EXTENSIONS

ALLOWED_HOSTS = ["freevs.com.br", "localhost"]
CSRF_TRUSTED_ORIGINS = ["https://freevs.com.br"]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
DATA_PATH = "/freesound-data/"
RABBITMQ_USER = "freesound"
RABBITMQ_PASS = os.environ.get("RABBITMQ_PASSWORD", "")
if os.environ.get("FREEVS_SMTP_HOST"):
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = os.environ["FREEVS_SMTP_HOST"]
    EMAIL_PORT = int(os.environ.get("FREEVS_SMTP_PORT") or 587)
    EMAIL_HOST_USER = os.environ.get("FREEVS_SMTP_USERNAME", "")
    EMAIL_HOST_PASSWORD = os.environ.get("FREEVS_SMTP_PASSWORD", "")
    EMAIL_USE_TLS = EMAIL_PORT != 465
    EMAIL_USE_SSL = EMAIL_PORT == 465
    EMAIL_TIMEOUT = 10
    DEFAULT_FROM_EMAIL = os.environ["FREEVS_SMTP_FROM"].strip()
    if not DEFAULT_FROM_EMAIL:
        raise ValueError("FREEVS_SMTP_FROM is required when SMTP delivery is configured.")
    SERVER_EMAIL = DEFAULT_FROM_EMAIL
else:
    EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
    EMAIL_FILE_PATH = "/freesound-data/_mail"

ROOT_URLCONF = "deployment_urls"

BUILD_DOWNLOAD_ZIP_IN_DJANGO = True
ALLOWED_AUDIOFILE_EXTENSIONS = UPLOAD_EXTENSIONS
VS_VALIDATE_AUDIO_UPLOADS = True
VS_IMPORT_STORAGE = "r2" if os.environ.get("FREEVS_R2_IMPORT_ENABLED") == "1" else ""
VS_IMPORT_PILOT_USER = os.environ.get("FREEVS_R2_IMPORT_USER", "").strip() or None

_recaptcha_site = os.environ.get("FREEVS_RECAPTCHA_SITE_KEY")
_recaptcha_secret = os.environ.get("FREEVS_RECAPTCHA_SECRET_KEY")
if _recaptcha_site or _recaptcha_secret:
    if not _recaptcha_site or not _recaptcha_secret:
        raise ValueError("Configure both reCAPTCHA keys.")
    RECAPTCHA_PUBLIC_KEY = _recaptcha_site
    RECAPTCHA_PRIVATE_KEY = _recaptcha_secret

_support_email = os.environ.get("FREEVS_SUPPORT_EMAIL", "").strip()
if _support_email:
    SUPPORT = (("Free VS Gospel", _support_email),)

VS_EXPORT_ENABLED = os.environ.get("FREEVS_ENABLE_EXPORTS") == "1"
