"""Envoi d'e-mails : SMTP système (comptes) et SMTP personnel de l'utilisateur (newsletters)."""

from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from .config import get_settings

log = logging.getLogger(__name__)


@dataclass
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str
    security: str  # "ssl" | "starttls" | "none"


def system_smtp() -> SmtpConfig:
    s = get_settings()
    return SmtpConfig(s.smtp_host, s.smtp_port, s.smtp_user, s.smtp_password, s.smtp_security)


def _connect(cfg: SmtpConfig) -> smtplib.SMTP:
    context = ssl.create_default_context()
    if cfg.security == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.port, context=context, timeout=30)
    else:
        server = smtplib.SMTP(cfg.host, cfg.port, timeout=30)
        if cfg.security == "starttls":
            server.starttls(context=context)
    if cfg.user:
        server.login(cfg.user, cfg.password)
    return server


def build_message(
    sender: str, to: str, subject: str, html: str, text: str = "", headers: dict[str, str] | None = None
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid()
    for key, value in (headers or {}).items():
        msg[key] = value
    msg.set_content(text or "Ouvrez ce message dans un client compatible HTML.")
    msg.add_alternative(html, subtype="html")
    return msg


def send_messages(cfg: SmtpConfig, messages: list[EmailMessage]) -> tuple[int, list[str]]:
    """Envoie une série de messages sur une seule connexion. Retourne (succès, erreurs)."""
    ok, errors = 0, []
    with _connect(cfg) as server:
        for msg in messages:
            try:
                server.send_message(msg)
                ok += 1
            except smtplib.SMTPException as exc:
                errors.append(f"{msg['To']}: {exc}")
    return ok, errors


def send_system_email(to: str, subject: str, html: str, text: str = "") -> bool:
    s = get_settings()
    try:
        send_messages(system_smtp(), [build_message(s.smtp_from, to, subject, html, text)])
        return True
    except Exception:  # noqa: BLE001 - on journalise sans bloquer le parcours utilisateur
        log.exception("Échec de l'envoi d'un e-mail système à %s", to)
        return False


def sender_header(name: str, email: str) -> str:
    return formataddr((name, email)) if name else email
