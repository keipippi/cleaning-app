import hmac
import hashlib
import secrets
import threading
import io
import json
import logging
import random
import re
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Deque, Dict, List, Optional, Set, Tuple

import matplotlib.pyplot as plt
import pandas as pd
import streamlit as st

try:
    import gspread
    from google.oauth2.service_account import Credentials
except Exception:
    gspread = None
    Credentials = None

st.set_page_config(page_title="Lab Cleaning Scheduler", layout="wide")

LOCAL_CONFIG_PATH = Path("cleaning_config.json")
SHEET_TAB_NAME = "settings"
HISTORY_TAB_NAME = "history"
JAPAN_TIME = timezone(timedelta(hours=9), name="JST")

DEFAULT_MEMBERS = [
    "Kawakami", "Kawano", "Yu", "Yong Sen", "Nia", "Shu",
    "Sarah", "Felix", "Komiyama", "Sumi", "Takahashi", "Nishimiya",
]
DEFAULT_GROUP_A = ["Yu", "Yong Sen", "Nia", "Shu"]
DEFAULT_GROUP_B = ["Sarah", "Felix", "Komiyama", "Sumi", "Takahashi", "Nishimiya"]

EXCLUDED_SR = {"Kawakami", "Kawano"}
MONDAY_PRIORITY_TASKS = {"Chip Tube", "Autoclave Waste", "Student Room", "Consumable Goods"}
FRIDAY_BLOCK_TASKS = {"Chip Tube", "Autoclave Waste"}

BASE_COUNTS = {
    "Vacuum": 2,
    "Mop": 2,
    "Garbage": 2,
    "Student Room": 2,
    "Chip Tube": 1,
    "Autoclave Waste": 1,
    "Autoclave Drain": 1,
    "Drying Racks": 1,
    "Water alcohol": 1,
    "Consumable Goods": 1,
}

MIN_COUNTS = {
    "Vacuum": 1,
    "Mop": 1,
    "Garbage": 1,
    "Student Room": 2,
    "Chip Tube": 1,
    "Autoclave Waste": 1,
    "Autoclave Drain": 1,
    "Drying Racks": 0,
    "Water alcohol": 1,
    "Consumable Goods": 1,
}

MAX_COUNTS = {
    "Vacuum": 3,
    "Mop": 3,
    "Garbage": 2,
    "Student Room": 2,
    "Chip Tube": 3,
    "Autoclave Waste": 1,
    "Autoclave Drain": 1,
    "Drying Racks": 1,
    "Water alcohol": 3,
    "Consumable Goods": 1,
}

REDUCE_ORDER = [
    ("Garbage", 1),
    ("Mop", 1),
    ("Vacuum", 1),
    ("Drying Racks", 0),
]

INCREASE_ORDER = [
    ("Chip Tube", 2),
    ("Vacuum", 3),
    ("Mop", 3),
    ("Water alcohol", 2),
    ("Chip Tube", 3),
    ("Water alcohol", 3),
]

TASK_ORDER = [
    "Chip Tube",
    "Autoclave Waste",
    "Autoclave Drain",
    "Vacuum",
    "Mop",
    "Garbage",
    "Student Room",
    "Drying Racks",
    "Water alcohol",
    "Consumable Goods",
]


def normalize_multiline(text: str) -> str:
    parts = re.split(r"[,/\n、]+", text)
    names = [p.strip() for p in parts if p.strip()]
    return "\n".join(names)


def parse_name_list(text: str) -> List[str]:
    return [m.strip() for m in normalize_multiline(text).splitlines() if m.strip()]


def parse_name_set(text: str) -> Set[str]:
    return set(parse_name_list(text))


def unique_keep_order(names: List[str]) -> List[str]:
    seen = set()
    result = []
    for name in names:
        if name and name not in seen:
            seen.add(name)
            result.append(name)
    return result


def default_config() -> Dict[str, List[str]]:
    return {"members": DEFAULT_MEMBERS, "group_A": DEFAULT_GROUP_A, "group_B": DEFAULT_GROUP_B}


def get_service_account_info() -> Optional[dict]:
    if "GOOGLE_SERVICE_ACCOUNT_JSON" in st.secrets:
        raw = st.secrets["GOOGLE_SERVICE_ACCOUNT_JSON"]
        if isinstance(raw, str):
            return json.loads(raw)
        return dict(raw)
    if "gcp_service_account" in st.secrets:
        info = dict(st.secrets["gcp_service_account"])
        if "private_key" in info and isinstance(info["private_key"], str):
            info["private_key"] = info["private_key"].replace("\\n", "\n")
        return info
    return None


def sheet_is_configured() -> bool:
    return (
        gspread is not None
        and Credentials is not None
        and "SPREADSHEET_NAME" in st.secrets
        and get_service_account_info() is not None
    )


def get_spreadsheet():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    service_account_info = get_service_account_info()
    if service_account_info is None:
        raise RuntimeError("Google service account secret is not configured.")
    creds = Credentials.from_service_account_info(service_account_info, scopes=scopes)
    client = gspread.authorize(creds)
    return client.open(st.secrets["SPREADSHEET_NAME"])


def get_worksheet():
    spreadsheet = get_spreadsheet()
    try:
        worksheet = spreadsheet.worksheet(SHEET_TAB_NAME)
    except Exception:
        worksheet = spreadsheet.add_worksheet(title=SHEET_TAB_NAME, rows=100, cols=2)
        worksheet.update("A1:B1", [["type", "name"]])
    return worksheet


def load_config_from_sheet() -> Optional[Dict[str, List[str]]]:
    if not sheet_is_configured():
        return None
    try:
        worksheet = get_worksheet()
        records = worksheet.get_all_records()
        members = [str(r.get("name", "")).strip() for r in records if r.get("type") == "members"]
        group_A = [str(r.get("name", "")).strip() for r in records if r.get("type") == "group_A"]
        group_B = [str(r.get("name", "")).strip() for r in records if r.get("type") == "group_B"]
        members = unique_keep_order([m for m in members if m])
        group_A = unique_keep_order([m for m in group_A if m])
        group_B = unique_keep_order([m for m in group_B if m])
        if members and group_A and group_B:
            return {"members": members, "group_A": group_A, "group_B": group_B}
    except Exception as e:
        st.warning("Googleスプレッドシートから設定を読み込めませんでした。ローカル/初期設定を使います。")
        st.caption(str(e))
    return None


def save_config_to_sheet(members: List[str], group_A: List[str], group_B: List[str]) -> bool:
    if not sheet_is_configured():
        return False
    try:
        worksheet = get_worksheet()
        rows = [["type", "name"]]
        rows += [["members", name] for name in members]
        rows += [["group_A", name] for name in group_A]
        rows += [["group_B", name] for name in group_B]
        worksheet.clear()
        worksheet.update("A1:B{}".format(len(rows)), rows)
        return True
    except Exception as e:
        st.warning("Googleスプレッドシートへの保存に失敗しました。ローカル保存を試します。")
        st.caption(str(e))
        return False


def load_config_from_local() -> Optional[Dict[str, List[str]]]:
    if not LOCAL_CONFIG_PATH.exists():
        return None
    try:
        data = json.loads(LOCAL_CONFIG_PATH.read_text(encoding="utf-8"))
        if data.get("members") and data.get("group_A") and data.get("group_B"):
            return data
    except Exception:
        return None
    return None


def save_config_to_local(members: List[str], group_A: List[str], group_B: List[str]) -> bool:
    try:
        data = {"members": members, "group_A": group_A, "group_B": group_B}
        LOCAL_CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception as e:
        st.warning("ローカル保存に失敗しました。")
        st.caption(str(e))
        return False


def load_config() -> Dict[str, List[str]]:
    return load_config_from_sheet() or load_config_from_local() or default_config()


def save_config(members: List[str], group_A: List[str], group_B: List[str]) -> str:
    if save_config_to_sheet(members, group_A, group_B):
        return "Googleスプレッドシートに設定を保存しました。"
    if save_config_to_local(members, group_A, group_B):
        return "ローカルに設定を保存しました。Google Sheets Secretsを設定すると、サイト再起動後もより安定して保存できます。"
    return "設定保存に失敗しました。"


def adapt_counts(available_count: int, has_liquid: bool) -> Tuple[Dict[str, int], List[str]]:
    counts = dict(BASE_COUNTS)
    warnings = []
    if has_liquid:
        counts["Liquid Waste"] = 1

    total_slots = sum(counts.values())
    deficit = total_slots - available_count
    for task, min_value in REDUCE_ORDER:
        while deficit > 0 and counts.get(task, 0) > min_value:
            counts[task] -= 1
            deficit -= 1
    if deficit > 0:
        warnings.append("人数不足のため、いくつかの枠は未割当になります。")
        return counts, warnings

    extra = available_count - sum(counts.values())
    for task, target_value in INCREASE_ORDER:
        while extra > 0 and counts.get(task, 0) < target_value and counts.get(task, 0) < MAX_COUNTS[task]:
            counts[task] += 1
            extra -= 1
    if extra > 0:
        warnings.append("人数が多いため、割り当てなしのメンバーがいます。")
    return counts, warnings


def build_slots(counts: Dict[str, int], has_liquid: bool) -> List[str]:
    slots = ["Student Room (A)", "Student Room (B)"]
    for task in TASK_ORDER:
        if task == "Student Room":
            continue
        slots.extend([task] * counts.get(task, 0))
    if has_liquid:
        slots.insert(0, "Liquid Waste")
    return slots


def pick_candidate(
    dq: Deque[str],
    used_this_round: Set[str],
    task_name: str,
    required_group: Optional[Set[str]] = None,
    preferred: Optional[Set[str]] = None,
    blacklist: Optional[Set[str]] = None,
) -> Tuple[Optional[str], Deque[str]]:
    blacklist = blacklist or set()
    candidate_orders = []
    if preferred:
        pref_list = [m for m in dq if m in preferred]
        rest_list = [m for m in dq if m not in preferred]
        candidate_orders.append(pref_list + rest_list)
    candidate_orders.append(list(dq))
    for order in candidate_orders:
        tmp = deque(order)
        for _ in range(len(tmp)):
            cand = tmp[0]
            tmp.rotate(-1)
            if cand in used_this_round:
                continue
            if cand in blacklist:
                continue
            if required_group and cand not in required_group:
                continue
            return cand, tmp
    return None, dq


def assign_schedule(
    members: List[str],
    unavailable: Set[str],
    monday_unavail: Set[str],
    friday_unavail: Set[str],
    group_A_eff: Set[str],
    group_B_eff: Set[str],
    has_liquid: bool,
    seed: int,
    history: list,
) -> Tuple[Dict[str, List[str]], Dict[str, int], List[str], List[str], List[str]]:
    available_members = [m for m in members if m not in unavailable]
    if not available_members:
        st.error("参加可能なメンバーが0人です。")
        st.stop()
    counts, warnings = adapt_counts(len(available_members), has_liquid)
    slots = build_slots(counts, has_liquid)
    rng = random.Random(seed)
    people = sorted(available_members)
    # Minimum-cost assignment via rectangular Hungarian algorithm.
    # Dummy columns allow unfilled slots only when necessary.
    def cost(slot, person):
        task = "Student Room" if slot.startswith("Student Room") else slot
        if person is None:
            return 1000000 + rng.randrange(100)
        if slot == "Student Room (A)" and person not in group_A_eff:
            return 100000000
        if slot == "Student Room (B)" and person not in group_B_eff:
            return 100000000
        if task in FRIDAY_BLOCK_TASKS and person in friday_unavail:
            return 100000000
        score = 0
        if task in MONDAY_PRIORITY_TASKS and person not in monday_unavail:
            score += 100000
        for age, past in enumerate(history[:12]):
            if past.get(person) == task:
                score += ([10000, 4000, 2000, 1000][age] if age < 4 else 0) + 100
        return score + rng.randrange(50)

    columns = people + [None] * len(slots)
    matrix = [[cost(slot, p) for p in columns] for slot in slots]
    n, m = len(slots), len(columns)
    u, v, p, way = [0]*(n+1), [0]*(m+1), [0]*(m+1), [0]*(m+1)
    for i in range(1, n+1):
        p[0] = i
        j0 = 0
        minv, used_col = [float("inf")]*(m+1), [False]*(m+1)
        while True:
            used_col[j0] = True
            i0, delta, j1 = p[j0], float("inf"), 0
            for j in range(1, m+1):
                if not used_col[j]:
                    cur = matrix[i0-1][j-1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(m+1):
                if used_col[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
    chosen = {p[j]-1: columns[j-1] for j in range(1,m+1) if p[j]}
    assigned, unfilled = defaultdict(list), []
    for i, slot in enumerate(slots):
        person = chosen.get(i)
        if person is None:
            unfilled.append(slot)
        else:
            task = "Student Room" if slot.startswith("Student Room") else slot
            assigned[task].append(person)
    return dict(assigned), counts, warnings, unfilled, available_members


def make_schedule_dataframe(assigned: Dict[str, List[str]], has_liquid: bool) -> pd.DataFrame:
    tasks = TASK_ORDER.copy()
    if has_liquid:
        tasks = ["Liquid Waste"] + tasks
    rows = []
    for task in tasks:
        people = assigned.get(task, [])
        rows.append({"Cleaning Area": task, "Member": ", ".join(people) if people else "-"})
    return pd.DataFrame(rows)


def make_png_bytes(df: pd.DataFrame) -> bytes:
    height = max(4.0, 0.48 * len(df) + 1.2)
    fig, ax = plt.subplots(figsize=(8.5, height))
    ax.axis("off")
    ax.set_title("Cleaning Duty", fontsize=18, pad=16)
    table = ax.table(cellText=df.values, colLabels=df.columns, loc="center", cellLoc="center")
    table.auto_set_font_size(False)
    table.set_fontsize(12)
    table.scale(1, 1.55)
    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", dpi=220, bbox_inches="tight")
    plt.close(fig)
    buffer.seek(0)
    return buffer.getvalue()


@st.cache_resource
def history_lock():
    return threading.RLock()


def history_sheet():
    spreadsheet = get_spreadsheet()
    try:
        return spreadsheet.worksheet(HISTORY_TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        try:
            worksheet = spreadsheet.add_worksheet(title=HISTORY_TAB_NAME, rows=100, cols=4)
        except gspread.exceptions.APIError:
            worksheet = spreadsheet.worksheet(HISTORY_TAB_NAME)
        worksheet.update("A1:D1", [["created_at_jst", "schedule", "conditions", "event"]])
        return worksheet


def read_history():
    worksheet = history_sheet()
    if worksheet.col_count < 4:
        worksheet.add_cols(4 - worksheet.col_count)
    worksheet.update("C1:D1", [["conditions", "event"]])
    return worksheet, [row + [""]*(4-len(row)) for row in worksheet.get_values("A2:D")]


def week_key(day):
    d = datetime.fromisoformat(day).date()
    return (d - timedelta(days=d.weekday())).isoformat()


def prior_assignments(rows, day):
    # Actual adoption is not tracked: use latest generated table per earlier week.
    weeks = {}
    for stamp, schedule, conditions, event in rows:
        if event == "penalty_reset":
            weeks.clear()
            continue
        if not schedule or event == "reset":
            continue
        try:
            week = week_key(stamp)
            if week >= week_key(day):
                continue
            mapping = {}
            for item in json.loads(schedule):
                for name in item["Member"].split(", "):
                    if name and name != "-":
                        mapping[name] = item["Cleaning Area"]
            weeks[week] = mapping
        except (ValueError, TypeError, KeyError):
            continue
    return [weeks[k] for k in sorted(weeks, reverse=True)[:12]]


def get_or_generate(created_at, conditions, args):
    day = created_at[:10]
    encoded = json.dumps(conditions, sort_keys=True, ensure_ascii=False)
    with history_lock():
        worksheet, rows = read_history()
        generation = "0"
        cached = None
        for stamp, schedule, saved_conditions, event in rows:
            if stamp[:10] != day:
                continue
            if event in ("reset", "redraw"):
                generation += "|" + (saved_conditions or stamp)
                cached = None
            elif event.startswith("redraw_condition:") and saved_conditions == encoded:
                generation += "|" + event
                cached = None
            elif event == "draw" and saved_conditions == encoded:
                cached = schedule
        if cached is not None:
            df = pd.DataFrame(json.loads(cached))
            available = sorted(set(args["members"]) - args["unavailable"])
            counts, warnings = adapt_counts(len(available), args["has_liquid"])
            unfilled = []
            for task, count in counts.items():
                names = df.loc[df["Cleaning Area"] == task, "Member"].tolist()
                actual = len(names[0].split(", ")) if names and names[0] != "-" else 0
                unfilled.extend([task]*max(0,count-actual))
            return df, counts, warnings, unfilled, available
        secret = st.secrets["ADMIN_HISTORY_PASSWORD"]
        seed = int.from_bytes(hmac.new(secret.encode(), (day+"|"+str(generation)+"|"+encoded).encode(), hashlib.sha256).digest(), "big")
        assigned, counts, warnings, unfilled, available = assign_schedule(**args, seed=seed, history=prior_assignments(rows, day))
        df = make_schedule_dataframe(assigned, args["has_liquid"])
        worksheet.append_row([created_at, json.dumps(df.to_dict(orient="records"), ensure_ascii=False), encoded, "draw"], value_input_option="RAW", table_range="A2:D")
        return df, counts, warnings, unfilled, available


def delete_history_entries(targets, today_only=False):
    # Match full row values, not stale sheet row numbers.
    with history_lock():
        worksheet, rows = read_history()
        today = datetime.now(JAPAN_TIME).date().isoformat()
        indices = [i for i, row in enumerate(rows, 2)
                   if row[1] and (row[0][:10] == today if today_only else tuple(row) in targets)]
        if not indices:
            return False
        # Invalidate today's cached draws only if a current-day draw is removed.
        # Preserve other current-day results for individual deletion.
        if today_only:
            worksheet.append_row([datetime.now(JAPAN_TIME).isoformat(timespec="seconds"),
                                  "", secrets.token_hex(16), "redraw"],
                                 value_input_option="RAW", table_range="A2:D")
        else:
            for i in indices:
                row = rows[i-2]
                if row[0][:10] == today:
                    worksheet.append_row([datetime.now(JAPAN_TIME).isoformat(timespec="seconds"),
                                          "", row[2], "redraw_condition:" + secrets.token_hex(16)],
                                         value_input_option="RAW", table_range="A2:D")
        for i in reversed(indices):
            worksheet.delete_rows(i)
        return True


def show_admin_history() -> None:
    st.title("掃除当番の履歴")
    try:
        admin_password = st.secrets.get("ADMIN_HISTORY_PASSWORD")
    except FileNotFoundError:
        admin_password = None
    if not isinstance(admin_password, str) or not admin_password:
        st.error("管理者パスワードが設定されていません。")
        return

    if not st.session_state.get("history_admin_authenticated"):
        with st.form("history_admin_login", clear_on_submit=True):
            entered_password = st.text_input("管理者パスワード", type="password")
            submitted = st.form_submit_button("ログイン")
        if submitted:
            if hmac.compare_digest(entered_password.encode("utf-8"), admin_password.encode("utf-8")):
                st.session_state["history_admin_authenticated"] = True
                st.rerun()
            st.error("パスワードが違います。")
        return

    if st.button("ログアウト"):
        st.session_state.pop("history_admin_authenticated", None)
        st.rerun()

    try:
        if not sheet_is_configured():
            st.error("履歴を表示するには Google スプレッドシート連携が必要です。")
            return
        with history_lock():
            worksheet, rows = read_history()
    except gspread.exceptions.WorksheetNotFound:
        rows = []
    except Exception:
        logging.exception("Could not read the cleaning schedule history.")
        st.error("履歴を読み込めませんでした。")
        return

    st.subheader("管理者操作")
    with st.expander("本日の抽選履歴を削除"):
        st.caption("本日の当番表をすべて削除し、次回は新しく抽選します。")
        confirm = st.checkbox("本日の履歴を削除することを確認", key="delete_today_confirm")
        if st.button("本日の履歴を削除", disabled=not confirm):
            try:
                if delete_history_entries(set(), today_only=True):
                    st.rerun()
                st.info("本日の抽選履歴はありません。")
            except Exception:
                logging.exception("Could not delete today's history.")
                st.error("削除に失敗しました。")
    with st.expander("ペナルティをリセット"):
        st.caption("過去の当番表は残し、今後の新規抽選ではリセット前の履歴を考慮しません。保存済みの本日の結果は変わりません。")
        confirm = st.checkbox("ペナルティをリセットすることを確認", key="penalty_reset_confirm")
        if st.button("ペナルティをリセット", disabled=not confirm):
            try:
                with history_lock():
                    worksheet, _ = read_history()
                    worksheet.append_row([datetime.now(JAPAN_TIME).isoformat(timespec="seconds"), "", "", "penalty_reset"],
                                         value_input_option="RAW", table_range="A2:D")
                st.rerun()
            except Exception:
                logging.exception("Could not reset penalties.")
                st.error("リセットに失敗しました。")
    st.subheader("抽選履歴")
    if not rows:
        st.info("まだ履歴がありません。")
        return

    for index, (created_at, schedule, conditions, event) in reversed(list(enumerate(rows))):
        if event == "redraw" or event.startswith("redraw_condition:"):
            continue
        try:
            label = datetime.fromisoformat(created_at).astimezone(JAPAN_TIME).strftime("%Y/%m/%d %H:%M:%S")
        except (ValueError, TypeError):
            label = created_at
        suffix = {"reset": " — リセット", "penalty_reset": " — ペナルティリセット"}.get(event, "")
        with st.expander(label + suffix):
            if event == "penalty_reset":
                st.caption("この時点より前の担当履歴はペナルティ計算から除外されます。")
                continue
            if event == "reset":
                st.caption("この時点で本日の抽選結果がリセットされました。")
                continue
            if schedule:
                confirm = st.checkbox("この履歴を削除することを確認", key=f"delete_confirm_{index}")
                if st.button("この履歴を削除", key=f"delete_row_{index}", disabled=not confirm):
                    try:
                        delete_history_entries({(created_at, schedule, conditions, event)})
                        st.rerun()
                    except Exception:
                        logging.exception("Could not delete history entry.")
                        st.error("削除に失敗しました。")
            st.markdown("**掃除当番表**")
            try:
                table = pd.DataFrame(json.loads(schedule))
                st.table(table.set_index("Cleaning Area"))
            except (ValueError, TypeError, KeyError):
                st.warning("この当番表を表示できませんでした。")
            st.divider()
            st.markdown("**抽選条件**")
            if not conditions:
                st.caption("この履歴には抽選条件が保存されていません。")
                continue
            try:
                data = json.loads(conditions)
                for key, title in [
                    ("unavailable", "完全欠席"),
                    ("monday_unavail", "月曜日の欠席"),
                    ("friday_unavail", "金曜日の欠席"),
                ]:
                    names = data.get(key, [])
                    st.markdown("**" + title + "（" + str(len(names)) + "人）**")
                    st.write("、".join(names) if names else "なし")
                st.write("Liquid Waste：あり" if data.get("has_liquid") else "Liquid Waste：なし")
                st.divider()
                for key, title in [
                    ("members", "登録メンバー"),
                    ("group_A_eff", "Student Room A（有効メンバー）"),
                    ("group_B_eff", "Student Room B（有効メンバー）"),
                ]:
                    names = data.get(key, [])
                    st.markdown("**" + title + "（" + str(len(names)) + "人）**")
                    st.write("、".join(names) if names else "なし")
            except (ValueError, TypeError, AttributeError):
                st.warning("抽選条件を表示できませんでした。")


def apply_base_style():
    st.markdown(
        """
        <style>
        header[data-testid="stHeader"] { height: 3.2rem; }
        .block-container { padding-top: 5.2rem !important; padding-bottom: 4rem !important; }
        h1 { line-height: 1.18 !important; margin-top: 0.4rem !important; margin-bottom: 1rem !important; overflow: visible !important; }
        textarea { line-height: 1.45 !important; }
        </style>
        """,
        unsafe_allow_html=True,
    )


def apply_mobile_style():
    st.markdown(
        """
        <style>
        .block-container { padding-left: 0.8rem !important; padding-right: 0.8rem !important; max-width: 760px; }
        textarea, input, button { font-size: 16px !important; }
        .stButton > button, .stDownloadButton > button { width: 100%; border-radius: 0.8rem; min-height: 3rem; }
        div[data-testid="stDataFrame"] { font-size: 14px; }
        </style>
        """,
        unsafe_allow_html=True,
    )


def apply_pc_style():
    st.markdown(
        """
        <style>
        .block-container { max-width: 1200px; }
        .stButton > button, .stDownloadButton > button { border-radius: 0.7rem; }
        </style>
        """,
        unsafe_allow_html=True,
    )


apply_base_style()
if st.query_params.get("admin") == "1":
    show_admin_history()
    st.stop()

st.session_state.pop("history_admin_authenticated", None)
config = load_config()

st.title("🧹 Cleaning Duty Scheduler")
st.caption("毎週木曜日に当番を作成し、その週の金曜日・翌週月曜日に掃除する想定の1回分作成アプリです。")

view_mode = st.radio("表示モード", ["スマホ版", "パソコン版"], horizontal=True)
if view_mode == "スマホ版":
    apply_mobile_style()
else:
    apply_pc_style()

if sheet_is_configured():
    st.success("Googleスプレッドシート連携：設定あり")
else:
    st.info("Googleスプレッドシート連携：未設定。設定保存はローカル保存になります。")

if "last_result" not in st.session_state:
    st.session_state["last_result"] = None


def input_area():
    members_raw = st.text_area("Members", value="\n".join(config["members"]), height=220)
    group_A_raw = st.text_area("Student Room Group A", value="\n".join(config["group_A"]), height=120)
    group_B_raw = st.text_area("Student Room Group B", value="\n".join(config["group_B"]), height=120)
    unavailable_raw = st.text_area("Unavailable members（完全に除外）", value="", height=95)
    monday_raw = st.text_area("Monday-unavailable members（月曜に来れない）", value="", height=95)
    friday_raw = st.text_area("Friday-unavailable members（金曜に来れない）", value="", height=95)
    has_liquid = st.checkbox("Liquid Waste を追加する", value=False)
    return members_raw, group_A_raw, group_B_raw, unavailable_raw, monday_raw, friday_raw, has_liquid


if view_mode == "パソコン版":
    col_left, col_right = st.columns([1.1, 0.9])
    with col_left:
        members_raw = st.text_area("Members", value="\n".join(config["members"]), height=300)
        group_A_raw = st.text_area("Student Room Group A", value="\n".join(config["group_A"]), height=130)
        group_B_raw = st.text_area("Student Room Group B", value="\n".join(config["group_B"]), height=130)
    with col_right:
        unavailable_raw = st.text_area("Unavailable members（完全に除外）", value="", height=110)
        monday_raw = st.text_area("Monday-unavailable members（月曜に来れない）", value="", height=110)
        friday_raw = st.text_area("Friday-unavailable members（金曜に来れない）", value="", height=110)
        has_liquid = st.checkbox("Liquid Waste を追加する", value=False)
else:
    members_raw, group_A_raw, group_B_raw, unavailable_raw, monday_raw, friday_raw, has_liquid = input_area()

members = unique_keep_order(parse_name_list(members_raw))
group_A_list = unique_keep_order(parse_name_list(group_A_raw))
group_B_list = unique_keep_order(parse_name_list(group_B_raw))
group_A = set(group_A_list)
group_B = set(group_B_list)
unavailable = parse_name_set(unavailable_raw)
monday_unavail = parse_name_set(monday_raw)
friday_unavail = parse_name_set(friday_raw)

if not group_A.isdisjoint(group_B):
    st.error("Group A と Group B は重複しないようにしてください。")
    st.stop()

group_A_eff = (group_A - unavailable) - EXCLUDED_SR
group_B_eff = (group_B - unavailable) - EXCLUDED_SR

if len(group_A_eff) < 1 or len(group_B_eff) < 1:
    st.error("Student Room のA/Bグループの有効メンバーが足りません。")
    st.stop()

if view_mode == "パソコン版":
    col_btn1, col_btn2 = st.columns([1, 1])
    with col_btn1:
        save_only = st.button("💾 メンバー設定だけ保存")
    with col_btn2:
        generate = st.button("🔁 掃除当番を作成 / 再作成")
else:
    save_only = st.button("💾 メンバー設定だけ保存")
    generate = st.button("🔁 掃除当番を作成 / 再作成")

if save_only:
    msg = save_config(members, group_A_list, group_B_list)
    st.success(msg)

if generate:
    created_at = datetime.now(JAPAN_TIME).isoformat(timespec="seconds")
    msg = save_config(members, group_A_list, group_B_list)
    args = dict(members=members, unavailable=unavailable, monday_unavail=monday_unavail,
                friday_unavail=friday_unavail, group_A_eff=group_A_eff,
                group_B_eff=group_B_eff, has_liquid=has_liquid)
    conditions = {key: sorted(value) if isinstance(value, (set, list)) else value
                  for key, value in args.items()}
    try:
        df, counts, warnings, unfilled, available_members = get_or_generate(created_at, conditions, args)
    except Exception:
        logging.exception("Could not generate persistent schedule.")
        st.error("掃除当番を作成できませんでした。時間をおいて再試行してください。")
        st.stop()
    png_bytes = make_png_bytes(df)
    st.session_state["last_result"] = {
        "df": df,
        "png_bytes": png_bytes,
        "counts": counts,
        "warnings": warnings,
        "unfilled": unfilled,
        "available_members": available_members,
        "save_msg": msg,
    }

if st.session_state["last_result"] is not None:
    result = st.session_state["last_result"]
    st.success("掃除当番を作成しました。" + " " + result["save_msg"])
    st.subheader("📅 Cleaning Duty")
    st.dataframe(result["df"], use_container_width=True, hide_index=True)
    st.download_button(
        "📷 画像として保存（PNG）",
        data=result["png_bytes"],
        file_name="cleaning_schedule.png",
        mime="image/png",
    )
    with st.expander("ℹ️ 調整・未割当情報"):
        counts = result["counts"]
        st.write(
            "Vacuum: {0}, Mop: {1}, Garbage: {2}, Student Room: {3}, Drying Racks: {4}, Chip Tube: {5}, Water alcohol: {6}".format(
                counts.get("Vacuum", 0),
                counts.get("Mop", 0),
                counts.get("Garbage", 0),
                counts.get("Student Room", 0),
                counts.get("Drying Racks", 0),
                counts.get("Chip Tube", 0),
                counts.get("Water alcohol", 0),
            )
        )
        for msg in result["warnings"]:
            st.write("•", msg)
        if result["unfilled"]:
            st.write("未割当:", ", ".join(result["unfilled"]))
        else:
            st.write("未割当なし")
        st.write("参加可能メンバー:", ", ".join(result["available_members"]))
