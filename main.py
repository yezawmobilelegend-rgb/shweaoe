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

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

MAX_STAKE = 100_000
MIN_MIX_LEGS = 3
MAX_MIX_LEGS = 7
MIX_BONUS_RATE = 0.05
YZM_TAX_RATE = 0.18
BD_TAX_RATE = 0.05
AUTO_DELETE_DAYS = 7
MAX_BALANCE_LIMIT = 10_000_000  # 100 သိန်း

ADMIN_PIN = os.getenv("SHWEAOE_ADMIN_PIN", "ye+pan=shwepoehwlar")
ADMIN_COOKIE_NAME = "shweaoe_admin_session"
_ADMIN_TOKENS: set[str] = set()
_subscribers: set[asyncio.Queue] = set()
INSTANCE_ID = secrets.token_hex(4)

MYANMAR_DAYS = [
    "တနင်္လာနေ့", "အင်္ဂါနေ့", "ဗုဒ္ဓဟူးနေ့", "ကြာသပတေးနေ့",
    "သောကြာနေ့", "စနေနေ့", "တနင်္ဂနွေနေ့",
]

DEFAULT_RULES_MIX = (
    "စည်းကမ်းချက်များ\n"
    "• မောင်း (3–7 သင်း) · YZM Formula (18% အကောက်) · Max Limit 100,000 MMK\n"
    "• ဂိုးပေါင်းချည်း ရွေးမရပါ — ဘော်ဒီ/HDP အနည်းဆုံး ၁ သင်း ပါရမည်\n"
    "• မောင်းထိုးကြေး၏ 5% Bonus ပြသပေးမည် (အကောင့်မှ မူလထိုးကြေးသာ နှုတ်သည်)"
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


# ---------- PostgreSQL / Supabase Connection ----------
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL environment variable is required. "
        "Copy your Supabase PostgreSQL Connection Pooler URI into Render Environment."
    )
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)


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
        DATABASE_URL,
        cursor_factory=RealDictCursor,
        sslmode="require",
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


# ---------- PWA Icons ----------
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


# ---------- Manifest Routes ----------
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


# ---------- Helpers ----------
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
    m = re.match(r"^(.*?)\s+([+-]?\d*(?:[+-]\d+|=))$", left)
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


def cleanup_old_slips(conn):
    cutoff = (datetime.now() - timedelta(days=AUTO_DELETE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("DELETE FROM slips WHERE created_at < ?", (cutoff,))


def praise_message_for_payout(amount: float) -> str:
    if amount >= 500_000:
        return "🔥 ရှယ်ပေါက်ကြီးပါ! ဒီလိုခြေစွမ်းမျိုးနဲ့ နောက်တစ်ပွဲလည်း ဆက်လှန်လိုက်ပါ။"
    if amount >= 100_000:
        return "🎉 အမိုက်စား မောင်းပေါက်ပါပြီ! ခံစားချက်ကောင်းနေတုန်း နောက်တစ်ပွဲ ထပ်ဆွဲကြည့်ပါ။"
    if amount >= 30_000:
        return "👏 လက်ရာမြောက်တယ်! ပြားစား/ပြားရှုံးကြားက ထွက်လာတဲ့ အမြတ်လေး — နောက်မောင်းတစ်ခု ထပ်စမ်းကြည့်ပါ။"
    return "✨ မောင်းမကျိုးဘဲ ထွက်လာပြီ! နောက်တစ်ခါလည်း စိတ်ကြိုက်အသင်းတွဲပြီး ထပ်ထိုးကြည့်ပါ။"


def calc_yzm_legs(stake: float, legs: list[dict], tax_rate: float = YZM_TAX_RATE) -> dict:
    if stake <= 0 or not legs:
        return {"broken": False, "subtotal": 0.0, "tax": 0.0, "net": 0.0, "bonus": stake * MIX_BONUS_RATE}
    subtotal = float(stake)
    for leg in legs:
        outcome = (leg.get("outcome") or "PENDING").upper()
        pct = float(leg.get("pct") or 0.0)
        if outcome == "LOSE":
            return {"broken": True, "subtotal": 0.0, "tax": 0.0, "net": 0.0, "bonus": stake * MIX_BONUS_RATE}
        if outcome == "WIN":
            subtotal *= 2.0
        elif outcome == "PLUS_PCT":
            subtotal *= 1.0 + (pct / 100.0)
        elif outcome == "MINUS_PCT":
            subtotal *= max(0.0, 1.0 - (pct / 100.0))
        elif outcome == "DRAW":
            subtotal *= 1.0
        else:
            subtotal *= 2.0
    tax = subtotal * tax_rate
    net = subtotal - tax
    return {
        "broken": False,
        "subtotal": round(subtotal, 2),
        "tax": round(tax, 2),
        "net": round(net, 2),
        "bonus": round(stake * MIX_BONUS_RATE, 2),
    }


def calc_bd_payout(stake: float, tax_rate: float = BD_TAX_RATE) -> dict:
    tax = round(stake * tax_rate, 2)
    net = round(max(0.0, stake - tax), 2)
    return {"tax": tax, "net": net}


def validate_mix_legs(legs: list[dict], rules_text: str = "") -> list[str]:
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


# ---------- VAPID / Web Push ----------
def _generate_vapid_keys() -> tuple[str, str]:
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


def get_or_create_vapid_keys(conn) -> tuple[str, str]:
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


def _do_webpush_send(subs: list[dict], title: str, message: str, private_key: str) -> tuple[int, list[str]]:
    if not WEBPUSH_AVAILABLE or not private_key:
        print("WebPush unavailable or private key missing")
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
        print("broadcast_push skipped: WEBPUSH_AVAILABLE False")
        return
    try:
        with get_conn() as conn:
            subs = [dict(r) for r in conn.execute("SELECT endpoint, p256dh, auth FROM push_subscriptions").fetchall()]
            if not subs:
                print("No push subscriptions")
                return
            priv, _ = get_or_create_vapid_keys(conn)
        if not priv:
            print("No VAPID private key")
            return
        sent, dead = await asyncio.to_thread(_do_webpush_send, subs, title, message, priv)
        print(f"Push sent={sent}, dead={len(dead)}")
        if dead:
            with get_conn() as conn:
                for ep in dead:
                    conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (ep,))
    except Exception as e:
        print("Push broadcast error:", repr(e))


# ---------- SSE ----------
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


# ---------- DB Init ----------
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
                        settled_credited INTEGER NOT NULL DEFAULT 0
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
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                """)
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
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS admin_sessions (
                        token TEXT PRIMARY KEY,
                        expires_at TEXT NOT NULL
                    )
                """)

                # Safe migrations for existing tables
                for col, ddl in [
                    ("password_hash", "TEXT NOT NULL DEFAULT ''"),
                    ("balance", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
                ]:
                    conn.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col} {ddl}")
                for col, ddl in [
                    ("is_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("lock_reason", "TEXT NOT NULL DEFAULT ''"),
                ]:
                    conn.execute(f"ALTER TABLE boards ADD COLUMN IF NOT EXISTS {col} {ddl}")
                for col, ddl in [
                    ("home_score", "INTEGER"),
                    ("away_score", "INTEGER"),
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
                    ("football_api_url", ""),
                    ("football_api_key", ""),
                    ("yzm_tax_rate", str(YZM_TAX_RATE)),
                    ("bd_tax_rate", str(BD_TAX_RATE)),
                ]:
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
                        (k, v),
                    )

                if CRYPTO_AVAILABLE:
                    get_or_create_vapid_keys(conn)

                user_count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
                if int(user_count) == 0:
                    conn.execute(
                        "INSERT INTO users (username, password_hash, balance, note) VALUES (?, ?, ?, ?) ON CONFLICT (username) DO NOTHING",
                        ("user01", hash_password("123456"), 500000, "Demo account (pass: 123456)"),
                    )
                    conn.execute(
                        "INSERT INTO users (username, password_hash, balance, note) VALUES (?, ?, ?, ?) ON CONFLICT (username) DO NOTHING",
                        ("user02", hash_password("123456"), 250000, "Demo account (pass: 123456)"),
                    )

                row_count = conn.execute("SELECT COUNT(*) AS c FROM board_rows").fetchone()["c"]
                if int(row_count) == 0:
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
                            """
                            INSERT INTO board_rows
                            (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            r,
                        )

                notif_count = conn.execute("SELECT COUNT(*) AS c FROM notifications").fetchone()["c"]
                if int(notif_count) == 0:
                    add_notification(
                        conn, "SYSTEM", "ရွှေအိုး Board",
                        f"{format_myanmar_date_label(today_str)} မောင်းနှင့် BD ဇယားများ အဆင်သင့်ဖြစ်ပါပြီ။",
                    )
            print("✅ Supabase DB initialized successfully")
            return
        except Exception as e:
            last_err = e
            print(f"DB init attempt {attempt+1} failed: {e}")
            time.sleep(2)
    raise RuntimeError(f"Database initialization failed: {last_err}")


init_db()


# ---------- Pydantic Models ----------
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
    user_id: int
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


# ---------- HTML ----------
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


@app.get("/sw.js")
def serve_sw():
    path = STATIC_DIR / "sw.js"
    if not path.exists():
        raise HTTPException(status_code=404, detail="sw.js not found")
    return FileResponse(
        path,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


# ---------- SSE ----------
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
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# ---------- Debug ----------
@app.get("/api/debug/state")
def api_debug_state():
    with get_conn() as conn:
        counts = {
            "mix_rows": int(conn.execute("SELECT COUNT(*) c FROM board_rows WHERE board_type='MIX'").fetchone()["c"]),
            "bd_rows": int(conn.execute("SELECT COUNT(*) c FROM board_rows WHERE board_type='BD'").fetchone()["c"]),
            "users": int(conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]),
            "slips": int(conn.execute("SELECT COUNT(*) c FROM slips").fetchone()["c"]),
            "push_subs": int(conn.execute("SELECT COUNT(*) c FROM push_subscriptions").fetchone()["c"]),
        }
    return {"instance_id": INSTANCE_ID, "db": "supabase-postgres", "counts": counts, "time": now_str()}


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


# ---------- Admin Auth ----------
@app.post("/api/admin/login")
def api_admin_login(payload: AdminLoginRequest, request: Request, response: Response):
    if not secrets.compare_digest(payload.pin.strip(), ADMIN_PIN):
        raise HTTPException(status_code=401, detail="Admin Password မှားယွင်းနေပါသည်။")
    token = secrets.token_urlsafe(32)
    _ADMIN_TOKENS.add(token)
    expires = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO admin_sessions (token, expires_at) VALUES (?, ?) ON CONFLICT (token) DO UPDATE SET expires_at = EXCLUDED.expires_at",
            (token, expires),
        )
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=ADMIN_COOKIE_NAME, value=token, httponly=True,
        samesite="lax", secure=is_https, max_age=60 * 60 * 24 * 7,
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


# ---------- Notifications ----------
@app.get("/api/notifications")
def api_notifications(limit: int = 20):
    with get_conn() as conn:
        cleanup_old_slips(conn)
        rows = conn.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ---------- Boards ----------
@app.get("/api/boards/{board_type}")
def api_get_board(board_type: str, slot_time: Optional[str] = None):
    bt = board_type.upper()
    with get_conn() as conn:
        cleanup_old_slips(conn)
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
                "SELECT * FROM board_rows WHERE board_type = ? ORDER BY sort_order ASC, id ASC",
                (bt,),
            ).fetchall()
    return {"meta": dict(meta), "rows": [dict(r) for r in rows]}


# ---------- Users ----------
@app.get("/api/users")
def api_get_users():
    with get_conn() as conn:
        rows = conn.execute("SELECT id, username, balance, note FROM users ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/users/login")
def api_user_login(payload: UserLoginRequest):
    username = payload.username.strip()
    with get_conn() as conn:
        user = conn.execute(
            "SELECT id, username, password_hash, balance, note FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Username သို့မဟုတ် Password မှားယွင်းနေပါသည်။")
    return {"id": user["id"], "username": user["username"], "balance": user["balance"], "note": user["note"]}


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


# ---------- Slips ----------
@app.post("/api/slips")
async def api_place_slip(payload: PlaceSlipRequest):
    mode = payload.mode.upper()
    stake = float(payload.stake)
    legs_dict = [l.model_dump() for l in payload.legs]
    slip_id = None

    with get_conn() as conn:
        cleanup_old_slips(conn)
        user = conn.execute("SELECT * FROM users WHERE id = ?", (payload.user_id,)).fetchone()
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
            yzm = calc_yzm_legs(stake, legs_dict, YZM_TAX_RATE)
            bonus_amt = round(stake * MIX_BONUS_RATE, 2)
            gross_amt = yzm["subtotal"]
            tax_amt = yzm["tax"]
            net_amt = yzm["net"]
            slip_type = "MIX"
        elif mode == "SINGLE":
            if len(legs_dict) != 1:
                raise HTTPException(status_code=400, detail="BD အတွက် ပွဲစဉ် ၁ ခုသာ ရွေးပါ။")
            leg = legs_dict[0]
            row = conn.execute("SELECT * FROM board_rows WHERE id = ?", (int(leg["row_id"]),)).fetchone()
            board = conn.execute("SELECT * FROM boards WHERE board_type = 'BD'").fetchone()
            if (board and int(board["is_locked"]) == 1) or (row and int(row["slot_locked"]) == 1):
                raise HTTPException(status_code=423, detail="ကြေး update ဖြစ်နေ၍ ခဏတာ တင်မရသေးပါ။")
            bd = calc_bd_payout(stake, BD_TAX_RATE)
            bonus_amt = 0.0
            gross_amt = stake
            tax_amt = bd["tax"]
            net_amt = bd["net"]
            slip_type = "BD"
        else:
            raise HTTPException(status_code=400, detail="Invalid mode")

        conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (stake, payload.user_id))
        cur = conn.execute(
            """
            INSERT INTO slips
            (user_id, created_at, slip_type, stake, bonus_amount, gross_payout, tax_amount, net_payout, legs_json, status, praise_text, settled_credited)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', '', 0)
            RETURNING id
            """,
            (payload.user_id, now_str(), slip_type, stake, bonus_amt, gross_amt, tax_amt, net_amt, json.dumps(legs_dict, ensure_ascii=False)),
        )
        slip_id = int(cur.fetchone()["id"])
        record_ledger(conn, payload.user_id, "BET_DEBIT", -stake, f"Slip #{slip_id} ({slip_type}) stake deducted (Bonus display: {bonus_amt:,.0f})")

    await broadcast_event("slip_placed", {"slip_id": slip_id, "user_id": payload.user_id})
    await broadcast_event("user_updated", {"user_id": payload.user_id})
    return {"slip_id": slip_id, "bonus_amount": bonus_amt, "tax_amount": tax_amt, "net_payout": net_amt}


@app.get("/api/slips")
def api_get_slips(user_id: Optional[int] = Query(default=None)):
    with get_conn() as conn:
        cleanup_old_slips(conn)
        if user_id is not None:
            rows = conn.execute(
                "SELECT s.*, COALESCE(u.username, 'user01') AS username FROM slips s LEFT JOIN users u ON s.user_id = u.id WHERE s.user_id = ? ORDER BY s.id DESC",
                (user_id,),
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


# ---------- Settings ----------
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


# ---------- Score Sync ----------
@app.post("/api/admin/sync-scores")
async def api_sync_scores(_: None = Depends(require_admin)):
    with get_conn() as conn:
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
    api_url = (cfg.get("football_api_url") or "").strip()
    api_key = (cfg.get("football_api_key") or "").strip()
    if not api_url:
        raise HTTPException(status_code=400, detail="Football API URL မထည့်ရသေးပါ။")

    headers = {"x-apisports-key": api_key} if api_key else {}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(api_url, headers=headers)
        resp.raise_for_status()
        data = resp.json()

    fixtures = data.get("fixtures") if isinstance(data, dict) else data
    if not isinstance(fixtures, list):
        raise HTTPException(status_code=400, detail="API response format မကိုက်ညီပါ။")

    updated = 0
    with get_conn() as conn:
        for fx in fixtures:
            ext_id = str(fx.get("id") or "")
            home_name = (fx.get("home") or "").strip()
            away_name = (fx.get("away") or "").strip()
            home_score = fx.get("home_score")
            away_score = fx.get("away_score")
            finished = 1 if fx.get("finished") else 0
            if home_score is None or away_score is None:
                continue

            row = None
            if ext_id:
                row = conn.execute("SELECT * FROM board_rows WHERE external_fixture_id = ?", (ext_id,)).fetchone()
            if not row and home_name and away_name:
                row = conn.execute("SELECT * FROM board_rows WHERE home = ? AND away = ?", (home_name, away_name)).fetchone()
            if row:
                conn.execute(
                    "UPDATE board_rows SET home_score = ?, away_score = ?, is_finished = ? WHERE id = ?",
                    (int(home_score), int(away_score), finished, row["id"]),
                )
                updated += 1
                if finished and row["board_type"] == "BD":
                    _auto_settle_bd_row(conn, row["id"], int(home_score), int(away_score))

        if updated > 0:
            add_notification(conn, "SCORE_SYNC", "Score Update", f"API မှ ပွဲစဉ် {updated} ပွဲ၏ Goal Score များ အလိုအလျောက် ဖြည့်သွင်းပြီးပါပြီ။")

    await broadcast_event("board_updated", {"count": updated})
    return {"updated": updated}


def _auto_settle_bd_row(conn, row_id: int, home_score: int, away_score: int):
    slips = conn.execute("SELECT * FROM slips WHERE slip_type = 'BD' AND status = 'PENDING' AND settled_credited = 0").fetchall()
    for s in slips:
        legs = json.loads(s["legs_json"])
        if not legs or str(legs[0].get("row_id")) != str(row_id):
            continue
        leg = legs[0]
        pick = (leg.get("pick") or "").upper()
        total_goals = home_score + away_score
        won = False
        if pick == "HOME" and home_score > away_score:
            won = True
        elif pick == "AWAY" and away_score > home_score:
            won = True
        elif pick == "OVER" and total_goals >= 3:
            won = True
        elif pick == "UNDER" and total_goals < 3:
            won = True

        if won:
            net = float(s["net_payout"])
            conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, s["user_id"]))
            conn.execute("UPDATE slips SET status = 'WIN', settled_credited = 1 WHERE id = ?", (s["id"],))
            record_ledger(conn, s["user_id"], "BD_WIN_CREDIT", net, f"BD Slip #{s['id']} auto-settled WIN")
        else:
            conn.execute("UPDATE slips SET status = 'LOSE', settled_credited = 0 WHERE id = ?", (s["id"],))


# ---------- Board Rows ----------
@app.post("/api/admin/boards/{board_type}/bulk")
async def api_bulk_append(board_type: str, payload: BulkAppendRequest, _: None = Depends(require_admin)):
    bt = board_type.upper()
    lines = [x.strip() for x in payload.bulk_text.splitlines() if x.strip()]
    if not lines:
        return {"added": 0}
    added_rows = []
    with get_conn() as conn:
        max_ord_row = conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM board_rows WHERE board_type = ?", (bt,)).fetchone()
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
        if updated["board_type"] == "BD" and updated["is_finished"] and updated["home_score"] is not None and updated["away_score"] is not None:
            _auto_settle_bd_row(conn, row_id, int(updated["home_score"]), int(updated["away_score"]))
        result = dict(updated)
    await broadcast_event("board_updated", {"row_id": row_id})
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


# ---------- Slip Settlement ----------
@app.post("/api/slips/{slip_id}/settle")
async def api_settle_slip(slip_id: int, payload: SettleSlipRequest, _: None = Depends(require_admin)):
    new_status = payload.status.upper()
    target_user_id = None
    result = {"ok": True, "status": new_status}
    with get_conn() as conn:
        slip = conn.execute("SELECT * FROM slips WHERE id = ?", (slip_id,)).fetchone()
        if not slip:
            raise HTTPException(status_code=404, detail="Slip not found")

        user_id = int(slip["user_id"])
        target_user_id = user_id
        stake = float(slip["stake"])
        credited = int(slip["settled_credited"])
        legs = [l.model_dump() for l in payload.legs] if payload.legs else json.loads(slip["legs_json"])

        if credited == 1 and new_status != "WIN":
            prev_credit = float(slip["net_payout"])
            conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (prev_credit, user_id))
            record_ledger(conn, user_id, "REVERT_CREDIT", -prev_credit, f"Slip #{slip_id} reverted")
            credited = 0

        praise = ""
        if slip["slip_type"] == "MIX":
            yzm = calc_yzm_legs(stake, legs, YZM_TAX_RATE)
            if yzm["broken"] or new_status == "LOSE":
                conn.execute(
                    "UPDATE slips SET status = 'LOSE', legs_json = ?, gross_payout = 0, tax_amount = 0, net_payout = 0, praise_text = '', settled_credited = 0 WHERE id = ?",
                    (json.dumps(legs, ensure_ascii=False), slip_id),
                )
                result = {"ok": True, "status": "LOSE"}
            elif new_status == "WIN":
                net = yzm["net"]
                praise = praise_message_for_payout(net)
                if credited == 0:
                    conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                    record_ledger(conn, user_id, "MIX_WIN_CREDIT", net, f"Slip #{slip_id} YZM credited")
                conn.execute(
                    """
                    UPDATE slips
                    SET status = 'WIN', legs_json = ?, gross_payout = ?, tax_amount = ?, net_payout = ?, praise_text = ?, settled_credited = 1
                    WHERE id = ?
                    """,
                    (json.dumps(legs, ensure_ascii=False), yzm["subtotal"], yzm["tax"], net, praise, slip_id),
                )
                result = {"ok": True, "status": "WIN", "net_payout": net, "praise": praise}
            else:
                conn.execute(
                    "UPDATE slips SET status = ?, legs_json = ?, settled_credited = 0 WHERE id = ?",
                    (new_status, json.dumps(legs, ensure_ascii=False), slip_id),
                )
                result = {"ok": True, "status": new_status}
        else:
            bd = calc_bd_payout(stake, BD_TAX_RATE)
            if new_status == "WIN":
                net = bd["net"]
                if credited == 0:
                    conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                    record_ledger(conn, user_id, "BD_WIN_CREDIT", net, f"Slip #{slip_id} BD credited")
                conn.execute(
                    "UPDATE slips SET status = 'WIN', tax_amount = ?, net_payout = ?, settled_credited = 1 WHERE id = ?",
                    (bd["tax"], net, slip_id),
                )
                result = {"ok": True, "status": "WIN", "net_payout": net}
            else:
                conn.execute(
                    "UPDATE slips SET status = ?, legs_json = ?, settled_credited = 0 WHERE id = ?",
                    (new_status, json.dumps(legs, ensure_ascii=False), slip_id),
                )
                result = {"ok": True, "status": new_status}

    await broadcast_event("slip_settled", {"slip_id": slip_id, "status": result.get("status")})
    if target_user_id:
        await broadcast_event("user_updated", {"user_id": target_user_id})
    return result


# ---------- Admin Notify / Test Push ----------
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


# ---------- Push Subscription ----------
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
            """
            INSERT INTO push_subscriptions (endpoint, p256dh, auth, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (endpoint) DO UPDATE SET
                p256dh = EXCLUDED.p256dh,
                auth = EXCLUDED.auth,
                created_at = EXCLUDED.created_at
            """,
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
