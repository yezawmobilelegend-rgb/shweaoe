import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
import pandas as pd
import streamlit as st

DB_PATH = Path("mix555_local.db")
MAX_STAKE = 100_000
MIN_MIX_LEGS = 3
MAX_MIX_LEGS = 7
MIX_TAX_RATE = 0.20  # 20% အကောက်

st.set_page_config(page_title="555 Mix & BD Board (Streamlit)", layout="wide")

st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@500;600;700;800&display=swap');

    .stApp {
        background:
            radial-gradient(circle at 12% 0%, rgba(16, 185, 129, 0.14), transparent 36%),
            radial-gradient(circle at 90% 10%, rgba(56, 189, 248, 0.12), transparent 34%),
            #090d14;
        color: #e6edf3;
        font-family: 'Inter', sans-serif;
    }
    .block-container {
        padding-top: 1rem;
        padding-bottom: 2.5rem;
        max-width: 1220px;
    }
    .hero-banner {
        background: linear-gradient(135deg, rgba(16, 185, 129, 0.18), rgba(15, 23, 42, 0.92) 55%, rgba(245, 158, 11, 0.14));
        border: 1px solid rgba(148, 163, 184, 0.22);
        border-radius: 16px;
        padding: 14px 18px;
        margin-bottom: 12px;
    }
    .hero-title {
        font-size: 1.45rem;
        font-weight: 800;
        background: linear-gradient(90deg, #ffffff, #6ee7b7, #fbbf24);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
    }
    .hero-sub { color: #94a3b8; font-size: 0.84rem; margin-top: 3px; }

    div[data-testid="stTabs"] [data-baseweb="tab-list"] {
        gap: 8px;
        background: rgba(15, 23, 42, 0.85);
        padding: 7px;
        border-radius: 14px;
        border: 1px solid rgba(148, 163, 184, 0.18);
        overflow-x: auto;
    }
    div[data-testid="stTabs"] [data-baseweb="tab"] {
        height: 42px;
        border-radius: 10px;
        padding: 0 15px;
        color: #94a3b8;
        font-weight: 700;
        white-space: nowrap;
    }
    div[data-testid="stTabs"] [aria-selected="true"] {
        color: #06281e !important;
        background: linear-gradient(135deg, #34d399, #10b981) !important;
    }
    div[data-testid="stTabs"] [data-baseweb="tab-highlight"] { display: none !important; }

    .board-wrap {
        background: #f8fafc;
        color: #0f172a;
        border: 2px solid #334155;
        border-radius: 10px;
        overflow: hidden;
        margin-bottom: 10px;
        box-shadow: 0 10px 26px rgba(0, 0, 0, 0.35);
    }
    .board-titlebar {
        background: #0f172a;
        color: #f8fafc;
        padding: 9px 14px;
        display: flex;
        justify-content: space-between;
        align-items: center;
        font-weight: 800;
        font-size: 1rem;
    }
    .board-date {
        background: #10b981;
        color: #052e16;
        padding: 2px 10px;
        border-radius: 999px;
        font-size: 0.82rem;
        font-weight: 800;
    }
    .board-table {
        width: 100%;
        border-collapse: collapse;
        font-size: 0.88rem;
    }
    .board-table th {
        background: #e2e8f0;
        color: #0f172a;
        border: 1px solid #94a3b8;
        padding: 6px 6px;
        text-align: center;
        font-weight: 800;
    }
    .board-table td {
        border: 1px solid #cbd5e1;
        padding: 6px 6px;
        vertical-align: middle;
    }
    .td-time  { width: 10%; text-align: center; font-weight: 700; color: #334155; }
    .td-hdp   { width: 13%; text-align: center; font-weight: 800; color: #0f172a; background: #f1f5f9; }
    .td-home  { width: 23%; text-align: right; font-weight: 700; }
    .td-away  { width: 23%; text-align: left; font-weight: 700; }
    .td-ahdp  { width: 13%; text-align: center; font-weight: 800; color: #0f172a; background: #f8fafc; }
    .td-ou    { width: 18%; text-align: center; font-weight: 800; color: #0f172a; background: #e2e8f0; }
    .board-rules {
        background: #e2e8f0;
        color: #0f172a;
        border-top: 2px solid #334155;
        padding: 10px 14px;
        font-size: 0.88rem;
        line-height: 1.55;
        white-space: pre-line;
    }
    .user-card {
        background: linear-gradient(145deg, rgba(16, 185, 129, 0.14), rgba(15, 23, 42, 0.95));
        border: 1px solid rgba(52, 211, 153, 0.35);
        border-radius: 12px;
        padding: 12px 14px;
        margin: 6px 0 12px 0;
    }
    .badge { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 0.74rem; font-weight: 700; }
    .badge-win { background: rgba(16, 185, 129, 0.22); color: #6ee7b7; }
    .badge-lose { background: rgba(239, 68, 68, 0.2); color: #fca5a5; }
    .badge-pending { background: rgba(245, 158, 11, 0.2); color: #fcd34d; }
    </style>
    """,
    unsafe_allow_html=True,
)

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


def adjust_user_balance(user_id: int, delta: float, entry_type: str, detail: str):
    with get_conn() as conn:
        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (delta, user_id))
        record_ledger(conn, user_id, entry_type, delta, detail)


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


def get_board_meta(board_type: str) -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM boards WHERE board_type = ?", (board_type,)).fetchone()
        return dict(row) if row else {"board_type": board_type, "title": board_type, "board_date": "", "rules_text": ""}


def get_board_rows(board_type: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM board_rows WHERE board_type = ? ORDER BY sort_order ASC, id ASC",
            (board_type,),
        ).fetchall()
        return [dict(r) for r in rows]


def init_session():
    if "slip_mode" not in st.session_state:
        st.session_state.slip_mode = "MIX"
    if "legs" not in st.session_state:
        st.session_state.legs = []
    if "active_user_id" not in st.session_state:
        with get_conn() as conn:
            row = conn.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1").fetchone()
            st.session_state.active_user_id = row["id"] if row else None


def toggle_leg(leg: dict):
    mode = st.session_state.slip_mode
    existing_idx = next((i for i, x in enumerate(st.session_state.legs) if x["key"] == leg["key"]), None)
    if existing_idx is not None:
        st.session_state.legs.pop(existing_idx)
        return

    st.session_state.legs = [x for x in st.session_state.legs if x["row_id"] != leg["row_id"]]

    if mode == "SINGLE":
        st.session_state.legs = [leg]
    else:
        if len(st.session_state.legs) >= MAX_MIX_LEGS:
            st.toast(f"မောင်းအတွက် အများဆုံး {MAX_MIX_LEGS} သင်းသာ ရွေးနိုင်ပါသည်။", icon="⚠️")
            return
        st.session_state.legs.append(leg)


def calc_payout(mode: str, stake: float, legs: list[dict]):
    if not legs or stake <= 0:
        return 0.0, 0.0, 0.0
    if mode == "SINGLE":
        gross = stake * legs[0]["odds"]
        return gross, 0.0, gross
    gross = stake
    for leg in legs:
        gross *= leg["odds"]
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


def place_slip(user_id: int, mode: str, stake: float, legs: list[dict]):
    gross, tax, net = calc_payout(mode, stake, legs)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        bal = conn.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"]
        if bal < stake:
            raise ValueError("Insufficient balance")
        conn.execute("UPDATE users SET balance = ? WHERE id = ?", (bal - stake, user_id))
        cur = conn.execute(
            """
            INSERT INTO slips
            (user_id, created_at, slip_type, stake, gross_payout, tax_amount, net_payout, legs_json, status, settled_credited)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 0)
            """,
            (user_id, now, mode, stake, gross, tax, net, json.dumps(legs, ensure_ascii=False)),
        )
        record_ledger(conn, user_id, "BET_DEBIT", -stake, f"Slip #{cur.lastrowid} ({mode}) stake deducted")


def settle_slip(slip_id: int, new_status: str):
    with get_conn() as conn:
        slip = conn.execute("SELECT * FROM slips WHERE id = ?", (slip_id,)).fetchone()
        if not slip:
            return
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


def render_board_card(board_type: str, scope: str, allow_pick: bool = True):
    meta = get_board_meta(board_type)
    rows = get_board_rows(board_type)

    trs = []
    for r in rows:
        away_hdp = r.get("away_hdp_text") or "-"
        trs.append(
            f"<tr>"
            f"<td class='td-time'>{r.get('time_text','')}</td>"
            f"<td class='td-hdp'>{r.get('hdp_text','-')}</td>"
            f"<td class='td-home'>{r.get('home','')}</td>"
            f"<td class='td-away'>{r.get('away','')}</td>"
            f"<td class='td-ahdp'>{away_hdp}</td>"
            f"<td class='td-ou'>{r.get('ou_text','-')}</td>"
            f"</tr>"
        )
    if not trs:
        trs.append("<tr><td colspan='6' style='text-align:center;padding:12px;color:#64748b;'>ပွဲစဉ် မရှိသေးပါ</td></tr>")

    html = (
        f"<div class='board-wrap'>"
        f"<div class='board-titlebar'><span>{meta['title']}</span><span class='board-date'>Date: {meta['board_date']}</span></div>"
        f"<table class='board-table'>"
        f"<thead><tr>"
        f"<th>အချိန်</th><th>အသင်းပေါက်ကြေး</th><th>အိမ်ကွင်း</th><th>အဝေးကွင်း</th><th>အသင်းပေါက်ကြေး</th><th>ဂိုးပေါင်းကြေး</th>"
        f"</tr></thead>"
        f"<tbody>{''.join(trs)}</tbody>"
        f"</table>"
        f"<div class='board-rules'>{meta['rules_text']}</div>"
        f"</div>"
    )
    st.markdown(html, unsafe_allow_html=True)

    if allow_pick and rows:
        selected_keys = {x["key"] for x in st.session_state.legs}
        with st.expander(f"⚡ {meta['title']} ထဲမှ ရွေးချယ်ရန် ({len(rows)} ပွဲ)", expanded=False):
            for r in rows:
                away_hdp = r.get("away_hdp_text") or "-"
                c1, c2, c3, c4 = st.columns(4)

                sel_h = f"{board_type}_{r['id']}_HDP_H"
                if c1.button(
                    f"အိမ်ကွင်း {r['home']} ({r['hdp_text']})",
                    key=f"{scope}_{sel_h}",
                    type="primary" if sel_h in selected_keys else "secondary",
                    use_container_width=True,
                ):
                    toggle_leg({
                        "key": sel_h, "row_id": f"{board_type}_{r['id']}", "market": "HDP",
                        "label": f"[{board_type}] {r['home']} ({r['hdp_text']})",
                        "odds": float(r.get("home_odds") or 1.90),
                    })
                    st.rerun()

                sel_a = f"{board_type}_{r['id']}_HDP_A"
                if c2.button(
                    f"အဝေးကွင်း {r['away']} ({away_hdp})",
                    key=f"{scope}_{sel_a}",
                    type="primary" if sel_a in selected_keys else "secondary",
                    use_container_width=True,
                ):
                    toggle_leg({
                        "key": sel_a, "row_id": f"{board_type}_{r['id']}", "market": "HDP",
                        "label": f"[{board_type}] {r['away']} ({away_hdp})",
                        "odds": float(r.get("away_odds") or 1.90),
                    })
                    st.rerun()

                sel_o = f"{board_type}_{r['id']}_OU_O"
                if c3.button(
                    f"Over ({r['ou_text']})",
                    key=f"{scope}_{sel_o}",
                    type="primary" if sel_o in selected_keys else "secondary",
                    use_container_width=True,
                ):
                    toggle_leg({
                        "key": sel_o, "row_id": f"{board_type}_{r['id']}", "market": "OU",
                        "label": f"[{board_type}] {r['home']} Over ({r['ou_text']})",
                        "odds": float(r.get("over_odds") or 1.90),
                    })
                    st.rerun()

                sel_u = f"{board_type}_{r['id']}_OU_U"
                if c4.button(
                    f"Under ({r['ou_text']})",
                    key=f"{scope}_{sel_u}",
                    type="primary" if sel_u in selected_keys else "secondary",
                    use_container_width=True,
                ):
                    toggle_leg({
                        "key": sel_u, "row_id": f"{board_type}_{r['id']}", "market": "OU",
                        "label": f"[{board_type}] {r['home']} Under ({r['ou_text']})",
                        "odds": float(r.get("under_odds") or 1.90),
                    })
                    st.rerun()


def render_boards_tab():
    sub_all, sub_mix, sub_bd = st.tabs(["📊 နှစ်ခုလုံး (မောင်း + BD)", "🎯 မောင်းဇယား", "🛡️ BD ဇယား"])
    with sub_all:
        render_board_card("MIX", scope="all", allow_pick=True)
        render_board_card("BD", scope="all", allow_pick=True)
    with sub_mix:
        render_board_card("MIX", scope="mix", allow_pick=True)
    with sub_bd:
        render_board_card("BD", scope="bd", allow_pick=True)


def render_admin_board_editor(board_type: str, scope: str):
    meta = get_board_meta(board_type)
    rows = get_board_rows(board_type)

    st.markdown(f"### {meta['title']} Manual Editor")
    c_d, c_t = st.columns([1, 2])
    new_date = c_d.text_input("Date", value=meta["board_date"], key=f"{scope}_date_{board_type}")
    new_title = c_t.text_input("ခေါင်းစဉ်", value=meta["title"], key=f"{scope}_title_{board_type}")
    new_rules = st.text_area("စည်းကမ်းချက်များ", value=meta["rules_text"], height=110, key=f"{scope}_rules_{board_type}")

    df_init = pd.DataFrame(
        [
            {
                "အချိန်": r["time_text"],
                "အသင်းပေါက်ကြေး": r["hdp_text"],
                "အိမ်ကွင်း": r["home"],
                "အဝေးကွင်း": r["away"],
                "အဝေးပေါက်ကြေး": r.get("away_hdp_text") or "-",
                "ဂိုးပေါင်းကြေး": r["ou_text"],
                "HomeOdds": float(r["home_odds"]),
                "AwayOdds": float(r["away_odds"]),
                "OverOdds": float(r["over_odds"]),
                "UnderOdds": float(r["under_odds"]),
            }
            for r in rows
        ],
        columns=[
            "အချိန်", "အသင်းပေါက်ကြေး", "အိမ်ကွင်း", "အဝေးကွင်း",
            "အဝေးပေါက်ကြေး", "ဂိုးပေါင်းကြေး", "HomeOdds", "AwayOdds", "OverOdds", "UnderOdds",
        ],
    )

    edited_df = st.data_editor(
        df_init,
        num_rows="dynamic",
        use_container_width=True,
        key=f"{scope}_editor_{board_type}",
    )

    if st.button(f"💾 {meta['title']} သိမ်းမည်", type="primary", key=f"{scope}_save_{board_type}"):
        with get_conn() as conn:
            conn.execute(
                "UPDATE boards SET title = ?, board_date = ?, rules_text = ? WHERE board_type = ?",
                (new_title.strip() or meta["title"], new_date.strip(), new_rules, board_type),
            )
            conn.execute("DELETE FROM board_rows WHERE board_type = ?", (board_type,))
            for idx, rec in edited_df.iterrows():
                home = str(rec.get("အိမ်ကွင်း") or "").strip()
                away = str(rec.get("အဝေးကွင်း") or "").strip()
                if not home and not away:
                    continue
                conn.execute(
                    """
                    INSERT INTO board_rows
                    (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text, home_odds, away_odds, over_odds, under_odds)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        board_type,
                        int(idx) + 1,
                        str(rec.get("အချိန်") or "").strip(),
                        str(rec.get("အသင်းပေါက်ကြေး") or "-").strip(),
                        home,
                        away,
                        str(rec.get("အဝေးပေါက်ကြေး") or "-").strip(),
                        str(rec.get("ဂိုးပေါင်းကြေး") or "-").strip(),
                        float(rec.get("HomeOdds") or 1.90),
                        float(rec.get("AwayOdds") or 1.90),
                        float(rec.get("OverOdds") or 1.90),
                        float(rec.get("UnderOdds") or 1.90),
                    ),
                )
        st.success(f"{meta['title']} သိမ်းဆည်းပြီးပါပြီ။")
        st.rerun()

    st.caption("Bulk Paste Helper (ဥပမာ: `PSG 1-50 Vs လိုင်ယွန်/4+20`)")
    bulk_text = st.text_area("အမြန်ထည့်ရန်", height=75, key=f"{scope}_bulk_{board_type}")
    bulk_time = st.text_input("အချိန် (optional)", value="22:00", key=f"{scope}_btime_{board_type}")
    if st.button(f"➕ Bulk Append ({board_type})", key=f"{scope}_bapp_{board_type}"):
        lines = [x.strip() for x in bulk_text.splitlines() if x.strip()]
        if lines:
            with get_conn() as conn:
                max_ord = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), 0) AS m FROM board_rows WHERE board_type = ?",
                    (board_type,),
                ).fetchone()["m"]
                for i, ln in enumerate(lines):
                    p = parse_match_line(ln)
                    conn.execute(
                        """
                        INSERT INTO board_rows
                        (board_type, sort_order, time_text, hdp_text, home, away, away_hdp_text, ou_text)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (board_type, max_ord + i + 1, bulk_time.strip(), p["hdp_text"], p["home"], p["away"], p["away_hdp_text"], p["ou_text"]),
                    )
            st.success(f"{len(lines)} ပွဲ ထည့်ပြီးပါပြီ။")
            st.rerun()


def render_sidebar_slip():
    with get_conn() as conn:
        users = [dict(r) for r in conn.execute("SELECT * FROM users ORDER BY username ASC").fetchall()]
    if not users:
        return
    user_map = {u["id"]: u for u in users}
    user_ids = [u["id"] for u in users]
    if st.session_state.active_user_id not in user_map:
        st.session_state.active_user_id = user_ids[0]

    selected_uid = st.selectbox(
        "👤 User Account",
        options=user_ids,
        index=user_ids.index(st.session_state.active_user_id),
        format_func=lambda uid: f"{user_map[uid]['username']} ({user_map[uid]['balance']:,.0f} ကျပ်)",
    )
    st.session_state.active_user_id = selected_uid
    active_user = user_map[selected_uid]

    st.markdown(
        f"<div class='user-card'><div style='font-size:0.78rem;color:#94a3b8;'>ACTIVE USER</div>"
        f"<div style='font-weight:800;font-size:1.05rem;'>{active_user['username']}</div>"
        f"<div style='color:#6ee7b7;font-weight:800;font-size:1.1rem;'>{active_user['balance']:,.0f} ကျပ်</div></div>",
        unsafe_allow_html=True,
    )

    mode = st.radio(
        "အမျိုးအစား",
        options=["MIX", "SINGLE"],
        format_func=lambda x: "မောင်း (3–7 · 20%)" if x == "MIX" else "BD (1)",
        index=0 if st.session_state.slip_mode == "MIX" else 1,
    )
    if mode != st.session_state.slip_mode:
        st.session_state.slip_mode = mode
        if mode == "SINGLE" and len(st.session_state.legs) > 1:
            st.session_state.legs = st.session_state.legs[:1]
        st.rerun()

    legs = st.session_state.legs
    hdp_cnt = sum(1 for x in legs if x["market"] == "HDP")
    st.caption(f"ရွေးပြီး: {len(legs)} | HDP: {hdp_cnt} | O/U: {len(legs) - hdp_cnt}")

    for i, leg in enumerate(legs):
        col_l, col_r = st.columns([5, 1])
        col_l.caption(f"{i+1}. {leg['label']} [{leg['market']}]")
        if col_r.button("✕", key=f"rm_{leg['key']}"):
            st.session_state.legs.pop(i)
            st.rerun()

    stake = st.number_input("လောင်းကြေး (Max 100,000)", min_value=0, max_value=MAX_STAKE, step=5000, value=10000)
    gross, tax, net = calc_payout(mode, float(stake), legs)

    st.write(f"Gross: **{gross:,.0f}**")
    if mode == "MIX":
        st.write(f"အကောက် 20%: **-{tax:,.0f}**")
    st.write(f"(+) ခန့်မှန်း: **{net:,.0f} ကျပ်**")

    errors = validate_slip(mode, float(stake), legs, float(active_user["balance"]))
    for e in errors:
        st.error(e)

    c1, c2 = st.columns(2)
    if c1.button("ထိုးမည်", type="primary", disabled=bool(errors), use_container_width=True):
        place_slip(selected_uid, mode, float(stake), legs)
        st.session_state.legs = []
        st.success("စလစ်တင်ပြီးပါပြီ။")
        st.rerun()
    if c2.button("ရှင်း", use_container_width=True):
        st.session_state.legs = []
        st.rerun()


def render_users_tab():
    st.subheader("User Accounts & Balance")
    with st.form("create_user_form", clear_on_submit=True):
        c1, c2, c3 = st.columns([2, 2, 1])
        uname = c1.text_input("Username")
        init_bal = c2.number_input("စတင်ထည့်မည့် ငွေပမာဏ", min_value=0.0, value=100000.0, step=10000.0)
        note = c3.text_input("မှတ်ချက်", value="")
        if st.form_submit_button("Account ဖွင့်မည်", type="primary"):
            if uname.strip():
                try:
                    with get_conn() as conn:
                        cur = conn.execute(
                            "INSERT INTO users (username, balance, note) VALUES (?, ?, ?)",
                            (uname.strip(), float(init_bal), note.strip()),
                        )
                        record_ledger(conn, cur.lastrowid, "OPENING_BALANCE", float(init_bal), "Account created")
                    st.rerun()
                except sqlite3.IntegrityError:
                    st.error("Username ရှိပြီးသား ဖြစ်နေပါတယ်။")

    with get_conn() as conn:
        users = [dict(r) for r in conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()]
    for u in users:
        with st.container(border=True):
            c1, c2, c3, c4 = st.columns([2, 2, 2, 2])
            c1.markdown(f"**{u['username']}**  \n`{u['note']}`")
            c2.metric("လက်ကျန်ငွေ", f"{u['balance']:,.0f} ကျပ်")
            adj_amt = c3.number_input("ပမာဏ", min_value=0.0, step=10000.0, value=50000.0, key=f"adj_{u['id']}")
            with c4:
                b_add, b_sub = st.columns(2)
                if b_add.button("(+) ထည့်", key=f"add_{u['id']}", use_container_width=True):
                    adjust_user_balance(u["id"], +float(adj_amt), "MANUAL_TOPUP", "Admin top-up")
                    st.rerun()
                if b_sub.button("(-) နုတ်", key=f"sub_{u['id']}", use_container_width=True):
                    adjust_user_balance(u["id"], -float(adj_amt), "MANUAL_DEDUCT", "Admin deduct")
                    st.rerun()


def render_history_tab():
    st.subheader("စလစ်မှတ်တမ်း & Settlement")
    with get_conn() as conn:
        slips = [
            dict(r)
            for r in conn.execute(
                """
                SELECT s.*, COALESCE(u.username, 'user01') AS username
                FROM slips s LEFT JOIN users u ON s.user_id = u.id
                ORDER BY s.id DESC
                """
            ).fetchall()
        ]
    for s in slips:
        legs = json.loads(s["legs_json"])
        status = s["status"]
        badge_cls = "badge-win" if status == "WIN" else ("badge-lose" if status == "LOSE" else "badge-pending")
        with st.container(border=True):
            c1, c2, c3 = st.columns([3, 2, 3])
            c1.markdown(
                f"**#{s['id']}** · `{s['username']}` · `{s['slip_type']}` <span class='badge {badge_cls}'>{status}</span>",
                unsafe_allow_html=True,
            )
            c2.caption(s["created_at"])
            c3.write(f"Stake: **-{s['stake']:,.0f}** | (+) Win: **+{s['net_payout']:,.0f}**")
            for leg in legs:
                st.caption(f"• {leg['label']} ({leg['market']})")
            b1, b2, b3 = st.columns(3)
            if b1.button("WIN (+ ပေါင်း)", key=f"win_{s['id']}", use_container_width=True):
                settle_slip(s["id"], "WIN")
                st.rerun()
            if b2.button("LOSE", key=f"lose_{s['id']}", use_container_width=True):
                settle_slip(s["id"], "LOSE")
                st.rerun()
            if b3.button("PENDING", key=f"pend_{s['id']}", use_container_width=True):
                settle_slip(s["id"], "PENDING")
                st.rerun()


init_db()
init_session()

st.markdown(
    """
    <div class="hero-banner">
        <div class="hero-title">⚽ 555 MIX & BD BOARD</div>
        <div class="hero-sub">မောင်းဇယား + BD ဇယား · Manual Table Editor · Date & စည်းကမ်းချက်များ · User Balance Ledger</div>
    </div>
    """,
    unsafe_allow_html=True,
)

with st.sidebar:
    render_sidebar_slip()

t1, t2, t3, t4 = st.tabs(["📋 ကြေးစာရင်း", "🛠️ Admin ဇယားပြင်ရန်", "👤 Users & Balance", "🧾 စလစ်မှတ်တမ်း"])
with t1:
    render_boards_tab()
with t2:
    sub_m, sub_b = st.tabs(["🎯 မောင်းဇယား Edit", "🛡️ BD ဇယား Edit"])
    with sub_m:
        render_admin_board_editor("MIX", scope="adm_mix")
    with sub_b:
        render_admin_board_editor("BD", scope="adm_bd")
with t3:
    render_users_tab()
with t4:
    render_history_tab()
