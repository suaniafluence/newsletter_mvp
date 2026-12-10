"""Envoi définitif d'un brouillon validé : SMTP personnel ou Mailchimp."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .integrations import hubspot_log_email, mailchimp_create_draft, mailchimp_send, mailchimp_sync_members
from .mailer import SmtpConfig, build_message, send_messages, sender_header
from .models import Contact, Delivery, Newsletter, User
from .render import render_newsletter, to_plain_text
from .security import decrypt


class DeliveryError(RuntimeError):
    pass


def user_smtp(s) -> SmtpConfig:
    if not (s.smtp_host and s.from_email):
        raise DeliveryError("SMTP personnel non configuré (Réglages → Envoi).")
    return SmtpConfig(s.smtp_host, s.smtp_port, s.smtp_user, decrypt(s.smtp_password_enc), s.smtp_security)


def unsubscribe_url(c: Contact) -> str:
    return f"{get_settings().public_base_url}/u/{c.unsubscribe_token}"


def send_test(user: User, n: Newsletter) -> None:
    s = user.settings
    html = render_newsletter(n, s, first_name=user.name.split(" ")[0] if user.name else "",
                             unsubscribe_url=get_settings().public_base_url)
    msg = build_message(sender_header(s.from_name, s.from_email), user.email, f"[TEST] {n.subject}",
                        html, to_plain_text(n))
    _, errors = send_messages(user_smtp(s), [msg])
    if errors:
        raise DeliveryError("; ".join(errors))


def recipients_for(db: Session, user: User, contact_ids: list[int]) -> list[Contact]:
    q = select(Contact).where(Contact.user_id == user.id, Contact.unsubscribed.is_(False))
    if contact_ids:
        q = q.where(Contact.id.in_(contact_ids))
    return list(db.scalars(q))


def send_newsletter(db: Session, user: User, n: Newsletter, contacts: list[Contact]) -> Delivery:
    s = user.settings
    if n.status not in ("draft", "failed_send"):
        raise DeliveryError("Seul un brouillon peut être envoyé.")
    if not contacts:
        raise DeliveryError("Aucun destinataire sélectionné.")
    if not s.postal_address:
        raise DeliveryError("Renseignez votre adresse postale (obligatoire dans les e-mails de prospection).")

    n.status = "sending"
    db.flush()
    delivery = Delivery(user_id=user.id, newsletter_id=n.id, channel=s.send_channel)

    try:
        if s.send_channel == "mailchimp":
            key = decrypt(s.mailchimp_api_key_enc)
            if not (key and s.mailchimp_list_id):
                raise DeliveryError("Mailchimp non configuré (Réglages → Envoi).")
            payload = [{"email": c.email, "first_name": c.first_name, "last_name": c.last_name} for c in contacts]
            mailchimp_sync_members(key, s.mailchimp_list_id, payload)
            html = render_newsletter(n, s, mailchimp=True)
            campaign_id = mailchimp_create_draft(key, s.mailchimp_list_id, n.subject, n.preheader, s.from_name,
                                                 s.from_email, html, [c.email for c in contacts])
            mailchimp_send(key, campaign_id)
            delivery.recipient_count = len(contacts)
            delivery.detail = f"Campagne Mailchimp {campaign_id}"
        else:
            cfg = user_smtp(s)
            sender = sender_header(s.from_name, s.from_email)
            text = to_plain_text(n)
            messages = []
            for c in contacts:
                unsub = unsubscribe_url(c)
                html = render_newsletter(n, s, first_name=c.first_name, unsubscribe_url=unsub)
                messages.append(build_message(sender, c.email, n.subject, html, text, headers={
                    "List-Unsubscribe": f"<{unsub}>",
                    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                }))
            ok, errors = send_messages(cfg, messages)
            delivery.recipient_count = ok
            delivery.detail = "\n".join(errors[:50])
            delivery.status = "ok" if not errors else ("partial" if ok else "error")

        # Trace dans HubSpot (best effort)
        token = decrypt(s.hubspot_token_enc)
        if token:
            for c in [c for c in contacts if c.hubspot_id][:200]:
                try:
                    hubspot_log_email(token, c.hubspot_id, n.subject, f"Newsletter « {n.subject} »")
                except Exception:  # noqa: BLE001
                    break

        n.status = "sent" if delivery.status != "error" else "draft"
        n.sent_at = datetime.now(timezone.utc)
    except Exception as exc:
        n.status = "draft"
        delivery.status = "error"
        delivery.detail = str(exc)[:2000]
    db.add(delivery)
    db.flush()
    return delivery
