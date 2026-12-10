"""Rendu HTML e-mail (tables + styles en ligne, compatible Gmail/Outlook)."""

from __future__ import annotations

import html as html_lib
import re

import bleach
import markdown as md
from jinja2 import Environment, PackageLoader, select_autoescape

from .config import get_settings
from .models import Newsletter, UserSettings

_env = Environment(loader=PackageLoader("newsletter_app", "templates"), autoescape=select_autoescape(["html"]))

ALLOWED_TAGS = ["p", "br", "strong", "em", "b", "i", "a", "ul", "ol", "li", "h3", "h4", "blockquote", "code"]
ALLOWED_ATTRS = {"a": ["href", "title"]}


def markdown_to_html(text: str) -> str:
    raw = md.markdown(text or "", extensions=["sane_lists"])
    clean = bleach.clean(raw, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS, protocols=["http", "https", "mailto"])
    # styles en ligne pour les clients mail
    clean = clean.replace("<p>", '<p style="margin:0 0 14px 0;">')
    clean = clean.replace("<a ", '<a style="color:inherit;text-decoration:underline;" ')
    return clean


def absolute(url: str) -> str:
    if not url or url.startswith(("http://", "https://")):
        return url
    return get_settings().public_base_url + url


def render_newsletter(
    n: Newsletter,
    s: UserSettings,
    *,
    first_name: str = "",
    unsubscribe_url: str = "",
    mailchimp: bool = False,
) -> str:
    """HTML final. En mode Mailchimp, on utilise les balises de fusion *|FNAME|* et *|UNSUB|*."""
    greeting_name = "*|FNAME|*" if mailchimp else html_lib.escape(first_name)
    sections = [
        {
            "title": sec.get("title", ""),
            "body_html": markdown_to_html(sec.get("body", "")),
            "image_url": absolute(sec.get("image_url", "")),
        }
        for sec in (n.sections or [])
    ]
    return _env.get_template("email/newsletter.html").render(
        n=n,
        s=s,
        brand=s.brand_name or "Newsletter",
        color=s.brand_color if re.fullmatch(r"#[0-9A-Fa-f]{6}", s.brand_color or "") else "#2D6A4F",
        intro_html=markdown_to_html(n.intro),
        outro_html=markdown_to_html(n.outro),
        hero_url=absolute(n.hero_image_url),
        sections=sections,
        greeting_name=greeting_name,
        unsubscribe_url="*|UNSUB|*" if mailchimp else unsubscribe_url,
    )


def to_plain_text(n: Newsletter) -> str:
    parts = [n.subject, "", n.intro]
    for sec in n.sections or []:
        parts += ["", sec.get("title", "").upper(), sec.get("body", "")]
    parts += ["", n.outro]
    return "\n".join(parts)
