"""
YZ Engine — 555 Percentage Settlement System

Rules:
- Format: [whole][+/-][percent] — e.g. 1-30, 1+20, -60, 3+90
- HDP: diff = (home - away) - line
    * diff > 0 -> HOME WIN, AWAY LOSE (full)
    * diff < 0 -> HOME LOSE, AWAY WIN (full)
    * diff = 0 (push):
        - sign '+' -> HOME gets p%, AWAY loses p%
        - sign '-' -> HOME loses p%, AWAY gets p%
- OU: diff = (home + away) - line (same logic for OVER/UNDER)
- MIX settlement:
    * Stake is already deducted when placing slip
    * subtotal = stake x leg multipliers
    * tax = subtotal x YZM_TAX_RATE (18% tax on full formula amount)
    * net = subtotal - tax (credited to user balance)
- BD settlement:
    * Stake is already deducted when placing slip
    * WIN: profit = stake; tax = profit x BD_TAX_RATE (5%); net = stake + (profit - tax)
    * WIN_PCT p%: profit = stake x p%; tax = profit x BD_TAX_RATE (5%); net = stake + (profit - tax)
    * LOSE_PCT p%: refund = stake x (1 - p/100); tax = 0
    * DRAW: full stake refund; tax = 0
    * LOSE: 0
"""

import json
import re
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

# ============================================================
# YZ CONFIG
# ============================================================
YZM_TAX_RATE = 0.18
BD_TAX_RATE = 0.05
DEFAULT_BD_ODDS = 2.0

YZ_TAX_ON_PROFIT = True
YZ_MIX_TAX_ON_GROSS = True
MMT_TZ = ZoneInfo("Asia/Yangon")


# ============================================================
# YZ HELPERS
# ============================================================
def _yz_now() -> str:
    return datetime.now(MMT_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _yz_record_ledger(conn, user_id: int, entry_type: str, amount: float, detail: str):
    row = conn.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
    bal = float(row["balance"]) if row else 0.0
    conn.execute(
        "INSERT INTO ledger (user_id, created_at, entry_type, amount, balance_after, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, _yz_now(), entry_type, amount, bal, detail),
    )


def _yz_add_notification(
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
        (kind, title, message, logo_url, _yz_now(), user_id, int(is_admin)),
    )


def yz_praise_message(profit_amount: float, net_payout: float = 0.0, stake: float = 0.0) -> str:
    """Return Myanmar praise/near-miss message shown under a slip."""
    stake = float(stake or 0.0)
    net_payout = float(net_payout or 0.0)

    if stake > 0 and 0 < net_payout < stake:
        if net_payout >= stake * 0.8:
            return "✨ ထိုးကြေးအပြည့်မကျော်သေးပေမဲ့ မောင်းပေါက်ဖို့ အရမ်းနီးစပ်နေပါပြီ! နောက်တစ်ပွဲ ဆက်လှန်လိုက်ပါ။"
        return "💫 မောင်းမကျိုးဘဲ ပြန်ရငွေလေး ထွက်လာပြီ — နောက်တစ်ခါ ပေါက်ဖို့ ခြေလှမ်းနီးနေပါပြီ။"

    if net_payout >= 1_000_000 or profit_amount >= 1_000_000:
        return "👑 ဘုရင်ထွက်ပြီ! သိန်းကျော်မောင်းကြီး သိမ်းပိုက်လိုက်ပြီ — ဒီညကတော့ မင်းညပဲ!"
    if net_payout >= 500_000 or profit_amount >= 500_000:
        return "🔥 ရှယ်ပေါက်ကြီးပါ! ဒီလိုခြေစွမ်းမျိုးနဲ့ နောက်တစ်ပွဲလည်း ဆက်လှန်လိုက်ပါ။"
    if net_payout >= 200_000 or profit_amount >= 100_000:
        return "🎉 အမိုက်စား မောင်းပေါက်ပါပြီ! ခံစားချက်ကောင်းနေတုန်း နောက်တစ်ပွဲ ထပ်ဆွဲကြည့်ပါ။"
    if profit_amount >= 30_000:
        return "👏 လက်ရာမြောက်တယ်! ပြားစား/ပြားရှုံးကြားက ထွက်လာတဲ့ အမြတ်လေး — နောက်မောင်းတစ်ခု ထပ်စမ်းကြည့်ပါ။"
    return "✨ မောင်းမကျိုးဘဲ ထွက်လာပြီ! နောက်တစ်ခါလည်း စိတ်ကြိုက်အသင်းတွဲပြီး ထပ်ထိုးကြည့်ပါ။"


# ============================================================
# YZ PARSER
# ============================================================
def yz_parse_line(text) -> dict:
    """
    Parse 555 line: [whole][+/-][percent] or plain [whole].
    Returns: {line: int, sign: str, percent: float, empty: bool}
    """
    if text is None:
        return {"line": 0, "sign": "+", "percent": 0.0, "empty": True}

    t = str(text).strip().replace(" ", "")
    if t in ("-", "", "="):
        return {"line": 0, "sign": "+", "percent": 0.0, "empty": True}

    m = re.match(r"^(\d*)([+-])(\d+)$", t)
    if m:
        whole = int(m.group(1)) if m.group(1) else 0
        sign = m.group(2)
        percent = float(m.group(3))
        return {"line": whole, "sign": sign, "percent": percent, "empty": False}

    m = re.match(r"^(\d+)$", t)
    if m:
        return {"line": int(m.group(1)), "sign": "+", "percent": 0.0, "empty": False}

    try:
        v = float(t)
        return {
            "line": int(abs(v)),
            "sign": "+" if v >= 0 else "-",
            "percent": 0.0,
            "empty": False,
        }
    except ValueError:
        return {"line": 0, "sign": "+", "percent": 0.0, "empty": True}


# ============================================================
# YZ EVALUATION
# ============================================================
def yz_evaluate_hdp(pick: str, home_score: int, away_score: int, line_text: str) -> tuple:
    """Return (outcome, percent). Outcomes: WIN/LOSE/DRAW/PLUS_PCT/MINUS_PCT/PENDING"""
    info = yz_parse_line(line_text)
    if info["empty"]:
        return "PENDING", 0.0

    line = info["line"]
    sign = info["sign"]
    percent = info["percent"]

    diff = (home_score - away_score) - line

    if diff > 0:
        return ("WIN", 0.0) if pick == "HOME" else ("LOSE", 0.0)
    if diff < 0:
        return ("LOSE", 0.0) if pick == "HOME" else ("WIN", 0.0)

    if percent <= 0:
        return "DRAW", 0.0
    if sign == "+":
        return ("PLUS_PCT", percent) if pick == "HOME" else ("MINUS_PCT", percent)
    return ("MINUS_PCT", percent) if pick == "HOME" else ("PLUS_PCT", percent)


def yz_evaluate_ou(pick: str, home_score: int, away_score: int, line_text: str) -> tuple:
    """Return (outcome, percent). Outcomes: WIN/LOSE/DRAW/PLUS_PCT/MINUS_PCT/PENDING"""
    info = yz_parse_line(line_text)
    if info["empty"]:
        return "PENDING", 0.0

    line = info["line"]
    sign = info["sign"]
    percent = info["percent"]

    total = home_score + away_score
    diff = total - line

    if diff > 0:
        return ("WIN", 0.0) if pick == "OVER" else ("LOSE", 0.0)
    if diff < 0:
        return ("LOSE", 0.0) if pick == "OVER" else ("WIN", 0.0)

    if percent <= 0:
        return "DRAW", 0.0
    if sign == "+":
        return ("PLUS_PCT", percent) if pick == "OVER" else ("MINUS_PCT", percent)
    return ("MINUS_PCT", percent) if pick == "OVER" else ("PLUS_PCT", percent)


def yz_evaluate_leg(leg: dict, row: dict) -> tuple:
    """Return (outcome, percent) for a leg against a board row"""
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

    def _pick_line(leg_keys, row_key):
        for k in leg_keys:
            v = leg.get(k)
            if v is not None and str(v).strip() not in ("", "-", "None", "null"):
                return str(v).strip()
        rv = row.get(row_key)
        return str(rv).strip() if rv is not None else ""

    if market == "HDP":
        if pick == "AWAY":
            line_val = _pick_line(("away_hdp_text", "snapshot_away_hdp", "hdp_text", "snapshot_hdp"), "away_hdp_text")
            if not line_val or line_val == "-":
                line_val = _pick_line(("hdp_text", "snapshot_hdp"), "hdp_text")
        else:
            line_val = _pick_line(("hdp_text", "snapshot_hdp"), "hdp_text")
        return yz_evaluate_hdp(pick, hs, as_, line_val)
    if market == "OU":
        line_val = _pick_line(("ou_text", "snapshot_ou"), "ou_text")
        return yz_evaluate_ou(pick, hs, as_, line_val)

    return "PENDING", 0.0


# ============================================================
# YZ PAYOUT CALCULATIONS
# ============================================================
def yz_calc_bd_payout(stake: float, odds: float = DEFAULT_BD_ODDS, outcome: str = "WIN", pct: float = 0.0) -> dict:
    stake = float(stake)
    outcome = (outcome or "").upper()
    pct = float(pct or 0.0)

    if outcome == "WIN":
        profit = round(stake, 2)
        tax = round(profit * BD_TAX_RATE, 2)
        net_profit = round(profit - tax, 2)
        net = round(stake + net_profit, 2)
        return {"gross": round(stake + profit, 2), "profit": profit, "loss": 0.0, "tax": tax, "net": net, "outcome": "WIN"}

    if outcome in ("PLUS_PCT", "WIN_PCT"):
        profit = round(stake * pct / 100.0, 2)
        tax = round(max(0.0, profit) * BD_TAX_RATE, 2)
        net_profit = round(profit - tax, 2)
        net = round(stake + net_profit, 2)
        return {"gross": round(stake + profit, 2), "profit": profit, "loss": 0.0, "tax": tax, "net": net, "outcome": "WIN_PCT"}

    if outcome in ("MINUS_PCT", "LOSE_PCT"):
        loss = round(stake * pct / 100.0, 2)
        refund = round(max(0.0, stake - loss), 2)
        return {"gross": refund, "profit": 0.0, "loss": loss, "tax": 0.0, "net": refund, "outcome": "LOSE_PCT"}

    if outcome == "DRAW":
        return {"gross": round(stake, 2), "profit": 0.0, "loss": 0.0, "tax": 0.0, "net": round(stake, 2), "outcome": "DRAW"}

    return {"gross": 0.0, "profit": 0.0, "loss": round(stake, 2), "tax": 0.0, "net": 0.0, "outcome": "LOSE"}


def yz_calc_mix_leg_multiplier(leg: dict) -> float:
    outcome = (leg.get("outcome") or "PENDING").upper()
    pct = float(leg.get("pct") or 0.0)

    if outcome == "LOSE":
        return 0.0
    if outcome == "WIN":
        return 2.0
    if outcome == "PLUS_PCT":
        return 1.0 + pct / 100.0
    if outcome == "MINUS_PCT":
        return max(0.0, 1.0 - pct / 100.0)
    if outcome == "DRAW":
        return 1.0
    return 2.0


def yz_calc_mix_payout(stake: float, legs: list) -> dict:
    stake = float(stake)
    if stake <= 0 or not legs:
        return {"broken": False, "subtotal": 0.0, "profit": 0.0, "tax": 0.0, "net": 0.0, "below_stake": False}

    subtotal = stake
    for leg in legs:
        outcome = (leg.get("outcome") or "PENDING").upper()
        if outcome == "LOSE":
            return {"broken": True, "subtotal": 0.0, "profit": 0.0, "tax": 0.0, "net": 0.0, "below_stake": False}
        subtotal *= yz_calc_mix_leg_multiplier(leg)

    subtotal = round(subtotal, 2)
    profit = round(subtotal - stake, 2)
    tax = round(subtotal * YZM_TAX_RATE, 2) if YZ_MIX_TAX_ON_GROSS else round(max(0.0, profit) * YZM_TAX_RATE, 2)
    net = round(max(0.0, subtotal - tax), 2)
    below_stake = bool(0 < net < stake)

    return {"broken": False, "subtotal": subtotal, "profit": profit, "tax": tax, "net": net, "below_stake": below_stake}


# ============================================================
# YZ SETTLEMENT
# ============================================================
def _claim_slip_for_settlement(conn, slip_id: int) -> Optional[dict]:
    """Atomically lock a still-PENDING slip to prevent concurrent double-credit."""
    row = conn.execute(
        "SELECT * FROM slips WHERE id = ? AND status = 'PENDING' AND settled_credited = 0 FOR UPDATE SKIP LOCKED",
        (slip_id,),
    ).fetchone()
    return dict(row) if row else None


def yz_settle_row_slips(conn, row_id: int, notifications_out: Optional[list] = None) -> int:
    """
    Settle PENDING slips affected by a finished board row:
    - BD slips: auto-settle immediately as soon as this row is FT.
    - MIX slips: only auto-settle once ALL legs in the slip are FT.
    """
    row = conn.execute("SELECT * FROM board_rows WHERE id = ?", (row_id,)).fetchone()
    if not row:
        return 0
    row = dict(row)
    if int(row.get("is_finished") or 0) != 1:
        return 0
    if row.get("home_score") is None or row.get("away_score") is None:
        return 0

    settled = 0
    slip_ids = conn.execute(
        "SELECT id FROM slips WHERE status = 'PENDING' AND settled_credited = 0 ORDER BY id ASC"
    ).fetchall()

    for s_id_row in slip_ids:
        slip_id = int(s_id_row["id"])
        slip = _claim_slip_for_settlement(conn, slip_id)
        if not slip:
            continue

        user_id = int(slip["user_id"])
        stake = float(slip["stake"])
        legs = json.loads(slip["legs_json"])
        if not legs:
            continue

        if not any(str(l.get("row_id")) == str(row_id) for l in legs):
            continue

        if slip["slip_type"] == "BD":
            if _yz_settle_bd(conn, slip, slip_id, user_id, stake, legs, row, notifications_out):
                settled += 1
        elif slip["slip_type"] == "MIX":
            if _yz_settle_mix(conn, slip, slip_id, user_id, stake, legs, row, notifications_out):
                settled += 1

    return settled


def _yz_settle_bd(
    conn,
    slip: dict,
    slip_id: int,
    user_id: int,
    stake: float,
    legs: list,
    row: dict,
    notifications_out: Optional[list] = None,
) -> bool:
    leg = legs[0]
    if str(leg.get("row_id")) != str(row.get("id")):
        return False

    outcome, pct = yz_evaluate_leg(leg, row)
    if outcome == "PENDING":
        return False

    leg["outcome"] = outcome
    leg["pct"] = pct
    leg["odds"] = DEFAULT_BD_ODDS

    payout = yz_calc_bd_payout(stake, DEFAULT_BD_ODDS, outcome, pct)
    final_status = payout["outcome"]
    net = payout["net"]

    if final_status in ("WIN", "WIN_PCT"):
        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
        _yz_record_ledger(
            conn, user_id, f"BD_{final_status}_CREDIT", net,
            f"BD Slip #{slip_id} auto {final_status} (stake {stake:,.0f}, profit {payout['profit']:,.0f}, tax {payout['tax']:,.0f}, net {net:,.0f})",
        )
        praise = yz_praise_message(net - stake, net_payout=net, stake=stake)
        conn.execute(
            """UPDATE slips SET status=?, legs_json=?, gross_payout=?, tax_amount=?,
               net_payout=?, praise_text=?, settled_credited=1, settled_at=? WHERE id=?""",
            (final_status, json.dumps(legs, ensure_ascii=False), payout["gross"], payout["tax"], net, praise, _yz_now(), slip_id),
        )
        title = f"BD {final_status}"
        msg = f"Slip #{slip_id} — {net:,.0f} ကျပ် ရရှိပါပြီ။"
        _yz_add_notification(conn, "BD_WIN", title, msg, user_id=user_id, is_admin=0)
        if notifications_out is not None:
            notifications_out.append({"user_id": user_id, "title": title, "message": msg})
        return True

    if final_status == "LOSE_PCT":
        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
        _yz_record_ledger(
            conn, user_id, "BD_LOSE_PCT_REFUND", net,
            f"BD Slip #{slip_id} auto LOSE {pct:.0f}% (loss {payout['loss']:,.0f}, refund {net:,.0f})",
        )
        praise = yz_praise_message(0.0, net_payout=net, stake=stake)
        conn.execute(
            """UPDATE slips SET status='LOSE_PCT', legs_json=?, gross_payout=?, tax_amount=0,
               net_payout=?, praise_text=?, settled_credited=1, settled_at=? WHERE id=?""",
            (json.dumps(legs, ensure_ascii=False), net, net, praise, _yz_now(), slip_id),
        )
        title = "BD ပြားရှုံး"
        msg = f"Slip #{slip_id} — {pct:.0f}% (refund {net:,.0f} ကျပ်)"
        _yz_add_notification(conn, "BD_LOSE_PCT", title, msg, user_id=user_id, is_admin=0)
        if notifications_out is not None:
            notifications_out.append({"user_id": user_id, "title": title, "message": msg})
        return True

    if final_status == "DRAW":
        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (stake, user_id))
        _yz_record_ledger(conn, user_id, "BD_PUSH_REFUND", stake, f"BD Slip #{slip_id} push refund")
        conn.execute(
            """UPDATE slips SET status='DRAW', legs_json=?, net_payout=?, settled_credited=1,
               settled_at=? WHERE id=?""",
            (json.dumps(legs, ensure_ascii=False), stake, _yz_now(), slip_id),
        )
        title = "BD သရေ (ပြန်အမ်း)"
        msg = f"Slip #{slip_id} — {stake:,.0f} ကျပ် ပြန်အမ်းပြီးပါပြီ။"
        _yz_add_notification(conn, "BD_DRAW", title, msg, user_id=user_id, is_admin=0)
        if notifications_out is not None:
            notifications_out.append({"user_id": user_id, "title": title, "message": msg})
        return True

    conn.execute(
        """UPDATE slips SET status='LOSE', legs_json=?, net_payout=0, settled_credited=0,
           settled_at=? WHERE id=?""",
        (json.dumps(legs, ensure_ascii=False), _yz_now(), slip_id),
    )
    return True


def _yz_settle_mix(
    conn,
    slip: dict,
    slip_id: int,
    user_id: int,
    stake: float,
    legs: list,
    row: dict,
    notifications_out: Optional[list] = None,
) -> bool:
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
        if (
            not r
            or int(r.get("is_finished") or 0) != 1
            or r.get("home_score") is None
            or r.get("away_score") is None
        ):
            all_finished = False
            break
        outcome, pct = yz_evaluate_leg(l, r)
        l["outcome"] = outcome
        l["pct"] = pct

    if not all_finished:
        conn.execute(
            "UPDATE slips SET legs_json = ? WHERE id = ?",
            (json.dumps(legs, ensure_ascii=False), slip_id),
        )
        return False

    payout = yz_calc_mix_payout(stake, legs)

    if payout["broken"]:
        conn.execute(
            """UPDATE slips SET status='LOSE', legs_json=?, gross_payout=0, tax_amount=0,
               net_payout=0, praise_text='', settled_credited=0, settled_at=? WHERE id=?""",
            (json.dumps(legs, ensure_ascii=False), _yz_now(), slip_id),
        )
        return True

    net = payout["net"]
    actual_profit = net - stake
    praise = yz_praise_message(actual_profit, net_payout=net, stake=stake)
    conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (net, user_id))
    _yz_record_ledger(
        conn, user_id, "MIX_WIN_CREDIT", net,
        f"MIX Slip #{slip_id} YZM auto-credited (subtotal {payout['subtotal']:,.0f}, tax {payout['tax']:,.0f}, net {net:,.0f})",
    )
    conn.execute(
        """UPDATE slips SET status='WIN', legs_json=?, gross_payout=?, tax_amount=?,
           net_payout=?, praise_text=?, settled_credited=1, settled_at=? WHERE id=?""",
        (json.dumps(legs, ensure_ascii=False), payout["subtotal"], payout["tax"], net, praise, _yz_now(), slip_id),
    )
    title = "မောင်းပေါက်ပါပြီ"
    msg = f"Slip #{slip_id} — {net:,.0f} ကျပ် ရရှိပါပြီ။"
    _yz_add_notification(conn, "MIX_WIN", title, msg, user_id=user_id, is_admin=0)
    if notifications_out is not None:
        notifications_out.append({"user_id": user_id, "title": title, "message": msg})
    return True


def yz_settle_all(conn, notifications_out: Optional[list] = None) -> int:
    """Settle all finished rows (manual batch trigger)."""
    total = 0
    rows = conn.execute(
        "SELECT id FROM board_rows WHERE is_finished = 1 AND home_score IS NOT NULL AND away_score IS NOT NULL ORDER BY id ASC"
    ).fetchall()
    for r in rows:
        total += yz_settle_row_slips(conn, int(r["id"]), notifications_out=notifications_out)
    return total
