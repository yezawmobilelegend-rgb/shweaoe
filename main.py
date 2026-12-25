import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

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
            print(f"Generated PWA icon: {out.name}")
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
    # 555 format: [whole][+/-][percent] or plain [whole]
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
# API FIXTURE HELPERS
# ============================================================
def normalize_fixture(fx: dict) -> dict:
    """Handle both API-Sports nested format and flat format."""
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
    """ISO8601 UTC → Myanmar local HH:MM"""
    if not date_str:
        return "TBD"
    try:
        s = date_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        mm = dt + timedelta(hours=6, minutes=30)
        return mm.strftime("%H:%M")
    except Exception:
        return "TBD"


def _translate_team_name(conn, api_name: str) -> str:
    """API English name → local Burmese name (alias table)."""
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


# ============================================================
# VAPID / WEB PUSH
# ============================================================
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
            print(f"WebPushException status={code}: {str(e)[:200]}")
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
        sent, dead = await asyncio.to_thread(_do_webpush_send, subs, title, message, priv)
        print(f"Push sent={sent}, dead={len(dead)}")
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
                # === team_aliases ===
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS team_aliases (
                        id SERIAL PRIMARY KEY,
                        local_name TEXT UNIQUE NOT NULL,
                        api_name TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT ''
                    )
                """)

                conn.execute("ALTER TABLE slips ADD COLUMN IF NOT EXISTS settled_at TEXT NOT NULL DEFAULT ''")
                conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT NOT NULL DEFAULT ''")
                conn.execute("ALTER TABLE boards ADD COLUMN IF NOT EXISTS is_locked INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE boards ADD COLUMN IF NOT EXISTS lock_reason TEXT NOT NULL DEFAULT ''")
                for col, ddl in [
                    ("home_score", "INTEGER"), ("away_score", "INTEGER"),
                    ("is_finished", "INTEGER NOT NULL DEFAULT 0"),
                    ("slot_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("external_fixture_id", "TEXT NOT NULL DEFAULT ''"),
                ]:
                    conn.execute(f"ALTER TABLE board_rows ADD COLUMN IF NOT EXISTS {col} {ddl}")
                for col, ddl in [
                    ("bonus_amount", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
                    ("praise_text", "TEXT NOT NULL DEFAULT ''"),
                    ("settled_credited", "INTEGER NOT NULL DEFAULT 0"),
                ]:
                    conn.execute(f"ALTER TABLE slips ADD COLUMN IF NOT EXISTS {col} {ddl}")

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
                    conn.execute(
                        "INSERT INTO users (username, password_hash, balance, note) VALUES (?, ?, ?, ?) ON CONFLICT (username) DO NOTHING",
                        ("user02", hash_password("123456"), 250000, "Demo account (pass: 123456)"),
                    )

                if int(conn.execute("SELECT COUNT(*) AS c FROM board_rows").fetchone()["c"]) == 0:
                    seed_rows = [
                        ("MIX", 1, "6:00", "-60", "ဖီအို", "ဘိုလော့နာ", "-", "3+90"),
                        ("MIX", 2, "7:00", "-50", "ဒမ်စတတ်", "ဂရုသာဖတ်", "-", "3+80"),
                        ("MIX", 3, "7:30", "1-20", "ဗယ်လီကာနို", "မာလာဂါ", "-", "3+10"),
                        ("MIX", 4, "8:30", "2+80", "ဘရိုက်တန်", "အစ်ဆွစ်", "-", "3-10"),
                        ("BD", 1, "7:00", "1-50", "PSG", "လိုင်ယွန်", "-", "4+20"),
                        ("BD", 2, "8:30", "1-80", "ဘိုင်ယန်", "ဟော့ဖန်ဟိန်း", "-", "4-20"),
                        ("BD", 3, "10:00", "0-50", "ရီးရဲလ်", "ဆိုစီဒက်", "-", "3+50"),
                    ]
                    for r in seed_rows:
                        conn.execute(
                            "INSERT INTO board_rows (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            r,
                        )

                if int(conn.execute("SELECT COUNT(*) AS c FROM notifications").fetchone()["c"]) == 0:
                    add_notification(
                        conn, "SYSTEM", "ရွှေအိုး Board",
                        f"{format_myanmar_date_label(today_str)} မောင်းနှင့် BD ဇယားများ အဆင်သင့်ဖြစ်ပါပြီ။",
                    )
            print("✅ Supabase DB initialized successfully")
            print(f"✅ YZ Engine loaded (tax_on_profit={YZ_TAX_ON_PROFIT})")
            return
        except Exception as e:
            last_err = e
            print(f"DB init attempt {attempt+1} failed: {e}")
            time.sleep(2)
    raise RuntimeError(f"Database initialization failed: {last_err}")


init_db()


# ============================================================
# BACKGROUND CLEANUP
# ============================================================
async def periodic_cleanup_loop():
    while True:
        try:
            with get_conn() as conn:
                res = cleanup_old_records(conn)
                if res["slips_deleted"] > 0:
                    print("🧹 Auto cleanup deleted:", res)
                    await broadcast_event("board_updated", {"cleanup": res})
        except Exception as e:
            print("Cleanup loop error:", e)
        await asyncio.sleep(3600)


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(periodic_cleanup_loop())


# ============================================================
# PYDANTIC MODELS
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

class CreateUserRequest(BaseModel):
    username: str
    password: str
    balance: float = 0.0
    note: str = ""

class ResetUserPasswordRequest(BaseModel):
    password: str

class UserLoginRequest(BaseModel):
    username: str
    password: str

class AdjustBalanceRequest(BaseModel):
    delta: float
    detail: str = "Admin adjust"

class SetBalanceRequest(BaseModel):
    balance: float
    note: Optional[str] = None

class BulkAppendRequest(BaseModel):
    time_text: str = "22:00"
    bulk_text: str

class UpdateRowRequest(BaseModel):
    time_text: Optional[str] = None
    hdp_text: Optional[str] = None
    away_hdp_text: Optional[str] = None
    ou_text: Optional[str] = None
    home: Optional[str] = None
    away: Optional[str] = None
    home_score: Optional[int] = None
    away_score: Optional[int] = None
    is_finished: Optional[int] = None
    slot_locked: Optional[int] = None
    external_fixture_id: Optional[str] = None

class PublishBoardRequest(BaseModel):
    board_date: Optional[str] = None
    rules_text: Optional[str] = None
    slot_time: Optional[str] = None

class SlotLockRequest(BaseModel):
    slot_time: str
    locked: bool
    announce: bool = True

class ApiConfigRequest(BaseModel):
    football_api_url: str = ""
    football_api_key: str = ""

class SettleSlipRequest(BaseModel):
    status: str
    legs: Optional[List[LegItem]] = None

class NotifyRequest(BaseModel):
    title: str
    message: str

class PushSubscriptionRequest(BaseModel):
    endpoint: str
    keys: dict

class AliasRequest(BaseModel):
    api_name: str
    local_name: str

class ImportPreviewRequest(BaseModel):
    board_type: str = "MIX"
    date: Optional[str] = None
    league_id: Optional[str] = None

class ImportSelectedRequest(BaseModel):
    board_type: str = "MIX"
    fixtures: List[dict]
    only_missing: bool = True


# ============================================================
# HTML + SW ROUTES (GET + HEAD supported for Render health checks)
# ============================================================
def _serve_html(filename: str) -> HTMLResponse:
    path = TEMPLATES_DIR / filename
    if not path.exists():
        try:
            files = [p.name for p in TEMPLATES_DIR.iterdir()]
        except Exception as e:
            files = [f"ERR: {e}"]
        raise HTTPException(
            status_code=404,
            detail=f"templates/{filename} not found. Dir={TEMPLATES_DIR}, files={files}",
        )
    return FileResponse(path, media_type="text/html; charset=utf-8")


@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    return {"ok": True}


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def user_portal():
    return _serve_html("index.html")


@app.api_route("/admin", methods=["GET", "HEAD"], response_class=HTMLResponse)
def admin_portal():
    return _serve_html("admin.html")


@app.api_route("/sw.js", methods=["GET", "HEAD"])
def serve_sw():
    path = STATIC_DIR / "sw.js"
    if not path.exists():
        raise HTTPException(status_code=404, detail="sw.js not found")
    return FileResponse(
        path, media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


# ============================================================
# SSE + DEBUG
# ============================================================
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
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            _subscribers.discard(queue)

    return StreamingResponse(
        event_generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@app.get("/api/debug/state")
def api_debug_state():
    with get_conn() as conn:
        counts = {
            "mix_rows": int(conn.execute("SELECT COUNT(*) c FROM board_rows WHERE board_type='MIX'").fetchone()["c"]),
            "bd_rows": int(conn.execute("SELECT COUNT(*) c FROM board_rows WHERE board_type='BD'").fetchone()["c"]),
            "users": int(conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]),
            "slips": int(conn.execute("SELECT COUNT(*) c FROM slips").fetchone()["c"]),
            "push_subs": int(conn.execute("SELECT COUNT(*) c FROM push_subscriptions").fetchone()["c"]),
            "aliases": int(conn.execute("SELECT COUNT(*) c FROM team_aliases").fetchone()["c"]),
        }
    return {
        "instance_id": INSTANCE_ID,
        "db": "supabase-postgres",
        "yz_engine": "active",
        "yz_tax_on_profit": YZ_TAX_ON_PROFIT,
        "counts": counts,
        "time": now_str(),
    }


@app.get("/api/debug/push")
def api_debug_push():
    with get_conn() as conn:
        subs = int(conn.execute("SELECT COUNT(*) c FROM push_subscriptions").fetchone()["c"])
        priv, pub = get_or_create_vapid_keys(conn)
    return {
        "webpush_available": WEBPUSH_AVAILABLE,
        "subscriptions": subs,
        "vapid_private_set": bool(priv),
        "vapid_public_prefix": (pub or "")[:16] + "...",
    }


# ============================================================
# ADMIN AUTH
# ============================================================
@app.post("/api/admin/login")
def api_admin_login(payload: AdminLoginRequest, request: Request, response: Response):
    if not secrets.compare_digest(payload.pin.strip(), ADMIN_PIN):
        raise HTTPException(status_code=401, detail="Admin Password မှားယွင်းနေပါသည်။")
    token = secrets.token_urlsafe(32)
    _ADMIN_TOKENS.add(token)
    expires = (datetime.now() + timedelta(days=ADMIN_SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO admin_sessions (token, expires_at) VALUES (?, ?) ON CONFLICT (token) DO UPDATE SET expires_at = EXCLUDED.expires_at",
            (token, expires),
        )
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=ADMIN_COOKIE_NAME, value=token, httponly=True,
        samesite="lax", secure=is_https, max_age=60 * 60 * 24 * ADMIN_SESSION_DAYS,
    )
    return {"ok": True}


@app.post("/api/admin/logout")
def api_admin_logout(request: Request, response: Response):
    token = request.cookies.get(ADMIN_COOKIE_NAME)
    if token:
        _ADMIN_TOKENS.discard(token)
        with get_conn() as conn:
            conn.execute("DELETE FROM admin_sessions WHERE token = ?", (token,))
    response.delete_cookie(ADMIN_COOKIE_NAME)
    return {"ok": True}


@app.get("/api/admin/session")
def api_admin_session(request: Request):
    return {"authenticated": _is_admin_request(request)}


@app.get("/api/admin/push-stats")
def api_admin_push_stats(_: None = Depends(require_admin)):
    with get_conn() as conn:
        subs = int(conn.execute("SELECT COUNT(*) c FROM push_subscriptions").fetchone()["c"])
    return {"subscriptions": subs, "webpush_available": WEBPUSH_AVAILABLE}


# ============================================================
# USER AUTH
# ============================================================
@app.post("/api/users/login")
def api_user_login(payload: UserLoginRequest, request: Request, response: Response):
    username = payload.username.strip()
    with get_conn() as conn:
        user = conn.execute(
            "SELECT id, username, password_hash, balance, note FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if not user or not verify_password(payload.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Username သို့မဟုတ် Password မှားယွင်းနေပါသည်။")
        token = secrets.token_urlsafe(32)
        expires = (datetime.now() + timedelta(days=USER_SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO user_sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user["id"], now_str(), expires),
        )
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=USER_COOKIE_NAME, value=token, httponly=True,
        samesite="lax", secure=is_https, max_age=60 * 60 * 24 * USER_SESSION_DAYS,
    )
    return {
        "id": user["id"], "username": user["username"],
        "balance": user["balance"], "note": user["note"],
    }


@app.get("/api/users/me")
def api_user_me(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not logged in")
    with get_conn() as conn:
        ledger_rows = conn.execute(
            "SELECT entry_type, amount, balance_after, detail, created_at FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT 8",
            (user["id"],),
        ).fetchall()
    user["recent_ledger"] = [dict(r) for r in ledger_rows]
    return user


@app.post("/api/users/logout")
def api_user_logout(request: Request, response: Response):
    token = request.cookies.get(USER_COOKIE_NAME)
    if token:
        with get_conn() as conn:
            conn.execute("DELETE FROM user_sessions WHERE token = ?", (token,))
    response.delete_cookie(USER_COOKIE_NAME)
    return {"ok": True}


# ============================================================
# NOTIFICATIONS + BOARDS + USERS
# ============================================================
@app.get("/api/notifications")
def api_notifications(limit: int = 20):
    with get_conn() as conn:
        cleanup_old_records(conn)
        rows = conn.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/boards/{board_type}")
def api_get_board(board_type: str, slot_time: Optional[str] = None):
    bt = board_type.upper()
    with get_conn() as conn:
        cleanup_old_records(conn)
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

        settled_map = {}
        slips = conn.execute("SELECT * FROM slips WHERE status IN ('WIN','WIN_PCT','LOSE','LOSE_PCT','DRAW')").fetchall()
        for s in slips:
            s = dict(s)
            try:
                legs = json.loads(s["legs_json"])
            except Exception:
                continue
            seen_rows = set()
            for l in legs:
                rid = str(l.get("row_id"))
                if rid in seen_rows:
                    continue
                seen_rows.add(rid)
                info = settled_map.setdefault(rid, {"count": 0, "plus": 0.0, "minus": 0.0})
                info["count"] += 1
                status = (s["status"] or "").upper()
                if status in ("WIN", "WIN_PCT"):
                    info["plus"] += float(s["net_payout"] or 0)
                elif status in ("LOSE", "LOSE_PCT"):
                    info["minus"] += float(s["stake"] or 0)

        result_rows = []
        for r in rows:
            rd = dict(r)
            info = settled_map.get(str(rd["id"]), {"count": 0, "plus": 0.0, "minus": 0.0})
            rd["settled_count"] = info["count"]
            rd["settled_plus"] = round(info["plus"], 2)
            rd["settled_minus"] = round(info["minus"], 2)
            result_rows.append(rd)
    return {"meta": dict(meta), "rows": result_rows}


@app.get("/api/users")
def api_get_users():
    with get_conn() as conn:
        rows = conn.execute("SELECT id, username, balance, note FROM users ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/users")
async def api_create_user(payload: CreateUserRequest, _: None = Depends(require_admin)):
    username = payload.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username is required")
    if len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="Password အနည်းဆုံး ၄ လုံး ထည့်ပါ။")
    if payload.balance < 0 or payload.balance > MAX_BALANCE_LIMIT:
        raise HTTPException(status_code=400, detail=f"Balance 0 မှ {MAX_BALANCE_LIMIT:,} ကျပ်အတွင်း ထည့်ပါ။")
    pw_hash = hash_password(payload.password)
    uid = None
    try:
        with get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, balance, note) VALUES (?, ?, ?, ?) RETURNING id",
                (username, pw_hash, float(payload.balance), payload.note.strip()),
            )
            uid = int(cur.fetchone()["id"])
            record_ledger(conn, uid, "OPENING_BALANCE", float(payload.balance), "Account created")
    except psycopg2.IntegrityError:
        raise HTTPException(status_code=400, detail="Username ရှိပြီးသား ဖြစ်နေပါတယ်။")
    await broadcast_event("user_updated", {"user_id": uid})
    return {"id": uid}


@app.delete("/api/users/{user_id}")
async def api_delete_user(user_id: int, _: None = Depends(require_admin)):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
    await broadcast_event("user_updated", {"deleted": user_id})
    return {"ok": True}


@app.post("/api/users/{user_id}/password")
async def api_reset_user_password(user_id: int, payload: ResetUserPasswordRequest, _: None = Depends(require_admin)):
    if len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="Password အနည်းဆုံး ၄ လုံး ထည့်ပါ။")
    pw_hash = hash_password(payload.password)
    with get_conn() as conn:
        cur = conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="User not found")
    await broadcast_event("user_updated", {"user_id": user_id})
    return {"ok": True}


@app.post("/api/users/{user_id}/balance")
async def api_adjust_balance(user_id: int, payload: AdjustBalanceRequest, _: None = Depends(require_admin)):
    entry_type = "MANUAL_TOPUP" if payload.delta >= 0 else "MANUAL_DEDUCT"
    with get_conn() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        new_bal = float(user["balance"]) + float(payload.delta)
        if new_bal < 0 or new_bal > MAX_BALANCE_LIMIT:
            raise HTTPException(status_code=400, detail=f"Balance 0 မှ {MAX_BALANCE_LIMIT:,} ကျပ်အတွင်း သာ ဖြစ်ရပါမည်။")
        conn.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, user_id))
        record_ledger(conn, user_id, entry_type, payload.delta, payload.detail)
        updated = conn.execute("SELECT id, username, balance, note FROM users WHERE id = ?", (user_id,)).fetchone()
        result = dict(updated)
    await broadcast_event("user_updated", {"user_id": user_id})
    return result


@app.post("/api/users/{user_id}/set-balance")
async def api_set_balance(user_id: int, payload: SetBalanceRequest, _: None = Depends(require_admin)):
    if payload.balance < 0 or payload.balance > MAX_BALANCE_LIMIT:
        raise HTTPException(status_code=400, detail=f"Balance 0 မှ {MAX_BALANCE_LIMIT:,} ကျပ်အတွင်း ထည့်ပါ။")
    with get_conn() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        delta = float(payload.balance) - float(user["balance"])
        conn.execute("UPDATE users SET balance = ? WHERE id = ?", (payload.balance, user_id))
        record_ledger(conn, user_id, "ADMIN_SET_BALANCE", delta, payload.note or f"Balance set to {payload.balance:,.0f}")
    await broadcast_event("user_updated", {"user_id": user_id})
    return {"ok": True, "balance": payload.balance}


# ============================================================
# SLIPS PLACEMENT (uses YZ Engine for potential payout)
# ============================================================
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
    slip_id = None
    cashback_amt = 0.0
    tax_amt = 0.0
    net_amt = 0.0
    gross_amt = 0.0

    with get_conn() as conn:
        cleanup_old_records(conn)
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        if stake <= 0 or stake > MAX_STAKE:
            raise HTTPException(status_code=400, detail=f"လောင်းကြေး 1 မှ {MAX_STAKE:,} ကျပ်အတွင်း ထည့်ပါ။")
        if stake > float(user["balance"]):
            raise HTTPException(status_code=400, detail="ငွေမလုံလောက်၍ တင်မရပါ။")

        if mode == "MIX":
            board = conn.execute("SELECT * FROM boards WHERE board_type = 'MIX'").fetchone()
            rules_text = board["rules_text"] if board else ""
            errs = validate_mix_legs(legs_dict, rules_text)
            if errs:
                raise HTTPException(status_code=400, detail=" | ".join(errs))
            # Validate all legs belong to MIX board
            for leg in legs_dict:
                r = conn.execute(
                    "SELECT board_type FROM board_rows WHERE id = ?",
                    (int(leg["row_id"]),),
                ).fetchone()
                if not r or (r["board_type"] or "").upper() != "MIX":
                    raise HTTPException(status_code=400, detail="မောင်းအတွက် MIX ဇယားက ပွဲများသာ ရွေးပါ။")

            # YZ Engine potential payout (all legs PENDING → ×2 each)
            payout = yz_calc_mix_payout(stake, legs_dict)
            cashback_amt = round(stake * MIX_CASHBACK_RATE, 2)
            gross_amt = payout["subtotal"]
            tax_amt = payout["tax"]
            net_amt = payout["net"]
            slip_type = "MIX"

        elif mode == "SINGLE":
            if len(legs_dict) != 1:
                raise HTTPException(status_code=400, detail="BD အတွက် ပွဲစဉ် ၁ ခုသာ ရွေးပါ။")
            leg = legs_dict[0]
            row = conn.execute("SELECT * FROM board_rows WHERE id = ?", (int(leg["row_id"]),)).fetchone()
            if not row or (row["board_type"] or "").upper() != "BD":
                raise HTTPException(status_code=400, detail="BD အတွက် BD ဇယားက ပွဲများသာ ရွေးပါ။")
            board = conn.execute("SELECT * FROM boards WHERE board_type = 'BD'").fetchone()
            if (board and int(board["is_locked"]) == 1) or (row and int(row["slot_locked"]) == 1):
                raise HTTPException(status_code=423, detail="ကြေး update ဖြစ်နေ၍ ခဏတာ တင်မရသေးပါ။")
            odds = float(leg.get("odds") or DEFAULT_BD_ODDS)

            # YZ Engine potential payout (potential WIN)
            payout = yz_calc_bd_payout(stake, odds, "WIN", 0.0)
            cashback_amt = 0.0
            gross_amt = payout["gross"]
            tax_amt = payout["tax"]
            net_amt = payout["net"]
            slip_type = "BD"

        else:
            raise HTTPException(status_code=400, detail="Invalid mode")

        # Deduct stake
        conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (stake, user_id))
        record_ledger(conn, user_id, "BET_DEBIT", -stake, f"{slip_type} stake deducted")

        # MIX cashback immediate
        if slip_type == "MIX" and cashback_amt > 0:
            conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (cashback_amt, user_id))
            record_ledger(conn, user_id, "MIX_CASHBACK_CREDIT", cashback_amt, f"MIX Slip 5% Cashback (immediate)")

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
        record_ledger(conn, user_id, "SLIP_CREATED", 0.0, f"Slip #{slip_id} ({slip_type}) placed")

    await broadcast_event("slip_placed", {"slip_id": slip_id, "user_id": user_id})
    await broadcast_event("user_updated", {"user_id": user_id})
    return {
        "slip_id": slip_id,
        "cashback_amount": cashback_amt,
        "bonus_amount": cashback_amt,
        "tax_amount": tax_amt,
        "net_payout": net_amt,
    }


@app.get("/api/slips")
def api_get_slips(request: Request, user_id: Optional[int] = Query(default=None)):
    current = get_current_user(request)
    if current:
        uid = int(current["id"])
    elif user_id is not None:
        uid = int(user_id)
    else:
        uid = None

    with get_conn() as conn:
        cleanup_old_records(conn)
        if uid is not None:
            rows = conn.execute(
                "SELECT s.*, COALESCE(u.username, 'user01') AS username FROM slips s LEFT JOIN users u ON s.user_id = u.id WHERE s.user_id = ? ORDER BY s.id DESC",
                (uid,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT s.*, COALESCE(u.username, 'user01') AS username FROM slips s LEFT JOIN users u ON s.user_id = u.id ORDER BY s.id DESC"
            ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["legs"] = json.loads(d["legs_json"])
        result.append(d)
    return result


# ============================================================
# SCORE SYNC (fetchall + YZ Engine settle for all matched rows)
# ============================================================
@app.post("/api/admin/sync-scores")
async def api_sync_scores(_: None = Depends(require_admin)):
    with get_conn() as conn:
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
    api_url = (cfg.get("football_api_url") or "").strip()
    api_key = (cfg.get("football_api_key") or "").strip()
    if not api_url:
        raise HTTPException(status_code=400, detail="Football API URL မထည့်ရသေးပါ။")

    raw_fixtures = await _fetch_api_fixtures(api_url, api_key)

    updated = 0
    settled_total = 0
    with get_conn() as conn:
        for raw_fx in raw_fixtures:
            fx = normalize_fixture(raw_fx)
            ext_id = fx["id"]
            home_name = fx["home"]
            away_name = fx["away"]
            home_score = fx["home_score"]
            away_score = fx["away_score"]
            finished = 1 if fx["finished"] else 0
            if home_score is None or away_score is None:
                continue

            # fetchall — update BOTH MIX and BD rows if same fixture is in both boards
            matched_rows = []
            if ext_id:
                matched_rows = conn.execute(
                    "SELECT * FROM board_rows WHERE external_fixture_id = ?", (ext_id,)
                ).fetchall()
            if not matched_rows and home_name and away_name:
                matched_rows = conn.execute(
                    "SELECT * FROM board_rows WHERE home = ? AND away = ?", (home_name, away_name)
                ).fetchall()

            for r in matched_rows:
                conn.execute(
                    "UPDATE board_rows SET home_score = ?, away_score = ?, is_finished = ? WHERE id = ?",
                    (int(home_score), int(away_score), finished, r["id"]),
                )
                updated += 1
                if finished:
                    # YZ Engine settle — each row settles its own board's slips
                    settled_total += yz_settle_row_slips(conn, int(r["id"]))

        if updated > 0:
            add_notification(
                conn, "SCORE_SYNC", "Score Update",
                f"API မှ ပွဲစဉ် {updated} row ၏ Goal Score များ ဖြည့်သွင်းပြီးပါပြီ။",
            )

    await broadcast_event("board_updated", {"count": updated, "settled": settled_total})
    if settled_total > 0:
        await broadcast_event("slip_settled", {"auto_count": settled_total})
        await broadcast_event("user_updated", {"auto_settle": settled_total})
    return {"updated": updated, "settled": settled_total}


@app.post("/api/admin/auto-settle")
async def api_auto_settle(_: None = Depends(require_admin)):
    with get_conn() as conn:
        total = yz_settle_all(conn)
    await broadcast_event("slip_settled", {"auto_count": total})
    await broadcast_event("user_updated", {"auto_settle": total})
    return {"ok": True, "settled": total}


@app.post("/api/admin/cleanup-now")
async def api_cleanup_now(_: None = Depends(require_admin)):
    with get_conn() as conn:
        res = cleanup_old_records(conn)
    await broadcast_event("board_updated", {"cleanup": res})
    return {"ok": True, "cleanup": res}


@app.post("/api/admin/boards/{board_type}/bulk")
async def api_bulk_append(board_type: str, payload: BulkAppendRequest, _: None = Depends(require_admin)):
    bt = board_type.upper()
    lines = [x.strip() for x in payload.bulk_text.splitlines() if x.strip()]
    if not lines:
        return {"added": 0}
    added_rows = []
    with get_conn() as conn:
        max_ord_row = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) AS m FROM board_rows WHERE board_type = ?", (bt,)
        ).fetchone()
        max_ord = int(max_ord_row["m"])
        for i, ln in enumerate(lines):
            p = parse_match_line(ln)
            cur = conn.execute(
                """
                INSERT INTO board_rows
                (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (bt, max_ord + i + 1, payload.time_text.strip(), p["hdp_text"], p["home"], p["away"], p["away_hdp_text"], p["ou_text"]),
            )
            added_rows.append(int(cur.fetchone()["id"]))
    await broadcast_event("board_updated", {"board": bt, "added": added_rows})
    return {"added": len(lines), "row_ids": added_rows}


@app.patch("/api/admin/boards/rows/{row_id}")
async def api_update_row(row_id: int, payload: UpdateRowRequest, _: None = Depends(require_admin)):
    settled = 0
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM board_rows WHERE id = ?", (row_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Row not found")
        fields = payload.model_dump(exclude_none=True)
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields.keys())
            vals = list(fields.values()) + [row_id]
            conn.execute(f"UPDATE board_rows SET {sets} WHERE id = ?", vals)
        updated = conn.execute("SELECT * FROM board_rows WHERE id = ?", (row_id,)).fetchone()
        if updated["is_finished"] and updated["home_score"] is not None and updated["away_score"] is not None:
            settled = yz_settle_row_slips(conn, row_id)
        result = dict(updated)
    await broadcast_event("board_updated", {"row_id": row_id, "settled": settled})
    if settled:
        await broadcast_event("slip_settled", {"auto_count": settled})
        await broadcast_event("user_updated", {"auto_settle": settled})
    return result


@app.delete("/api/admin/boards/rows/{row_id}")
async def api_delete_row(row_id: int, _: None = Depends(require_admin)):
    with get_conn() as conn:
        conn.execute("DELETE FROM board_rows WHERE id = ?", (row_id,))
    await broadcast_event("board_updated", {"deleted": row_id})
    return {"ok": True}


@app.post("/api/admin/boards/{board_type}/publish")
async def api_publish_board(board_type: str, payload: PublishBoardRequest, _: None = Depends(require_admin)):
    bt = board_type.upper()
    notif_payload = None
    board_date = ""
    with get_conn() as conn:
        board = conn.execute("SELECT * FROM boards WHERE board_type = ?", (bt,)).fetchone()
        if not board:
            raise HTTPException(status_code=404, detail="Board not found")
        board_date = (payload.board_date or board["board_date"]).strip()
        rules_text = payload.rules_text if payload.rules_text is not None else board["rules_text"]
        conn.execute(
            "UPDATE boards SET board_date = ?, rules_text = ?, is_locked = 0, lock_reason = '' WHERE board_type = ?",
            (board_date, rules_text, bt),
        )
        if bt == "BD" and payload.slot_time:
            conn.execute("UPDATE board_rows SET slot_locked = 0 WHERE board_type = 'BD' AND time_text = ?", (payload.slot_time.strip(),))
            add_notification(conn, "BD_RELEASE", "BD ကြေးထွက်ရှိပြီ", f"{payload.slot_time.strip()} BD ထွက်ရှိပါပြီ")
            notif_payload = {"title": "BD ကြေးထွက်ရှိပြီ", "message": f"{payload.slot_time.strip()} BD ထွက်ရှိပါပြီ"}
        elif bt == "MIX":
            label = format_myanmar_date_label(board_date)
            add_notification(conn, "MIX_RELEASE", "မောင်းဇယား ထွက်ရှိပြီ", f"{label} မောင်း ထွက်ရှိပါပြီ")
            notif_payload = {"title": "မောင်းဇယား ထွက်ရှိပြီ", "message": f"{label} မောင်း ထွက်ရှိပါပြီ"}

    await broadcast_event("board_updated", {"board": bt})
    if notif_payload:
        await broadcast_push(notif_payload["title"], notif_payload["message"])
        await broadcast_event("notification", notif_payload)
    return {"ok": True, "board_date": board_date}


@app.post("/api/admin/bd-slots/lock")
async def api_bd_slot_lock(payload: SlotLockRequest, _: None = Depends(require_admin)):
    slot = payload.slot_time.strip()
    locked_int = 1 if payload.locked else 0
    notif_payload = None
    with get_conn() as conn:
        conn.execute("UPDATE board_rows SET slot_locked = ? WHERE board_type = 'BD' AND time_text = ?", (locked_int, slot))
        if not payload.locked and payload.announce:
            add_notification(conn, "BD_RELEASE", "BD ကြေးထွက်ရှိပြီ", f"{slot} BD ထွက်ရှိပါပြီ")
            notif_payload = {"title": "BD ကြေးထွက်ရှိပြီ", "message": f"{slot} BD ထွက်ရှိပါပြီ"}

    await broadcast_event("board_updated", {"slot": slot, "locked": payload.locked})
    if notif_payload:
        await broadcast_push(notif_payload["title"], notif_payload["message"])
        await broadcast_event("notification", notif_payload)
    return {"ok": True, "slot_time": slot, "locked": payload.locked}


# ============================================================
# MANUAL SETTLE (YZ Engine)
# ============================================================
@app.post("/api/slips/{slip_id}/settle")
async def api_settle_slip(slip_id: int, payload: SettleSlipRequest, _: None = Depends(require_admin)):
    new_status = payload.status.upper()
    target_user_id = None
    result = {"ok": True, "status": new_status}
    with get_conn() as conn:
        slip = conn.execute("SELECT * FROM slips WHERE id = ?", (slip_id,)).fetchone()
        if not slip:
            raise HTTPException(status_code=404, detail="Slip not found")
        slip = dict(slip)
        user_id = int(slip["user_id"])
        target_user_id = user_id
        stake = float(slip["stake"])
        credited = int(slip["settled_credited"])
        legs = [l.model_dump() for l in payload.legs] if payload.legs else json.loads(slip["legs_json"])

        # Revert previous credit when changing status
        if credited == 1 and new_status not in ("WIN", "WIN_PCT", "DRAW", "LOSE_PCT", "MINUS_PCT"):
            prev_credit = float(slip["net_payout"])
            if prev_credit > 0:
                conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (prev_credit, user_id))
                record_ledger(conn, user_id, "REVERT_CREDIT", -prev_credit, f"Slip #{slip_id} reverted")
            credited = 0

        if slip["slip_type"] == "MIX":
            # Ensure all legs have outcome set
            for l in legs:
                if not l.get("outcome"):
                    l["outcome"] = "PENDING"

            payout = yz_calc_mix_payout(stake, legs)

            if new_status == "LOSE" or payout["broken"]:
                conn.execute(
                    """UPDATE slips SET status='LOSE', legs_json=?, gross_payout=0, tax_amount=0,
                       net_payout=0, praise_text='', settled_credited=0, settled_at=? WHERE id=?""",
                    (json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                )
                result = {"ok": True, "status": "LOSE"}

            elif new_status == "WIN":
                net = payout["net"]
                praise = yz_praise_message(payout["profit"] - payout["tax"], net_payout=net, stake=stake)
                if credited == 0:
                    conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                    record_ledger(
                        conn, user_id, "MIX_WIN_CREDIT", net,
                        f"Slip #{slip_id} YZM credited (profit {payout['profit']:,.0f}, tax {payout['tax']:,.0f})",
                    )
                conn.execute(
                    """UPDATE slips SET status='WIN', legs_json=?, gross_payout=?, tax_amount=?,
                       net_payout=?, praise_text=?, settled_credited=1, settled_at=? WHERE id=?""",
                    (
                        json.dumps(legs, ensure_ascii=False), payout["subtotal"], payout["tax"],
                        net, praise, now_str(), slip_id,
                    ),
                )
                result = {"ok": True, "status": "WIN", "net_payout": net, "praise": praise}

            else:
                conn.execute(
                    "UPDATE slips SET status=?, legs_json=?, settled_credited=0, settled_at=? WHERE id=?",
                    (new_status, json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                )
                result = {"ok": True, "status": new_status}

        else:  # BD
            leg = legs[0]
            odds = float(leg.get("odds") or DEFAULT_BD_ODDS)
            pct_val = float(leg.get("pct") or 0.0)

            # Determine outcome from new_status (or leg.outcome if new_status is generic)
            leg_outcome = (leg.get("outcome") or "").upper()

            if new_status == "WIN":
                # If leg.outcome is PLUS_PCT, treat as WIN_PCT
                if leg_outcome == "PLUS_PCT":
                    outcome_for_calc = "PLUS_PCT"
                else:
                    outcome_for_calc = "WIN"
            elif new_status == "LOSE":
                if leg_outcome == "MINUS_PCT":
                    outcome_for_calc = "MINUS_PCT"
                else:
                    outcome_for_calc = "LOSE"
            elif new_status == "DRAW":
                outcome_for_calc = "DRAW"
            elif new_status == "WIN_PCT":
                outcome_for_calc = "PLUS_PCT"
            elif new_status in ("LOSE_PCT", "MINUS_PCT"):
                outcome_for_calc = "MINUS_PCT"
            elif new_status == "PENDING":
                outcome_for_calc = "PENDING"
            else:
                outcome_for_calc = new_status

            if outcome_for_calc == "PENDING":
                conn.execute(
                    "UPDATE slips SET status='PENDING', legs_json=?, settled_credited=0, settled_at=? WHERE id=?",
                    (json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                )
                result = {"ok": True, "status": "PENDING"}
            else:
                payout = yz_calc_bd_payout(stake, odds, outcome_for_calc, pct_val)
                final_status = payout["outcome"]
                net = payout["net"]

                if final_status in ("WIN", "WIN_PCT"):
                    if credited == 0:
                        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                        record_ledger(
                            conn, user_id, f"BD_{final_status}_CREDIT", net,
                            f"Slip #{slip_id} BD {final_status} (profit {payout['profit']:,.0f}, tax {payout['tax']:,.0f})",
                        )
                    conn.execute(
                        """UPDATE slips SET status=?, tax_amount=?, net_payout=?,
                           settled_credited=1, settled_at=? WHERE id=?""",
                        (final_status, payout["tax"], net, now_str(), slip_id),
                    )
                    result = {"ok": True, "status": final_status, "net_payout": net}

                elif final_status == "LOSE_PCT":
                    if credited == 0:
                        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                        record_ledger(
                            conn, user_id, "BD_LOSE_PCT_REFUND", net,
                            f"Slip #{slip_id} BD LOSE {pct_val:.0f}% (loss {payout['loss']:,.0f}, refund {net:,.0f})",
                        )
                    conn.execute(
                        """UPDATE slips SET status='LOSE_PCT', tax_amount=0, net_payout=?,
                           settled_credited=1, settled_at=? WHERE id=?""",
                        (net, now_str(), slip_id),
                    )
                    result = {"ok": True, "status": "LOSE_PCT", "net_payout": net}

                elif final_status == "DRAW":
                    if credited == 0:
                        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (stake, user_id))
                        record_ledger(conn, user_id, "BD_PUSH_REFUND", stake, f"Slip #{slip_id} push refund")
                    conn.execute(
                        """UPDATE slips SET status='DRAW', net_payout=?, settled_credited=1, settled_at=? WHERE id=?""",
                        (stake, now_str(), slip_id),
                    )
                    result = {"ok": True, "status": "DRAW"}

                else:  # LOSE
                    conn.execute(
                        """UPDATE slips SET status='LOSE', legs_json=?, settled_credited=0, settled_at=? WHERE id=?""",
                        (json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                    )
                    result = {"ok": True, "status": "LOSE"}

    await broadcast_event("slip_settled", {"slip_id": slip_id, "status": result.get("status")})
    if target_user_id:
        await broadcast_event("user_updated", {"user_id": target_user_id})
    return result


# ============================================================
# ADMIN SUMMARY (Daily & Weekly)
# ============================================================
def _empty_stats():
    return {
        "slip_count": 0,
        "mix_count": 0, "mix_plus": 0.0, "mix_minus": 0.0, "mix_cashback": 0.0, "mix_net": 0.0,
        "bd_count": 0, "bd_plus": 0.0, "bd_minus": 0.0, "bd_net": 0.0,
        "total_plus": 0.0, "total_minus": 0.0, "total_cashback": 0.0,
        "net_user": 0.0, "net_admin": 0.0,
    }


def _accumulate_slip(stats: dict, s: dict):
    """Accumulate slip into stats — user POV: plus=gain, minus=loss."""
    status = (s.get("status") or "PENDING").upper()
    slip_type = (s.get("slip_type") or "").upper()
    stake = float(s.get("stake") or 0)
    net_payout = float(s.get("net_payout") or 0)
    cashback = float(s.get("bonus_amount") or 0) if slip_type == "MIX" else 0.0

    if status == "WIN" or status == "WIN_PCT":
        plus = max(0.0, net_payout - stake)
        minus = 0.0
    elif status == "LOSE":
        plus = 0.0
        minus = stake
    elif status == "LOSE_PCT":
        plus = 0.0
        minus = max(0.0, stake - net_payout)
    elif status == "DRAW":
        plus = 0.0
        minus = 0.0
    else:  # PENDING or invalid
        plus = 0.0
        minus = 0.0

    stats["slip_count"] += 1
    stats["total_plus"] += plus
    stats["total_minus"] += minus
    stats["total_cashback"] += cashback

    if slip_type == "MIX":
        stats["mix_count"] += 1
        stats["mix_plus"] += plus
        stats["mix_minus"] += minus
        stats["mix_cashback"] += cashback
    elif slip_type == "BD":
        stats["bd_count"] += 1
        stats["bd_plus"] += plus
        stats["bd_minus"] += minus

    stats["net_user"] = round(stats["total_plus"] - stats["total_minus"], 2)
    stats["net_admin"] = round(stats["total_minus"] - stats["total_plus"] - stats["total_cashback"], 2)
    stats["mix_net"] = round(stats["mix_minus"] - stats["mix_plus"] - stats["mix_cashback"], 2)
    stats["bd_net"] = round(stats["bd_minus"] - stats["bd_plus"], 2)


@app.get("/api/admin/summary")
def api_admin_summary(_: None = Depends(require_admin)):
    with get_conn() as conn:
        cleanup_old_records(conn)
        slips = conn.execute("SELECT * FROM slips ORDER BY id DESC").fetchall()

    daily_map = {}
    weekly_map = {}

    for row in slips:
        s = dict(row)
        date_key = (s.get("created_at") or "")[:10]
        if not date_key:
            continue

        d = daily_map.get(date_key)
        if not d:
            d = _empty_stats()
            d["date"] = date_key
            daily_map[date_key] = d
        _accumulate_slip(d, s)

        try:
            dt = datetime.strptime(date_key, "%Y-%m-%d")
            iso_year, iso_week, iso_wd = dt.isocalendar()
            week_key = f"{iso_year}-W{iso_week:02d}"
            monday = dt - timedelta(days=iso_wd - 1)
            sunday = monday + timedelta(days=6)
            week_label = f"{monday.strftime('%d/%m')} - {sunday.strftime('%d/%m/%Y')}"
        except Exception:
            week_key = date_key
            week_label = date_key
            monday = dt
            sunday = dt

        w = weekly_map.get(week_key)
        if not w:
            w = _empty_stats()
            w["week"] = week_key
            w["week_label"] = week_label
            w["start_date"] = monday.strftime("%Y-%m-%d")
            w["end_date"] = sunday.strftime("%Y-%m-%d")
            weekly_map[week_key] = w
        _accumulate_slip(w, s)

    daily_list = sorted(daily_map.values(), key=lambda x: x["date"], reverse=True)
    weekly_list = sorted(weekly_map.values(), key=lambda x: x["start_date"], reverse=True)

    return {
        "daily": daily_list,
        "weekly": weekly_list,
        "auto_delete_days": AUTO_DELETE_DAYS,
        "generated_at": now_str(),
    }


# ============================================================
# STATEMENTS
# ============================================================
def _build_user_statements(conn, user_id: int) -> dict:
    slips = conn.execute(
        "SELECT * FROM slips WHERE user_id = ? ORDER BY id DESC", (user_id,)
    ).fetchall()

    rows_map = {}
    for rr in conn.execute("SELECT * FROM board_rows").fetchall():
        rows_map[int(rr["id"])] = dict(rr)

    dates_map = {}
    for s in slips:
        s = dict(s)
        try:
            legs = json.loads(s["legs_json"])
        except Exception:
            legs = []
        enriched = []
        for l in legs:
            rid = int(l.get("row_id") or 0)
            row = rows_map.get(rid)
            enriched.append({
                **l,
                "ft_score": f"{row['home_score']}-{row['away_score']}" if row and row.get("is_finished") and row.get("home_score") is not None else None,
                "home": row.get("home") if row else "",
                "away": row.get("away") if row else "",
                "time_text": row.get("time_text") if row else "",
            })
        status = s["status"]
        plus_amt = float(s["net_payout"]) if status == "WIN" else 0.0
        minus_amt = float(s["stake"]) if status == "LOSE" else 0.0
        date_key = (s["created_at"] or "")[:10]
        d = dates_map.setdefault(date_key, {"date": date_key, "slips": [], "plus_total": 0.0, "minus_total": 0.0})
        d["slips"].append({
            "id": s["id"], "slip_type": s["slip_type"], "status": status,
            "stake": float(s["stake"]), "bonus_amount": float(s["bonus_amount"] or 0),
            "tax_amount": float(s["tax_amount"] or 0), "net_payout": float(s["net_payout"] or 0),
            "praise_text": s["praise_text"] or "",
            "created_at": s["created_at"], "settled_at": s.get("settled_at") or "",
            "legs": enriched, "plus": plus_amt, "minus": minus_amt,
        })
        d["plus_total"] += plus_amt
        d["minus_total"] += minus_amt

    dates = sorted(dates_map.values(), key=lambda x: x["date"], reverse=True)

    ledger_rows = conn.execute(
        "SELECT * FROM ledger WHERE user_id = ? ORDER BY id DESC", (user_id,)
    ).fetchall()
    ledger_map = {}
    for lr in ledger_rows:
        lr = dict(lr)
        dk = (lr["created_at"] or "")[:10]
        g = ledger_map.setdefault(dk, {"date": dk, "entries": []})
        g["entries"].append(lr)
    ledger_dates = sorted(ledger_map.values(), key=lambda x: x["date"], reverse=True)

    return {"dates": dates, "ledger_dates": ledger_dates}


@app.get("/api/statements")
def api_user_statements(request: Request):
    current = require_user(request)
    with get_conn() as conn:
        cleanup_old_records(conn)
        return _build_user_statements(conn, int(current["id"]))


@app.get("/api/admin/statements")
def api_admin_statements(_: None = Depends(require_admin)):
    with get_conn() as conn:
        cleanup_old_records(conn)
        slips = conn.execute(
            "SELECT s.*, COALESCE(u.username, 'user01') AS username FROM slips s LEFT JOIN users u ON s.user_id = u.id ORDER BY s.id DESC"
        ).fetchall()
        rows_map = {int(r["id"]): dict(r) for r in conn.execute("SELECT * FROM board_rows").fetchall()}

        dates_map = {}
        users_today = {}
        today_key = datetime.now().strftime("%Y-%m-%d")

        for s_row in slips:
            s = dict(s_row)
            try:
                legs = json.loads(s["legs_json"])
            except Exception:
                legs = []
            enriched = []
            for l in legs:
                rid = int(l.get("row_id") or 0)
                row = rows_map.get(rid)
                enriched.append({
                    **l,
                    "ft_score": f"{row['home_score']}-{row['away_score']}" if row and row.get("is_finished") and row.get("home_score") is not None else None,
                    "home": row.get("home") if row else "",
                    "away": row.get("away") if row else "",
                    "time_text": row.get("time_text") if row else "",
                })
            status = s["status"]
            plus_amt = float(s["net_payout"]) if status == "WIN" else 0.0
            minus_amt = float(s["stake"]) if status == "LOSE" else 0.0
            date_key = (s["created_at"] or "")[:10]
            d = dates_map.setdefault(date_key, {
                "date": date_key, "slips": [], "plus_total": 0.0, "minus_total": 0.0,
                "mix_count": 0, "bd_count": 0, "mix_plus": 0.0, "mix_minus": 0.0,
                "bd_plus": 0.0, "bd_minus": 0.0, "users": {}
            })
            item = {
                "id": s["id"], "username": s["username"], "user_id": s["user_id"],
                "slip_type": s["slip_type"], "status": status,
                "stake": float(s["stake"]), "net_payout": float(s["net_payout"] or 0),
                "created_at": s["created_at"], "settled_at": s.get("settled_at") or "",
                "legs": enriched, "plus": plus_amt, "minus": minus_amt,
            }
            d["slips"].append(item)
            d["plus_total"] += plus_amt
            d["minus_total"] += minus_amt
            if s["slip_type"] == "MIX":
                d["mix_count"] += 1
                d["mix_plus"] += plus_amt
                d["mix_minus"] += minus_amt
            else:
                d["bd_count"] += 1
                d["bd_plus"] += plus_amt
                d["bd_minus"] += minus_amt

            uname = s["username"]
            ud = d["users"].setdefault(uname, {"plus": 0.0, "minus": 0.0, "count": 0, "mix_plus": 0.0, "mix_minus": 0.0, "bd_plus": 0.0, "bd_minus": 0.0})
            ud["plus"] += plus_amt
            ud["minus"] += minus_amt
            ud["count"] += 1
            if s["slip_type"] == "MIX":
                ud["mix_plus"] += plus_amt
                ud["mix_minus"] += minus_amt
            else:
                ud["bd_plus"] += plus_amt
                ud["bd_minus"] += minus_amt

            if date_key == today_key:
                u = users_today.setdefault(uname, {"plus": 0.0, "minus": 0.0, "count": 0, "mix_plus": 0.0, "mix_minus": 0.0, "bd_plus": 0.0, "bd_minus": 0.0})
                u["plus"] += plus_amt
                u["minus"] += minus_amt
                u["count"] += 1
                if s["slip_type"] == "MIX":
                    u["mix_plus"] += plus_amt
                    u["mix_minus"] += minus_amt
                else:
                    u["bd_plus"] += plus_amt
                    u["bd_minus"] += minus_amt

        dates = sorted(dates_map.values(), key=lambda x: x["date"], reverse=True)
        return {"dates": dates, "users_today": users_today}


# ============================================================
# SETTINGS + NOTIFY + PUSH
# ============================================================
@app.get("/api/admin/settings")
def api_get_settings(_: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


@app.post("/api/admin/settings")
async def api_save_settings(payload: ApiConfigRequest, _: None = Depends(require_admin)):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('football_api_url', ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (payload.football_api_url.strip(),),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('football_api_key', ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (payload.football_api_key.strip(),),
        )
    return {"ok": True}


@app.post("/api/admin/notify")
async def api_admin_notify(payload: NotifyRequest, _: None = Depends(require_admin)):
    title = payload.title.strip() or "ရွှေအိုး"
    message = payload.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Message is required")
    with get_conn() as conn:
        add_notification(conn, "ADMIN", title, message)
    await broadcast_push(title, message)
    await broadcast_event("notification", {"title": title, "message": message})
    return {"ok": True}


@app.post("/api/admin/test-push")
async def api_test_push(_: None = Depends(require_admin)):
    await broadcast_push("စမ်းသပ် Notification", "ဒါက စမ်းသပ် Notification ဖြစ်ပါတယ်။")
    await broadcast_event("notification", {"title": "စမ်းသပ် Notification", "message": "ဒါက စမ်းသပ် Notification ဖြစ်ပါတယ်။"})
    return {"ok": True}


@app.get("/api/push/vapid-public")
def api_push_vapid_public():
    with get_conn() as conn:
        _, pub = get_or_create_vapid_keys(conn)
    return Response(content=pub or "", media_type="text/plain")


@app.post("/api/push/subscribe")
async def api_push_subscribe(payload: PushSubscriptionRequest):
    keys = payload.keys or {}
    p256dh = keys.get("p256dh") or ""
    auth = keys.get("auth") or ""
    if not payload.endpoint or not p256dh or not auth:
        raise HTTPException(status_code=400, detail="Invalid subscription")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO push_subscriptions (endpoint, p256dh, auth, created_at) VALUES (?, ?, ?, ?) ON CONFLICT (endpoint) DO UPDATE SET p256dh=EXCLUDED.p256dh, auth=EXCLUDED.auth, created_at=EXCLUDED.created_at",
            (payload.endpoint, p256dh, auth, now_str()),
        )
    return {"ok": True}


@app.post("/api/push/unsubscribe")
async def api_push_unsubscribe(payload: dict):
    endpoint = payload.get("endpoint") or ""
    if endpoint:
        with get_conn() as conn:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
    return {"ok": True}


# ============================================================
# TEAM ALIASES
# ============================================================
@app.get("/api/admin/aliases")
def api_get_aliases(_: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM team_aliases ORDER BY local_name ASC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/admin/aliases")
async def api_add_alias(payload: AliasRequest, _: None = Depends(require_admin)):
    api_name = payload.api_name.strip()
    local_name = payload.local_name.strip()
    if not api_name or not local_name:
        raise HTTPException(status_code=400, detail="api_name နှင့် local_name လိုအပ်ပါသည်။")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO team_aliases (local_name, api_name, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT (local_name) DO UPDATE SET api_name = EXCLUDED.api_name
            """,
            (local_name, api_name, now_str()),
        )
    return {"ok": True}


@app.delete("/api/admin/aliases/{alias_id}")
async def api_delete_alias(alias_id: int, _: None = Depends(require_admin)):
    with get_conn() as conn:
        conn.execute("DELETE FROM team_aliases WHERE id = ?", (alias_id,))
    return {"ok": True}


# ============================================================
# SELECTIVE IMPORT (Preview + Import Selected)
# ============================================================
@app.post("/api/admin/import-preview")
async def api_import_preview(payload: ImportPreviewRequest, _: None = Depends(require_admin)):
    bt = payload.board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="board_type must be MIX or BD")

    with get_conn() as conn:
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
    api_url = (cfg.get("football_api_url") or "").strip()
    api_key = (cfg.get("football_api_key") or "").strip()
    if not api_url:
        raise HTTPException(status_code=400, detail="Football API URL မထည့်ရသေးပါ။")

    raw_fixtures = await _fetch_api_fixtures(api_url, api_key, payload.date, payload.league_id)

    out = []
    with get_conn() as conn:
        existing_ids = {
            str(r["external_fixture_id"])
            for r in conn.execute(
                "SELECT external_fixture_id FROM board_rows WHERE board_type = ? AND external_fixture_id <> ''",
                (bt,),
            ).fetchall()
        }
        for raw in raw_fixtures:
            fx = normalize_fixture(raw)
            if not fx["id"]:
                continue
            out.append({
                "id": fx["id"],
                "home_api": fx["home"],
                "away_api": fx["away"],
                "home_local": _translate_team_name(conn, fx["home"]),
                "away_local": _translate_team_name(conn, fx["away"]),
                "time": kickoff_to_mm(fx["date"]),
                "finished": fx["finished"],
                "home_score": fx["home_score"],
                "away_score": fx["away_score"],
                "already_imported": fx["id"] in existing_ids,
            })
    out.sort(key=lambda x: x["time"])
    return {"board_type": bt, "fixtures": out, "count": len(out)}


@app.post("/api/admin/import-selected")
async def api_import_selected(payload: ImportSelectedRequest, _: None = Depends(require_admin)):
    bt = payload.board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="board_type must be MIX or BD")
    if not payload.fixtures:
        raise HTTPException(status_code=400, detail="ရွေးထားသော ပွဲစဉ် မရှိပါ။")

    added_rows = []
    skipped = 0

    with get_conn() as conn:
        existing_ids = {
            str(r["external_fixture_id"])
            for r in conn.execute(
                "SELECT external_fixture_id FROM board_rows WHERE board_type = ? AND external_fixture_id <> ''",
                (bt,),
            ).fetchall()
        }
        max_ord_row = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) AS m FROM board_rows WHERE board_type = ?", (bt,)
        ).fetchone()
        max_ord = int(max_ord_row["m"])

        for fx in payload.fixtures:
            ext_id = str(fx.get("id") or "").strip()
            if not ext_id:
                continue
            if payload.only_missing and ext_id in existing_ids:
                skipped += 1
                continue

            home_api = str(fx.get("home_api") or "").strip()
            away_api = str(fx.get("away_api") or "").strip()
            kickoff = str(fx.get("time") or "TBD").strip() or "TBD"

            home_local = _translate_team_name(conn, home_api) or "(Home)"
            away_local = _translate_team_name(conn, away_api) or "(Away)"

            max_ord += 1
            cur = conn.execute(
                """
                INSERT INTO board_rows
                (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text, external_fixture_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (bt, max_ord, kickoff, "-", home_local, away_local, "-", "-", ext_id),
            )
            new_id = int(cur.fetchone()["id"])
            added_rows.append({
                "row_id": new_id,
                "id": ext_id,
                "home": home_local,
                "away": away_local,
                "time": kickoff,
            })
            existing_ids.add(ext_id)

    await broadcast_event("board_updated", {"board": bt, "imported": len(added_rows)})
    return {"ok": True, "board_type": bt, "added": len(added_rows), "skipped": skipped, "rows": added_rows}


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, workers=1)
