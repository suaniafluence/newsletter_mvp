"""Tests de l'application web multi-utilisateurs (SQLite en mémoire fichier, services externes simulés)."""

import os
import re
import tempfile
import unittest
from datetime import datetime
from unittest import mock

_TMP = tempfile.mkdtemp()
os.environ.update({
    "DATABASE_URL": f"sqlite:///{_TMP}/test.db",
    "DATA_DIR": _TMP,
    "REQUIRE_EMAIL_VERIFICATION": "false",
    "SCHEDULER_ENABLED": "false",
    "APP_SECRET_KEY": "test-secret",
    "PUBLIC_BASE_URL": "https://news.example.test",
})

try:
    from fastapi.testclient import TestClient

    from newsletter_app import generator, scheduler
    from newsletter_app.db import session_scope
    from newsletter_app.llm import codex
    from newsletter_app.models import Contact, Newsletter, User, UserSettings
    from newsletter_app.security import decrypt, encrypt
    from newsletter_app.web import app
    APP_AVAILABLE = True
except ImportError:  # dépendances "app" non installées
    APP_AVAILABLE = False


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@unittest.skipUnless(APP_AVAILABLE, "pip install -e .[app,dev]")
class AppTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._ctx = TestClient(app)
        cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._ctx.__exit__(None, None, None)

    def new_client(self, email: str) -> TestClient:
        client = TestClient(app)
        page = client.get("/signup")
        r = client.post("/signup", data={"csrf": csrf_of(page.text), "email": email, "name": "Test User",
                                         "password": "motdepasse123"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303, r.text[:500])
        return client

    def csrf(self, client: TestClient, path: str = "/") -> str:
        return csrf_of(client.get(path).text)


class AuthAndIsolationTests(AppTestCase):
    def test_signup_login_and_dashboard(self):
        client = self.new_client("alice@example.com")
        self.assertIn("Tableau de bord", client.get("/").text)
        client.post("/logout", data={"csrf": self.csrf(client)})
        self.assertEqual(client.get("/", follow_redirects=False).status_code, 303)
        page = client.get("/login")
        r = client.post("/login", data={"csrf": csrf_of(page.text), "email": "alice@example.com",
                                        "password": "motdepasse123"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def test_weak_password_rejected(self):
        client = TestClient(app)
        page = client.get("/signup")
        r = client.post("/signup", data={"csrf": csrf_of(page.text), "email": "weak@example.com",
                                         "password": "court"})
        self.assertEqual(r.status_code, 400)

    def test_csrf_required(self):
        client = self.new_client("csrf@example.com")
        r = client.post("/newsletters/new", data={"mode": "blank", "topic": "x"})
        self.assertEqual(r.status_code, 403)

    def test_newsletters_are_isolated_between_users(self):
        bob = self.new_client("bob@example.com")
        eve = self.new_client("eve@example.com")
        r = bob.post("/newsletters/new", data={"csrf": self.csrf(bob), "mode": "blank", "topic": "Secret de Bob"},
                     follow_redirects=False)
        url = r.headers["location"]
        self.assertEqual(bob.get(url).status_code, 200)
        self.assertEqual(eve.get(url).status_code, 404)
        self.assertEqual(eve.get(url + "/preview").status_code, 404)
        r = eve.post(url + "/delete", data={"csrf": self.csrf(eve)})
        self.assertEqual(r.status_code, 404)
        self.assertNotIn("Secret de Bob", eve.get("/").text)


class EditorTests(AppTestCase):
    def test_blank_draft_edit_and_preview(self):
        client = self.new_client("carol@example.com")
        r = client.post("/newsletters/new", data={"csrf": self.csrf(client), "mode": "blank", "topic": "IA"},
                        follow_redirects=False)
        url = r.headers["location"]
        client.post(url, data={
            "csrf": self.csrf(client, url), "subject": "Mon objet", "preheader": "Aperçu",
            "intro": "Bonjour **tout le monde**", "outro": "À bientôt", "section_count": "1",
            "s0_title": "Titre 1", "s0_body": "Texte <script>alert(1)</script>",
        })
        html = client.get(url + "/preview").text
        self.assertIn("Mon objet", html)
        self.assertIn("<strong>tout le monde</strong>", html)
        self.assertNotIn("<script>", html)

    def test_settings_secrets_are_encrypted(self):
        client = self.new_client("dave@example.com")
        client.post("/settings/hubspot", data={"csrf": self.csrf(client, "/settings?tab=hubspot"),
                                               "hubspot_token": "pat-123", "hubspot_lifecycle_stage": "lead"})
        with session_scope() as db:
            user = db.query(User).filter_by(email="dave@example.com").one()
            self.assertNotEqual(user.settings.hubspot_token_enc, "pat-123")
            self.assertEqual(decrypt(user.settings.hubspot_token_enc), "pat-123")

    def test_contacts_import_and_unsubscribe(self):
        client = self.new_client("erin@example.com")
        client.post("/contacts", data={"csrf": self.csrf(client, "/contacts"),
                                       "bulk": "a@x.fr;Ann;A;ACME\nnot-an-email\nb@x.fr;Ben;B;Beta"})
        with session_scope() as db:
            user = db.query(User).filter_by(email="erin@example.com").one()
            contacts = db.query(Contact).filter_by(user_id=user.id).all()
            self.assertEqual(len(contacts), 2)
            token = contacts[0].unsubscribe_token
        anon = TestClient(app)
        self.assertEqual(anon.post(f"/u/{token}").status_code, 200)
        with session_scope() as db:
            self.assertTrue(db.query(Contact).filter_by(unsubscribe_token=token).one().unsubscribed)


class FakeLLM:
    def complete(self, system, prompt):
        return """```json
{"subject": "Les news IA", "preheader": "3 tendances", "intro": "Intro",
 "hero_image_prompt": "", "sections": [{"title": "A", "body": "Corps", "image_prompt": ""}],
 "outro": "Fin"}
```"""


class GeneratorTests(AppTestCase):
    def test_parse_json_variants(self):
        self.assertEqual(generator.parse_json('blabla {"a": 1} fin'), {"a": 1})
        with self.assertRaises(ValueError):
            generator.parse_json("pas de json")

    def test_run_generation_fills_draft(self):
        self.new_client("gen@example.com")
        with session_scope() as db:
            user = db.query(User).filter_by(email="gen@example.com").one()
            user.settings.image_provider = "none"
            user.settings.use_web_search = False
            n = Newsletter(user_id=user.id, topic="IA", status="generating")
            db.add(n)
            db.flush()
            nid = n.id
        with mock.patch.object(generator, "text_llm_for", return_value=FakeLLM()):
            generator.run_generation(nid)
        with session_scope() as db:
            n = db.get(Newsletter, nid)
            self.assertEqual(n.status, "draft")
            self.assertEqual(n.subject, "Les news IA")
            self.assertEqual(n.sections[0]["title"], "A")

    def test_generation_failure_is_reported(self):
        self.new_client("fail@example.com")
        with session_scope() as db:
            user = db.query(User).filter_by(email="fail@example.com").one()
            user.settings.use_web_search = False
            n = Newsletter(user_id=user.id, topic="IA", status="generating")
            db.add(n)
            db.flush()
            nid = n.id
        generator.run_generation(nid)  # aucune clé API configurée
        with session_scope() as db:
            n = db.get(Newsletter, nid)
            self.assertEqual(n.status, "failed")
            self.assertIn("Clé API", n.error)


class SendTests(AppTestCase):
    def test_send_requires_confirmation_and_uses_user_smtp(self):
        client = self.new_client("frank@example.com")
        client.post("/settings/sending", data={
            "csrf": self.csrf(client, "/settings?tab=sending"), "send_channel": "smtp", "from_name": "Frank",
            "from_email": "frank@example.com", "smtp_host": "smtp.example.com", "smtp_port": "587",
            "smtp_security": "starttls", "smtp_user": "frank", "smtp_password": "pw",
            "postal_address": "1 rue de Paris, 75001 Paris",
        })
        client.post("/contacts", data={"csrf": self.csrf(client, "/contacts"), "email": "prospect@x.fr",
                                       "first_name": "Paul"})
        r = client.post("/newsletters/new", data={"csrf": self.csrf(client), "mode": "blank", "topic": "Hello"},
                        follow_redirects=False)
        url = r.headers["location"]
        with session_scope() as db:
            cid = db.query(Contact).filter_by(email="prospect@x.fr").one().id
        # sans confirmation : rien n'est envoyé
        with mock.patch("newsletter_app.delivery.send_messages", return_value=(1, [])) as sm:
            client.post(url + "/send", data={"csrf": self.csrf(client), "contact_ids": [cid]})
            sm.assert_not_called()
            client.post(url + "/send", data={"csrf": self.csrf(client), "contact_ids": [cid], "confirm": "ENVOYER"})
            sm.assert_called_once()
            cfg, messages = sm.call_args.args
            self.assertEqual(cfg.host, "smtp.example.com")
            self.assertEqual(messages[0]["To"], "prospect@x.fr")
            self.assertIn("/u/", messages[0]["List-Unsubscribe"])
        nid = int(url.rsplit("/", 1)[1])
        with session_scope() as db:
            self.assertEqual(db.get(Newsletter, nid).status, "sent")


class SchedulerAndCodexTests(unittest.TestCase):
    @unittest.skipUnless(APP_AVAILABLE, "deps")
    def test_is_due(self):
        s = UserSettings(schedule_enabled=True, schedule_days="mon,thu", schedule_hour=8, last_scheduled_run="")
        monday_9h = datetime(2026, 11, 30, 9, 0)
        self.assertTrue(scheduler.is_due(s, monday_9h))
        self.assertFalse(scheduler.is_due(s, datetime(2026, 11, 30, 7, 0)))
        self.assertFalse(scheduler.is_due(s, datetime(2026, 12, 1, 9, 0)))  # mardi
        s.last_scheduled_run = "2026-11-30"
        self.assertFalse(scheduler.is_due(s, monday_9h))

    @unittest.skipUnless(APP_AVAILABLE, "deps")
    def test_device_code_regex(self):
        line = "2. Enter this one-time code (expires in 15 minutes)  ABCD-EF12"
        self.assertEqual(codex.CODE_RE.search(line).group(1), "ABCD-EF12")

    @unittest.skipUnless(APP_AVAILABLE, "deps")
    def test_internal_api_urls_rejected(self):
        from newsletter_app.llm.providers import ProviderError, assert_public_url
        for url in ("http://127.0.0.1:5432/v1", "http://10.0.0.5/v1", "file:///etc/passwd"):
            with self.assertRaises(ProviderError):
                assert_public_url(url)

    @unittest.skipUnless(APP_AVAILABLE, "deps")
    def test_encrypt_roundtrip(self):
        self.assertEqual(decrypt(encrypt("sk-xyz")), "sk-xyz")
        self.assertEqual(decrypt("garbage"), "")


if __name__ == "__main__":
    unittest.main()
