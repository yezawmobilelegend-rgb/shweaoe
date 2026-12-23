import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import List

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"
DB_PATH = BASE_DIR / "mix555_local.db"

MAX_STAKE = 100_000
MIN_MIX_LEGS = 3
MAX_MIX_LEGS = 7
MIX_TAX_RATE = 0.20  # 20% အကောက်

DEFAULT_RULES_MIX = (
    "စည်းကမ်းချက်များ\n"
    "• မောင်း (3–7 သင်း) · အကောက် 20% · Max Limit 100,000 MMK\n"
    "• ဂိုးပေါင်းချည်း ရွေးမရပါ — ဘော်ဒီ/HDP အနည်းဆုံး ၁ သင်း ပါရမည်\n"
    "• ဇယားထဲပါသော အသင်းများပါလျှင် ဒိုင်စားမည်"
)

DEFAULT_RULES_BD = (
    "စည်းကမ်းချက်များ\n"
    "• BD (ဘော်ဒီ/ရိုးရိုး) Max Limit 100,000 MMK\n"
    "• တစ်ပွဲတည်း ဘော်ဒီ/ဂိုးပေါင်း တွဲမရ\n"
    "• ဇယားထဲပါသော အသင်းများပါလျှင် ဒိုင်စားမည်"
)

app = FastAPI(title="ရွှေအိုး - Mix & BD Board")

STATIC_DIR.mkdir(exist_ok=True)
TEMPLATES_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _table_columns(conn, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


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
        home = m.group(1).strip()
        hdp_text = m.group(2).strip()
    else:
        home = left
        hdp_text = "-"

    return {"hdp_text": hdp_text, "home": home, "away": away, "away_hdp_text": "-", "ou_text": ou_text or "-"}


def record_ledger(conn, user_id: int, entry_type: str, amount: float, detail: str):
    bal = conn.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"]
    conn.execute(
        """
        INSERT INTO ledger (user_id, created_at, entry_type, amount, balance_after, detail)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (user_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), entry_type, amount, bal, detail),
    )


def init_db():
    today_str = datetime.now().strftime("%Y-%m-%d")
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                balance REAL NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS boards (
                board_type TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                board_date TEXT NOT NULL,
                rules_text TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS board_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                board_type TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                time_text TEXT NOT NULL DEFAULT '',
                hdp_text TEXT NOT NULL DEFAULT '-',
                home TEXT NOT NULL DEFAULT '',
                away TEXT NOT NULL DEFAULT '',
                away_hdp_text TEXT NOT NULL DEFAULT '-',
                ou_text TEXT NOT NULL DEFAULT '-',
                home_odds REAL NOT NULL DEFAULT 1.90,
                away_odds REAL NOT NULL DEFAULT 1.90,
                over_odds REAL NOT NULL DEFAULT 1.90,
                under_odds REAL NOT NULL DEFAULT 1.90
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS slips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                slip_type TEXT NOT NULL,
                stake REAL NOT NULL,
                gross_payout REAL NOT NULL,
                tax_amount REAL NOT NULL,
                net_payout REAL NOT NULL,
                legs_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                settled_credited INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                entry_type TEXT NOT NULL,
                amount REAL NOT NULL,
                balance_after REAL NOT NULL,
                detail TEXT NOT NULL
            )
            """
        )

        # Safe migrations
        row_cols = _table_columns(conn, "board_rows")
        if "away_hdp_text" not in row_cols:
            conn.execute("ALTER TABLE board_rows ADD COLUMN away_hdp_text TEXT NOT NULL DEFAULT '-'")

        slip_cols = _table_columns(conn, "slips")
        if "user_id" not in slip_cols:
            conn.execute("ALTER TABLE slips ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
        if "settled_credited" not in slip_cols:
            conn.execute("ALTER TABLE slips ADD COLUMN settled_credited INTEGER NOT NULL DEFAULT 0")

        conn.execute(
            "INSERT OR IGNORE INTO boards (board_type, title, board_date, rules_text) VALUES (?, ?, ?, ?)",
            ("MIX", "မောင်းဇယား", today_str, DEFAULT_RULES_MIX),
        )
        conn.execute(
            "INSERT OR IGNORE INTO boards (board_type, title, board_date, rules_text) VALUES (?, ?, ?, ?)",
            ("BD", "BD ဇယား", today_str, DEFAULT_RULES_BD),
        )

        if conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] == 0:
            conn.executemany(
                "INSERT INTO users (username, balance, note) VALUES (?, ?, ?)",
                [("user01", 500000, "Demo account"), ("user02", 250000, "Demo account")],
            )

        if conn.execute("SELECT COUNT(*) AS c FROM board_rows").fetchone()["c"] == 0:
            seed_rows = [
                ("MIX", 1, "6:00", "-60", "ဖီအို", "ဘိုလော့နာ", "-", "3+90"),
                ("MIX", 2, "7:00", "-50", "ဒမ်စတတ်", "ဂရုသာဖတ်", "-", "3+80"),
                ("MIX", 3, "7:30", "1-20", "ဗယ်လီကာနို", "မာလာဂါ", "-", "3+10"),
                ("MIX", 4, "8:30", "2+80", "ဘရိုက်တန်", "အစ်ဆွစ်", "-", "3-10"),
                ("BD", 1, "22:00", "1-50", "PSG", "လိုင်ယွန်", "-", "4+20"),
                ("BD", 2, "23:30", "1-80", "ဘိုင်ယန်", "ဟော့ဖန်ဟိန်း", "-", "4-20"),
            ]
            conn.executemany(
                """
                INSERT INTO board_rows
                (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                seed_rows,
            )


def calc_payout(mode: str, stake: float, legs: list[dict]):
    if not legs or stake <= 0:
        return 0.0, 0.0, 0.0
    if mode == "SINGLE":
        gross = stake * float(legs[0]["odds"])
        return gross, 0.0, gross
    gross = stake
    for leg in legs:
        gross *= float(leg["odds"])
    tax = gross * MIX_TAX_RATE
    net = gross - tax
    return gross, tax, net


def validate_slip(mode: str, stake: float, legs: list[dict], user_balance: float) -> list[str]:
    errors = []
    if stake <= 0:
        errors.append("လောင်းကြေး ထည့်ပါ။")
    if stake > MAX_STAKE:
        errors.append(f"Max limit မှာ {MAX_STAKE:,} ကျပ် ဖြစ်ပါသည်။")
    if stake > user_balance:
        errors.append(f"User လက်ကျန်ငွေ မလုံလောက်ပါ ({user_balance:,.0f} ကျပ်)။")

    if mode == "SINGLE":
        if len(legs) != 1:
            errors.append("BD အတွက် ၁ သင်းသာ ရွေးပါ။")
    else:
        if not (MIN_MIX_LEGS <= len(legs) <= MAX_MIX_LEGS):
            errors.append(f"မောင်းအတွက် {MIN_MIX_LEGS}–{MAX_MIX_LEGS} သင်း ရွေးရပါမည်။")
        if not any(leg["market"] == "HDP" for leg in legs):
            errors.append("ဂိုးပေါင်းချည်း ရွေးမရပါ — ဘော်ဒီ/HDP အနည်းဆုံး ၁ သင်း ပါရပါမည်။")
    return errors


init_db()


class LegItem(BaseModel):
    key: str
    row_id: str
    market: str
    label: str
    odds: float


class PlaceSlipRequest(BaseModel):
    user_id: int
    mode: str
    stake: float
    legs: List[LegItem]


class CreateUserRequest(BaseModel):
    username: str
    balance: float = 0.0
    note: str = ""


class AdjustBalanceRequest(BaseModel):
    delta: float
    detail: str = "Admin adjust"


class SettleSlipRequest(BaseModel):
    status: str  # WIN | LOSE | PENDING


class BulkAppendRequest(BaseModel):
    time_text: str = "22:00"
    bulk_text: str


@app.get("/", response_class=HTMLResponse)
def read_root():
    candidates = [
        TEMPLATES_DIR / "index.html",
        BASE_DIR / "templates" / "index.html",
        BASE_DIR / "index.html",
        BASE_DIR / "Index.html",
        Path.cwd() / "templates" / "index.html",
    ]
    for p in candidates:
        if p.exists() and p.is_file():
            return FileResponse(p, media_type="text/html; charset=utf-8")
    return HTMLResponse(
        content=(
            "<h3>templates/index.html မတွေ့ပါ</h3>"
            "<p><a href='/static/logo.jpg'>Logo စစ်ရန်</a> · <a href='/docs'>API Docs</a></p>"
        ),
        status_code=200,
    )


@app.get("/api/boards/{board_type}")
def api_get_board(board_type: str):
    bt = board_type.upper()
    with get_conn() as conn:
        meta = conn.execute("SELECT * FROM boards WHERE board_type = ?", (bt,)).fetchone()
        rows = conn.execute(
            "SELECT * FROM board_rows WHERE board_type = ? ORDER BY sort_order ASC, id ASC", (bt,)
        ).fetchall()
    if not meta:
        raise HTTPException(status_code=404, detail="Board not found")
    return {"meta": dict(meta), "rows": [dict(r) for r in rows]}


@app.post("/api/boards/{board_type}/bulk")
def api_bulk_append(board_type: str, payload: BulkAppendRequest):
    bt = board_type.upper()
    lines = [x.strip() for x in payload.bulk_text.splitlines() if x.strip()]
    if not lines:
        return {"added": 0}
    with get_conn() as conn:
        max_ord = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) AS m FROM board_rows WHERE board_type = ?", (bt,)
        ).fetchone()["m"]
        for i, ln in enumerate(lines):
            p = parse_match_line(ln)
            conn.execute(
                """
                INSERT INTO board_rows
                (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bt,
                    max_ord + i + 1,
                    payload.time_text.strip(),
                    p["hdp_text"],
                    p["home"],
                    p["away"],
                    p["away_hdp_text"],
                    p["ou_text"],
                ),
            )
    return {"added": len(lines)}


@app.delete("/api/boards/rows/{row_id}")
def api_delete_row(row_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM board_rows WHERE id = ?", (row_id,))
    return {"ok": True}


@app.get("/api/users")
def api_get_users():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/users")
def api_create_user(payload: CreateUserRequest):
    if not payload.username.strip():
        raise HTTPException(status_code=400, detail="Username is required")
    try:
        with get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO users (username, balance, note) VALUES (?, ?, ?)",
                (payload.username.strip(), float(payload.balance), payload.note.strip()),
            )
            record_ledger(conn, cur.lastrowid, "OPENING_BALANCE", float(payload.balance), "Account created")
        return {"id": cur.lastrowid}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="Username ရှိပြီးသား ဖြစ်နေပါတယ်။")


@app.post("/api/users/{user_id}/balance")
def api_adjust_balance(user_id: int, payload: AdjustBalanceRequest):
    entry_type = "MANUAL_TOPUP" if payload.delta >= 0 else "MANUAL_DEDUCT"
    with get_conn() as conn:
        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (payload.delta, user_id))
        record_ledger(conn, user_id, entry_type, payload.delta, payload.detail)
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return dict(user)


@app.post("/api/slips")
def api_place_slip(payload: PlaceSlipRequest):
    legs_dict = [l.model_dump() if hasattr(l, "model_dump") else l.dict() for l in payload.legs]
    with get_conn() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (payload.user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        errors = validate_slip(payload.mode, payload.stake, legs_dict, float(user["balance"]))
        if errors:
            raise HTTPException(status_code=400, detail=" | ".join(errors))

        gross, tax, net = calc_payout(payload.mode, payload.stake, legs_dict)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (payload.stake, payload.user_id))
        cur = conn.execute(
            """
            INSERT INTO slips
            (user_id, created_at, slip_type, stake, gross_payout, tax_amount, net_payout, legs_json, status, settled_credited)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 0)
            """,
            (
                payload.user_id,
                now,
                payload.mode,
                payload.stake,
                gross,
                tax,
                net,
                json.dumps(legs_dict, ensure_ascii=False),
            ),
        )
        record_ledger(conn, payload.user_id, "BET_DEBIT", -payload.stake, f"Slip #{cur.lastrowid} ({payload.mode}) stake deducted")
    return {"slip_id": cur.lastrowid, "net_payout": net}


@app.get("/api/slips")
def api_get_slips():
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.*, COALESCE(u.username, 'user01') AS username
            FROM slips s LEFT JOIN users u ON s.user_id = u.id
            ORDER BY s.id DESC
            """
        ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["legs"] = json.loads(d["legs_json"])
        result.append(d)
    return result


@app.post("/api/slips/{slip_id}/settle")
def api_settle_slip(slip_id: int, payload: SettleSlipRequest):
    new_status = payload.status.upper()
    with get_conn() as conn:
        slip = conn.execute("SELECT * FROM slips WHERE id = ?", (slip_id,)).fetchone()
        if not slip:
            raise HTTPException(status_code=404, detail="Slip not found")
        user_id = slip["user_id"]
        net = float(slip["net_payout"])
        credited = int(slip["settled_credited"])

        if new_status == "WIN":
            if credited == 0:
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
                conn.execute("UPDATE slips SET status = 'WIN', settled_credited = 1 WHERE id = ?", (slip_id,))
                record_ledger(conn, user_id, "WIN_CREDIT", +net, f"Slip #{slip_id} (+) credited")
            else:
                conn.execute("UPDATE slips SET status = 'WIN' WHERE id = ?", (slip_id,))
        else:
            if credited == 1:
                conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (net, user_id))
                record_ledger(conn, user_id, "REVERT_CREDIT", -net, f"Slip #{slip_id} credit reverted")
            conn.execute("UPDATE slips SET status = ?, settled_credited = 0 WHERE id = ?", (new_status, slip_id))
    return {"ok": True, "status": new_status}
