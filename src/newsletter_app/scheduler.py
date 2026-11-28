"""Automatisation : crée des brouillons 1 à N fois par semaine selon les réglages de chaque
utilisateur. Un verrou consultatif PostgreSQL évite les doublons si plusieurs pods tournent.
Les brouillons ne sont JAMAIS envoyés automatiquement : l'utilisateur reçoit un e-mail pour relire."""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from .config import get_settings
from .db import get_engine, session_scope
from .generator import run_generation
from .mailer import send_system_email
from .models import Newsletter, User, UserSettings

log = logging.getLogger(__name__)
LOCK_ID = 74_2026_11
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def is_due(s: UserSettings, now: datetime) -> bool:
    if not s.schedule_enabled:
        return False
    days = {d.strip() for d in s.schedule_days.split(",") if d.strip()}
    today = now.strftime("%Y-%m-%d")
    return DAYS[now.weekday()] in days and now.hour >= s.schedule_hour and s.last_scheduled_run != today


def tick() -> int:
    """Lance les générations dues. Retourne le nombre de brouillons créés."""
    now = datetime.now(ZoneInfo(get_settings().timezone))
    engine = get_engine()
    is_pg = engine.dialect.name == "postgresql"
    with engine.connect() as conn:
        if is_pg and not conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": LOCK_ID}).scalar():
            return 0
        try:
            to_run: list[tuple[int, str]] = []
            with session_scope() as db:
                for s in db.scalars(select(UserSettings).where(UserSettings.schedule_enabled.is_(True))):
                    if not is_due(s, now):
                        continue
                    s.last_scheduled_run = now.strftime("%Y-%m-%d")
                    n = Newsletter(user_id=s.user_id, topic=s.default_topic, status="generating",
                                   origin="schedule")
                    db.add(n)
                    db.flush()
                    to_run.append((n.id, db.get(User, s.user_id).email))
            for newsletter_id, email in to_run:
                run_generation(newsletter_id)
                url = f"{get_settings().public_base_url}/newsletters/{newsletter_id}"
                send_system_email(email, "Votre brouillon de newsletter est prêt",
                                  f"<p>Un nouveau brouillon vous attend. Relisez-le avant envoi :</p>"
                                  f"<p><a href='{url}'>{url}</a></p>")
            return len(to_run)
        finally:
            if is_pg:
                conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})


def start_background_scheduler(stop: threading.Event) -> threading.Thread:
    interval = get_settings().scheduler_interval_seconds

    def loop() -> None:
        while not stop.wait(interval):
            try:
                created = tick()
                if created:
                    log.info("Planificateur : %s brouillon(s) généré(s)", created)
            except Exception:  # noqa: BLE001
                log.exception("Erreur du planificateur")

    thread = threading.Thread(target=loop, name="scheduler", daemon=True)
    thread.start()
    return thread


def main() -> None:
    """Exécution ponctuelle (CronJob Kubernetes) : `newsletter-scheduler`."""
    logging.basicConfig(level=logging.INFO)
    print(f"{tick()} brouillon(s) généré(s)")


if __name__ == "__main__":
    main()
