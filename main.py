import flet as ft
import json
import os
import uuid
from datetime import datetime

DATA_FILE = "data_store.json"

DEFAULT_DATA = {
    "balance": 440000,
    "mix_matches": [],   # စာရွက်ထဲက အသင်းများ မထည့်ထားပါ - Admin မှ ထည့်မည်
    "bd_matches": [],    # BD ပွဲစဉ်များကိုလည်း Admin မှ သီးသန့်ထည့်မည်
    "history": [],
}


def load_data():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                for key in DEFAULT_DATA:
                    if key not in data:
                        data[key] = DEFAULT_DATA[key]
                return data
        except Exception:
            return dict(DEFAULT_DATA)
    return dict(DEFAULT_DATA)


def save_data(data):
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def main(page: ft.Page):
    page.title = "ရွှေအိုး - 555 Mix & BD Board"
    page.bgcolor = "#0E1621"
    page.padding = 0
    page.scroll = ft.ScrollMode.AUTO
    page.theme_mode = ft.ThemeMode.DARK

    store = load_data()

    # Application State
    balance = int(store.get("balance", 440000))
    mix_matches = list(store.get("mix_matches", []))
    bd_matches = list(store.get("bd_matches", []))
    bet_history = list(store.get("history", []))

    selected_bets = []          # Slip ထဲတွင် ရွေးထားသော ပွဲစဉ်များ (Max 7)
    active_tab = "မောင်း"       # မောင်း / BD / Slip / စာရင်း
    expanded_match_id = None    # နှိပ်ထားသော ပွဲစဉ် ID
    active_sub_tab = {}         # ပွဲစဉ်အလိုက် ရွေးထားသော Tab (Home/Away/Over/Under)
    bet_amount_value = ""       # လောင်းကြေး input တန်ဖိုး

    def persist():
        store["balance"] = balance
        store["mix_matches"] = mix_matches
        store["bd_matches"] = bd_matches
        store["history"] = bet_history
        save_data(store)

    def show_message(msg, color="#D32F2F"):
        page.snack_bar = ft.SnackBar(ft.Text(msg, color=ft.Colors.WHITE), bgcolor=color)
        page.snack_bar.open = True
        page.update()

    # ==========================================
    # Bet Slip ရွေးချယ်ခြင်း / ဖျက်ခြင်း
    # ==========================================
    def select_bet(match, board_type, market_type, team_label, odds):
        nonlocal expanded_match_id

        # ပွဲစဉ်တစ်ပွဲကို တစ်ကြိမ်သာ ရွေးနိုင်မည် (ထပ်နှိပ်လျှင် ပြန်ဖျက်မည်)
        existing_idx = None
        for idx, b in enumerate(selected_bets):
            if b["match_id"] == match["id"]:
                existing_idx = idx
                break

        if existing_idx is not None:
            # ရွေးထားပြီးသား market ကိုပဲ ထပ်နှိပ်ရင် ဖျက်မည်
            if selected_bets[existing_idx]["market_type"] == market_type:
                selected_bets.pop(existing_idx)
                expanded_match_id = None
                render_ui()
                return
            else:
                # တခြား market ရွေးရင် အဟောင်းကို အစားထိုးမည်
                selected_bets.pop(existing_idx)
        else:
            if len(selected_bets) >= 7:
                show_message("အများဆုံး ၇ ပွဲသာ ရွေးနိုင်ပါသည်")
                return

        selected_bets.append({
            "match_id": match["id"],
            "board": board_type,       # "မောင်း" or "BD"
            "time": match["time"],
            "home": match["home"],
            "away": match["away"],
            "market_type": market_type,  # Home / Away / Over / Under
            "team_label": team_label,    # အိမ်ကွင်း / အဝေးကွင်း / ဂိုးပေါင်းအပေါ် / ဂိုးပေါင်းအောက်
            "odds": odds,                # ကြေးလိုင်း
        })

        expanded_match_id = None
        render_ui()

    def remove_bet(index):
        if 0 <= index < len(selected_bets):
            selected_bets.pop(index)
            render_ui()

    def clear_slip(e):
        selected_bets.clear()
        render_ui()

    def place_bet(e):
        nonlocal balance
        amount_str = (bet_input.value or "").strip()
        if not amount_str.isdigit() or int(amount_str) <= 0:
            show_message("လောင်းကြေး မှန်ကန်စွာ ထည့်ပါ")
            return

        if len(selected_bets) < 3:
            show_message("အနည်းဆုံး ၃ သင်း ရွေးပါ")
            return

        amount = int(amount_str)
        if amount > balance:
            show_message("လက်ကျန်ငွေ မလုံလောက်ပါ")
            return

        balance -= amount
        bet_history.append({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(selected_bets),
            "amount": amount,
            "bets": list(selected_bets),
        })
        selected_bets.clear()
        bet_input.value = ""
        persist()
        show_message("လောင်းကြေးထိုးခြင်း အောင်မြင်ပါသည်", "#2E7D32")
        render_ui()

    # ==========================================
    # Admin - ပွဲထည့်မည် Dialog
    # ==========================================
    def open_admin_dialog(e=None):
        board_dd = ft.Dropdown(
            label="Board အမျိုးအစား",
            value="မောင်း",
            options=[
                ft.dropdown.Option("မောင်း"),
                ft.dropdown.Option("BD"),
            ],
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )
        time_tf = ft.TextField(
            label="ပွဲချိန် (ဥပမာ - 8:30)",
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )
        home_tf = ft.TextField(
            label="အိမ်ကွင်း အသင်း",
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )
        away_tf = ft.TextField(
            label="အဝေးကွင်း အသင်း",
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )
        home_line_tf = ft.TextField(
            label="အိမ်ကွင်း ကြေး (မရှိလျှင် ဗလာထားပါ)",
            hint_text="ဥပမာ - 1+60",
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )
        away_line_tf = ft.TextField(
            label="အဝေးကွင်း ကြေး (မရှိလျှင် ဗလာထားပါ)",
            hint_text="ဥပမာ - -50",
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )
        over_line_tf = ft.TextField(
            label="ဂိုးပေါင်းအပေါ် ကြေး (မရှိလျှင် ဗလာထားပါ)",
            hint_text="ဥပမာ - 3+50",
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )
        under_line_tf = ft.TextField(
            label="ဂိုးပေါင်းအောက် ကြေး (မရှိလျှင် ဗလာထားပါ)",
            hint_text="ဥပမာ - 3-50",
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )
        badge_tf = ft.TextField(
            label="အထူးမှတ်ချက် Badge (မလိုလျှင် ဗလာထားပါ)",
            hint_text="ဥပမာ - -10,000",
            bgcolor="#1E293B",
            color=ft.Colors.WHITE,
            border_color="#334155",
        )

        def save_match(ev):
            if not time_tf.value.strip() or not home_tf.value.strip() or not away_tf.value.strip():
                show_message("ပွဲချိန်၊ အိမ်ကွင်း အသင်းနှင့် အဝေးကွင်း အသင်းကို ဖြည့်ပါ")
                return

            new_match = {
                "id": str(uuid.uuid4())[:8],
                "time": time_tf.value.strip(),
                "home": home_tf.value.strip(),
                "away": away_tf.value.strip(),
                "home_line": home_line_tf.value.strip(),
                "away_line": away_line_tf.value.strip(),
                "over_line": over_line_tf.value.strip(),
                "under_line": under_line_tf.value.strip(),
                "badge": badge_tf.value.strip(),
            }

            if board_dd.value == "မောင်း":
                mix_matches.append(new_match)
            else:
                bd_matches.append(new_match)

            persist()
            admin_dialog.open = False
            page.update()
            show_message("ပွဲစဉ် ထည့်သွင်းပြီးပါပြီ", "#2E7D32")
            render_ui()

        def close_dialog(ev):
            admin_dialog.open = False
            page.update()

        admin_dialog = ft.AlertDialog(
            modal=True,
            bgcolor="#131C29",
            title=ft.Text("Admin - ပွဲထည့်မည်", color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
            content=ft.Container(
                width=400,
                content=ft.Column([
                    board_dd,
                    time_tf,
                    home_tf,
                    away_tf,
                    home_line_tf,
                    away_line_tf,
                    over_line_tf,
                    under_line_tf,
                    badge_tf,
                ], spacing=10, tight=True, scroll=ft.ScrollMode.AUTO),
            ),
            actions=[
                ft.TextButton("ပိတ်မည်", on_click=close_dialog),
                ft.ElevatedButton(
                    "ထည့်သွင်းမည်",
                    bgcolor="#2E7D32",
                    color=ft.Colors.WHITE,
                    on_click=save_match,
                ),
            ],
        )
        page.dialog = admin_dialog
        admin_dialog.open = True
        page.update()

    def delete_match(board_key, match_id):
        if board_key == "mix":
            mix_matches[:] = [m for m in mix_matches if m["id"] != match_id]
        else:
            bd_matches[:] = [m for m in bd_matches if m["id"] != match_id]

        selected_bets[:] = [b for b in selected_bets if b["match_id"] != match_id]
        persist()
        render_ui()

    # ==========================================
    # Tab / Expand ထိန်းချုပ်မှု
    # ==========================================
    def toggle_expand(match_id):
        nonlocal expanded_match_id
        if expanded_match_id == match_id:
            expanded_match_id = None
        else:
            expanded_match_id = match_id
            if match_id not in active_sub_tab:
                active_sub_tab[match_id] = "Home"
        render_ui()

    def set_sub_tab(match_id, tab_key):
        active_sub_tab[match_id] = tab_key
        render_ui()

    def switch_tab(tab_name):
        nonlocal active_tab
        active_tab = tab_name
        render_ui()

    # ==========================================
    # ပွဲစဉ်ကတ် (Frame အတိုင်း + Tab ၄ ခု)
    # ==========================================
    def build_match_card(match, board_type, board_key):
        is_expanded = (expanded_match_id == match["id"])
        sub_tab = active_sub_tab.get(match["id"], "Home")

        home_line = match.get("home_line", "")
        away_line = match.get("away_line", "")
        over_line = match.get("over_line", "")
        under_line = match.get("under_line", "")
        badge = match.get("badge", "")

        def is_selected(m_type):
            return any(
                b["match_id"] == match["id"] and b["market_type"] == m_type
                for b in selected_bets
            )

        # Tab ၄ ခု ခလုတ်ဘား
        tab_buttons = ft.Row([
            ft.Container(
                content=ft.Text(
                    "အိမ်ကွင်း",
                    size=13,
                    weight=ft.FontWeight.BOLD,
                    color=ft.Colors.AMBER if sub_tab == "Home" else ft.Colors.WHITE,
                ),
                padding=ft.padding.symmetric(horizontal=12, vertical=8),
                bgcolor="#2E7D32" if sub_tab == "Home" else "#1E293B",
                border_radius=8,
                on_click=lambda e: set_sub_tab(match["id"], "Home"),
            ),
            ft.Container(
                content=ft.Text(
                    "အဝေးကွင်း",
                    size=13,
                    weight=ft.FontWeight.BOLD,
                    color=ft.Colors.AMBER if sub_tab == "Away" else ft.Colors.WHITE,
                ),
                padding=ft.padding.symmetric(horizontal=12, vertical=8),
                bgcolor="#2E7D32" if sub_tab == "Away" else "#1E293B",
                border_radius=8,
                on_click=lambda e: set_sub_tab(match["id"], "Away"),
            ),
            ft.Container(
                content=ft.Text(
                    "ဂိုးပေါင်းအပေါ်",
                    size=13,
                    weight=ft.FontWeight.BOLD,
                    color=ft.Colors.AMBER if sub_tab == "Over" else ft.Colors.WHITE,
                ),
                padding=ft.padding.symmetric(horizontal=12, vertical=8),
                bgcolor="#2E7D32" if sub_tab == "Over" else "#1E293B",
                border_radius=8,
                on_click=lambda e: set_sub_tab(match["id"], "Over"),
            ),
            ft.Container(
                content=ft.Text(
                    "ဂိုးပေါင်းအောက်",
                    size=13,
                    weight=ft.FontWeight.BOLD,
                    color=ft.Colors.AMBER if sub_tab == "Under" else ft.Colors.WHITE,
                ),
                padding=ft.padding.symmetric(horizontal=12, vertical=8),
                bgcolor="#2E7D32" if sub_tab == "Under" else "#1E293B",
                border_radius=8,
                on_click=lambda e: set_sub_tab(match["id"], "Under"),
            ),
        ], wrap=True, spacing=8)

        # ရွေးထားသော Tab အလိုက် ကြေးပြသမှု (သက်ဆိုင်ရာ အသင်း/ကြေးသာ ပြမည်)
        tab_body = []
        if sub_tab == "Home":
            if home_line:
                tab_body.append(
                    ft.ElevatedButton(
                        f"အိမ်ကွင်း ({match['home']}) — ကြေး {home_line}",
                        style=ft.ButtonStyle(
                            bgcolor="#2E7D32" if is_selected("Home") else "#1F2937",
                            color=ft.Colors.WHITE,
                        ),
                        on_click=lambda e: select_bet(
                            match, board_type, "Home", f"အိမ်ကွင်း ({match['home']})", home_line
                        ),
                    )
                )
            else:
                tab_body.append(
                    ft.Text("အိမ်ကွင်းဘက် ကြေး မရှိပါ", color=ft.Colors.GREY_500)
                )

        elif sub_tab == "Away":
            if away_line:
                tab_body.append(
                    ft.ElevatedButton(
                        f"အဝေးကွင်း ({match['away']}) — ကြေး {away_line}",
                        style=ft.ButtonStyle(
                            bgcolor="#2E7D32" if is_selected("Away") else "#1F2937",
                            color=ft.Colors.WHITE,
                        ),
                        on_click=lambda e: select_bet(
                            match, board_type, "Away", f"အဝေးကွင်း ({match['away']})", away_line
                        ),
                    )
                )
            else:
                tab_body.append(
                    ft.Text(
                        f"အဝေးကွင်း ({match['away']}) — ဧည့်ဘက်ကြေး မရှိပါ",
                        color=ft.Colors.GREY_500,
                    )
                )

        elif sub_tab == "Over":
            if over_line:
                tab_body.append(
                    ft.ElevatedButton(
                        f"ဂိုးပေါင်းအပေါ် (Over) — ကြေး {over_line}",
                        style=ft.ButtonStyle(
                            bgcolor="#2E7D32" if is_selected("Over") else "#1F2937",
                            color=ft.Colors.WHITE,
                        ),
                        on_click=lambda e: select_bet(
                            match, board_type, "Over", "ဂိုးပေါင်းအပေါ် (Over)", over_line
                        ),
                    )
                )
            else:
                tab_body.append(
                    ft.Text("ဂိုးပေါင်းအပေါ် ကြေး မရှိပါ", color=ft.Colors.GREY_500)
                )

        elif sub_tab == "Under":
            if under_line:
                tab_body.append(
                    ft.ElevatedButton(
                        f"ဂိုးပေါင်းအောက် (Under) — ကြေး {under_line}",
                        style=ft.ButtonStyle(
                            bgcolor="#2E7D32" if is_selected("Under") else "#1F2937",
                            color=ft.Colors.WHITE,
                        ),
                        on_click=lambda e: select_bet(
                            match, board_type, "Under", "ဂိုးပေါင်းအောက် (Under)", under_line
                        ),
                    )
                )
            else:
                tab_body.append(
                    ft.Text("ဂိုးပေါင်းအောက် ကြေး မရှိပါ", color=ft.Colors.GREY_500)
                )

        expanded_area = ft.Container(
            content=ft.Column([
                ft.Divider(height=1, color="#334155"),
                tab_buttons,
                ft.Container(
                    content=ft.Column(tab_body, spacing=6),
                    padding=ft.padding.only(top=8),
                ),
            ], spacing=8),
            visible=is_expanded,
        )

        # အပေါ်ယံပြသမှု (ဧည့်ဘက်ကြေး မရှိရင် အိမ်ကြေးကို လုံးဝ မကူးယူရ)
        home_btn_text = f"အိမ် {home_line}" if home_line else "အိမ် -"
        away_btn_text = f"ဂျဲ {away_line}" if away_line else "ဂျဲ -"
        ou_label = ""
        if over_line or under_line:
            ou_label = over_line if over_line else under_line

        return ft.Container(
            content=ft.Column([
                ft.GestureDetector(
                    on_tap=lambda e: toggle_expand(match["id"]),
                    content=ft.Row([
                        ft.Text(match["time"], color=ft.Colors.AMBER, weight=ft.FontWeight.BOLD, size=16),
                        ft.Text(
                            f"{match['home']} vs {match['away']}",
                            color=ft.Colors.WHITE,
                            weight=ft.FontWeight.BOLD,
                            size=15,
                            expand=1,
                        ),
                        ft.Container(
                            content=ft.Text(badge, color=ft.Colors.WHITE, size=12),
                            bgcolor="#B71C1C",
                            padding=ft.padding.symmetric(horizontal=8, vertical=3),
                            border_radius=6,
                            visible=bool(badge),
                        ),
                        ft.IconButton(
                            icon=ft.Icons.DELETE_OUTLINE,
                            icon_size=18,
                            icon_color=ft.Colors.GREY_500,
                            tooltip="ပွဲစဉ် ဖျက်မည်",
                            on_click=lambda e: delete_match(board_key, match["id"]),
                        ),
                    ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                ),
                # အိမ်/အဝေး ကြေးလိုင်း အပေါ်ယံပြသမှု
                ft.Text(home_line if home_line else "-", size=12, color=ft.Colors.GREY_400),
                ft.Row([
                    ft.Container(
                        content=ft.Text(home_btn_text, color=ft.Colors.WHITE if home_line else ft.Colors.GREY_500),
                        alignment=ft.Alignment(0, 0),
                        padding=12,
                        bgcolor="#1E293B",
                        border_radius=8,
                        expand=1,
                        on_click=lambda e: toggle_expand(match["id"]),
                    ),
                    ft.Container(
                        content=ft.Text(away_btn_text, color=ft.Colors.WHITE if away_line else ft.Colors.GREY_500),
                        alignment=ft.Alignment(0, 0),
                        padding=12,
                        bgcolor="#1E293B",
                        border_radius=8,
                        expand=1,
                        on_click=lambda e: toggle_expand(match["id"]),
                    ),
                ]),
                # ဂိုးပေါင်းအပေါ်/အောက် အပေါ်ယံပြသမှု
                ft.Text(ou_label if ou_label else "-", size=12, color=ft.Colors.GREY_400),
                ft.Row([
                    ft.Container(
                        content=ft.Text("Over", color=ft.Colors.WHITE if over_line else ft.Colors.GREY_500),
                        alignment=ft.Alignment(0, 0),
                        padding=12,
                        bgcolor="#1E293B",
                        border_radius=8,
                        expand=1,
                        on_click=lambda e: toggle_expand(match["id"]),
                    ),
                    ft.Container(
                        content=ft.Text("Under", color=ft.Colors.WHITE if under_line else ft.Colors.GREY_500),
                        alignment=ft.Alignment(0, 0),
                        padding=12,
                        bgcolor="#1E293B",
                        border_radius=8,
                        expand=1,
                        on_click=lambda e: toggle_expand(match["id"]),
                    ),
                ]),
                expanded_area,
            ], spacing=8),
            bgcolor="#131C29",
            border=ft.border.all(1, "#263345"),
            border_radius=12,
            padding=15,
        )

    # ==========================================
    # Slip Tab
    # ==========================================
    def build_slip_tab():
        if not selected_bets:
            return ft.Container(
                content=ft.Text("ရွေးထားသော ပွဲစဉ် မရှိသေးပါ။", color=ft.Colors.GREY_500),
                padding=30,
                alignment=ft.Alignment(0, 0),
            )

        items = []
        for idx, b in enumerate(selected_bets):
            items.append(
                ft.Container(
                    content=ft.Row([
                        ft.Column([
                            ft.Text(
                                f"[{b['board']}] {b['time']} | {b['home']} vs {b['away']}",
                                color=ft.Colors.WHITE,
                                weight=ft.FontWeight.BOLD,
                            ),
                            ft.Text(
                                f"{b['team_label']} | ကြေး: {b['odds']}",
                                color=ft.Colors.AMBER,
                                size=13,
                            ),
                        ], expand=1),
                        ft.IconButton(
                            icon=ft.Icons.DELETE_OUTLINE,
                            icon_color=ft.Colors.RED_400,
                            on_click=lambda e, i=idx: remove_bet(i),
                        ),
                    ]),
                    bgcolor="#131C29",
                    padding=12,
                    border_radius=8,
                )
            )
        return ft.Column(items, spacing=8)

    # ==========================================
    # စာရင်း Tab
    # ==========================================
    def build_history_tab():
        if not bet_history:
            return ft.Container(
                content=ft.Text("မှတ်တမ်း မရှိသေးပါ။", color=ft.Colors.GREY_500),
                padding=30,
                alignment=ft.Alignment(0, 0),
            )
        items = []
        for h in reversed(bet_history):
            items.append(
                ft.Container(
                    content=ft.Column([
                        ft.Text(
                            f"အချိန်: {h['time']} | ပွဲစဉ်: {h['count']} ပွဲ",
                            color=ft.Colors.WHITE,
                            weight=ft.FontWeight.BOLD,
                        ),
                        ft.Text(f"လောင်းကြေး: {h['amount']:,} Ks", color=ft.Colors.AMBER),
                    ]),
                    bgcolor="#131C29",
                    padding=12,
                    border_radius=8,
                )
            )
        return ft.Column(items, spacing=8)

    # ==========================================
    # အောက်ခြေ Bet Slip Bar
    # ==========================================
    def on_bet_input_change(e):
        nonlocal bet_amount_value
        bet_amount_value = e.control.value

    bet_input = ft.TextField(
        hint_text="လောင်းကြေး (MMK)",
        bgcolor="#131C29",
        color=ft.Colors.WHITE,
        border_color="#334155",
        height=48,
        expand=1,
        keyboard_type=ft.KeyboardType.NUMBER,
        value=bet_amount_value,
        on_change=on_bet_input_change,
    )

    # ==========================================
    # Main UI Render
    # ==========================================
    def render_ui():
        page.controls.clear()

        # 1. Header
        header = ft.Container(
            content=ft.Row([
                ft.Row([
                    ft.Container(
                        content=ft.Icon(ft.Icons.MONETIZATION_ON, color=ft.Colors.AMBER, size=28),
                        bgcolor="#0B1118",
                        padding=8,
                        border_radius=10,
                    ),
                    ft.Column([
                        ft.Text("ရွှေအိုး", color=ft.Colors.WHITE, size=20, weight=ft.FontWeight.BOLD),
                        ft.Text("555 Mix & BD Board", color=ft.Colors.GREEN_200, size=12),
                    ], spacing=0),
                ]),
                ft.Column([
                    ft.Text("user01", color=ft.Colors.GREY_300, size=12),
                    ft.Text(f"{balance:,} Ks", color=ft.Colors.AMBER, size=16, weight=ft.FontWeight.BOLD),
                ], horizontal_alignment=ft.CrossAxisAlignment.END, spacing=0),
                ft.Column([
                    ft.ElevatedButton(
                        "ပွဲထည့်မည်",
                        bgcolor="#0F172A",
                        color=ft.Colors.AMBER,
                        height=36,
                        on_click=open_admin_dialog,
                    ),
                    ft.OutlinedButton(
                        "ထွက်",
                        style=ft.ButtonStyle(color=ft.Colors.WHITE),
                        height=32,
                    ),
                ], spacing=4),
            ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
            bgcolor="#1E5B3A",
            padding=12,
        )

        # 2. Navigation Tabs
        def nav_btn(label, key):
            is_active = (active_tab == key)
            return ft.Container(
                content=ft.Text(
                    label,
                    color=ft.Colors.GREEN_300 if is_active else ft.Colors.GREY_300,
                    weight=ft.FontWeight.BOLD if is_active else ft.FontWeight.NORMAL,
                    size=14,
                ),
                padding=ft.padding.symmetric(vertical=12, horizontal=10),
                border=ft.border.only(
                    bottom=ft.BorderSide(3, ft.Colors.GREEN_400 if is_active else ft.Colors.TRANSPARENT)
                ),
                on_click=lambda e: switch_tab(key),
                expand=1,
                alignment=ft.Alignment(0, 0),
            )

        nav_bar = ft.Container(
            content=ft.Row([
                nav_btn("မောင်း", "မောင်း"),
                nav_btn("BD", "BD"),
                nav_btn(f"ကျွန်ုပ် Slip ({len(selected_bets)})", "Slip"),
                nav_btn("စာရင်း", "စာရင်း"),
            ], spacing=0),
            bgcolor="#131C29",
            border=ft.border.only(bottom=ft.BorderSide(1, "#263345")),
        )

        # 3. Body Content
        body_content = ft.Column(spacing=12)
        if active_tab == "မောင်း":
            if not mix_matches:
                body_content.controls.append(
                    ft.Container(
                        content=ft.Column([
                            ft.Icon(ft.Icons.SPORTS_SOCCER, size=48, color=ft.Colors.GREY_600),
                            ft.Text(
                                "ပွဲစဉ်များ မရှိသေးပါ။\nAdmin မှ 'ပွဲထည့်မည်' ကို နှိပ်၍ ပွဲစဉ်များ ထည့်သွင်းပါ။",
                                color=ft.Colors.GREY_400,
                                text_align=ft.TextAlign.CENTER,
                            ),
                        ], horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                        padding=40,
                        alignment=ft.Alignment(0, 0),
                    )
                )
            else:
                for m in mix_matches:
                    body_content.controls.append(build_match_card(m, "မောင်း", "mix"))

        elif active_tab == "BD":
            if not bd_matches:
                body_content.controls.append(
                    ft.Container(
                        content=ft.Column([
                            ft.Icon(ft.Icons.CASINO, size=48, color=ft.Colors.GREY_600),
                            ft.Text(
                                "BD ပွဲစဉ်များ မရှိသေးပါ။\nAdmin မှ 'ပွဲထည့်မည်' ကို နှိပ်၍ BD Board ကို ရွေးပြီး ထည့်သွင်းပါ။",
                                color=ft.Colors.GREY_400,
                                text_align=ft.TextAlign.CENTER,
                            ),
                        ], horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                        padding=40,
                        alignment=ft.Alignment(0, 0),
                    )
                )
            else:
                for m in bd_matches:
                    body_content.controls.append(build_match_card(m, "BD", "bd"))

        elif active_tab == "Slip":
            body_content.controls.append(build_slip_tab())

        elif active_tab == "စာရင်း":
            body_content.controls.append(build_history_tab())

        # 4. Bottom Bar
        bottom_bar = ft.Container(
            content=ft.Column([
                ft.Row([
                    ft.Text(
                        f"ရွေးထားသော ပွဲစဉ် {len(selected_bets)}/7",
                        color=ft.Colors.WHITE,
                        weight=ft.FontWeight.BOLD,
                        size=15,
                    ),
                    ft.OutlinedButton(
                        "ရှင်းမည်",
                        on_click=clear_slip,
                        style=ft.ButtonStyle(color=ft.Colors.WHITE, side=ft.BorderSide(1, "#334155")),
                    ),
                ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                ft.Row([
                    bet_input,
                    ft.ElevatedButton(
                        "မည်သေးပါ",
                        height=48,
                        style=ft.ButtonStyle(bgcolor="#334155", color=ft.Colors.WHITE),
                        on_click=place_bet,
                    ),
                ]),
                ft.Text("အနည်းဆုံး ၃ သင်း ရွေးပါ", color=ft.Colors.RED_400, size=12),
            ], spacing=8),
            bgcolor="#0B1118",
            padding=12,
        )

        page.add(
            header,
            nav_bar,
            ft.Container(content=body_content, padding=12, expand=True),
            bottom_bar,
        )
        page.update()

    render_ui()


if __name__ == "__main__":
    ft.app(target=main)
