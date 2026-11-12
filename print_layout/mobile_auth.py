# -*- coding: utf-8 -*-
"""t388: PIN + cookie-сессии для мобильной панели (companion :43126)."""
from __future__ import annotations

import secrets
import threading
import time
from pathlib import Path

COOKIE = "mp_mobile_sess"
PIN_FILE_NAME = ".mobile_pin"
SESSION_TTL_SEC = 60 * 60 * 24 * 30  # 30 дней

_lock = threading.Lock()
_sessions: dict[str, float] = {}  # token -> expires_at


def pin_path(state_dir: Path) -> Path:
    return Path(state_dir) / PIN_FILE_NAME


def ensure_pin(path: Path) -> str:
    """Создаёт 6-значный PIN при отсутствии файла; иначе читает существующий."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        pin = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        if pin.isdigit() and len(pin) >= 4:
            return pin
    pin = f"{secrets.randbelow(1_000_000):06d}"
    path.write_text(pin + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except Exception:
        pass
    return pin


def verify_pin(path: Path, pin: str | None) -> bool:
    if not pin or not isinstance(pin, str):
        return False
    try:
        real = ensure_pin(path)
    except Exception:
        return False
    return secrets.compare_digest(real, pin.strip())


def create_session(_pin_file: Path | None = None) -> str:
    tok = secrets.token_urlsafe(24)
    with _lock:
        _sessions[tok] = time.time() + SESSION_TTL_SEC
    return tok


def check_session(token: str | None) -> bool:
    if not token:
        return False
    now = time.time()
    with _lock:
        exp = _sessions.get(token)
        if not exp:
            return False
        if exp < now:
            _sessions.pop(token, None)
            return False
        return True


def revoke_session(token: str | None) -> None:
    if not token:
        return
    with _lock:
        _sessions.pop(token, None)


def parse_cookie(header: str | None, name: str = COOKIE) -> str | None:
    if not header:
        return None
    for part in header.split(";"):
        part = part.strip()
        if part.startswith(name + "="):
            return part[len(name) + 1:].strip() or None
    return None


def set_cookie_header(token: str) -> str:
    # SameSite=Strict: не уходит с чужих сайтов; без Secure — LAN http
    return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL_SEC}"


def clear_cookie_header() -> str:
    return f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
