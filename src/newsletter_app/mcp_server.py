"""Serveur MCP de Newsletter Studio (Streamable HTTP sur /mcp, protégé par OAuth 2.1).

Utilisable depuis Claude (claude.ai, Desktop, Claude Code) et ChatGPT (connecteurs / mode développeur).
Chaque appel est rattaché à l'utilisateur du jeton : un assistant ne voit que l'espace de son propriétaire.
"""

from __future__ import annotations

import functools
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from . import oauth
from .config import get_settings
from .db import session_scope
from .delivery import DeliveryError, recipients_for, send_newsletter, send_test
from .integrations import hubspot_fetch_prospects
from .models import Contact, Newsletter, User
from .security import decrypt
from .services import EDITABLE, blank_newsletter, image_job, own_newsletter, start_generation, upsert_contact

INSTRUCTIONS = """Newsletter Studio crée des newsletters B2B illustrées par l'IA à partir du dossier Drive
d'actualités de l'utilisateur. Règles :
- Tout contenu est d'abord un BROUILLON ; l'utilisateur relit dans l'interface web (champ editor_url).
- La génération IA est asynchrone : après create_newsletter, interroge get_newsletter jusqu'à status = "draft".
- N'appelle send_newsletter qu'après une validation explicite de l'utilisateur dans la conversation,
  en lui rappelant l'objet et le nombre de destinataires. Propose d'abord send_test_email."""


class TokenVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        result = await anyio.to_thread.run_sync(oauth.verify_bearer, token)
        if result is None:
            return None
        user_id, client_id, expires = result
        return AccessToken(token=token, client_id=client_id, scopes=[oauth.SCOPE], subject=str(user_id),
                           expires_at=int(expires.timestamp()) if expires else None,
                           resource=oauth.mcp_resource_url())


def _build() -> FastMCP:
    s = get_settings()
    return FastMCP(
        "Newsletter Studio",
        instructions=INSTRUCTIONS,
        website_url=s.public_base_url,
        token_verifier=TokenVerifier(),
        auth=AuthSettings(issuer_url=s.public_base_url, resource_server_url=f"{s.public_base_url}/mcp",
                          required_scopes=[oauth.SCOPE]),
        stateless_http=True,
        json_response=True,
        # L'hôte est contrôlé par l'ingress ; la protection DNS-rebinding vise les serveurs locaux.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


mcp = _build()


# --- Plomberie ------------------------------------------------------------------

def _user_id() -> int:
    token = get_access_token()
    if token is None or not token.subject:
        raise PermissionError("Authentification requise.")
    return int(token.subject)


async def _run(fn, *args, **kwargs):
    """Exécute le code base de données hors de la boucle asynchrone, pour l'utilisateur du jeton."""
    uid = _user_id()
    return await anyio.to_thread.run_sync(functools.partial(fn, uid, *args, **kwargs))


def _with_user(fn):
    @functools.wraps(fn)
    def wrapper(uid: int, *args, **kwargs):
        with session_scope() as db:
            user = db.get(User, uid)
            if user is None:
                raise PermissionError("Compte introuvable.")
            return fn(db, user, *args, **kwargs)
    return wrapper


def _editor_url(n: Newsletter) -> str:
    return f"{get_settings().public_base_url}/newsletters/{n.id}"


def _summary(n: Newsletter) -> dict:
    return {"id": n.id, "subject": n.subject or n.topic, "status": n.status, "origin": n.origin,
            "created_at": n.created_at.isoformat() if isinstance(n.created_at, datetime) else None,
            "editor_url": _editor_url(n)}


def _detail(n: Newsletter) -> dict:
    return {**_summary(n), "topic": n.topic, "preheader": n.preheader, "intro": n.intro, "outro": n.outro,
            "sections": [{"index": i, "title": s.get("title", ""), "body": s.get("body", ""),
                          "image_url": s.get("image_url", "")} for i, s in enumerate(n.sections or [])],
            "hero_image_url": n.hero_image_url, "sources": n.sources or [], "error": n.error,
            "sent_at": n.sent_at.isoformat() if n.sent_at else None}


def _contact(c: Contact) -> dict:
    return {"id": c.id, "email": c.email, "first_name": c.first_name, "last_name": c.last_name,
            "company": c.company, "source": c.source, "unsubscribed": c.unsubscribed}


READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


# --- Outils : lecture -------------------------------------------------------------

@_with_user
def _overview(db, user):
    s = user.settings
    return {
        "account": user.email, "brand": s.brand_name, "default_topic": s.default_topic,
        "audience": s.audience_description, "tone": s.tone, "language": s.language,
        "text_ai": s.llm_provider, "image_ai": s.image_provider, "chatgpt_linked": s.codex_linked,
        "drive_folder_configured": bool(s.drive_folder_id), "send_channel": s.send_channel,
        "sender": s.from_email, "hubspot_connected": bool(s.hubspot_token_enc),
        "schedule": {"enabled": s.schedule_enabled, "days": s.schedule_days, "hour": s.schedule_hour},
        "app_url": get_settings().public_base_url,
    }


@mcp.tool(title="Aperçu du compte", annotations=READ)
async def get_account_overview() -> dict:
    """Résumé de l'espace : ligne éditoriale, IA configurée, Drive, canal d'envoi, HubSpot, automatisation."""
    return await _run(_overview)


@_with_user
def _list(db, user, status, limit):
    q = select(Newsletter).where(Newsletter.user_id == user.id)
    if status:
        q = q.where(Newsletter.status == status)
    return {"newsletters": [_summary(n) for n in db.scalars(q.order_by(Newsletter.created_at.desc()).limit(limit))]}


@mcp.tool(title="Lister les newsletters", annotations=READ)
async def list_newsletters(status: str | None = Field(None, description="draft, generating, sent ou failed"),
                           limit: int = Field(20, ge=1, le=100)) -> dict:
    """Liste les newsletters de l'utilisateur, les plus récentes d'abord."""
    return await _run(_list, status, limit)


@_with_user
def _get(db, user, newsletter_id):
    return _detail(own_newsletter(db, user, newsletter_id))


@mcp.tool(title="Lire une newsletter", annotations=READ)
async def get_newsletter(newsletter_id: int) -> dict:
    """Contenu complet d'une newsletter (objet, intro, sections Markdown, images, sources, statut)."""
    return await _run(_get, newsletter_id)


@_with_user
def _list_contacts(db, user, query, include_unsubscribed, limit):
    q = select(Contact).where(Contact.user_id == user.id)
    if not include_unsubscribed:
        q = q.where(Contact.unsubscribed.is_(False))
    if query:
        like = f"%{query.lower()}%"
        q = q.where(or_(Contact.email.ilike(like), Contact.company.ilike(like), Contact.first_name.ilike(like),
                        Contact.last_name.ilike(like)))
    return {"contacts": [_contact(c) for c in db.scalars(q.order_by(Contact.created_at.desc()).limit(limit))]}


@mcp.tool(title="Lister les contacts", annotations=READ)
async def list_contacts(query: str = Field("", description="Filtre sur e-mail, nom ou entreprise"),
                        include_unsubscribed: bool = False, limit: int = Field(100, ge=1, le=1000)) -> dict:
    """Contacts et prospects de l'utilisateur (les désinscrits sont exclus par défaut)."""
    return await _run(_list_contacts, query, include_unsubscribed, limit)


# --- Outils : rédaction -------------------------------------------------------------

@_with_user
def _create(db, user, topic, instructions, use_ai):
    n = blank_newsletter(user, topic, instructions)
    if use_ai:
        n.status, n.subject, n.sections = "generating", "", []
    db.add(n)
    db.flush()
    return n.id, _summary(n)


@mcp.tool(title="Créer une newsletter", annotations=WRITE)
async def create_newsletter(topic: str = Field(..., description="Thème de la newsletter"),
                            instructions: str = Field("", description="Consignes de rédaction"),
                            use_ai: bool = Field(True, description="Générer texte + images avec l'IA "
                                                                   "(Drive + web), sinon brouillon vide")) -> dict:
    """Crée un brouillon. Avec use_ai, la génération tourne en arrière-plan (1 à 5 min) :
    interroge get_newsletter jusqu'à ce que status passe à "draft" (ou "failed")."""
    newsletter_id, summary = await _run(_create, topic, instructions, use_ai)
    if use_ai:
        start_generation(newsletter_id)
    return summary


class SectionIn(BaseModel):
    title: str
    body: str = Field("", description="Texte en Markdown")
    image_url: str = Field("", description="Conserver l'URL existante pour garder l'image")


@_with_user
def _update(db, user, newsletter_id, fields: dict, sections):
    n = own_newsletter(db, user, newsletter_id)
    if n.status not in EDITABLE:
        raise ValueError(f"Newsletter non modifiable (statut : {n.status}).")
    for key, value in fields.items():
        if value is not None:
            setattr(n, key, value[:300] if key in ("subject", "preheader") else value)
    if sections is not None:
        old = {s.get("image_url"): s.get("image_prompt", "") for s in (n.sections or [])}
        n.sections = [{"title": s.title, "body": s.body, "image_url": s.image_url,
                       "image_prompt": old.get(s.image_url, "")} for s in sections][:12]
    if n.status == "failed":
        n.status = "draft"
    return _detail(n)


@mcp.tool(title="Modifier un brouillon", annotations=WRITE)
async def update_newsletter(newsletter_id: int, subject: str | None = None, preheader: str | None = None,
                            intro: str | None = None, outro: str | None = None,
                            sections: list[SectionIn] | None = Field(
                                None, description="Liste COMPLÈTE des sections (remplace l'existante)")) -> dict:
    """Modifie un brouillon. Les champs omis restent inchangés. Markdown accepté dans intro, outro et sections."""
    fields = {"subject": subject, "preheader": preheader, "intro": intro, "outro": outro}
    return await _run(_update, newsletter_id, fields, sections)


@_with_user
def _prepare_image(db, user, newsletter_id, target):
    n = own_newsletter(db, user, newsletter_id)
    if n.status != "draft":
        raise ValueError("L'image ne peut être générée que sur un brouillon prêt.")
    index = None if target == "hero" else int(target)
    if index is not None and not 0 <= index < len(n.sections or []):
        raise ValueError("Index de section invalide.")
    n.status = "generating"
    return index


@mcp.tool(title="Générer une image IA", annotations=WRITE)
async def generate_image(newsletter_id: int,
                         prompt: str = Field(..., description="Description visuelle, sans texte dans l'image"),
                         target: str = Field("hero", description='"hero" (couverture) ou index de section')) -> dict:
    """Génère une illustration IA en arrière-plan (fournisseur d'images de l'utilisateur)."""
    uid = _user_id()
    index = await _run(_prepare_image, newsletter_id, target)
    import threading

    threading.Thread(target=image_job, args=(newsletter_id, uid, index, prompt[:1000]), daemon=True).start()
    return {"status": "generating", "message": "Image en cours ; consulte get_newsletter dans une minute."}


# --- Outils : contacts --------------------------------------------------------------

class ContactIn(BaseModel):
    email: str
    first_name: str = ""
    last_name: str = ""
    company: str = ""


@_with_user
def _add_contacts(db, user, contacts):
    added = sum(upsert_contact(db, user, c.model_dump(), "manual") for c in contacts[:1000])
    return {"added_or_updated": added, "rejected": len(contacts) - added}


@mcp.tool(title="Ajouter des contacts", annotations=WRITE)
async def add_contacts(contacts: list[ContactIn]) -> dict:
    """Ajoute ou met à jour des contacts (dédoublonnés par e-mail). Les désinscrits restent désinscrits."""
    return await _run(_add_contacts, contacts)


@_with_user
def _hubspot(db, user):
    s = user.settings
    token = decrypt(s.hubspot_token_enc)
    if not token:
        raise ValueError("HubSpot n'est pas connecté (Réglages → HubSpot).")
    prospects = hubspot_fetch_prospects(token, list_id=s.hubspot_list_id, lifecycle_stage=s.hubspot_lifecycle_stage)
    return {"imported": sum(upsert_contact(db, user, p, "hubspot") for p in prospects),
            "filter": {"list_id": s.hubspot_list_id, "lifecycle_stage": s.hubspot_lifecycle_stage}}


@mcp.tool(title="Importer les prospects HubSpot",
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
async def import_hubspot_prospects() -> dict:
    """Importe les prospects ciblés depuis HubSpot (liste ou étape du cycle de vie des réglages)."""
    return await _run(_hubspot)


# --- Outils : envoi -----------------------------------------------------------------

@_with_user
def _test(db, user, newsletter_id):
    n = own_newsletter(db, user, newsletter_id)
    send_test(user, n)
    return {"sent_to": user.email}


@mcp.tool(title="M'envoyer un test",
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
async def send_test_email(newsletter_id: int) -> dict:
    """Envoie la newsletter à l'adresse de l'utilisateur uniquement, pour relecture."""
    return await _run(_test, newsletter_id)


@_with_user
def _send(db, user, newsletter_id, contact_ids, confirmation):
    if confirmation != "ENVOYER":
        raise ValueError('Envoi refusé : confirmation doit valoir exactement "ENVOYER", après accord explicite '
                         "de l'utilisateur.")
    if not contact_ids:
        raise ValueError("Indique les identifiants des destinataires (list_contacts).")
    n = own_newsletter(db, user, newsletter_id)
    contacts = recipients_for(db, user, contact_ids)
    try:
        d = send_newsletter(db, user, n, contacts)
    except DeliveryError as exc:
        raise ValueError(str(exc)) from exc
    return {"status": d.status, "recipients": d.recipient_count, "channel": d.channel, "detail": d.detail}


@mcp.tool(title="Envoyer la newsletter (définitif)",
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False,
                                      openWorldHint=True))
async def send_newsletter_now(newsletter_id: int,
                              contact_ids: list[int] = Field(..., description="IDs issus de list_contacts"),
                              confirmation: str = Field(..., description='Doit valoir "ENVOYER"')) -> dict:
    """ENVOI DÉFINITIF aux contacts choisis (SMTP ou Mailchimp de l'utilisateur). Irréversible.
    N'appeler qu'après accord explicite de l'utilisateur sur l'objet et la liste des destinataires."""
    return await _run(_send, newsletter_id, contact_ids, confirmation)


# --- Compatibilité ChatGPT (recherche approfondie) : search / fetch ------------------

@_with_user
def _search(db, user, query):
    like = f"%{query.lower()}%"
    rows = db.scalars(select(Newsletter).where(
        Newsletter.user_id == user.id,
        or_(Newsletter.subject.ilike(like), Newsletter.topic.ilike(like), Newsletter.intro.ilike(like)),
    ).order_by(Newsletter.created_at.desc()).limit(20))
    return {"results": [{"id": str(n.id), "title": n.subject or n.topic or f"Newsletter {n.id}",
                         "url": _editor_url(n)} for n in rows]}


@mcp.tool(title="Rechercher", annotations=READ)
async def search(query: str) -> dict:
    """Recherche dans les newsletters de l'utilisateur (objet, thème, introduction)."""
    return await _run(_search, query)


@_with_user
def _fetch(db, user, doc_id):
    n = own_newsletter(db, user, int(doc_id))
    text = "\n\n".join([n.intro] + [f"## {s.get('title', '')}\n{s.get('body', '')}" for s in n.sections or []]
                       + [n.outro])
    return {"id": str(n.id), "title": n.subject or n.topic, "text": text, "url": _editor_url(n),
            "metadata": {"status": n.status, "created_at": n.created_at.isoformat() if n.created_at else None}}


@mcp.tool(title="Ouvrir un résultat", annotations=READ)
async def fetch(id: str) -> dict:  # noqa: A002 - nom imposé par la spécification ChatGPT
    """Contenu complet d'une newsletter trouvée par search."""
    return await _run(_fetch, id)


# --- Montage dans FastAPI ------------------------------------------------------------

class _MCPProxy:
    """Délègue à l'application Starlette du SDK, reconstruite à chaque démarrage (lifespan)."""

    def __init__(self) -> None:
        self.inner: Any = None

    async def __call__(self, scope, receive, send):
        if self.inner is None:
            from starlette.responses import PlainTextResponse

            await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
            return
        await self.inner(scope, receive, send)


_proxy = _MCPProxy()


def build_mcp_app() -> _MCPProxy:
    return _proxy


@asynccontextmanager
async def mcp_session_manager_run():
    mcp._session_manager = None  # un gestionnaire neuf par démarrage (run() n'est appelable qu'une fois)
    _proxy.inner = mcp.streamable_http_app()
    async with mcp.session_manager.run():
        yield
    _proxy.inner = None
