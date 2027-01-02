from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F403
from .base import ANONYMIZATION_SEED, env

# Production settings, see
# https://docs.djangoproject.com/en/3.0/howto/deployment/checklist/

DEBUG = False

ENVIRONMENT = "production"

DATABASES["default"]["PASSWORD"] = env.str("POSTGRES_PASSWORD")  # noqa: F405

# Every uploader gets values derived from the seed, so a short one could be found by trying. This
# also rejects the placeholder of example.env.
if len(ANONYMIZATION_SEED) < 32:
    raise ImproperlyConfigured("ANONYMIZATION_SEED must have at least 32 characters")

STATIC_ROOT = env.str("DJANGO_STATIC_ROOT")

STORAGES["staticfiles"] = {  # noqa: F405
    "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
}

SECURE_SSL_REDIRECT = env.bool("DJANGO_SECURE_SSL_REDIRECT", default=True)

# TLS is terminated by the proxy service. It always sets this header itself, so clients
# can't spoof it.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

email_config = env.dj_email_url("DJANGO_EMAIL_URL")
MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": email_config["EMAIL_HOST"],
            "port": email_config.get("EMAIL_PORT", 25),
            "username": email_config.get("EMAIL_HOST_USER"),
            "password": email_config.get("EMAIL_HOST_PASSWORD"),
            "use_tls": email_config.get("EMAIL_USE_TLS", False),
            "use_ssl": email_config.get("EMAIL_USE_SSL", False),
            "timeout": 60,
        },
    },
}
