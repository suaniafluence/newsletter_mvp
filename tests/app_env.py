"""Environnement commun aux tests de l'application (à importer avant newsletter_app)."""

import os
import tempfile

TMP = tempfile.mkdtemp()
os.environ.update({
    "DATABASE_URL": f"sqlite:///{TMP}/test.db",
    "DATA_DIR": TMP,
    "REQUIRE_EMAIL_VERIFICATION": "false",
    "SCHEDULER_ENABLED": "false",
    "APP_SECRET_KEY": "test-secret",
    "PUBLIC_BASE_URL": "https://news.example.test",
})
