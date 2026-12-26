import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

import flet as ft
import httpx
import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    from pywebpush import webpush, WebPushException
    from py_vapid import Vapid
    WEBPUSH_AVAILABLE = True
except ImportError:
    WEBPUSH_AVAILABLE = False
    webpush = None
    Vapid = None

    class WebPushException(Exception):
        pass

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    CRYPTO_AVAILABLE = True
except ImportError:
    CRYPTO_AVAILABLE = False

# === YZ Engine (separate module) ===
from yz_engine import (
    YZM_TAX_RATE,
    BD_TAX_RATE,
    DEFAULT_BD_ODDS,
    YZ_TAX_ON_PROFIT,
    yz_parse_line,
    yz_evaluate_hdp,
    yz_evaluate_ou,
    yz_evaluate_leg,
    yz_calc_bd_payout,
    yz_calc_mix_payout,
    yz_calc_mix_leg_multiplier,
    yz_settle_row_slips,
    yz_settle_all,
    yz_praise_message,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

MAX_STAKE = 100_000
MIN_MIX_LEGS = 3
MAX_MIX_LEGS = 7
MIX_CASHBACK_RATE = 0.05
AUTO_DELETE_DAYS = 7
MAX_BALANCE_LIMIT = 10_000_000

ADMIN_PIN = os.getenv("SHWEAOE_ADMIN_PIN", "ye+pan=shwepoehwlar")
ADMIN_COOKIE_NAME = "shweaoe_admin_session"
USER_COOKIE_NAME = "shweaoe_user_session"
USER_SESSION_DAYS = 90
ADMIN_SESSION_DAYS = 90

_ADMIN_TOKENS: set = set()
_subscribers: set = set()
INSTANCE_ID = secrets.token_hex(4)

MYANMAR_DAYS = [
    "တနင်္လာနေ့", "အင်္ဂါနေ့", "ဗုဒ္ဓဟူးနေ့", "ကြာသပတေးနေ့",
    "သောကြာနေ့", "စနေနေ့", "တနင်္ဂနွေနေ့",
]

DEFAULT_RULES_MIX = (
    "စည်းကမ်းချက်များ\n"
    "• မောင်း (3–7 သင်း) · YZM Formula (18% အကောက်) · Max Limit 100,000 MMK\n"
    "• ဂိုးပေါင်းချည်း ရွေးမရပါ — ဘော်ဒီ/HDP အနည်းဆုံး ၁ သင်း ပါရမည်\n"
    "• Cashback 5% ကို မောင်းတင်ချက်ချင်း အကောင့်ထဲ ထည့်ပေးမည်"
)

DEFAULT_RULES_BD = (
    "စည်းကမ်းချက်များ\n"
    "• BD (ဘော်ဒီ/ရိုးရိုး) Max Limit 100,000 MMK · Tax 5%\n"
    "• ပွဲစဉ်ပြီးသည်နှင့် တစ်ပွဲချင်း အနိုင်အရှုံး တွက်ချက်ပေးမည်\n"
    "• ကြေးဖြည့်နေစဉ် ခဏတာ တင်မရပါ"
)

app = FastAPI(title="ရွှေအိုး - Mix & BD Board")
STATIC_DIR.mkdir(exist_ok=True)
TEMPLATES_DIR.mkdir(exist_ok=True)


# ============================================================
# DATABASE
# ============================================================
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL environment variable is required. "
        "Set your Supabase PostgreSQL Connection Pooler URI in Render Environment."
    )
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)


def _ensure_sslmode(url: str) -> str:
    if "sslmode=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}sslmode=require"


class PgCursorWrapper:
    def __init__(self, cur):
        self._cur = cur

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    @property
    def rowcount(self):
        return self._cur.rowcount


class PgConnWrapper:
    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql: str, params=()):
        sql_pg = sql.replace("?", "%s")
        cur = self._raw.cursor()
        cur.execute(sql_pg, params)
        return PgCursorWrapper(cur)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        self._raw.close()


@contextmanager
def get_conn():
    raw = psycopg2.connect(
        _ensure_sslmode(DATABASE_URL),
        cursor_factory=RealDictCursor,
        connect_timeout=15,
    )
    conn = PgConnWrapper(raw)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ============================================================
# PWA ICONS + MANIFEST + MIDDLEWARE
# ============================================================
def ensure_pwa_icons():
    src = STATIC_DIR / "logo.jpg"
    if not src.exists():
        return
    try:
        from PIL import Image
        for size in (192, 512):
            out = STATIC_DIR / f"icon-{size}.png"
            img = Image.open(src).convert("RGBA")
            img = img.resize((size, size), Image.LANCZOS)
            img.save(out, format="PNG")
    except Exception as e:
        print("PWA icon generation skipped:", e)


ensure_pwa_icons()


@app.get("/static/manifest.json")
def serve_manifest():
    path = STATIC_DIR / "manifest.json"
    if path.exists():
        return FileResponse(path, media_type="application/manifest+json")
    manifest = {
        "id": "/",
        "name": "ရွှေအိုး · 555 Mix & BD Board",
        "short_name": "ရွှေအိုး",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#090d14",
        "theme_color": "#10b981",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        ],
    }
    return Response(content=json.dumps(manifest, ensure_ascii=False), media_type="application/manifest+json")


@app.get("/static/admin-manifest.json")
def serve_admin_manifest():
    manifest = {
        "id": "/admin",
        "name": "ရွှေအိုး Admin Console",
        "short_name": "ရွှေအိုး Admin",
        "start_url": "/admin",
        "scope": "/admin",
        "display": "standalone",
        "background_color": "#090d14",
        "theme_color": "#f59e0b",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        ],
    }
    return Response(content=json.dumps(manifest, ensure_ascii=False), media_type="application/manifest+json")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def no_cache_api(request: Request, call_next):
    response = await call_next(request)
    p = request.url.path
    if p.startswith("/api/") or p in ("/", "/admin", "/sw.js") or p.endswith(".json"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


# ============================================================
# HELPERS
# ============================================================
def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    salt, expected = stored_hash.split("$", 1)
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return secrets.compare_digest(actual, expected)


def _is_admin_request(request: Request) -> bool:
    token = request.cookies.get(ADMIN_COOKIE_NAME)
    if not token:
        return False
    if token in _ADMIN_TOKENS:
        return True
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT expires_at FROM admin_sessions WHERE token = ?", (token,)).fetchone()
            if row and str(row["expires_at"]) > now_str():
                _ADMIN_TOKENS.add(token)
                return True
    except Exception:
        pass
    return False


def require_admin(request: Request):
    if not _is_admin_request(request):
        raise HTTPException(status_code=401, detail="Admin Password လိုအပ်ပါသည်။")


def get_current_user(request: Request) -> Optional[dict]:
    token = request.cookies.get(USER_COOKIE_NAME)
    if not token:
        return None
    try:
        with get_conn() as conn:
            sess = conn.execute(
                "SELECT user_id, expires_at FROM user_sessions WHERE token = ?", (token,)
            ).fetchone()
            if not sess or str(sess["expires_at"]) <= now_str():
                return None
            user = conn.execute(
                "SELECT id, username, balance, note FROM users WHERE id = ?", (sess["user_id"],)
            ).fetchone()
            return dict(user) if user else None
    except Exception:
        return None


def require_user(request: Request) -> dict:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="User Login လိုအပ်ပါသည်။")
    return user


def format_myanmar_date_label(date_str: str) -> str:
    try:
        dt = datetime.strptime(date_str.strip(), "%Y-%m-%d")
    except ValueError:
        try:
            dt = datetime.strptime(date_str.strip(), "%d/%m/%Y")
        except ValueError:
            dt = datetime.now()
    return f"{dt.strftime('%d/%m/%Y')}({MYANMAR_DAYS[dt.weekday()]})"


def parse_match_line(line: str) -> dict:
    cleaned = " ".join(line.strip().split())
    parts = re.split(r"\s+(?:vs|v|VS|Vs)\s+", cleaned, maxsplit=1)
    if len(parts) != 2:
        return {"hdp_text": "-", "home": cleaned, "away": "", "away_hdp_text": "-", "ou_text": "-"}
    left, right = parts[0].strip(), parts[1].strip()
    if "/" in right:
        away, ou_text = [x.strip() for x in right.split("/", 1)]
    else:
        away, ou_text = right, "-"
    m = re.match(r"^(.*?)\s+(\d*[+-]\d+|\d+)$", left)
    if m:
        home, hdp_text = m.group(1).strip(), m.group(2).strip()
    else:
        home, hdp_text = left, "-"
    return {"hdp_text": hdp_text, "home": home, "away": away, "away_hdp_text": "-", "ou_text": ou_text or "-"}


def record_ledger(conn, user_id: int, entry_type: str, amount: float, detail: str):
    row = conn.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
    bal = float(row["balance"]) if row else 0.0
    conn.execute(
        "INSERT INTO ledger (user_id, created_at, entry_type, amount, balance_after, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, now_str(), entry_type, amount, bal, detail),
    )


def add_notification(conn, kind: str, title: str, message: str, logo_url: str = "/static/logo.jpg"):
    conn.execute(
        "INSERT INTO notifications (kind, title, message, logo_url, created_at) VALUES (?, ?, ?, ?, ?)",
        (kind, title, message, logo_url, now_str()),
    )


def cleanup_old_records(conn) -> dict:
    cutoff = (datetime.now() - timedelta(days=AUTO_DELETE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    c1 = conn.execute("DELETE FROM slips WHERE created_at < ?", (cutoff,))
    c2 = conn.execute("DELETE FROM ledger WHERE created_at < ?", (cutoff,))
    c3 = conn.execute("DELETE FROM notifications WHERE created_at < ?", (cutoff,))
    conn.execute("DELETE FROM user_sessions WHERE expires_at <= ?", (now_str(),))
    conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now_str(),))
    return {
        "slips_deleted": c1.rowcount,
        "ledger_deleted": c2.rowcount,
        "notifs_deleted": c3.rowcount,
        "cutoff": cutoff,
    }


def validate_mix_legs(legs: list, rules_text: str = "") -> list:
    errors = []
    if not (MIN_MIX_LEGS <= len(legs) <= MAX_MIX_LEGS):
        errors.append(f"စည်းကမ်းနှင့်မညီ၍ တင်မရပါ ({MIN_MIX_LEGS}–{MAX_MIX_LEGS} သင်း ရွေးရမည်)။")
    if not any((l.get("market") or "").upper() == "HDP" for l in legs):
        errors.append("စည်းကမ်းနှင့်မညီ၍ တင်မရပါ (ဘော်ဒီ/HDP အနည်းဆုံး ၁ သင်း ပါရမည်)။")
    row_ids = [str(l.get("row_id")) for l in legs]
    if len(row_ids) != len(set(row_ids)):
        errors.append("စည်းကမ်းနှင့်မညီ၍ တင်မရပါ (တစ်ပွဲတည်း နှစ်ခါ ရွေးမရပါ)။")
    if "ဘော်ဒီချည်း" in rules_text and not any((l.get("market") or "").upper() == "OU" for l in legs):
        errors.append("စည်းကမ်းနှင့်မညီ၍ တင်မရပါ။")
    return errors


# ============================================================
# API FIXTURE HELPERS + PUSH + SSE
# ============================================================
def normalize_fixture(fx: dict) -> dict:
    if isinstance(fx.get("fixture"), dict):
        fixture_obj = fx["fixture"]
        teams_obj = fx.get("teams") or {}
        goals_obj = fx.get("goals") or {}
        status_obj = fixture_obj.get("status") or {}
        short_status = str(status_obj.get("short") or "").upper()
        return {
            "id": str(fixture_obj.get("id") or ""),
            "home": str((teams_obj.get("home") or {}).get("name") or "").strip(),
            "away": str((teams_obj.get("away") or {}).get("name") or "").strip(),
            "home_score": goals_obj.get("home"),
            "away_score": goals_obj.get("away"),
            "finished": short_status in ("FT", "AET", "PEN"),
            "date": str(fixture_obj.get("date") or ""),
        }
    return {
        "id": str(fx.get("id") or ""),
        "home": str(fx.get("home") or "").strip(),
        "away": str(fx.get("away") or "").strip(),
        "home_score": fx.get("home_score"),
        "away_score": fx.get("away_score"),
        "finished": bool(fx.get("finished")),
        "date": str(fx.get("date") or ""),
    }


def kickoff_to_mm(date_str: str) -> str:
    if not date_str:
        return "TBD"
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        return (dt + timedelta(hours=6, minutes=30)).strftime("%H:%M")
    except Exception:
        return "TBD"


def _translate_team_name(conn, api_name: str) -> str:
    if not api_name:
        return api_name
    row = conn.execute(
        "SELECT local_name FROM team_aliases WHERE lower(api_name) = lower(?)",
        (api_name.strip(),),
    ).fetchone()
    return row["local_name"] if row else api_name


async def _fetch_api_fixtures(api_url: str, api_key: str,
                               date: Optional[str] = None,
                               league_id: Optional[str] = None) -> list:
    url = api_url
    if date and "date=" not in url and "from=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}date={date}"
    if league_id and "league=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}league={league_id}"
    headers = {"x-apisports-key": api_key} if api_key else {}
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    raw = data.get("response") or data.get("fixtures") or data if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="API response format မကိုက်ညီပါ။")
    return raw


def _generate_vapid_keys() -> tuple:
    if not CRYPTO_AVAILABLE:
        return "", ""
    private_key = ec.generate_private_key(ec.SECP256R1())
    pem_private = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    public_b64 = base64.urlsafe_b64encode(public_bytes).rstrip(b"=").decode()
    return pem_private, public_b64


def get_or_create_vapid_keys(conn) -> tuple:
    r = conn.execute("SELECT value FROM settings WHERE key = 'vapid_private'").fetchone()
    p = conn.execute("SELECT value FROM settings WHERE key = 'vapid_public'").fetchone()
    if r and p and r["value"] and p["value"]:
        return r["value"], p["value"]
    priv, pub = _generate_vapid_keys()
    if priv:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('vapid_private', ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (priv,),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('vapid_public', ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (pub,),
        )
    return priv, pub


def _do_webpush_send(subs: list, title: str, message: str, private_key: str) -> tuple:
    if not WEBPUSH_AVAILABLE or not private_key:
        return 0, []
    payload = json.dumps({"title": title, "message": message})
    vapid_claims = {"sub": "mailto:admin@shweaoe.local"}
    sent = 0
    dead = []
    try:
        vapid_obj = Vapid.from_pem(private_key.encode("utf-8"))
    except Exception as e:
        print("VAPID parse error:", repr(e))
        return 0, []
    for sub in subs:
        try:
            webpush(
                subscription_info={
                    "endpoint": sub["endpoint"],
                    "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
                },
                data=payload,
                vapid_private_key=vapid_obj,
                vapid_claims=vapid_claims,
                timeout=10,
            )
            sent += 1
        except WebPushException as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (404, 410):
                dead.append(sub["endpoint"])
        except Exception as e:
            print("Push send error:", repr(e))
    return sent, dead


async def broadcast_push(title: str, message: str):
    if not WEBPUSH_AVAILABLE:
        return
    try:
        with get_conn() as conn:
            subs = [dict(r) for r in conn.execute("SELECT endpoint, p256dh, auth FROM push_subscriptions").fetchall()]
            if not subs:
                return
            priv, _ = get_or_create_vapid_keys(conn)
        if not priv:
            return
        _, dead = await asyncio.to_thread(_do_webpush_send, subs, title, message, priv)
        if dead:
            with get_conn() as conn:
                for ep in dead:
                    conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (ep,))
    except Exception as e:
        print("Push broadcast error:", repr(e))


async def broadcast_event(event: str, data: dict = None):
    msg = f"event: {event}\ndata: {json.dumps(data or {})}\n\n"
    dead = []
    for q in list(_subscribers):
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        _subscribers.discard(q)


# ============================================================
# DB INIT
# ============================================================
def init_db():
    today_str = datetime.now().strftime("%Y-%m-%d")
    last_err = None
    for attempt in range(3):
        try:
            with get_conn() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS users (
                        id SERIAL PRIMARY KEY,
                        username TEXT UNIQUE NOT NULL,
                        password_hash TEXT NOT NULL DEFAULT '',
                        balance DOUBLE PRECISION NOT NULL DEFAULT 0,
                        note TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS boards (
                        board_type TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        board_date TEXT NOT NULL,
                        rules_text TEXT NOT NULL,
                        is_locked INTEGER NOT NULL DEFAULT 0,
                        lock_reason TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS board_rows (
                        id SERIAL PRIMARY KEY,
                        board_type TEXT NOT NULL,
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        time_text TEXT NOT NULL DEFAULT '',
                        hdp_text TEXT NOT NULL DEFAULT '-',
                        home TEXT NOT NULL DEFAULT '',
                        away TEXT NOT NULL DEFAULT '',
                        away_hdp_text TEXT NOT NULL DEFAULT '-',
                        ou_text TEXT NOT NULL DEFAULT '-',
                        home_odds DOUBLE PRECISION NOT NULL DEFAULT 1.90,
                        away_odds DOUBLE PRECISION NOT NULL DEFAULT 1.90,
                        over_odds DOUBLE PRECISION NOT NULL DEFAULT 1.90,
                        under_odds DOUBLE PRECISION NOT NULL DEFAULT 1.90,
                        home_score INTEGER,
                        away_score INTEGER,
                        is_finished INTEGER NOT NULL DEFAULT 0,
                        slot_locked INTEGER NOT NULL DEFAULT 0,
                        external_fixture_id TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS slips (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        slip_type TEXT NOT NULL,
                        stake DOUBLE PRECISION NOT NULL,
                        bonus_amount DOUBLE PRECISION NOT NULL DEFAULT 0,
                        gross_payout DOUBLE PRECISION NOT NULL,
                        tax_amount DOUBLE PRECISION NOT NULL,
                        net_payout DOUBLE PRECISION NOT NULL,
                        legs_json TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        praise_text TEXT NOT NULL DEFAULT '',
                        settled_credited INTEGER NOT NULL DEFAULT 0,
                        settled_at TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS ledger (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        entry_type TEXT NOT NULL,
                        amount DOUBLE PRECISION NOT NULL,
                        balance_after DOUBLE PRECISION NOT NULL,
                        detail TEXT NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS notifications (
                        id SERIAL PRIMARY KEY,
                        kind TEXT NOT NULL,
                        title TEXT NOT NULL,
                        message TEXT NOT NULL,
                        logo_url TEXT NOT NULL DEFAULT '/static/logo.jpg',
                        created_at TEXT NOT NULL
                    )
                """)
                conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS push_subscriptions (
                        id SERIAL PRIMARY KEY,
                        endpoint TEXT UNIQUE NOT NULL,
                        p256dh TEXT NOT NULL,
                        auth TEXT NOT NULL,
                        user_id INTEGER,
                        created_at TEXT NOT NULL
                    )
                """)
                conn.execute("CREATE TABLE IF NOT EXISTS admin_sessions (token TEXT PRIMARY KEY, expires_at TEXT NOT NULL)")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_sessions (
                        token TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS team_aliases (
                        id SERIAL PRIMARY KEY,
                        local_name TEXT UNIQUE NOT NULL,
                        api_name TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT ''
                    )
                """)

                conn.execute(
                    "INSERT INTO boards (board_type, title, board_date, rules_text, is_locked, lock_reason) VALUES (?, ?, ?, ?, 0, '') ON CONFLICT (board_type) DO NOTHING",
                    ("MIX", "မောင်းဇယား", today_str, DEFAULT_RULES_MIX),
                )
                conn.execute(
                    "INSERT INTO boards (board_type, title, board_date, rules_text, is_locked, lock_reason) VALUES (?, ?, ?, ?, 0, '') ON CONFLICT (board_type) DO NOTHING",
                    ("BD", "BD ဇယား", today_str, DEFAULT_RULES_BD),
                )
                for k, v in [
                    ("football_api_url", ""), ("football_api_key", ""),
                    ("yzm_tax_rate", str(YZM_TAX_RATE)), ("bd_tax_rate", str(BD_TAX_RATE)),
                ]:
                    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING", (k, v))

                if CRYPTO_AVAILABLE:
                    get_or_create_vapid_keys(conn)

                if int(conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]) == 0:
                    conn.execute(
                        "INSERT INTO users (username, password_hash, balance, note) VALUES (?, ?, ?, ?) ON CONFLICT (username) DO NOTHING",
                        ("user01", hash_password("123456"), 500000, "Demo account (pass: 123456)"),
                    )

                if int(conn.execute("SELECT COUNT(*) AS c FROM board_rows").fetchone()["c"]) == 0:
                    seed_rows = [
                        ("MIX", 1, "6:00", "-60", "ဖီအို", "ဘိုလော့နာ", "-", "3+90"),
                        ("MIX", 2, "7:00", "-50", "ဒမ်စတတ်", "ဂရုသာဖတ်", "-", "3+80"),
                        ("BD", 1, "7:00", "1-50", "PSG", "လိုင်ယွန်", "-", "4+20"),
                    ]
                    for r in seed_rows:
                        conn.execute(
                            "INSERT INTO board_rows (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            r,
                        )
            return
        except Exception as e:
            last_err = e
            time.sleep(2)
    raise RuntimeError(f"Database initialization failed: {last_err}")


init_db()


async def periodic_cleanup_loop():
    while True:
        try:
            with get_conn() as conn:
                res = cleanup_old_records(conn)
                if res["slips_deleted"] > 0:
                    await broadcast_event("board_updated", {"cleanup": res})
        except Exception as e:
            print("Cleanup loop error:", e)
        await asyncio.sleep(3600)


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(periodic_cleanup_loop())


# ============================================================
# PYDANTIC MODELS & CORE API ROUTES
# ============================================================
class AdminLoginRequest(BaseModel):
    pin: str

class LegItem(BaseModel):
    key: str
    row_id: str
    market: str
    pick: str
    label: str
    odds: float = 2.0
    outcome: str = "PENDING"
    pct: float = 0.0

class PlaceSlipRequest(BaseModel):
    user_id: Optional[int] = None
    mode: str
    stake: float
    legs: List[LegItem]


def _serve_html(filename: str) -> HTMLResponse:
    path = TEMPLATES_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"templates/{filename} not found")
    return FileResponse(path, media_type="text/html; charset=utf-8")


@app.get("/", response_class=HTMLResponse)
def user_portal():
    return _serve_html("index.html")


@app.get("/admin", response_class=HTMLResponse)
def admin_portal():
    return _serve_html("admin.html")


@app.get("/api/events")
async def sse_events(request: Request):
    queue: asyncio.Queue = asyncio.Queue(maxsize=50)
    _subscribers.add(queue)

    async def event_generator():
        try:
            yield "event: connected\ndata: {}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                if await request.is_disconnected():
                    break
        finally:
            _subscribers.discard(queue)

    return StreamingResponse(
        event_generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@app.get("/api/boards/{board_type}")
def api_get_board(board_type: str, slot_time: Optional[str] = None):
    bt = board_type.upper()
    with get_conn() as conn:
        meta = conn.execute("SELECT * FROM boards WHERE board_type = ?", (bt,)).fetchone()
        if not meta:
            raise HTTPException(status_code=404, detail="Board not found")
        if slot_time:
            rows = conn.execute(
                "SELECT * FROM board_rows WHERE board_type = ? AND time_text = ? ORDER BY sort_order ASC, id ASC",
                (bt, slot_time),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM board_rows WHERE board_type = ? ORDER BY sort_order ASC, id ASC", (bt,)
            ).fetchall()
    return {"meta": dict(meta), "rows": [dict(r) for r in rows]}


@app.post("/api/slips")
async def api_place_slip(payload: PlaceSlipRequest, request: Request):
    current = get_current_user(request)
    if current:
        user_id = int(current["id"])
    elif payload.user_id:
        user_id = int(payload.user_id)
    else:
        raise HTTPException(status_code=401, detail="User Login လိုအပ်ပါသည်။")

    mode = payload.mode.upper()
    stake = float(payload.stake)
    legs_dict = [l.model_dump() for l in payload.legs]

    with get_conn() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if stake <= 0 or stake > MAX_STAKE or stake > float(user["balance"]):
            raise HTTPException(status_code=400, detail="လောင်းကြေး မမှန်ကန်ပါ သို့မဟုတ် ငွေမလုံလောက်ပါ။")

        if mode == "MIX":
            board = conn.execute("SELECT * FROM boards WHERE board_type = 'MIX'").fetchone()
            errs = validate_mix_legs(legs_dict, board["rules_text"] if board else "")
            if errs:
                raise HTTPException(status_code=400, detail=" | ".join(errs))
            payout = yz_calc_mix_payout(stake, legs_dict)
            cashback_amt = round(stake * MIX_CASHBACK_RATE, 2)
            gross_amt, tax_amt, net_amt = payout["subtotal"], payout["tax"], payout["net"]
            slip_type = "MIX"
        else:
            odds = float(legs_dict[0].get("odds") or DEFAULT_BD_ODDS)
            payout = yz_calc_bd_payout(stake, odds, "WIN", 0.0)
            cashback_amt = 0.0
            gross_amt, tax_amt, net_amt = payout["gross"], payout["tax"], payout["net"]
            slip_type = "BD"

        conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (stake, user_id))
        record_ledger(conn, user_id, "BET_DEBIT", -stake, f"{slip_type} stake deducted")
        if cashback_amt > 0:
            conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (cashback_amt, user_id))
            record_ledger(conn, user_id, "MIX_CASHBACK_CREDIT", cashback_amt, "MIX Slip 5% Cashback")

        cur = conn.execute(
            """
            INSERT INTO slips
            (user_id, created_at, slip_type, stake, bonus_amount, gross_payout, tax_amount, net_payout, legs_json, status, praise_text, settled_credited)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', '', 0)
            RETURNING id
            """,
            (user_id, now_str(), slip_type, stake, cashback_amt, gross_amt, tax_amt, net_amt, json.dumps(legs_dict, ensure_ascii=False)),
        )
        slip_id = int(cur.fetchone()["id"])

    await broadcast_event("slip_placed", {"slip_id": slip_id, "user_id": user_id})
    return {"slip_id": slip_id, "cashback_amount": cashback_amt, "tax_amount": tax_amt, "net_payout": net_amt}


# ============================================================
# FLET UI (Merged from flet_framework.txt)
# ============================================================
@dataclass
class MatchItem:
    match_id: str
    time: str
    home_team: str
    away_team: str
    home_line: Optional[str] = None
    away_line: Optional[str] = None
    over_line: Optional[str] = None
    under_line: Optional[str] = None


@dataclass
class BetSelection:
    match_id: str
    match_label: str
    bet_type: str
    line_value: str


def flet_main(page: ft.Page):
    page.title = "Shwe Oe - 555 Mix & BD Board"
    page.theme_mode = ft.ThemeMode.DARK
    page.bgcolor = "#0F1722"
    page.padding = 0
    page.scroll = ft.ScrollMode.ADAPTIVE

    balance = 440000
    selections: List[BetSelection] = []
    expanded_match_id: Optional[str] = None
    active_tab_index = 0
    is_admin_mode = False

    matches: List[MatchItem] = [
        MatchItem("M1", "8:30", "ဘရစ်တန်", "အော်ဆွန်", home_line="2+80", over_line="3-10", under_line="3-10"),
        MatchItem("M2", "22:00", "ချဲလ်ဆီး", "မန်ယူ", home_line="1-60", over_line="3+50", under_line="3+50"),
        MatchItem("M3", "9:45", "အော်တီကို", "ဆိုက်တာ", away_line="-70", over_line="2-40"),
    ]

    match_list_col = ft.Column(spacing=12)
    slip_count_text = ft.Text("ရွေးထားသော ပွဲစဉ် 0/7", size=15, weight=ft.FontWeight.BOLD)
    slip_details_col = ft.Column(spacing=6)
    stake_input = ft.TextField(
        hint_text="လောင်းကြေး (MMK)",
        keyboard_type=ft.KeyboardType.NUMBER,
        bgcolor="#1B2533",
        border_color="#2A384C",
        color=ft.Colors.WHITE,
        expand=True,
    )
    balance_text = ft.Text(f"{balance:,} Ks", size=18, color="#F5B041", weight=ft.FontWeight.BOLD)
    warning_text = ft.Text("အနည်းဆုံး ၃ သင်း ရွေးပါ", color="#E74C3C", size=12)

    def show_snack(msg: str):
        page.snack_bar = ft.SnackBar(ft.Text(msg), bgcolor="#1E88E5")
        page.snack_bar.open = True
        page.update()

    def get_selection(match_id: str) -> Optional[BetSelection]:
        return next((s for s in selections if s.match_id == match_id), None)

    def select_bet(match: MatchItem, bet_type: str, line_val: Optional[str]):
        nonlocal expanded_match_id
        if not line_val or not line_val.strip():
            show_snack(f"⛔ {bet_type} ဘက်တွင် ကြေး (Line) မထည့်ရသေးပါ။")
            return
        selections[:] = [s for s in selections if s.match_id != match.match_id]
        if len(selections) >= MAX_MIX_LEGS:
            show_snack(f"အများဆုံး ပွဲစဉ် {MAX_MIX_LEGS} ပွဲသာ ရွေးနိုင်ပါသည်။")
            return
        selections.append(BetSelection(match.match_id, f"{match.home_team} vs {match.away_team}", bet_type, line_val.strip()))
        expanded_match_id = None
        render_all()

    def remove_selection(match_id: str):
        selections[:] = [s for s in selections if s.match_id != match_id]
        render_all()

    def clear_all():
        nonlocal expanded_match_id
        selections.clear()
        expanded_match_id = None
        render_all()

    def place_bet():
        nonlocal balance
        if len(selections) < MIN_MIX_LEGS:
            warning_text.value = "⚠️ အနည်းဆုံး ၃ သင်း ရွေးပါ"
            warning_text.color = "#E74C3C"
            page.update()
            return
        try:
            stake = int((stake_input.value or "").replace(",", "").strip())
            if stake <= 0:
                raise ValueError
        except Exception:
            show_snack("လောင်းကြေးအမှန် ထည့်သွင်းပါ။")
            return
        if stake > balance:
            show_snack("လက်ကျန်ငွေ မလုံလောက်ပါ။")
            return
        balance -= stake
        balance_text.value = f"{balance:,} Ks"
        selections.clear()
        stake_input.value = ""
        warning_text.value = "✅ လောင်းကြေးအောင်မြင်စွာ ထည့်သွင်းပြီးပါပြီ"
        warning_text.color = "#2ECC71"
        render_all()

    def toggle_match(match_id: str):
        nonlocal expanded_match_id, active_tab_index
        expanded_match_id = None if expanded_match_id == match_id else match_id
        active_tab_index = 0
        render_all()

    def set_tab(idx: int):
        nonlocal active_tab_index
        active_tab_index = idx
        render_all()

    def build_expanded_tabs(match: MatchItem):
        tab_configs = [
            ("အိမ်ကွင်း", match.home_line, "#1E88E5"),
            ("အဝေးကွင်း", match.away_line, "#8E44AD"),
            ("ဂိုးပေါင်းအပေါ်", match.over_line, "#27AE60"),
            ("ဂိုးပေါင်းအောက်", match.under_line, "#D35400"),
        ]
        tab_buttons = [
            ft.Container(
                content=ft.Text(
                    label,
                    size=12,
                    weight=ft.FontWeight.BOLD if idx == active_tab_index else ft.FontWeight.NORMAL,
                    color=ft.Colors.WHITE if (val and val.strip()) else "#6C7A89",
                ),
                bgcolor=color if (idx == active_tab_index and val and val.strip()) else ("#233042" if idx == active_tab_index else "#151E2B"),
                padding=ft.padding.symmetric(vertical=8, horizontal=6),
                border_radius=8,
                expand=True,
                alignment=ft.alignment.center,
                on_click=lambda e, i=idx: set_tab(i),
            )
            for idx, (label, val, color) in enumerate(tab_configs)
        ]
        active_label, active_val, active_color = tab_configs[active_tab_index]
        has_active_val = bool(active_val and active_val.strip())
        return ft.Container(
            content=ft.Column([
                ft.Row(tab_buttons, spacing=6),
                ft.Divider(height=10, color="#2A384C"),
                ft.Container(
                    content=ft.Column([
                        ft.Text(f"ရွေးထားသော အခြမ်း - {active_label}", size=12, color="#AAB7C4"),
                        ft.Text(
                            active_val if has_active_val else "ကြေး (Line) မထည့်ရသေးပါ",
                            size=20,
                            weight=ft.FontWeight.BOLD,
                            color=ft.Colors.WHITE if has_active_val else "#E74C3C",
                        ),
                    ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=4),
                    bgcolor="#101823",
                    border_radius=8,
                    padding=12,
                    alignment=ft.alignment.center,
                ),
                ft.ElevatedButton(
                    content=ft.Text(f"{active_label} ({active_val}) ရွေးမည်" if has_active_val else "ကြေးမရှိသဖြင့် မရွေးနိုင်ပါ", weight=ft.FontWeight.BOLD),
                    style=ft.ButtonStyle(bgcolor=active_color if has_active_val else "#2C3E50", color=ft.Colors.WHITE, shape=ft.RoundedRectangleBorder(radius=8)),
                    width=float("inf"),
                    height=42,
                    disabled=not has_active_val,
                    on_click=lambda e: select_bet(match, active_label, active_val),
                ),
            ], spacing=8),
            padding=12,
            margin=ft.margin.only(top=8),
            bgcolor="#182230",
            border_radius=10,
            border=ft.border.all(1, "#2E4057"),
        )

    def build_match_card(match: MatchItem):
        is_expanded = expanded_match_id == match.match_id
        chosen = get_selection(match.match_id)
        parts = []
        if match.home_line:
            parts.append(f"အိမ် {match.home_line}")
        if match.away_line:
            parts.append(f"အဝေး {match.away_line}")
        if match.over_line:
            parts.append(f"O/U {match.over_line}")
        if match.under_line and match.under_line != match.over_line:
            parts.append(f"U {match.under_line}")
        summary_str = " | ".join(parts) if parts else "ကြေးမရှိသေးပါ"
        header_card = ft.Container(
            content=ft.Column([
                ft.Row([
                    ft.Text(match.time, size=16, weight=ft.FontWeight.BOLD, color="#F5B041"),
                    ft.Text(f"{match.home_team}  vs  {match.away_team}", size=15, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE, expand=True),
                    ft.Icon(ft.Icons.KEYBOARD_ARROW_UP if is_expanded else ft.Icons.KEYBOARD_ARROW_DOWN, color="#AAB7C4"),
                ], vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Row([
                    ft.Text(f"စာရင်းကြေး: {summary_str}", size=12, color="#8FA3B8", expand=True),
                    ft.Container(
                        content=ft.Text(f"✔ {chosen.bet_type} {chosen.line_value}", size=11, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                        bgcolor="#27AE60",
                        padding=ft.padding.symmetric(horizontal=8, vertical=3),
                        border_radius=6,
                    ) if chosen else ft.Container(),
                ]),
            ], spacing=6),
            padding=14,
            bgcolor="#1B2533",
            border_radius=10,
            border=ft.border.all(1, "#27AE60" if chosen else "#2A384C"),
            on_click=lambda e: toggle_match(match.match_id),
        )
        return ft.Column([header_card, build_expanded_tabs(match)], spacing=0) if is_expanded else header_card

    def build_admin_panel():
        if not is_admin_mode:
            return ft.Container()
        cards = []
        for m in matches:
            hi = ft.TextField(label="အိမ်ကွင်း ကြေး", value=m.home_line or "", dense=True, width=110, text_size=12)
            ai = ft.TextField(label="အဝေးကွင်း ကြေး", value=m.away_line or "", dense=True, width=110, text_size=12)
            oi = ft.TextField(label="ဂိုးပေါင်းအပေါ်", value=m.over_line or "", dense=True, width=110, text_size=12)
            ui = ft.TextField(label="ဂိုးပေါင်းအောက်", value=m.under_line or "", dense=True, width=110, text_size=12)

            def save_admin(e, item=m, h=hi, a=ai, o=oi, u=ui):
                item.home_line = h.value.strip() or None
                item.away_line = a.value.strip() or None
                item.over_line = o.value.strip() or None
                item.under_line = u.value.strip() or None
                show_snack(f"✅ {item.home_team} vs {item.away_team} ကြေး သိမ်းဆည်းပြီးပါပြီ")
                render_all()

            cards.append(ft.Container(
                content=ft.Column([
                    ft.Text(f"{m.time} | {m.home_team} vs {m.away_team}", weight=ft.FontWeight.BOLD),
                    ft.Row([hi, ai], spacing=8),
                    ft.Row([oi, ui], spacing=8),
                    ft.ElevatedButton("သိမ်းမည်", icon=ft.Icons.SAVE, on_click=save_admin, height=36),
                ], spacing=6),
                bgcolor="#1A2433",
                padding=10,
                border_radius=8,
            ))
        return ft.Container(
            content=ft.Column([
                ft.Text("🔧 Admin Manual ကြေးထည့်သည့်စနစ်", color="#F5B041", weight=ft.FontWeight.BOLD),
                *cards,
            ], spacing=10),
            bgcolor="#121A26",
            padding=12,
            border_radius=10,
            margin=ft.margin.only(bottom=12),
        )

    def render_all():
        match_list_col.controls.clear()
        if is_admin_mode:
            match_list_col.controls.append(build_admin_panel())
        for m in matches:
            match_list_col.controls.append(build_match_card(m))
        slip_count_text.value = f"ရွေးထားသော ပွဲစဉ် {len(selections)}/{MAX_MIX_LEGS}"
        slip_details_col.controls.clear()
        for s in selections:
            slip_details_col.controls.append(ft.Container(
                content=ft.Row([
                    ft.Text(f"• {s.match_label} — [{s.bet_type}: {s.line_value}]", size=12, color=ft.Colors.WHITE, expand=True),
                    ft.IconButton(icon=ft.Icons.CLOSE, icon_size=16, icon_color="#E74C3C", on_click=lambda e, mid=s.match_id: remove_selection(mid)),
                ]),
                bgcolor="#192434",
                padding=ft.padding.symmetric(horizontal=8, vertical=2),
                border_radius=6,
            ))
        if len(selections) < MIN_MIX_LEGS:
            warning_text.value = "အနည်းဆုံး ၃ သင်း ရွေးပါ"
            warning_text.color = "#E74C3C"
        page.update()

    def toggle_admin():
        nonlocal is_admin_mode
        is_admin_mode = not is_admin_mode
        render_all()

    header = ft.Container(
        content=ft.Row([
            ft.Column([
                ft.Text("ရွှေအိုး", size=18, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE),
                ft.Text("555 Mix & BD Board", size=12, color="#B8D8BA"),
            ], spacing=2, expand=True),
            ft.Column([ft.Text("user01", size=12, color="#CFE8D2"), balance_text], horizontal_alignment=ft.CrossAxisAlignment.END, spacing=2),
            ft.OutlinedButton("Admin" if not is_admin_mode else "User", on_click=lambda e: toggle_admin()),
        ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
        bgcolor="#1E6F50",
        padding=ft.padding.symmetric(horizontal=14, vertical=12),
    )

    bottom_bar = ft.Container(
        content=ft.Column([
            slip_details_col,
            ft.Row([
                slip_count_text,
                ft.OutlinedButton("ရှင်းမည်", on_click=lambda e: clear_all()),
            ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
            ft.Row([
                stake_input,
                ft.ElevatedButton("တင်မည်", on_click=lambda e: place_bet(), height=48),
            ], spacing=10),
            ft.Row([warning_text], alignment=ft.MainAxisAlignment.CENTER),
        ], spacing=8, tight=True),
        bgcolor="#111924",
        padding=12,
    )

    page.add(ft.Column([header, ft.Container(content=match_list_col, padding=14, expand=True), bottom_bar], spacing=0, expand=True))
    render_all()


# ============================================================
# ENTRYPOINT (APP_MODE: fastapi | flet | both)
# ============================================================
if __name__ == "__main__":
    mode = os.getenv("APP_MODE", "fastapi").strip().lower()
    if mode == "flet":
        ft.app(target=flet_main)
    elif mode == "both":
        threading.Thread(target=lambda: ft.app(target=flet_main), daemon=True).start()
        import uvicorn
        uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
    else:
        import uvicorn
        uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
