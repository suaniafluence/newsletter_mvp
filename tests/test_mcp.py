"""Tests du serveur MCP et du serveur OAuth 2.1 (parcours complet d'un client type Claude / ChatGPT)."""

import base64
import hashlib
import json
import re
import secrets
import unittest
from urllib.parse import parse_qs, urlparse

try:
    from tests import app_env  # noqa: F401
except ImportError:
    import app_env  # noqa: F401

try:
    from fastapi.testclient import TestClient

    from newsletter_app.db import session_scope
    from newsletter_app.models import Newsletter, User
    from newsletter_app.web import app
    APP_AVAILABLE = True
except ImportError:
    APP_AVAILABLE = False

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@unittest.skipUnless(APP_AVAILABLE, "pip install -e .[app,dev]")
class MCPTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app, base_url="https://news.example.test")
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def browser(self, email: str) -> TestClient:
        b = TestClient(app, base_url="https://news.example.test")
        page = b.get("/signup")
        b.post("/signup", data={"csrf": csrf_of(page.text), "email": email, "password": "motdepasse123"})
        return b

    def oauth_token(self, browser: TestClient) -> dict:
        reg = self.client.post("/oauth/register", json={
            "client_name": "Claude", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "token_endpoint_auth_method": "none"})
        self.assertEqual(reg.status_code, 201, reg.text)
        client_id = reg.json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        params = {"response_type": "code", "client_id": client_id, "state": "xyz",
                  "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "code_challenge": challenge,
                  "code_challenge_method": "S256", "scope": "newsletter", "resource": "https://news.example.test/mcp"}
        consent = browser.get("/oauth/authorize", params=params)
        self.assertIn("Autoriser « Claude »", consent.text)
        r = browser.post("/oauth/authorize", data={**params, "csrf": csrf_of(consent.text), "decision": "allow"},
                         follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        q = parse_qs(urlparse(r.headers["location"]).query)
        self.assertEqual(q["state"], ["xyz"])
        tok = self.client.post("/oauth/token", data={
            "grant_type": "authorization_code", "code": q["code"][0], "client_id": client_id,
            "redirect_uri": params["redirect_uri"], "code_verifier": verifier})
        self.assertEqual(tok.status_code, 200, tok.text)
        return {**tok.json(), "client_id": client_id}

    def rpc(self, token: str, method: str, params: dict | None = None):
        r = self.client.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                             json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        return r

    def call(self, token: str, tool: str, args: dict | None = None) -> dict:
        r = self.rpc(token, "tools/call", {"name": tool, "arguments": args or {}})
        self.assertEqual(r.status_code, 200, r.text)
        result = r.json()["result"]
        if result.get("isError"):
            return {"error": result["content"][0]["text"]}
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])


class DiscoveryTests(MCPTestCase):
    def test_unauthenticated_request_gets_oauth_challenge(self):
        r = self.client.post("/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(r.status_code, 401)
        self.assertIn("resource_metadata", r.headers.get("www-authenticate", ""))

    def test_metadata_documents(self):
        prm = self.client.get("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(prm["resource"], "https://news.example.test/mcp")
        asm = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(asm["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(asm["registration_endpoint"].endswith("/oauth/register"))

    def test_register_rejects_insecure_redirect(self):
        r = self.client.post("/oauth/register", json={"redirect_uris": ["http://evil.example.com/cb"]})
        self.assertEqual(r.status_code, 400)


class OAuthFlowTests(MCPTestCase):
    def test_full_flow_tools_and_refresh(self):
        browser = self.browser("mcp-alice@example.com")
        tokens = self.oauth_token(browser)
        r = self.rpc(tokens["access_token"], "tools/list")
        self.assertEqual(r.status_code, 200, r.text)
        names = {t["name"] for t in r.json()["result"]["tools"]}
        self.assertTrue({"create_newsletter", "send_newsletter_now", "search", "fetch"} <= names)

        overview = self.call(tokens["access_token"], "get_account_overview")
        self.assertEqual(overview["account"], "mcp-alice@example.com")

        # refresh avec rotation
        r = self.client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": tokens["client_id"],
                                                   "refresh_token": tokens["refresh_token"]})
        self.assertEqual(r.status_code, 200)
        reused = self.client.post("/oauth/token", data={"grant_type": "refresh_token",
                                                        "client_id": tokens["client_id"],
                                                        "refresh_token": tokens["refresh_token"]})
        self.assertEqual(reused.status_code, 400)

    def test_wrong_pkce_verifier_rejected(self):
        browser = self.browser("mcp-pkce@example.com")
        reg = self.client.post("/oauth/register", json={"redirect_uris": ["http://localhost:3333/cb"]}).json()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"good").digest()).rstrip(b"=").decode()
        params = {"response_type": "code", "client_id": reg["client_id"], "redirect_uri": "http://localhost:3333/cb",
                  "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"}
        consent = browser.get("/oauth/authorize", params=params)
        r = browser.post("/oauth/authorize", data={**params, "csrf": csrf_of(consent.text), "decision": "allow"},
                         follow_redirects=False)
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        bad = self.client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                                     "client_id": reg["client_id"], "code_verifier": "bad"})
        self.assertEqual(bad.status_code, 400)

    def test_login_redirects_back_to_consent(self):
        b = TestClient(app, base_url="https://news.example.test")
        page = b.get("/signup")
        b.post("/signup", data={"csrf": csrf_of(page.text), "email": "mcp-login@example.com",
                                "password": "motdepasse123"})
        b.post("/logout", data={"csrf": csrf_of(b.get("/").text)})
        reg = self.client.post("/oauth/register", json={"client_name": "ChatGPT",
                                                        "redirect_uris": ["https://chatgpt.com/cb"]}).json()
        params = {"response_type": "code", "client_id": reg["client_id"], "redirect_uri": "https://chatgpt.com/cb",
                  "code_challenge": "abc", "code_challenge_method": "S256"}
        r = b.get("/oauth/authorize", params=params, follow_redirects=False)
        self.assertEqual(r.headers["location"], "/login")
        login = b.get("/login")
        r = b.post("/login", data={"csrf": csrf_of(login.text), "email": "mcp-login@example.com",
                                   "password": "motdepasse123"}, follow_redirects=False)
        self.assertTrue(r.headers["location"].startswith("/oauth/authorize?"))


class ToolTests(MCPTestCase):
    def test_tools_are_isolated_per_user(self):
        alice = self.oauth_token(self.browser("mcp-iso-a@example.com"))["access_token"]
        bob = self.oauth_token(self.browser("mcp-iso-b@example.com"))["access_token"]
        created = self.call(alice, "create_newsletter", {"topic": "Projet secret", "use_ai": False})
        nid = created["id"]
        self.assertEqual(self.call(alice, "get_newsletter", {"newsletter_id": nid})["subject"], "Projet secret")
        self.assertIn("error", self.call(bob, "get_newsletter", {"newsletter_id": nid}))
        self.assertEqual(self.call(bob, "list_newsletters")["newsletters"], [])
        self.assertEqual(self.call(bob, "search", {"query": "secret"})["results"], [])

    def test_edit_contacts_and_guarded_send(self):
        token = self.oauth_token(self.browser("mcp-edit@example.com"))["access_token"]
        nid = self.call(token, "create_newsletter", {"topic": "IA", "use_ai": False})["id"]
        updated = self.call(token, "update_newsletter", {
            "newsletter_id": nid, "subject": "Nouvel objet",
            "sections": [{"title": "S1", "body": "**gras**"}, {"title": "S2"}]})
        self.assertEqual(updated["subject"], "Nouvel objet")
        self.assertEqual(len(updated["sections"]), 2)
        added = self.call(token, "add_contacts", {"contacts": [{"email": "p1@x.fr"}, {"email": "pas-un-email"}]})
        self.assertEqual(added, {"added_or_updated": 1, "rejected": 1})
        cid = self.call(token, "list_contacts")["contacts"][0]["id"]
        refused = self.call(token, "send_newsletter_now",
                            {"newsletter_id": nid, "contact_ids": [cid], "confirmation": "oui"})
        self.assertIn("ENVOYER", refused["error"])
        with session_scope() as db:
            self.assertEqual(db.get(Newsletter, nid).status, "draft")
        fetched = self.call(token, "fetch", {"id": str(nid)})
        self.assertIn("## S1", fetched["text"])

    def test_personal_token_and_revocation(self):
        b = self.browser("mcp-pat@example.com")
        page = b.post("/settings/connectors/token", data={"csrf": csrf_of(b.get("/settings?tab=connectors").text),
                                                           "name": "CLI"})
        token = re.search(r'id="new-token" value="(nsk_[^"]+)"', page.text).group(1)
        self.assertEqual(self.call(token, "get_account_overview")["account"], "mcp-pat@example.com")
        with session_scope() as db:
            from newsletter_app.models import ApiToken
            uid = db.query(User).filter_by(email="mcp-pat@example.com").one().id
            tid = db.query(ApiToken).filter_by(user_id=uid, kind="personal").one().id
        b.post(f"/settings/connectors/token/{tid}/revoke", data={"csrf": csrf_of(b.get("/settings").text)})
        self.assertEqual(self.rpc(token, "tools/list").status_code, 401)


if __name__ == "__main__":
    unittest.main()
