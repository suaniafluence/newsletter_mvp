"""Serveur d'autorisation OAuth 2.1 pour le serveur MCP.

Claude (connecteurs personnalisés) et ChatGPT (connecteurs / apps) exigent OAuth :
* découverte : RFC 9728 (ressource protégée) + RFC 8414 (serveur d'autorisation)
* enregistrement dynamique des clients : RFC 7591
* code d'autorisation + PKCE S256 obligatoire, jetons de rafraîchissement à rotation
Les jetons personnels (``nsk_…``) servent aux clients en ligne de commande (Claude Code, Codex).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db, session_scope
from .models import ApiToken, OAuthClient, OAuthCode, User

SCOPE = "newsletter"
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=5)
PREFIXES = {"access": "nsa_", "refresh": "nsr_", "personal": "nsk_"}

router = APIRouter()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def hash_secret(value: str) -> str:
    return hmac.new(get_settings().secret_key.encode(), ("oauth:" + value).encode(), hashlib.sha256).hexdigest()


def issuer() -> str:
    return get_settings().public_base_url


def mcp_resource_url() -> str:
    return f"{get_settings().public_base_url}/mcp"


# --- Jetons ---------------------------------------------------------------------

def issue_api_token(db: Session, user_id: int, kind: str, *, client_id: str = "", name: str = "",
                    ttl: timedelta | None = None) -> str:
    token = PREFIXES[kind] + secrets.token_urlsafe(32)
    db.add(ApiToken(token_hash=hash_secret(token), kind=kind, user_id=user_id, client_id=client_id, name=name,
                    scope=SCOPE, expires_at=(_now() + ttl) if ttl else None))
    db.flush()
    return token


def lookup_token(db: Session, token: str, kinds: tuple[str, ...]) -> ApiToken | None:
    row = db.scalar(select(ApiToken).where(ApiToken.token_hash == hash_secret(token)))
    if row is None or row.revoked or row.kind not in kinds:
        return None
    expires = _aware(row.expires_at)
    if expires and expires < _now():
        return None
    return row


def verify_bearer(token: str) -> tuple[int, str, datetime | None] | None:
    """Valide un jeton d'accès ou personnel. Retourne (user_id, client_id, expiration)."""
    with session_scope() as db:
        row = lookup_token(db, token, ("access", "personal"))
        if row is None or db.get(User, row.user_id) is None:
            return None
        last = _aware(row.last_used_at)
        if last is None or _now() - last > timedelta(minutes=5):
            row.last_used_at = _now()
        return row.user_id, row.client_id or f"personal:{row.id}", _aware(row.expires_at)


# --- Découverte -----------------------------------------------------------------

def _as_metadata() -> dict:
    base = issuer()
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": [SCOPE],
        "service_documentation": f"{base}/settings?tab=connectors",
    }


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/oauth-authorization-server/mcp")
@router.get("/.well-known/openid-configuration")
def authorization_server_metadata():
    return JSONResponse(_as_metadata(), headers={"Access-Control-Allow-Origin": "*"})


@router.get("/.well-known/oauth-protected-resource")
def protected_resource_metadata_root():
    """Repli pour les clients qui ne suivent pas le chemin /mcp de la RFC 9728."""
    return JSONResponse({
        "resource": mcp_resource_url(),
        "authorization_servers": [issuer()],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
    }, headers={"Access-Control-Allow-Origin": "*"})


# --- Enregistrement dynamique (RFC 7591) ------------------------------------------

def _redirect_allowed(uri: str) -> bool:
    p = urlparse(uri)
    if p.fragment or not p.scheme:
        return False
    if p.scheme == "https":
        return bool(p.netloc)
    if p.scheme == "http":
        return p.hostname in ("localhost", "127.0.0.1", "::1")
    # schémas d'applications natives (ex. cursor://, vscode://)
    return p.scheme not in ("javascript", "data", "file")


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status_code=status,
                        headers={"Cache-Control": "no-store"})


@router.post("/oauth/register")
async def register_client(request: Request, db: Session = Depends(get_db)):
    try:
        body = await request.json()
    except ValueError:
        return _oauth_error("invalid_client_metadata", "JSON attendu.")
    uris = body.get("redirect_uris") or []
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and _redirect_allowed(u) for u in uris):
        return _oauth_error("invalid_redirect_uri", "redirect_uris invalides (HTTPS ou localhost).")
    method = body.get("token_endpoint_auth_method", "none")
    if method not in ("none", "client_secret_post", "client_secret_basic"):
        return _oauth_error("invalid_client_metadata", "token_endpoint_auth_method non supporté.")
    client = OAuthClient(client_id="ns_" + secrets.token_urlsafe(16),
                         client_name=str(body.get("client_name") or "Client MCP")[:200], redirect_uris=uris[:10])
    secret = ""
    if method != "none":
        secret = secrets.token_urlsafe(32)
        client.client_secret_hash = hash_secret(secret)
    db.add(client)
    resp = {
        "client_id": client.client_id,
        "client_id_issued_at": int(_now().timestamp()),
        "client_name": client.client_name,
        "redirect_uris": client.redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
        "scope": SCOPE,
    }
    if secret:
        resp.update(client_secret=secret, client_secret_expires_at=0)
    return JSONResponse(resp, status_code=201, headers={"Cache-Control": "no-store"})


# --- Autorisation -----------------------------------------------------------------

def validate_authorize_params(db: Session, params) -> tuple[OAuthClient | None, str | None]:
    client = db.get(OAuthClient, str(params.get("client_id", "")))
    if client is None:
        return None, "Client inconnu. Reconnectez le connecteur depuis Claude ou ChatGPT."
    if params.get("redirect_uri") not in client.redirect_uris:
        return None, "redirect_uri non enregistrée pour ce client."
    if params.get("response_type") != "code":
        return client, "unsupported_response_type"
    if params.get("code_challenge_method") != "S256" or not params.get("code_challenge"):
        return client, "PKCE S256 obligatoire."
    return client, None


def authorization_redirect(redirect_uri: str, **params: str) -> RedirectResponse:
    sep = "&" if "?" in redirect_uri else "?"
    clean = {k: v for k, v in params.items() if v}
    return RedirectResponse(redirect_uri + sep + urlencode(clean), status_code=303)


def create_code(db: Session, client: OAuthClient, user: User, params) -> str:
    code = secrets.token_urlsafe(32)
    db.add(OAuthCode(code_hash=hash_secret(code), client_id=client.client_id, user_id=user.id,
                     redirect_uri=params["redirect_uri"], code_challenge=params["code_challenge"],
                     scope=SCOPE, resource=params.get("resource", ""), expires_at=_now() + CODE_TTL))
    db.flush()
    return code


# --- Jeton ------------------------------------------------------------------------

def _authenticate_client(db: Session, request: Request, form) -> OAuthClient | None:
    client_id, client_secret = form.get("client_id"), form.get("client_secret")
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            client_id, client_secret = base64.b64decode(auth[6:]).decode().split(":", 1)
        except ValueError:
            return None
    client = db.get(OAuthClient, str(client_id or ""))
    if client is None:
        return None
    if client.client_secret_hash and not (
        client_secret and hmac.compare_digest(hash_secret(str(client_secret)), client.client_secret_hash)
    ):
        return None
    return client


def _token_response(db: Session, user_id: int, client_id: str) -> JSONResponse:
    access = issue_api_token(db, user_id, "access", client_id=client_id, ttl=ACCESS_TTL)
    refresh = issue_api_token(db, user_id, "refresh", client_id=client_id, ttl=REFRESH_TTL)
    return JSONResponse({
        "access_token": access, "token_type": "Bearer", "expires_in": int(ACCESS_TTL.total_seconds()),
        "refresh_token": refresh, "scope": SCOPE,
    }, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


def pkce_ok(verifier: str, challenge: str) -> bool:
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge)


@router.post("/oauth/token")
async def token(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    client = _authenticate_client(db, request, form)
    if client is None:
        return _oauth_error("invalid_client", "Authentification du client échouée.", 401)
    grant = form.get("grant_type")

    if grant == "authorization_code":
        row = db.scalar(select(OAuthCode).where(OAuthCode.code_hash == hash_secret(str(form.get("code", "")))))
        if row is None or row.used or row.client_id != client.client_id or _aware(row.expires_at) < _now():
            return _oauth_error("invalid_grant", "Code invalide ou expiré.")
        row.used = True
        if form.get("redirect_uri") and form.get("redirect_uri") != row.redirect_uri:
            return _oauth_error("invalid_grant", "redirect_uri différente.")
        if not pkce_ok(str(form.get("code_verifier", "")), row.code_challenge):
            return _oauth_error("invalid_grant", "code_verifier invalide.")
        return _token_response(db, row.user_id, client.client_id)

    if grant == "refresh_token":
        row = lookup_token(db, str(form.get("refresh_token", "")), ("refresh",))
        if row is None or row.client_id != client.client_id:
            return _oauth_error("invalid_grant", "Jeton de rafraîchissement invalide.")
        row.revoked = True  # rotation
        return _token_response(db, row.user_id, client.client_id)

    return _oauth_error("unsupported_grant_type", "grant_type non supporté.")


@router.post("/oauth/revoke")
async def revoke(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    client = _authenticate_client(db, request, form)
    row = db.scalar(select(ApiToken).where(ApiToken.token_hash == hash_secret(str(form.get("token", "")))))
    if row is not None and client is not None and row.client_id == client.client_id:
        row.revoked = True
    return JSONResponse({}, headers={"Cache-Control": "no-store"})  # RFC 7009 : toujours 200


def revoke_client_for_user(db: Session, user_id: int, client_id: str) -> None:
    for row in db.scalars(select(ApiToken).where(ApiToken.user_id == user_id, ApiToken.client_id == client_id)):
        row.revoked = True
