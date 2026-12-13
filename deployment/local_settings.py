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
EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
EMAIL_FILE_PATH = "/freesound-data/_mail"
ALLOWED_AUDIOFILE_EXTENSIONS = UPLOAD_EXTENSIONS
VS_VALIDATE_AUDIO_UPLOADS = True
VS_IMPORT_STORAGE = ""
