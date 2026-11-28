"""Mots de passe, chiffrement des secrets utilisateurs et jetons à usage unique."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import AuthToken, User


# --- Mots de passe -----------------------------------------------------------

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except ValueError:
        return False


def password_problem(password: str) -> str | None:
    if len(password) < 10:
        return "Le mot de passe doit contenir au moins 10 caractères."
    if password.isalpha() or password.isdigit():
        return "Mélangez lettres et chiffres ou symboles."
    return None


# --- Chiffrement des secrets (clés API, mots de passe SMTP, jetons) ------------

def _fernet() -> Fernet:
    digest = hashlib.sha256(("fernet:" + get_settings().secret_key).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value: str) -> str:
    if not value:
        return ""
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(value: str) -> str:
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken:
        return ""


# --- Jetons e-mail (vérification, réinitialisation) ---------------------------

def _hash_token(token: str) -> str:
    return hmac.new(get_settings().secret_key.encode(), token.encode(), hashlib.sha256).hexdigest()


def issue_token(db: Session, user: User, purpose: str, hours: int = 24) -> str:
    token = secrets.token_urlsafe(32)
    db.add(
        AuthToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=_hash_token(token),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=hours),
        )
    )
    db.flush()
    return token


def consume_token(db: Session, token: str, purpose: str) -> User | None:
    row = db.scalar(
        select(AuthToken).where(AuthToken.token_hash == _hash_token(token), AuthToken.purpose == purpose)
    )
    if row is None or row.used:
        return None
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    if expires < datetime.now(timezone.utc):
        return None
    row.used = True
    return db.get(User, row.user_id)


# --- CSRF ---------------------------------------------------------------------

def csrf_token_for(session_id: str) -> str:
    return hmac.new(get_settings().secret_key.encode(), ("csrf:" + session_id).encode(), hashlib.sha256).hexdigest()
