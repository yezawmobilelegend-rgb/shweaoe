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
MIX_CASHBACK_RATE = 0.05
YZM_TAX_RATE = 0.18
BD_TAX_RATE = 0.05
AUTO_DELETE_DAYS = 7
MAX_BALANCE_LIMIT = 10_000_000

ADMIN_PIN = os.getenv("SHWEAOE_ADMIN_PIN", "ye+pan=shwepoehwlar")
ADMIN_COOKIE_NAME = "shweaoe_admin_session"
USER_COOKIE_NAME = "shweaoe_user_session"
USER_SESSION_DAYS = 90
ADMIN_SESSION_DAYS = 90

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
# DATABASE (SUPABASE POSTGRES)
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


def cleanup_old_records(conn) -> dict:
    """Delete slips/ledger/notifications older than AUTO_DELETE_DAYS (7 days)."""
    cutoff = (datetime.now() - timedelta(days=AUTO_DELETE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    c1 = conn.execute("DELETE FROM slips WHERE created_at < ?", (cutoff,))
    c2 = conn.execute("DELETE FROM ledger WHERE created_at < ?", (cutoff,))
    c3 = conn.execute("DELETE FROM notifications WHERE created_at < ?", (cutoff,))
    conn.execute("DELETE FROM user_sessions WHERE expires_at <= ?", (now_str(),))
    conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now_str(),))
    return {"slips_deleted": c1.rowcount, "ledger_deleted": c2.rowcount, "notifs_deleted": c3.rowcount, "cutoff": cutoff}


def praise_message_for_payout(amount: float) -> str:
    if amount >= 500_000:
        return "🔥 ရှယ်ပေါက်ကြီးပါ! ဒီလိုခြေစွမ်းမျိုးနဲ့ နောက်တစ်ပွဲလည်း ဆက်လှန်လိုက်ပါ။"
    if amount >= 100_000:
        return "🎉 အမိုက်စား မောင်းပေါက်ပါပြီ! ခံစားချက်ကောင်းနေတုန်း နောက်တစ်ပွဲ ထပ်ဆွဲကြည့်ပါ။"
    if amount >= 30_000:
        return "👏 လက်ရာမြောက်တယ်! ပြားစား/ပြားရှုံးကြားက ထွက်လာတဲ့ အမြတ်လေး — နောက်မောင်းတစ်ခု ထပ်စမ်းကြည့်ပါ။"
    return "✨ မောင်းမကျိုးဘဲ ထွက်လာပြီ! နောက်တစ်ခါလည်း စိတ်ကြိုက်အသင်းတွဲပြီး ထပ်ထိုးကြည့်ပါ။"


# ============================================================
# 555 AUTO CALCULATION ENGINE
# ============================================================
def _tail_to_frac(tail: int) -> float:
    if tail == 50:
        return 0.5
    if tail in (20, 25):
        return 0.25
    if tail in (75, 80):
        return 0.75
    if tail in (90, 10, 60):
        return 0.0
    if tail < 100:
        return round(tail / 100.0, 2)
    return 0.0


def _parse_hdp_line(text: str) -> float:
    if not text:
        return 0.0
    t = str(text).strip().replace(" ", "")
    if t in ("-", "", "="):
        return 0.0
    m = re.match(r"^-(\d+)$", t)
    if m:
        tail = int(m.group(1))
        return -_tail_to_frac(tail)
    m = re.match(r"^(\d+)([+-])(\d+)$", t)
    if m:
        whole = int(m.group(1))
        tail = int(m.group(3))
        mag = whole + _tail_to_frac(tail)
        return -mag
    try:
        v = float(t)
        return v if v < 0 else -v
    except ValueError:
        return 0.0


def _parse_ou_line(text: str) -> float:
    if not text:
        return 2.5
    t = str(text).strip().replace(" ", "")
    if t in ("-", "", "="):
        return 2.5
    m = re.match(r"^(\d+)([+-])(\d+)$", t)
    if m:
        whole = int(m.group(1))
        tail = int(m.group(3))
        if tail in (90, 80, 10, 60, 70, 85, 95):
            return float(whole)
        frac = _tail_to_frac(tail)
        return whole + frac if m.group(2) == "+" else whole - frac
    try:
        return float(t)
    except ValueError:
        return 2.5


def _eval_diff(diff: float) -> tuple[str, float]:
    if diff >= 0.5 - 1e-6:
        return "WIN", 0.0
    if abs(diff - 0.25) < 0.01:
        return "PLUS_PCT", 50.0
    if abs(diff) < 0.01:
        return "DRAW", 0.0
    if abs(diff + 0.25) < 0.01:
        return "MINUS_PCT", 50.0
    if diff <= -0.5 + 1e-6:
        return "LOSE", 0.0
    if diff > 0:
        return "WIN", 0.0
    if diff < 0:
        return "LOSE", 0.0
    return "DRAW", 0.0


def evaluate_leg(leg: dict, row: dict) -> tuple[str, float]:
    if not row:
        return "PENDING", 0.0
    if int(row.get("is_finished") or 0) != 1:
        return "PENDING", 0.0
    hs = row.get("home_score")
    as_ = row.get("away_score")
    if hs is None or as_ is None:
        return "PENDING", 0.0
    hs = int(hs)
    as_ = int(as_)
    market = (leg.get("market") or "").upper()
    pick = (leg.get("pick") or "").upper()
    if market == "HDP":
        hcap = _parse_hdp_line(row.get("hdp_text") or "")
        diff = (hs - as_) + hcap
        if pick == "HOME":
            return _eval_diff(diff)
        if pick == "AWAY":
            return _eval_diff(-diff)
    elif market == "OU":
        line = _parse_ou_line(row.get("ou_text") or "")
        diff = (hs + as_) - line
        if pick == "OVER":
            return _eval_diff(diff)
        if pick == "UNDER":
            return _eval_diff(-diff)
    return "PENDING", 0.0


def calc_yzm_legs(stake: float, legs: list[dict], tax_rate: float = YZM_TAX_RATE) -> dict:
    if stake <= 0 or not legs:
        return {"broken": False, "subtotal": 0.0, "tax": 0.0, "net": 0.0}
    subtotal = float(stake)
    for leg in legs:
        outcome = (leg.get("outcome") or "PENDING").upper()
        pct = float(leg.get("pct") or 0.0)
        if outcome == "LOSE":
            return {"broken": True, "subtotal": 0.0, "tax": 0.0, "net": 0.0}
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
    }


def calc_bd_payout(stake: float, odds: float = 1.95, tax_rate: float = BD_TAX_RATE) -> dict:
    gross = stake * odds
    tax = round(gross * tax_rate, 2)
    net = round(max(0.0, gross - tax), 2)
    return {"gross": round(gross, 2), "tax": tax, "net": net}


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


# ============================================================
# AUTO SETTLE ENGINE
# ============================================================
def auto_settle_row_slips(conn, row_id: int) -> int:
    row = conn.execute("SELECT * FROM board_rows WHERE id = ?", (row_id,)).fetchone()
    if not row:
        return 0
    row = dict(row)
    if int(row.get("is_finished") or 0) != 1 or row.get("home_score") is None or row.get("away_score") is None:
        return 0

    settled = 0
    slips = conn.execute(
        "SELECT * FROM slips WHERE status = 'PENDING' AND settled_credited = 0"
    ).fetchall()

    for slip_row in slips:
        slip = dict(slip_row)
        slip_id = int(slip["id"])
        user_id = int(slip["user_id"])
        stake = float(slip["stake"])
        legs = json.loads(slip["legs_json"])
        if not legs:
            continue

        touched = any(str(l.get("row_id")) == str(row_id) for l in legs)
        if not touched:
            continue

        if slip["slip_type"] == "BD":
            leg = legs[0]
            if str(leg.get("row_id")) != str(row_id):
                continue
            outcome, pct = evaluate_leg(leg, row)
            if outcome == "PENDING":
                continue
            leg["outcome"] = outcome
            leg["pct"] = pct
            odds = float(leg.get("odds") or 1.95)

            if outcome in ("WIN", "PLUS_PCT", "MINUS_PCT"):
                bd = calc_bd_payout(stake, odds, BD_TAX_RATE)
                mult = 1.0 if outcome == "WIN" else (1.0 + pct / 100.0 if outcome == "PLUS_PCT" else max(0.0, 1.0 - pct / 100.0))
                net = round(bd["net"] * mult, 2)
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                record_ledger(conn, user_id, "BD_WIN_CREDIT", net, f"BD Slip #{slip_id} auto {outcome}")
                conn.execute(
                    "UPDATE slips SET status='WIN', legs_json=?, gross_payout=?, tax_amount=?, net_payout=?, settled_credited=1, settled_at=? WHERE id=?",
                    (json.dumps(legs, ensure_ascii=False), bd["gross"], bd["tax"], net, now_str(), slip_id),
                )
                add_notification(conn, "BD_WIN", "BD ပေါက်ပါပြီ", f"Slip #{slip_id} — {net:,.0f} ကျပ် ရရှိပါပြီ။")
            elif outcome == "DRAW":
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (stake, user_id))
                record_ledger(conn, user_id, "BD_PUSH_REFUND", stake, f"BD Slip #{slip_id} push refund")
                conn.execute(
                    "UPDATE slips SET status='DRAW', legs_json=?, net_payout=?, settled_credited=1, settled_at=? WHERE id=?",
                    (json.dumps(legs, ensure_ascii=False), stake, now_str(), slip_id),
                )
            else:
                conn.execute(
                    "UPDATE slips SET status='LOSE', legs_json=?, net_payout=0, settled_credited=0, settled_at=? WHERE id=?",
                    (json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                )
            settled += 1

        elif slip["slip_type"] == "MIX":
            row_map = {}
            for l in legs:
                rid = int(l.get("row_id") or 0)
                if rid not in row_map:
                    r = conn.execute("SELECT * FROM board_rows WHERE id = ?", (rid,)).fetchone()
                    row_map[rid] = dict(r) if r else None

            all_finished = True
            for l in legs:
                rid = int(l.get("row_id") or 0)
                r = row_map.get(rid)
                if not r or int(r.get("is_finished") or 0) != 1 or r.get("home_score") is None:
                    all_finished = False
                    break
                outcome, pct = evaluate_leg(l, r)
                l["outcome"] = outcome
                l["pct"] = pct

            if not all_finished:
                conn.execute(
                    "UPDATE slips SET legs_json = ? WHERE id = ?",
                    (json.dumps(legs, ensure_ascii=False), slip_id),
                )
                continue

            yzm = calc_yzm_legs(stake, legs, YZM_TAX_RATE)
            if yzm["broken"]:
                conn.execute(
                    "UPDATE slips SET status='LOSE', legs_json=?, gross_payout=0, tax_amount=0, net_payout=0, praise_text='', settled_credited=0, settled_at=? WHERE id=?",
                    (json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                )
            else:
                net = yzm["net"]
                praise = praise_message_for_payout(net)
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                record_ledger(conn, user_id, "MIX_WIN_CREDIT", net, f"MIX Slip #{slip_id} YZM auto-credited")
                conn.execute(
                    "UPDATE slips SET status='WIN', legs_json=?, gross_payout=?, tax_amount=?, net_payout=?, praise_text=?, settled_credited=1, settled_at=? WHERE id=?",
                    (json.dumps(legs, ensure_ascii=False), yzm["subtotal"], yzm["tax"], net, praise, now_str(), slip_id),
                )
                add_notification(conn, "MIX_WIN", "မောင်းပေါက်ပါပြီ", f"Slip #{slip_id} — {net:,.0f} ကျပ် ရရှိပါပြီ။")
            settled += 1

    return settled


def auto_settle_all(conn) -> int:
    total = 0
    rows = conn.execute(
        "SELECT id FROM board_rows WHERE is_finished = 1 AND home_score IS NOT NULL AND away_score IS NOT NULL"
    ).fetchall()
    for r in rows:
        total += auto_settle_row_slips(conn, int(r["id"]))
    return total


# ============================================================
# VAPID / WEB PUSH
# ============================================================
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
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_sessions (
                        token TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL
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
            return
        except Exception as e:
            last_err = e
            print(f"DB init attempt {attempt+1} failed: {e}")
            time.sleep(2)
    raise RuntimeError(f"Database initialization failed: {last_err}")


init_db()


# ============================================================
# BACKGROUND 7-DAY CLEANUP TASK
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
        await asyncio.sleep(3600)  # run every hour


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


# ============================================================
# HTML + SW ROUTES
# ============================================================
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
        slips = conn.execute(
            "SELECT * FROM slips WHERE status IN ('WIN','LOSE','DRAW')"
        ).fetchall()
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
                if s["status"] == "WIN":
                    info["plus"] += float(s["net_payout"] or 0)
                elif s["status"] == "LOSE":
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
# SLIPS PLACEMENT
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
            yzm = calc_yzm_legs(stake, legs_dict, YZM_TAX_RATE)
            cashback_amt = round(stake * MIX_CASHBACK_RATE, 2)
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
            odds = float(leg.get("odds") or 1.95)
            bd = calc_bd_payout(stake, odds, BD_TAX_RATE)
            cashback_amt = 0.0
            gross_amt = bd["gross"]
            tax_amt = bd["tax"]
            net_amt = bd["net"]
            slip_type = "BD"
        else:
            raise HTTPException(status_code=400, detail="Invalid mode")

        conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (stake, user_id))
        record_ledger(conn, user_id, "BET_DEBIT", -stake, f"{slip_type} stake deducted")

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
        "slip_id": slip_id, "cashback_amount": cashback_amt,
        "bonus_amount": cashback_amt, "tax_amount": tax_amt, "net_payout": net_amt,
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
# SCORE SYNC + BOARD ROW UPDATES
# ============================================================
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
    settled_total = 0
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
                if finished:
                    settled_total += auto_settle_row_slips(conn, int(row["id"]))
        if updated > 0:
            add_notification(conn, "SCORE_SYNC", "Score Update", f"API မှ ပွဲစဉ် {updated} ပွဲ၏ Goal Score များ ဖြည့်သွင်းပြီးပါပြီ။")

    await broadcast_event("board_updated", {"count": updated, "settled": settled_total})
    if settled_total > 0:
        await broadcast_event("slip_settled", {"auto_count": settled_total})
        await broadcast_event("user_updated", {"auto_settle": settled_total})
    return {"updated": updated, "settled": settled_total}


@app.post("/api/admin/auto-settle")
async def api_auto_settle(_: None = Depends(require_admin)):
    with get_conn() as conn:
        total = auto_settle_all(conn)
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
            settled = auto_settle_row_slips(conn, row_id)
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
# MANUAL SETTLE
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

        if credited == 1 and new_status != "WIN":
            prev_credit = float(slip["net_payout"])
            conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (prev_credit, user_id))
            record_ledger(conn, user_id, "REVERT_CREDIT", -prev_credit, f"Slip #{slip_id} reverted")
            credited = 0

        if slip["slip_type"] == "MIX":
            yzm = calc_yzm_legs(stake, legs, YZM_TAX_RATE)
            if yzm["broken"] or new_status == "LOSE":
                conn.execute(
                    "UPDATE slips SET status='LOSE', legs_json=?, gross_payout=0, tax_amount=0, net_payout=0, praise_text='', settled_credited=0, settled_at=? WHERE id=?",
                    (json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                )
                result = {"ok": True, "status": "LOSE"}
            elif new_status == "WIN":
                net = yzm["net"]
                praise = praise_message_for_payout(net)
                if credited == 0:
                    conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                    record_ledger(conn, user_id, "MIX_WIN_CREDIT", net, f"Slip #{slip_id} YZM credited")
                conn.execute(
                    "UPDATE slips SET status='WIN', legs_json=?, gross_payout=?, tax_amount=?, net_payout=?, praise_text=?, settled_credited=1, settled_at=? WHERE id=?",
                    (json.dumps(legs, ensure_ascii=False), yzm["subtotal"], yzm["tax"], net, praise, now_str(), slip_id),
                )
                result = {"ok": True, "status": "WIN", "net_payout": net, "praise": praise}
            else:
                conn.execute(
                    "UPDATE slips SET status=?, legs_json=?, settled_credited=0, settled_at=? WHERE id=?",
                    (new_status, json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                )
                result = {"ok": True, "status": new_status}
        else:
            leg = legs[0]
            odds = float(leg.get("odds") or 1.95)
            bd = calc_bd_payout(stake, odds, BD_TAX_RATE)
            if new_status == "WIN":
                net = bd["net"]
                if credited == 0:
                    conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                    record_ledger(conn, user_id, "BD_WIN_CREDIT", net, f"Slip #{slip_id} BD credited")
                conn.execute(
                    "UPDATE slips SET status='WIN', tax_amount=?, net_payout=?, settled_credited=1, settled_at=? WHERE id=?",
                    (bd["tax"], net, now_str(), slip_id),
                )
                result = {"ok": True, "status": "WIN", "net_payout": net}
            elif new_status == "DRAW":
                if credited == 0:
                    conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (stake, user_id))
                    record_ledger(conn, user_id, "BD_PUSH_REFUND", stake, f"Slip #{slip_id} push refund")
                conn.execute(
                    "UPDATE slips SET status='DRAW', net_payout=?, settled_credited=1, settled_at=? WHERE id=?",
                    (stake, now_str(), slip_id),
                )
                result = {"ok": True, "status": "DRAW"}
            else:
                conn.execute(
                    "UPDATE slips SET status=?, legs_json=?, settled_credited=0, settled_at=? WHERE id=?",
                    (new_status, json.dumps(legs, ensure_ascii=False), now_str(), slip_id),
                )
                result = {"ok": True, "status": new_status}

    await broadcast_event("slip_settled", {"slip_id": slip_id, "status": result.get("status")})
    if target_user_id:
        await broadcast_event("user_updated", {"user_id": target_user_id})
    return result


# ============================================================
# ADMIN SUMMARY (Daily & Weekly MIX/BD + Net)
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
    stats["slip_count"] += 1
    status = (s.get("status") or "PENDING").upper()
    slip_type = (s.get("slip_type") or "").upper()
    stake = float(s.get("stake") or 0)
    net_payout = float(s.get("net_payout") or 0)
    cashback = float(s.get("bonus_amount") or 0) if slip_type == "MIX" else 0.0

    plus = net_payout if status == "WIN" else 0.0
    minus = stake if status == "LOSE" else 0.0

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

    # User net (+ is win, - is lose)
    stats["net_user"] = round(stats["total_plus"] - stats["total_minus"], 2)
    # Admin/House net (collected minus paid out minus cashback)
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

        # Daily
        d = daily_map.get(date_key)
        if not d:
            d = _empty_stats()
            d["date"] = date_key
            daily_map[date_key] = d
        _accumulate_slip(d, s)

        # Weekly (ISO week Mon-Sun)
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
# USER & ADMIN STATEMENTS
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
# SETTINGS + ADMIN NOTIFY + PUSH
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
