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
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional
from zoneinfo import ZoneInfo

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
MAX_BD_STAKE = 500_000
MIN_MIX_LEGS = 3
MAX_MIX_LEGS = 7
MIX_CASHBACK_RATE = 0.05
AUTO_DELETE_DAYS = 7
MAX_BALANCE_LIMIT = 10_000_000
MIN_MONEY_TXN = 1_000
MAX_MONEY_TXN = 10_000_000
MIN_DEPOSIT_AMOUNT = 10_000
CLOSE_HOUR = 23
CLOSE_MINUTE = 0
AUTO_SYNC_INTERVAL_SEC = int(os.getenv("SHWEAOE_AUTO_SYNC_SEC", "60"))

ADMIN_PIN = os.getenv("SHWEAOE_ADMIN_PIN", "ye+pan=shwepoehwlar")
ADMIN_COOKIE_NAME = "shweaoe_admin_session"
USER_COOKIE_NAME = "shweaoe_user_session"
USER_SESSION_DAYS = 90
ADMIN_SESSION_DAYS = 90

MMT_TZ = ZoneInfo("Asia/Yangon")

_ADMIN_TOKENS: set = set()
_subscribers: set = set()
INSTANCE_ID = secrets.token_hex(4)
_DB_READY = threading.Event()
_SYNC_LOCK = asyncio.Lock()

MYANMAR_DAYS = [
    "တနင်္လာနေ့", "အင်္ဂါနေ့", "ဗုဒ္ဓဟူးနေ့", "ကြာသပတေးနေ့",
    "သောကြာနေ့", "စနေနေ့", "တနင်္ဂနွေနေ့",
]

DEFAULT_RULES_MIX = (
    "စည်းကမ်းချက်များ\n"
    "• မောင်း (3–7 သင်း) · YZM Formula (18% အကောက်) · Max Limit 100,000 MMK\n"
    "• ဂိုးပေါင်းချည်း ရွေးမရပါ — ဘော်ဒီ/HDP အနည်းဆုံး ၁ သင်း ပါရမည်\n"
    "• Cashback 5% ကို မောင်းတင်ချက်ချင်း အကောင့်ထဲ ထည့်ပေးမည်\n"
    "• ပွဲစတင်သည်နှင့် မောင်းတင်၍ မရတော့ပါ။\n"
    "• မောင်း ပိတ်ချိန် ည 11:00 ဖြစ်ပါသည်"
)

DEFAULT_RULES_BD = (
    "စည်းကမ်းချက်များ\n"
    "• BD (ဘော်ဒီ/ရိုးရိုး) Max Limit 500,000 MMK · Tax 5%\n"
    "• BD အများဆုံး limit ကို 500,000 ကျပ်။\n"
    "• ပွဲစတင်သည်နှင့် BD တင်၍ မရတော့ပါ။\n"
    "• BD ပိတ်ချိန် ည 11:00 ဖြစ်ပါသည်\n"
    "• ပွဲစဉ်ပြီးသည်နှင့် တစ်ပွဲချင်း အနိုင်အရှုံး တွက်ချက်ပေးမည်\n"
    "• ကြေးဖြည့်နေစဉ် ခဏတာ တင်မရပါ"
)

app = FastAPI(title="ရွှေအိုး - Mix & BD Board")
STATIC_DIR.mkdir(exist_ok=True)
TEMPLATES_DIR.mkdir(exist_ok=True)

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)


def _ensure_sslmode(url: str) -> str:
    if not url:
        return ""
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
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is missing on Render.")
    raw = psycopg2.connect(
        _ensure_sslmode(DATABASE_URL),
        cursor_factory=RealDictCursor,
        connect_timeout=8,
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
    except Exception:
        pass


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


def now_str() -> str:
    return datetime.now(MMT_TZ).strftime("%Y-%m-%d %H:%M:%S")


def normalize_api_date(date_str: Optional[str]) -> Optional[str]:
    if not date_str:
        return None
    raw = str(date_str).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return raw


def add_days_ymd(date_ymd: str, days: int) -> str:
    dt = datetime.strptime(date_ymd, "%Y-%m-%d").date() + timedelta(days=days)
    return dt.strftime("%Y-%m-%d")


def is_past_board_closing(board_date: Optional[str], now_dt: Optional[datetime] = None) -> bool:
    dt = now_dt or datetime.now(MMT_TZ)
    norm = normalize_api_date(board_date) or dt.strftime("%Y-%m-%d")
    try:
        y, m, d = [int(x) for x in norm.split("-")]
        close_dt = datetime(y, m, d, CLOSE_HOUR, CLOSE_MINUTE, 0, tzinfo=MMT_TZ)
    except Exception:
        close_dt = dt.replace(hour=CLOSE_HOUR, minute=CLOSE_MINUTE, second=0, microsecond=0)
    return dt >= close_dt


def get_row_kickoff_dt(row: dict) -> Optional[datetime]:
    iso = str(row.get("kickoff_iso") or "").strip()
    if iso:
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=MMT_TZ)
            return dt.astimezone(MMT_TZ)
        except Exception:
            pass

    md = normalize_api_date(row.get("match_date"))
    tt = str(row.get("time_text") or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", tt)
    if md and m:
        try:
            y, mo, d = [int(x) for x in md.split("-")]
            hh, mm = int(m.group(1)), int(m.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return datetime(y, mo, d, hh, mm, 0, tzinfo=MMT_TZ)
        except Exception:
            pass
    return None


def is_match_started(row: dict, now_dt: Optional[datetime] = None) -> bool:
    if int(row.get("is_finished") or 0) == 1:
        return True
    dt = now_dt or datetime.now(MMT_TZ)
    ko_dt = get_row_kickoff_dt(row)
    if ko_dt is not None:
        return dt >= ko_dt
    return False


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
    norm = normalize_api_date(date_str) or ""
    try:
        dt = datetime.strptime(norm, "%Y-%m-%d")
    except ValueError:
        dt = datetime.now(MMT_TZ)
    return f"{dt.strftime('%d/%m/%Y')}({MYANMAR_DAYS[dt.weekday()]})"


def _extract_line_and_team(text: str) -> tuple:
    t = " ".join((text or "").strip().split())
    if not t:
        return "", "-"
    m_end = re.match(r"^(.*?)\s*[\(\[]?(\d*[+-]\d+|\d+)[\)\]]?$", t)
    if m_end and m_end.group(1).strip():
        return m_end.group(1).strip(), m_end.group(2).strip()
    m_start = re.match(r"^[\(\[]?(\d*[+-]\d+|\d+)[\)\]]?\s+(.+)$", t)
    if m_start and m_start.group(2).strip():
        return m_start.group(2).strip(), m_start.group(1).strip()
    return t, "-"


def parse_match_line(line: str) -> dict:
    cleaned = " ".join((line or "").strip().split())
    parts = re.split(r"\s+(?:vs|v|VS|Vs)\s+", cleaned, maxsplit=1)
    if len(parts) != 2:
        home, hdp_text = _extract_line_and_team(cleaned)
        return {
            "hdp_text": hdp_text, "home": home, "away": "",
            "away_hdp_text": "-", "ou_text": "-",
            "hdp_side": "HOME" if hdp_text != "-" else "NONE",
        }
    left, right = parts[0].strip(), parts[1].strip()
    if "/" in right:
        away_raw, ou_raw = [x.strip() for x in right.split("/", 1)]
        ou_text = re.sub(r"^[\(\[]|[\)\]]$", "", ou_raw).strip() or "-"
    else:
        away_raw, ou_text = right, "-"
    home, hdp_text = _extract_line_and_team(left)
    away, away_hdp_text = _extract_line_and_team(away_raw)
    if hdp_text != "-" and away_hdp_text == "-":
        hdp_side = "HOME"
    elif away_hdp_text != "-" and hdp_text == "-":
        hdp_side = "AWAY"
    elif hdp_text != "-" and away_hdp_text != "-":
        hdp_side = "BOTH"
    else:
        hdp_side = "NONE"
    return {
        "hdp_text": hdp_text, "home": home, "away": away,
        "away_hdp_text": away_hdp_text, "ou_text": ou_text, "hdp_side": hdp_side,
    }


def record_ledger(conn, user_id: int, entry_type: str, amount: float, detail: str):
    row = conn.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
    bal = float(row["balance"]) if row else 0.0
    conn.execute(
        "INSERT INTO ledger (user_id, created_at, entry_type, amount, balance_after, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, now_str(), entry_type, amount, bal, detail),
    )


def add_notification(
    conn,
    kind: str,
    title: str,
    message: str,
    logo_url: str = "/static/logo.jpg",
    user_id: Optional[int] = None,
    is_admin: int = 0,
):
    conn.execute(
        "INSERT INTO notifications (kind, title, message, logo_url, created_at, user_id, is_admin) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (kind, title, message, logo_url, now_str(), user_id, int(is_admin)),
    )


def update_goal_score_log(conn, board_type: str = "MIX"):
    board = conn.execute("SELECT board_date FROM boards WHERE board_type = ?", (board_type,)).fetchone()
    board_date = board["board_date"] if board else datetime.now(MMT_TZ).strftime("%Y-%m-%d")
    rows = [dict(r) for r in conn.execute(
        "SELECT id, time_text, match_date, home, away, hdp_text, away_hdp_text, ou_text, home_score, away_score, is_finished "
        "FROM board_rows WHERE board_type = ? ORDER BY match_date ASC, sort_order ASC, id ASC",
        (board_type,)
    ).fetchall()]
    if not rows:
        return
    for r in rows:
        md = str(r.get("match_date") or "").strip()
        r["date_badge"] = f"{md[8:10]}/{md[5:7]}" if md and len(md) == 10 else ""
    is_completed = 1 if all(int(r.get("is_finished") or 0) == 1 for r in rows) else 0
    snapshot_json = json.dumps(rows, ensure_ascii=False)
    existing = conn.execute(
        "SELECT id FROM goal_score_logs WHERE board_type = ? AND board_date = ?",
        (board_type, board_date)
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE goal_score_logs SET snapshot_json = ?, is_completed = ?, updated_at = ? WHERE id = ?",
            (snapshot_json, is_completed, now_str(), existing["id"])
        )
    else:
        conn.execute(
            "INSERT INTO goal_score_logs (board_type, board_date, snapshot_json, is_completed, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (board_type, board_date, snapshot_json, is_completed, now_str(), now_str())
        )


def cleanup_old_records(conn) -> dict:
    now_mmt = datetime.now(MMT_TZ)
    cutoff_7d = (now_mmt - timedelta(days=AUTO_DELETE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_24h = (now_mmt - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    c1 = conn.execute("DELETE FROM slips WHERE created_at < ?", (cutoff_7d,))
    c2 = conn.execute("DELETE FROM ledger WHERE created_at < ?", (cutoff_7d,))
    c3 = conn.execute("DELETE FROM notifications WHERE created_at < ?", (cutoff_24h,))
    c4 = conn.execute("DELETE FROM goal_score_logs WHERE created_at < ?", (cutoff_7d,))
    conn.execute("DELETE FROM user_sessions WHERE expires_at <= ?", (now_str(),))
    conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now_str(),))
    return {
        "slips_deleted": c1.rowcount, "ledger_deleted": c2.rowcount,
        "notifs_deleted": c3.rowcount, "goal_logs_deleted": c4.rowcount,
        "cutoff_7d": cutoff_7d, "cutoff_24h": cutoff_24h,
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


def _build_league_label(country: str, name: str) -> str:
    c = " ".join((country or "").strip().split())
    n = " ".join((name or "").strip().split())
    if c and n:
        if n.lower().startswith(c.lower()):
            return n
        return f"{c} {n}"
    return n or c or "Other League"


def kickoff_to_mm_parts(date_str: str) -> tuple:
    raw = str(date_str or "").strip()
    if not raw:
        return "", "TBD", ""
    try:
        s = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        mm_dt = dt.astimezone(MMT_TZ)
        return mm_dt.strftime("%Y-%m-%d"), mm_dt.strftime("%H:%M"), mm_dt.isoformat()
    except Exception:
        m = re.search(r"(\d{2}:\d{2})", raw)
        return "", (m.group(1) if m else "TBD"), ""


def kickoff_to_mm(date_str: str) -> str:
    _, hm, _ = kickoff_to_mm_parts(date_str)
    return hm


def normalize_fixture(fx: dict) -> dict:
    if isinstance(fx.get("fixture"), dict):
        fixture_obj = fx["fixture"]
        teams_obj = fx.get("teams") or {}
        goals_obj = fx.get("goals") or {}
        league_obj = fx.get("league") or {}
        status_obj = fixture_obj.get("status") or {}
        short_status = str(status_obj.get("short") or "").upper()
        league_country = str(league_obj.get("country") or "").strip()
        league_name = str(league_obj.get("name") or "").strip()
        m_date, t_mm, iso_mm = kickoff_to_mm_parts(str(fixture_obj.get("date") or ""))
        return {
            "id": str(fixture_obj.get("id") or ""),
            "home": str((teams_obj.get("home") or {}).get("name") or "").strip(),
            "away": str((teams_obj.get("away") or {}).get("name") or "").strip(),
            "home_score": goals_obj.get("home"), "away_score": goals_obj.get("away"),
            "finished": short_status in ("FT", "AET", "PEN"),
            "date": str(fixture_obj.get("date") or ""),
            "match_date_mmt": m_date, "time_mmt": t_mm, "kickoff_iso": iso_mm,
            "league_id": str(league_obj.get("id") or ""), "league_name": league_name,
            "league_country": league_country, "league_label": _build_league_label(league_country, league_name),
        }
    league_country = str(fx.get("league_country") or "").strip()
    league_name = str(fx.get("league_name") or fx.get("league") or "").strip()
    m_date, t_mm, iso_mm = kickoff_to_mm_parts(str(fx.get("date") or ""))
    return {
        "id": str(fx.get("id") or ""),
        "home": str(fx.get("home") or "").strip(), "away": str(fx.get("away") or "").strip(),
        "home_score": fx.get("home_score"), "away_score": fx.get("away_score"),
        "finished": bool(fx.get("finished")), "date": str(fx.get("date") or ""),
        "match_date_mmt": m_date, "time_mmt": t_mm, "kickoff_iso": iso_mm,
        "league_id": str(fx.get("league_id") or ""), "league_name": league_name,
        "league_country": league_country,
        "league_label": str(fx.get("league_label") or _build_league_label(league_country, league_name)),
    }


def _load_alias_map(conn) -> dict:
    rows = conn.execute("SELECT api_name, local_name FROM team_aliases").fetchall()
    alias_map = {}
    for r in rows:
        api_key = str(r["api_name"] or "").strip().lower()
        local_val = str(r["local_name"] or "").strip()
        if api_key and local_val:
            alias_map[api_key] = local_val
    return alias_map


def _translate_team_name_mem(alias_map: dict, api_name: str) -> str:
    if not api_name:
        return api_name
    return alias_map.get(api_name.strip().lower(), api_name)


async def _fetch_api_fixtures(
    api_url: str, api_key: str,
    date: Optional[str] = None, league_id: Optional[str] = None, live: Optional[str] = None,
) -> list:
    base = (api_url or "").strip().rstrip("/")
    if not base:
        raise HTTPException(status_code=400, detail="Football API URL မထည့်ရသေးပါ။")
    if not base.startswith(("http://", "https://")):
        base = f"https://{base}"

    if "api-sports.io" in base and "/fixtures" not in base:
        base = f"{base}/fixtures"
    elif "rapidapi.com" in base and "/fixtures" not in base:
        base = f"{base}/fixtures"

    norm_date = normalize_api_date(date)
    params = {}
    if norm_date:
        params["date"] = norm_date
    if league_id:
        params["league"] = league_id
    if live:
        params["live"] = live
    if "api-sports.io" in base and (norm_date or league_id or live):
        params["timezone"] = "Asia/Yangon"

    headers = {"Accept": "application/json", "User-Agent": "ShweOe-Board/1.0"}
    if api_key:
        key_clean = api_key.strip()
        if "rapidapi.com" in base:
            host = base.split("://", 1)[-1].split("/", 1)[0]
            headers["X-RapidAPI-Key"] = key_clean
            headers["X-RapidAPI-Host"] = host
        else:
            headers["x-apisports-key"] = key_clean

    timeout = httpx.Timeout(connect=5.0, read=12.0, write=5.0, pool=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(base, params=params, headers=headers)
    except httpx.ConnectTimeout:
        raise HTTPException(status_code=504, detail=f"API ချိတ်ဆက်ရန် ၅ စက္ကန့်အတွင်း မရောက်နိုင်ပါ။ URL: {base}")
    except httpx.ReadTimeout:
        raise HTTPException(status_code=504, detail="Football API ဆီမှ အဖြေပြန်လာရန် ၁၂ စက္ကန့်ထက် ကြာနေပါသည်။")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"API ချိတ်ဆက်မှု မအောင်မြင်ပါ: {type(e).__name__}: {str(e)[:200]}")

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=f"API HTTP {resp.status_code}: {resp.text[:300]}")

    try:
        data = resp.json()
    except Exception:
        raise HTTPException(status_code=502, detail=f"API JSON မမှန်ပါ: {resp.text[:200]}")

    if isinstance(data, dict) and data.get("errors"):
        err_val = data.get("errors")
        if err_val and not isinstance(err_val, list):
            raise HTTPException(status_code=400, detail=f"Football API error: {json.dumps(err_val, ensure_ascii=False)}")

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


def _do_webpush_send(subs: list, title: str, message: str, private_key: str, url: str = "/") -> dict:
    result = {"total": len(subs), "sent": 0, "failed": 0, "dead": [], "errors": []}
    if not WEBPUSH_AVAILABLE:
        result["errors"].append("pywebpush not installed")
        result["failed"] = len(subs)
        return result
    if not private_key:
        result["errors"].append("VAPID private key missing")
        result["failed"] = len(subs)
        return result

    payload = json.dumps({"title": title, "message": message, "url": url}, ensure_ascii=False)
    vapid_claims = {"sub": os.getenv("VAPID_SUBJECT", "mailto:admin@shweaoe.local")}
    pem_text = private_key.replace("\\n", "\n").strip()
    try:
        vapid_obj = Vapid.from_pem(pem_text.encode("utf-8"))
    except Exception as e:
        result["errors"].append(f"Vapid.from_pem failed: {type(e).__name__}: {e}")
        result["failed"] = len(subs)
        return result

    for sub in subs:
        ep = sub.get("endpoint") or ""
        ep_short = ep[:45]
        try:
            webpush(
                subscription_info={"endpoint": ep, "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                data=payload, vapid_private_key=vapid_obj, vapid_claims=vapid_claims, timeout=10,
            )
            result["sent"] += 1
        except WebPushException as e:
            resp = getattr(e, "response", None)
            code = getattr(resp, "status_code", None) if resp is not None else None
            result["failed"] += 1
            result["errors"].append(f"WebPushException status={code} ep={ep_short}... msg={e}")
            if code in (404, 410):
                result["dead"].append(ep)
        except Exception as e:
            result["failed"] += 1
            result["errors"].append(f"{type(e).__name__} ep={ep_short}...: {e}")
    return result


async def broadcast_push(title: str, message: str, target: str = "all", url: Optional[str] = None) -> dict:
    target_role = (target or "all").lower()
    target_url = url or ("/admin" if target_role == "admin" else "/")
    summary = {"ok": False, "target": target_role, "total": 0, "sent": 0, "failed": 0, "expired_removed": 0, "errors": []}
    if not WEBPUSH_AVAILABLE:
        summary["errors"].append("WEBPUSH_AVAILABLE is False")
        return summary
    try:
        with get_conn() as conn:
            if target_role == "admin":
                subs = [dict(r) for r in conn.execute("SELECT endpoint, p256dh, auth, role FROM push_subscriptions WHERE role = 'admin'").fetchall()]
            elif target_role == "user":
                subs = [dict(r) for r in conn.execute("SELECT endpoint, p256dh, auth, role FROM push_subscriptions WHERE role <> 'admin'").fetchall()]
            else:
                subs = [dict(r) for r in conn.execute("SELECT endpoint, p256dh, auth, role FROM push_subscriptions").fetchall()]
            summary["total"] = len(subs)
            if not subs:
                return summary
            priv, _ = get_or_create_vapid_keys(conn)
        if not priv:
            summary["errors"].append("VAPID private key is empty")
            return summary

        res = await asyncio.to_thread(_do_webpush_send, subs, title, message, priv, target_url)
        dead = res.get("dead") or []
        if dead:
            with get_conn() as conn:
                for ep in dead:
                    conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (ep,))
        summary.update({
            "ok": res["sent"] > 0, "sent": res["sent"], "failed": res["failed"],
            "expired_removed": len(dead), "errors": res["errors"],
        })
        return summary
    except Exception as e:
        summary["errors"].append(f"broadcast_push exception: {type(e).__name__}: {e}")
        return summary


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


async def run_score_sync_cycle(date: Optional[str] = None, source: str = "manual", strict: bool = True) -> dict:
    """Shared sync + auto-settle + balance reconciliation + SSE/Push broadcast."""
    async with _SYNC_LOCK:
        with get_conn() as conn:
            cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
            boards = conn.execute("SELECT board_type, board_date FROM boards").fetchall()
            row_dates = conn.execute(
                "SELECT DISTINCT match_date FROM board_rows WHERE match_date IS NOT NULL AND match_date <> ''"
            ).fetchall()
            unfinished_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM board_rows WHERE board_type IN ('MIX', 'BD') AND is_finished = 0"
                ).fetchone()["c"]
            )

        api_url = (cfg.get("football_api_url") or "").strip()
        api_key = (cfg.get("football_api_key") or "").strip()
        if not api_url:
            if strict:
                raise HTTPException(status_code=400, detail="Football API URL မထည့်ရသေးပါ။")
            return {"ok": False, "source": source, "reason": "no_api_url", "updated": 0, "settled": 0}

        if source == "auto" and unfinished_count == 0:
            return {"ok": True, "source": source, "reason": "no_unfinished_matches", "updated": 0, "settled": 0}

        dates_to_fetch = []
        if date:
            nd = normalize_api_date(date)
            if nd:
                dates_to_fetch.append(nd)
        else:
            today_mmt = datetime.now(MMT_TZ).strftime("%Y-%m-%d")
            if unfinished_count > 0:
                dates_to_fetch.append(today_mmt)
            for b in boards:
                bd = normalize_api_date(b.get("board_date"))
                if bd and bd not in dates_to_fetch:
                    dates_to_fetch.append(bd)
            for rd in row_dates:
                md = normalize_api_date(rd.get("match_date"))
                if md and md not in dates_to_fetch:
                    dates_to_fetch.append(md)
        if not dates_to_fetch:
            dates_to_fetch.append(datetime.now(MMT_TZ).strftime("%Y-%m-%d"))

        raw_fixtures, seen_fx_ids, skipped_dates, last_error = [], set(), [], None
        for d in dates_to_fetch:
            try:
                batch = await _fetch_api_fixtures(api_url, api_key, date=d)
                for fx in batch:
                    nf = normalize_fixture(fx)
                    key = nf["id"] or f"{nf['home']}|{nf['away']}|{nf['date']}"
                    if key not in seen_fx_ids:
                        seen_fx_ids.add(key)
                        raw_fixtures.append(fx)
            except HTTPException as e:
                err_txt = str(e.detail or "")
                if "Free plans do not have access to this date" in err_txt or e.status_code in (400, 403):
                    skipped_dates.append({"date": d, "reason": err_txt})
                    last_error = e
                    continue
                if strict:
                    raise
                return {"ok": False, "source": source, "reason": err_txt, "updated": 0, "settled": 0}

        if not raw_fixtures and last_error and len(skipped_dates) == len(dates_to_fetch):
            if strict:
                raise last_error
            return {"ok": False, "source": source, "reason": str(last_error.detail), "updated": 0, "settled": 0}

        updated, settled_total, skipped_no_score = 0, 0, 0
        settlement_notifs = []
        with get_conn() as conn:
            alias_map = _load_alias_map(conn)
            all_rows = [dict(r) for r in conn.execute("SELECT * FROM board_rows").fetchall()]
            by_ext_id, by_teams = {}, {}
            for r in all_rows:
                ext = str(r.get("external_fixture_id") or "").strip()
                if ext:
                    by_ext_id.setdefault(ext, []).append(r)
                hk = str(r.get("home") or "").strip().lower()
                ak = str(r.get("away") or "").strip().lower()
                if hk and ak:
                    by_teams.setdefault((hk, ak), []).append(r)

            matched_row_ids = set()
            for raw_fx in raw_fixtures:
                fx = normalize_fixture(raw_fx)
                if fx["home_score"] is None or fx["away_score"] is None:
                    skipped_no_score += 1
                    continue
                finished = 1 if fx["finished"] else 0
                matched_rows = by_ext_id.get(fx["id"], []) if fx["id"] else []
                if not matched_rows and fx["home"] and fx["away"]:
                    h_local = _translate_team_name_mem(alias_map, fx["home"]).strip().lower()
                    a_local = _translate_team_name_mem(alias_map, fx["away"]).strip().lower()
                    matched_rows = by_teams.get((h_local, a_local), []) or by_teams.get((fx["home"].lower(), fx["away"].lower()), [])
                for r in matched_rows:
                    rid = int(r["id"])
                    prev_fin = int(r.get("is_finished") or 0)
                    prev_hs, prev_as = r.get("home_score"), r.get("away_score")
                    new_hs, new_as = int(fx["home_score"]), int(fx["away_score"])
                    if prev_fin != finished or prev_hs != new_hs or prev_as != new_as:
                        conn.execute(
                            "UPDATE board_rows SET home_score = ?, away_score = ?, is_finished = ? WHERE id = ?",
                            (new_hs, new_as, finished, rid),
                        )
                        updated += 1
                    if finished:
                        matched_row_ids.add(rid)

            for rid in matched_row_ids:
                settled_total += yz_settle_row_slips(conn, rid, notifications_out=settlement_notifs)

            update_goal_score_log(conn, "MIX")
            update_goal_score_log(conn, "BD")
            if updated > 0:
                add_notification(
                    conn,
                    "SCORE_SYNC",
                    "Score Update",
                    f"{'Auto Sync' if source == 'auto' else 'API'} မှ ပွဲစဉ် {updated} row ၏ Goal Score များ ဖြည့်သွင်းပြီးပါပြီ။",
                    is_admin=0,
                )

        if updated > 0 or settled_total > 0:
            await broadcast_event("board_updated", {"count": updated, "settled": settled_total, "source": source})
        if settled_total > 0:
            await broadcast_event("slip_settled", {"auto_count": settled_total, "source": source})
            await broadcast_event("user_updated", {"auto_settle": settled_total, "source": source})
            for n in settlement_notifs:
                await broadcast_push(n["title"], n["message"], target="user", url="/")

        return {
            "ok": True,
            "source": source,
            "updated": updated,
            "settled": settled_total,
            "fetched": len(raw_fixtures),
            "skipped_no_score": skipped_no_score,
            "dates": dates_to_fetch,
            "skipped_dates": skipped_dates,
        }


def init_db_sync():
    today_str = datetime.now(MMT_TZ).strftime("%Y-%m-%d")
    for _ in range(2):
        try:
            with get_conn() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS users (
                        id SERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL,
                        password_hash TEXT NOT NULL DEFAULT '',
                        balance DOUBLE PRECISION NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS boards (
                        board_type TEXT PRIMARY KEY, title TEXT NOT NULL, board_date TEXT NOT NULL,
                        rules_text TEXT NOT NULL, is_locked INTEGER NOT NULL DEFAULT 0, lock_reason TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS board_rows (
                        id SERIAL PRIMARY KEY, board_type TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,
                        time_text TEXT NOT NULL DEFAULT '', match_date TEXT NOT NULL DEFAULT '', kickoff_iso TEXT NOT NULL DEFAULT '',
                        hdp_text TEXT NOT NULL DEFAULT '-', home TEXT NOT NULL DEFAULT '', away TEXT NOT NULL DEFAULT '',
                        away_hdp_text TEXT NOT NULL DEFAULT '-', ou_text TEXT NOT NULL DEFAULT '-',
                        home_odds DOUBLE PRECISION NOT NULL DEFAULT 1.90, away_odds DOUBLE PRECISION NOT NULL DEFAULT 1.90,
                        over_odds DOUBLE PRECISION NOT NULL DEFAULT 1.90, under_odds DOUBLE PRECISION NOT NULL DEFAULT 1.90,
                        home_score INTEGER, away_score INTEGER, is_finished INTEGER NOT NULL DEFAULT 0,
                        slot_locked INTEGER NOT NULL DEFAULT 0, external_fixture_id TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS slips (
                        id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
                        slip_type TEXT NOT NULL, stake DOUBLE PRECISION NOT NULL, bonus_amount DOUBLE PRECISION NOT NULL DEFAULT 0,
                        gross_payout DOUBLE PRECISION NOT NULL, tax_amount DOUBLE PRECISION NOT NULL, net_payout DOUBLE PRECISION NOT NULL,
                        legs_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', praise_text TEXT NOT NULL DEFAULT '',
                        settled_credited INTEGER NOT NULL DEFAULT 0, settled_at TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS ledger (
                        id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL,
                        entry_type TEXT NOT NULL, amount DOUBLE PRECISION NOT NULL, balance_after DOUBLE PRECISION NOT NULL, detail TEXT NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS money_requests (
                        id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, req_type TEXT NOT NULL, amount DOUBLE PRECISION NOT NULL,
                        method TEXT NOT NULL DEFAULT 'KBZPay', account_no TEXT NOT NULL DEFAULT '', account_name TEXT NOT NULL DEFAULT '',
                        last5 TEXT NOT NULL DEFAULT '', kpay_ph TEXT NOT NULL DEFAULT '', kpay_name TEXT NOT NULL DEFAULT '',
                        tx_ref TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'PENDING',
                        admin_note TEXT NOT NULL DEFAULT '', reject_reason TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL, reviewed_at TEXT NOT NULL DEFAULT '', processed_at TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS money_transfers (
                        id SERIAL PRIMARY KEY, sender_id INTEGER NOT NULL, receiver_id INTEGER NOT NULL,
                        amount DOUBLE PRECISION NOT NULL, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS notifications (
                        id SERIAL PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, message TEXT NOT NULL,
                        logo_url TEXT NOT NULL DEFAULT '/static/logo.jpg', created_at TEXT NOT NULL,
                        user_id INTEGER, is_admin INTEGER NOT NULL DEFAULT 0
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS goal_score_logs (
                        id SERIAL PRIMARY KEY, board_type TEXT NOT NULL DEFAULT 'MIX', board_date TEXT NOT NULL,
                        snapshot_json TEXT NOT NULL, is_completed INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    )
                """)
                conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS push_subscriptions (
                        id SERIAL PRIMARY KEY, endpoint TEXT UNIQUE NOT NULL, p256dh TEXT NOT NULL, auth TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'user', user_id INTEGER, created_at TEXT NOT NULL
                    )
                """)
                conn.execute("CREATE TABLE IF NOT EXISTS admin_sessions (token TEXT PRIMARY KEY, expires_at TEXT NOT NULL)")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_sessions (
                        token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS team_aliases (
                        id SERIAL PRIMARY KEY, local_name TEXT UNIQUE NOT NULL, api_name TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute("ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'user'")
                conn.execute("ALTER TABLE notifications ADD COLUMN IF NOT EXISTS user_id INTEGER")
                conn.execute("ALTER TABLE notifications ADD COLUMN IF NOT EXISTS is_admin INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE slips ADD COLUMN IF NOT EXISTS settled_at TEXT NOT NULL DEFAULT ''")
                conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT NOT NULL DEFAULT ''")
                conn.execute("ALTER TABLE boards ADD COLUMN IF NOT EXISTS is_locked INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE boards ADD COLUMN IF NOT EXISTS lock_reason TEXT NOT NULL DEFAULT ''")
                for col, ddl in [
                    ("last5", "TEXT NOT NULL DEFAULT ''"), ("kpay_ph", "TEXT NOT NULL DEFAULT ''"),
                    ("kpay_name", "TEXT NOT NULL DEFAULT ''"), ("reject_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("processed_at", "TEXT NOT NULL DEFAULT ''"),
                ]:
                    conn.execute(f"ALTER TABLE money_requests ADD COLUMN IF NOT EXISTS {col} {ddl}")
                for col, ddl in [
                    ("match_date", "TEXT NOT NULL DEFAULT ''"), ("kickoff_iso", "TEXT NOT NULL DEFAULT ''"),
                    ("home_score", "INTEGER"), ("away_score", "INTEGER"),
                    ("is_finished", "INTEGER NOT NULL DEFAULT 0"), ("slot_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("external_fixture_id", "TEXT NOT NULL DEFAULT ''"),
                ]:
                    conn.execute(f"ALTER TABLE board_rows ADD COLUMN IF NOT EXISTS {col} {ddl}")
                for col, ddl in [
                    ("bonus_amount", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
                    ("praise_text", "TEXT NOT NULL DEFAULT ''"), ("settled_credited", "INTEGER NOT NULL DEFAULT 0"),
                ]:
                    conn.execute(f"ALTER TABLE slips ADD COLUMN IF NOT EXISTS {col} {ddl}")

                conn.execute(
                    "UPDATE board_rows SET match_date = (SELECT board_date FROM boards WHERE boards.board_type = board_rows.board_type) "
                    "WHERE (match_date IS NULL OR match_date = '') AND time_text <> ''"
                )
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
                    ("money_payment_info", "KBZPay / WavePay · Admin ထံ ဆက်သွယ်ပါ"),
                    ("kpay_deposit_ph", ""), ("kpay_deposit_name", ""), ("support_phone", ""),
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

                if int(conn.execute("SELECT COUNT(*) AS c FROM notifications").fetchone()["c"]) == 0:
                    add_notification(
                        conn, "SYSTEM", "ရွှေအိုး Board",
                        f"{format_myanmar_date_label(today_str)} မောင်းနှင့် BD ဇယားများ အဆင်သင့်ဖြစ်ပါပြီ။",
                        is_admin=0,
                    )
            _DB_READY.set()
            return
        except Exception as e:
            print("init_db attempt failed:", repr(e), flush=True)
            time.sleep(2)
    _DB_READY.set()


async def background_auto_sync_loop():
    await _DB_READY.wait()
    while True:
        await asyncio.sleep(max(30, AUTO_SYNC_INTERVAL_SEC))
        try:
            res = await run_score_sync_cycle(source="auto", strict=False)
            if res.get("updated") or res.get("settled"):
                print("[AUTO_SYNC]", res, flush=True)
        except Exception as e:
            print("Auto sync loop error:", repr(e), flush=True)


async def background_init_and_cleanup():
    ensure_pwa_icons()
    await asyncio.to_thread(init_db_sync)
    asyncio.create_task(background_auto_sync_loop())
    while True:
        try:
            with get_conn() as conn:
                res = cleanup_old_records(conn)
                if res["slips_deleted"] > 0 or res["goal_logs_deleted"] > 0 or res["notifs_deleted"] > 0:
                    await broadcast_event("board_updated", {"cleanup": res})
        except Exception as e:
            print("Cleanup loop error:", repr(e), flush=True)
        await asyncio.sleep(3600)


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(background_init_and_cleanup())


# ---------------- Pydantic Models ----------------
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
    hdp_text: Optional[str] = None
    away_hdp_text: Optional[str] = None
    ou_text: Optional[str] = None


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


class MoneyRequestCreate(BaseModel):
    req_type: str
    amount: float
    method: str = "KBZPay"
    account_no: str = ""
    account_name: str = ""
    tx_ref: str = ""
    note: str = ""


class MoneyReviewRequest(BaseModel):
    admin_note: str = ""


class MoneyTransferRequest(BaseModel):
    to_username: str
    amount: float
    note: str = ""


class MoneyDepositCompatRequest(BaseModel):
    amount: float
    last5: str


class MoneyWithdrawCompatRequest(BaseModel):
    kpay_ph: str
    kpay_name: str
    amount: Optional[float] = None


class MoneyRejectCompatRequest(BaseModel):
    reason: str = ""


class BulkAppendRequest(BaseModel):
    time_text: str = "22:00"
    match_date: Optional[str] = None
    bulk_text: str


class UpdateRowRequest(BaseModel):
    time_text: Optional[str] = None
    match_date: Optional[str] = None
    hdp_text: Optional[str] = None
    away_hdp_text: Optional[str] = None
    ou_text: Optional[str] = None
    home: Optional[str] = None
    away: Optional[str] = None
    home_score: Optional[int] = None
    away_score: Optional[int] = None
    home_odds: Optional[float] = None
    away_odds: Optional[float] = None
    over_odds: Optional[float] = None
    under_odds: Optional[float] = None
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
    football_api_url: Optional[str] = None
    football_api_key: Optional[str] = None
    money_payment_info: Optional[str] = None
    kpay_deposit_ph: Optional[str] = None
    kpay_deposit_name: Optional[str] = None
    support_phone: Optional[str] = None


class SettleSlipRequest(BaseModel):
    status: str
    legs: Optional[List[LegItem]] = None


class NotifyRequest(BaseModel):
    title: str = "ရွှေအိုး"
    message: str


class PushSubscriptionRequest(BaseModel):
    endpoint: str
    keys: dict
    role: Optional[str] = "user"


class AliasRequest(BaseModel):
    api_name: str
    local_name: str


class ImportPreviewRequest(BaseModel):
    board_type: str = "MIX"
    date: Optional[str] = None
    league_id: Optional[str] = None


class ImportSelectedRequest(BaseModel):
    board_type: str = "MIX"
    date: Optional[str] = None
    fixtures: List[dict]
    only_missing: bool = True


# ---------------- Pages & SSE ----------------
def _serve_html(filename: str) -> HTMLResponse:
    path = TEMPLATES_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"templates/{filename} not found")
    return FileResponse(path, media_type="text/html; charset=utf-8")


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def user_portal():
    return _serve_html("index.html")


@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    return {"status": "ok", "db_configured": bool(DATABASE_URL), "db_ready": _DB_READY.is_set()}


@app.get("/admin", response_class=HTMLResponse)
def admin_portal():
    return _serve_html("admin.html")


@app.get("/sw.js")
def serve_sw():
    path = STATIC_DIR / "sw.js"
    if not path.exists():
        raise HTTPException(status_code=404, detail="sw.js not found")
    return FileResponse(path, media_type="application/javascript", headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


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


# ---------------- Admin & User Auth ----------------
@app.post("/api/admin/login")
def api_admin_login(payload: AdminLoginRequest, request: Request, response: Response):
    if not secrets.compare_digest(payload.pin.strip(), ADMIN_PIN):
        raise HTTPException(status_code=401, detail="Admin Password မှားယွင်းနေပါသည်။")
    token = secrets.token_urlsafe(32)
    _ADMIN_TOKENS.add(token)
    expires = (datetime.now(MMT_TZ) + timedelta(days=ADMIN_SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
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
        admin_subs = int(conn.execute("SELECT COUNT(*) c FROM push_subscriptions WHERE role = 'admin'").fetchone()["c"])
        user_subs = int(conn.execute("SELECT COUNT(*) c FROM push_subscriptions WHERE role <> 'admin'").fetchone()["c"])
        _, pub = get_or_create_vapid_keys(conn)
    return {
        "subscriptions": subs, "admin_subscriptions": admin_subs, "user_subscriptions": user_subs,
        "webpush_available": WEBPUSH_AVAILABLE, "vapid_public_len": len(pub or ""),
    }


@app.get("/api/admin/notifications")
def api_admin_notifications(_: None = Depends(require_admin), limit: int = 30):
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM notifications WHERE is_admin = 1 ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/users/login")
def api_user_login(payload: UserLoginRequest, request: Request, response: Response):
    username = payload.username.strip()
    with get_conn() as conn:
        user = conn.execute(
            "SELECT id, username, password_hash, balance, note FROM users WHERE username = ?", (username,)
        ).fetchone()
        if not user or not verify_password(payload.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Username သို့မဟုတ် Password မှားယွင်းနေပါသည်။")
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(MMT_TZ) + timedelta(days=USER_SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO user_sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user["id"], now_str(), expires),
        )
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=USER_COOKIE_NAME, value=token, httponly=True,
        samesite="lax", secure=is_https, max_age=60 * 60 * 24 * USER_SESSION_DAYS,
    )
    return {"id": user["id"], "username": user["username"], "balance": user["balance"], "note": user["note"]}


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


# ---------------- Money Feature Routes (Unchanged) ----------------
@app.get("/api/money/info")
def api_money_info(request: Request):
    current = require_user(request)
    uid = int(current["id"])
    with get_conn() as conn:
        user = conn.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
        pending_wd = float(conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS t FROM money_requests WHERE user_id = ? AND req_type = 'WITHDRAW' AND status = 'PENDING'",
            (uid,),
        ).fetchone()["t"] or 0)
    bal = float(user["balance"]) if user else 0.0
    return {
        "kpay_deposit_ph": cfg.get("kpay_deposit_ph", ""), "kpay_deposit_name": cfg.get("kpay_deposit_name", ""),
        "support_phone": cfg.get("support_phone", ""), "deposit_min": MIN_DEPOSIT_AMOUNT,
        "user_balance": bal, "available_balance": max(0.0, bal - pending_wd), "locked_withdraw": pending_wd,
    }


@app.get("/api/money/my")
def api_money_my(request: Request):
    current = require_user(request)
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, user_id, req_type AS type, amount, last5, kpay_ph, kpay_name,
                   status, reject_reason, admin_note, created_at, reviewed_at, processed_at
            FROM money_requests WHERE user_id = ? ORDER BY id DESC LIMIT 50
            """,
            (int(current["id"]),),
        ).fetchall()
    return {"requests": [dict(r) for r in rows]}


@app.post("/api/money/deposit")
async def api_money_deposit(payload: MoneyDepositCompatRequest, request: Request):
    current = require_user(request)
    uid = int(current["id"])
    amount = float(payload.amount)
    last5 = (payload.last5 or "").strip()
    if amount < MIN_DEPOSIT_AMOUNT or amount > MAX_MONEY_TXN:
        raise HTTPException(status_code=400, detail=f"အနည်းဆုံး {MIN_DEPOSIT_AMOUNT:,.0f} ထည့်ပါ")
    if not re.fullmatch(r"\d{5}", last5):
        raise HTTPException(status_code=400, detail="ဂဏန်း ၅ လုံး တိတိ ဖြည့်ပါ")
    with get_conn() as conn:
        user = conn.execute("SELECT username FROM users WHERE id = ?", (uid,)).fetchone()
        cur = conn.execute(
            "INSERT INTO money_requests (user_id, req_type, amount, method, last5, tx_ref, status, created_at) VALUES (?, 'DEPOSIT', ?, 'KPay', ?, ?, 'PENDING', ?) RETURNING id",
            (uid, amount, last5, last5, now_str()),
        )
        req_id = int(cur.fetchone()["id"])
        title, msg = "ငွေသွင်းတောင်းဆိုမှု", f"#{req_id} · {user['username']} · {amount:,.0f} Ks (last5: {last5})"
        add_notification(conn, "MONEY_REQ", title, msg, user_id=None, is_admin=1)
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "req_type": "DEPOSIT"})
    await broadcast_event("money_request_alert", {"title": title, "message": msg, "request_id": req_id})
    await broadcast_push(title, msg, target="admin", url="/admin")
    return {"ok": True, "request_id": req_id}


@app.post("/api/money/withdraw")
async def api_money_withdraw(payload: MoneyWithdrawCompatRequest, request: Request):
    current = require_user(request)
    uid = int(current["id"])
    kpay_ph = (payload.kpay_ph or "").strip()
    kpay_name = (payload.kpay_name or "").strip()
    if not kpay_ph or not kpay_name:
        raise HTTPException(status_code=400, detail="KPay Ph No နှင့် Account Name ဖြည့်ပါ")
    with get_conn() as conn:
        user = conn.execute("SELECT username, balance FROM users WHERE id = ?", (uid,)).fetchone()
        bal = float(user["balance"]) if user else 0.0
        pending_wd = float(conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS t FROM money_requests WHERE user_id = ? AND req_type = 'WITHDRAW' AND status = 'PENDING'",
            (uid,),
        ).fetchone()["t"] or 0)
        avail = bal - pending_wd
        if avail <= 0:
            raise HTTPException(status_code=400, detail="ထုတ်ယူရန် Balance မရှိပါ")
        wd_amount = avail if payload.amount is None else float(payload.amount)
        if wd_amount < MIN_MONEY_TXN or wd_amount > MAX_MONEY_TXN:
            raise HTTPException(status_code=400, detail=f"ပမာဏ {MIN_MONEY_TXN:,.0f} မှ {MAX_MONEY_TXN:,.0f} ကျပ်အတွင်း ထည့်ပါ။")
        if wd_amount > avail:
            raise HTTPException(status_code=400, detail=f"ထုတ်ယူနိုင်သော လက်ကျန်ငွေ ({avail:,.0f} Ks) ထက် ပိုထုတ်၍ မရပါ။")
        cur = conn.execute(
            "INSERT INTO money_requests (user_id, req_type, amount, method, kpay_ph, kpay_name, account_no, account_name, status, created_at) VALUES (?, 'WITHDRAW', ?, 'KPay', ?, ?, ?, ?, 'PENDING', ?) RETURNING id",
            (uid, wd_amount, kpay_ph, kpay_name, kpay_ph, kpay_name, now_str()),
        )
        req_id = int(cur.fetchone()["id"])
        title, msg = "ငွေထုတ်တောင်းဆိုမှု", f"#{req_id} · {user['username']} · {wd_amount:,.0f} Ks"
        add_notification(conn, "MONEY_REQ", title, msg, user_id=None, is_admin=1)
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "req_type": "WITHDRAW"})
    await broadcast_event("money_request_alert", {"title": title, "message": msg, "request_id": req_id})
    await broadcast_push(title, msg, target="admin", url="/admin")
    return {"ok": True, "request_id": req_id, "amount": wd_amount}


@app.get("/api/money/wallet")
def api_money_wallet(request: Request):
    current = require_user(request)
    uid = int(current["id"])
    with get_conn() as conn:
        user = conn.execute("SELECT id, username, balance, note FROM users WHERE id = ?", (uid,)).fetchone()
        pay_row = conn.execute("SELECT value FROM settings WHERE key = 'money_payment_info'").fetchone()
        pending_req = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM money_requests WHERE user_id = ? AND req_type = 'WITHDRAW' AND status = 'PENDING'",
            (uid,),
        ).fetchone()
        counts = conn.execute(
            """
            SELECT COUNT(*) FILTER (WHERE status = 'PENDING') AS pending_count,
                   COUNT(*) FILTER (WHERE req_type = 'DEPOSIT' AND status = 'APPROVED') AS approved_deposits,
                   COUNT(*) FILTER (WHERE req_type = 'WITHDRAW' AND status IN ('APPROVED', 'PAID')) AS approved_withdraws
            FROM money_requests WHERE user_id = ?
            """,
            (uid,),
        ).fetchone()
    bal = float(user["balance"])
    locked_withdraw = float(pending_req["total"] or 0)
    return {
        "user_id": uid, "username": user["username"], "balance": bal,
        "locked_withdraw": locked_withdraw, "available_balance": max(0.0, bal - locked_withdraw),
        "min_amount": MIN_MONEY_TXN, "max_amount": MAX_MONEY_TXN,
        "payment_info": pay_row["value"] if pay_row else "",
        "pending_count": int(counts["pending_count"] or 0),
        "approved_deposits": int(counts["approved_deposits"] or 0),
        "approved_withdraws": int(counts["approved_withdraws"] or 0),
    }


@app.post("/api/money/requests")
async def api_create_money_request(payload: MoneyRequestCreate, request: Request):
    current = require_user(request)
    uid = int(current["id"])
    req_type = (payload.req_type or "").upper().strip()
    if req_type not in ("DEPOSIT", "WITHDRAW"):
        raise HTTPException(status_code=400, detail="req_type သည် DEPOSIT သို့မဟုတ် WITHDRAW ဖြစ်ရမည်။")
    amount = float(payload.amount)
    if amount < MIN_MONEY_TXN or amount > MAX_MONEY_TXN:
        raise HTTPException(status_code=400, detail=f"ပမာဏ {MIN_MONEY_TXN:,.0f} မှ {MAX_MONEY_TXN:,.0f} ကျပ်အတွင်း ထည့်ပါ။")
    with get_conn() as conn:
        user = conn.execute("SELECT id, username, balance FROM users WHERE id = ?", (uid,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if req_type == "WITHDRAW":
            pending_wd = float(conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS t FROM money_requests WHERE user_id = ? AND req_type = 'WITHDRAW' AND status = 'PENDING'",
                (uid,),
            ).fetchone()["t"] or 0)
            if float(user["balance"]) < pending_wd + amount:
                raise HTTPException(status_code=400, detail="ငွေထုတ်ရန် လက်ကျန်ငွေ မလုံလောက်ပါ။")
        cur = conn.execute(
            "INSERT INTO money_requests (user_id, req_type, amount, method, account_no, account_name, kpay_ph, kpay_name, tx_ref, note, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?) RETURNING id",
            (uid, req_type, amount, (payload.method or "KBZPay").strip()[:40], (payload.account_no or "").strip()[:80], (payload.account_name or "").strip()[:80], (payload.account_no or "").strip()[:80], (payload.account_name or "").strip()[:80], (payload.tx_ref or "").strip()[:80], (payload.note or "").strip()[:240], now_str()),
        )
        req_id = int(cur.fetchone()["id"])
        title = "ငွေသွင်းတောင်းဆိုမှု" if req_type == "DEPOSIT" else "ငွေထုတ်တောင်းဆိုမှု"
        msg = f"#{req_id} · {user['username']} · {amount:,.0f} Ks ({payload.method or 'KBZPay'})"
        add_notification(conn, "MONEY_REQ", title, msg, user_id=None, is_admin=1)
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "req_type": req_type})
    await broadcast_event("money_request_alert", {"title": title, "message": msg, "request_id": req_id})
    await broadcast_push(title, msg, target="admin", url="/admin")
    return {"ok": True, "request_id": req_id, "status": "PENDING"}


@app.get("/api/money/requests")
def api_list_my_money_requests(request: Request, limit: int = 50):
    current = require_user(request)
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM money_requests WHERE user_id = ? ORDER BY id DESC LIMIT ?", (int(current["id"]), limit)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/money/requests/{req_id}/cancel")
async def api_cancel_money_request(req_id: int, request: Request):
    current = require_user(request)
    uid = int(current["id"])
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM money_requests WHERE id = ? AND user_id = ?", (req_id, uid)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Request not found")
        if (row["status"] or "").upper() != "PENDING":
            raise HTTPException(status_code=400, detail="PENDING အခြေအနေသာ ဖျက်သိမ်းနိုင်ပါသည်။")
        ts = now_str()
        conn.execute("UPDATE money_requests SET status = 'CANCELLED', reviewed_at = ?, processed_at = ? WHERE id = ?", (ts, ts, req_id))
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "status": "CANCELLED"})
    return {"ok": True, "request_id": req_id, "status": "CANCELLED"}


@app.post("/api/money/transfer")
async def api_money_transfer(payload: MoneyTransferRequest, request: Request):
    current = require_user(request)
    sender_id = int(current["id"])
    to_username = (payload.to_username or "").strip()
    amount = float(payload.amount)
    if not to_username:
        raise HTTPException(status_code=400, detail="လက်ခံမည့် Username ထည့်ပါ။")
    if amount < MIN_MONEY_TXN or amount > MAX_MONEY_TXN:
        raise HTTPException(status_code=400, detail=f"ပမာဏ {MIN_MONEY_TXN:,.0f} မှ {MAX_MONEY_TXN:,.0f} ကျပ်အတွင်း ထည့်ပါ။")
    with get_conn() as conn:
        sender = conn.execute("SELECT id, username, balance FROM users WHERE id = ?", (sender_id,)).fetchone()
        receiver = conn.execute("SELECT id, username, balance FROM users WHERE username = ?", (to_username,)).fetchone()
        if not receiver:
            raise HTTPException(status_code=404, detail="လက်ခံမည့် Account မတွေ့ပါ။")
        receiver_id = int(receiver["id"])
        if receiver_id == sender_id:
            raise HTTPException(status_code=400, detail="မိမိအကောင့်သို့ ငွေလွှဲမရပါ။")
        pending_wd = float(conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS t FROM money_requests WHERE user_id = ? AND req_type = 'WITHDRAW' AND status = 'PENDING'",
            (sender_id,),
        ).fetchone()["t"] or 0)
        if float(sender["balance"]) - pending_wd < amount:
            raise HTTPException(status_code=400, detail="လွှဲရန် လက်ကျန်ငွေ မလုံလောက်ပါ။")
        if float(receiver["balance"]) + amount > MAX_BALANCE_LIMIT:
            raise HTTPException(status_code=400, detail="လက်ခံသူ Balance ကန့်သတ်ချက် ကျော်လွန်ပါသည်။")
        conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (amount, sender_id))
        record_ledger(conn, sender_id, "TRANSFER_OUT", -amount, f"Transfer to {receiver['username']}: {payload.note}".strip())
        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amount, receiver_id))
        record_ledger(conn, receiver_id, "TRANSFER_IN", amount, f"Transfer from {sender['username']}: {payload.note}".strip())
        cur = conn.execute(
            "INSERT INTO money_transfers (sender_id, receiver_id, amount, note, created_at) VALUES (?, ?, ?, ?, ?) RETURNING id",
            (sender_id, receiver_id, amount, (payload.note or "").strip()[:200], now_str()),
        )
        transfer_id = int(cur.fetchone()["id"])
        add_notification(conn, "MONEY_TRANSFER", "ငွေလွှဲဝင်ရောက်ခြင်း", f"{sender['username']} ထံမှ {amount:,.0f} Ks လွှဲပြောင်းရရှိပါသည်။", user_id=receiver_id, is_admin=0)
    await broadcast_event("money_updated", {"transfer_id": transfer_id, "sender_id": sender_id, "receiver_id": receiver_id})
    await broadcast_event("user_updated", {"user_id": sender_id})
    await broadcast_event("user_updated", {"user_id": receiver_id})
    return {"ok": True, "transfer_id": transfer_id, "amount": amount}


@app.get("/api/money/transfers")
def api_money_transfers(request: Request, limit: int = 50):
    current = require_user(request)
    uid = int(current["id"])
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT t.*, s.username AS sender_username, r.username AS receiver_username
            FROM money_transfers t LEFT JOIN users s ON t.sender_id = s.id LEFT JOIN users r ON t.receiver_id = r.id
            WHERE t.sender_id = ? OR t.receiver_id = ? ORDER BY t.id DESC LIMIT ?
            """,
            (uid, uid, limit),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/admin/money/in")
def api_admin_money_in(_: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT m.*, COALESCE(u.username, 'user') AS username FROM money_requests m LEFT JOIN users u ON m.user_id = u.id WHERE m.req_type = 'DEPOSIT' AND m.status = 'PENDING' ORDER BY m.id DESC"
        ).fetchall()
    return {"requests": [{**dict(r), "type": r["req_type"]} for r in rows]}


@app.get("/api/admin/money/out")
def api_admin_money_out(_: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT m.*, COALESCE(u.username, 'user') AS username FROM money_requests m LEFT JOIN users u ON m.user_id = u.id WHERE m.req_type = 'WITHDRAW' AND m.status = 'PENDING' ORDER BY m.id DESC"
        ).fetchall()
    return {"requests": [{**dict(r), "type": r["req_type"]} for r in rows]}


@app.get("/api/admin/money/paid")
def api_admin_money_paid(_: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT m.*, COALESCE(u.username, 'user') AS username FROM money_requests m LEFT JOIN users u ON m.user_id = u.id WHERE m.status IN ('APPROVED', 'PAID', 'REJECTED') ORDER BY m.id DESC LIMIT 100"
        ).fetchall()
    return {"requests": [{**dict(r), "type": r["req_type"]} for r in rows]}


@app.post("/api/admin/money/{req_id}/approve")
async def api_admin_money_approve_compat(req_id: int, _: None = Depends(require_admin)):
    with get_conn() as conn:
        req = conn.execute("SELECT * FROM money_requests WHERE id = ?", (req_id,)).fetchone()
        if not req or (req["status"] or "").upper() != "PENDING":
            raise HTTPException(status_code=400, detail="ဤတောင်းဆိုမှုကို ပြီးစီးထားပြီး ဖြစ်ပါသည်။")
        uid, amt = int(req["user_id"]), float(req["amount"])
        user = conn.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        new_bal = float(user["balance"]) + amt
        if new_bal > MAX_BALANCE_LIMIT:
            raise HTTPException(status_code=400, detail="Balance ကန့်သတ်ချက် ကျော်လွန်ပါသည်။")
        conn.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, uid))
        record_ledger(conn, uid, "DEPOSIT_APPROVED", amt, f"Deposit #{req_id} approved")
        ts = now_str()
        conn.execute("UPDATE money_requests SET status='APPROVED', reviewed_at=?, processed_at=? WHERE id=?", (ts, ts, req_id))
        title, msg = "ငွေသွင်း အတည်ပြုပြီး", f"#{req_id} · {amt:,.0f} Ks အကောင့်ထဲ ထည့်သွင်းပြီးပါပြီ။"
        add_notification(conn, "MONEY_STATUS", title, msg, user_id=uid, is_admin=0)
    await broadcast_event("money_request_processed", {"request_id": req_id, "user_id": uid, "status": "APPROVED"})
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "status": "APPROVED"})
    await broadcast_event("user_updated", {"user_id": uid})
    await broadcast_push(title, msg, target="user", url="/")
    return {"ok": True}


@app.post("/api/admin/money/{req_id}/paid")
async def api_admin_money_paid_compat(req_id: int, _: None = Depends(require_admin)):
    with get_conn() as conn:
        req = conn.execute("SELECT * FROM money_requests WHERE id = ?", (req_id,)).fetchone()
        if not req or (req["status"] or "").upper() != "PENDING":
            raise HTTPException(status_code=400, detail="ဤတောင်းဆိုမှုကို ပြီးစီးထားပြီး ဖြစ်ပါသည်။")
        uid, amt = int(req["user_id"]), float(req["amount"])
        user = conn.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()
        if not user or float(user["balance"]) < amt:
            raise HTTPException(status_code=400, detail="User လက်ကျန်ငွေ မလုံလောက်ပါ။")
        conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (amt, uid))
        record_ledger(conn, uid, "WITHDRAW_PAID", -amt, f"Withdraw #{req_id} paid")
        ts = now_str()
        conn.execute("UPDATE money_requests SET status='PAID', reviewed_at=?, processed_at=? WHERE id=?", (ts, ts, req_id))
        title, msg = "ငွေထုတ် ပြီးစီးပါပြီ", f"#{req_id} · {amt:,.0f} Ks လွှဲပြောင်းပြီးစီးပါပြီ။"
        add_notification(conn, "MONEY_STATUS", title, msg, user_id=uid, is_admin=0)
    await broadcast_event("money_request_processed", {"request_id": req_id, "user_id": uid, "status": "PAID"})
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "status": "PAID"})
    await broadcast_event("user_updated", {"user_id": uid})
    await broadcast_push(title, msg, target="user", url="/")
    return {"ok": True}


@app.post("/api/admin/money/{req_id}/reject")
async def api_admin_money_reject_compat(req_id: int, payload: MoneyRejectCompatRequest, _: None = Depends(require_admin)):
    with get_conn() as conn:
        req = conn.execute("SELECT * FROM money_requests WHERE id = ?", (req_id,)).fetchone()
        if not req or (req["status"] or "").upper() != "PENDING":
            raise HTTPException(status_code=400, detail="ဤတောင်းဆိုမှုကို ပြီးစီးထားပြီး ဖြစ်ပါသည်။")
        uid, ts = int(req["user_id"]), now_str()
        reason = (payload.reason or "").strip()[:240]
        conn.execute("UPDATE money_requests SET status='REJECTED', reject_reason=?, admin_note=?, reviewed_at=?, processed_at=? WHERE id=?", (reason, reason, ts, ts, req_id))
        title, msg = "ငွေစာရင်း ပယ်ချခံရပါသည်", f"#{req_id} · {float(req['amount']):,.0f} Ks ({reason or 'Rejected'})"
        add_notification(conn, "MONEY_STATUS", title, msg, user_id=uid, is_admin=0)
    await broadcast_event("money_request_processed", {"request_id": req_id, "user_id": uid, "status": "REJECTED"})
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "status": "REJECTED"})
    await broadcast_push(title, msg, target="user", url="/")
    return {"ok": True}


@app.get("/api/admin/money/overview")
def api_admin_money_overview(_: None = Depends(require_admin)):
    with get_conn() as conn:
        totals = conn.execute("SELECT COALESCE(SUM(balance), 0) AS total_user_balance, COUNT(*) AS user_count FROM users").fetchone()
        req_stats = conn.execute(
            """
            SELECT COUNT(*) FILTER (WHERE status = 'PENDING') AS pending_requests,
                   COALESCE(SUM(amount) FILTER (WHERE req_type = 'DEPOSIT' AND status = 'APPROVED'), 0) AS total_deposits,
                   COALESCE(SUM(amount) FILTER (WHERE req_type = 'WITHDRAW' AND status IN ('APPROVED', 'PAID')), 0) AS total_withdraws
            FROM money_requests
            """
        ).fetchone()
        tr_stats = conn.execute("SELECT COUNT(*) AS transfer_count, COALESCE(SUM(amount), 0) AS total_transferred FROM money_transfers").fetchone()
    return {
        "total_user_balance": float(totals["total_user_balance"] or 0), "user_count": int(totals["user_count"] or 0),
        "pending_requests": int(req_stats["pending_requests"] or 0), "total_deposits": float(req_stats["total_deposits"] or 0),
        "total_withdraws": float(req_stats["total_withdraws"] or 0),
        "net_cashflow": float((req_stats["total_deposits"] or 0) - (req_stats["total_withdraws"] or 0)),
        "transfer_count": int(tr_stats["transfer_count"] or 0), "total_transferred": float(tr_stats["total_transferred"] or 0),
    }


@app.get("/api/admin/money/requests")
def api_admin_money_requests(status: Optional[str] = Query(default=None), req_type: Optional[str] = Query(default=None), limit: int = 100, _: None = Depends(require_admin)):
    where, params = [], []
    if status:
        where.append("m.status = ?"); params.append(status.upper().strip())
    if req_type:
        where.append("m.req_type = ?"); params.append(req_type.upper().strip())
    sql = "SELECT m.*, COALESCE(u.username, 'user') AS username, COALESCE(u.balance, 0) AS current_balance FROM money_requests m LEFT JOIN users u ON m.user_id = u.id"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY m.id DESC LIMIT ?"; params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/admin/money/requests/{req_id}/approve")
async def api_admin_approve_money_request(req_id: int, payload: MoneyReviewRequest, _: None = Depends(require_admin)):
    with get_conn() as conn:
        req = conn.execute("SELECT * FROM money_requests WHERE id = ?", (req_id,)).fetchone()
        if not req or (req["status"] or "").upper() != "PENDING":
            raise HTTPException(status_code=400, detail="ဤတောင်းဆိုမှုကို ပြီးစီးထားပြီး ဖြစ်ပါသည်။")
        uid, req_type, amount = int(req["user_id"]), (req["req_type"] or "").upper(), float(req["amount"])
        user = conn.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if req_type == "DEPOSIT":
            new_bal = float(user["balance"]) + amount
            if new_bal > MAX_BALANCE_LIMIT:
                raise HTTPException(status_code=400, detail="Balance ကန့်သတ်ချက် ကျော်လွန်ပါသည်။")
            conn.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, uid))
            record_ledger(conn, uid, "DEPOSIT_APPROVED", amount, f"Money request #{req_id} approved")
            notif_title, notif_msg = "ငွေသွင်း အတည်ပြုပြီး", f"#{req_id} · {amount:,.0f} Ks ထည့်ပြီးပါပြီ။"
        else:
            if float(user["balance"]) < amount:
                raise HTTPException(status_code=400, detail="User လက်ကျန်ငွေ မလုံလောက်ပါ။")
            new_bal = float(user["balance"]) - amount
            conn.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, uid))
            record_ledger(conn, uid, "WITHDRAW_APPROVED", -amount, f"Money request #{req_id} approved")
            notif_title, notif_msg = "ငွေထုတ် အတည်ပြုပြီး", f"#{req_id} · {amount:,.0f} Ks ထုတ်ယူမှု အတည်ပြုပြီးပါပြီ။"
        ts = now_str()
        conn.execute("UPDATE money_requests SET status='APPROVED', admin_note=?, reviewed_at=?, processed_at=? WHERE id=?", ((payload.admin_note or "").strip()[:240], ts, ts, req_id))
        add_notification(conn, "MONEY_STATUS", notif_title, notif_msg, user_id=uid, is_admin=0)
    await broadcast_event("money_request_processed", {"request_id": req_id, "user_id": uid, "status": "APPROVED"})
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "status": "APPROVED"})
    await broadcast_event("user_updated", {"user_id": uid})
    await broadcast_push(notif_title, notif_msg, target="user", url="/")
    return {"ok": True, "request_id": req_id, "status": "APPROVED"}


@app.post("/api/admin/money/requests/{req_id}/reject")
async def api_admin_reject_money_request(req_id: int, payload: MoneyReviewRequest, _: None = Depends(require_admin)):
    with get_conn() as conn:
        req = conn.execute("SELECT * FROM money_requests WHERE id = ?", (req_id,)).fetchone()
        if not req or (req["status"] or "").upper() != "PENDING":
            raise HTTPException(status_code=400, detail="ဤတောင်းဆိုမှုကို ပြီးစီးထားပြီး ဖြစ်ပါသည်။")
        uid, ts = int(req["user_id"]), now_str()
        reason = (payload.admin_note or "").strip()[:240]
        conn.execute("UPDATE money_requests SET status='REJECTED', admin_note=?, reject_reason=?, reviewed_at=?, processed_at=? WHERE id=?", (reason, reason, ts, ts, req_id))
        notif_title, notif_msg = "ငွေစာရင်း ပယ်ချခံရပါသည်", f"#{req_id} · {float(req['amount']):,.0f} Ks ({reason or 'Admin reject'})"
        add_notification(conn, "MONEY_STATUS", notif_title, notif_msg, user_id=uid, is_admin=0)
    await broadcast_event("money_request_processed", {"request_id": req_id, "user_id": uid, "status": "REJECTED"})
    await broadcast_event("money_updated", {"request_id": req_id, "user_id": uid, "status": "REJECTED"})
    await broadcast_push(notif_title, notif_msg, target="user", url="/")
    return {"ok": True, "request_id": req_id, "status": "REJECTED"}


@app.get("/api/admin/money/transfers")
def api_admin_money_transfers(limit: int = 100, _: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT t.*, s.username AS sender_username, r.username AS receiver_username FROM money_transfers t LEFT JOIN users s ON t.sender_id = s.id LEFT JOIN users r ON t.receiver_id = r.id ORDER BY t.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------- Push Notifications ----------------
@app.get("/api/push/vapid-public")
def api_vapid_public():
    with get_conn() as conn:
        _, pub = get_or_create_vapid_keys(conn)
    return Response(content=pub or "", media_type="text/plain")


@app.post("/api/push/subscribe")
def api_push_subscribe(payload: PushSubscriptionRequest, request: Request):
    current_user = get_current_user(request)
    is_admin = _is_admin_request(request)
    role = "admin" if (payload.role == "admin" and is_admin) else "user"
    user_id = int(current_user["id"]) if current_user else None
    p256dh = payload.keys.get("p256dh", "")
    auth = payload.keys.get("auth", "")
    if not payload.endpoint or not p256dh or not auth:
        raise HTTPException(status_code=400, detail="Invalid push subscription")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO push_subscriptions (endpoint, p256dh, auth, role, user_id, created_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (endpoint) DO UPDATE SET p256dh = EXCLUDED.p256dh, auth = EXCLUDED.auth, role = EXCLUDED.role, user_id = COALESCE(EXCLUDED.user_id, push_subscriptions.user_id)",
            (payload.endpoint, p256dh, auth, role, user_id, now_str()),
        )
    return {"ok": True, "role": role}


@app.post("/api/push/unsubscribe")
def api_push_unsubscribe(request: Request, payload: dict):
    endpoint = (payload or {}).get("endpoint", "")
    if endpoint:
        with get_conn() as conn:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
    return {"ok": True}


@app.post("/api/admin/test-push")
async def api_admin_test_push(target: str = Query(default="all"), _: None = Depends(require_admin)):
    res = await broadcast_push("ရွှေအိုး Test Push", f"Push notification test ({target}) — အလုပ်လုပ်နေပါသည်။", target=target)
    return res


# ---------------- Users ----------------
@app.get("/api/users")
def api_users(_: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute("SELECT id, username, balance, note FROM users ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/users")
def api_create_user(payload: CreateUserRequest, _: None = Depends(require_admin)):
    username = payload.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username လိုအပ်ပါသည်။")
    if len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="Password အနည်းဆုံး ၄ လုံး ရှိရမည်။")
    if payload.balance < 0 or payload.balance > MAX_BALANCE_LIMIT:
        raise HTTPException(status_code=400, detail="Opening balance မမှန်ပါ။")
    with get_conn() as conn:
        exists = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if exists:
            raise HTTPException(status_code=400, detail="Username ရှိပြီးသား ဖြစ်ပါသည်။")
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, balance, note) VALUES (?, ?, ?, ?) RETURNING id",
            (username, hash_password(payload.password), float(payload.balance), payload.note.strip()),
        )
        uid = cur.fetchone()["id"]
        if payload.balance > 0:
            record_ledger(conn, uid, "OPENING_BALANCE", float(payload.balance), "Opening balance")
    return {"id": uid, "username": username, "balance": float(payload.balance), "note": payload.note.strip()}


@app.post("/api/users/{user_id}/password")
def api_reset_user_password(user_id: int, payload: ResetUserPasswordRequest, _: None = Depends(require_admin)):
    if len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="Password အနည်းဆုံး ၄ လုံး ရှိရမည်။")
    with get_conn() as conn:
        cur = conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(payload.password), user_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
    return {"ok": True}


@app.post("/api/users/{user_id}/balance")
async def api_adjust_balance(user_id: int, payload: AdjustBalanceRequest, _: None = Depends(require_admin)):
    with get_conn() as conn:
        user = conn.execute("SELECT id, balance FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        new_bal = float(user["balance"]) + float(payload.delta)
        if new_bal < 0:
            raise HTTPException(status_code=400, detail="Balance သည် 0 အောက် မဖြစ်နိုင်ပါ။")
        if new_bal > MAX_BALANCE_LIMIT:
            raise HTTPException(status_code=400, detail="Balance ကန့်သတ်ချက် ကျော်လွန်ပါသည်။")
        conn.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, user_id))
        record_ledger(conn, user_id, "ADMIN_ADJUST", float(payload.delta), payload.detail)
    await broadcast_event("user_updated", {"user_id": user_id, "balance": new_bal})
    return {"id": user_id, "balance": new_bal}


@app.post("/api/users/{user_id}/set-balance")
async def api_set_balance(user_id: int, payload: SetBalanceRequest, _: None = Depends(require_admin)):
    if payload.balance < 0 or payload.balance > MAX_BALANCE_LIMIT:
        raise HTTPException(status_code=400, detail="Balance မမှန်ပါ။")
    with get_conn() as conn:
        user = conn.execute("SELECT id, balance FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        diff = float(payload.balance) - float(user["balance"])
        conn.execute("UPDATE users SET balance = ? WHERE id = ?", (float(payload.balance), user_id))
        if payload.note is not None:
            conn.execute("UPDATE users SET note = ? WHERE id = ?", (payload.note.strip(), user_id))
        record_ledger(conn, user_id, "SET_BALANCE", diff, f"Set balance to {payload.balance:,.0f}")
    await broadcast_event("user_updated", {"user_id": user_id, "balance": float(payload.balance)})
    return {"id": user_id, "balance": float(payload.balance)}


@app.delete("/api/users/{user_id}")
def api_delete_user(user_id: int, _: None = Depends(require_admin)):
    with get_conn() as conn:
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="User not found")
    return {"ok": True}


# ---------------- Boards & Rows ----------------
@app.get("/api/boards/{board_type}")
def api_get_board(board_type: str):
    bt = board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="Invalid board type")
    now_dt = datetime.now(MMT_TZ)
    with get_conn() as conn:
        board = conn.execute("SELECT * FROM boards WHERE board_type = ?", (bt,)).fetchone()
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM board_rows WHERE board_type = ? ORDER BY match_date ASC, sort_order ASC, id ASC", (bt,)
        ).fetchall()]
    meta = dict(board) if board else {"board_type": bt, "title": bt, "board_date": now_dt.strftime("%Y-%m-%d"), "rules_text": ""}
    bdate = meta.get("board_date") or now_dt.strftime("%Y-%m-%d")
    meta["board_date_label"] = format_myanmar_date_label(bdate)
    meta["is_closed_now"] = is_past_board_closing(bdate, now_dt)
    for r in rows:
        md = str(r.get("match_date") or "").strip()
        r["date_badge"] = f"{md[8:10]}/{md[5:7]}" if md and len(md) == 10 else ""
        r["is_started"] = 1 if is_match_started(r, now_dt) else 0
    return {"meta": meta, "rows": rows}


@app.post("/api/admin/boards/{board_type}/publish")
async def api_publish_board(board_type: str, payload: PublishBoardRequest, _: None = Depends(require_admin)):
    bt = board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="Invalid board type")
    now_dt = datetime.now(MMT_TZ)
    new_date = normalize_api_date(payload.board_date) or now_dt.strftime("%Y-%m-%d")
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM boards WHERE board_type = ?", (bt,)).fetchone()
        old_date = existing["board_date"] if existing else new_date
        rules_text = payload.rules_text if payload.rules_text is not None else (existing["rules_text"] if existing else (DEFAULT_RULES_MIX if bt == "MIX" else DEFAULT_RULES_BD))
        if old_date and old_date != new_date:
            old_rows = [dict(r) for r in conn.execute(
                "SELECT id, time_text, match_date, home, away, hdp_text, away_hdp_text, ou_text, home_score, away_score, is_finished "
                "FROM board_rows WHERE board_type = ? ORDER BY sort_order ASC, id ASC", (bt,)
            ).fetchall()]
            if old_rows:
                for r in old_rows:
                    md = str(r.get("match_date") or "").strip()
                    r["date_badge"] = f"{md[8:10]}/{md[5:7]}" if md and len(md) == 10 else ""
                snap = json.dumps(old_rows, ensure_ascii=False)
                ex_log = conn.execute("SELECT id FROM goal_score_logs WHERE board_type = ? AND board_date = ?", (bt, old_date)).fetchone()
                if ex_log:
                    conn.execute("UPDATE goal_score_logs SET snapshot_json = ?, is_completed = 1, updated_at = ? WHERE id = ?", (snap, now_str(), ex_log["id"]))
                else:
                    conn.execute(
                        "INSERT INTO goal_score_logs (board_type, board_date, snapshot_json, is_completed, created_at, updated_at) VALUES (?, ?, ?, 1, ?, ?)",
                        (bt, old_date, snap, now_str(), now_str()),
                    )
        conn.execute("UPDATE boards SET board_date = ?, rules_text = ? WHERE board_type = ?", (new_date, rules_text, bt))
        if payload.slot_time:
            conn.execute("UPDATE board_rows SET match_date = ? WHERE board_type = ? AND time_text = ?", (new_date, bt, payload.slot_time.strip()))
        title = f"{bt} ဇယားသစ် ထွက်ပြီ"
        msg = f"{format_myanmar_date_label(new_date)} {bt} ပွဲစဉ်များ တင်ပြီးပါပြီ။"
        add_notification(conn, "BOARD_PUBLISH", title, msg, is_admin=0)
    await broadcast_event("board_updated", {"board_type": bt, "board_date": new_date})
    await broadcast_push(title, msg, target="user", url="/")
    return {"ok": True, "board_type": bt, "board_date": new_date, "board_date_label": format_myanmar_date_label(new_date)}


@app.post("/api/admin/boards/{board_type}/slot-lock")
async def api_slot_lock(board_type: str, payload: SlotLockRequest, _: None = Depends(require_admin)):
    bt = board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="Invalid board type")
    slot = payload.slot_time.strip()
    locked_val = 1 if payload.locked else 0
    with get_conn() as conn:
        conn.execute("UPDATE board_rows SET slot_locked = ? WHERE board_type = ? AND time_text = ?", (locked_val, bt, slot))
        if payload.announce:
            status_txt = "ပိတ်လိုက်ပါပြီ" if payload.locked else "ပြန်ဖွင့်လိုက်ပါပြီ"
            add_notification(conn, "SLOT_LOCK", f"{bt} {slot} Slot", f"{slot} ပွဲစဉ်များ ယာယီ {status_txt}။", is_admin=0)
    await broadcast_event("board_updated", {"board_type": bt, "slot_time": slot, "locked": payload.locked})
    return {"ok": True, "slot_time": slot, "locked": payload.locked}


@app.post("/api/admin/boards/{board_type}/bulk")
async def api_bulk_append(board_type: str, payload: BulkAppendRequest, _: None = Depends(require_admin)):
    bt = board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="Invalid board type")
    lines = [ln.strip() for ln in (payload.bulk_text or "").splitlines() if ln.strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="ပွဲစဉ် စာသား ထည့်ပါ။")
    with get_conn() as conn:
        board = conn.execute("SELECT board_date FROM boards WHERE board_type = ?", (bt,)).fetchone()
        default_date = normalize_api_date(payload.match_date) or (board["board_date"] if board else datetime.now(MMT_TZ).strftime("%Y-%m-%d"))
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM board_rows WHERE board_type = ?", (bt,)).fetchone()["m"]
        added = 0
        for idx, line in enumerate(lines, start=1):
            parsed = parse_match_line(line)
            if not parsed["home"]:
                continue
            conn.execute(
                "INSERT INTO board_rows (board_type, sort_order, time_text, match_date, hdp_text, home, away, away_hdp_text, ou_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bt, max_order + idx, payload.time_text.strip(), default_date, parsed["hdp_text"], parsed["home"], parsed["away"], parsed["away_hdp_text"], parsed["ou_text"]),
            )
            added += 1
        update_goal_score_log(conn, bt)
    await broadcast_event("board_updated", {"board_type": bt, "added": added})
    return {"added": added}


@app.delete("/api/admin/boards/{board_type}/rows")
async def api_clear_board_rows(board_type: str, _: None = Depends(require_admin)):
    bt = board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="Invalid board type")
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM board_rows WHERE board_type = ?", (bt,))
        deleted = cur.rowcount
    await broadcast_event("board_updated", {"board_type": bt, "deleted_all": deleted})
    return {"ok": True, "board_type": bt, "deleted": deleted}


@app.patch("/api/admin/boards/rows/{row_id}")
async def api_update_row(row_id: int, payload: UpdateRowRequest, _: None = Depends(require_admin)):
    settlement_notifs = []
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM board_rows WHERE id = ?", (row_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Row not found")
        row = dict(row)
        fields = {
            "time_text": payload.time_text,
            "match_date": normalize_api_date(payload.match_date) if payload.match_date is not None else None,
            "hdp_text": payload.hdp_text, "away_hdp_text": payload.away_hdp_text, "ou_text": payload.ou_text,
            "home": payload.home, "away": payload.away,
            "home_score": payload.home_score, "away_score": payload.away_score,
            "home_odds": payload.home_odds, "away_odds": payload.away_odds,
            "over_odds": payload.over_odds, "under_odds": payload.under_odds,
            "is_finished": payload.is_finished, "slot_locked": payload.slot_locked,
            "external_fixture_id": payload.external_fixture_id,
        }
        updates, params = [], []
        for k, v in fields.items():
            if v is not None:
                updates.append(f"{k} = ?"); params.append(v)
        if updates:
            params.append(row_id)
            conn.execute(f"UPDATE board_rows SET {', '.join(updates)} WHERE id = ?", tuple(params))
        updated_row = dict(conn.execute("SELECT * FROM board_rows WHERE id = ?", (row_id,)).fetchone())
        settled_count = 0
        if int(updated_row.get("is_finished") or 0) == 1 and updated_row.get("home_score") is not None and updated_row.get("away_score") is not None:
            settled_count = yz_settle_row_slips(conn, row_id, notifications_out=settlement_notifs)
        update_goal_score_log(conn, updated_row["board_type"])
    await broadcast_event("board_updated", {"row_id": row_id, "settled": settled_count})
    if settled_count > 0:
        await broadcast_event("slip_settled", {"row_id": row_id, "count": settled_count})
        for n in settlement_notifs:
            await broadcast_push(n["title"], n["message"], target="user", url="/")
    return {"ok": True, "settled": settled_count}


@app.delete("/api/admin/boards/rows/{row_id}")
async def api_delete_row(row_id: int, _: None = Depends(require_admin)):
    with get_conn() as conn:
        row = conn.execute("SELECT board_type FROM board_rows WHERE id = ?", (row_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Row not found")
        bt = row["board_type"]
        conn.execute("DELETE FROM board_rows WHERE id = ?", (row_id,))
        update_goal_score_log(conn, bt)
    await broadcast_event("board_updated", {"deleted_row_id": row_id})
    return {"ok": True}


# ---------------- Slips & Settlement ----------------
@app.post("/api/slips")
async def api_place_slip(payload: PlaceSlipRequest, request: Request):
    mode = payload.mode.upper()
    if mode not in ("MIX", "SINGLE"):
        raise HTTPException(status_code=400, detail="Invalid mode")
    stake = float(payload.stake)
    if stake <= 0:
        raise HTTPException(status_code=400, detail="လောင်းကြေး ထည့်ပါ။")
    max_allowed = MAX_BD_STAKE if mode == "SINGLE" else MAX_STAKE
    if stake > max_allowed:
        raise HTTPException(status_code=400, detail=f"အများဆုံး ထိုးကြေး {max_allowed:,.0f} ထိသာရပါသည်")

    now_dt = datetime.now(MMT_TZ)
    current_user = get_current_user(request)
    is_admin = _is_admin_request(request)
    if current_user:
        user_id = int(current_user["id"])
    elif is_admin and payload.user_id:
        user_id = int(payload.user_id)
    else:
        raise HTTPException(status_code=401, detail="User Login လိုအပ်ပါသည်။")

    legs = [l.dict() for l in payload.legs]
    if not legs:
        raise HTTPException(status_code=400, detail="ပွဲစဉ် ရွေးပါ။")

    board_type = "MIX" if mode == "MIX" else "BD"
    with get_conn() as conn:
        board = conn.execute("SELECT board_date, rules_text FROM boards WHERE board_type = ?", (board_type,)).fetchone()
        bdate = board["board_date"] if board else now_dt.strftime("%Y-%m-%d")
        rules_text = board["rules_text"] if board else ""
        if is_past_board_closing(bdate, now_dt):
            raise HTTPException(status_code=400, detail="ပိတ်ချိန်ကျော်လွန်၍ တင်မရတော့ပါ")

        row_ids = [int(l["row_id"]) for l in legs if str(l.get("row_id", "")).isdigit()]
        if len(row_ids) != len(legs):
            raise HTTPException(status_code=400, detail="ပွဲစဉ် မမှန်ကန်ပါ။")
        placeholders = ",".join(["?"] * len(row_ids))
        db_rows = {
            int(r["id"]): dict(r)
            for r in conn.execute(f"SELECT * FROM board_rows WHERE id IN ({placeholders}) AND board_type = ?", tuple(row_ids) + (board_type,)).fetchall()
        }
        if len(db_rows) != len(row_ids):
            raise HTTPException(status_code=400, detail="ရွေးထားသော ပွဲစဉ်များ ဇယားထဲတွင် မရှိတော့ပါ။")

        for l in legs:
            r = db_rows[int(l["row_id"])]
            if int(r.get("slot_locked") or 0) == 1:
                raise HTTPException(status_code=400, detail=f"{r['home']} vs {r['away']} ကြေးဖြည့်နေစဉ် ခဏတာ တင်မရပါ")
            if is_match_started(r, now_dt):
                raise HTTPException(status_code=400, detail="ပွဲစတင်ပြီးဖြစ်၍ ရွေး/တင်မရတော့ပါ")
            l["snapshot_hdp"] = r.get("hdp_text") or "-"
            l["snapshot_away_hdp"] = r.get("away_hdp_text") or "-"
            l["snapshot_ou"] = r.get("ou_text") or "-"
            l["hdp_text"] = r.get("hdp_text") or "-"
            l["away_hdp_text"] = r.get("away_hdp_text") or "-"
            l["ou_text"] = r.get("ou_text") or "-"

        if mode == "MIX":
            errs = validate_mix_legs(legs, rules_text)
            if errs:
                raise HTTPException(status_code=400, detail=" ".join(errs))
        elif len(legs) != 1:
            raise HTTPException(status_code=400, detail="BD သည် ၁ ပွဲသာ ရွေးရမည်။")

        user = conn.execute("SELECT id, username, balance FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if float(user["balance"]) < stake:
            raise HTTPException(status_code=400, detail="လက်ကျန်ငွေ မလုံလောက်ပါ။")

        bonus_amount = round(stake * MIX_CASHBACK_RATE, 2) if mode == "MIX" else 0.0
        conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (stake, user_id))
        record_ledger(conn, user_id, f"{board_type}_STAKE", -stake, f"{board_type} slip stake ({len(legs)} legs)")
        if bonus_amount > 0:
            conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (bonus_amount, user_id))
            record_ledger(conn, user_id, "MIX_CASHBACK_5PCT", bonus_amount, f"MIX 5% instant cashback on stake {stake:,.0f}")

        gross = round(stake * DEFAULT_BD_ODDS, 2) if mode == "BD" else 0.0
        cur = conn.execute(
            "INSERT INTO slips (user_id, created_at, slip_type, stake, bonus_amount, gross_payout, tax_amount, net_payout, legs_json, status) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, 'PENDING') RETURNING id",
            (user_id, now_str(), board_type, stake, bonus_amount, gross, json.dumps(legs, ensure_ascii=False)),
        )
        slip_id = cur.fetchone()["id"]
        admin_title = f"{board_type} Slip အသစ်"
        admin_msg = f"#{slip_id} · {user['username']} · {stake:,.0f} Ks ({len(legs)} legs)"
        add_notification(conn, "ADMIN_SLIP", admin_title, admin_msg, user_id=None, is_admin=1)
        new_bal = float(conn.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"])

    await broadcast_event("slip_created", {"slip_id": slip_id, "user_id": user_id})
    await broadcast_event("admin_slip_alert", {"title": admin_title, "message": admin_msg, "slip_id": slip_id})
    await broadcast_push(admin_title, admin_msg, target="admin", url="/admin")
    return {"id": slip_id, "slip_type": board_type, "stake": stake, "bonus_amount": bonus_amount, "balance": new_bal, "status": "PENDING"}


@app.get("/api/slips")
def api_list_slips(request: Request, user_id: Optional[int] = None):
    current_user = get_current_user(request)
    is_admin = _is_admin_request(request)
    if not current_user and not is_admin:
        raise HTTPException(status_code=401, detail="Login လိုအပ်ပါသည်။")
    with get_conn() as conn:
        sql = "SELECT s.*, u.username FROM slips s LEFT JOIN users u ON s.user_id = u.id"
        params = []
        if is_admin:
            if user_id is not None:
                sql += " WHERE s.user_id = ?"; params.append(user_id)
        else:
            sql += " WHERE s.user_id = ?"; params.append(int(current_user["id"]))
        sql += " ORDER BY s.id DESC"
        rows = conn.execute(sql, tuple(params)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["legs"] = json.loads(d["legs_json"])
        except Exception:
            d["legs"] = []
        out.append(d)
    return out


@app.post("/api/slips/{slip_id}/settle")
async def api_settle_slip(slip_id: int, payload: SettleSlipRequest, _: None = Depends(require_admin)):
    status = payload.status.upper()
    if status not in ("WIN", "LOSE", "DRAW", "PENDING", "WIN_PCT", "LOSE_PCT"):
        raise HTTPException(status_code=400, detail="Invalid status")
    push_title, push_msg = "", ""
    with get_conn() as conn:
        slip = conn.execute("SELECT * FROM slips WHERE id = ?", (slip_id,)).fetchone()
        if not slip:
            raise HTTPException(status_code=404, detail="Slip not found")
        slip = dict(slip)
        user_id, stake, prev_credited = int(slip["user_id"]), float(slip["stake"]), int(slip["settled_credited"] or 0)
        legs = [l.dict() for l in payload.legs] if payload.legs is not None else json.loads(slip["legs_json"])
        if prev_credited > 0:
            conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (float(slip["net_payout"]), user_id))
            record_ledger(conn, user_id, "SETTLE_REVERT", -float(slip["net_payout"]), f"Revert slip #{slip_id}")

        gross = tax = net = 0.0
        praise = ""
        credited = 0
        if slip["slip_type"] == "BD":
            if status in ("WIN", "WIN_PCT"):
                payout = yz_calc_bd_payout(stake, DEFAULT_BD_ODDS, "WIN" if status == "WIN" else "WIN_PCT", float((legs[0] if legs else {}).get("pct") or 0))
                gross, tax, net = payout["gross"], payout["tax"], payout["net"]
                praise = yz_praise_message(net - stake, net_payout=net, stake=stake)
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                record_ledger(conn, user_id, "BD_WIN_CREDIT", net, f"BD Slip #{slip_id} credited (net {net:,.0f})")
                credited = 1
                push_title, push_msg = "BD အနိုင်ရပါပြီ", f"Slip #{slip_id} — {net:,.0f} ကျပ် ရရှိပါပြီ။"
            elif status == "LOSE_PCT":
                pct = float((legs[0] if legs else {}).get("pct") or 50)
                payout = yz_calc_bd_payout(stake, DEFAULT_BD_ODDS, "LOSE_PCT", pct)
                gross, tax, net = payout["gross"], 0.0, payout["net"]
                praise = yz_praise_message(0.0, net_payout=net, stake=stake)
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                record_ledger(conn, user_id, "BD_LOSE_PCT_REFUND", net, f"BD Slip #{slip_id} LOSE {pct:.0f}% refund")
                credited = 1
                push_title, push_msg = "BD ပြားရှုံး", f"Slip #{slip_id} — refund {net:,.0f} ကျပ်"
            elif status == "DRAW":
                gross, tax, net = stake, 0.0, stake
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (stake, user_id))
                record_ledger(conn, user_id, "BD_PUSH_REFUND", stake, f"BD Slip #{slip_id} push refund")
                credited = 1
                push_title, push_msg = "BD သရေ (ပြန်အမ်း)", f"Slip #{slip_id} — {stake:,.0f} ကျပ် ပြန်အမ်းပြီးပါပြီ။"
        else:
            if status == "WIN":
                for l in legs:
                    if (l.get("outcome") or "PENDING").upper() == "PENDING":
                        l["outcome"] = "WIN"
                payout = yz_calc_mix_payout(stake, legs)
                gross, tax, net = payout["subtotal"], payout["tax"], payout["net"]
                praise = yz_praise_message(net - stake, net_payout=net, stake=stake)
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                record_ledger(conn, user_id, "MIX_WIN_CREDIT", net, f"MIX Slip #{slip_id} YZM credited (net {net:,.0f})")
                credited = 1
                push_title, push_msg = "မောင်းပေါက်ပါပြီ", f"Slip #{slip_id} — {net:,.0f} ကျပ် ရရှိပါပြီ။"
            elif status == "DRAW":
                gross, tax, net = stake, 0.0, stake
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (stake, user_id))
                record_ledger(conn, user_id, "MIX_PUSH_REFUND", stake, f"MIX Slip #{slip_id} refund")
                credited = 1
                push_title, push_msg = "မောင်း ပြန်အမ်း", f"Slip #{slip_id} — {stake:,.0f} ကျပ် ပြန်အမ်းပြီးပါပြီ။"

        conn.execute(
            "UPDATE slips SET status=?, legs_json=?, gross_payout=?, tax_amount=?, net_payout=?, praise_text=?, settled_credited=?, settled_at=? WHERE id=?",
            (status, json.dumps(legs, ensure_ascii=False), gross, tax, net, praise, credited, now_str() if status != "PENDING" else "", slip_id),
        )
        if push_title:
            add_notification(conn, "SLIP_SETTLED", push_title, push_msg, user_id=user_id, is_admin=0)

    await broadcast_event("slip_settled", {"slip_id": slip_id, "user_id": user_id, "status": status})
    await broadcast_event("user_updated", {"user_id": user_id})
    if push_title:
        await broadcast_push(push_title, push_msg, target="user", url="/")
    return {"ok": True, "slip_id": slip_id, "status": status, "net_payout": net}


@app.post("/api/admin/auto-settle")
async def api_admin_auto_settle(_: None = Depends(require_admin)):
    settlement_notifs = []
    with get_conn() as conn:
        settled = yz_settle_all(conn, notifications_out=settlement_notifs)
    if settled > 0:
        await broadcast_event("slip_settled", {"auto_count": settled})
        await broadcast_event("user_updated", {"auto_settle": settled})
        for n in settlement_notifs:
            await broadcast_push(n["title"], n["message"], target="user", url="/")
    return {"ok": True, "settled": settled}


# ---------------- Statements, Summary & Goal Score ----------------
def _build_statements_payload(conn, user_id: Optional[int] = None) -> dict:
    sql = "SELECT s.*, u.username FROM slips s LEFT JOIN users u ON s.user_id = u.id"
    params = []
    if user_id is not None:
        sql += " WHERE s.user_id = ?"; params.append(user_id)
    sql += " ORDER BY s.id DESC"
    slips = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
    by_date = {}
    for s in slips:
        d = (s.get("created_at") or "")[:10] or "Unknown"
        grp = by_date.setdefault(d, {"date": d, "plus_total": 0.0, "minus_total": 0.0, "slips": []})
        stake, net, bonus, st = float(s.get("stake") or 0), float(s.get("net_payout") or 0), float(s.get("bonus_amount") or 0), (s.get("status") or "PENDING").upper()
        if st in ("WIN", "WIN_PCT", "LOSE_PCT", "DRAW"):
            grp["plus_total"] += net + bonus
        elif st == "LOSE":
            grp["minus_total"] += max(0.0, stake - bonus)
        try:
            s["legs"] = json.loads(s["legs_json"])
        except Exception:
            s["legs"] = []
        grp["slips"].append(s)

    ledger_sql = "SELECT l.*, u.username FROM ledger l LEFT JOIN users u ON l.user_id = u.id"
    lparams = []
    if user_id is not None:
        ledger_sql += " WHERE l.user_id = ?"; lparams.append(user_id)
    ledger_sql += " ORDER BY l.id DESC LIMIT 200"
    ledger_rows = [dict(r) for r in conn.execute(ledger_sql, tuple(lparams)).fetchall()]
    ledger_by_date = {}
    for e in ledger_rows:
        d = (e.get("created_at") or "")[:10] or "Unknown"
        grp = ledger_by_date.setdefault(d, {"date": d, "entries": []})
        grp["entries"].append(e)
    return {
        "dates": [by_date[k] for k in sorted(by_date.keys(), reverse=True)],
        "ledger_dates": [ledger_by_date[k] for k in sorted(ledger_by_date.keys(), reverse=True)],
    }


@app.get("/api/statements")
def api_user_statements(request: Request):
    user = require_user(request)
    with get_conn() as conn:
        return _build_statements_payload(conn, user_id=int(user["id"]))


@app.get("/api/admin/statements")
def api_admin_statements(_: None = Depends(require_admin)):
    with get_conn() as conn:
        return _build_statements_payload(conn, user_id=None)


@app.get("/api/admin/summary")
def api_admin_summary(_: None = Depends(require_admin)):
    with get_conn() as conn:
        slips = [dict(r) for r in conn.execute("SELECT * FROM slips ORDER BY id DESC").fetchall()]
    daily_map, weekly_map = {}, {}
    for s in slips:
        created = s.get("created_at") or ""
        day = created[:10] or "Unknown"
        try:
            dt = datetime.strptime(day, "%Y-%m-%d").date()
            iso_y, iso_w, _ = dt.isocalendar()
            wk_key = f"{iso_y}-W{iso_w:02d}"
        except Exception:
            wk_key = day
        st, bt = (s.get("status") or "PENDING").upper(), (s.get("slip_type") or "MIX").upper()
        stake, net, bonus = float(s.get("stake") or 0), float(s.get("net_payout") or 0), float(s.get("bonus_amount") or 0)
        d_rec = daily_map.setdefault(day, {"date": day, "slip_count": 0, "mix_plus": 0.0, "mix_minus": 0.0, "bd_plus": 0.0, "bd_minus": 0.0, "mix_cashback": 0.0, "total_plus": 0.0, "total_minus": 0.0, "total_cashback": 0.0, "net_user": 0.0, "net_admin": 0.0})
        w_rec = weekly_map.setdefault(wk_key, {"week_label": wk_key, "slip_count": 0, "mix_plus": 0.0, "mix_minus": 0.0, "bd_plus": 0.0, "bd_minus": 0.0, "mix_cashback": 0.0, "total_plus": 0.0, "total_minus": 0.0, "total_cashback": 0.0, "net_user": 0.0, "net_admin": 0.0})
        for rec in (d_rec, w_rec):
            rec["slip_count"] += 1
            rec["mix_cashback"] += bonus; rec["total_cashback"] += bonus
            if st in ("WIN", "WIN_PCT", "LOSE_PCT"):
                if bt == "MIX": rec["mix_plus"] += net
                else: rec["bd_plus"] += net
                rec["total_plus"] += net
            elif st == "LOSE":
                if bt == "MIX": rec["mix_minus"] += stake
                else: rec["bd_minus"] += stake
                rec["total_minus"] += stake
    for rec in list(daily_map.values()) + list(weekly_map.values()):
        rec["net_user"] = round((rec["total_plus"] + rec["total_cashback"]) - rec["total_minus"], 2)
        rec["net_admin"] = round(-rec["net_user"], 2)
    return {
        "daily": [daily_map[k] for k in sorted(daily_map.keys(), reverse=True)],
        "weekly": [weekly_map[k] for k in sorted(weekly_map.keys(), reverse=True)],
    }


@app.post("/api/admin/cleanup-now")
async def api_admin_cleanup_now(_: None = Depends(require_admin)):
    with get_conn() as conn:
        res = cleanup_old_records(conn)
    await broadcast_event("board_updated", {"cleanup": res})
    return {"ok": True, "cleanup": res}


@app.get("/api/goal-score-history")
def api_goal_score_history():
    with get_conn() as conn:
        logs = [dict(r) for r in conn.execute("SELECT * FROM goal_score_logs ORDER BY board_date DESC, id DESC LIMIT 30").fetchall()]
    for lg in logs:
        try:
            matches = json.loads(lg["snapshot_json"])
        except Exception:
            matches = []
        for m in matches:
            md = str(m.get("match_date") or "").strip()
            if md and len(md) == 10 and not m.get("date_badge"):
                m["date_badge"] = f"{md[8:10]}/{md[5:7]}"
        lg["matches"] = matches
    return logs


# ---------------- Notifications, Settings, Aliases & Football API ----------------
@app.get("/api/notifications")
def api_notifications(request: Request, limit: int = 30):
    user = get_current_user(request)
    with get_conn() as conn:
        if user:
            rows = conn.execute("SELECT * FROM notifications WHERE is_admin = 0 AND (user_id IS NULL OR user_id = ?) ORDER BY id DESC LIMIT ?", (int(user["id"]), limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM notifications WHERE is_admin = 0 AND user_id IS NULL ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/admin/notify")
async def api_admin_notify(payload: NotifyRequest, _: None = Depends(require_admin)):
    title, msg = (payload.title or "ရွှေအိုး").strip(), (payload.message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Message လိုအပ်ပါသည်။")
    with get_conn() as conn:
        add_notification(conn, "ADMIN_BROADCAST", title, msg, is_admin=0)
    await broadcast_event("notification", {"title": title, "message": msg})
    push_res = await broadcast_push(title, msg, target="user", url="/")
    return {"ok": True, "push": push_res}


@app.get("/api/admin/settings")
def api_get_settings(_: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    cfg = {r["key"]: r["value"] for r in rows}
    cfg.pop("vapid_private", None); cfg.pop("vapid_public", None)
    return cfg


@app.post("/api/admin/settings")
def api_save_settings(payload: ApiConfigRequest, _: None = Depends(require_admin)):
    mapping = {
        "football_api_url": payload.football_api_url, "football_api_key": payload.football_api_key,
        "money_payment_info": payload.money_payment_info, "kpay_deposit_ph": payload.kpay_deposit_ph,
        "kpay_deposit_name": payload.kpay_deposit_name, "support_phone": payload.support_phone,
    }
    with get_conn() as conn:
        for k, v in mapping.items():
            if v is not None:
                conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, v.strip()))
    return {"ok": True}


@app.get("/api/admin/aliases")
def api_list_aliases(_: None = Depends(require_admin)):
    with get_conn() as conn:
        rows = conn.execute("SELECT id, local_name, api_name, created_at FROM team_aliases ORDER BY local_name ASC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/admin/aliases")
def api_save_alias(payload: AliasRequest, _: None = Depends(require_admin)):
    local_name, api_name = payload.local_name.strip(), payload.api_name.strip()
    if not local_name or not api_name:
        raise HTTPException(status_code=400, detail="Local name နှင့် API name နှစ်ခုလုံး ထည့်ပါ။")
    with get_conn() as conn:
        conn.execute("DELETE FROM team_aliases WHERE LOWER(api_name) = LOWER(?) AND LOWER(local_name) <> LOWER(?)", (api_name, local_name))
        conn.execute("INSERT INTO team_aliases (local_name, api_name, created_at) VALUES (?, ?, ?) ON CONFLICT (local_name) DO UPDATE SET api_name = EXCLUDED.api_name", (local_name, api_name, now_str()))
    return {"ok": True}


@app.delete("/api/admin/aliases/{alias_id}")
def api_delete_alias(alias_id: int, _: None = Depends(require_admin)):
    with get_conn() as conn:
        conn.execute("DELETE FROM team_aliases WHERE id = ?", (alias_id,))
    return {"ok": True}


@app.get("/api/admin/api-team-names")
async def api_admin_api_team_names(date: Optional[str] = None, league_id: Optional[str] = None, _: None = Depends(require_admin)):
    with get_conn() as conn:
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
        alias_rows = conn.execute("SELECT api_name, local_name FROM team_aliases").fetchall()
    api_url, api_key = (cfg.get("football_api_url") or "").strip(), (cfg.get("football_api_key") or "").strip()
    base_date = normalize_api_date(date) or datetime.now(MMT_TZ).strftime("%Y-%m-%d")
    next_date = add_days_ymd(base_date, 1)

    raw_fixtures, seen_ids = [], set()
    for d in (base_date, next_date):
        try:
            batch = await _fetch_api_fixtures(api_url, api_key, date=d, league_id=league_id)
            for fx in batch:
                nf = normalize_fixture(fx)
                if nf["match_date_mmt"] == next_date:
                    ko_dt = get_row_kickoff_dt({"kickoff_iso": nf["kickoff_iso"], "match_date": nf["match_date_mmt"], "time_text": nf["time_mmt"]})
                    if ko_dt and ko_dt.hour >= 12:
                        continue
                fid = nf["id"] or f"{nf['home']}|{nf['away']}|{nf['date']}"
                if fid not in seen_ids:
                    seen_ids.add(fid); raw_fixtures.append(nf)
        except HTTPException:
            if d == base_date:
                raise

    api_to_local = {}
    for r in alias_rows:
        ak, lv = (r["api_name"] or "").strip().lower(), (r["local_name"] or "").strip()
        if ak and lv:
            api_to_local[ak] = lv

    league_buckets, all_teams = {}, set()
    for fx in raw_fixtures:
        lg_label = fx["league_label"] or "Other League"
        bucket = league_buckets.setdefault(lg_label, set())
        for t in (fx["home"], fx["away"]):
            t = (t or "").strip()
            if t:
                bucket.add(t); all_teams.add(t)

    leagues_out = []
    for lg_label in sorted(league_buckets.keys(), key=lambda s: s.lower()):
        teams_list = []
        for t in sorted(league_buckets[lg_label], key=lambda s: s.lower()):
            mapped = api_to_local.get(t.lower(), "")
            teams_list.append({"api_name": t, "local_name": mapped or t, "has_alias": bool(mapped)})
        leagues_out.append({"league_label": lg_label, "count": len(teams_list), "teams": teams_list})

    return {"date": base_date, "next_date": next_date, "total_teams": len(all_teams), "leagues": leagues_out}


@app.post("/api/admin/import-preview")
async def api_import_preview(payload: ImportPreviewRequest, _: None = Depends(require_admin)):
    bt = payload.board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="Invalid board type")
    with get_conn() as conn:
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
        alias_map = _load_alias_map(conn)
        existing_rows = conn.execute("SELECT home, away, external_fixture_id FROM board_rows WHERE board_type = ?", (bt,)).fetchall()
    api_url, api_key = (cfg.get("football_api_url") or "").strip(), (cfg.get("football_api_key") or "").strip()
    base_date = normalize_api_date(payload.date) or datetime.now(MMT_TZ).strftime("%Y-%m-%d")
    next_date = add_days_ymd(base_date, 1)

    existing_ext = {str(r["external_fixture_id"]).strip() for r in existing_rows if r["external_fixture_id"]}
    existing_pairs = {(str(r["home"]).strip().lower(), str(r["away"]).strip().lower()) for r in existing_rows}

    raw_fixtures, seen_ids = [], set()
    for d in (base_date, next_date):
        try:
            batch = await _fetch_api_fixtures(api_url, api_key, date=d, league_id=payload.league_id)
            for fx in batch:
                nf = normalize_fixture(fx)
                if nf["match_date_mmt"] == next_date:
                    ko_dt = get_row_kickoff_dt({"kickoff_iso": nf["kickoff_iso"], "match_date": nf["match_date_mmt"], "time_text": nf["time_mmt"]})
                    if ko_dt and ko_dt.hour >= 12:
                        continue
                fid = nf["id"] or f"{nf['home']}|{nf['away']}|{nf['date']}"
                if fid not in seen_ids:
                    seen_ids.add(fid); raw_fixtures.append(nf)
        except HTTPException:
            if d == base_date:
                raise

    fixtures_out, league_buckets = [], {}
    for nf in raw_fixtures:
        h_local = _translate_team_name_mem(alias_map, nf["home"])
        a_local = _translate_team_name_mem(alias_map, nf["away"])
        is_next_day = nf["match_date_mmt"] == next_date
        already = (nf["id"] and nf["id"] in existing_ext) or ((h_local.lower(), a_local.lower()) in existing_pairs)
        item = {
            "id": nf["id"], "home_api": nf["home"], "away_api": nf["away"],
            "home_local": h_local, "away_local": a_local,
            "time": nf["time_mmt"], "match_date": nf["match_date_mmt"] or base_date,
            "kickoff_iso": nf["kickoff_iso"], "is_next_day": is_next_day,
            "date_badge": f"{next_date[8:10]}/{next_date[5:7]}" if is_next_day else "",
            "league_id": nf["league_id"], "league_name": nf["league_name"],
            "league_country": nf["league_country"], "league_label": nf["league_label"],
            "already_imported": already,
        }
        fixtures_out.append(item)
        league_buckets.setdefault(item["league_label"], []).append(item)

    leagues_out = [
        {"league_label": lbl, "count": len(matches), "matches": matches}
        for lbl, matches in sorted(league_buckets.items(), key=lambda kv: kv[0].lower())
    ]
    return {"board_type": bt, "date": base_date, "next_date": next_date, "count": len(fixtures_out), "leagues": leagues_out, "fixtures": fixtures_out}


@app.post("/api/admin/import-selected")
async def api_import_selected(payload: ImportSelectedRequest, _: None = Depends(require_admin)):
    bt = payload.board_type.upper()
    if bt not in ("MIX", "BD"):
        raise HTTPException(status_code=400, detail="Invalid board type")
    with get_conn() as conn:
        board = conn.execute("SELECT board_date FROM boards WHERE board_type = ?", (bt,)).fetchone()
        base_date = normalize_api_date(payload.date) or (board["board_date"] if board else datetime.now(MMT_TZ).strftime("%Y-%m-%d"))
        alias_map = _load_alias_map(conn)
        existing_rows = conn.execute("SELECT home, away, external_fixture_id FROM board_rows WHERE board_type = ?", (bt,)).fetchall()
        existing_ext = {str(r["external_fixture_id"]).strip() for r in existing_rows if r["external_fixture_id"]}
        existing_pairs = {(str(r["home"]).strip().lower(), str(r["away"]).strip().lower()) for r in existing_rows}
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM board_rows WHERE board_type = ?", (bt,)).fetchone()["m"]

        added = skipped = 0
        for raw_fx in payload.fixtures:
            nf = normalize_fixture(raw_fx)
            home = (raw_fx.get("home_local") or _translate_team_name_mem(alias_map, nf["home"])).strip()
            away = (raw_fx.get("away_local") or _translate_team_name_mem(alias_map, nf["away"])).strip()
            if not home or not away:
                skipped += 1; continue
            ext_id = nf["id"]
            if payload.only_missing and ((ext_id and ext_id in existing_ext) or ((home.lower(), away.lower()) in existing_pairs)):
                skipped += 1; continue
            time_text = (raw_fx.get("time") or nf["time_mmt"] or "TBD").strip()
            match_date = normalize_api_date(raw_fx.get("match_date") or nf["match_date_mmt"]) or base_date
            kickoff_iso = (raw_fx.get("kickoff_iso") or nf["kickoff_iso"] or "").strip()
            max_order += 1
            conn.execute(
                "INSERT INTO board_rows (board_type, sort_order, time_text, match_date, kickoff_iso, hdp_text, home, away, away_hdp_text, ou_text, external_fixture_id) VALUES (?, ?, ?, ?, ?, '-', ?, ?, '-', '-', ?)",
                (bt, max_order, time_text, match_date, kickoff_iso, home, away, ext_id),
            )
            if ext_id:
                existing_ext.add(ext_id)
            existing_pairs.add((home.lower(), away.lower()))
            added += 1
        update_goal_score_log(conn, bt)
    if added > 0:
        await broadcast_event("board_updated", {"board_type": bt, "imported": added})
    return {"ok": True, "added": added, "skipped": skipped}


@app.post("/api/admin/sync-scores")
async def api_sync_scores(date: Optional[str] = None, _: None = Depends(require_admin)):
    return await run_score_sync_cycle(date=date, source="manual", strict=True)
