"""Pipeline de génération : sources (Drive + web) → plan/rédaction LLM → images IA → brouillon.

Rien n'est envoyé ici : le résultat est toujours un brouillon que l'utilisateur relit.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path

from sqlalchemy.orm import Session

from .config import get_settings
from .db import session_scope
from .llm.providers import image_generator_for, text_llm_for
from .models import MediaAsset, Newsletter, User
from .sources import SourceError, SourceItem, read_drive_folder, search_web

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """Tu es rédacteur en chef d'une newsletter B2B. Tu écris en {language}, avec un ton {tone}.
Tu t'appuies UNIQUEMENT sur les sources fournies, sans inventer de chiffres ni de faits.
Tu réponds exclusivement par un objet JSON valide, sans texte autour."""

USER_PROMPT = """Marque / expéditeur : {brand}
Audience cible : {audience}
Thème : {topic}
Consignes particulières : {instructions}

SOURCES :
{sources}

Rédige une newsletter de 3 à 5 sections. Format JSON attendu :
{{
  "subject": "objet de l'e-mail (max 70 caractères, accrocheur, sans emoji excessif)",
  "preheader": "texte d'aperçu (max 110 caractères)",
  "intro": "paragraphe d'introduction en Markdown",
  "hero_image_prompt": "description visuelle (en anglais) d'une illustration de couverture, sans texte",
  "sections": [
    {{"title": "...", "body": "2 à 4 paragraphes en Markdown, avec un lien vers la source si disponible",
      "image_prompt": "description visuelle (en anglais) d'une illustration, sans texte, ou chaîne vide"}}
  ],
  "outro": "conclusion + appel à l'action en Markdown"
}}"""


def format_sources(items: list[SourceItem]) -> str:
    if not items:
        return "(aucune source : rédige une newsletter d'analyse générale sur le thème, sans affirmations datées)"
    return "\n\n".join(
        f"[{i}] ({it.origin}) {it.title}\nURL : {it.url or 'n/a'}\n{it.content}" for i, it in enumerate(items, 1)
    )


def parse_json(text: str) -> dict:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("Le LLM n'a pas renvoyé de JSON.")
    return json.loads(text[start : end + 1])


def collect_sources(s, topic: str) -> tuple[list[SourceItem], list[str]]:
    items: list[SourceItem] = []
    warnings: list[str] = []
    if s.drive_folder_id:
        try:
            items += read_drive_folder(s.drive_folder_id)
        except SourceError as exc:
            warnings.append(str(exc))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Drive : {exc}")
    if s.use_web_search and topic:
        try:
            items += search_web(topic)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Recherche web : {exc}")
    return items, warnings


def _store_image(db: Session, user: User, src: Path, prompt: str) -> str:
    asset = MediaAsset(user_id=user.id, filename="", prompt=prompt)
    db.add(asset)
    db.flush()
    media_dir = get_settings().media_dir
    media_dir.mkdir(parents=True, exist_ok=True)
    dest = media_dir / f"{asset.id}.png"
    shutil.move(str(src), dest)
    asset.filename = dest.name
    return f"/media/{dest.name}"


def generate_image_url(db: Session, user: User, prompt: str) -> str:
    gen = image_generator_for(user, user.settings)
    if gen is None or not prompt:
        return ""
    tmp = get_settings().workspaces_dir / str(user.id) / "images"
    return _store_image(db, user, gen.generate(prompt, tmp), prompt)


def run_generation(newsletter_id: int) -> None:
    """Exécuté en tâche de fond : remplit le brouillon `newsletter_id`."""
    with session_scope() as db:
        n = db.get(Newsletter, newsletter_id)
        if n is None:
            return
        user = db.get(User, n.user_id)
        s = user.settings
        try:
            topic = n.topic or s.default_topic or "Actualités de notre secteur"
            items, warnings = collect_sources(s, topic)
            llm = text_llm_for(user, s)
            raw = llm.complete(
                SYSTEM_PROMPT.format(language=s.language, tone=s.tone),
                USER_PROMPT.format(
                    brand=s.brand_name or user.name or user.email,
                    audience=s.audience_description or "dirigeants et décideurs de PME",
                    topic=topic,
                    instructions=n.instructions or "aucune",
                    sources=format_sources(items),
                ),
            )
            data = parse_json(raw)
            n.subject = str(data.get("subject", ""))[:300] or topic[:300]
            n.preheader = str(data.get("preheader", ""))[:300]
            n.intro = data.get("intro", "")
            n.outro = data.get("outro", "")
            n.sources = [{"title": it.title, "url": it.url, "origin": it.origin} for it in items]
            sections = [
                {"title": sec.get("title", ""), "body": sec.get("body", ""),
                 "image_prompt": sec.get("image_prompt", ""), "image_url": ""}
                for sec in data.get("sections", [])
            ]
            db.flush()

            # Images IA : couverture + jusqu'à 2 illustrations de section
            image_errors = []
            try:
                n.hero_image_url = generate_image_url(db, user, data.get("hero_image_prompt", ""))
                for sec in [x for x in sections if x["image_prompt"]][:2]:
                    sec["image_url"] = generate_image_url(db, user, sec["image_prompt"])
            except Exception as exc:  # noqa: BLE001 - le texte reste exploitable sans images
                image_errors.append(f"Images : {exc}")
            n.sections = sections
            n.status = "draft"
            n.error = "\n".join(warnings + image_errors)
        except Exception as exc:  # noqa: BLE001
            log.exception("Génération échouée pour la newsletter %s", newsletter_id)
            n.status = "failed"
            n.error = str(exc)[:2000]
