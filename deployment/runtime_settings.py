import os

ALLOWED_HOSTS = ["vs.amssoft.com.br", "localhost"]
CSRF_TRUSTED_ORIGINS = ["https://vs.amssoft.com.br"]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
DATA_PATH = "/freesound-data/"
RABBITMQ_USER = "freesound"
RABBITMQ_PASS = os.environ.get("RABBITMQ_PASSWORD", "")
EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
EMAIL_FILE_PATH = "/freesound-data/_mail"

ROOT_URLCONF = "deployment_urls"

BUILD_DOWNLOAD_ZIP_IN_DJANGO = True
