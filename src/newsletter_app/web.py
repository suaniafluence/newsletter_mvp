"""Application FastAPI : comptes, brouillons, contacts, réglages, liaison ChatGPT."""

from __future__ import annotations

import csv
import io
import logging
import secrets
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, sources
from .config import get_settings
from .db import create_all, get_db
from .delivery import DeliveryError, recipients_for, send_newsletter, send_test
from .generator import run_generation
from .integrations import IntegrationError, hubspot_fetch_prospects
from .llm import codex
from .mailer import send_system_email
from .mcp_server import build_mcp_app, mcp_session_manager_run
from .models import ApiToken, Contact, Delivery, Newsletter, OAuthClient, User, UserSettings
from . import oauth
from .render import render_newsletter
from .scheduler import DAYS, start_background_scheduler
from .services import blank_newsletter, clean_email, image_job, own_newsletter, upsert_contact
from .security import (
    consume_token, csrf_token_for, decrypt, encrypt, hash_password, issue_token, password_problem,
    verify_password,
)

log = logging.getLogger(__name__)
BASE_DIR = Path(__file__).parent
settings = get_settings()
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["status_labels"] = {
    "draft": "Brouillon", "generating": "Génération en cours…", "sent": "Envoyée",
    "failed": "Échec", "sending": "Envoi…",
}
_stop = threading.Event()


@asynccontextmanager
async def lifespan(app: FastAPI):
    for d in (settings.media_dir, settings.codex_homes_dir, settings.workspaces_dir):
        d.mkdir(parents=True, exist_ok=True)
    create_all()
    if settings.scheduler_enabled:
        start_background_scheduler(_stop)
    async with mcp_session_manager_run():
        yield
    _stop.set()


app = FastAPI(title="Newsletter Studio", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware, secret_key=settings.secret_key, session_cookie="ns_session",
    same_site="lax", https_only=settings.cookie_secure, max_age=60 * 60 * 24 * 14,
)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

CSRF_EXEMPT_PREFIXES = ("/u/", "/oauth/register", "/oauth/token", "/oauth/revoke")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if not request.url.path.endswith("/preview"):
        response.headers.setdefault("X-Frame-Options", "DENY")
    return response


# --- Helpers ---------------------------------------------------------------------

def session_id(request: Request) -> str:
    if "sid" not in request.session:
        request.session["sid"] = secrets.token_urlsafe(16)
    return request.session["sid"]


async def csrf_protect(request: Request) -> None:
    if request.method != "POST" or request.url.path.startswith(CSRF_EXEMPT_PREFIXES):
        return
    expected = csrf_token_for(session_id(request))
    supplied = request.headers.get("X-CSRF-Token")
    if not supplied:
        form = await request.form()
        supplied = form.get("csrf")
    if not supplied or not secrets.compare_digest(str(supplied), expected):
        raise HTTPException(403, "Jeton CSRF invalide. Rechargez la page.")


app.router.dependencies.append(Depends(csrf_protect))


def render(request: Request, name: str, ctx: dict | None = None, status: int = 200) -> HTMLResponse:
    ctx = dict(ctx or {})
    ctx.setdefault("user", None)
    ctx["request"] = request
    ctx["csrf"] = csrf_token_for(session_id(request))
    ctx["flash"] = request.session.pop("flash", None)
    return templates.TemplateResponse(request, name, ctx, status_code=status)


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, exc: LoginRequired):
    return redirect("/login")


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if user is None:
        raise LoginRequired()
    if user.settings is None:
        user.settings = UserSettings(user_id=user.id)
        db.flush()
    return user


_attempts: dict[str, list[float]] = defaultdict(list)


def rate_limited(key: str, limit: int = 8, window: int = 900) -> bool:
    now = time.time()
    _attempts[key] = [t for t in _attempts[key] if now - t < window]
    if len(_attempts[key]) >= limit:
        return True
    _attempts[key].append(now)
    return False


def send_verification(db: Session, user: User) -> None:
    token = issue_token(db, user, "verify", hours=48)
    url = f"{settings.public_base_url}/verify/{token}"
    send_system_email(user.email, "Confirmez votre adresse e-mail",
                      templates.get_template("email/system.html").render(
                          title="Bienvenue sur Newsletter Studio",
                          text="Confirmez votre adresse pour activer votre compte.", url=url, cta="Confirmer"))


# --- Public ---------------------------------------------------------------------

@app.get("/healthz")
def healthz():
    return {"ok": True, "version": __version__}


@app.get("/media/{name}")
def media(name: str):
    if not name.endswith(".png") or "/" in name or "\\" in name or ".." in name:
        raise HTTPException(404)
    path = settings.media_dir / name
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "public, max-age=31536000"})


@app.get("/u/{token}", response_class=HTMLResponse)
def unsubscribe_page(token: str, request: Request, db: Session = Depends(get_db)):
    c = db.scalar(select(Contact).where(Contact.unsubscribe_token == token))
    if c is None:
        raise HTTPException(404)
    return render(request, "unsubscribe.html", {"contact": c, "done": c.unsubscribed})


@app.post("/u/{token}", response_class=HTMLResponse)
def unsubscribe(token: str, request: Request, db: Session = Depends(get_db)):
    c = db.scalar(select(Contact).where(Contact.unsubscribe_token == token))
    if c is None:
        raise HTTPException(404)
    c.unsubscribed = True
    return render(request, "unsubscribe.html", {"contact": c, "done": True})


# --- Comptes --------------------------------------------------------------------

@app.get("/signup", response_class=HTMLResponse)
def signup_form(request: Request):
    if not settings.allow_signup:
        return render(request, "auth/closed.html")
    return render(request, "auth/signup.html")


@app.post("/signup", response_class=HTMLResponse)
async def signup(request: Request, db: Session = Depends(get_db)):
    if not settings.allow_signup:
        raise HTTPException(403)
    form = await request.form()
    email = clean_email(str(form.get("email", "")))
    password = str(form.get("password", ""))
    name = str(form.get("name", "")).strip()[:200]
    error = None
    if not email:
        error = "Adresse e-mail invalide."
    elif problem := password_problem(password):
        error = problem
    elif db.scalar(select(User).where(User.email == email)):
        error = "Un compte existe déjà avec cette adresse."
    if error:
        return render(request, "auth/signup.html", {"error": error, "email": email or "", "name": name}, 400)
    user = User(email=email, name=name, password_hash=hash_password(password),
                email_verified=not settings.require_email_verification)
    db.add(user)
    db.flush()
    user.settings = UserSettings(user_id=user.id, from_email=email, from_name=name)
    if settings.require_email_verification:
        send_verification(db, user)
        return render(request, "auth/check_email.html", {"email": email})
    request.session["uid"] = user.id
    return redirect("/")


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return render(request, "auth/login.html", {"allow_signup": settings.allow_signup})


@app.post("/login", response_class=HTMLResponse)
async def login(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()
    ip = request.client.host if request.client else "?"
    if rate_limited(f"login:{ip}") or rate_limited(f"login:{email}"):
        return render(request, "auth/login.html", {"error": "Trop de tentatives, réessayez plus tard."}, 429)
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not verify_password(str(form.get("password", "")), user.password_hash):
        return render(request, "auth/login.html",
                      {"error": "Identifiants incorrects.", "email": email, "allow_signup": settings.allow_signup}, 400)
    if not user.email_verified:
        send_verification(db, user)
        return render(request, "auth/login.html", {
            "error": "Adresse non confirmée. Un nouveau lien vient de vous être envoyé.", "email": email}, 400)
    next_url = safe_next(request.session.get("next"))
    request.session.clear()
    request.session["uid"] = user.id
    return redirect(next_url)


def safe_next(url: str | None) -> str:
    return url if url and url.startswith("/") and not url.startswith("//") else "/"


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return redirect("/login")


@app.get("/verify/{token}")
def verify(token: str, request: Request, db: Session = Depends(get_db)):
    user = consume_token(db, token, "verify")
    if user is None:
        flash(request, "Lien invalide ou expiré.", "error")
        return redirect("/login")
    user.email_verified = True
    request.session["uid"] = user.id
    flash(request, "Adresse confirmée, bienvenue !")
    return redirect("/settings")


@app.get("/forgot", response_class=HTMLResponse)
def forgot_form(request: Request):
    return render(request, "auth/forgot.html")


@app.post("/forgot", response_class=HTMLResponse)
async def forgot(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user and not rate_limited(f"reset:{email}", limit=3, window=3600):
        token = issue_token(db, user, "reset", hours=2)
        url = f"{settings.public_base_url}/reset/{token}"
        send_system_email(email, "Réinitialisation de votre mot de passe",
                          templates.get_template("email/system.html").render(
                              title="Mot de passe oublié ?",
                              text="Ce lien est valable 2 heures. Ignorez ce message si vous n'êtes pas à l'origine "
                                   "de la demande.", url=url, cta="Choisir un nouveau mot de passe"))
    return render(request, "auth/check_email.html", {"email": email, "reset": True})


@app.get("/reset/{token}", response_class=HTMLResponse)
def reset_form(token: str, request: Request):
    return render(request, "auth/reset.html", {"token": token})


@app.post("/reset/{token}", response_class=HTMLResponse)
async def reset(token: str, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    password = str(form.get("password", ""))
    if problem := password_problem(password):
        return render(request, "auth/reset.html", {"token": token, "error": problem}, 400)
    user = consume_token(db, token, "reset")
    if user is None:
        flash(request, "Lien invalide ou expiré.", "error")
        return redirect("/forgot")
    user.password_hash = hash_password(password)
    user.email_verified = True
    request.session.clear()
    request.session["uid"] = user.id
    flash(request, "Mot de passe mis à jour.")
    return redirect("/")


# --- Tableau de bord & brouillons ----------------------------------------------

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    newsletters = list(db.scalars(
        select(Newsletter).where(Newsletter.user_id == user.id).order_by(Newsletter.created_at.desc()).limit(50)))
    stats = {
        "drafts": sum(1 for n in newsletters if n.status == "draft"),
        "sent": db.scalar(select(func.count()).select_from(Newsletter)
                          .where(Newsletter.user_id == user.id, Newsletter.status == "sent")),
        "contacts": db.scalar(select(func.count()).select_from(Contact)
                              .where(Contact.user_id == user.id, Contact.unsubscribed.is_(False))),
    }
    return render(request, "dashboard.html", {"user": user, "newsletters": newsletters, "stats": stats,
                                              "s": user.settings, "days_fr": DAYS_FR})


@app.get("/newsletters/new", response_class=HTMLResponse)
def new_form(request: Request, user: User = Depends(current_user)):
    return render(request, "new.html", {"user": user, "s": user.settings})


@app.post("/newsletters/new")
async def create_newsletter(request: Request, background: BackgroundTasks,
                            user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = await request.form()
    mode = form.get("mode", "ai")
    n = blank_newsletter(user, str(form.get("topic", "")), str(form.get("instructions", "")))
    if mode == "ai":
        n.status, n.subject, n.sections = "generating", "", []
    db.add(n)
    db.flush()
    if mode == "ai":
        db.commit()
        background.add_task(run_generation, n.id)
    return redirect(f"/newsletters/{n.id}")


@app.get("/newsletters/{nid}", response_class=HTMLResponse)
def editor(nid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    deliveries = list(db.scalars(select(Delivery).where(Delivery.newsletter_id == n.id, Delivery.user_id == user.id)
                                 .order_by(Delivery.created_at.desc())))
    return render(request, "editor.html", {"user": user, "n": n, "s": user.settings, "deliveries": deliveries})


@app.get("/newsletters/{nid}/status")
def status(nid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    return {"status": n.status, "error": n.error}


@app.get("/newsletters/{nid}/preview", response_class=HTMLResponse)
def preview(nid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    first = user.name.split(" ")[0] if user.name else "Prénom"
    return HTMLResponse(render_newsletter(n, user.settings, first_name=first, unsubscribe_url="#"))


@app.post("/newsletters/{nid}")
async def save(nid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    if n.status not in ("draft", "failed"):
        raise HTTPException(409, "Cette newsletter n'est plus modifiable.")
    form = await request.form()
    n.subject = str(form.get("subject", ""))[:300]
    n.preheader = str(form.get("preheader", ""))[:300]
    n.intro = str(form.get("intro", ""))
    n.outro = str(form.get("outro", ""))
    count = int(form.get("section_count", 0) or 0)
    old = n.sections or []
    sections = []
    for i in range(min(count, 12)):
        prev = old[i] if i < len(old) else {}
        if form.get(f"s{i}_delete"):
            continue
        sections.append({
            "title": str(form.get(f"s{i}_title", "")),
            "body": str(form.get(f"s{i}_body", "")),
            "image_prompt": str(form.get(f"s{i}_image_prompt", "")),
            "image_url": "" if form.get(f"s{i}_remove_image") else prev.get("image_url", ""),
        })
    if form.get("add_section"):
        sections.append({"title": "Nouvelle section", "body": "", "image_prompt": "", "image_url": ""})
    n.sections = sections
    if n.status == "failed" and n.subject:
        n.status = "draft"
    flash(request, "Brouillon enregistré.")
    return redirect(f"/newsletters/{n.id}")


@app.post("/newsletters/{nid}/regenerate")
async def regenerate(nid: int, request: Request, background: BackgroundTasks,
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    if n.status in ("sending", "sent", "generating"):
        raise HTTPException(409)
    form = await request.form()
    n.instructions = str(form.get("instructions", n.instructions))[:4000]
    n.status, n.error = "generating", ""
    db.commit()
    background.add_task(run_generation, n.id)
    return redirect(f"/newsletters/{n.id}")


@app.post("/newsletters/{nid}/image")
async def regenerate_image(nid: int, request: Request, background: BackgroundTasks,
                           user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    if n.status != "draft":
        raise HTTPException(409)
    form = await request.form()
    target = str(form.get("target", "hero"))
    prompt = str(form.get("prompt", "")).strip()[:1000]
    index = None if target == "hero" else int(target)
    if index is not None and not (0 <= index < len(n.sections or [])):
        raise HTTPException(400)
    if not prompt:
        flash(request, "Décrivez l'image souhaitée.", "error")
        return redirect(f"/newsletters/{n.id}")
    n.status = "generating"
    db.commit()
    background.add_task(image_job, n.id, user.id, index, prompt)
    return redirect(f"/newsletters/{n.id}")


@app.post("/newsletters/{nid}/test")
def test_send(nid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    try:
        send_test(user, n)
        flash(request, f"E-mail de test envoyé à {user.email}.")
    except Exception as exc:  # noqa: BLE001
        flash(request, f"Échec de l'envoi de test : {exc}", "error")
    return redirect(f"/newsletters/{n.id}")


@app.post("/newsletters/{nid}/drive")
def export_drive(nid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    s = user.settings
    folder = s.drive_export_folder_id or s.drive_folder_id
    if not folder:
        flash(request, "Aucun dossier Drive configuré.", "error")
        return redirect(f"/newsletters/{n.id}")
    try:
        link = sources.export_to_drive(folder, f"Brouillon – {n.subject}", render_newsletter(n, s, unsubscribe_url="#"))
        flash(request, f"Brouillon déposé sur Drive : {link}")
    except Exception as exc:  # noqa: BLE001
        flash(request, f"Export Drive impossible : {exc}", "error")
    return redirect(f"/newsletters/{n.id}")


@app.post("/newsletters/{nid}/delete")
def delete_newsletter(nid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    db.delete(n)
    flash(request, "Newsletter supprimée.")
    return redirect("/")


@app.get("/newsletters/{nid}/send", response_class=HTMLResponse)
def send_form(nid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    contacts = recipients_for(db, user, [])
    return render(request, "send.html", {"user": user, "n": n, "s": user.settings, "contacts": contacts})


@app.post("/newsletters/{nid}/send")
async def do_send(nid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = own_newsletter(db, user, nid)
    form = await request.form()
    if form.get("confirm") != "ENVOYER":
        flash(request, "Tapez ENVOYER pour confirmer l'envoi définitif.", "error")
        return redirect(f"/newsletters/{n.id}/send")
    ids = [int(x) for x in form.getlist("contact_ids") if str(x).isdigit()]
    if not ids:
        flash(request, "Sélectionnez au moins un destinataire.", "error")
        return redirect(f"/newsletters/{n.id}/send")
    contacts = recipients_for(db, user, ids)
    try:
        d = send_newsletter(db, user, n, contacts)
    except DeliveryError as exc:
        flash(request, str(exc), "error")
        return redirect(f"/newsletters/{n.id}/send")
    if d.status == "error":
        flash(request, f"Échec de l'envoi : {d.detail}", "error")
    else:
        flash(request, f"Newsletter envoyée à {d.recipient_count} destinataire(s).")
    return redirect(f"/newsletters/{n.id}")


# --- Contacts -------------------------------------------------------------------

@app.get("/contacts", response_class=HTMLResponse)
def contacts_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    contacts = list(db.scalars(select(Contact).where(Contact.user_id == user.id).order_by(Contact.created_at.desc())))
    return render(request, "contacts.html", {"user": user, "contacts": contacts, "s": user.settings,
                                             "hubspot_ready": bool(user.settings.hubspot_token_enc)})


@app.post("/contacts")
async def add_contacts(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = await request.form()
    raw = str(form.get("bulk", "")).strip()
    added = 0
    if raw:
        reader = csv.reader(io.StringIO(raw), delimiter=";" if ";" in raw.splitlines()[0] else ",")
        for row in reader:
            if not row or "@" not in row[0]:
                continue
            row += [""] * 3
            added += upsert_contact(db, user, {"email": row[0], "first_name": row[1].strip(),
                                               "last_name": row[2].strip(), "company": row[3].strip()}, "manual")
    else:
        added += upsert_contact(db, user, {k: str(form.get(k, "")) for k in
                                           ("email", "first_name", "last_name", "company")}, "manual")
    flash(request, f"{added} contact(s) ajouté(s) ou mis à jour.")
    return redirect("/contacts")


@app.post("/contacts/hubspot")
def sync_hubspot(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = user.settings
    token = decrypt(s.hubspot_token_enc)
    if not token:
        flash(request, "Connectez HubSpot dans les réglages.", "error")
        return redirect("/contacts")
    try:
        prospects = hubspot_fetch_prospects(token, list_id=s.hubspot_list_id, lifecycle_stage=s.hubspot_lifecycle_stage)
    except (IntegrationError, Exception) as exc:  # noqa: BLE001
        flash(request, f"HubSpot : {exc}", "error")
        return redirect("/contacts")
    count = sum(upsert_contact(db, user, p, "hubspot") for p in prospects)
    flash(request, f"{count} prospect(s) importé(s) depuis HubSpot.")
    return redirect("/contacts")


@app.post("/contacts/{cid}/delete")
def delete_contact(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.scalar(select(Contact).where(Contact.id == cid, Contact.user_id == user.id))
    if c is None:
        raise HTTPException(404)
    db.delete(c)
    return redirect("/contacts")


# --- Réglages -------------------------------------------------------------------

DAYS_FR = {"mon": "Lun", "tue": "Mar", "wed": "Mer", "thu": "Jeu", "fri": "Ven", "sat": "Sam", "sun": "Dim"}


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = user.settings
    return render(request, "settings.html", {
        "user": user, "s": s, "days": DAYS_FR,
        "instance_llm": settings.default_llm_allowed(user.email),
        "service_account": sources.service_account_email(),
        "has": {k: bool(getattr(s, k)) for k in ("llm_api_key_enc", "image_api_key_enc", "smtp_password_enc",
                                                  "mailchimp_api_key_enc", "hubspot_token_enc")},
        "tab": request.query_params.get("tab", "editorial"),
        **connectors_context(db, user),
    })


TEXT_FIELDS = {
    "editorial": ["brand_name", "brand_color", "default_topic", "audience_description", "tone", "language"],
    "ai": ["llm_provider", "llm_base_url", "llm_model", "image_provider", "image_base_url", "image_model"],
    "sources": ["drive_folder_id", "drive_export_folder_id"],
    "sending": ["send_channel", "from_name", "from_email", "smtp_host", "smtp_security", "smtp_user",
                "mailchimp_list_id", "postal_address"],
    "hubspot": ["hubspot_list_id", "hubspot_lifecycle_stage"],
    "schedule": [],
}
SECRET_FIELDS = {
    "ai": ["llm_api_key", "image_api_key"],
    "sending": ["smtp_password", "mailchimp_api_key"],
    "hubspot": ["hubspot_token"],
}
CHOICES = {"llm_provider": {"api", "codex", "instance"}, "image_provider": {"api", "codex", "none"},
           "send_channel": {"smtp", "mailchimp"}, "smtp_security": {"ssl", "starttls", "none"}}


@app.post("/settings/{tab}")
async def save_settings(tab: str, request: Request, user: User = Depends(current_user)):
    if tab not in TEXT_FIELDS:
        raise HTTPException(404)
    s = user.settings
    form = await request.form()
    for field in TEXT_FIELDS[tab]:
        value = str(form.get(field, "")).strip()
        if field in CHOICES and value not in CHOICES[field]:
            continue
        if field == "from_email" and value and not clean_email(value):
            flash(request, "Adresse d'expédition invalide.", "error")
            return redirect(f"/settings?tab={tab}")
        setattr(s, field, value)
    for field in SECRET_FIELDS.get(tab, []):
        value = str(form.get(field, "")).strip()
        if form.get(f"clear_{field}"):
            setattr(s, f"{field}_enc", "")
        elif value:
            setattr(s, f"{field}_enc", encrypt(value))
    if tab == "sources":
        s.use_web_search = bool(form.get("use_web_search"))
    if tab == "sending":
        s.smtp_port = int(form.get("smtp_port") or 587)
    if tab == "schedule":
        s.schedule_enabled = bool(form.get("schedule_enabled"))
        s.schedule_days = ",".join(d for d in DAYS if form.get(f"day_{d}")) or "mon"
        s.schedule_hour = max(0, min(23, int(form.get("schedule_hour") or 8)))
    if tab == "editorial":
        user.name = str(form.get("name", user.name)).strip()[:200]
    if s.llm_provider == "instance" and not settings.default_llm_allowed(user.email):
        s.llm_provider = "api"
    flash(request, "Réglages enregistrés.")
    return redirect(f"/settings?tab={tab}")


@app.post("/settings/codex/start")
def codex_start(user: User = Depends(current_user)):
    try:
        login = codex.start_device_login(user.id)
    except codex.CodexError as exc:
        return JSONResponse({"state": "failed", "detail": str(exc)}, status_code=500)
    return codex.device_login_state(login.user_id)


@app.get("/settings/codex/status")
def codex_status(user: User = Depends(current_user)):
    state = codex.device_login_state(user.id)
    if state.get("state") == "linked" and not user.settings.codex_linked:
        user.settings.codex_linked = True
    return state


@app.post("/settings/codex/unlink")
def codex_unlink(request: Request, user: User = Depends(current_user)):
    codex.unlink(user.id)
    s = user.settings
    s.codex_linked = False
    if s.llm_provider == "codex":
        s.llm_provider = "api"
    if s.image_provider == "codex":
        s.image_provider = "api"
    flash(request, "Compte ChatGPT dissocié.")
    return redirect("/settings?tab=ai")


@app.post("/settings/account/delete")
async def delete_account(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = await request.form()
    if not verify_password(str(form.get("password", "")), user.password_hash):
        flash(request, "Mot de passe incorrect.", "error")
        return redirect("/settings?tab=account")
    codex.unlink(user.id)
    db.delete(user)
    request.session.clear()
    return redirect("/login")


# --- OAuth (consentement) & connecteurs IA (MCP) ---------------------------------

app.include_router(oauth.router)


def optional_user(request: Request, db: Session) -> User | None:
    uid = request.session.get("uid")
    return db.get(User, uid) if uid else None


@app.get("/oauth/authorize", response_class=HTMLResponse)
def authorize_form(request: Request, db: Session = Depends(get_db)):
    params = request.query_params
    client, error = oauth.validate_authorize_params(db, params)
    if client is None:
        return render(request, "oauth/error.html", {"error": error}, 400)
    if error:
        return oauth.authorization_redirect(params["redirect_uri"], error="invalid_request",
                                            error_description=error, state=params.get("state", ""))
    user = optional_user(request, db)
    if user is None:
        request.session["next"] = str(request.url.path) + "?" + str(request.url.query)
        flash(request, f"Connectez-vous pour autoriser « {client.client_name} ».")
        return redirect("/login")
    return render(request, "oauth/consent.html", {"client": client, "user": user, "params": dict(params),
                                                  "redirect_host": urlparse(params["redirect_uri"]).netloc})


@app.post("/oauth/authorize")
async def authorize(request: Request, db: Session = Depends(get_db)):
    user = optional_user(request, db)
    if user is None:
        raise LoginRequired()
    form = await request.form()
    params = {k: str(form.get(k, "")) for k in ("client_id", "redirect_uri", "response_type", "code_challenge",
                                                "code_challenge_method", "state", "scope", "resource")}
    client, error = oauth.validate_authorize_params(db, params)
    if client is None:
        return render(request, "oauth/error.html", {"error": error}, 400)
    if error or form.get("decision") != "allow":
        return oauth.authorization_redirect(params["redirect_uri"], error="access_denied", state=params["state"],
                                            iss=oauth.issuer())
    code = oauth.create_code(db, client, user, params)
    return oauth.authorization_redirect(params["redirect_uri"], code=code, state=params["state"],
                                        iss=oauth.issuer())


def connectors_context(db: Session, user: User) -> dict:
    tokens = list(db.scalars(select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.revoked.is_(False))
                             .order_by(ApiToken.created_at.desc())))
    personal = [t for t in tokens if t.kind == "personal"]
    client_ids = sorted({t.client_id for t in tokens if t.kind in ("access", "refresh") and t.client_id})
    clients = [db.get(OAuthClient, cid) for cid in client_ids]
    return {"mcp_url": oauth.mcp_resource_url(), "personal_tokens": personal,
            "oauth_clients": [c for c in clients if c is not None],
            "new_token": None}


@app.post("/settings/connectors/token")
async def create_personal_token(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = await request.form()
    name = str(form.get("name", "")).strip()[:200] or "Jeton personnel"
    token = oauth.issue_api_token(db, user.id, "personal", name=name)
    ctx = connectors_context(db, user)
    ctx["new_token"] = token
    return render(request, "settings.html", {"user": user, "s": user.settings, "days": DAYS_FR, "tab": "connectors",
                                             "has": {}, **ctx})


@app.post("/settings/connectors/token/{tid}/revoke")
def revoke_personal_token(tid: int, request: Request, user: User = Depends(current_user),
                          db: Session = Depends(get_db)):
    t = db.scalar(select(ApiToken).where(ApiToken.id == tid, ApiToken.user_id == user.id))
    if t is None:
        raise HTTPException(404)
    t.revoked = True
    flash(request, "Jeton révoqué.")
    return redirect("/settings?tab=connectors")


@app.post("/settings/connectors/client/{client_id}/revoke")
def revoke_client(client_id: str, request: Request, user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    oauth.revoke_client_for_user(db, user.id, client_id)
    flash(request, "Accès révoqué.")
    return redirect("/settings?tab=connectors")


# Serveur MCP (Streamable HTTP) sur /mcp — monté en dernier pour ne masquer aucune route.
app.mount("/", build_mcp_app())
