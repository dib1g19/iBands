from .base import *

DEBUG = True
# Phone on the LAN uses a changing address; prod settings keep the real host list.
ALLOWED_HOSTS = ["*"]

# ✅ Static files are served locally
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# ✅ Media files are still stored on S3
MEDIA_URL = f"https://{AWS_S3_CUSTOM_DOMAIN}/media/"
STORAGES = {
    "default": {
        "BACKEND": "ibands_site.storages.MediaStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

# EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
# EMAIL_FILE_PATH = BASE_DIR / "sent_emails"

DATABASES = {
    "default": dj_database_url.parse(env("DEVELOPMENT_DATABASE_URL"), conn_max_age=600)
}
INTERNAL_IPS = [
    "127.0.0.1",
    "localhost",
]
INSTALLED_APPS += ["debug_toolbar"]
MIDDLEWARE += ["debug_toolbar.middleware.DebugToolbarMiddleware"]

JAZZMIN_SETTINGS["site_icon"] = "assets/favicons/admin-icon-local.png"

CATALOG_ENHANCED = env.bool("CATALOG_ENHANCED", default=True)
CATALOG_ROUTES = env.list("CATALOG_ROUTES", default=["shop", "sale", "category", "category_all_sub"])
