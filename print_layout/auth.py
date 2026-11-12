"""Локальное хранилище входа на сайты: print_layout/auth/<домен>.json (в .gitignore, вне print_out).

Формат файла (все поля необязательны):
  {"domain": "mangabuff.ru", "cookie": "name=value; name2=value2", "token": "<Bearer>",
   "refresh_token": "...", "email": "...", "password": "...", "note": "...", "updated_at": "2026-10-19 03:10:00"}

Значения НИКОГДА не логируются и не отдаются в UI: наружу идёт только status() — есть ли cookie/токен,
имена cookie (без значений), длина и время обновления.

CLI:
  python -m print_layout.auth list
  python -m print_layout.auth set <домен> --cookie-file C:\\path\\cookie.txt     (или --cookie-stdin)
  python -m print_layout.auth set <домен> --token-stdin  [--refresh-token-stdin]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

AUTH_DIR = Path(__file__).resolve().parent / "auth"
SECRET_KEYS = ("cookie", "token", "refresh_token", "password")
PUBLIC_KEYS = ("email", "note")


def _domain(d: str) -> str:
    d = (d or "").strip().lower()
    if "/" in d or ":" in d:
        from .sources.base import url_domain
        d = url_domain(d)
    d = d[4:] if d.startswith("www.") else d
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z0-9-]+", d or ""):
        raise ValueError(f"плохой домен: {d!r}")
    return d


def path_for(domain: str) -> Path:
    return AUTH_DIR / f"{_domain(domain)}.json"


def load(domain: str) -> dict:
    """Полные данные (с секретами) — только для адаптеров. Пусто, если файла нет."""
    if not domain:
        return {}
    try:
        p = path_for(domain)
    except ValueError:
        return {}
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")) or {}
    except ValueError:
        return {}


COOKIE_ATTRS = {"expires", "max-age", "path", "domain", "samesite", "secure", "httponly", "priority",
                "partitioned", "version", "comment"}


def parse_cookie_input(raw: str) -> tuple[str, dict]:
    """Что угодно из DevTools -> 'a=1; b=2' + отчёт (без значений).

    Понимает: строку заголовка запроса «Cookie: a=1; b=2»; построчные 'a=1'; таблицу DevTools (имя<TAB>значение);
    заголовки ответа set-cookie (в т.ч. формат Chrome «set-cookie» на одной строке, значение на следующей) — из каждой
    берётся только первая пара имя=значение, атрибуты expires/Max-Age/path/… отбрасываются.
    Пары со значением, обрезанным DevTools («…»), или с не-ASCII символами отбрасываются (в отчёте — имена)."""
    t = (raw or "").lstrip("\ufeff").strip()
    rep = {"set_cookie": False, "dropped_truncated": [], "dropped_bad": [], "attrs_dropped": 0}
    pairs: dict = {}
    for line in re.split(r"[\r\n]+", t):
        line = line.strip()
        if not line:
            continue
        low = line.lower().rstrip(":")
        if low in ("cookie", "set-cookie"):
            rep["set_cookie"] = rep["set_cookie"] or low == "set-cookie"
            continue
        first_only = False
        if low.startswith("set-cookie:"):
            rep["set_cookie"], first_only, line = True, True, line.split(":", 1)[1].strip()
        elif low.startswith("cookie:"):
            line = line.split(":", 1)[1].strip()
        if "\t" in line and "=" not in line.split("\t", 1)[0]:  # таблица DevTools: name \t value \t domain …
            cols = line.split("\t")
            segs = [f"{cols[0].strip()}={cols[1].strip()}"] if len(cols) >= 2 and cols[0] and cols[0].lower() != "name" else []
        else:
            segs = [x.strip() for x in line.split(";") if x.strip()]
        if not first_only and any(x.split("=", 1)[0].strip().lower() in COOKIE_ATTRS for x in segs[1:]):
            first_only = rep["set_cookie"] = True
        if first_only:
            rep["attrs_dropped"] += max(0, len(segs) - 1)
            segs = segs[:1]
        for seg in segs:
            if "=" not in seg:
                continue
            n, v = (x.strip() for x in seg.split("=", 1))
            if n.lower() in COOKIE_ATTRS:
                rep["attrs_dropped"] += 1
                continue
            if not n or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", n):
                rep["dropped_bad"].append(n[:40])
                continue
            if "\u2026" in v or v.endswith("..."):
                rep["dropped_truncated"].append(n)
                continue
            if any(ord(ch) > 126 or ord(ch) < 32 for ch in v):
                rep["dropped_bad"].append(n)
                continue
            pairs[n] = v
    rep["names"] = list(pairs)
    rep["has_remember"] = any(n.startswith("remember_web") for n in pairs)
    return "; ".join(f"{n}={v}" for n, v in pairs.items()), rep


def clean_cookie(raw: str) -> str:
    return parse_cookie_input(raw)[0]


def cookie_pairs(cookie: str) -> dict:
    out = {}
    for x in (cookie or "").split(";"):
        if "=" in x:
            n, v = x.split("=", 1)
            out[n.strip()] = v.strip()
    return out


def header_cookie(cookie: str) -> str:
    """Для HTTP-заголовка: только пары, которые можно отправить (обрезанные «…»/не-ASCII выбрасываются)."""
    return "; ".join(f"{n}={v}" for n, v in cookie_pairs(cookie).items()
                     if n and "\u2026" not in v and all(32 <= ord(ch) <= 126 for ch in n + v))


def merge_cookie(domain: str, updates: dict, base_cookie: str | None = None) -> bool:
    """Обновить сохранённые cookie свежими значениями из Set-Cookie (вход не протухает). -> были ли изменения.
    Значения не логируются. Пары не удаляются (даже если сайт их «стёр»)."""
    d = _domain(domain)
    data = load(d)
    cur = cookie_pairs(data.get("cookie") or base_cookie or "")
    if not cur:
        return False
    changed = False
    for n, v in updates.items():
        if not v or v == "deleted" or not all(32 <= ord(ch) <= 126 for ch in n + v):
            continue
        if cur.get(n) != v:
            cur[n] = v
            changed = True
    if not changed:
        return False
    ck = "; ".join(f"{n}={v}" for n, v in cur.items())
    if data:
        update_fields(d, cookie=ck, refreshed_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    else:  # вход был только в session.txt — свежие значения кладём в хранилище (session.txt не трогаем)
        AUTH_DIR.mkdir(parents=True, exist_ok=True)
        p = path_for(d)
        p.write_text(json.dumps({"domain": d, "cookie": ck, "note": "из session.txt + обновления",
                                 "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 "refreshed_at": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    return True


def set_check(domain: str, ok: bool, detail: str = "") -> None:
    """Результат проверки входа (принимает ли сайт). Значений не касается."""
    d = _domain(domain)
    data = load(d)
    if not data:
        return
    data.update(check_ok=bool(ok), checked_at=time.strftime("%Y-%m-%d %H:%M:%S"), check_detail=detail[:200])
    if ok:
        data.pop("invalid_at", None)
    else:
        data["invalid_at"] = data["checked_at"]
    p = path_for(d)
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def clean_token(raw: str) -> str:
    t = (raw or "").strip().strip('"').strip()
    return re.sub(r"^(authorization:\s*)?bearer\s+", "", t, flags=re.I)


def save(domain: str, **values) -> dict:
    """Сохранить/обновить поля. Пустые значения не затирают уже сохранённые. -> status()."""
    d = _domain(domain)
    data = load(d)
    report = None
    if values.get("cookie"):
        ck, report = parse_cookie_input(values["cookie"])
        if not ck:
            why = ("значения обрезаны «…» — в DevTools используйте «Копировать значение»"
                   if report["dropped_truncated"] else "не нашёл пар имя=значение")
            raise ValueError(f"cookie не сохранены: {why}")
        if report["set_cookie"] and data.get("cookie"):  # вставили заголовки ответа — дополняем сохранённые
            cur = cookie_pairs(data["cookie"])
            cur.update(cookie_pairs(ck))
            ck = "; ".join(f"{n}={v}" for n, v in cur.items())
        values["cookie"] = ck
    for k in ("token", "refresh_token"):
        if values.get(k):
            values[k] = clean_token(values[k])
    changed = {k: v for k, v in values.items() if k in SECRET_KEYS + PUBLIC_KEYS and v not in (None, "")}
    if not changed:
        raise ValueError("нечего сохранять: пустые cookie и токен")
    data.update(changed, domain=d, updated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    for k in ("invalid_at", "check_ok", "checked_at", "check_detail"):
        data.pop(k, None)
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    p = path_for(d)
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    st = status(d)
    if report:
        st["cookie_report"] = report
    return st


def update_fields(domain: str, **values) -> None:
    """Служебное обновление (например, свежий token после refresh) без смены updated_at пользователя."""
    d = _domain(domain)
    data = load(d)
    if not data:
        return
    data.update({k: v for k, v in values.items() if v is not None})
    p = path_for(d)
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def mark_invalid(domain: str) -> None:
    """Сайт отверг сохранённый вход — помечаем (значения не трогаем, не удаляем)."""
    if load(domain):
        update_fields(domain, invalid_at=time.strftime("%Y-%m-%d %H:%M:%S"))


def cookie_names(cookie: str) -> list[str]:
    return [c.split("=", 1)[0].strip() for c in (cookie or "").split(";") if "=" in c][:30]


def status(domain: str) -> dict:
    """Безопасная сводка без значений."""
    data = load(domain)
    try:
        d = _domain(domain)
    except ValueError:
        d = domain
    if not data:
        return {"domain": d, "saved": False}
    tok = data.get("token") or ""
    return {"domain": d, "saved": True, "has_cookie": bool(data.get("cookie")),
            "cookie_names": cookie_names(data.get("cookie", "")), "cookie_len": len(data.get("cookie") or ""),
            "has_token": bool(tok), "token_len": len(tok), "has_refresh_token": bool(data.get("refresh_token")),
            "has_login": bool(data.get("email") and data.get("password")),
            "email": _mask_email(data.get("email") or ""), "note": data.get("note") or "",
            "updated_at": data.get("updated_at"), "invalid_at": data.get("invalid_at"),
            "has_remember": any(n.startswith("remember_web") for n in cookie_names(data.get("cookie", ""))),
            "truncated": [n for n, v in cookie_pairs(data.get("cookie", "")).items() if "\u2026" in v],
            "refreshed_at": data.get("refreshed_at"), "check_ok": data.get("check_ok"),
            "checked_at": data.get("checked_at")}


def _mask_email(e: str) -> str:
    if "@" not in e:
        return ""
    n, d = e.split("@", 1)
    return (n[:2] + "…" if len(n) > 2 else n) + "@" + d


def list_all() -> list[dict]:
    if not AUTH_DIR.is_dir():
        return []
    return [status(p.stem) for p in sorted(AUTH_DIR.glob("*.json"))]


def headers(domain: str) -> dict:
    """Cookie/Authorization для запросов к сайту (для адаптеров)."""
    data = load(domain)
    h = {}
    if data.get("cookie") and header_cookie(data["cookie"]):
        h["Cookie"] = header_cookie(data["cookie"])
    if data.get("token"):
        h["Authorization"] = f"Bearer {data['token']}"
    return h


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m print_layout.auth", description="вход на сайты (значения не выводятся)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    s = sub.add_parser("set")
    s.add_argument("domain")
    s.add_argument("--cookie-file")
    s.add_argument("--cookie-stdin", action="store_true")
    s.add_argument("--token-stdin", action="store_true")
    s.add_argument("--refresh-token-stdin", action="store_true")
    s.add_argument("--email")
    s.add_argument("--password-stdin", action="store_true")
    s.add_argument("--note")
    a = ap.parse_args(argv)
    if a.cmd == "list":
        print(json.dumps(list_all(), ensure_ascii=False, indent=1))
        return 0
    vals = {"note": a.note, "email": a.email}
    if a.cookie_file:
        vals["cookie"] = Path(a.cookie_file).read_text(encoding="utf-8", errors="replace")
    stdin_keys = [k for k, on in (("cookie", a.cookie_stdin), ("token", a.token_stdin),
                                  ("refresh_token", a.refresh_token_stdin), ("password", a.password_stdin)) if on]
    if stdin_keys:
        lines = sys.stdin.read().splitlines()
        for k, v in zip(stdin_keys, lines):
            vals[k] = v
    print(json.dumps(save(a.domain, **vals), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
