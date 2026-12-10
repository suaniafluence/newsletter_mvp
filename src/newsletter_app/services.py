"""Opérations métier partagées par l'interface web et le serveur MCP.

Toutes les fonctions prennent l'utilisateur en paramètre et ne touchent qu'à ses données."""

from __future__ import annotations

import threading

from email_validator import EmailNotValidError, validate_email
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import session_scope
from .generator import generate_image_url, run_generation
from .models import Contact, Newsletter, User

EDITABLE = ("draft", "failed")


class NotFound(HTTPException):
    def __init__(self, what: str = "Ressource"):
        super().__init__(404, f"{what} introuvable.")


def clean_email(value: str) -> str | None:
    try:
        return validate_email(value.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        return None


def own_newsletter(db: Session, user: User, newsletter_id: int) -> Newsletter:
    """Isolation : une newsletter n'est accessible qu'à son propriétaire."""
    n = db.scalar(select(Newsletter).where(Newsletter.id == newsletter_id, Newsletter.user_id == user.id))
    if n is None:
        raise NotFound("Newsletter")
    return n


def upsert_contact(db: Session, user: User, data: dict, source: str) -> bool:
    email = clean_email(data.get("email", ""))
    if not email:
        return False
    c = db.scalar(select(Contact).where(Contact.user_id == user.id, Contact.email == email))
    if c is None:
        c = Contact(user_id=user.id, email=email, source=source)
        db.add(c)
        db.flush()
    for field in ("first_name", "last_name", "company", "hubspot_id"):
        if data.get(field):
            setattr(c, field, str(data[field])[:200])
    return True


def start_generation(newsletter_id: int) -> None:
    threading.Thread(target=run_generation, args=(newsletter_id,), daemon=True).start()


def image_job(nid: int, user_id: int, index: int | None, prompt: str) -> None:
    with session_scope() as db:
        n = db.get(Newsletter, nid)
        user = db.get(User, user_id)
        try:
            url = generate_image_url(db, user, prompt)
            if index is None:
                n.hero_image_url = url
            else:
                sections = list(n.sections)
                sections[index] = {**sections[index], "image_url": url, "image_prompt": prompt}
                n.sections = sections
            n.error = ""
        except Exception as exc:  # noqa: BLE001
            n.error = f"Image : {exc}"
        n.status = "draft"


def blank_newsletter(user: User, topic: str, instructions: str = "") -> Newsletter:
    return Newsletter(user_id=user.id, topic=topic[:2000], instructions=instructions[:4000], status="draft",
                      subject=topic[:300] or "Nouvelle newsletter",
                      sections=[{"title": "Première section", "body": "", "image_prompt": "", "image_url": ""}])
