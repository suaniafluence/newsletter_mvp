"""Intégration ChatGPT Business / Plus via le SDK Codex.

* Liaison du compte : `codex login --device-auth` affiche une URL et un code à
  8 caractères (ex. ``ABCD-EFGH``) que l'utilisateur saisit sur auth.openai.com.
* Chaque utilisateur a son propre ``CODEX_HOME`` (identifiants isolés).
* La génération passe par ``codex_bridge/bridge.mjs`` qui utilise ``@openai/codex-sdk``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config import get_settings

CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4,5})\b")
URL_RE = re.compile(r"https://\S+")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class CodexError(RuntimeError):
    pass


def codex_home(user_id: int) -> Path:
    path = get_settings().codex_homes_dir / str(user_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def codex_binary() -> str:
    bridge_bin = get_settings().codex_bridge_dir / "node_modules" / ".bin"
    for name in ("codex", "codex.cmd"):
        candidate = bridge_bin / name
        if candidate.exists():
            return str(candidate)
    found = shutil.which("codex")
    if not found:
        raise CodexError("CLI Codex introuvable : lancez `npm ci` dans codex_bridge/.")
    return found


def _env(user_id: int) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI_", "CODEX_API"))}
    env["CODEX_HOME"] = str(codex_home(user_id))
    return env


# --- Liaison par code d'appareil ---------------------------------------------

@dataclass
class DeviceLogin:
    user_id: int
    process: subprocess.Popen
    started: float = field(default_factory=time.time)
    url: str = ""
    code: str = ""
    output: list[str] = field(default_factory=list)

    @property
    def finished(self) -> bool:
        return self.process.poll() is not None

    @property
    def succeeded(self) -> bool:
        return self.finished and self.process.returncode == 0


_logins: dict[int, DeviceLogin] = {}
_lock = threading.Lock()


def start_device_login(user_id: int) -> DeviceLogin:
    with _lock:
        existing = _logins.get(user_id)
        if existing and not existing.finished and time.time() - existing.started < 900:
            return existing
        proc = subprocess.Popen(
            [codex_binary(), "login", "--device-auth"],
            env=_env(user_id),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        login = DeviceLogin(user_id=user_id, process=proc)
        _logins[user_id] = login

    def reader() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = ANSI_RE.sub("", raw).strip()
            login.output.append(line)
            if not login.code and (m := CODE_RE.search(line)):
                login.code = m.group(1)
            if not login.url and (u := URL_RE.search(line)):
                login.url = u.group(0).rstrip(".,)")

    threading.Thread(target=reader, daemon=True).start()
    # Laisse le temps à la CLI d'afficher le code
    for _ in range(40):
        if login.code or login.finished:
            break
        time.sleep(0.25)
    return login


def device_login_state(user_id: int) -> dict:
    login = _logins.get(user_id)
    if login is None:
        return {"state": "idle", "linked": is_linked(user_id)}
    if login.succeeded:
        return {"state": "linked", "linked": True}
    if login.finished:
        return {"state": "failed", "linked": False, "detail": "\n".join(login.output[-5:])}
    return {"state": "pending", "code": login.code, "url": login.url or "https://auth.openai.com/codex/device"}


def is_linked(user_id: int) -> bool:
    try:
        result = subprocess.run(
            [codex_binary(), "login", "status"],
            env=_env(user_id),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (CodexError, OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and "not logged in" not in (result.stdout + result.stderr).lower()


def unlink(user_id: int) -> None:
    shutil.rmtree(codex_home(user_id), ignore_errors=True)
    _logins.pop(user_id, None)


# --- Exécution via le SDK -----------------------------------------------------

def run_bridge(user_id: int, prompt: str, *, mode: str = "text", workdir: Path | None = None) -> dict:
    """Appelle le pont Node (SDK Codex). mode = "text" (lecture seule) ou "image" (écriture)."""
    settings = get_settings()
    workdir = workdir or (settings.workspaces_dir / str(user_id) / "codex")
    workdir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"prompt": prompt, "mode": mode, "workingDirectory": str(workdir.resolve())})
    try:
        result = subprocess.run(
            ["node", str(settings.codex_bridge_dir / "bridge.mjs")],
            input=payload,
            env=_env(user_id),
            capture_output=True,
            text=True,
            timeout=settings.codex_timeout_seconds,
            cwd=str(settings.codex_bridge_dir),
        )
    except subprocess.TimeoutExpired as exc:
        raise CodexError("Codex n'a pas répondu à temps.") from exc
    except FileNotFoundError as exc:
        raise CodexError("Node.js est requis pour le SDK Codex.") from exc
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise CodexError(f"Réponse vide de Codex. {result.stderr[-500:]}")
    data = json.loads(lines[-1])
    if not data.get("ok"):
        raise CodexError(data.get("error", "Erreur Codex inconnue"))
    return data


def complete(user_id: int, prompt: str) -> str:
    return run_bridge(user_id, prompt, mode="text")["text"]


def generate_image(user_id: int, prompt: str, out_dir: Path) -> Path:
    """Utilise l'outil de génération d'images de Codex ($imagegen) avec le compte ChatGPT."""
    out_dir.mkdir(parents=True, exist_ok=True)
    before = {p.name for p in out_dir.glob("*.png")}
    run_bridge(
        user_id,
        "$imagegen Crée une image PNG au format paysage (1536x1024) pour illustrer une newsletter. "
        f"Description : {prompt}. Pas de texte dans l'image. Enregistre un unique fichier PNG "
        "dans le répertoire courant, sans modifier d'autre fichier.",
        mode="image",
        workdir=out_dir,
    )
    new = [p for p in out_dir.glob("*.png") if p.name not in before]
    if not new:
        raise CodexError("Codex n'a produit aucune image.")
    return max(new, key=lambda p: p.stat().st_mtime)
