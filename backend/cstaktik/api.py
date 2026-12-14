"""FastAPI: Demo-Upload, Auswertung im Hintergrund mit Fortschritt, Report-Abruf."""

from __future__ import annotations

import json
import base64
import os
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from jinja2 import Environment, FileSystemLoader, select_autoescape

from cstaktik import pipeline
from cstaktik.config import load_rules_config

app = FastAPI(title="cstaktik")


import contextvars

# SteamID des eingeloggten Nutzers (mit Steam verbunden): Seiten zeigen dann nur sein Profil
_ME: contextvars.ContextVar[str | None] = contextvars.ContextVar("cstaktik_me", default=None)


# Name des eingeloggten Nutzers (auch ohne Steam-Verbindung), None ohne Accounts
_USER: contextvars.ContextVar[str | None] = contextvars.ContextVar("cstaktik_user", default=None)


def _me() -> str | None:
    return _ME.get()


def _visible(h: dict) -> bool:
    """Darf der eingeloggte Nutzer dieses Match sehen? Nur Matches, in denen er (mit Steam verbunden) mitgespielt
    hat. Eingeloggt ohne Steam-Verbindung: keine. Ohne Accounts (kein Login): alle."""
    if _USER.get() is None:
        return True
    me = _me()
    return bool(me) and me in (h.get("players") or {})


def _own_only(sid: str) -> None:
    """Mit Steam verbunden: nur den eigenen Plan ändern."""
    me = _me()
    if me and sid != me:
        raise HTTPException(403, "Nur dein eigener Plan.")


def _mine(sids):
    """Nur der eigene Spieler, wenn der Nutzer mit Steam verbunden ist; sonst alle (z. B. ohne Login)."""
    me = _me()
    if _USER.get() is not None and not me:  # eingeloggt, aber (noch) nicht mit Steam verbunden: niemand
        return []
    return [s for s in sids if s == me] if me else list(sids)


_SEEN_LOCK = threading.RLock()


def _seen(user: str | None) -> tuple[str, list[str]] | None:
    """Gesehene Reports des Nutzers: (seit wann gezählt wird, Dateinamen). Ältere Matches gelten als gesehen,
    sonst wäre beim ersten Mal alles "neu"."""
    if not user:
        return None
    from cstaktik import accounts

    raw = accounts.get_setting(f"seen:{user}")
    try:
        d = json.loads(raw) if raw else None
    except ValueError:
        d = None
    if not d:
        with _SEEN_LOCK:
            raw = accounts.get_setting(f"seen:{user}")  # gleichzeitiger erster Aufruf: nicht überschreiben
            d = json.loads(raw) if raw else {"since": pipeline.coaching_now(), "files": []}
            if not raw:
                accounts.set_setting(f"seen:{user}", json.dumps(d))
    return d["since"], list(d.get("files") or [])


def _mark_seen(user: str, file: str) -> None:
    from cstaktik import accounts

    with _SEEN_LOCK:
        since, files = _seen(user)
        if file not in files:
            keep = files[-499:] + [file]  # begrenzt, älteste zuerst raus; ältere fallen ohnehin unter "since"
            accounts.set_setting(f"seen:{user}", json.dumps({"since": since, "files": keep}))


def _is_new(h: dict, seen: tuple[str, list[str]] | None) -> bool:
    return bool(seen and h.get("report_file") and (h.get("analyzed_at") or "") > seen[0]
                and h["report_file"] not in seen[1])


async def _personal_report(resp: Response, me: str) -> Response:
    """Report (fertige HTML-Datei) für den eingeloggten Spieler: SteamID einsetzen, die Seite blendet die Teile
    anderer Spieler aus. Die Datei selbst bleibt unverändert."""
    body = b"".join([chunk async for chunk in resp.body_iterator])
    tag = f'<script>window.__ME="{me}";</script></head>'.encode()
    body = body.replace(b"</head>", tag, 1)
    headers = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-length", "etag", "last-modified")}
    return Response(body, status_code=resp.status_code, headers=headers)


_PUBLIC = {"/login", "/fonts.css", "/setup", "/auth/steam", "/auth/steam/callback", "/manifest.webmanifest", "/sw.js",
           "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"}
_FAILS: dict[tuple, list[float]] = {}  # Login-Fehlversuche je IP und Name (Schutz gegen Durchprobieren)


@app.middleware("http")
async def _password(request: Request, call_next):
    """Optionaler Passwortschutz (HTTP Basic) für alle Seiten inkl. Reports.

    Aktiv, wenn die Umgebungsvariable CSTAKTIK_PASSWORD gesetzt ist (Benutzer: CSTAKTIK_USER, Standard "coach").
    """
    redirect = _https_only(request)
    if redirect is not None:
        return redirect
    if request.method == "POST":
        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        # eigene Adresse: Host, hinter einem Proxy auch X-Forwarded-Host, zusätzlich CSTAKTIK_ALLOWED_HOSTS
        hosts = {request.headers.get("host", ""), request.headers.get("x-forwarded-host", "")}
        hosts |= {h.strip() for h in os.environ.get("CSTAKTIK_ALLOWED_HOSTS", "").split(",") if h.strip()}
        if origin and urlparse(origin).netloc not in hosts - {""}:  # "null" (Sandbox) gilt als fremd
            return Response("Fremde Herkunft", status_code=403)
    from cstaktik import accounts

    if accounts.has_users():  # Accounts angelegt: Login über die Seite /login, Sitzung im Cookie
        user = accounts.read_session(request.cookies.get(accounts.COOKIE))
        if user or request.url.path in _PUBLIC:
            request.state.user = user
            me = (accounts.get_steam(user).get("steamid") or None) if user else None
            _ME.set(me)
            _USER.set(user)
            m = re.fullmatch(r"/reports/([^/]+\.html)", request.url.path)
            if user and m and not _report_visible(m.group(1)):  # fremdes Match: gibt es für diesen Nutzer nicht
                return Response("Report nicht gefunden.", status_code=404)
            if me and request.url.path.startswith("/reports/"):  # keine 304 aus dem Cache: die Seite wird angepasst
                request.scope["headers"] = [(k, v) for k, v in request.scope["headers"]
                                            if k not in (b"if-none-match", b"if-modified-since")]
            resp = await call_next(request)
            if user and m and resp.status_code == 200:
                _mark_seen(user, m.group(1))
            if me and request.url.path.startswith("/reports/") and resp.headers.get("content-type", "").startswith("text/html"):
                return await _personal_report(resp, me)
            return resp
        if request.method == "GET" and not request.url.path.startswith("/api/"):
            from urllib.parse import quote

            return RedirectResponse(f"/login?next={quote(request.url.path)}", status_code=303)
        return Response("Login erforderlich", status_code=401)
    request.state.user = None
    password = os.environ.get("CSTAKTIK_PASSWORD")  # alter Schutz per Browser-Dialog, solange es keine Accounts gibt
    if not password:
        return await call_next(request)
    user = os.environ.get("CSTAKTIK_USER", "coach")
    header = request.headers.get("authorization", "")
    if header.lower().startswith("basic "):
        try:
            got_user, _, got_pw = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            got_user, got_pw = "", ""
        if secrets.compare_digest(got_user.encode(), user.encode()) and secrets.compare_digest(
            got_pw.encode(), password.encode()
        ):
            return await call_next(request)
    return Response("Login erforderlich", status_code=401, headers={"WWW-Authenticate": 'Basic realm="cstaktik"'})

pipeline.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/reports", StaticFiles(directory=pipeline.REPORTS_DIR, html=True), name="reports")
_env = Environment(loader=FileSystemLoader([Path(__file__).parent / "web", Path(__file__).parent / "report" / "templates"]),
                   autoescape=select_autoescape(["html"]))
_env.globals["font_css"] = lambda: __import__("cstaktik.fonts", fromlist=["font_css"]).font_css()
__import__("cstaktik.callouts", fromlist=["register"]).register(_env)
_env.globals["callouts_js"] = __import__("cstaktik.callouts", fromlist=["JS"]).JS


class _GoalCfg:
    """Auftrags-Schwellen aus rules.yaml für die Texte (immer aktuell, keine festen Zahlen im Template)."""

    def __getattr__(self, name: str):
        return load_rules_config()["goals"].get(name, {"min_count": 3, "min_master_rounds": 40}.get(name))


_env.globals["goal_cfg"] = _GoalCfg()

# Auswertung läuft im Hintergrund: Der Browser muss nach dem Upload nicht offen bleiben.
_executor = ThreadPoolExecutor(max_workers=1)
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_TITLE = re.compile(r"<title>(.*?)</title>", re.S)
_SCORE = re.compile(r"^(.*?)\s+(\d+):(\d+)\s+–")


def _same_unpacked(packed: Path, dem: Path, suffix: str) -> bool:
    """Ist die gepackte Datei entpackt identisch mit ``dem``? Blockweise, ohne Zwischendatei."""
    try:
        with pipeline.open_packed(packed, suffix) as a, dem.open("rb") as b:
            while True:
                x, y = a.read(1 << 20), b.read(1 << 20)
                if x != y:
                    return False
                if not x:
                    return True
    except Exception:  # noqa: BLE001 - kaputt oder anderes Format: nicht dieselbe Demo
        return False


def _safe_name(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", pipeline.demo_stem(Path(name).name)).strip("._") or "demo"
    return stem[:80]


def _report_entries() -> list[dict]:
    """Reports für die Startseite; Map und Ergebnis kommen aus dem <title> des Reports."""
    out = []
    for p in sorted(pipeline.REPORTS_DIR.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True):
        if p.name == "fortschritt.html":  # CLI-Export der Fortschritts-Seite, kein Match
            continue
        with p.open(encoding="utf-8", errors="ignore") as fh:
            head = fh.read(4096)
        m = _TITLE.search(head)
        s = _SCORE.match(m.group(1).strip()) if m else None
        out.append(
            {
                "file": p.name,
                "name": p.stem,
                "map": s.group(1) if s else None,
                "won": int(s.group(2)) if s else None,
                "lost": int(s.group(3)) if s else None,
                "date": datetime.fromtimestamp(p.stat().st_mtime).strftime("%d.%m.%Y %H:%M"),
            }
        )
    return out


def _job_view(job_id: str, job: dict) -> dict:
    return {
        "id": job_id,
        "name": job["name"],
        "status": job["status"],
        "stage": job["stage"],
        "frac": round(job["frac"], 3),
        "elapsed": round(time.monotonic() - job["started"], 1) if job["started"] else 0.0,
        "estimate": job["estimate"],
        "samples": job["samples"],
        "cached": job["cached"],
        "report": job["report"],
        "message": job.get("message"),
        "links": job.get("links") or [],
        "error": job["error"],
    }


@app.get("/login", response_class=HTMLResponse)
def login_page(next: str = "/", error: str = "") -> str:
    from cstaktik import accounts

    return _env.get_template("login.html").render(next=next if next.startswith("/") else "/", error=error,
                                                  setup=not accounts.has_users())


@app.post("/setup")
async def setup_post(request: Request) -> Response:
    """Ersten Account anlegen, nur solange es noch keinen gibt (danach legen eingeloggte Nutzer weitere an)."""
    from urllib.parse import quote

    from cstaktik import accounts

    if accounts.has_users():
        raise HTTPException(403, "Es gibt schon Accounts.")
    form = await request.form()
    name, pw, pw2 = str(form.get("name", "")).strip(), str(form.get("password", "")), str(form.get("password2", ""))
    if pw != pw2:
        return RedirectResponse("/login?error=" + quote("Passwörter stimmen nicht überein."), status_code=303)
    try:  # Passwort-Hash rechnet ~0,5 s: nicht im Event-Loop, sonst steht die ganze App
        await run_in_threadpool(accounts.add_user, name, pw)
    except ValueError as exc:
        return RedirectResponse("/login?error=" + quote(str(exc)), status_code=303)
    return _session_redirect(request, name, "/konto?saved=" + quote("Account angelegt. Jetzt mit Steam verbinden."))


def _session_redirect(request: Request, name: str, to: str) -> Response:
    from cstaktik import accounts

    r = RedirectResponse(to, status_code=303)
    r.set_cookie(accounts.COOKIE, accounts.make_session(name), max_age=accounts.SESSION_DAYS * 86400, httponly=True,
                 samesite="lax", secure=_base(request).startswith("https"))
    return r


def _https_only(request: Request) -> Response | None:
    """Läuft die App hinter einem HTTPS-Proxy (Caddy auf demselben Server), gilt nur noch der verschlüsselte Weg.

    Kommt eine Anfrage verschlüsselt über den Proxy, merkt sich die App ihre HTTPS-Adresse. Danach
    werden direkte Zugriffe von außen (z. B. http://IP:8000) dorthin umgeleitet, damit Passwörter nie unverschlüsselt
    übertragen werden. Zurücksetzen auf dem Server: ``cstaktik https-adresse --aus``."""
    from cstaktik import accounts

    # Hinter Caddy setzt uvicorn das Schema aus X-Forwarded-Proto, aber nur für Anfragen vom Proxy auf demselben
    # Server (forwarded_allow_ips=127.0.0.1). Ein direkter Aufruf von außen bleibt "http", egal welche Header er schickt.
    if request.url.scheme == "https":
        host = request.headers.get("host", "")
        url = f"https://{host}"
        # nur mit gültigem Login merken: sonst könnte jeder per Host-Header eine fremde Adresse eintragen
        if (host and re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", host) and accounts.get_setting("public_url") != url
                and accounts.read_session(request.cookies.get(accounts.COOKIE))):
            accounts.set_setting("public_url", url)
        return None
    url = accounts.get_setting("public_url")
    if not url:
        return None
    if request.method in ("GET", "HEAD"):
        target = url + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(target, status_code=307)
    return Response(f"Bitte über {url} aufrufen (verschlüsselt).", status_code=403)


def _base(request: Request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return f"{proto}://{host}"


@app.get("/auth/steam")
def steam_start(request: Request) -> Response:
    """Zu Steam weiterleiten. Eingeloggt: Steam mit dem Account verbinden; sonst: mit Steam einloggen."""
    from cstaktik import steam_openid

    state = secrets.token_urlsafe(16)
    base = _base(request)
    r = RedirectResponse(steam_openid.login_url(f"{base}/auth/steam/callback?state={state}", base), status_code=303)
    r.set_cookie("cstaktik_steam_state", state, max_age=600, httponly=True, samesite="lax",
                 secure=base.startswith("https"))
    return r


@app.get("/auth/steam/callback")
def steam_callback(request: Request) -> Response:
    from urllib.parse import quote

    from cstaktik import accounts, steam_openid

    state = request.query_params.get("state", "")
    want = request.cookies.get("cstaktik_steam_state", "")
    params = dict(request.query_params)
    sid = None
    if state and want and secrets.compare_digest(state.encode(), want.encode()):
        sid = steam_openid.verify(params, f"{_base(request)}/auth/steam/callback?state={state}")
    user = accounts.read_session(request.cookies.get(accounts.COOKIE))
    if not sid:
        to = "/konto" if user else "/login"
        return RedirectResponse(f"{to}?error=" + quote("Steam-Anmeldung nicht bestätigt. Bitte erneut versuchen."),
                                status_code=303)
    if user:  # verbinden
        before = accounts.linked_steamids()
        try:
            accounts.link_steamid(user, sid)
        except ValueError as exc:
            return RedirectResponse("/konto?error=" + quote(str(exc)), status_code=303)
        msg = "Mit Steam verbunden."
        if accounts.linked_steamids() != before and _load_hist():
            # ausgewertet werden nur verbundene Spieler: bisherige Matches für die neue Auswahl neu berechnen
            _start_rerender()
            msg += " Deine Matches werden jetzt neu ausgewertet. Das dauert ein paar Minuten."
        r = RedirectResponse("/konto?saved=" + quote(msg), status_code=303)
    else:  # einloggen: nur, wenn dieser Steam-Account mit einem Nutzer verbunden ist
        name = accounts.user_by_steamid(sid)
        if not name:
            return RedirectResponse("/login?error=" + quote("Dieser Steam-Account gehört zu keinem Nutzer. "
                                                            "Erst mit Name und Passwort einloggen. Dann in den "
                                                            "Optionen mit Steam verbinden."), status_code=303)
        r = _session_redirect(request, name, "/")
    r.delete_cookie("cstaktik_steam_state")
    return r


@app.post("/login")
async def login_post(request: Request) -> Response:
    from urllib.parse import quote

    from cstaktik import accounts

    form = await request.form()
    name, pw = str(form.get("name", "")).strip(), str(form.get("password", ""))
    nxt = str(form.get("next", "/"))
    nxt = nxt if nxt.startswith("/") and not nxt.startswith("//") else "/"
    ip = request.client.host if request.client else "?"
    now = time.time()
    for k in [k for k, v in _FAILS.items() if not v or now - v[-1] >= 900]:  # alte Einträge aufräumen
        _FAILS.pop(k, None)
    key = (ip, name.lower())  # je Name: hinter einem Proxy sperrt ein Fremder sonst alle aus
    fails = [t for t in _FAILS.get(key, []) if now - t < 900]
    if len(fails) >= 10:
        return RedirectResponse(f"/login?next={quote(nxt)}&error=" + quote("Zu viele Versuche. Bitte in 15 Minuten erneut versuchen."),
                                status_code=303)
    if not await run_in_threadpool(accounts.verify, name, pw):
        _FAILS[key] = fails + [now]
        return RedirectResponse(f"/login?next={quote(nxt)}&error=" + quote("Name oder Passwort falsch."), status_code=303)
    _FAILS.pop(key, None)
    return _session_redirect(request, name, nxt)


@app.post("/logout")
def logout() -> Response:
    from cstaktik import accounts

    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(accounts.COOKIE)
    return r


@app.get("/konto", response_class=HTMLResponse)
def konto_page(request: Request, saved: str = "", error: str = "") -> str:
    from cstaktik import accounts

    user = getattr(request.state, "user", None)
    key = accounts.steam_key()
    from cstaktik import autodl

    return _env.get_template("konto.html").render(
        nav_active="settings", user=user, steam=accounts.get_steam(user) if user else None, saved=saved, error=error,
        has_key=bool(key), key_hint=f"…{key[-4:]}" if key else None, autodl=autodl.status(),
        bot_user=accounts.get_setting("autodl_bot_user"), docker_cmd=autodl.docker_command(),
        ai_on=__import__("cstaktik.ai_coach", fromlist=["enabled"]).enabled(),
        ai_auto=__import__("cstaktik.ai_coach", fromlist=["auto_debrief"]).auto_debrief(),
        reminder_time=__import__("cstaktik.reminder", fromlist=["get"]).get(user) if user else None)


@app.post("/konto/erinnerung")
async def konto_reminder(request: Request) -> Response:
    """Spielzeit für die Erinnerung vor dem Match (leer = aus)."""
    from urllib.parse import quote

    from cstaktik import reminder

    user = _need_user(request)
    form = await request.form()
    try:
        reminder.set_time(user, str(form.get("time") or ""))
    except ValueError as exc:
        return RedirectResponse("/konto?error=" + quote(str(exc)) + "#erinnerung", status_code=303)
    return RedirectResponse("/konto?saved=" + quote("Erinnerung gespeichert.") + "#erinnerung", status_code=303)


@app.post("/konto/ki")
async def konto_ki(request: Request) -> Response:
    """Schalter: KI-Nachbesprechung automatisch (kostet je Match) oder nur auf Knopfdruck."""
    from cstaktik import ai_coach

    _need_user(request)
    form = await request.form()
    ai_coach.set_auto_debrief(form.get("auto") == "1")
    return RedirectResponse("/konto?saved=Gespeichert.#ki", status_code=303)


def _need_user(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "Erst einloggen.")
    return user


@app.post("/konto")
async def konto_save(request: Request) -> Response:
    from urllib.parse import quote

    from cstaktik import accounts, steam_sync

    user = _need_user(request)
    form = await request.form()
    try:
        accounts.save_codes(user, str(form.get("auth_code", "")), str(form.get("last_code", "")))
    except ValueError as exc:
        return RedirectResponse("/konto?error=" + quote(str(exc)), status_code=303)
    row = next((r for r in accounts.steam_users() if r["user"] == user), None)
    res = await run_in_threadpool(steam_sync.sync_user, row) if row else {"new": 0, "error": None}
    from cstaktik import autodl

    autodl.write_config()
    msg = _sync_msg(res)
    return RedirectResponse("/konto?saved=" + quote(msg), status_code=303)


def _sync_msg(res: dict) -> str:
    if res["error"]:
        return f"{res['new']} neue Matches gefunden. {res['error']}"
    if not res["new"]:
        return ("Die Verbindung zu Steam klappt. Nach deinem Match-Token gibt es noch kein neues Match. "
                "Steam meldet nur neuere Matches. Dein nächstes erscheint hier. Der Coach prüft alle 30 Minuten.")
    return (f"{res['new']} neue{'s' if res['new'] == 1 else ''} Match{'es' if res['new'] != 1 else ''} gefunden. "
            "Die Demo lädt der Coach noch nicht selbst herunter. Lade sie in CS2 unter „Sehen“ → „Deine Matches“ "
            "herunter und lade die Datei auf der Startseite hoch.")


@app.post("/konto/key")
async def konto_key(request: Request) -> Response:
    """Steam-Web-API-Schlüssel des Servers in der App setzen (leer = entfernen)."""
    from urllib.parse import quote

    from cstaktik import accounts

    _need_user(request)
    key = str((await request.form()).get("key", "")).strip()
    if key and not re.fullmatch(r"[0-9A-Fa-f]{32}", key):
        return RedirectResponse("/konto?error=" + quote("Der Schlüssel hat 32 Zeichen: 0–9 und A–F."), status_code=303)
    accounts.set_setting("steam_web_api_key", key.upper() or None)
    from cstaktik import autodl

    autodl.write_config()
    return RedirectResponse("/konto?saved=" + quote("Schlüssel gespeichert." if key else "Schlüssel entfernt."),
                            status_code=303)


@app.post("/konto/user")
async def konto_add_user(request: Request) -> Response:
    """Weiteren Nutzer anlegen (z. B. für den Duo-Partner)."""
    from urllib.parse import quote

    from cstaktik import accounts

    _need_user(request)
    form = await request.form()
    try:
        await run_in_threadpool(accounts.add_user, str(form.get("name", "")).strip(), str(form.get("password", "")))
    except ValueError as exc:
        return RedirectResponse("/konto?error=" + quote(str(exc)), status_code=303)
    return RedirectResponse("/konto?saved=" + quote(f"Nutzer {form.get('name')} angelegt."), status_code=303)


@app.post("/konto/passwort")
async def konto_password(request: Request) -> Response:
    from urllib.parse import quote

    from cstaktik import accounts

    user = _need_user(request)
    form = await request.form()
    if not await run_in_threadpool(accounts.verify, user, str(form.get("old", ""))):
        return RedirectResponse("/konto?error=" + quote("Altes Passwort stimmt nicht."), status_code=303)
    try:
        await run_in_threadpool(accounts.set_password, user, str(form.get("new", "")))
    except ValueError as exc:
        return RedirectResponse("/konto?error=" + quote(str(exc)), status_code=303)
    # alte Sitzungen sind damit ungültig (Passwort steckt in der Signatur): diese hier neu ausstellen
    return _session_redirect(request, user, "/konto?saved=" + quote("Passwort geändert. Andere Geräte sind abgemeldet."))


@app.post("/konto/sync")
def konto_sync(request: Request) -> Response:
    from urllib.parse import quote

    from cstaktik import accounts, steam_sync

    user = getattr(request.state, "user", None)
    row = next((r for r in accounts.steam_users() if r["user"] == user), None)
    if not row:
        return RedirectResponse("/konto?error=" + quote("Erst Steam-Daten eintragen."), status_code=303)
    res = steam_sync.sync_user(row)
    msg = _sync_msg(res)
    return RedirectResponse("/konto?saved=" + quote(msg), status_code=303)


@app.post("/konto/bot")
async def konto_bot(request: Request) -> Response:
    """Bot-Account für den automatischen Demo-Download speichern (leerer Name = entfernen)."""
    from urllib.parse import quote

    from cstaktik import accounts, autodl

    _need_user(request)
    form = await request.form()
    name, pw = str(form.get("bot_user", "")).strip(), str(form.get("bot_pass", ""))
    secret = str(form.get("bot_secret", "")).strip()
    if not name:
        for k in ("autodl_bot_user", "autodl_bot_pass", "autodl_bot_secret"):
            accounts.set_setting(k, None)
        autodl.write_config()  # löscht die Konfiguration: der Container lädt nichts mehr
        return RedirectResponse("/konto?saved=" + quote("Bot-Account entfernt."), status_code=303)
    accounts.set_setting("autodl_bot_user", name)
    if pw:  # leer lassen = altes Passwort behalten
        accounts.set_setting("autodl_bot_pass", pw)
    if secret or form.get("bot_secret_clear"):
        accounts.set_setting("autodl_bot_secret", secret or None)
    ok = autodl.write_config()
    msg = ("Bot-Account gespeichert. Der Download startet beim nächsten Lauf." if ok else
           "Bot-Account gespeichert. Es fehlt noch etwas: Passwort, Steam-Web-API-Schlüssel oder deine Match-Daten.")
    return RedirectResponse("/konto?saved=" + quote(msg), status_code=303)


def _autodl_import() -> int:
    """Fertig heruntergeladene Demos übernehmen und auswerten (wie ein Upload, ohne Besitzer: sichtbar für alle,
    die im Match mitgespielt haben)."""
    from cstaktik import autodl

    n = 0
    for p in autodl.ready_demos():
        try:
            target = autodl.take(p)
        except OSError as exc:
            autodl.record(p.name, f"Konnte nicht übernommen werden: {exc}")
            continue
        job_id = uuid.uuid4().hex[:12]
        with _jobs_lock:
            _jobs[job_id] = {"owner": None, "status": "wartet", "name": f"Automatisch geladen: {target.stem}",
                             "stage": "Wartet", "frac": 0.0, "started": None, "estimate": None, "samples": 0,
                             "cached": False, "report": None, "error": None}

        def run(job_id=job_id, target=target):
            _run_job(job_id, target, None)
            with _jobs_lock:
                err, report = _jobs[job_id].get("error"), _jobs[job_id].get("report")
            autodl.record(target.name, err)
            if report and not err:
                _notify_report(report)

        _executor.submit(run)
        n += 1
    return n


def _notify_report(report: str) -> None:
    """Push-Nachricht an alle, die im gerade ausgewerteten Match mitgespielt haben (Fehler stoppen nichts)."""
    from cstaktik import history, notify

    try:
        hist = history.load_all(pipeline.HISTORY_DIR)
        h = next((x for x in hist if x.get("report_file") == report), None)
        notify.notify_match(h, hist=hist)
    except Exception:  # noqa: BLE001 - eine fehlgeschlagene Nachricht darf die Auswertung nicht stören
        pass


@app.on_event("startup")
def _start_autodl() -> None:
    """Jede Minute nach automatisch geladenen Demos schauen; alle 10 Minuten die Konfiguration auffrischen."""
    from cstaktik import autodl

    def loop():
        i = 0
        while True:
            try:
                if i % 10 == 0:
                    autodl.write_config()
                _autodl_import()
            except Exception:  # noqa: BLE001 - darf den Server nie stoppen
                pass
            i += 1
            time.sleep(autodl.SCAN_S)

    threading.Thread(target=loop, daemon=True, name="autodl").start()


@app.on_event("startup")
def _start_reminder() -> None:
    """Jede Minute prüfen, ob jemand kurz vor seiner Spielzeit an das Warm-up erinnert werden soll."""
    from cstaktik import reminder

    def loop():
        while True:
            try:
                reminder.check()
                reminder.weekly_check()
            except Exception:  # noqa: BLE001 - darf den Server nie stoppen
                pass
            time.sleep(60)

    threading.Thread(target=loop, daemon=True, name="reminder").start()


@app.on_event("startup")
def _start_steam_sync() -> None:
    """Alle 30 Minuten neue Sharecodes für alle Nutzer mit Steam-Daten holen (sobald ein Schlüssel eingetragen ist)."""
    from cstaktik import accounts, steam_sync

    def loop():
        while True:
            try:
                if accounts.steam_key():
                    steam_sync.sync_all()
            except Exception:  # noqa: BLE001 - der Abruf darf den Server nie stoppen
                pass
            time.sleep(steam_sync.INTERVAL_S)

    threading.Thread(target=loop, daemon=True, name="steam-sync").start()


@app.get("/fonts.css")
def fonts_css() -> Response:
    """Schriften einmal laden und im Browser cachen, statt sie in jede Seite einzubetten (spart ~180 KB je Seite).
    Die Reports betten sie weiter selbst ein, damit sie als einzelne Datei funktionieren."""
    from cstaktik.fonts import font_css

    import hashlib

    css = font_css()
    # ohne geladene Schriften nicht cachen, sonst bleibt die Systemschrift eine Woche, auch wenn sie später da sind
    cache = "public, max-age=604800" if css else "no-cache"
    etag = '"' + hashlib.sha1(css.encode()).hexdigest()[:16] + '"'
    return Response(css, media_type="text/css", headers={"Cache-Control": cache, "ETag": etag})


_STATIC = Path(__file__).parent / "static"


@app.get("/manifest.webmanifest")
def manifest() -> Response:
    """Damit sich der Coach wie eine App auf den Startbildschirm legen lässt."""
    data = {"name": "cstaktik CS2-Coach", "short_name": "Coach", "lang": "de", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#0b0d12", "theme_color": "#0b0d12",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}
    return Response(json.dumps(data), media_type="application/manifest+json")


@app.get("/{name}.png", include_in_schema=False)
def app_icon(name: str) -> Response:
    if name not in ("icon-192", "icon-512", "apple-touch-icon"):
        raise HTTPException(404)
    return Response((_STATIC / f"{name}.png").read_bytes(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=604800"})


_SW = """self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = {body: e.data && e.data.text()}; }
  e.waitUntil(self.registration.showNotification(d.title || 'cstaktik', {
    body: d.body || '', icon: '/icon-192.png', badge: '/icon-192.png', data: {url: d.url || '/'}, tag: d.url || 'cstaktik'}));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(list => {
    const same = list.find(c => new URL(c.url).pathname === url);
    if (same) return same.focus();
    const c = list.find(c => 'navigate' in c);
    if (!c) return clients.openWindow(url);
    return c.navigate(url).then(w => (w || c).focus()).catch(() => clients.openWindow(url));
  }));
});
"""


@app.get("/sw.js", include_in_schema=False)
def service_worker() -> Response:
    return Response(_SW, media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/push/key")
def push_key(request: Request) -> JSONResponse:
    from cstaktik import notify

    _need_user(request)
    return JSONResponse({"key": notify.public_key()})


@app.post("/push/subscribe")
async def push_subscribe(request: Request) -> JSONResponse:
    from cstaktik import notify

    user = _need_user(request)
    try:
        body = await request.json()
        owner = notify.owner(str(body.get("endpoint") or ""))
        if owner and owner != user and not body.get("take"):  # Gerät gehört einem anderen Nutzer: nicht still umhängen
            return JSONResponse({"ok": False, "owner": owner}, status_code=409)
        notify.subscribe(user, body)
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(400, "Ungültiges Push-Abo.") from exc
    return JSONResponse({"ok": True})


@app.post("/push/unsubscribe")
async def push_unsubscribe(request: Request) -> JSONResponse:
    from cstaktik import notify

    user = _need_user(request)
    try:
        endpoint = str((await request.json()).get("endpoint") or "")
    except (ValueError, AttributeError) as exc:
        raise HTTPException(400, "Ungültige Anfrage.") from exc
    notify.unsubscribe(endpoint, user)
    return JSONResponse({"ok": True})


@app.post("/push/test")
def push_test(request: Request) -> JSONResponse:
    from cstaktik import notify

    user = _need_user(request)
    n = notify.send_user(user, {"title": "Benachrichtigungen aktiv",
                                "body": "Ab jetzt meldet sich der Coach, sobald ein neues Match ausgewertet ist.",
                                "url": "/"})
    return JSONResponse({"sent": n})


@app.get("/", response_class=HTMLResponse)
def index(p: str = "") -> str:
    """Startseite "Dein Kurs": oben ein neues Match (falls da), dann die aktuelle Lektion, dann der Lernpfad mit dem
    Stand jeder Lektion. Alles andere liegt unter Matches, Fortschritt und auf den Lektionsseiten."""
    from cstaktik.config import load_focus_steamids

    jobs = _running_jobs()
    hist = _load_hist()
    # eingestellter Spieler, der im letzten Match nicht vorkommt: der Coach sieht ihn nicht -> Hinweis
    missing = len(set(_mine(load_focus_steamids())) - set((hist[-1].get("players") or {}) if hist else ()))
    names = _names(hist)
    seen = _seen(_USER.get())
    from cstaktik import autodl

    try:
        auto = bool(autodl.status()["config"])
    except Exception:  # noqa: BLE001 - ohne Download-Konfiguration bleibt es beim Hochladen
        auto = False
    news = [_last_view(h) for h in reversed(hist) if _is_new(h, seen)]  # noch nicht geöffnet, neueste zuerst
    push_hint = False
    if _USER.get() and _me():  # erst nach der Steam-Verbindung: vorher kommt ohnehin keine Nachricht
        from cstaktik import notify

        push_hint = not notify.subs(_USER.get())
    sid, tabs = _course_player(hist, p)
    kurs = _course_overview(hist, sid) if sid else None
    coach = _home_coach(hist, sid, news)
    from cstaktik import coach_story, dayplan, drills

    day = dayplan.build(sid, coach, _players_state().get(sid), _pq(tabs, sid)) if sid and hist else None
    if coach:  # Der Coach spricht auf der Startseite (ohne KI, aus den Daten)
        h_last = next((x for x in hist if x.get("report_file") == coach["file"]), None)
        ml = _minute_lesson(h_last, sid) if h_last else None
        coach["say"] = coach_story.home_message(h_last, sid, (ml or {}).get("id"), hist, _players_state().get(sid),
                                                coach["done"], drills.current_plan(sid), _USER.get() or names.get(sid))
        from cstaktik import duo as _duo

        _mate = _duo.partner(hist, sid)
        _dp = _duo.get_plan(sid, _mate) if _mate else None
        if coach["say"] and coach["say"]["mode"] == "prep" and _dp:
            coach["say"]["lines"].append(f"Und zu zweit mit {names.get(_mate, 'deinem Mitspieler')}: „{_dp['text'].rstrip('.')}.“")
    # Deine Aufgabe: der laufende Fokus (Titel, Schlagwort, Serie, Werte je Match); ohne Fokus die aktuelle Lektion
    task = next((a for a in _auftrag(hist) if a["sid"] == sid), None) if sid and hist else None
    if task:  # was als Fehler zählt, in einem Satz (dieselbe Definition wie im Training)
        from cstaktik.curriculum import TEACH

        task = dict(task, fault=(TEACH.get(task["lesson"]) or {}).get("fault"))
    # Hinweise des Coaches (wartende Frage im Gespräch, fällige Wissens-Themen) aus denselben Daten wie die Werkzeuge
    hints = [t for t in _home_tiles(hist, sid, coach, kurs, tabs) if t["id"] in ("gespraech", "wissen") and t.get("badge")]
    return _env.get_template("index.html").render(coach=coach, day=day, task=task, hints=hints,
        today=datetime.fromisoformat(pipeline.coaching_now()).date(),
        nav_active="coach", jobs=jobs, n_history=len(hist), news=news[:1], n_new=len(news),
        missing_players=missing if hist else 0, me_name=names.get(_me()) if _me() else None,
        need_link=_USER.get() is not None and not _me(), auto=auto and bool(hist), push_hint=push_hint,
        kurs=kurs, sid=sid, who=names.get(sid) if sid else None, tabs=tabs, deal=_deal_view(hist),
    )


def _home_coach(hist: list[dict], sid: str | None, news: list[dict]) -> dict | None:
    """Startseite: das Gespräch zum letzten Match des Spielers (Nachbesprechung, Abmachung, Frage des Coaches)."""
    from cstaktik import ai_coach, history

    if not sid:
        return None
    h = next((x for x in reversed(hist) if sid in (x.get("players") or {}) and x.get("report_file")), None)
    if h is None:
        return None
    from cstaktik import drills

    chat = ai_coach.load_chat(h["report_file"], sid)
    sc = history.score(h, sid)
    scenes = [x for hh in hist for x in hh.get("scenes") or [] if x.get("sid") == sid]
    focus = ((_players_state().get(sid) or {}).get("focus") or {}).get("lesson")
    return {"file": h["report_file"], "sid": sid, "when": _when(h), "cv": _coach_view(h, sid, chat),
            "done": drills.session_done(sid, h["report_file"]), "plan": drills.current_plan(sid),
            "cueword": __import__("cstaktik.course_texts", fromlist=["CUEWORDS"]).CUEWORDS.get(
                (drills.current_plan(sid) or {}).get("lesson") or ""),
            "warm_n": len(drills.due(sid, scenes, 3, focus=focus)), "streak": drills.warmup_streak(sid),
            "map_label": (h.get("map") or "?").removeprefix("de_").capitalize(),
            "score": f"{sc[0]}:{sc[1]}" if sc else None,
            "res": None if not sc else "w" if sc[0] > sc[1] else "l" if sc[1] > sc[0] else "d",
            "new": any(n.get("report_file") == h["report_file"] for n in news)}


def _pq(tabs, sid) -> str:
    return f"?p={sid}" if tabs and sid else ""


_TILE_IS_NAV = {"training", "matches", "fortschritt"}  # stehen schon in der Navigation (Nutzer-Test: doppelte Wege)


def _home_tiles(hist: list[dict], sid: str | None, coach: dict | None, kurs: dict | None, tabs) -> list[dict]:
    """Werkzeug-Kacheln ohne die, die nur einen Hauptbereich der Navigation öffnen."""
    return [t for t in _all_tiles(hist, sid, coach, kurs, tabs) if t["id"] not in _TILE_IS_NAV]


def _all_tiles(hist: list[dict], sid: str | None, coach: dict | None, kurs: dict | None, tabs) -> list[dict]:
    """Kacheln der Startseite: Symbol, Titel und ein echter Wert aus den Matches (fehlt er, ein erklärender Satz)."""
    from markupsafe import Markup, escape

    if not hist:
        return []
    q = _pq(tabs, sid)
    b = lambda x: Markup(f"<b>{escape(x)}</b>")  # noqa: E731
    mine = [h for h in hist if not sid or sid in (h.get("players") or {})]
    last = mine[-1] if mine else hist[-1]
    lmap = last.get("map") or ""
    mlabel = lmap.removeprefix("de_").capitalize()
    tiles = []
    if coach:
        cv, d = coach["cv"], coach["cv"].get("debrief") or {}
        qd = d.get("question") or {}
        if cv.get("has") and qd.get("text") and not cv.get("answer"):
            text = Markup("Dein Coach wartet auf deine Antwort") + (Markup(" zu ") + b(f"Runde {qd['round']}")
                                                                     if qd.get("round") else "")
            badge = "1 Frage"
        elif cv.get("has"):
            text, badge = Markup("Frag nach, was du zu ") + b(coach["map_label"]) + Markup(" nicht verstehst"), None
        elif cv.get("enabled"):
            text, badge = Markup("Nachbesprechung zu ") + b(coach["map_label"]) + Markup(" wird vorbereitet"), None
        else:
            text, badge = Markup("Der KI-Coach ist noch nicht eingerichtet"), None
        tiles.append({"id": "gespraech", "title": "Gespräch", "icon": "chat", "tone": "o", "badge": badge,
                      "href": f"/coach/{coach['file']}{q}", "text": text})
    c = (kurs or {}).get("current")
    tiles.append({"id": "kurs", "title": "Kurs", "icon": "cap", "tone": "o", "href": f"/kurs{q}",
                  "text": (Markup("Lektion: ") + b(c["title"])) if c else
                  (Markup("") + b(f"{kurs['done']} von {kurs['total']}") + Markup(" Lektionen geschafft")) if kurs
                  else Markup("Zwölf Lektionen, Grundlagen zuerst"),
                  "bar": round(100 * c["streak"] / c["need"]) if c and c.get("focus") and c.get("need") else None})
    from cstaktik import academy

    ov = academy.overview(sid)
    tiles.append({"id": "wissen", "title": "CS-Wissen", "icon": "book", "tone": "o", "href": f"/wissen{q}",
                  "badge": f"{ov['due']} fällig" if ov["due"] else None,
                  "text": Markup("") + b(f"{ov['counts']['sitzt']} von {ov['total']}") + Markup(" Themen sitzen")
                  if ov["counts"]["sitzt"] else Markup("Jeder Bereich des Spiels, mit Beispiel und Wissens-Check"),
                  "bar": round(100 * ov["counts"]["sitzt"] / ov["total"]) if ov["counts"]["sitzt"] else None})
    ne = next(((h, h["nade_eff"][sid]) for h in reversed(mine) if sid and (h.get("nade_eff") or {}).get(sid)), None)
    if ne:
        fl, he = ne[1]["flash"], ne[1]["he"]
        text = (b(f"{fl['good']} von {fl['n']}") + Markup(" Flashes wirksam") if fl["n"] else Markup("Keine Flash geworfen"))
        if he["n"]:
            text += Markup(", ") + b(str(he["enemy_dmg"])) + Markup(" HE-Schaden")
    else:
        text = Markup("Was deine Flashes, HEs und Molotovs bewirken")
    tiles.append({"id": "granaten", "title": "Granaten", "icon": "nade", "tone": "r", "href": f"/granaten{q}", "text": text})
    ds = next((h["duel_stats"][sid] for h in reversed(mine) if sid and ((h.get("duel_stats") or {}).get(sid) or {}).get("n")),
              None)
    if ds and ds.get("won") is not None:
        text = b(f"{ds['won']} %") + Markup(" gewonnen")
        if ds.get("err") is not None:
            text += Markup(", Fadenkreuz ") + b(f"{_de(ds['err'])}°") + Markup(" daneben")
    else:
        text = Markup("Wer zuerst sieht, zuerst schießt und trifft")
    tiles.append({"id": "duelle", "title": "Duelle", "icon": "target", "tone": "r", "href": f"/duelle{q}", "text": text})
    if lmap and re.fullmatch(r"[a-z0-9_]+", lmap):
        tiles += [
            {"id": "taktiken", "title": "Taktiken", "icon": "map", "tone": "b", "href": f"/playbook/{lmap}",
             "text": Markup("Pro-Taktiken für ") + b(mlabel)},
            {"id": "lineups", "title": "Lineups", "icon": "arc", "tone": "b", "href": f"/lineups/{lmap}",
             "text": Markup("Smokes und Flashes der Pros auf ") + b(mlabel)},
            {"id": "briefing", "title": "Briefing", "icon": "clip", "tone": "b", "href": f"/briefing/{lmap}",
             "text": Markup("Vor dem Match: worauf du auf ") + b(mlabel) + Markup(" achtest")}]
    warm = (coach or {}).get("warm_n")
    tiles.append({"id": "training", "title": "Warm-up", "icon": "dumbbell", "tone": "g", "href": f"/warmup{q}",
                  "text": (b(f"{warm} {'Szene' if warm == 1 else 'Szenen'}") + Markup(" fällig, 2 Minuten vor dem Match"))
                  if warm else Markup("Gerade nichts fällig. Szenen kommen mit Abstand wieder.")})
    tiles.append({"id": "clips", "title": "Clips", "icon": "clip", "tone": "r", "href": "/clips",
                  "text": Markup("Aus deinem Clip automatisch ein Video für Shorts schneiden")})
    sc = __import__("cstaktik.history", fromlist=["score"]).score(last, sid) if sid else None
    tiles.append({"id": "matches", "title": "Matches", "icon": "list", "tone": "g", "href": "/matches",
                  "text": Markup("Letztes: ") + b(mlabel + (f" {sc[0]}:{sc[1]}" if sc else ""))})
    tiles.append({"id": "fortschritt", "title": "Fortschritt", "icon": "chart", "tone": "g", "href": "/progress",
                  "text": Markup("Deine Fehler pro 10 Runden über die letzten Matches")})
    return tiles


def _prep_maps(hist: list[dict], sid: str | None) -> list[dict]:
    """Vor dem nächsten Match: die Maps, die der Spieler zuletzt gespielt hat (häufigste zuerst)."""
    from collections import Counter

    n = Counter(h.get("map") for h in hist[-20:] if h.get("map") and (not sid or sid in (h.get("players") or {})))
    return [{"map": m, "label": m.removeprefix("de_").capitalize()} for m, _ in n.most_common(4)
            if re.fullmatch(r"[a-z0-9_]+", m)]


def _course_player(hist: list[dict], want: str = "") -> tuple[str | None, list[dict]]:
    """Wessen Kurs: eingeloggt mit Steam der eigene Spieler; ohne Login der gewählte (``p``), sonst der erste mit
    Auftrag, sonst der erste mit Matches. Dazu Tabs, wenn mehrere Spieler in Frage kommen."""
    names = _names(hist)
    players = _players_state()
    cands = sorted({s for h in hist for s in _course_sids(h)} | {s for s in players if players[s].get("focus")},
                   key=lambda s: names.get(s, s).lower())
    cands = _mine(cands)
    if _me():
        played = any(_me() in (h.get("players") or {}) for h in hist)
        sid = _me() if _me() in cands or _me() in players or played else None
        return sid, []
    sid = want if want in cands else next((s for s in cands if (players.get(s) or {}).get("focus")),
                                          cands[0] if cands else None)
    tabs = [{"sid": s, "name": names.get(s, s), "on": s == sid} for s in cands] if len(cands) > 1 else []
    return sid, tabs


def _course_sids(h: dict) -> set[str]:
    """Spieler eines Matches, für die der Coach Lektionen zählt (Fokus-Spieler)."""
    return set((h.get("lessons") or {})) | set((h.get("lesson_rank_by") or {})) | set((h.get("issues") or {}))


def _course_overview(hist: list[dict], sid: str) -> dict:
    from cstaktik import course

    return course.overview(hist, sid, _players_state().get(sid))


@app.get("/clips", response_class=HTMLResponse)
def clips_page() -> str:
    """Clips: Video hochladen und automatisch schneiden lassen (Kill-Schnitt oder Beat-Schnitt mit Musik)."""
    import shutil

    from cstaktik import clips

    js = clips.jobs(_USER.get())
    return _env.get_template("clips.html").render(
        nav_active="tools", jobs=_running_jobs(), items=js, busy=any(j.get("status") in ("wartet", "läuft") for j in js),
        ffmpeg=bool(shutil.which("ffmpeg")), version=_code_version(), me=_me())


@app.get("/clips/kills-aus-demo.cmd")
def clips_demo_script() -> Response:
    """Windows-Datei für den eigenen PC: Demo draufziehen, CS Demo Manager nimmt alle eigenen Kills als Video auf."""
    from cstaktik import demo_kills

    me = _me()
    if not me:
        raise HTTPException(400, "Erst mit Steam verbinden, dann kennt die Datei deine SteamID.")
    return Response(demo_kills.script(me), media_type="application/octet-stream",
                    headers={"Content-Disposition": 'attachment; filename="kills-aus-demo.cmd"'})


def _code_version() -> str:
    """Stand des laufenden Codes (git-Commit beim Start), damit man sieht, ob ein Update angekommen ist."""
    global _CODE_VERSION
    if _CODE_VERSION is None:
        import subprocess

        try:
            _CODE_VERSION = subprocess.run(["git", "-C", str(Path(__file__).parent), "log", "-1", "--format=%h %cd",
                                            "--date=format:%d.%m. %H:%M"], capture_output=True, text=True,
                                           timeout=5).stdout.strip() or "unbekannt"
        except Exception:  # noqa: BLE001
            _CODE_VERSION = "unbekannt"
    return _CODE_VERSION


_CODE_VERSION: str | None = None


async def _save_upload(up: UploadFile, target: Path, limit: int) -> None:
    size = 0
    with target.open("wb") as fh:
        while chunk := await up.read(1 << 20):
            size += len(chunk)
            if size > limit:
                fh.close()
                target.unlink(missing_ok=True)
                raise HTTPException(413, "Datei zu groß.")
            fh.write(chunk)


@app.post("/clips")
async def clips_upload(video: list[UploadFile] = File(...), music: UploadFile | None = File(None),
                       music_ss: str = Form(""), lyrics: str = Form(""),
                       song: str = Form(""), fmt: str = Form("hoch"), lyrics_shift: str = Form(""),
                       drop_at: str = Form(""), vlen: str = Form("abschnitt"),
                       style: str = Form("hart")) -> RedirectResponse:
    from cstaktik import clips

    video = video[:clips.MAX_CLIPS]
    d = clips.new_job(_USER.get())
    try:
        for i, v in enumerate(video):
            await _save_upload(v, d / f"in{i}{clips.safe_ext(v.filename, '.mp4')}", clips.MAX_VIDEO_BYTES)
        has_music = bool(music and music.filename)
        if has_music:
            mext = clips.safe_ext(music.filename, ".mp3")
            await _save_upload(music, d / f"music{mext}", clips.MAX_MUSIC_BYTES)
        ss = _music_start(music_ss)
    except HTTPException:
        import shutil

        shutil.rmtree(d, ignore_errors=True)
        raise
    clips.set_state(d, status="wartet", name=_clip_name([v.filename or "Clip" for v in video]), music=has_music, music_ss=ss,
                    lyrics=clips.lyrics_text(lyrics), song=" ".join(song.split())[:120],
                    fmt="quer" if fmt == "quer" else "hoch", lyrics_shift=_shift(lyrics_shift),
                    drop_at=_music_start(drop_at), length="kills" if vlen == "kills" else "abschnitt",
                    style="clean" if style == "clean" else "hart", created=pipeline.coaching_now(),
                    music_name=(music.filename or "")[:200] if has_music else "")
    clips.start(d, _USER.get())
    return RedirectResponse("/clips", status_code=303)


CLIPS_API = 4  # muss zur Zahl in web/clips.html passen: erkennt, wenn nach einem Update der Neustart fehlt


def _clip_name(names: list[str]) -> str:
    return Path(names[0]).name[:80] if len(names) == 1 else f"{len(names)} Clips"


def _shift(v) -> float:
    """Songtext-Versatz aus dem Formular (Sekunden, −2..2), leer = 0."""
    try:
        return max(-2.0, min(2.0, float(str(v or "0").strip().replace(",", ".") or 0)))
    except ValueError:
        return 0.0


def _music_start(v) -> float:
    """Start in der Musik aus dem Formular. Leer: -1 = automatisch am Drop (wird beim Schneiden bestimmt)."""
    v = str(v or "").strip().replace(",", ".")
    if not v:
        return -1.0
    try:
        return max(0.0, float(v))
    except ValueError:
        return -1.0


@app.post("/clips/new")
async def clips_new(request: Request) -> JSONResponse:
    """Upload in Stücken, Schritt 1: Auftrag anlegen (Dateinamen prüfen, Angaben merken)."""
    from cstaktik import clips

    body = await _json_body(request)
    if body.get("v") != CLIPS_API:
        raise HTTPException(409, "Die App auf dem Server läuft noch mit einem alten Stand. Bitte den Dienst neu starten "
                                 "(systemctl restart cstaktik) und die Seite neu laden.")
    names = [str(x) for x in (body.get("videos") or ([body["video"]] if body.get("video") else []))][:clips.MAX_CLIPS]
    exts = [clips.safe_ext(x, ".mp4") for x in names]
    mext = clips.safe_ext(str(body["music"]), ".mp3") if body.get("music") else ""
    if not exts:
        raise HTTPException(400, "Bitte mindestens einen Clip auswählen.")
    ss = _music_start(body.get("music_ss"))
    d = clips.new_job(_USER.get())
    clips.set_state(d, status="upload", name=_clip_name(names), music=bool(mext), music_ss=ss,
                    lyrics=clips.lyrics_text(str(body.get("lyrics") or "")),
                    song=" ".join(str(body.get("song") or "").split())[:120],
                    fmt="quer" if body.get("fmt") == "quer" else "hoch", lyrics_shift=_shift(body.get("lyrics_shift")),
                    drop_at=_music_start(body.get("drop_at")),
                    length="kills" if body.get("vlen") == "kills" else "abschnitt",
                    style="clean" if body.get("style") == "clean" else "hart",
                    music_name=str(body.get("music") or "")[:200],
                    created=pipeline.coaching_now(),
                    video_exts=exts, music_ext=mext)
    return JSONResponse({"id": d.name})


@app.post("/clips/{job_id}/chunk")
async def clips_chunk(job_id: str, request: Request, kind: str = "video", n: int = 0) -> JSONResponse:
    """Schritt 2: ein Stück der Datei anhängen (klein genug für jede Upload-Grenze des Webservers)."""
    from cstaktik import clips

    d = clips.job_dir(_USER.get(), job_id)
    st = clips._state(d) if d else {}
    if not d:
        raise HTTPException(404, f"Upload nicht gefunden (Auftrag {job_id} fehlt auf dem Server).")
    if st.get("status") != "upload":
        raise HTTPException(404, f"Upload nicht gefunden (Auftrag hat schon den Status {st.get('status') or 'unbekannt'}).")
    if kind not in ("video", "music") or not (0 <= n < len(st.get("video_exts") or [])):
        raise HTTPException(404, f"Upload nicht gefunden (Datei {kind} Nummer {n} war nicht angemeldet).")
    target = d / (f"in{n}{st['video_exts'][n]}" if kind == "video" else f"music{st['music_ext']}")
    limit = clips.MAX_VIDEO_BYTES if kind == "video" else clips.MAX_MUSIC_BYTES
    data = await request.body()
    if len(data) > 2 * 1024 * 1024 or (target.stat().st_size if target.exists() else 0) + len(data) > limit:
        raise HTTPException(413, "Datei zu groß.")
    with target.open("ab") as fh:
        fh.write(data)
    return JSONResponse({"ok": True, "size": target.stat().st_size})


@app.post("/clips/{job_id}/start")
def clips_start(job_id: str) -> JSONResponse:
    """Schritt 3: Upload fertig, Schnitt starten."""
    from cstaktik import clips

    d = clips.job_dir(_USER.get(), job_id)
    if not d or clips._state(d).get("status") != "upload":
        raise HTTPException(404, "Upload nicht gefunden (Auftrag fehlt oder läuft schon).")
    if not any(d.glob("in*.*")):
        raise HTTPException(404, "Upload nicht gefunden (auf dem Server ist kein Video angekommen).")
    clips.set_state(d, status="wartet")
    clips.start(d, _USER.get())
    return JSONResponse({"ok": True})


@app.get("/clips/song-suggest")
def clips_song_suggest(q: str = "") -> JSONResponse:
    """Vorschläge zum Songnamen (Titel, Künstler, Bild). Nur Songs mit Songtext samt Zeitstempeln bei LRCLIB."""
    from cstaktik import lrclib

    try:
        return JSONResponse(lrclib.suggest_full(q))
    except Exception as e:  # noqa: BLE001 - Grund in der Liste anzeigen statt stumm scheitern
        return JSONResponse({"items": [], "error": f"Fehler bei der Suche: {type(e).__name__}: {str(e)[:150]}"})


@app.get("/clips/{job_id}/video")
def clips_video(job_id: str, dl: int = 0):
    from fastapi.responses import FileResponse

    from cstaktik import clips

    d = clips.job_dir(_USER.get(), job_id)
    if not d or not (d / "out.mp4").exists():
        raise HTTPException(404, "Video nicht gefunden.")
    return FileResponse(d / "out.mp4", media_type="video/mp4",
                        filename=f"clip-{job_id}.mp4" if dl else None)


@app.get("/clips/font.ttf")
def clips_font():
    """Schrift des Songtexts für die Live-Vorschau im Browser."""
    from fastapi.responses import FileResponse

    from cstaktik import memeclip

    return FileResponse(memeclip.LYRIC_FONT, media_type="font/ttf")


@app.get("/clips/{job_id}/base")
def clips_base(job_id: str):
    """Video ohne Songtext (Vorschau beim Nachjustieren des Timings)."""
    from fastapi.responses import FileResponse

    from cstaktik import clips

    d = clips.job_dir(_USER.get(), job_id)
    if not d or not (d / "out.base.mp4").exists():
        raise HTTPException(404, "Video nicht gefunden.")
    return FileResponse(d / "out.base.mp4", media_type="video/mp4")


@app.get("/clips/{job_id}/lyrics")
def clips_lyrics(job_id: str) -> JSONResponse:
    """Wörter mit Zeiten für die Live-Vorschau (ohne Versatz) und der aktuell eingebrannte Versatz."""
    from cstaktik import clips, memeclip

    d = clips.job_dir(_USER.get(), job_id)
    lyr = memeclip.load_lyrics(d / "out.mp4") if d else None
    if not lyr:
        raise HTTPException(404, "Kein Songtext.")
    return JSONResponse({"words": memeclip.preview_words(lyr), "shift": lyr.get("shift", 0.0),
                         "y": lyr["y_mid"] / lyr["out_h"], "size": 170 / lyr["out_w"]})


@app.post("/clips/{job_id}/lyrics-shift")
def clips_lyrics_shift(job_id: str, shift: str = Form("0")) -> RedirectResponse:
    from cstaktik import clips

    d = clips.job_dir(_USER.get(), job_id)
    if not d:
        raise HTTPException(404, "Video nicht gefunden.")
    clips.start_relyric(d, _shift(shift))
    return RedirectResponse("/clips", status_code=303)


@app.post("/clips/{job_id}/delete")
def clips_delete(job_id: str) -> RedirectResponse:
    from cstaktik import clips

    clips.delete(_USER.get(), job_id)
    return RedirectResponse("/clips", status_code=303)


@app.get("/woche", response_class=HTMLResponse)
def week_page(p: str = "") -> str:
    """Wochenrückblick des Coaches: letzte 7 Tage gegen die 4 Wochen davor."""
    from cstaktik import weekly

    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    r = weekly.build(hist, sid, datetime.fromisoformat(pipeline.coaching_now()[:19]), _players_state().get(sid)) \
        if sid else None
    return _env.get_template("woche.html").render(nav_active="coach", jobs=_running_jobs(), sid=sid, tabs=tabs, r=r)


@app.get("/kurs", response_class=HTMLResponse)
def kurs_overview(p: str = "") -> str:
    """Kurs-Übersicht: aktuelle Lektion und Lernpfad mit dem Stand jeder Lektion."""
    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    names = _names(hist)
    return _env.get_template("kursplan.html").render(
        nav_active="training", jobs=_running_jobs(), kurs=_course_overview(hist, sid) if sid else None, sid=sid,
        who=names.get(sid) if sid else None, tabs=tabs, deal=_deal_view(hist))


_WISSEN_LINKS = {"granaten": ("Deine Granaten", "/granaten"), "duelle": ("Deine Duelle", "/duelle"),
                 "stats": ("Deine Stats", "/stats")}
_WISSEN_MAP_LINKS = {"lineups": ("Lineups", "/lineups/{m}"), "playbook": ("Pro-Taktiken", "/playbook/{m}"),
                     "briefing": ("Briefing", "/briefing/{m}"), "mapbook": ("Map-Buch", "/mapbook/{m}")}


@app.get("/wissen", response_class=HTMLResponse)
def wissen_overview(p: str = "") -> str:
    """CS-Wissen: alle Bereiche des Spiels als Themen mit dem Lernstand des Spielers."""
    from cstaktik import academy

    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    lesson = ((_players_state().get(sid) or {}).get("focus") or {}).get("lesson") if sid else None
    return _env.get_template("wissen.html").render(
        nav_active="training", jobs=_running_jobs(), sid=sid, tabs=tabs, ov=academy.overview(sid),
        tip={x["id"] for x in academy.related(lesson)})


@app.get("/wissen/{topic}", response_class=HTMLResponse)
def wissen_topic(topic: str, p: str = "") -> str:
    """Ein Thema: Kern, Verstehen, Beispiel, Fehler, Übung, Wissens-Check, Frage für die eigene Demo."""
    from cstaktik import academy, course_texts

    if topic not in academy.TOPICS:
        raise HTTPException(404, "Thema nicht gefunden.")
    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    t = academy.TOPICS[topic]
    if sid and (not _me() or sid == _me()):
        academy.mark_read(sid, topic)
    keys = list(academy.TOPICS)
    i = keys.index(topic)
    nb = lambda k: {"id": k, "title": academy.TOPICS[k]["title"]} if k else None  # noqa: E731
    lmap = next((h.get("map") for h in reversed(hist) if h.get("map") and (not sid or sid in (h.get("players") or {}))), None)
    links = [{"label": _WISSEN_LINKS[x][0], "href": _WISSEN_LINKS[x][1] + (f"?p={sid}" if tabs else "")}
             for x in t.get("links") or [] if x in _WISSEN_LINKS]
    if lmap and re.fullmatch(r"[a-z0-9_]+", lmap):
        ml = lmap.removeprefix("de_").capitalize()
        links += [{"label": f"{_WISSEN_MAP_LINKS[x][0]} {ml}", "href": _WISSEN_MAP_LINKS[x][1].format(m=lmap)}
                  for x in t.get("links") or [] if x in _WISSEN_MAP_LINKS]
    quiz = [{"id": q["id"], "q": q["q"], "options": q["options"], "topic": topic, "topic_title": t["title"]}
            for q in t.get("quiz") or []]
    return _env.get_template("wissen_thema.html").render(
        nav_active="training", jobs=_running_jobs(), sid=sid, tabs=tabs, t=t, quiz=quiz,
        me=academy.mine(hist, sid, topic),
        area=next(a for a in academy.AREAS if a["key"] == t["area"]),
        lessons=[{"id": l, "title": course_texts.LESSONS[l]["title"]} for l in t.get("lessons") or []
                 if l in course_texts.LESSONS],
        links=links, prev=nb(keys[i - 1] if i > 0 else None), nxt=nb(keys[i + 1] if i + 1 < len(keys) else None))


@app.post("/wissen/antwort")
async def wissen_answer(request: Request) -> JSONResponse:
    """Antwort im Wissens-Check werten und den nächsten Termin der Frage setzen (nur eigener Spieler)."""
    from cstaktik import academy

    body = await _json_body(request)
    sid, _tabs = _course_player(_load_hist(), str(body.get("p") or ""))
    if not sid:
        raise HTTPException(404, "Kein Spieler.")
    _own_only(sid)
    try:
        res = academy.answer(sid, str(body.get("qid") or ""), int(body.get("pick")))
    except (KeyError, ValueError, TypeError):
        raise HTTPException(400, "Unbekannte Frage oder Antwort.") from None
    return JSONResponse(res)


@app.get("/granaten", response_class=HTMLResponse)
def granaten_page(p: str = "") -> str:
    """Granaten: Wirkung im letzten Match (je Runde) und der Verlauf über die letzten Matches."""
    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    rows = [h for h in hist if sid and (h.get("nade_eff") or {}).get(sid)]
    last = rows[-1] if rows else None
    trend = []
    for h in rows[-10:][::-1]:
        ne = h["nade_eff"][sid]
        fl, he, mo = ne["flash"], ne["he"], ne["molotov"]
        trend.append({"when": (_when(h) or "")[:6], "map": (h.get("map") or "?").removeprefix("de_").capitalize(),
                      "flash": f"{fl['good']}/{fl['n']}" if fl["n"] else "–", "assists": fl.get("assists", 0),
                      "he": round(he["enemy_dmg"] / he["n"]) if he["n"] else None,
                      "molo": round(mo["enemy_dmg"] / mo["n"]) if mo["n"] else None,
                      "unused": f"{len(ne['unused'])}/{ne['deaths_known']}" if ne.get("deaths_known") else "–",
                      "file": h.get("report_file")})
    view = None
    if last:
        ne = last["nade_eff"][sid]
        view = {"ne": ne, "map": (last.get("map") or "?").removeprefix("de_").capitalize(), "when": _when(last),
                "file": last.get("report_file"),
                "he_avg": round(ne["he"]["enemy_dmg"] / ne["he"]["n"]) if ne["he"]["n"] else None,
                "molo_avg": round(ne["molotov"]["enemy_dmg"] / ne["molotov"]["n"]) if ne["molotov"]["n"] else None}
    return _env.get_template("stats_granaten.html").render(
        nav_active="ich", jobs=_running_jobs(), sid=sid, tabs=tabs, v=view, trend=trend,
        good_s=_de(__import__("cstaktik.nade_effect", fromlist=["GOOD_BLIND_S"]).GOOD_BLIND_S))


@app.get("/duelle", response_class=HTMLResponse)
def duelle_page(p: str = "") -> str:
    """Duelle: Kennzahlen des letzten Matches mit Erklärung und der Verlauf über die letzten Matches."""
    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    rows = [h for h in hist if sid and ((h.get("duel_stats") or {}).get(sid) or {}).get("n")]
    last = rows[-1] if rows else None
    trend = [{"when": (_when(h) or "")[:6], "map": (h.get("map") or "?").removeprefix("de_").capitalize(),
              **{k: h["duel_stats"][sid].get(k) for k in ("n", "won", "shot_first", "first_hit", "err", "moving_pct")},
              "err_de": None if h["duel_stats"][sid].get("err") is None else _de(h["duel_stats"][sid]["err"])}
             for h in rows[-10:][::-1]]
    view = None
    if last:
        keys = ("n", "won", "shot_first", "first_hit", "err", "react", "moving_pct", "low_pct", "seen_n", "seen_me",
                "seen_opp", "won_seen_me", "won_seen_opp")
        d = {**dict.fromkeys(keys), **last["duel_stats"][sid]}
        mech = {"hs_pct": None, **((last.get("mech") or {}).get(sid) or {})}
        view = {"d": d, "mech": mech, "map": (last.get("map") or "?").removeprefix("de_").capitalize(),
                "when": _when(last), "err_de": None if d.get("err") is None else _de(d["err"]),
                "same": None if d.get("seen_me") is None or d.get("seen_opp") is None
                else 100 - d["seen_me"] - d["seen_opp"]}
    return _env.get_template("stats_duelle.html").render(nav_active="ich", jobs=_running_jobs(), sid=sid, tabs=tabs,
                                                         v=view, trend=trend)


@app.get("/stats", response_class=HTMLResponse)
def stats_page(p: str = "", n: str = "10", map: str = "") -> str:
    """Stats: Form (Rating und Vergleich mit dem Zeitraum davor), Verlauf je Kennzahl als Graph, T gegen CT,
    Impact, Granaten, Maps, Spielabend, alle Matches. Über die letzten 10 oder alle Matches, wahlweise je Map."""
    from cstaktik import evening, stats_view

    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    n = "all" if n == "all" else "10"
    v = stats_view.build(hist, sid, n, map) if sid else {"tot": None, "maps": [], "fmt": stats_view.fmt}
    cur_map = map if map in v["maps"] else ""
    missing = sum(1 for h in hist if sid and sid in (h.get("players") or {}) and not (h.get("board") or {}).get(sid))
    sel = [h for h in hist if sid and ((h.get("board") or {}).get(sid) or {}).get("rounds")
           and (not cur_map or h.get("map") == cur_map)]
    sel.sort(key=lambda h: h.get("analyzed_at") or "")
    sel = sel if n == "all" else sel[-10:]
    cl = [c for h in sel for c in h.get("clutch") or [] if c.get("sid") == sid]
    fl = [f for f in (((h.get("nade_eff") or {}).get(sid) or {}).get("flash") for h in sel) if f and f.get("n")]
    he = [x for x in (((h.get("nade_eff") or {}).get(sid) or {}).get("he") for h in sel) if x and x.get("n")]
    nades = {"flash_n": sum(f["n"] for f in fl), "flash_good": sum(f["good"] for f in fl),
             "assists": sum(f.get("assists", 0) for f in fl), "he_dmg": sum(x["enemy_dmg"] for x in he),
             "he_n": sum(x["n"] for x in he)} if fl or he else None
    q = lambda **kw: "?" + "&".join(f"{k}={val}" for k, val in {"p": sid if tabs else "", "n": n, "map": cur_map, **kw}.items() if val)  # noqa: E731
    return _env.get_template("stats.html").render(
        nav_active="ich", jobs=_running_jobs(), sid=sid, tabs=tabs, v=v, t=v["tot"], n=n, cur_map=cur_map,
        missing=missing, q=q, clutch={"n": len(cl), "won": sum(1 for c in cl if c.get("won"))}, nades=nades,
        eve=evening.curve(hist, sid) if sid else None, de=lambda x, d=2: stats_view.fmt(x, d),
        duo=_duo_stats(hist, sid) if sid else None,
        duo_missing=bool(sid) and not any((h.get("duo") or {}).get("sids") for h in hist)
        and any(len(set(h.get("lessons") or {})) == 2 and sid in (h.get("lessons") or {}) for h in hist))


@app.get("/kurs/{lesson}", response_class=HTMLResponse)
def lesson_page(lesson: str, p: str = "", ok: int = 0) -> str:
    """Eine Lektion des Kurses als eine Seite: Verstehen, Bei dir, Bei den Pros, Üben, Prüfen."""
    from cstaktik import course, course_texts

    if lesson not in course_texts.LESSONS:
        raise HTTPException(404, "Lektion nicht gefunden.")
    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    names = _names(hist)
    cfg = course.settings()
    t = course.texts(lesson)
    view = {"nav_active": "training", "jobs": _running_jobs(), "t": t, "sid": sid, "who": names.get(sid) if sid else None,
            "tabs": tabs, "lesson": lesson, "n_history": len(hist)}
    if not sid:
        return _env.get_template("kurs.html").render(**view, row=None,
                                                      wissen=__import__("cstaktik.academy", fromlist=["related"]).related(lesson))
    slot = _players_state().get(sid) or {}
    ov = course.overview(hist, sid, slot, cfg)
    row = next(r for st in ov["stages"] for r in st["lessons"] if r["id"] == lesson)
    pl = ov["placement"][lesson]
    f = slot.get("focus") if (slot.get("focus") or {}).get("lesson") == lesson else None
    if f:
        _ensure_weekplans(hist, [sid])  # "Übung gemacht" hakt auch die Übung im Wochenplan ab
    target = float(f["target"]) if f and f.get("target") is not None else pl["threshold"]
    rows = course.trend(hist, sid, lesson, target)
    extras = None
    if lesson in course.UTILITY_LESSONS:
        try:
            ctx = _plan_ctx(hist, _load_pro(), sid, {"lesson": lesson})
        except Exception:  # noqa: BLE001 - ohne Map-Buch und Lineups bleibt die Übung
            ctx = None
        if ctx and ctx.get("map"):
            lus = list(ctx.get("pos_lineups") or [])[:2] or ([ctx["lineup"]] if ctx.get("lineup") else [])
            extras = {"map": ctx["map"], "map_label": ctx["map_label"],
                      "lineups": [{"label": f"{lu['kind_de']} von {lu['from_c']} auf {lu['to_c']}",
                                   "side": (lu.get("side") or "").upper(),
                                   "href": f"/lineups/{ctx['map']}?l={lu['id']}&p={sid}"} for lu in lus],
                      "mapbook": f"/mapbook/{ctx['map']}?p={sid}"}
    drills = sum(1 for d in slot.get("drills") or [] if d.get("lesson") == lesson)
    top = max([r["rate"] for r in rows] + [target, 0.1]) * 1.15
    return _env.get_template("kurs.html").render(
        **view, row=row, pl=pl, focus=f, target=target, need=cfg["done_after"], streak=course.streak(f),
        own=course.own_scenes(hist, sid, lesson), pros=course.pro_scenes(hist, sid, lesson), extras=extras,
        drills=drills, trend=rows, top=top, check=course.check_sentences(rows, target, f, cfg["done_after"]),
        current=ov["current"], ticked=bool(ok), wissen=__import__("cstaktik.academy", fromlist=["related"]).related(lesson))


def _ensure_weekplans(hist: list[dict], sids: list[str]) -> None:
    """Wochenplan der aktuellen Woche anlegen, falls er fehlt oder der Auftrag gewechselt hat (sonst nichts tun:
    der Plan wird nur gebaut, wenn es nötig ist). So zeigt die Startseite den Fortschritt auch ohne Besuch auf
    /training, z. B. nach einer automatischen Auswertung."""
    from cstaktik import coaching, weekplan

    key = weekplan.week_key(weekplan.local_today())
    players = _players_state()
    todo = [sid for sid in sids if (players.get(sid) or {}).get("focus")
            and ((players[sid].get("weeks") or {}).get(key) or {}).get("lesson") != players[sid]["focus"]["lesson"]]
    if not todo:
        return
    pro_all = _load_pro()
    for sid in todo:
        try:
            ctx = _plan_ctx(hist, pro_all, sid, players[sid]["focus"])  # außerhalb der Sperre (liest nur)
            with coaching.LOCK:  # frisch laden: Haken, die inzwischen gesetzt wurden, bleiben erhalten
                state = coaching.load(pipeline.COACHING_FILE)
                slot = state.get("players", {}).get(sid)
                if not slot or (slot.get("focus") or {}).get("lesson") != ctx["lesson"]:
                    continue
                if weekplan.ensure(slot, ctx)[2]:
                    coaching.save(state, pipeline.COACHING_FILE)
        except Exception:  # noqa: BLE001 - ein fehlender Plan darf die Startseite nicht verhindern
            continue


def _last_view(h: dict) -> dict:
    """Ein Match für die Startseite: Ergebnis, Datum, Thema. Mit Steam verbunden: aus Sicht des eigenen Spielers
    (seine Seite, sein Thema), sonst fürs Team."""
    from cstaktik import history
    from cstaktik.coach_voice import LESSONS

    me = _me() if _me() in (h.get("players") or {}) else None
    sc = history.score(h, me)  # None: kein Ergebnis aus seiner Sicht bekannt, dann keins zeigen
    won, lost = sc if sc else (None, None)
    lid = history.lead(h, me)
    try:
        when = datetime.fromisoformat(h["analyzed_at"]).strftime("%d.%m. %H:%M")
    except (KeyError, ValueError, TypeError):
        when = None
    return {**h, "won": won, "lost": lost,
            "result": None if sc is None else "Sieg" if won > lost else "Niederlage" if lost > won else "Unentschieden",
            "res": None if sc is None else "w" if won > lost else "l" if lost > won else "d", "when": when,
            "map_label": (h.get("map") or "?").removeprefix("de_").capitalize(),
            "topic": LESSONS[lid][0] if lid in LESSONS and lid != "duel" else None}


def _running_jobs() -> list[dict]:
    with _jobs_lock:
        return [_job_view(i, j) for i, j in _jobs.items() if j["status"] in ("wartet", "läuft") and _own_job(j)]


def _own_job(job: dict) -> bool:
    """Uploads sieht nur, wer sie hochgeladen hat; Hintergrund-Aufträge (Neuberechnen, FACEIT) alle."""
    return job.get("owner") is None or _USER.get() is None or job["owner"] == _USER.get()


@app.get("/matches", response_class=HTMLResponse)
def matches_page() -> str:

    from cstaktik.coach_voice import LESSONS

    hist = _load_hist()
    by_file = {h.get("report_file"): h for h in hist if h.get("report_file")}
    reports = _report_entries()
    if _USER.get() is not None:  # eingeloggt: nur Reports der eigenen Matches
        reports = [r for r in reports if r["file"] in by_file]
    for r in reports:  # Datum und Hauptthema aus dem Verlauf: die Dateizeit ändert sich bei jedem Neubau der Reports
        h = by_file.get(r["file"])
        if h and h.get("analyzed_at"):
            r["date"] = datetime.fromisoformat(h["analyzed_at"]).strftime("%d.%m.%Y %H:%M")
            r["sort"] = h["analyzed_at"]
            from cstaktik import history

            me = _me() if _me() in (h.get("players") or {}) else None
            lid = history.lead(h, me)
            r["topic"] = LESSONS[lid][0] if lid in LESSONS and lid != "duel" else None
            if me:  # Ergebnis aus Sicht des eigenen Spielers (falls ihr gegeneinander gespielt habt)
                r["won"], r["lost"] = history.score(h, me) or (None, None)
            from cstaktik.impact import de

            r["imp"] = [{"name": (h.get("players", {}).get(sid) or {}).get("name", sid), "v": de(x["total"] / 100),
                         "pos": x["total"] > 0, "rank": x.get("rank"), "of": x.get("of")}
                        for sid, x in sorted((h.get("impact") or {}).items()) if _mine([sid])]
        if r.get("won") is not None:
            r["res"] = "w" if r["won"] > r["lost"] else "l" if r["lost"] > r["won"] else "d"
    seen = _seen(_USER.get())
    for r in reports:
        r["new"] = _is_new(by_file.get(r["file"]) or {}, seen)
    reports.sort(key=lambda r: r.get("sort") or "", reverse=True)
    return _env.get_template("matches.html").render(nav_active="matches", jobs=_running_jobs(),
                                                    reports=reports, n_history=len(hist))


def _focus_entry(fc: dict | None, sid: str) -> dict | None:
    """Auftrags-Ergebnis dieses Spielers aus ``focus_check``; altes Format (ein gemeinsamer Auftrag) gilt für alle."""
    if not fc:
        return None
    if "check" in fc or "focus" in fc and not any(isinstance(v, dict) and "check" in v for v in fc.values()):
        return fc
    v = fc.get(sid)
    return v if isinstance(v, dict) else None


REGULATION_ROUNDS = 24  # MR12: danach Overtime


def _minute_sides(h: dict, sid: str) -> list[dict] | None:
    """T/CT-Aufteilung aus Sicht des Spielers (Runden, Kills, Tode) plus Overtime. Nur wenn die Summen zu seinen
    Kills und Toden im Verlauf passen (sonst lieber nichts zeigen)."""
    rows = (h.get("by_round") or {}).get(sid)
    p = (h.get("players") or {}).get(sid) or {}
    if not rows or sum(r[3] for r in rows) != p.get("kills") or sum(r[4] for r in rows) != p.get("deaths"):
        return None
    out = []
    for label, pick in (("T-Seite", lambda r: r[0] <= REGULATION_ROUNDS and r[1] == "t"),
                        ("CT-Seite", lambda r: r[0] <= REGULATION_ROUNDS and r[1] == "ct"),
                        ("Overtime", lambda r: r[0] > REGULATION_ROUNDS)):
        rs = [r for r in rows if pick(r)]
        if rs:
            out.append({"label": label, "won": sum(1 for r in rs if r[2]), "lost": sum(1 for r in rs if r[2] is False),
                        "k": sum(r[3] for r in rs), "d": sum(r[4] for r in rs)})
    return out


def _de(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def _minute_player(h: dict, sid: str) -> dict:
    """Ein Spieler in der Match-Story: nur Werte, die im Verlaufs-Eintrag stehen. Fehlt etwas, bleibt das Feld leer
    und die Seite lässt den Block weg. Zahlen in Worten des Spielers (Tode, Runden), nicht als Raten."""
    from cstaktik import history
    from cstaktik.impact import de

    sc = history.score(h, sid)
    p = (h.get("players") or {}).get(sid) or {}
    out = {"sid": sid, "name": p.get("name", sid)}
    if sc:  # ohne Ergebnis aus seiner Sicht keins zeigen
        won, lost = sc
        out.update(won=won, lost=lost, res="w" if won > lost else "l" if lost > won else "d",
                   result="Sieg" if won > lost else "Niederlage" if lost > won else "Unentschieden")
    if p.get("kills") is not None and p.get("deaths") is not None:
        hs = ((h.get("mech") or {}).get(sid) or {}).get("hs_pct")
        out["stats"] = {"k": p["kills"], "d": p["deaths"], "adr": None if p.get("adr") is None else round(p["adr"]),
                        "hs": None if hs is None else round(hs)}
    out["sides"] = _minute_sides(h, sid)
    imp = (h.get("impact") or {}).get(sid)
    if imp and imp.get("total") is not None:
        v = imp["total"] / 100
        meaning = ("Deine Kills und Tode haben eurem Team zusammen etwa {} Runden gebracht." if v > 0.05 else
                   "Deine Kills und Tode haben eurem Team zusammen etwa {} Runden gekostet." if v < -0.05 else
                   "Deine Kills und Tode haben sich etwa ausgeglichen.").format(_de(abs(v)))
        out["imp"] = {"total": de(v), "pos": v > 0, "rank": imp.get("rank"), "of": imp.get("of"), "meaning": meaning}
    out["lesson"] = _minute_lesson(h, sid)
    return out


def _times(n: int) -> str:
    return "keinmal" if n == 0 else "einmal" if n == 1 else f"{n} Mal"


def _minute_lesson(h: dict, sid: str) -> dict | None:
    """Story-Schritt "Deine Lektion": die aktuelle Kurs-Lektion in diesem Match, in ganzen Sätzen. Aus dem
    Auftrags-Ergebnis dieses Matches (``focus_check``): Fehler gegen das Ziel, Serie, geschafft und was danach kommt.
    Ohne Auftrag die aktuelle Lektion des Kurses. Dazu eine Szene dieses Matches zur Lektion, falls es eine gibt."""
    from cstaktik import course, course_texts, history
    from cstaktik.coach_voice import LESSONS

    fc = _focus_entry(h.get("focus_check"), sid) or {}
    c = fc.get("check") or None
    fo = fc.get("focus") or {}
    by_title = {v[0]: k for k, v in LESSONS.items()}
    checked = (c or {}).get("lesson") or by_title.get((c or {}).get("title") or "")
    if c and not checked and not fc.get("mastered"):
        checked = fo.get("lesson")
    lid = checked or fo.get("lesson")
    if lid not in course_texts.LESSONS:
        hist = _load_hist()
        lid = course.current(_players_state().get(sid), course.placement(hist, sid))
    if lid not in course_texts.LESSONS:
        return None
    t = course.texts(lid)
    p = (h.get("players") or {}).get(sid) or {}
    counted = sid in (h.get("lessons") or {}) or "lessons" in h and sid in (h.get("players") or {})
    n_today = ((h.get("lessons") or {}).get(sid) or {}).get(lid, 0) if counted else None
    rounds = p.get("rounds") or h.get("rounds")
    says, stamp = [], None
    nxt = None
    if c and checked == lid and c.get("count") is not None and c.get("rounds"):
        n, r = int(c["count"]), int(c["rounds"])
        allowed = int(float(c["target"]) * r / 10) if c.get("target") is not None else None
        says.append(f"In diesem Match kam der Fehler {_times(n)} in {r} Runden vor.")
        need, streak = c.get("need") or 2, c.get("streak") or 0
        if c.get("met") is None:
            stamp = ("na", "Zählt nicht")
            says.append(f"Du hast nur {r} Runden gespielt. Deshalb zählt dieses Match nicht für die Lektion.")
        elif c["met"]:
            stamp = ("ok", "Ziel geschafft")
            if allowed is not None:
                says.append(f"Erlaubt waren höchstens {allowed}, du hast das Ziel also geschafft.")
            if fc.get("mastered"):
                stamp = ("ok", "Lektion geschafft")
                says.append(f"Das war dein {streak}. Match in Folge im Ziel. Damit hast du die Lektion geschafft.")
            else:
                says.append(f"Damit stehst du bei {streak} von {need} Matches in Folge.")
        else:
            stamp = ("no", "Nicht geschafft")
            says.append((f"Erlaubt waren höchstens {allowed}. " if allowed is not None else "")
                        + "Diesmal hat es nicht gereicht, die Serie beginnt im nächsten Match von vorn.")
        if fc.get("mastered") and fo.get("lesson") in course_texts.LESSONS and fo["lesson"] != lid:
            nxt = {"id": fo["lesson"], "title": course.texts(fo["lesson"])["title"]}
            says.append(f"Als Nächstes kommt die Lektion „{nxt['title']}“.")
    else:
        if fc.get("settled") and fc["settled"] in course_texts.LESSONS and fc["settled"] != lid:
            says.append(f"Die Lektion „{course.texts(fc['settled'])['title']}“ sitzt inzwischen. "
                        "Deshalb geht dein Kurs weiter.")
        if n_today is not None and rounds:
            says.append(f"In diesem Match kam der Fehler {_times(n_today)} in {rounds} Runden vor.")
        if fo.get("lesson") == lid and fo.get("target") is not None and rounds:
            allowed = int(float(fo["target"]) * rounds / 10)
            lead = "Ab dem nächsten Match ist dein Ziel" if fc.get("new") else "Dein Ziel ist"
            says.append(f"{lead} höchstens {allowed} in so vielen Runden.")
    # eine Szene dieses Matches zur Lektion: Hauptfehler vor Nebenfehler, teure Runden zuerst
    won_round = {r[0]: r[2] for r in (h.get("by_round") or {}).get(sid) or []}
    won_round.update({x[0]: x[2] for x in (history._seq_by(h).get(sid) or [])})
    own = [x for x in h.get("scenes") or [] if x.get("sid") == sid
           and x.get("round") is not None and x.get("tick") is not None]
    main = [x for x in own if x.get("lesson") == lid]
    side = [x for x in own if x.get("lesson") != lid and lid in (x.get("lessons") or [])]

    def low_cost(x) -> bool:  # Tod in Überzahl, Runde trotzdem gewonnen: kostet wenig, kein Aufmacher
        return bool(won_round.get(x["round"])) and (x.get("own") or 0) > (x.get("enemy") or 0)

    scs = sorted(main, key=lambda x: (low_cost(x), -(x.get("cost") or 0))) + \
        sorted(side, key=lambda x: (low_cost(x), -(x.get("cost") or 0)))
    scene = None
    if scs and h.get("report_file"):
        x = scs[0]
        scene = {"round": x["round"], "where": "" if (x.get("happened") or "").startswith("Bei ")
                 else course.scene_sentence(x, h.get("map")),
                 "text": course._first_sentences(x.get("happened"), 3),
                 "nades": x.get("nades") if lid == "utility" else None,
                 "href": f"/reports/{h['report_file']}#s{x['round']}-{x.get('from') or x['tick']}",
                 "raw": {k: x[k] for k in ("frame", "map", "clip") if k in x}}  # für die Wiederholung (Story)
    return {"id": lid, "title": t["title"], "goal": t["goal"], "says": says, "stamp": stamp, "next": nxt,
            "scene": scene, "util_late": _util_late(h, sid) if lid == "utility" else None}


UTIL_LOTS_PER_ROUND = 1.5  # ab so vielen Granaten je Runde wirft er "viel"
UTIL_LATE_SHARE = 0.5  # vor dem ersten Duell höchstens dieser Anteil davon: "zu spät"


def _util_late(h: dict, sid: str) -> str | None:
    """"Du wirfst viel, aber zu spät": viele Granaten im Match, aber wenige vor dem ersten Duell der Runde
    (``util_stats.pre`` je Runde). Nur wenn beide Werte da sind und klar auseinanderliegen."""
    p = (h.get("players") or {}).get(sid) or {}
    thrown = sum((p.get("utility") or {}).get(k, 0) for k in ("smoke", "flash", "he", "molotov"))
    rounds = p.get("rounds") or h.get("rounds")
    pre = ((h.get("util_stats") or {}).get(sid) or {}).get("pre")
    if not rounds or pre is None or not thrown:
        return None
    per = thrown / rounds
    if per < UTIL_LOTS_PER_ROUND or pre > per * UTIL_LATE_SHARE:
        return None
    return (f"Du wirfst viel, aber zu spät: {thrown} Granaten in {rounds} Runden. Vor dem ersten Duell der Runde "
            f"waren es nur {_de(pre)} pro Runde.")


@app.get("/m/{report_file}", response_class=HTMLResponse)
def match_minute(report_file: str, p: str = "") -> str:
    """Match-Story nach dem Spiel: ein Gedanke pro Bildschirm (Ergebnis, deine Lektion im Kurs, fertig).
    Mehrere Fokus-Spieler ohne Login: erst wählen (``p``); eingeloggt nur der eigene Spieler."""
    if not re.fullmatch(r"[^/\\]+\.html", report_file) or not _report_visible(report_file):
        raise HTTPException(404, "Match nicht gefunden.")
    h = next((x for x in _load_hist() if x.get("report_file") == report_file), None)
    if h is None:
        raise HTTPException(404, "Match nicht gefunden.")
    if _USER.get():
        _mark_seen(_USER.get(), report_file)
    players = h.get("players") or {}
    from cstaktik import history

    focus = sorted(set(history._seq_by(h)) | set(h.get("issues") or {}) | set(h.get("impact") or {}))
    me = _me()
    sids = [me] if me and me in players else [s for s in _mine(focus) if s in players]
    names = {s: (players.get(s) or {}).get("name", s) for s in sids}
    sids.sort(key=lambda s: names[s].lower())
    try:
        at = datetime.fromisoformat(h["analyzed_at"])
        when = at.strftime("%d.%m. %H:%M")
    except (KeyError, ValueError, TypeError):
        at = when = None
    view = {"nav_active": "matches", "jobs": _running_jobs(), "file": report_file, "when": when,
            "map_label": (h.get("map") or "?").removeprefix("de_").capitalize(), "many": len(sids) > 1}
    if len(sids) > 1 and p not in sids:  # mehrere Spieler: erst wählen, wessen Story
        return _env.get_template("minute.html").render(**view, r=None, mine=False,
                                                       pick=[{"sid": s, "name": names[s]} for s in sids])
    r = _minute_player(h, p if p in sids else sids[0]) if sids else None
    radars = {}
    if r:
        r["s"], radars = _session(h, r["sid"], r)
    if r:
        from cstaktik import session, weekplan

        # Spielabend nur für heute (bis zu diesem Match), Übungs-Vergleich zum Fokus
        if at is not None and at.date() == weekplan.local_today():
            r["today"] = session.session(_load_hist(), r["sid"], at.date(), until=h["analyzed_at"])
    return _env.get_template("minute.html").render(**view, r=r, pick=None, mine=bool(me and r and r["sid"] == me),
                                                   radars=radars)


def _coach_target(report_file: str, p: str) -> tuple[dict, str, list[str], dict]:
    """Match und Spieler für den KI-Coach. Eingeloggt nur der eigene Spieler; ohne Login ein Fokus-Spieler."""
    if not re.fullmatch(r"[^/\\]+\.html", report_file) or not _report_visible(report_file):
        raise HTTPException(404, "Match nicht gefunden.")
    hist = _load_hist()
    h = next((x for x in hist if x.get("report_file") == report_file), None)
    if h is None:
        raise HTTPException(404, "Match nicht gefunden.")
    players = h.get("players") or {}
    from cstaktik import history

    focus = sorted(set(history._seq_by(h)) | set(h.get("lessons") or {}) | set(h.get("impact") or {}))
    me = _me()
    sids = [me] if me and me in players else [s for s in _mine(focus) if s in players]
    if not sids:
        raise HTTPException(404, "Keine Spieler-Daten.")
    return h, (p if p in sids else sids[0]), sids, players


def _coach_facts(h: dict, sid: str) -> str:
    from cstaktik import ai_coach

    hist = _load_hist()
    before = [x for x in hist if sid in (x.get("players") or {}) and x is not h
              and (x.get("analyzed_at") or "") < (h.get("analyzed_at") or "")]
    before.sort(key=lambda x: x.get("analyzed_at") or "", reverse=True)
    return (ai_coach.facts(h, sid, previous=before[:3], lesson=_minute_lesson(h, sid))
            + ai_coach.notes_text(sid, h.get("report_file") or ""))


def _coach_rounds(h: dict, sid: str) -> set[int]:
    """Runden, die es im Match für den Spieler gibt (aus dem Verlauf): nur die darf der Coach zitieren."""
    rows = (h.get("by_round") or {}).get(sid) or []
    return {int(r[0]) for r in rows} | {int(x["round"]) for x in h.get("scenes") or []
                                        if x.get("sid") == sid and x.get("round") is not None}


def _coach_scene(h: dict, sid: str, rnd: int, lesson: str | None) -> dict | None:
    """Szene des Spielers in dieser Runde (passende Lektion zuerst) mit Lagebild und Link zur Wiederholung."""
    own = [x for x in h.get("scenes") or [] if x.get("sid") == sid and x.get("round") == rnd]
    if not own:
        return None
    x = dict(sorted(own, key=lambda x: (x.get("lesson") != lesson, x.get("tick") or 0))[0])
    x["href"] = f"/reports/{h['report_file']}#s{rnd}-{x.get('from') or x.get('tick')}" if h.get("report_file") else None
    return x


def _coach_view(h: dict | None, sid: str | None, chat: dict | None) -> dict:
    """Gespräch für die Seiten: strukturierte Nachbesprechung (Szenen mit Lagebild), die Frage des Coaches mit
    Antwort, danach weitere Fragen. Alte Gespräche (Fließtext) werden als Text gezeigt."""
    from cstaktik import ai_coach
    from cstaktik.coach_voice import LESSONS

    cfg = ai_coach.settings()
    msgs = (chat or {}).get("messages") or []
    d = (chat or {}).get("debrief")
    view = {"debrief": None, "legacy": None, "answer": None, "reply": None, "msgs": [], "radars": {}}
    rest = msgs[2:]
    if d and h is not None:
        t = d.get("topic") or {}
        scenes = []
        for x in t.get("scenes") or []:
            sc = _coach_scene(h, sid, x["round"], t.get("lesson"))
            scenes.append({**x, "sc": sc})
        pics = [x["sc"] for x in scenes if x["sc"]]
        view["radars"] = _scene_maps(pics, clips=True)
        q = d.get("question") or {}
        view["debrief"] = {**d, "scenes": scenes, "lesson_title": LESSONS.get(t.get("lesson"), (None,))[0],
                           "q_scene": _coach_scene(h, sid, q["round"], None) if q.get("round") else None}
        if rest and rest[0].get("kind") == "answer":
            view["answer"] = rest[0]["text"].removeprefix(ai_coach.ANSWER)
            view["reply"] = ai_coach.to_html(rest[1]["text"]) if len(rest) > 1 else None
            rest = rest[2:]
    elif (chat or {}).get("qa"):
        rest = msgs  # nur Fragen und Antworten, ohne Nachbesprechung
    elif len(msgs) > 1:
        view["legacy"] = ai_coach.to_html(msgs[1]["text"])
    view["msgs"] = [{"role": m["role"], "text": m["text"],
                     "html": ai_coach.to_html(m["text"]) if m["role"] == "assistant" else None} for m in rest]
    asked = sum(1 for m in msgs[1:] if m["role"] == "user")
    if ai_coach.enabled() and not d and not (chat or {}).get("qa"):  # altes Fließtext-Gespräch: neu schreiben lassen
        view.update(legacy=None, msgs=[])
        msgs = []
    asked = sum(1 for m in msgs if m["role"] == "user") if (chat or {}).get("qa") else asked
    view.update(has=bool(msgs), auto=ai_coach.auto_debrief(), qa=bool((chat or {}).get("qa")),
                left=max(0, cfg["max_questions"] - asked),
                cost=ai_coach.cents((chat or {}).get("cost_usd") or 0), month=ai_coach.cents(ai_coach.spent()),
                limit=ai_coach.cents(cfg["monthly_limit_usd"]), enabled=ai_coach.enabled())
    return view


@app.get("/coach/{report_file}", response_class=HTMLResponse)
def coach_page(report_file: str, p: str = "") -> str:
    """KI-Coach: Nachbesprechung des Matches und das Gespräch dazu."""
    from cstaktik import ai_coach

    h, sid, sids, players = _coach_target(report_file, p)
    chat = ai_coach.load_chat(report_file, sid)
    return _env.get_template("coach.html").render(
        nav_active="coach", jobs=_running_jobs(), file=report_file, sid=sid, many=len(sids) > 1,
        name=(players.get(sid) or {}).get("name", sid), cv=_coach_view(h, sid, chat), full=True,
        map_label=(h.get("map") or "?").removeprefix("de_").capitalize(), when=_when(h))


def _when(h: dict) -> str | None:
    try:
        return datetime.fromisoformat(h["analyzed_at"]).strftime("%d.%m. %H:%M")
    except (KeyError, ValueError, TypeError):
        return None


@app.post("/coach/{report_file}")
async def coach_ask(report_file: str, request: Request) -> JSONResponse:
    """Nachbesprechung starten (ohne Frage), eine Frage stellen oder die Frage des Coaches beantworten."""
    from cstaktik import ai_coach

    try:
        body = await request.json()
    except ValueError:
        body = {}
    p, q, answer = str(body.get("p") or ""), str(body.get("q") or ""), bool(body.get("answer"))
    h, sid, _sids, _players = _coach_target(report_file, p)
    _own_only(sid)
    meta = {"map": (h.get("map") or "?").removeprefix("de_").capitalize()}
    try:
        chat = await run_in_threadpool(ai_coach.ask, report_file, sid, _coach_facts(h, sid), q,
                                       rounds=_coach_rounds(h, sid), answer=answer and bool(q), meta=meta)
    except ai_coach.CoachError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "cost": ai_coach.cents(chat.get("cost_usd") or 0)})


HIGHLIGHT_KIND = {"kill": "Kill", "plant": "Bombe gelegt", "defuse": "Bombe entschärft"}


def _rating(row: dict | None) -> float | None:
    from cstaktik import scoreboard

    d = scoreboard.derive(row) if row else None
    return None if not d else d["rating2"] if d["rating2"] is not None else d["rating1"]


def _session_drill(sc: dict, radars_out: dict) -> dict | None:
    """Eine Szene als Entscheidung: läuft bis zum Entscheidungsmoment, dann wählt der Spieler."""
    from cstaktik import drills
    from cstaktik.coach_voice import LESSONS

    if not (sc.get("clip") or {}).get("dec") is not None:
        return None
    x = _quiz_scene(dict(sc))
    radars_out.update(_scene_maps([x], clips=True))
    if not x.get("clipv"):
        return None
    rates = x.get("pro_rates") or {}
    from cstaktik import course_texts

    cue = course_texts.CUE.get(x.get("lesson") or "")
    import zlib  # stabile Prüfsumme: Auswahl und Reihenfolge der Gründe je Szene fest, aber gemischt

    mix = lambda k, salt="": zlib.crc32(f"{salt}{drills.scene_key(sc)}{k}".encode())  # noqa: E731
    others = sorted((k for k in course_texts.REASONS if k != cue), key=lambda k: mix(k, "a"))
    pick = sorted(([cue] if cue else []) + others[:4 - (1 if cue else 0)], key=mix)
    return {"key": drills.scene_key(sc), "round": x.get("round"), "map": x.get("map"), "clipv": x["clipv"],
            "cue": cue, "cue_label": course_texts.REASONS.get(cue or ""),
            "reasons": [(k, course_texts.REASONS[k]) for k in pick],
            "uhr": x.get("uhr"), "snap": x.get("snap") or {}, "lage_info": x.get("lage_info"),
            "reveal_info": x.get("reveal_info"), "did": x.get("did"), "did_note": x.get("did_note"),
            "aktion": x.get("aktion"), "best": x.get("pro_best"), "happened": x.get("happened"), "next": x.get("next"),
            "lesson": x.get("lesson"), "lesson_title": LESSONS.get(x.get("lesson"), ("",))[0],
            "rates": {k: rates.get(k) for k in drills.ACTIONS},
            "href": f"/reports/{x['report']}#s{x['round']}-{x.get('from') or x['tick']}" if x.get("report") else None}


def _session(h: dict, sid: str, r: dict) -> tuple[dict, dict]:
    """Coaching-Session zu einem Match (Schritte der Story). Gibt (Session, Radarbilder) zurück."""
    from cstaktik import ai_coach, course_texts, drills
    from cstaktik.impact import CTX_IN

    radars: dict = {}
    d: dict = {}
    s: dict = {"done": drills.session_done(sid, h.get("report_file") or "")}
    hist = [x for x in _load_hist() if sid in (x.get("board") or {})]
    me = _rating(((h.get("board") or {}).get(sid)))
    before = [x for x in hist if (x.get("analyzed_at") or "") < (h.get("analyzed_at") or "")][-10:]
    if me is not None:
        from cstaktik import scoreboard

        avg = _rating(scoreboard.totals([x["board"][sid] for x in before])) if before else None
        s["rating"] = {"me": me, "avg": avg, "n": len(before),
                       "best": bool(before) and me > max(_rating(x["board"][sid]) or 0 for x in before)}
    # Bester Moment (positiver Impact) als Wiederholung
    ms = [m for m in h.get("moments") or [] if m.get("sid") == sid and m.get("clip") and (m.get("val") or 0) > 0]
    if ms:
        m = max(ms, key=lambda m: m["val"])
        x = {"frame": {"me": [0, 0]}, "map": h.get("map"), "clip": m["clip"]}
        radars.update(_scene_maps([x], clips=True))
        if x.get("clipv"):
            what = HIGHLIGHT_KIND.get(m["kind"], m["kind"])
            if m["kind"] == "kill" and m.get("other"):
                what += f" gegen {m['other']}"
            s["highlight"] = {"round": m["round"], "what": what, "ctx": CTX_IN.get(m.get("ctx") or ""),
                              "val": round(m["val"]), "clipv": x["clipv"], "map": h.get("map")}
    # Abruf: Wie lautete dein Plan für dieses Match? (erst erinnern, dann auflösen)
    plan = drills.plan_before(sid, h.get("analyzed_at"))
    if plan and plan.get("lesson") in course_texts.PLANS:
        import random

        others = [t for lid, ts in course_texts.PLANS.items() if lid != plan["lesson"] for t in ts[:1]]
        rnd = random.Random(f"{sid}{h.get('id')}")
        opts = rnd.sample(others, 2) + [plan["text"]]
        rnd.shuffle(opts)
        n = ((h.get("lessons") or {}).get(sid) or {}).get(plan["lesson"])
        L = r.get("lesson") or {}
        drills.attach_check(sid, plan.get("at") or "", h.get("report_file") or "")
        plan = next((x for x in drills.load(sid).get("plans") or [] if x.get("at") == plan.get("at")), plan)
        s["check"] = {"plan": plan, "options": opts, "lesson_title": course_texts.LESSONS[plan["lesson"]]["title"],
                      "self": plan.get("self"), "ratings": drills.RATINGS,
                      "count": n, "rounds": ((h.get("players") or {}).get(sid) or {}).get("rounds"),
                      "says": L.get("says") if L.get("id") == plan["lesson"] else None,
                      "stamp": L.get("stamp") if L.get("id") == plan["lesson"] else None}
    # Entscheiden: zwei Szenen dieses Matches, zuerst zur aktuellen Lektion, dann die teuersten
    lid = (r.get("lesson") or {}).get("id")
    own = [x for x in h.get("scenes") or [] if x.get("sid") == sid and (x.get("clip") or {}).get("dec") is not None]
    own.sort(key=lambda x: (lid not in ([x.get("lesson")] + (x.get("lessons") or [])), -(x.get("cost") or 0)))
    s["drills"] = [d for d in (_session_drill(x, radars) for x in own[:2]) if d]
    # Lektion und Wenn-dann-Plan
    if lid in course_texts.LESSONS:
        t = course_texts.LESSONS[lid]
        chat = ai_coach.load_chat(h.get("report_file") or "", sid)
        d = (chat or {}).get("debrief") or {}
        ag = ((d.get("agreement") or {}).get("text") or "").strip()
        opts = ([ag] if ag.lower().startswith("wenn") else []) + course_texts.PLANS.get(lid, [])
        cur = drills.current_plan(sid)
        from cstaktik import academy

        s["wissen"] = academy.related(lid)
        s["lesson"] = {"id": lid, "title": t["title"], "why": t["why"], "goal": t["goal"],
                       "principle": (d.get("topic") or {}).get("principle") if (d.get("topic") or {}).get("lesson") == lid else None}
        mine = cur if cur and cur.get("report") == h.get("report_file") else None
        s["plan"] = {"options": opts, "chosen": (mine or {}).get("text"), "obstacle": (mine or {}).get("obstacle"),
                     "cueword": course_texts.CUEWORDS.get(lid),
                     "obstacles": [(k, v[0], course_texts.obstacle_line(k, lid)) for k, v in course_texts.OBSTACLES.items()]}
    # Spielabend: das wievielte Match heute, und ab wann dein Rating an einem Tag sinkt (eigene Daten)
    from cstaktik import evening

    allh = _load_hist()
    cur = evening.curve(allh, sid)
    s["evening"] = {"idx": evening.index_today(allh, sid, h), "stop_after": cur["stop_after"], "drop": cur["drop"]}
    # Verlauf der Lektion: Fehler pro 10 Runden in den letzten Matches bis zu diesem (Fortschritt sichtbar machen)
    if lid in course_texts.LESSONS:
        from cstaktik import course

        cfg = course.settings(load_rules_config())
        fo = ((_focus_entry(h.get("focus_check"), sid) or {}).get("focus") or {})
        lim = float(fo["target"]) if fo.get("lesson") == lid and fo.get("target") is not None else course.threshold(lid, cfg)
        pts = []
        for x in sorted(allh, key=lambda x: x.get("analyzed_at") or ""):
            if (x.get("analyzed_at") or "") > (h.get("analyzed_at") or "") or sid not in (x.get("lessons") or {}):
                continue
            rounds = ((x.get("players") or {}).get(sid) or {}).get("rounds") or x.get("rounds")
            if rounds:
                pts.append({"rate": round(((x["lessons"][sid]).get(lid, 0)) * 10 / rounds, 1),
                            "map": (x.get("map") or "?").removeprefix("de_").capitalize(), "me": x is h or x.get("id") == h.get("id")})
        s["trend"] = {"pts": pts[-6:], "target": lim, "max": max([lim * 2] + [q["rate"] for q in pts[-6:]])} if len(pts) >= 2 else None
        s["routine"] = course_texts.routine(lid)
    # Der Coach spricht: eine Geschichte zu diesem Match, ohne KI, aus den Daten (coach_story)
    from cstaktik import coach_story, course as _course

    _cfg = _course.settings(load_rules_config())
    _lim = None
    if lid in course_texts.LESSONS:
        _fo = ((_players_state().get(sid) or {}).get("focus") or {})
        _lim = float(_fo["target"]) if _fo.get("lesson") == lid and _fo.get("target") is not None else _course.threshold(lid, _cfg)
    s["story"] = coach_story.match_story(h, sid, lid if lid in course_texts.LESSONS else None, allh,
                                         _players_state().get(sid), drills.plan_before(sid, h.get("analyzed_at")),
                                         _lim, _cfg["done_after"])
    # Tilt-Check: Runden nach 2+ Niederlagen in Folge in diesem Match, dazu die Langzeit-Aussage über alle Matches
    from cstaktik import tilt

    tf = tilt.match_facts(h, sid)
    if tf:
        long = tilt.summary([x for x in allh if (x.get("analyzed_at") or "") <= (h.get("analyzed_at") or "")], sid) or {}
        s["tilt"] = {"f": tf, "reading": long.get("reading"), "enough": long.get("enough"), "bad": long.get("bad"),
                     "progress": tilt.progress(allh, sid), "state": drills.tilt_state(sid, h.get("report_file") or ""),
                     "feels": course_texts.TILT_FEEL, "reset": course_texts.reset(lid), "streak": tilt.STREAK}
    s["headline"] = d.get("headline")
    s["ai"] = ai_coach.enabled() or bool(d)
    return s, radars


def _session_target(body: dict) -> tuple[dict, str]:
    """Match und Spieler für Session-Aktionen; eingeloggt nur der eigene Spieler."""
    report = str(body.get("report") or "")
    h, sid, _sids, _players = _coach_target(report, str(body.get("p") or ""))
    _own_only(sid)
    return h, sid


@app.post("/session/answer")
async def session_answer(request: Request) -> JSONResponse:
    """Entscheidung in einer Szene speichern (für die Wiederholung im Warm-up)."""
    from cstaktik import drills

    body = await _json_body(request)
    key, choice = str(body.get("key") or ""), str(body.get("choice") or "")
    report = key.split("#", 1)[0]
    h, sid = _session_target({**body, "report": report})
    sc = next((x for x in h.get("scenes") or [] if x.get("sid") == sid and drills.scene_key(x) == key), None)
    if sc is None or choice not in drills.ACTIONS:
        raise HTTPException(404, "Szene nicht gefunden.")
    from cstaktik import course_texts

    reason = str(body.get("reason") or "") or None
    if reason is not None and reason not in course_texts.REASONS:
        raise HTTPException(400, "Unbekannter Grund.")
    row = drills.record(sid, key, choice, sc.get("aktion"), sc.get("pro_best"), reason,
                        course_texts.CUE.get(sc.get("lesson") or ""))
    return JSONResponse({"ok": True, "pro": row["ok"], "cue": row.get("cue_ok")})


@app.post("/session/rate")
async def session_rate(request: Request) -> JSONResponse:
    """Selbsteinschätzung: Hast du dich im Match an deinen Plan gehalten?"""
    from cstaktik import drills

    body = await _json_body(request)
    h, sid = _session_target(body)
    try:
        drills.rate_plan(sid, h.get("report_file") or "", str(body.get("rating") or ""))
    except ValueError:
        raise HTTPException(400, "Unbekannte Einschätzung.") from None
    return JSONResponse({"ok": True})


@app.post("/session/plan")
async def session_plan(request: Request) -> JSONResponse:
    """Wenn-dann-Plan fürs nächste Match festhalten."""
    from cstaktik import course_texts, drills

    body = await _json_body(request)
    h, sid = _session_target(body)
    lesson, text = str(body.get("lesson") or ""), " ".join(str(body.get("text") or "").split())
    if lesson not in course_texts.LESSONS or not (10 <= len(text) <= 240):
        raise HTTPException(400, "Plan ungültig.")
    obstacle = str(body.get("obstacle") or "") or None
    if obstacle is not None and obstacle not in course_texts.OBSTACLES:
        raise HTTPException(400, "Unbekanntes Hindernis.")
    drills.set_plan(sid, lesson, text, h.get("report_file") or "", h.get("analyzed_at"), obstacle)
    return JSONResponse({"ok": True})


@app.post("/session/tilt")
async def session_tilt(request: Request) -> JSONResponse:
    """Tilt-Check: Selbsteinschätzung nach verlorenen Runden und Reset-Routine an/aus."""
    from cstaktik import drills

    body = await _json_body(request)
    h, sid = _session_target(body)
    feel = str(body["feel"]) if body.get("feel") else None
    reset = bool(body["reset"]) if "reset" in body else None
    try:
        drills.set_tilt(sid, h.get("report_file") or "", feel, reset)
    except ValueError:
        raise HTTPException(400, "Unbekannte Einschätzung.") from None
    return JSONResponse({"ok": True})


@app.post("/session/done")
async def session_done(request: Request) -> JSONResponse:
    from cstaktik import drills

    body = await _json_body(request)
    h, sid = _session_target(body)
    if body.get("warmup"):
        drills.mark_warmup(sid)
    else:
        drills.mark_session(sid, h.get("report_file") or "")
    return JSONResponse({"ok": True})


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = {}
    return body if isinstance(body, dict) else {}


@app.get("/warmup", response_class=HTMLResponse)
def warmup_page(p: str = "") -> str:
    """Warm-up vor dem Match: drei fällige Szenen aus früheren Matches entscheiden (Abstände wie beim Karteikasten)."""
    from cstaktik import drills

    hist = _load_hist()
    sid, tabs = _course_player(hist, p)
    radars: dict = {}
    items, plan, streak, last, cueword, log, routine, eve, today = [], None, 0, None, None, [], [], None, 0
    reset, tilt_reading, quiz, imagery, related, duo_box, decisions = [], None, [], [], [], None, []
    if sid:
        scenes = [x for h in hist for x in h.get("scenes") or [] if x.get("sid") == sid]
        focus = (_players_state().get(sid) or {}).get("focus") or {}
        for sc in drills.due(sid, scenes, 3, focus=focus.get("lesson")):
            d = _session_drill(sc, radars)
            if d:
                items.append(d)
        plan = drills.current_plan(sid)
        streak = drills.warmup_streak(sid)
        from cstaktik import course, course_texts

        cueword = course_texts.CUEWORDS.get((plan or {}).get("lesson") or "")
        rl = (plan or {}).get("lesson") or focus.get("lesson")
        routine = course_texts.routine(rl) if rl in course_texts.LESSONS else []
        from cstaktik import evening

        eve = evening.curve(hist, sid)
        today = sum(1 for h in hist if sid in (h.get("board") or {})
                    and (h.get("analyzed_at") or "")[:10] == pipeline.coaching_now()[:10])
        log = drills.plan_log(sid, hist, course.settings(load_rules_config()))
        from cstaktik import tilt

        tl = tilt.summary(hist, sid) or {}
        reset = course_texts.reset(rl) if drills.load(sid).get("reset") or tl.get("bad") else []
        tilt_reading = tl.get("reading") if tl.get("bad") else None
        last = next((h for h in reversed(hist) if sid in (h.get("players") or {}) and h.get("report_file")), None)
        from cstaktik import academy

        related = academy.related(rl)
        quiz = academy.due(sid, 2, prefer=[x["id"] for x in related])
        imagery = course_texts.imagery((plan or {}).get("text"), cueword)
        duo_box = _duo_box(hist, sid)
        from cstaktik import coach_memory

        decisions = coach_memory.lines(hist, sid)
    return _env.get_template("warmup.html").render(
        nav_active="training", jobs=_running_jobs(), sid=sid, tabs=tabs, items=items, radars=radars, plan=plan,
        streak=streak, report=(last or {}).get("report_file"), cueword=cueword, log=log, routine=routine, eve=eve,
        today=today, reset=reset, tilt_reading=tilt_reading, quiz=quiz, imagery=imagery, related=related, duo=duo_box,
        decisions=decisions)


def _duo_stats(hist: list[dict], sid: str) -> dict | None:
    """Duo-Auswertung für /stats, dazu eure gemeinsame Abmachung und was seitdem passiert ist."""
    from cstaktik import duo

    s = duo.summary(hist, sid, _names(hist))
    if s:
        s["plan"] = duo.get_plan(sid, s["mate"])
        s["check"] = duo.plan_check(hist, sid, s["mate"], s["plan"])
    return s


def _duo_box(hist: list[dict], sid: str) -> dict | None:
    """Zu zweit: gemeinsame Abmachung (oder Vorschlag), was der Partner gerade übt, was seit der Abmachung passiert ist."""
    from cstaktik import course_texts, drills, duo

    mate = duo.partner(hist, sid)
    if not mate:
        return None
    names = _names(hist)
    s = duo.summary(hist, sid, names)
    plan = duo.get_plan(sid, mate)
    mp = drills.current_plan(mate)
    return {"mate": mate, "mate_name": names.get(mate), "plan": plan,
            "options": [{"key": k, "text": t, "rec": k == duo.recommend(s)} for k, t in duo.PLANS.items()],
            "mate_plan": {"text": mp["text"], "title": course_texts.LESSONS.get(mp.get("lesson"), {}).get("title")} if mp else None,
            "check": duo.plan_check(hist, sid, mate, plan), "reading": (s or {}).get("reading")}


@app.post("/duo/plan")
async def duo_plan(request: Request) -> JSONResponse:
    """Gemeinsame Abmachung für euch zwei festlegen (gilt für beide)."""
    from cstaktik import duo

    body = await _json_body(request)
    sid, _tabs = _course_player(_load_hist(), str(body.get("p") or ""))
    if not sid:
        raise HTTPException(404, "Kein Spieler.")
    _own_only(sid)
    mate = duo.partner(_load_hist(), sid)
    if not mate:
        raise HTTPException(404, "Kein Duo-Partner.")
    try:
        plan = duo.set_plan(sid, mate, str(body.get("key") or ""), sid, pipeline.coaching_now())
    except ValueError:
        raise HTTPException(400, "Unbekannter Plan.") from None
    return JSONResponse({"ok": True, "text": plan["text"]})


@app.get("/pro", response_class=HTMLResponse)
def pro_page() -> str:
    from cstaktik import pro

    return _env.get_template("pro.html").render(nav_active="training", jobs=_running_jobs(),
                                                pro_overview=pro.stats(pipeline.PRO_DIR),
                                                faceit_ready=bool(os.environ.get("FACEIT_API_KEY")))


def _all_scenes(hist: list[dict]) -> list[dict]:
    """Trainings-Szenen aller Matches, neueste zuerst, jede Szene nur einmal."""
    seen: set = set()
    out = []
    for h in reversed(hist):
        for sc in h.get("scenes", []):
            key = (sc.get("report"), sc["round"], sc["tick"])
            if key not in seen:
                seen.add(key)
                out.append(sc)
    return out


def _default_sid(players: dict, names: dict, want: str = "") -> str | None:
    """Gewählter Spieler, sonst der erste mit Auftrag (nach Name sortiert), überall gleich.
    Eingeloggt und mit Steam verbunden: immer der eigene Spieler."""
    if _me():
        return _me()
    if want in players:
        return want
    return next((s for s in sorted(players, key=lambda s: names.get(s, s)) if players[s].get("focus")), None)


def _players_state() -> dict:
    from cstaktik import coaching

    return coaching.load(pipeline.COACHING_FILE).get("players", {})


def _auftrag(hist: list[dict]) -> list[dict]:
    """Laufende Aufträge je Spieler für die Startseite: Lektion, Merksatz, Übung, Checks, erledigte Übungen."""
    from cstaktik import coaching, session
    from cstaktik.coach_voice import LESSONS
    from cstaktik.curriculum import TEACH

    names = {sid: p["name"] for h in hist for sid, p in h.get("players", {}).items()}
    scenes = _all_scenes(hist)
    out = []
    for sid, slot in sorted(((k, v) for k, v in _players_state().items() if k in _mine([k])),
                            key=lambda kv: names.get(kv[0], kv[0])):
        f = slot.get("focus")
        if not f or f["lesson"] not in LESSONS or f["lesson"] not in TEACH:
            continue  # Lektion gibt es nicht mehr (alte coaching.json)
        t = TEACH[f["lesson"]]
        streak = 0  # Matches in Folge unter dem Ziel (wie coaching.check: zu kurze Matches zählen nicht)
        for m in reversed(f.get("matches", [])):
            if m.get("met") is None:
                continue
            if not m["met"]:
                break
            streak += 1
        out.append({"streak": streak,
                    "mastered_titles": [LESSONS[d["lesson"]][0] for d in reversed(slot.get("done", []))
                                        if d.get("lesson") in LESSONS and d.get("status") != "sitzt"][:3],"sid": sid, "name": names.get(sid, sid), "lesson": f["lesson"], "title": LESSONS[f["lesson"]][0],
                    "target": f["target"], "baseline": f["baseline"], "matches": f.get("matches", []),
                    "baseline_n": f.get("baseline_n"), "baseline_rounds": f.get("baseline_rounds"),
                    "rueckfall": f.get("rueckfall"),
                    "mantra": t["mantra"], "routine": t["routine"], "in_game": t["in_game"],
                    "drills": coaching.drills_since(slot, f.get("created_at")),
                    "scenes": min(12, sum(1 for sc in scenes if sc["lesson"] == f["lesson"] and sc.get("sid") == sid)),
                    "mastered": sum(1 for d in slot.get("done", []) if d.get("status") != "sitzt"),
                    "practice": session.practice(slot)})
    return out


def _deal_key(user: str) -> str:
    return f"deal:{user}"


def _deal_view(hist: list[dict]) -> dict | None:
    """Abmachung aus dem Report ("Abgemacht"), bis das nächste Match des Spielers ausgewertet ist."""
    user, me = _USER.get(), _me()
    if not user or not me:
        return None
    from cstaktik import accounts

    try:
        d = json.loads(accounts.get_setting(_deal_key(user)) or "null")
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("sid") != me:
        return None
    if any(me in (h.get("players") or {}) and (h.get("analyzed_at") or "") > (d.get("match_at") or "")
           for h in hist):
        return None  # nächstes Match ist da: die Abmachung ist erledigt
    return d


@app.post("/training/deal")
async def training_deal(request: Request) -> JSONResponse:
    """"Abgemacht" im Report: Abmachung bis zum nächsten Match speichern (nur für den eigenen Spieler)."""
    user = _USER.get()
    me = _me()
    if not user or not me:  # ohne Accounts oder ohne Steam-Verbindung bleibt es beim Browser-Speicher
        raise HTTPException(400, "Nur eingeloggt und mit Steam verbunden.")
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(400, "Ungültige Anfrage.") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "Ungültige Anfrage.")
    sid, lesson, report = str(data.get("sid") or ""), str(data.get("lesson") or ""), str(data.get("report") or "")
    if sid != me:
        raise HTTPException(403, "Nur dein eigener Plan.")
    from cstaktik import accounts, history
    from cstaktik.coach_voice import LESSONS
    from cstaktik.curriculum import TEACH

    h = next((x for x in _load_hist() if report and x.get("report_file") == report), None)
    if h is None or me not in (h.get("players") or {}) or lesson not in LESSONS:
        raise HTTPException(404, "Match oder Auftrag nicht gefunden.")
    fo = (_focus_entry(h.get("focus_check"), me) or {}).get("focus") or {}
    text = LESSONS[lesson][0]
    if fo.get("lesson") == lesson and fo.get("target") is not None:
        text += f": höchstens {str(fo['target']).replace('.', ',')}x pro 10 Runden"
    mantra = (TEACH.get(lesson) or {}).get("mantra")
    sc = history.score(h, me)
    deal = {"sid": me, "lesson": lesson, "text": text + ".", "mantra": mantra, "report": report,
            "map_label": (h.get("map") or "?").removeprefix("de_").capitalize(),
            "score": f"{sc[0]}:{sc[1]}" if sc else None,
            "match_at": h.get("analyzed_at"), "at": pipeline.coaching_now()}
    accounts.set_setting(_deal_key(user), json.dumps(deal, ensure_ascii=False))
    return JSONResponse({"ok": True})


@app.post("/training/done")
def training_done(p: str = "", lesson: str = "", back: str = "") -> RedirectResponse:
    """Übung abgehakt. ``lesson``: Übung einer bestimmten Lektion (Lektionsseite), sonst die des Auftrags.
    ``back=kurs``: zurück zur Lektionsseite."""
    from cstaktik import coaching, course_texts, weekplan

    _own_only(p)
    from urllib.parse import quote

    if lesson and lesson not in course_texts.LESSONS:
        raise HTTPException(404, "Lektion nicht gefunden.")
    with coaching.LOCK:
        state = coaching.load(pipeline.COACHING_FILE)
        slot = state.get("players", {}).get(p)
        if slot is None and lesson and p and any(p in (h.get("players") or {}) for h in _load_hist()):
            slot = state.setdefault("players", {}).setdefault(p, {"focus": None, "done": [], "drills": []})
        if slot and lesson and lesson != (slot.get("focus") or {}).get("lesson"):
            coaching.drill_done(slot, lesson)  # Übung einer anderen Lektion: zählt nur für diese
            coaching.save(state, pipeline.COACHING_FILE)
            slot = None
        if slot and slot.get("focus"):
            coaching.drill_done(slot, slot["focus"]["lesson"])
            # dieselbe Übung im Wochenplan abhaken, damit sie nicht doppelt gezählt wird
            key = weekplan.week_key(weekplan.local_today())
            plan = slot.get("weeks", {}).get(key)
            if plan:
                open_ = next((t["id"] for t in plan["tasks"] if t["id"].startswith("routine") and t["id"] not in plan["done"]),
                             None)
                if open_:
                    weekplan.toggle(slot, key, open_)
            coaching.save(state, pipeline.COACHING_FILE)
    if back == "kurs" and lesson:
        return RedirectResponse(f"/kurs/{lesson}?p={quote(p)}&ok=1#ueben", status_code=303)
    return RedirectResponse(f"/training?p={quote(p)}#vorbereitung", status_code=303)


def _clip_px(c: dict, r) -> dict:
    """Szenen-Clip (Weltkoordinaten) für die Seite: Radar-Pixel, Ausschnitt um dich und deinen Killer."""
    cfg = load_rules_config().get("report") or {}
    px = lambda x, y: [round(v, 1) for v in r.to_px(x, y)]  # noqa: E731
    frames = [[t, [[i, *px(x, y)] for i, x, y in pts]] for t, pts in c["frames"]]
    nades = [[a, b, k, *px(x, y), round((cfg.get("smoke_draw_radius_units", 140) if k == "smoke" else
                                          cfg.get("molotov_draw_radius_units", 110)) / r.scale, 1), th]
             for a, b, k, x, y, th in c["nades"]]
    focus = {0}
    for t, a, v in c["kills"]:
        if v == 0 and a is not None:
            focus.add(a)  # wer dich erwischt hat, gehört ins Bild
        if a == 0 and -1.0 <= t <= 1.0:
            focus.add(v)  # bei einem Highlight: dein Opfer
    pts = [(q[1], q[2]) for _, ps in frames for q in ps if q[0] in focus]
    xs, ys = [q[0] for q in pts], [q[1] for q in pts]
    size = min(1024, max(max(xs) - min(xs), max(ys) - min(ys)) + 200, 1024)
    size = max(size, 380)
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    vb = [round(min(max(cx - size / 2, 0), 1024 - size)), round(min(max(cy - size / 2, 0), 1024 - size)), round(size)]
    return {"ids": c["ids"], "frames": frames, "kills": c["kills"], "nades": nades, "vb": vb, "dec": c.get("dec")}


def _scene_maps(scenes: list[dict], clips: bool = False) -> dict[str, str]:
    """Lagebilder der Szenen auf das Radarbild der Map umrechnen (Pixel, Ausschnitt). Rückgabe: Map -> Bild."""
    from cstaktik.model import MatchData
    from cstaktik.report.radar import build_radar

    radars, imgs = {}, {}
    for sc in scenes:
        fr, m = sc.get("frame"), sc.get("map")
        if not fr or not m:
            continue
        if m not in radars:
            radars[m] = build_radar(MatchData(map_name=m, tickrate=64, tickrate_source="-", players=[], rounds=[]))
            if radars[m].image_data_uri:
                imgs[m] = radars[m].image_data_uri
        r = radars[m]
        if m not in imgs:
            continue
        px = lambda p: [round(v, 1) for v in r.to_px(p[0], p[1])]  # noqa: E731
        view = {"me": px(fr["me"]), "mates": [px(q) + [q[2]] for q in fr.get("mates", [])],
                "foes": [px(q) for q in fr.get("foes", [])], "spotted": fr.get("spotted")}
        if fr.get("killer"):
            view["killer"], view["dead"], view["kplace"] = px(fr["killer"]), px(fr["dead"]), fr.get("kplace")
        # Ausschnitt: du, sichtbare Gegner und der nächste Mitspieler (weit entfernte sind am Rand/außerhalb).
        # Der Killer bestimmt den Ausschnitt erst nach der Antwort (``vb_rev``), sonst verrät der Rahmen die Richtung.
        near = sorted(view["mates"], key=lambda q: (q[0] - view["me"][0]) ** 2 + (q[1] - view["me"][1]) ** 2)[:1]
        pts = [view["me"]] + [q[:2] for q in near] + view["foes"]

        def box(pts):
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            size = min(1024, max(max(max(xs) - min(xs), max(ys) - min(ys)) + 240, 420))
            cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
            return [round(min(max(cx - size / 2, 0), 1024 - size)), round(min(max(cy - size / 2, 0), 1024 - size)),
                    round(size)]

        view["vb"] = box(pts)
        view["vb_rev"] = box(pts + [view["killer"], view["dead"]]) if "killer" in view else view["vb"]
        sc["view"] = view
        if clips and sc.get("clip"):
            sc["clipv"] = _clip_px(sc["clip"], r)
    return imgs


_INFO_RE = re.compile(r"^Info: (?P<now>.*?(?:sichtbar|Radar)\.)(?: (?P<after>.*))?$")


def _quiz_scene(sc: dict) -> dict:
    """Eine Szene fürs Situations-Training, ohne Spoiler vor der Antwort:
    - ``lage_info``: nur, was man im Moment wissen konnte (Gegner auf dem Radar); wer später tötete und ab wann er
      sichtbar war, steht in ``reveal_info`` und erscheint erst nach der Antwort.
    - ``uhr``: Spieluhr wie in CS (Rundenzeit herunter, nach dem Plant Bombentimer).
    - ``did``: was der Spieler getan hat, in denselben Worten wie die Optionen, mit Hinweis, wenn Laufen und
      Wertung auseinanderliegen (losgegangen, aber nicht näher an den Gegner = "Position gehalten")."""
    from cstaktik.callouts import clock

    snap = sc.get("snap") or {}
    m = _INFO_RE.match(sc.get("info") or "")
    sc["lage_info"] = m.group("now") if m else None
    sc["reveal_info"] = (m.group("after") if m else None) or None
    if snap.get("planted"):
        left = snap.get("time_left")
        sc["uhr"] = f"Bombe liegt, noch 0:{int(left):02d}" if left is not None else "Bombe liegt"
    elif snap.get("secs") is not None:
        sc["uhr"] = f"Uhr {clock(snap['secs'])}, Bombe nicht gelegt"
    act, kind = sc.get("aktion"), snap.get("kind")
    label = {"gehalten": "Position halten", "zurückgezogen": "Zurückziehen", "Richtung Gegner": "Richtung Gegner gehen"}
    sc["did"] = label.get(act)
    if act == "gehalten" and kind == "bewegt":
        sc["did_note"] = ("Du bist losgegangen, aber in den 5 Sekunden danach weder näher an den Gegner noch weiter "
                          "weg. Das zählt hier als Position halten.")
    elif act == "Richtung Gegner" and kind == "gehalten":
        sc["did_note"] = "Du standest, bist dann aber auf den Gegner zugegangen."
    return sc


@app.get("/training/situationen", response_class=HTMLResponse)
def quiz_page(p: str = "") -> str:
    """Entscheidungs-Training mit eigenen Situationen aus allen Matches, zuerst zum laufenden Auftrag."""
    import json as _json

    from cstaktik.coach_voice import LESSONS

    hist = _load_hist()
    players = _players_state()
    names = _names(hist)
    sid = _default_sid(players, names, p)
    f = (players.get(sid) or {}).get("focus")
    scenes = [sc for sc in _all_scenes(hist) if sid is None or sc.get("sid") == sid]
    lesson = f["lesson"] if f else None
    pick = [sc for sc in scenes if sc["lesson"] == lesson] if lesson else []
    if len(pick) < 6:  # auffüllen mit den teuersten anderen Szenen
        rest = sorted((sc for sc in scenes if sc not in pick), key=lambda sc: -(sc.get("cost") or 0))
        pick += rest[: 12 - len(pick)]
    # Szenen mit Pro-Vergleich zuerst (Reihenfolge sonst wie gewählt); ohne Vergleich gibt es die Regel des Coaches
    pick = sorted(pick[:40], key=lambda sc: not sc.get("pro_rates"))
    pick = [_quiz_scene(dict(sc)) for sc in pick]  # Kopien: der Verlauf ist gecacht und wird nicht verändert
    radars = _scene_maps(pick)  # die Seite wählt daraus 12 (falsch beantwortete und neue zuerst)
    data = _json.dumps([{**sc, "lesson_title": LESSONS.get(sc["lesson"], ("?",))[0]} for sc in pick],
                       ensure_ascii=False).replace("</", "<\\/")
    tabs = [{"sid": s, "name": names.get(s, s), "on": s == sid} for s, v in players.items() if v.get("focus") and s in _mine([s])]
    from cstaktik import coaching, weekplan

    week = weekplan.week_key(weekplan.local_today())
    plan = ((coaching.load(pipeline.COACHING_FILE).get("players", {}).get(sid) or {}).get("weeks") or {}).get(week)
    quiz_open = bool(plan) and any(t["id"] == "quiz" for t in plan["tasks"]) and "quiz" not in plan["done"]
    return _env.get_template("quiz.html").render(nav_active="training", title=LESSONS.get(lesson, ("?",))[0] if lesson else None,
                                                 n=min(12, len(pick)), data_json=data, tabs=tabs, who=names.get(sid),
                                                 own=bool(_me()) and sid == _me(),
                                                 sid=sid, week=week, quiz_open=quiz_open, radars=radars)


_CACHE: dict[str, tuple] = {}


def _dir_cached(name: str, folder: Path, loader) -> list[dict]:
    """Ordner-Inhalt nur neu laden, wenn sich Dateien geändert haben (Name, Größe, Änderungszeit).
    Die Seiten lesen die Daten nur; wer sie ändert, speichert sie und macht den Cache so ungültig."""
    if not folder.exists():
        return []
    key = (str(folder), tuple(sorted((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in folder.glob("*.json"))))
    hit = _CACHE.get(name)
    if hit is None or hit[0] != key:
        hit = (key, loader(folder))
        _CACHE[name] = hit
    return hit[1]


def _load_hist() -> list[dict]:
    from cstaktik import history

    return [h for h in _dir_cached("hist", pipeline.HISTORY_DIR, history.load_all) if _visible(h)]


def _report_visible(file: str) -> bool:
    """Report gehört zu einem Match, das der Nutzer sehen darf (Report ohne Verlaufs-Eintrag: nicht)."""
    from cstaktik import history

    hist = _dir_cached("hist", pipeline.HISTORY_DIR, history.load_all)
    return any(h.get("report_file") == file and _visible(h) for h in hist)


def _load_pro() -> list[dict]:
    from cstaktik import pro

    return _dir_cached("pro", pipeline.PRO_DIR, pro.load_all)


def _names(hist: list[dict]) -> dict[str, str]:
    return {s: pp["name"] for h in hist for s, pp in h.get("players", {}).items()}


def _player_maps(hist: list[dict], sid: str | None) -> list[str]:
    """Maps des Spielers, zuletzt gespielte zuerst."""
    played = [h.get("map") for h in reversed(hist) if h.get("map") and (sid is None or sid in h.get("players", {}))]
    return list(dict.fromkeys(played))


def _plan_ctx(hist: list[dict], pro_all: list[dict], sid: str, focus: dict) -> dict:
    from cstaktik import lineups, mapbook
    from cstaktik.curriculum import TEACH

    cfg = load_rules_config()["mapbook"]
    maps = _player_maps(hist, sid)
    m = maps[0] if maps else None
    spot = lineup = None
    positions, pos_lineups = [], []
    want = {"utility": "flash", "no_shot_far": "smoke", "no_shot_close": "flash"}.get(focus["lesson"])
    if m:
        book = mapbook.build(hist, pro_all, m, sid, cfg)
        spot = mapbook.worst_spot(book)
        # eigene Standard-Spots: je Seite die 2 häufigsten mit genug Runden; Pro-Lineups von genau dort
        for side, sd in book["sides"].items():
            for row in sorted(sd["spots"], key=lambda r: -r["n"])[:2]:
                positions.append({"side": side, "place": row["place"], "n": row["n"]})
                pos_lineups += row.get("lineups") or []
        pos_lineups.sort(key=lambda l: (l["kind"] != want if want else False, -l["n"]))
        cands = (spot or {}).get("lineups") or []
        if not cands:
            side = (spot or {}).get("side")
            allx = lineups.build(pro_all, m)
            cands = [l for l in allx if side is None or l["side"] == side] or allx
        # passend zum Auftrag: Utility-Auftrag -> Flash, lange Linien -> Smoke
        cands = sorted(cands, key=lambda l: l["kind"] != want) if want else cands
        lineup = cands[0] if cands else None
    scenes = sum(1 for sc in _all_scenes(hist) if sc.get("sid") == sid)
    tactic = None
    if m:  # Taktik-Hausaufgabe: nur eine echte Pro-Empfehlung (ab 50 % Siegquote, mindestens 3 Runden)
        from cstaktik import playbook

        own = [{"map": h.get("map"), "plays": h.get("plays"), "ct_plays": h.get("ct_plays")} for h in hist]
        plan = playbook.gameplan(pro_all, own, m, load_rules_config().get("playbook"))
        tp = (plan or {}).get("t_pro")
        tactic = tp if tp and tp.get("why") == "best" else None
    t = TEACH[focus["lesson"]]
    return {"sid": sid, "lesson": focus["lesson"], "routine": t["routine"], "map": m,
            "map_label": m.removeprefix("de_").capitalize() if m else None, "spot": spot, "lineup": lineup,
            "scenes": scenes, "tactic": tactic, "positions": positions, "pos_lineups": pos_lineups,
            "fault": t.get("fault"), "in_game": t.get("in_game")}


@app.get("/training", response_class=HTMLResponse)
def training_page(p: str = "") -> str:
    """Trainings-Zentrale: Wochenplan je Spieler, Map-Buch, Lineups, Situationen."""
    from cstaktik import coaching, weekplan
    from cstaktik.coach_voice import LESSONS
    from cstaktik.curriculum import TEACH

    hist = _load_hist()
    names = _names(hist)
    state = coaching.load(pipeline.COACHING_FILE)
    players = state.get("players", {})
    sid = _default_sid(players, names, p)
    slot = players.get(sid) or {}
    focus = slot.get("focus")
    plan = chk = key = None
    past = []
    if sid and focus:
        key, plan, changed = weekplan.ensure(slot, _plan_ctx(hist, _load_pro(), sid, focus))
        changed |= weekplan.tactic_progress(key, plan, hist, load_rules_config().get("playbook"), sid)
        if changed:  # nur den Wochenplan dieses Spielers in den aktuellen Stand schreiben
            with coaching.LOCK:
                cur = coaching.load(pipeline.COACHING_FILE)
                cur.setdefault("players", {}).setdefault(sid, slot)["weeks"] = slot.get("weeks", {})
                coaching.save(cur, pipeline.COACHING_FILE)
        chk = weekplan.check(key, plan, hist, sid, focus,
                             min_rounds=load_rules_config()["goals"].get("min_master_rounds", 40))
        for k in sorted(slot.get("weeks", {}), reverse=True):
            if k != key:
                past.append(weekplan.check(k, slot["weeks"][k], hist, sid, None)
                            | {"title": LESSONS.get(slot["weeks"][k]["lesson"], ("?",))[0]})
    tabs = [{"sid": s, "name": names.get(s, s), "on": s == sid} for s, v in players.items() if v.get("focus") and s in _mine([s])]
    # Vor dem Match (10 Minuten): Aufwärm-Übung zum Fokus und die Kabine je Map
    prep = next((a for a in _auftrag(hist) if a["sid"] == sid), None)
    played = [h.get("map") for h in reversed(hist) if h.get("map")]
    briefing_maps = list(dict.fromkeys(played + ["de_mirage", "de_dust2", "de_inferno"]))
    return _env.get_template("training.html").render(
        prep=prep, briefing_maps=briefing_maps, n_history=len(hist),
        nav_active="training", tabs=tabs, sid=sid, who=names.get(sid), plan=plan, week=key, chk=chk, past=past[:4],
        title=LESSONS.get(focus["lesson"], ("?",))[0] if focus else None, maps=_player_maps(hist, sid) or ["de_mirage"],
        fault=(TEACH.get(focus["lesson"]) or {}).get("fault") if focus else None,
        pro_maps=sorted({d.get("map") for d in _load_pro() if d.get("map")}), hub=_map_hub(hist, sid),
        tiles=_home_tiles(hist, sid, _home_coach(hist, sid, [_last_view(h) for h in reversed(hist)
                                                                 if _is_new(h, _seen(_USER.get()))]) if sid else None,
                          _course_overview(hist, sid) if sid else None, tabs))


def _map_hub(hist: list[dict], sid: str | None) -> list[dict]:
    """Je Map alle Werkzeuge an einem Ort: eigene Matches, Pro-Demos, Links zu Kabine, Map-Buch, Playbook, Lineups.
    Reihenfolge: eure meistgespielten Maps zuerst, dann Maps nur mit Pro-Demos."""
    from collections import Counter

    own = Counter(h.get("map") for h in hist if h.get("map") and (not sid or sid in h.get("players", {})))
    pro = Counter(d.get("map") for d in _load_pro() if d.get("map"))
    maps = sorted(set(own) | set(pro), key=lambda m: (-own[m], -pro[m], m))
    return [{"map": m, "label": m.removeprefix("de_").capitalize(), "own": own[m], "pro": pro[m],
             "won": sum(1 for h in hist if h.get("map") == m and (h.get("won") or 0) > (h.get("lost") or 0)
                        and (not sid or sid in h.get("players", {})))} for m in maps]


@app.post("/training/plan")
def plan_toggle(p: str = "", task: str = "", week: str = "", done: int = 0, back: str = "") -> RedirectResponse:
    """Aufgabe abhaken/Haken entfernen. ``done=1``: nur abhaken (automatisch, z. B. Quiz), nie den Haken entfernen.
    ``back=home``: danach zurück zur Startseite."""
    from cstaktik import coaching, weekplan

    _own_only(p)

    with coaching.LOCK:
        state = coaching.load(pipeline.COACHING_FILE)
        slot = state.get("players", {}).get(p)
        if slot and done and task in ((slot.get("weeks", {}).get(week) or {}).get("done") or {}):
            slot = None  # schon erledigt (z. B. in einem anderen Tab): nichts umschalten
        if slot:
            now = weekplan.toggle(slot, week, task)
            if task.startswith("routine") and slot.get("focus") and now is not None:
                if now:
                    coaching.drill_done(slot, slot["focus"]["lesson"])
                else:
                    coaching.drill_undo(slot, slot["focus"]["lesson"])
            if now is not None:
                coaching.save(state, pipeline.COACHING_FILE)
    if back == "home":
        return RedirectResponse("/", status_code=303)
    return RedirectResponse(f"/training?p={p}#plan", status_code=303)


@app.get("/mapbook/{map_name}", response_class=HTMLResponse)
def mapbook_page(map_name: str, p: str = "") -> str:
    from cstaktik import mapbook

    if not re.fullmatch(r"[a-z0-9_]+", map_name):
        raise HTTPException(400, "Ungültiger Mapname.")
    hist = _load_hist()
    names = _names(hist)
    focus_ids = sorted({s for h in hist if h.get("map") == map_name for t in h.get("timeline", []) for s in [t["sid"]]},
                       key=lambda s: names.get(s, s))
    pref = _default_sid(_players_state(), names, p)
    sid = _me() or (p if p in focus_ids else pref if pref in focus_ids else (focus_ids[0] if focus_ids else None))
    book = mapbook.build(hist, _load_pro(), map_name, sid, load_rules_config()["mapbook"]) \
        if sid else None
    tabs = [{"sid": s, "name": names.get(s, s), "on": s == sid} for s in _mine(focus_ids)]
    img = None
    if book:  # Schusslinien aufs Radarbild umrechnen
        radar = _page_radar(map_name, [q for sd in book["sides"].values() for l in sd["lines"]
                                       for q in ((l[0], l[1]), (l[2], l[3]))])
        img = radar.image_data_uri
        if img or radar.note:
            for sd in book["sides"].values():
                sd["px"] = [[*radar.to_px(l[0], l[1]), *radar.to_px(l[2], l[3]), l[4] if len(l) > 4 else None]
                            for l in sd["lines"]]
                if sd["px"]:  # auf den Bereich der Linien zoomen (am Handy sonst zu klein)
                    xs = [v for l in sd["px"] for v in (l[0], l[2])]
                    ys = [v for l in sd["px"] for v in (l[1], l[3])]
                    size = max(max(xs) - min(xs), max(ys) - min(ys)) + 220
                    size = min(1024, max(size, 380))
                    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
                    x0 = min(max(cx - size / 2, 0), 1024 - size)
                    y0 = min(max(cy - size / 2, 0), 1024 - size)
                    sd["vb"] = f"{x0:.0f} {y0:.0f} {size:.0f} {size:.0f}"
                    sd["sw"] = round(size / 340, 2)
    return _env.get_template("mapbook.html").render(img=img,nav_active="training", book=book, cfg=load_rules_config()["mapbook"], tabs=tabs, sid=sid,
                                                    who=names.get(sid), map_name=map_name,
                                                    label=map_name.removeprefix("de_").capitalize())


_MAP_TRIED: set[str] = set()


def _page_radar(map_name: str, points: list | None = None):
    """Radar für Playbook, Lineups und Map-Buch. Fehlt das Radarbild (Pro-Demo ohne eigenes Match dieser Map), wird
    es einmal je Map nachgeladen. Klappt das nicht: Kalibrierung aus den Punkten der Seite (Welt x/y), kein Bild.
    Dann zeigt die Seite die Wege auf neutralem Grund mit dem Hinweis "Keine Karte für diese Map"."""
    from cstaktik import maps
    from cstaktik.model import MatchData
    from cstaktik.report import radar as rmod

    mk = lambda: rmod.build_radar(MatchData(map_name=map_name, tickrate=64, tickrate_source="-", players=[], rounds=[]))  # noqa: E731
    r = mk()
    if r.image_data_uri is None and map_name not in _MAP_TRIED:
        _MAP_TRIED.add(map_name)
        if maps.ensure_map(map_name, rmod.LOCAL_MAPS_DIR, timeout=8) is None:
            r = mk()
    if r.image_data_uri is None and points:
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        pad = 200.0
        span = max(max(xs) - min(xs), max(ys) - min(ys)) + 2 * pad
        r = rmod.Radar(1024, None, "Keine Karte für diese Map", min(xs) - pad - (span - 2 * pad - (max(xs) - min(xs))) / 2,
                       max(ys) + pad + (span - 2 * pad - (max(ys) - min(ys))) / 2, span / 1024)
    return r


@app.get("/playbook", response_class=HTMLResponse)
def playbook_index() -> RedirectResponse:
    maps = sorted({d.get("map") for d in _load_pro() if d.get("map")})
    return RedirectResponse(f"/playbook/{maps[0] if maps else 'de_mirage'}", status_code=303)


@app.get("/playbook/{map_name}", response_class=HTMLResponse)
def playbook_page(map_name: str, who: str = "", side: str = "") -> str:
    """T-Taktiken aus den Pro-Demos dieser Map: Laufwege, Granaten, Plant, abspielbar auf dem Radar."""
    import json as _json

    from cstaktik import playbook

    if not re.fullmatch(r"[a-z0-9_]+", map_name):
        raise HTTPException(400, "Ungültiger Mapname.")
    pro, cfg = _load_pro(), load_rules_config().get("playbook")
    own = [{"map": h.get("map"), "plays": h.get("plays"), "ct_plays": h.get("ct_plays"),
            "source_file": f"{(h.get('analyzed_at') or '')[8:10]}.{(h.get('analyzed_at') or '')[5:7]}."}
           for h in _load_hist() if h.get("plays") or h.get("ct_plays")]
    if who not in ("ihr", "pro"):  # ohne Wahl: Pros, außer es gibt für diese Map keine Pro-Demo, aber eigene Runden
        has_pro = any(d.get("map") == map_name for d in pro)
        has_own = any(d.get("map") == map_name for d in own)
        who = "ihr" if has_own and not has_pro else "pro"
    book = playbook.build(own if who == "ihr" else pro, map_name, cfg)
    mix = {"pro": playbook.style_mix(pro, map_name, cfg), "ihr": playbook.style_mix(own, map_name, cfg)}
    mix["text"] = playbook.compare(mix["ihr"], mix["pro"])
    from cstaktik import callouts
    from cstaktik import lineups as lu

    # Granaten-Set und Rollen mit Lineups verknüpfen: gleiche Art, Seite und Landeort, häufigster Wurf zuerst
    lines = lu.build(pro, map_name)
    src_pts = [q for d in (own if who == "ihr" else pro) if d.get("map") == map_name
               for key in ("plays", "ct_plays") for p in d.get(key) or []
               for q in ([v for pts in (p.get("paths") or {}).values() for v in pts] + [v[:2] for v in (p.get("pos") or {}).values()])]
    radar = _page_radar(map_name, src_pts)
    img = radar.image_data_uri

    def draw(ex: dict) -> dict | None:
        """Eine Runde fürs Radar: Laufwege, Granaten, Plant, Schlüsselmomente, Rollen, Ausschnitt."""
        px = lambda x, y: [round(v, 1) for v in radar.to_px(x, y)]  # noqa: E731
        paths = [[px(*q) for q in pts] for pts in (ex.get("paths") or {}).values()]
        nades = [{"kind": n["kind"], "t": n["t"], "to": n.get("to"),
                  "a": px(*(n["p"][:2] if n.get("p") else (n["fx"], n["fy"]))), "b": px(n["tx"], n["ty"])}
                 for n in playbook.drawn_nades(ex)]
        plant = px(*ex["plant"]) if ex.get("plant") else None
        pts = [q for p in paths for q in p] + [q for n in nades for q in (n["a"], n["b"])] + ([plant] if plant else [])
        if not pts:
            return None
        xs, ys = [q[0] for q in pts], [q[1] for q in pts]
        size = min(1024, max(max(xs) - min(xs), max(ys) - min(ys)) + 120)
        cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
        x0, y0 = min(max(cx - size / 2, 0), 1024 - size), min(max(cy - size / 2, 0), 1024 - size)
        sids = list(ex.get("paths") or {})
        evs = playbook.events(ex)
        for ev in evs:  # T-Tod: Punkt am Ende seines Laufwegs (Laufwege enden mit dem Tod)
            for it in ev["items"]:
                if it["kind"] == "death" and it.get("sid") in sids:
                    it["p"] = paths[sids.index(it["sid"])][-1]
        return {"paths": paths, "nades": nades, "plant": plant, "step": playbook.PATH_STEP_S, "events": evs,
                "plant_t": ex.get("plant_t"), "vb": [round(x0), round(y0), round(size)], "sw": round(size / 400, 2),
                "r": ex["r"], "demo": ex.get("demo"), "won": ex["won"],
                "via": [callouts.place(v) for v in ex.get("via_all") or []], "roles": playbook.roles(ex, lines)}

    for tac in book["tactics"]:  # bis zu 8 Runden je Taktik zum Durchblättern, die Beispielrunde zuerst
        tac["draws"] = [d for d in (draw(r) for r in tac["rounds"][:8]) if d]
    if side not in ("t", "ct"):  # ohne Wahl: T, außer es gibt nur CT-Runden (z. B. ihr habt nur CT gespielt)
        src = own if who == "ihr" else pro
        has_t = any(d.get("map") == map_name and d.get("plays") for d in src)
        has_ct = any(d.get("map") == map_name and d.get("ct_plays") for d in src)
        side = "ct" if has_ct and not has_t else "t"
    def link(items: list[dict], sd: str) -> None:
        for c in items:
            hit = next((x for x in lines if x["side"] == sd and x["kind"] == c["kind"] and x.get("to") == c.get("to")), None)
            c["lineup"] = hit["id"] if hit else None

    for tac in book["tactics"]:
        link(tac["common"], "t")
    ct = None
    if side == "ct":  # Aufstellungen: Bombsite-Mitten aus allen Plants dieser Map (Pros und eure)
        ct = playbook.ct_build(own if who == "ihr" else pro, map_name, playbook.site_centers(pro + own, map_name), cfg)
        units = (cfg or {}).get("zone_units", playbook.CT_DEFAULTS["zone_units"])
        for st in ct["setups"]:
            st["draws"] = []
            for r in st["rounds"][:8]:
                pts = [radar.to_px(v[0], v[1]) + (r["zones"][sid], v[2]) for sid, v in r["pos"].items()]
                nades = [{"kind": n["kind"], "to": n.get("to"), "t": n["t"],
                          "a": radar.to_px(*(n["p"][:2] if n.get("p") else (n["fx"], n["fy"]))),
                          "b": radar.to_px(n["tx"], n["ty"])} for n in r["nades"] if n["kind"] != "he"]
                st["draws"].append({"pts": pts, "nades": nades, "r": r["r"], "won": r["won"], "demo": r.get("demo"),
                                    "plant": radar.to_px(*r["plant"]) if r.get("plant") else None,
                                    "plant_site": r.get("plant_site")})
        for st in ct["setups"]:
            link(st["util"], "ct")
        ct["zones_px"] = {k: [*radar.to_px(*v), units / radar.scale] for k, v in ct["centers"].items()}
    maps = sorted({d.get("map") for d in pro + own if d.get("map")} | {map_name})
    data = _json.dumps({t["id"]: t.get("draws") for t in book["tactics"]} if side == "t" else
                       {"zones": ct["zones_px"], **{st["id"]: st["draws"] for st in ct["setups"]}},
                       ensure_ascii=False).replace("</", "<\\/")
    return _env.get_template("playbook.html").render(nav_active="training", book=book, img=img, maps=maps, no_map=not img,
                                                     map_name=map_name, data=data, who=who, mix=mix, side=side, ct=ct,
                                                     label=map_name.removeprefix("de_").capitalize())


@app.get("/lineups/{map_name}", response_class=HTMLResponse)
def lineups_page(map_name: str, side: str = "", kind: str = "", l: str = "", p: str = "") -> str:
    """Lineups einer Map: je Seite die meistgeworfenen zuerst, der Rest nach Landeort eingeklappt."""
    from cstaktik import lineups

    if not re.fullmatch(r"[a-z0-9_]+", map_name):
        raise HTTPException(400, "Ungültiger Mapname.")
    allx = lineups.build(_load_pro(), map_name)
    sel = [x for x in allx if (not side or x["side"] == side) and (not kind or x["kind"] == kind)]
    sides = lineups.organize(sel)
    flat = [x for sd in sides for x in sd["core"] + [y for g in sd["groups"] for y in g["rows"]]]
    # Link auf einen zusammengelegten Wurf (anderer Seite oder älterer Link): auf den gezeigten umlenken
    l = next((x["id"] for x in flat if l and (x["id"] == l or l in x["alt_ids"])), "")
    radar = _page_radar(map_name, [q for x in flat for q in ((x["x"], x["y"]), (x["tx"], x["ty"]))])
    for x in flat:
        x["px"], x["py"] = radar.to_px(x["x"], x["y"])
        x["tpx"], x["tpy"] = radar.to_px(x["tx"], x["ty"])
        lo_x, hi_x = min(x["px"], x["tpx"]), max(x["px"], x["tpx"])
        lo_y, hi_y = min(x["py"], x["tpy"]), max(x["py"], x["tpy"])
        size = max(max(hi_x - lo_x, hi_y - lo_y) + 200, 320)
        cx, cy = (lo_x + hi_x) / 2, (lo_y + hi_y) / 2
        h = max(size * .7, hi_y - lo_y + 200)  # flacher als quadratisch: am Handy weniger Scrollen
        x["vb"] = f"{cx - size / 2:.0f} {cy - h / 2:.0f} {size:.0f} {h:.0f}"
        x["sw"] = round(size / 300, 2)  # Strichstärke und Schrift passend zum Ausschnitt
        # Beschriftung innen halten: Text links vom Punkt, wenn er rechts im Ausschnitt liegt
        x["fanchor"] = "end" if x["px"] > cx else "start"
        x["tanchor"] = "end" if x["tpx"] > cx else "start"
    for sd in sides:
        for g in sd["groups"]:
            g["open"] = any(x["id"] == l for x in g["rows"])
    return _env.get_template("lineups.html").render(
        nav_active="training", sides=sides, img=radar.image_data_uri, map_name=map_name,
        label=map_name.removeprefix("de_").capitalize(), side=side, kind=kind, sel=l, total=len(lineups.dedupe(allx)),
        n_shown=len(flat), kinds=lineups.KIND_DE, sid=re.sub(r"[^0-9]", "", p),
        n_demos=sum(1 for d in _load_pro() if d.get("map") == map_name))


def _baustellen(hist: list[dict]) -> list[dict]:
    """Je Fokus-Spieler die größte Coach-Lektion im Verlauf, mit Trend und schlechtester Map."""
    from cstaktik.report.progress import _lessons

    out = []
    names = {}
    for h in hist:
        for sid, p in h.get("players", {}).items():
            names[sid] = p["name"]
    for sid, name in names.items():
        ls = _lessons(hist, sid)
        if not ls:
            continue
        top = ls[0]
        have = [r for r in top["rates"] if r is not None]
        worst = max(top["by_map"].items(), key=lambda kv: kv[1]["rate"], default=(None, None))[0]
        out.append({"name": name, "title": top["title"], "state": top["trend"]["state"],
                    "now": str(round(have[-1], 1)).replace(".", ",") if have else "0",
                    "worst_map": worst.removeprefix("de_").capitalize() if worst and len(top["by_map"]) > 1 else None})
    return out


@app.get("/briefing/{map_name}", response_class=HTMLResponse)
def briefing_page(map_name: str) -> str:
    from cstaktik import briefing, goals

    if not re.fullmatch(r"[a-z0-9_]+", map_name):
        raise HTTPException(400, "Ungültiger Mapname.")
    hist = _load_hist()

    from cstaktik import playbook

    pro = _load_pro()
    b = briefing.build(map_name, hist, goals.load(pipeline.GOALS_FILE), pro=pro)
    own = [{"map": h.get("map"), "plays": h.get("plays"), "ct_plays": h.get("ct_plays")} for h in hist]
    cfg = load_rules_config().get("playbook")
    # Empfehlung und "Stärke" erst ab KABINE_MIN Runden: 2 von 4 ist keine Stärke
    plan = playbook.gameplan(pro, own, map_name, cfg, min_n=KABINE_MIN)
    if plan:
        if plan.get("t_own") and plan["t_own"]["won_pct"] <= 50:
            plan["t_own"] = None
        plan["pro_demos"] = sum(1 for d in pro if d.get("map") == map_name)
        if not any(v for k, v in plan.items() if k != "pro_demos"):
            plan = None
    has_own = bool(b["matches"])
    # Gewohnheiten über alle Maps (Kauf, nach dem Plant): nur wenn klar schlechter als Pros. Dieselbe Pro-Basis wie
    # unter Fortschritt > Details (alle Pro-Demos, alle Maps). Ohne eigenes Match auf dieser Map: keine Tipps von
    # anderen Maps, stattdessen ehrlich "noch keine Daten".
    habits = []
    if has_own:
        for side in ("t", "ct"):
            key = playbook.SIDE_KEYS[side][0]
            demos = sum(1 for d in pro if d.get(key))
            pb, pp, pf = playbook.buy_mix(pro, cfg, side), playbook.postplant_mix(pro, side), playbook.firstblood_mix(pro, side)
            for text, n_pro in ((playbook.buy_reading(playbook.buy_mix(own, cfg, side), pb, side=side), pb["total"]),
                                (playbook.postplant_reading(playbook.postplant_mix(own, side), pp, side=side), pp["total"]),
                                (playbook.firstblood_reading(playbook.firstblood_mix(own, side), pf, side), pf["total"])):
                if text:
                    habits.append({"text": text, "basis": f"Eure {side.upper()}-Runden auf allen Maps. Pros: {n_pro} "
                                                          f"{side.upper()}-Runden aus {demos} Demo{'s' if demos != 1 else ''}."})
    if habits:
        plan = {**(plan or {}), "habits": habits}
    kab = _kabine(hist, map_name)
    if kab and not has_own:
        for pl in kab["players"]:
            pl["mind"] = []  # Hinweise aus anderen Maps gehören nicht in die Kabine dieser Map
    from cstaktik import coach_story, course_texts, drills, duo

    sid, _tabs = _course_player(hist, "")
    say = None
    if sid:
        mp = drills.current_plan(sid)
        mate = duo.partner(hist, sid)
        say = coach_story.map_brief(hist, sid, map_name, mp, duo.get_plan(sid, mate) if mate else None,
                                    course_texts.CUEWORDS.get((mp or {}).get("lesson") or ""))
    return _env.get_template("briefing.html").render(nav_active="training", b=b, map_lessons=_map_lessons(hist, map_name), say=say,
                                                     kabine=kab, plan=plan, map_name=map_name, has_own=has_own,
                                                     kabine_min=KABINE_MIN)


KABINE_MIN = 5  # so viele Runden braucht eine Taktik in der Kabine für "Empfehlung" oder "Stärke"


def _kabine(hist: list[dict], map_name: str) -> dict | None:
    """Kabine vor dem Match: Auftrag je Spieler und wo auf dieser Map der Auftrags-Fehler passiert ist."""
    from cstaktik.model import MatchData
    from cstaktik.report.radar import build_radar

    auftr = _auftrag(hist)
    if not auftr:
        return None
    colors = ["#ff9f1c", "#6f9be8"]
    scenes = [sc for sc in _all_scenes(hist) if sc.get("map") == map_name and sc.get("pos")]
    radar = build_radar(MatchData(map_name=map_name, tickrate=64, tickrate_source="-", players=[], rounds=[]))
    img = radar.image_data_uri
    players = []
    pts_all = []
    for i, a in enumerate(auftr):
        mine = [sc for sc in scenes if sc["lesson"] == a["lesson"] and sc.get("sid") == a["sid"]]
        pts = []
        for sc in mine:
            x, y = sc["pos"]
            pts.append({"x": x, "y": y, "round": sc["round"], "report": sc.get("report"), "tick": sc.get("from") or sc["tick"],
                        "place": (sc.get("snap") or {}).get("place")})
        pts_all += pts
        from collections import Counter

        top = Counter(q["place"] for q in pts if q["place"]).most_common(1)
        from cstaktik import mapbook

        ang = {side: mapbook.angles(hist, map_name, a["sid"], side) for side in ("ct", "t")}
        angles = {side: g["killer_top"][:1] for side, g in ang.items()}
        seen_at = {s.upper(): g["seen"]["places"][0] for s, g in ang.items() if g["seen"] and g["seen"]["places"]}
        players.append({**a, "color": colors[i % len(colors)], "points": pts, "mind": _mind(hist, a["sid"]),
                        "top_place": top[0] if top and top[0][1] >= 2 else None,
                        "angles": {s.upper(): v[0] for s, v in angles.items() if v}, "seen_at": seen_at})
    if img:
        for pl in players:
            for q in pl["points"]:
                q["px"], q["py"] = radar.to_px(q["x"], q["y"])
    elif pts_all:  # ohne Radarbild: Punkte in ihrem eigenen Rahmen
        xs, ys = [q["x"] for q in pts_all], [q["y"] for q in pts_all]
        span = max(max(xs) - min(xs), max(ys) - min(ys), 500) * 1.3
        cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
        for pl in players:
            for q in pl["points"]:
                q["px"], q["py"] = 512 + (q["x"] - cx) / span * 1024, 512 - (q["y"] - cy) / span * 1024
    return {"img": img, "players": players, "has_points": bool(pts_all)}


def _mind(hist: list[dict], sid: str) -> list[str]:
    """Für die Kabine: was die Impact-, Tilt- und Clutch-Auswertung über alle Maps für dieses Match mitgibt."""
    from cstaktik import clutch, impact, tilt

    out = []
    im = impact.profile(hist, sid)
    if im and im.get("ctx"):
        sure = [c for c in im["ctx"] if c["enough"] and c["ctx"] != "bomb"]
        if sure and sure[0]["per_match"] <= -0.15:
            w = sure[0]
            out.append(f"{w['label']}: Hier liegst du {w['per_match_s'].lstrip('-')} Runden pro Match unter dem "
                       f"Schnitt. {impact.CTX_TIP[w['ctx']]}")
    t = tilt.summary(hist, sid)
    if t and t["reading"] and "messbar schlechter" in t["reading"]:
        out.append("Nach zwei verlorenen Runden in Folge spielst du messbar schlechter. Dann bewusst eine ruhige "
                   "Standard-Runde zu zweit.")
    c = clutch.summary(hist, sid, _load_pro())
    if c and c["reading"] and "liegen" in c["reading"]:
        out.append("Im Clutch: Zeit nutzen, Gegner einzeln nehmen.")
    return out


def _map_lessons(hist: list[dict], map_name: str) -> list[dict]:
    """Je Spieler die zwei häufigsten Coach-Lektionen auf dieser Map (aus dem Verlauf)."""
    from cstaktik.report.progress import _lessons

    names = {sid: p["name"] for h in hist for sid, p in h.get("players", {}).items()}
    out = []
    focus_titles = {a["title"] for a in _auftrag(hist)}
    for sid, name in names.items():
        if not _mine([sid]):
            continue
        # erst ab 3 Vorkommen und 30 Runden auf der Map: ein einzelner Tod ist keine Baustelle
        ls = [l for l in _lessons(hist, sid) if (l["by_map"].get(map_name) or {}).get("count", 0) >= 3
              and l["by_map"][map_name]["rounds"] >= 30]
        ls = [l for l in ls if l["title"] not in focus_titles]  # Auftrag steht schon oben in der Kabine
        ls.sort(key=lambda l: -l["by_map"][map_name]["rate"])
        out += [{"name": name, "title": l["title"], "drill": l["drill"],
                 "rate": str(l["by_map"][map_name]["rate"]).replace(".", ","),
                 "count": l["by_map"][map_name]["count"], "rounds": l["by_map"][map_name]["rounds"]} for l in ls[:2]]
    return out


def _run_job(job_id: str, target: Path, focus: set[str] | None, is_pro: bool = False) -> None:
    def update(**kw):
        with _jobs_lock:
            _jobs[job_id].update(kw)

    update(status="läuft", stage="Demo vorbereiten", started=time.monotonic())
    try:
        demo = pipeline.prepare_demo(target, remove_source=True)
        cached = pipeline.is_cached(demo)
        estimate = None if cached else pipeline.estimate_seconds(demo.stat().st_size)
        update(cached=cached, estimate=round(estimate, 1) if estimate else None, samples=pipeline.timing_samples())
        if is_pro:
            info = pipeline.run_pro(demo, progress=lambda stage, frac: update(stage=stage, frac=frac))
            label = (info["map"] or "?").removeprefix("de_").capitalize()
            update(status="fertig", stage="Fertig", frac=1.0,
                   message=f"Pro-Demo gespeichert: {label}, {info['rounds']} Runden, {info['nades']} Granaten. "
                           f"{info['reports']} eigene {label}-Reports mit den neuen Pro-Daten aktualisiert.")
        else:
            out = pipeline.run(demo, focus, progress=lambda stage, frac: update(stage=stage, frac=frac))
            update(status="fertig", stage="Fertig", frac=1.0, report=out.name)
    except ValueError as exc:
        update(status="fehler", error=str(exc))
    except Exception as exc:  # noqa: BLE001 - Parser-Fehler verständlich melden
        update(status="fehler", error=f"Demo konnte nicht ausgewertet werden: {type(exc).__name__}: {exc}")


def _run_archive_job(job_id: str, archive: Path, focus: set[str] | None, is_pro: bool = False) -> None:
    """Archiv entpacken, dann jede Demo darin nacheinander auswerten (wie _run_job)."""
    from cstaktik.archive import extract_demos

    def update(**kw):
        with _jobs_lock:
            _jobs[job_id].update(kw)

    update(status="läuft", stage="Archiv entpacken", started=time.monotonic())
    try:
        demos = extract_demos(archive, archive.parent, pipeline.MAX_DEMO_BYTES)
    except ValueError as exc:
        update(status="fehler", error=str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        update(status="fehler", error=f"Archiv konnte nicht entpackt werden: {type(exc).__name__}: {exc}")
        return
    done, failed, links = [], [], []
    for i, demo in enumerate(demos):
        pre = f"Demo {i + 1} von {len(demos)}: " if len(demos) > 1 else ""

        def step(stage, frac, pre=pre, i=i):
            update(stage=pre + stage, frac=(i + frac) / len(demos))

        try:
            demo = pipeline.prepare_demo(demo, remove_source=True)
            if is_pro:
                info = pipeline.run_pro(demo, progress=step)
                done.append(f"{(info['map'] or '?').removeprefix('de_').capitalize()} ({info['rounds']} Runden)")
            else:
                out = pipeline.run(demo, focus, progress=step)
                links.append({"href": f"/reports/{out.name}", "text": demo.name})
                done.append(demo.name)
        except Exception as exc:  # noqa: BLE001 - eine kaputte Demo stoppt die anderen nicht
            failed.append(f"{demo.name}: {exc}")
    if not done:
        update(status="fehler", error="Keine Demo im Archiv auswertbar. " + " | ".join(failed)[:600])
        return
    msg = (f"{len(done)} Pro-Demo{'s' if len(done) != 1 else ''} gespeichert: {', '.join(done)}." if is_pro
           else f"{len(done)} Match{'es' if len(done) != 1 else ''} ausgewertet.")
    if failed:
        msg += f" Nicht auswertbar: {'; '.join(failed)[:400]}"
    update(status="fertig", stage="Fertig", frac=1.0, message=msg, links=links,
           report=links[0]["href"].removeprefix("/reports/") if len(links) == 1 and not failed else None)


@app.post("/analyze")
async def analyze_upload(
    demo: UploadFile = File(...), steamids: str = Form(""), pro: str = Form("")
) -> RedirectResponse:
    from cstaktik.archive import is_archive_name

    filename = demo.filename or ""
    if _USER.get() is not None and not _me() and not pro:
        raise HTTPException(400, "Erst unter Optionen mit Steam verbinden. Der Coach wertet die Matches "
                                 "deines Steam-Accounts aus und zeigt sie nur dir.")
    is_arc = is_archive_name(filename)
    if not pipeline.is_demo_name(filename) and not is_arc:
        raise HTTPException(400, "Nur .dem, .dem.gz, .dem.bz2, .dem.zst, .zip oder .rar.")
    # Pro-Demos getrennt ablegen, damit sie nie als eigenes Match ausgewertet werden
    folder = pipeline.PRO_DEMOS_DIR if pro else pipeline.DEMOS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    low = filename.lower()
    suffix = ((".zip" if low.endswith(".zip") else ".rar") if is_arc else pipeline.packed_suffix(low) or ".dem")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name[: -len(suffix)]).strip("._")[:80] if is_arc else None
    target = folder / f"{name or _safe_name(filename)}{suffix}"
    part = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.part")
    size = 0
    try:
        with part.open("wb") as fh:
            while chunk := await demo.read(1 << 20):
                size += len(chunk)
                if size > pipeline.MAX_DEMO_BYTES:
                    raise HTTPException(413, "Datei zu groß.")
                fh.write(chunk)
        ps = pipeline.packed_suffix(target.name)
        unpacked = target.with_name(target.name[: -len(ps)] + ".dem") if ps else None
        if not is_arc and (target.exists() or (unpacked is not None and unpacked.exists())):
            import filecmp

            from cstaktik.archive import _unique

            # gleicher Name, anderer Inhalt: eigener Name, sonst zeigt der alte Report plötzlich das neue Match.
            # .dem.bz2 wird nach dem Entpacken gelöscht: dann zählt die entpackte .dem daneben.
            same = target.exists() and target.stat().st_size == size and filecmp.cmp(part, target, shallow=False)
            if not same and not target.exists() and unpacked is not None and unpacked.exists():
                # nur die entpackte .dem liegt noch da: gepackten Upload damit vergleichen (Zeit im Thread)
                if await run_in_threadpool(_same_unpacked, part, unpacked, suffix):
                    part.unlink(missing_ok=True)
                    target = unpacked  # dieselbe Demo: vorhandene Datei und denselben Report nutzen
                    same = True
            if not same:
                target = _unique(folder, target.name)
        if part.exists():
            part.replace(target)  # erst die fertige Datei sichtbar machen
    finally:
        part.unlink(missing_ok=True)
    focus = {s.strip() for s in steamids.split(",") if s.strip()} or None
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {
            "owner": _USER.get(),
            "status": "wartet",
            "name": _safe_name(filename),
            "stage": "Wartet",
            "frac": 0.0,
            "started": None,
            "estimate": None,
            "samples": 0,
            "cached": False,
            "report": None,
            "error": None,
        }
    _executor.submit(_run_archive_job if is_arc else _run_job, job_id, target, focus, bool(pro))
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


def _get_job(job_id: str) -> dict:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or not _own_job(job):
            raise HTTPException(404, "Auswertung nicht gefunden. Vielleicht wurde der Server neu gestartet. Reports stehen auf der Startseite.")
        return _job_view(job_id, job)


@app.get("/review", response_class=HTMLResponse)
def review_page(n: int = 5) -> str:
    from cstaktik import review

    hist = _load_hist()
    r = review.build(hist, max(1, min(n, 20)))
    if _me():  # mit Steam verbunden: nur das eigene Profil
        r["players"] = [x for x in r["players"] if x["sid"] == _me()]
        r["say"] = review._say(r["players"], r["n"]) + [x for x in r["say"] if x.startswith("Als Team")]
    return _env.get_template("review.html").render(nav_active="matches", r=r)


def _form_card(hist: list[dict], sid: str | None) -> dict | None:
    """Form auf einen Blick (Rating mit Trend und Verlauf, letzte Ergebnisse), gleiche Rechnung wie die Stats-Seite."""
    if not sid or not hist:
        return None
    from cstaktik import stats_view

    try:
        sv = stats_view.build(hist, sid, "10")
    except Exception:  # noqa: BLE001 - die Seite kommt immer, notfalls ohne Form
        return None
    rt = next((t for t in sv["tiles"] if t["key"] == "rating"), None)
    if not (sv["tot"] and rt):
        return None
    val = {t["key"]: t["value"] for t in sv["tiles"]}
    return {"rating": rt["value"], "cmp": rt["cmp"], "delta": rt["delta"], "spark": rt["spark"], "n": sv["sel_n"],
            "won": sv["won"], "lost": sv["lost"], "res": sv["form"], "adr": val.get("adr"), "kd": val.get("kd")}


def _progress_ctx(p: str) -> dict:
    """Alles für Fortschritt und Fortschritt-Details: Profil, Fokus, Spieler-Tabs."""
    from cstaktik import pro
    from cstaktik.report.progress import profile

    hist = _load_hist()
    names = _names(hist)
    sids = sorted({s for h in hist for s in h.get("players", {})}, key=lambda s: names.get(s, s))
    sid = _default_sid({s: v for s, v in _players_state().items() if s in sids}, names, p) or (sids[0] if sids else None)
    if p in sids and not _me():  # mit Steam verbunden: nur das eigene Profil
        sid = p
    prof = profile(hist, sid, pro.duel_stats(_load_pro())) if sid else None
    if prof:
        prof["pro_duel_demos"] = sum(1 for d in _load_pro() if d.get("duels"))
    if prof:  # Kaufentscheidungen auf T: Team-Wert aus euren Matches gegen die Pros
        from cstaktik import playbook

        cfg = load_rules_config().get("playbook")
        mine, pros = [h for h in hist if sid in h.get("players", {})], _load_pro()
        prof["sides"] = []
        for side in ("t", "ct"):  # je Seite: nach dem Plant (T halten / CT Retake) und Kaufentscheidungen
            own_pp, pro_pp = playbook.postplant_mix(mine, side), playbook.postplant_mix(pros, side)
            own_b, pro_b = playbook.buy_mix(mine, cfg, side), playbook.buy_mix(pros, cfg, side)
            if own_pp["total"] or own_b["total"]:
                own_fb, pro_fb = playbook.firstblood_mix(mine, side), playbook.firstblood_mix(pros, side)
                key = playbook.SIDE_KEYS[side][0]
                prof["sides"].append({
                    "pro_demos": sum(1 for d in pros if d.get(key)),
                    "fb": {"own": own_fb, "pro": pro_fb, "reading": playbook.firstblood_reading(own_fb, pro_fb, side)},
                    "side": side, "pp": {"own": own_pp, "pro": pro_pp,
                                         "reading": playbook.postplant_reading(own_pp, pro_pp, side=side)},
                    "buys": {"own": own_b, "pro": pro_b, "reading": playbook.buy_reading(own_b, pro_b, side=side)}})
        prof["buy_cfg"] = {**playbook.DEFAULTS, **(cfg or {})}
        from cstaktik import levers

        prof["levers"] = levers.build(hist, pros, sid, cfg)
        from cstaktik import clutch

        prof["clutch"] = clutch.summary(hist, sid, pros)
        from cstaktik import impact

        prof["impact"] = impact.profile(hist, sid)
        from cstaktik import tilt

        prof["tilt"] = tilt.summary(hist, sid)
    auftrag = next((x for x in _auftrag(hist) if x["sid"] == sid), None)
    if prof:
        prof["summary"] = _profile_summary(prof, auftrag)
    tabs = [{"sid": s, "name": names.get(s, s), "on": s == sid} for s in _mine(sids)]
    kurs = _course_overview(hist, sid) if sid else None
    return {"p": prof, "a": auftrag, "tabs": tabs, "kurs": kurs}


@app.get("/progress", response_class=HTMLResponse)
def progress_page(p: str = "") -> str:
    """Fortschritt auf einen Blick: Fokus-Verlauf, Impact-Trend, Stärke und Baustelle. Der Rest liegt unter Details."""
    from cstaktik import spielerprofil

    ctx = _progress_ctx(p)
    sw = _strength_weakness(ctx["p"]) if ctx["p"] else {}
    sp = spielerprofil.build(_load_hist(), ctx["p"]["sid"]) if ctx["p"] else None
    form = _form_card(_load_hist(), ctx["p"]["sid"]) if ctx["p"] else None
    return _env.get_template("profil.html").render(nav_active="ich", sw=sw, sp=sp, form=form, **ctx)


@app.get("/progress/details", response_class=HTMLResponse)
def progress_details(p: str = "") -> str:
    """Alle Auswertungen: Impact, Hebel, Duelle, Fehler, T/CT, Tilt, Clutch, Maps, letzte Matches."""
    return _env.get_template("fortschritt_details.html").render(nav_active="ich", **_progress_ctx(p))


_SIDE_GROUPS = (("fb", "rows", ("for", "against"), "Nach dem ersten Kill"),
                ("pp", "rows", ("up", "even", "down"), None),
                ("buys", "buys", ("eco", "force", "full"), "Kauf"))


def _strength_weakness(p: dict) -> dict:
    """Eine Stärke und eine Baustelle, nur aus Werten, die unter Details stehen, und nur bei klarer Datenlage:
    Impact nach Lage ab 10 Fällen und ±0,15 Runden pro Match, Seiten-Werte mit denselben Mindestzahlen wie die
    Texte der Seiten-Auswertung (mindestens 8 eigene und Pro-Runden, 15 Prozentpunkte Abstand). Baustelle zuerst der
    größte Hebel. Fehlt etwas, bleibt der Platz leer."""
    sid = p.get("sid")
    det = f"/progress/details?p={sid}"
    im = p.get("impact") or {}
    sure = [c for c in im.get("ctx") or [] if c.get("enough") and c.get("ctx") != "bomb"]
    strong = weak = None
    best = max(sure, key=lambda c: c["per_match"], default=None)
    if best and best["per_match"] >= 0.15:
        strong = {"title": best["label"], "text": f"{best['per_match_s']} Runden pro Match über dem Schnitt eurer Matches.",
                  "src": f"Impact nach Lage aus {best['n']} Kills und Toden, letzte {im['n']} Matches.",
                  "href": det + "#impact"}
    sides = []
    for sd in p.get("sides") or []:
        S = sd["side"].upper()
        for grp, field, keys, lbl in _SIDE_GROUPS:
            own, pro = (sd[grp]["own"].get(field) or {}), (sd[grp]["pro"].get(field) or {})
            where = lbl or ("Nach dem Plant" if sd["side"] == "t" else "Retake")
            for k in keys:
                o, q = own.get(k), pro.get(k)
                if o and q and o["n"] >= 8 and q["n"] >= 8 and abs(o["won_pct"] - q["won_pct"]) >= 15:
                    nd = sd.get("pro_demos")
                    basis = f"{q['n']} Runden" + (f" aus {nd} Demo{'s' if nd != 1 else ''}" if nd else "")
                    sides.append({"diff": o["won_pct"] - q["won_pct"], "title": f"{S}: {o['label']}" if lbl == "Nach dem ersten Kill" else f"{S}: {where}, {o['label']}",
                                  "text": f"Ihr gewinnt {o['won_pct']} %, {o['won']} von {o['n']}. "
                                          f"Pros: {q['won_pct']} % ({basis}).",
                                  "src": f"Eure {S}-Runden gegen die Pro-Demos, alle Maps.", "href": det + "#seiten"})
    if not strong:
        top = max(sides, key=lambda x: x["diff"], default=None)
        strong = top if top and top["diff"] > 0 else None
    if p.get("levers"):
        lv = p["levers"][0]
        weak = {"title": lv["title"],
                "text": lv["text"] if lv.get("thin") else f"Etwa {lv['gain_s']} Runden pro Match möglich. {lv['text']}",
                "src": "Gerechnet aus euren letzten Matches. Eine Rechnung, keine Garantie.", "href": det + "#hebel"}
    else:
        worst = min(sure, key=lambda c: c["per_match"], default=None)
        if worst and worst["per_match"] <= -0.15:
            weak = {"title": worst["label"], "text": f"{worst['per_match_s']} Runden pro Match unter dem Schnitt eurer Matches.",
                    "src": f"Impact nach Lage aus {worst['n']} Kills und Toden, letzte {im['n']} Matches.",
                    "href": det + "#impact"}
        else:
            low = min(sides, key=lambda x: x["diff"], default=None)
            weak = low if low and low["diff"] < 0 else None
    return {"strong": strong, "weak": weak}


def _profile_summary(p: dict, a: dict | None) -> list[dict]:
    """'Das Wichtigste' oben im Profil: die Aussagen, die die Auswertungen weiter unten schon treffen, an einem Ort.
    Nur Texte, die es unten gibt (nichts Neues), höchstens fünf."""
    out = []
    if a:
        ms = a.get("matches") or []
        last = ms[-1] if ms else None
        if last and last.get("rate") is not None:
            ok = last.get("met")  # wie der Fokus-Check: None = zu wenige Runden, zählt nicht
            out.append({"label": "Fokus", "anchor": "fokus", "tone": "" if ok is None else "good" if ok else "bad",
                        "text": f"{a['title']}. Letztes Match: {str(last['rate']).replace('.', ',')} pro 10 Runden, "
                                f"Ziel höchstens {str(a['target']).replace('.', ',')}."
                                + (" Zu wenige Runden, das Match zählt nicht." if ok is None
                                   else " Weiter so." if ok else "")})
        else:
            out.append({"label": "Fokus", "anchor": "fokus", "tone": "",
                        "text": f"{a['title']}: „{a['mantra']}“ Noch kein Match seit dem Fokus-Start."})
    if p.get("levers"):
        lv = p["levers"][0]
        out.append({"label": "Hebel", "anchor": "hebel", "tone": "bad",
                    "text": f"{lv['title']}. {lv['text']}" if lv.get("thin") else
                            f"{lv['title']}: etwa {lv['gain_s']} Runden pro Match möglich. {lv['text']}"})
    im = p.get("impact") or {}
    if im.get("ctx_reading"):
        out.append({"label": "Impact", "anchor": "impact", "tone": "", "text": im["ctx_reading"]})
    if p.get("reading"):
        out.append({"label": "Duelle", "anchor": "duelle", "tone": "", "text": p["reading"]})
    tl = (p.get("tilt") or {}).get("reading")
    if tl and "messbar schlechter" in tl:
        out.append({"label": "Tilt", "anchor": "tilt", "tone": "bad", "text": tl})
    cl = (p.get("clutch") or {}).get("reading")
    if cl:
        out.append({"label": "Clutch", "anchor": "clutch", "tone": "bad" if "liegen" in cl else "good", "text": cl})
    return out[:5]


@app.get("/progress/karte", response_class=HTMLResponse)
def progress(p: str = "") -> str:
    """Todes-Karte und Kurven eines Spielers. Öffnet mit dem eingeloggten Spieler (verbundene SteamID); andere
    Spieler nur ohne Steam-Verbindung (kein Login), dann per Tab. Die Seite nennt immer, wessen Daten sie zeigt."""
    from cstaktik.report.progress import build, karte_json

    hist = _load_hist()
    names = _names(hist)
    sids = sorted({s for h in hist for s in h.get("players", {})}, key=lambda s: names.get(s, s))
    sid = _default_sid({s: v for s, v in _players_state().items() if s in sids}, names, p) or (sids[0] if sids else None)
    if p in sids and not _me():
        sid = p
    show = [sid] if sid and _mine([sid]) else []
    data = build(hist, show, me=_me())
    tabs = [{"sid": s, "name": names.get(s, s), "on": s == sid} for s in _mine(sids)]
    return _env.get_template("karte.html").render(nav_active="ich", data=data, data_json=karte_json(data),
                                                  tabs=tabs, sid=sid, who=names.get(sid) if show else None)


def _run_faceit_job(job_id: str) -> None:
    from cstaktik import faceit

    def update(**kw):
        with _jobs_lock:
            _jobs[job_id].update(kw)

    lines: list[str] = []

    def log(msg: str) -> None:
        lines.append(msg)
        done = sum(1 for x in lines if x.startswith("ok"))
        update(stage=f"{done} Demos geladen" + (f" · zuletzt: {msg}" if msg else ""), frac=min(0.95, 0.05 + 0.08 * len(lines)))

    update(status="läuft", stage="FACEIT abfragen", started=time.monotonic())
    try:
        res = pipeline.faceit_sync(log=log)
        added = ", ".join(f"{m.removeprefix('de_').capitalize()} +{n}" for m, n in res["added"].items())
        update(status="fertig", stage="Fertig", frac=1.0, message=f"Pro-Demos geholt: {added}.")
    except faceit.FaceitError as exc:
        update(status="fehler", error=str(exc))
    except Exception as exc:  # noqa: BLE001
        update(status="fehler", error=f"FACEIT-Sync fehlgeschlagen: {type(exc).__name__}: {exc}")


@app.post("/pro/sync")
def pro_sync() -> RedirectResponse:
    if not os.environ.get("FACEIT_API_KEY"):
        raise HTTPException(400, "FACEIT_API_KEY ist auf dem Server nicht gesetzt.")
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {"status": "wartet", "name": "Pro-Demos von FACEIT", "stage": "Wartet", "frac": 0.0,
                         "started": None, "estimate": None, "samples": 0, "cached": False, "report": None,
                         "error": None}
    _executor.submit(_run_faceit_job, job_id)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.get("/highlights", response_class=HTMLResponse)
def highlights_page(p: str = "") -> str:
    """Beste Plays und teuerste Momente über alle Matches (nach Siegchance), je mit Sprung ins Replay."""
    from cstaktik import impact

    hist = _load_hist()
    names = _names(hist)
    sids = sorted({m["sid"] for h in hist for m in h.get("moments") or [] if m.get("sid")}, key=lambda s: names.get(s, s))
    sid = _me() or (p if p in sids else None) or _default_sid({s: v for s, v in _players_state().items() if s in sids},
                                                               names) or (sids[0] if sids else None)
    hl = impact.highlights(hist, sid) if sid else None
    tabs = [{"sid": s, "name": names.get(s, s), "on": s == sid} for s in _mine(sids)]
    return _env.get_template("highlights.html").render(nav_active="matches", hl=hl, name=names.get(sid, sid) if sid else None,
                                                       tabs=tabs)


@app.get("/mehr", response_class=HTMLResponse)
def more_page() -> str:
    """Einstellungen, seltene Auswertungen und die Anleitung an einem Ort."""
    return _env.get_template("mehr.html").render(nav_active="settings", n_history=len(_load_hist()), n_pro=len(_load_pro()))


@app.get("/spieler", response_class=HTMLResponse)
def players_page() -> str:
    """Wer wird analysiert? Spieler aus den letzten Matches zum Anklicken statt SteamIDs abtippen."""
    from cstaktik.config import load_focus_steamids

    from cstaktik import accounts

    return _env.get_template("spieler.html").render(nav_active="settings", roster=pipeline.roster(),
                                                    focus=sorted(load_focus_steamids()),
                                                    linked=bool(accounts.linked_steamids()))


@app.post("/spieler")
async def players_save(request: Request) -> RedirectResponse:
    from cstaktik import accounts
    from cstaktik.config import save_focus_steamids

    if accounts.linked_steamids():
        raise HTTPException(400, "Ausgewertet werden die mit Steam verbundenen Accounts. Die Auswahl hier gilt nur ohne Steam.")

    form = await request.form()
    chosen = [str(x) for x in form.getlist("sid") if str(x).isdigit()][:2]
    if not chosen:
        raise HTTPException(400, "Mindestens einen Spieler wählen.")
    names = {e["sid"]: e["name"] for e in pipeline.roster()}
    save_focus_steamids([(sid, names.get(sid, "")) for sid in chosen])
    return RedirectResponse(f"/jobs/{_start_rerender()}", status_code=303)


def _start_rerender() -> str:
    """Alle Reports und Aufträge im Hintergrund neu berechnen (neue Spielerauswahl)."""
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {"status": "wartet", "name": "Alles für die neue Spielerauswahl neu berechnen",
                         "stage": "Wartet", "frac": 0.0, "started": None, "estimate": None, "samples": 0,
                         "cached": False, "report": None, "error": None}
    _executor.submit(_run_rerender_job, job_id)
    return job_id


def _run_rerender_job(job_id: str) -> None:
    def update(**kw):
        with _jobs_lock:
            _jobs[job_id].update(kw)

    update(status="läuft", stage="Reports neu berechnen", started=time.monotonic())
    try:
        n = pipeline.rerender_reports(progress=lambda stage, frac: update(stage=stage, frac=frac))
        update(status="fertig", stage="Fertig", frac=1.0,
               message=f"{n} Reports und alle Aufträge für die neue Spielerauswahl neu berechnet.")
    except Exception as exc:  # noqa: BLE001
        update(status="fehler", error=f"Neu berechnen fehlgeschlagen: {type(exc).__name__}: {exc}")


@app.get("/api/jobs/{job_id}")
def job_json(job_id: str) -> dict:
    return _get_job(job_id)


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(job_id: str) -> str:
    job = _get_job(job_id)
    return _env.get_template("job.html").render(nav_active="matches", job_id=job_id, name=job["name"])
