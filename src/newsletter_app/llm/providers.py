"""Fournisseurs LLM (texte) et images, résolus selon les réglages de chaque utilisateur.

* ``api``      : toute API compatible OpenAI (OpenAI, Mistral, Groq, OpenRouter, Ollama distant…)
* ``instance`` : LLM local de l'instance (ex. Ollama sur le serveur), réservé aux e-mails autorisés
* ``codex``    : compte ChatGPT Business/Plus de l'utilisateur via le SDK Codex
"""

from __future__ import annotations

import base64
import ipaddress
import socket
import uuid
from urllib.parse import urlparse
from pathlib import Path
from typing import Protocol

import requests

from ..config import get_settings
from ..models import User, UserSettings
from ..security import decrypt
from . import codex


class ProviderError(RuntimeError):
    pass


def assert_public_url(url: str) -> str:
    """Empêche un utilisateur de viser des services internes (SSRF) avec une URL d'API personnalisée."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ProviderError("URL d'API invalide.")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443)
    except socket.gaierror as exc:
        raise ProviderError(f"Hôte introuvable : {parsed.hostname}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ProviderError("Les adresses internes ne sont pas autorisées pour une API personnalisée.")
    return url


class TextLLM(Protocol):
    def complete(self, system: str, prompt: str) -> str: ...


class ImageGenerator(Protocol):
    def generate(self, prompt: str, out_dir: Path) -> Path: ...


class OpenAICompatibleLLM:
    def __init__(self, base_url: str, model: str, api_key: str):
        self.base_url, self.model, self.api_key = base_url.rstrip("/"), model, api_key

    def complete(self, system: str, prompt: str) -> str:
        resp = requests.post(
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": self.model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                "temperature": 0.7,
            },
            timeout=600,
        )
        if resp.status_code >= 400:
            raise ProviderError(f"LLM {resp.status_code} : {resp.text[:300]}")
        return resp.json()["choices"][0]["message"]["content"]


class CodexLLM:
    def __init__(self, user_id: int):
        self.user_id = user_id

    def complete(self, system: str, prompt: str) -> str:
        return codex.complete(
            self.user_id,
            f"{system}\n\nN'exécute aucune commande et ne modifie aucun fichier : réponds directement.\n\n{prompt}",
        )


class OpenAIImages:
    def __init__(self, base_url: str, model: str, api_key: str):
        self.base_url, self.model, self.api_key = base_url.rstrip("/"), model, api_key

    def generate(self, prompt: str, out_dir: Path) -> Path:
        resp = requests.post(
            f"{self.base_url}/images/generations",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "prompt": prompt, "size": "1536x1024", "n": 1},
            timeout=300,
        )
        if resp.status_code >= 400:
            raise ProviderError(f"Images {resp.status_code} : {resp.text[:300]}")
        item = resp.json()["data"][0]
        if item.get("b64_json"):
            content = base64.b64decode(item["b64_json"])
        else:
            content = requests.get(item["url"], timeout=120).content
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{uuid.uuid4().hex}.png"
        path.write_bytes(content)
        return path


class CodexImages:
    def __init__(self, user_id: int):
        self.user_id = user_id

    def generate(self, prompt: str, out_dir: Path) -> Path:
        return codex.generate_image(self.user_id, prompt, out_dir)


def text_llm_for(user: User, s: UserSettings) -> TextLLM:
    if s.llm_provider == "codex":
        if not s.codex_linked:
            raise ProviderError("Compte ChatGPT non associé (Réglages → IA).")
        return CodexLLM(user.id)
    if s.llm_provider == "instance":
        cfg = get_settings()
        if not cfg.default_llm_allowed(user.email):
            raise ProviderError("Le LLM local de l'instance n'est pas autorisé pour ce compte.")
        return OpenAICompatibleLLM(cfg.default_llm_base_url, cfg.default_llm_model, cfg.default_llm_api_key)
    key = decrypt(s.llm_api_key_enc)
    if not key:
        raise ProviderError("Clé API LLM manquante (Réglages → IA).")
    return OpenAICompatibleLLM(assert_public_url(s.llm_base_url), s.llm_model, key)


def image_generator_for(user: User, s: UserSettings) -> ImageGenerator | None:
    if s.image_provider == "none":
        return None
    if s.image_provider == "codex":
        if not s.codex_linked:
            raise ProviderError("Compte ChatGPT non associé : impossible de générer les images.")
        return CodexImages(user.id)
    key = decrypt(s.image_api_key_enc) or decrypt(s.llm_api_key_enc)
    if not key:
        raise ProviderError("Clé API images manquante (Réglages → IA).")
    return OpenAIImages(assert_public_url(s.image_base_url), s.image_model, key)
