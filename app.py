"""
app.py — Flask アプリケーション本体
介護シフト自動作成アプリ
"""

import csv
import io
import json
import logging
import os
import re
import secrets
import shutil
import threading
import unicodedata
import uuid
import sqlite3
import unicodedata
import zipfile
import calendar
from datetime import date, datetime, timedelta, timezone

# 日本標準時（JST = UTC+9）
JST = timezone(timedelta(hours=9))


def _now_jst():
    """現在のJST日時（tzなしのwall-clock）を返す。"""
    return datetime.now(JST).replace(tzinfo=None)
from io import BytesIO

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    jsonify,
    flash,
    send_file,
    session,
)

from flask_wtf.csrf import CSRFProtect, CSRFError
from werkzeug.security import generate_password_hash, check_password_hash

import jpholiday
import gcal
import kiroku
from config import Config
from models import (
    db, Staff, DayOffRequest, ShiftSettings, GeneratedShift, ShiftWarning,
    ShiftPattern, Qualification, StaffQualification, PlacementRule, CookingComboRule,
    StaffAllowedPattern, StaffWorkableDate, OncallAssignment, ShiftConfirmation,
    ParkingSlot, ParkingAssignment, ShiftFix, StaffPlan, RequestDeadline,
    RequestSubmission, WorkTimeSlot, format_jst, parse_weekdays,
)
from parking import assign_parking
from solver import (
    limit_simultaneous_breaks,
    generate_shift, assign_oncall, CARE_ASSIGNMENTS, COOK_ASSIGNMENTS,
    _period_from_time_window,
)
from export import (
    export_excel, export_csv, export_pdf, export_pdf_individual,
    export_excel_group_half, export_pdf_from_excel, break_floor_warnings,
    parse_uploaded_shift_excel, parse_shift_cell, state_to_cell_text,
    recompute_warnings_from_shifts, ASSIGNMENT_LABELS, configure_operating_days,
    register_day_off_requests, register_care_time_slots,
    build_login_cards_pdf, qr_data_uri,
)


def _parse_retired_month(raw):
    """退職月の入力（"YYYY-MM" / "YYYY-MM-DD"）を date に変換。空欄は None。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date().replace(day=1)
        except ValueError:
            continue
    return None


# 公休日数の自動算出（平日日数ベース）の対象にする雇用形態。
#   自動算出は「正社員の所定労働日数＝その月の平日日数」という考え方なので、
#   パート等に当てはめると常勤と同じ出勤日数が目標になってしまう。
#   （ユーザー指摘 2026-09:「ヘルプさんが目標9日/実際20日で毎回警告が出る」）
_FULLTIME_EMPLOYMENT = ("常勤", "正社員", "時短正社員", "管理者")


def _is_cooking_staff(st) -> bool:
    return (
        (getattr(st, "job_category", "") or "") == "cooking"
        or (getattr(st, "staff_group", "") or "") == "cooking"
    )


def _workable_whitelist(st, year, month):
    """出勤可能日（登録日のみ出勤する職員）の当月分。未登録・振替出勤なら None。"""
    if (getattr(st, "workable_dates_mode", "only") or "only") != "only":
        return None
    cal_days = calendar.monthrange(year, month)[1]
    rows = StaffWorkableDate.query.filter(
        StaffWorkableDate.staff_id == st.id,
        StaffWorkableDate.date >= date(year, month, 1),
        StaffWorkableDate.date <= date(year, month, cal_days),
    ).all()
    return [r.date for r in rows] or None


def _forced_work_dates(st, year, month):
    """振替出勤（通常のシフトに加えて必ず出勤する日）の当月分。"""
    if (getattr(st, "workable_dates_mode", "only") or "only") != "extra":
        return set()
    cal_days = calendar.monthrange(year, month)[1]
    rows = StaffWorkableDate.query.filter(
        StaffWorkableDate.staff_id == st.id,
        StaffWorkableDate.date >= date(year, month, 1),
        StaffWorkableDate.date <= date(year, month, cal_days),
    ).all()
    return {r.date for r in rows}


def _month_workable_dates(st, year, month, settings_obj,
                          whitelist=None, forced=None):
    """その職員が当月に物理的に出勤しうる日（date のリスト）。

    勤務可能曜日・勤務不可曜日（固定休）・休業曜日・休業日（日付指定）・祝日不可・
    出勤可能日(whitelist) をすべて突き合わせる。ソルバーのハード制約と同じ判定。
      ・調理は休業曜日には従わない（毎日稼働）。日付指定の休業日は全員休み。
      ・「必ず出勤する曜日」は固定休より優先される（ソルバーと同じ）。
      ・振替出勤(extra)の日は他の条件にかかわらず出勤日として数える。
    """
    cal_days = calendar.monthrange(year, month)[1]
    avail = {int(x) for x in (st.available_days or "").split(",") if x.strip()}
    fixed = {int(x) for x in (st.fixed_days_off or "").split(",") if x.strip()}
    required = {
        int(x) for x in (getattr(st, "required_days", "") or "").split(",")
        if x.strip().isdigit()
    }
    hol_ng = bool(getattr(st, "holiday_ng", False))
    closed_wd = set()
    closed_iso = set()
    if settings_obj is not None:
        closed_iso = {
            x.strip()
            for x in (getattr(settings_obj, "closed_dates", "") or "").split(",")
            if x.strip()
        }
        if not _is_cooking_staff(st):
            closed_wd = {
                int(x) for x in (settings_obj.closed_days or "").split(",")
                if x.strip()
            }
    wl = set(whitelist) if whitelist else None
    forced = set(forced or ())
    out = []
    for d in range(1, cal_days + 1):
        dt = date(year, month, d)
        if dt in forced:
            out.append(dt)
            continue
        if dt.isoformat() in closed_iso:
            continue
        if avail and dt.weekday() not in avail:
            continue
        if dt.weekday() in fixed and dt.weekday() not in required:
            continue
        if dt.weekday() in closed_wd:
            continue
        if hol_ng and jpholiday.is_holiday(dt):
            continue
        # 出勤可能日を登録している職員は、登録日のうち実際に出られる日だけが出勤枠
        #   （ユーザー指摘 2026-09:「土山さんは目標28日/実際29日で毎回警告」＝
        #     登録日の1日が固定休と重なっていて、そもそも出られない）
        if wl is not None and dt not in wl:
            continue
        out.append(dt)
    return out


def _public_holiday_target(st, year=None, month=None, settings_obj=None) -> int:
    """職員の公休目標日数（0＝目標なし＝ソフト制約も警告も出さない）。"""
    if getattr(st, "oncall_only", False):
        # オンコールのみ当番の職員は出勤枠を持たないので公休の目標も課さない
        return 0
    if _is_plan_only_staff(st):
        # 役員・事務は自動作成の対象外なので公休の目標も持たない
        return 0
    if getattr(st, "backup_only", False):
        # 応援（人手が足りないときだけ入る）職員は出勤日数が読めないので目標なし
        return 0
    manual = int(getattr(st, "public_holiday_count", 0) or 0)
    if manual > 0:
        # 職員ごとに公休日数を入れてある場合はその日数を優先する
        #   （ユーザー指摘 2026-08:「郡さんは公休18と入れているのに目標8日になる」）
        return manual
    if settings_obj is None:
        settings_obj = ShiftSettings.query.first()
    if not settings_obj or not getattr(settings_obj, "auto_public_holidays", False):
        return 0
    if not (year and month):
        return 0
    cal_days = calendar.monthrange(year, month)[1]
    whitelist = _workable_whitelist(st, year, month)
    forced = _forced_work_dates(st, year, month)
    # 固定休・勤務可能曜日・休業日・出勤可能日で物理的に出られない日を除いた出勤枠
    max_workable = len(_month_workable_dates(
        st, year, month, settings_obj, whitelist, forced))
    if whitelist:
        # 出勤可能日を登録した職員は出勤日がその日だけに決まっているので、
        #   その日数がそのまま所定日数（ユーザー指摘 2026-08:
        #   「土山さんは5日と26日しか出ない設定なのに入っていない」＝
        #   目標がないとソルバーが入れなくてよいと判断してしまう）。
        return max(0, cal_days - max_workable)
    include_hol = bool(getattr(settings_obj, "auto_ph_include_holidays", False))
    fulltime = sum(
        1 for d in range(1, cal_days + 1)
        if date(year, month, d).weekday() < 5
        and not (include_hol and jpholiday.is_holiday(date(year, month, d)))
    )
    return max(0, cal_days - min(fulltime, max_workable))


def _public_holiday_is_warned(st) -> bool:
    """公休日数のズレを警告する職員か。

    自動算出は「正社員の所定労働日数＝その月の平日日数」という考え方なので、
    パート等に当てはめた目標は目安にすぎない。シフトを組むときの目標としては
    使う（使わないと出勤日が極端に減る）が、ズレても警告は出さない。
    （ユーザー指摘 2026-09:「ヘルプさんが目標9日/実際20日で毎回警告が出る」）
    公休日数を手で入れてある職員は、雇用形態にかかわらず警告する。
    """
    if int(getattr(st, "public_holiday_count", 0) or 0) > 0:
        return True
    return str(getattr(st, "employment_type", "") or "") in _FULLTIME_EMPLOYMENT


def _public_holiday_min_off(st, year=None, month=None, settings_obj=None,
                            dayoff_dates=None) -> int:
    """休み希望・固定休・休業日などで、その月に必ず休みになる日数。

    公休の実績はこの日数より少なくできない。公休日数の設定がこれを下回るのは
    シフトの組み方の問題ではなく「設定と希望休が合っていない」だけなので、
    実効目標に使って余計な警告を出さないようにする。
    （ユーザー指摘 2026-09:「竹下さんは希望休を17日出しているのに
      目標15日/実際22日でエラー扱いされる」）
    """
    if not (year and month):
        return 0
    if settings_obj is None:
        settings_obj = ShiftSettings.query.first()
    cal_days = calendar.monthrange(year, month)[1]
    forced = _forced_work_dates(st, year, month)
    workable = _month_workable_dates(
        st, year, month, settings_obj,
        _workable_whitelist(st, year, month), forced,
    )
    if dayoff_dates is None:
        dayoff_dates = {
            r.date for r in DayOffRequest.query.filter(
                DayOffRequest.staff_id == st.id,
                DayOffRequest.date >= date(year, month, 1),
                DayOffRequest.date <= date(year, month, cal_days),
            ).all()
        }
    # 振替出勤の日は休み希望より優先して出勤になる（ソルバーと同じ）
    left = [dt for dt in workable if dt in forced or dt not in dayoff_dates]
    return max(0, cal_days - len(left))




def _is_staff_active_in_month(st, year, month) -> bool:
    """その職員が対象年月のシフトに載るか（休職中・退職を判定）。

    退職月が入っていれば「その月まで」は表示する（ユーザー依頼 2026-08:
    「退職月を入れて、退職前は見れるように」）。退職チェックのみで月が空なら常に対象外。
    """
    if getattr(st, "on_leave", False):
        return False
    if not getattr(st, "retired", False):
        return True
    rd = getattr(st, "retired_date", None)
    if rd is None:
        return False
    return (rd.year, rd.month) >= (int(year), int(month))


def _ordered_staff(query=None):
    """職員を表示順で並べたクエリ。

    display_order（職員一覧で決めた並び順）が小さいほど上。同じ値なら登録順(id)。
    ユーザー依頼 2026-08:「（食事カードと）この順番で並べて」。
    """
    q = query if query is not None else Staff.query
    return q.order_by(Staff.display_order, Staff.id)


def _active_staff_for_month(year, month, base_query=None):
    """対象年月に在籍している職員の一覧（表示順）。"""
    return [
        st for st in _ordered_staff(base_query).all()
        if _is_staff_active_in_month(st, year, month)
    ]


# ---------------------------------------------------------------------------
# 職員ごとのログイン（ユーザー依頼 2026-08:「パスワード1人ずつにしたら？」）
#
# 共通パスワードだと、退職した人がパスワードを覚えている限り見られてしまう。
# 1人1アカウントにして、休職中・退職月を過ぎた職員はログインさせない。
# ---------------------------------------------------------------------------
# 役割アカウントと衝突するIDは職員には使わせない
_RESERVED_LOGIN_IDS = {"admin", "saseki", "yakuin", "staff", "jimu", "root", "test"}
# 発行するパスワードに使う文字（0/O/1/l など読み間違えやすいものは除く）
_PW_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def _staff_login_allowed(st) -> bool:
    """その職員が「いま」ログインしてよいか。

    休職中はログイン不可。退職は退職月まで可（翌月から自動的に入れなくなる）。
    退職月が空欄なら即ログイン不可。
    """
    if st is None:
        return False
    today = _now_jst().date()
    return _is_staff_active_in_month(st, today.year, today.month)


def _normalize_login_id(raw) -> str:
    """ログインIDを正規化（英数字とハイフン/アンダースコアのみ）。

    大文字はそのまま残す（カードに S001 と印刷したいため）。
    ログインの照合は大文字小文字を区別しないので、S001 でも s001 でも入れる。
    """
    s = (raw or "").strip()
    return re.sub(r"[^A-Za-z0-9_-]", "", s)[:50]


def _suggest_login_id(staff_id) -> str:
    """職員のログインIDの初期値（例: s12）。

    並び順に沿った S001 形式は、ログイン管理画面の「IDを振り直す」で付ける。
    """
    return "s{}".format(int(staff_id))


def _order_login_id(display_order) -> str:
    """並び順の番号から作るログインID（例: 1 → S001）。

    ユーザー依頼 2026-08:「ログインID上からS01で作り変え。池田友子S001 前垣茜S002」。
    食事カードの staff001… と同じ番号になるよう、並び順の数字をそのまま使う。
    """
    return "S{:03d}".format(int(display_order))


def _generate_login_password(length=8) -> str:
    """配布用のパスワードを作る（読み間違えにくい英数字）。"""
    return "".join(secrets.choice(_PW_ALPHABET) for _ in range(length))


def _login_id_taken(login_id, exclude_staff_id=None) -> bool:
    """そのログインIDが既に他の職員に使われているか（大文字小文字は区別しない）。"""
    if not login_id:
        return False
    q = Staff.query.filter(db.func.lower(Staff.login_id) == login_id.lower())
    if exclude_staff_id is not None:
        q = q.filter(Staff.id != exclude_staff_id)
    return q.first() is not None


def _staff_by_login_id(login_id):
    """ログインIDから職員を探す（大文字小文字は区別しない）。"""
    if not login_id:
        return None
    return Staff.query.filter(
        db.func.lower(Staff.login_id) == login_id.lower()).first()


def _shared_viewer_login_enabled() -> bool:
    """共通の閲覧アカウント(staff)を今も使うか（設定画面で切り替え）。"""
    st = ShiftSettings.query.first()
    if st is None:
        return True
    return bool(getattr(st, "shared_viewer_login_enabled", True))


def _parse_wd_counts(raw):
    """曜日ごとの人数設定 "3,3,,3,,2,0" を [int|None]×7 に変換（空/未設定は None）。"""
    out = [None] * 7
    if not raw:
        return out
    parts = str(raw).split(",")
    for wd in range(min(7, len(parts))):
        tok = (parts[wd] or "").strip()
        if tok == "":
            continue
        try:
            n = int(tok)
        except ValueError:
            continue
        if n >= 0:
            out[wd] = n
    return out


def safe_int(value, default=0):
    """安全に int 変換する。失敗時は default を返す。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ShiftPattern.code -> solver assignment code 変換
_PATTERN_CODE_TO_ASSIGNMENT = {
    "care_1": "day_pattern1",
    "care_2": "day_pattern2",
    "care_3": "day_pattern3",
    "care_4": "day_pattern4",
    "care_5": "early",
    "care_6": "late",
    "care_7": "day_pattern5",
    "cooking_1": "cooking_1",
    "cooking_2": "cooking_2",
    "cooking_3": "cooking_3",
    "cooking_4": "cooking_4",
    "cooking_5": "cooking_5",
    "cooking_6": "cooking_6",
    "cooking_7": "cooking_7",
    "cooking_8": "cooking_8",
}

_VALID_ALLOWED_BY_GROUP = {
    "care": set(CARE_ASSIGNMENTS) - {"off"},
    # 調理は「調理シフト種類マスタ」が可変なので、静的セットは DB を読めない場合の
    # フォールバックにとどめる（実際の判定は _valid_allowed_codes を参照）。
    "cooking": (set(COOK_ASSIGNMENTS) | {"cooking_6", "cooking_7", "cooking_8"}) - {"cook_off"},
}

_COUNSELOR_QUALIFICATION_CODES = {"counselor", "social_worker"}
_COUNSELOR_QUALIFICATION_NAMES = {"相談員", "生活相談員"}

# ---------------------------------------------------------------------------
# 職員CSV一括取り込み用の列定義・パーサ
# ---------------------------------------------------------------------------
# CSVヘッダー（この順序で出力。取り込みはヘッダー名で対応づけ）
STAFF_CSV_COLUMNS = [
    "id", "name", "job_category", "role", "employment_type", "gender",
    "can_visit", "can_counsel", "can_bath_assist", "has_phone_duty",
    "oncall_only", "backup_only", "retired", "holiday_ng", "weekend_constraint",
    "work_start_time", "work_end_time",
    "available_time_slots", "available_days", "fixed_days_off",
    "max_consecutive_days", "max_days_per_week", "min_days_per_week",
    "qualifications", "workable_dates",
]

# 真偽値として True と解釈する文字列
_CSV_TRUE_VALUES = {"1", "true", "yes", "y", "○", "◯", "はい", "可", "on"}


def _csv_to_bool(value) -> bool:
    return str(value or "").strip().lower() in _CSV_TRUE_VALUES


def _normalize_staff_group(value: str) -> str:
    v = str(value or "").strip().lower()
    if v in ("cooking", "調理", "調理スタッフ", "cook"):
        return "cooking"
    return "care"


# 自動作成の対象にしない区分（名前だけ表に出して、予定を手入力する）
PLAN_ONLY_CATEGORIES = ("executive", "office")


def _apply_sunday_through_shift(shifts_data, settings_dict, staffs):
    """日曜・日曜扱いの日（年末年始など）の介護1人を「通し」の勤務時間にする。

    ユーザー依頼 2026-12-06「早番遅番入れない日は、日曜日通しになります　例外で年末年始」。
    勤務時間マスタに 7:30〜18:30 の札（通し）があるときだけ置き換える。休憩は 12:00 から1時間
    （その時間に本人の訪問があるときは付けない）。
    """
    slot = None
    for sl in _care_time_slots():
        if (sl.start_time or "") in ("07:30", "7:30") and (sl.end_time or "") == "18:30" \
                and not (getattr(sl, "start_time2", "") or ""):
            slot = sl
            break
    if slot is None:
        return
    code = "wt_%d" % slot.id
    care_ids = {st.id for st in staffs if st.staff_group != "cooking"}
    sunday_like = set()
    for v in settings_dict.get("sunday_like_dates") or []:
        try:
            sunday_like.add(v if isinstance(v, date) else date.fromisoformat(str(v)[:10]))
        except ValueError:
            pass
    visits_by = {}
    for v in settings_dict.get("house_visits") or []:
        if v.get("assigned_staff_id") is not None:
            visits_by.setdefault((v["date"], v["assigned_staff_id"]), []).append(
                (v["start"], v["end"]))
    by_day = {}
    for it in shifts_data:
        if it.get("staff_id") not in care_ids or it.get("assignment") in (None, "", "off"):
            continue
        d = it["date"] if isinstance(it["date"], date) else date.fromisoformat(str(it["date"]))
        if d.weekday() == 6 or d in sunday_like:
            by_day.setdefault(d, []).append(it)
    for d, items in by_day.items():
        workers = [it for it in items
                   if it["assignment"] in ("visit_full", "early", "late", "day_pattern1",
                                           "visit_am_day_p4", "day_p3_visit_pm")]
        if len(workers) != 1:
            continue
        it = workers[0]
        it["assignment"] = code
        spans = visits_by.get((d, it["staff_id"]), [])
        it["break_start"] = None if any(s < 780 and 720 < e for s, e in spans) else "12:00"
        for k in ("bath_role", "meal_assist", "counselor_desk_slots"):
            it[k] = None


def _is_cook_assignment(code) -> bool:
    """調理のシフトか（休憩の手入力・自動の対象外）。"""
    code = str(code or "")
    return code.startswith("cooking") or code in COOK_ASSIGNMENTS


# 介護のパターンごとのふつうの休憩開始（手で直したマスに入れる。2026-12-06 依頼）
#   早番は一番に休憩（11:30）。半日・訪問だけ・看護短時間・勤務時間の札は休憩なし。
_DEFAULT_CARE_BREAK = {
    "early": "11:30",
    "late": "12:30",
    "day_pattern1": "12:30",
    "day_pattern2": "12:30",
    "day_p3_visit_pm": "12:30",
    "visit_am_day_p4": "12:30",
    "visit_full": "12:30",
}


def _default_break_for(code):
    """手で入れたシフトの休憩開始の初期値（並べ直しの前）。無いパターンは None。"""
    return _DEFAULT_CARE_BREAK.get(str(code or ""))


def _is_plan_only_staff(st) -> bool:
    """役員・事務（勤務シフトを自動で入れない職員）か。"""
    return (getattr(st, "job_category", "") or "") in PLAN_ONLY_CATEGORIES


_WD_JP = "月火水木金土日"


def _month_generation_id(rows):
    """その月のシフト行から、画面・印刷・手直しで共通に使う生成IDを決める。

    同じ月に生成IDの違う行が混ざることがある（再作成で残した固定・役員の行など）。
    いちばん新しく作られた行（id が最大）の生成IDにそろえる。行が無ければ None。
    """
    rows = [r for r in (rows or []) if r is not None]
    if not rows:
        return None
    return max(rows, key=lambda r: r.id or 0).generation_id


def _request_conflict_warnings(year, month, shift_rows, staffs):
    """希望休の日・出られない曜日に勤務が入っていないかを調べて警告にする。

    ユーザー指摘 2026-12-21:「希望休や勤務曜日が反映されていない」
    （例: 手倉森さんの勤務曜日 月火金土、俣野さんの 1/1〜1/3 休み希望）。
    自動作成は守るが、作成後に入れた希望休・手で直したマス・「固定」の職員は
    チェックされず、ずれても気づけなかった。画面と印刷の両方に出す。

    shift_rows: GeneratedShift の行（その月の全部）
    staffs:     その月に在籍している職員（休職・退職済みは呼び出し側で除く）
    戻り値: [{"date", "warning_type", "message"}, ...]
    """
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    staff_by_id = {st.id: st for st in staffs if not _is_plan_only_staff(st)}
    if not staff_by_id:
        return []

    dayoff = {
        (r.staff_id, r.date)
        for r in DayOffRequest.query.filter(
            DayOffRequest.date >= first_day, DayOffRequest.date <= last_day
        ).all()
    }
    workable = {}
    for w in StaffWorkableDate.query.filter(
        StaffWorkableDate.date >= first_day, StaffWorkableDate.date <= last_day
    ).all():
        workable.setdefault(w.staff_id, set()).add(w.date)

    def _wd_set(raw):
        return {int(x) for x in (raw or "").split(",") if x.strip().isdigit()}

    out = []
    for r in sorted(shift_rows, key=lambda x: (x.date, x.staff_id)):
        st = staff_by_id.get(r.staff_id)
        if st is None:
            continue
        code = (r.assignment or "").strip()
        if code in ("", "off", "cook_off", EXEC_OFF_CODE) or code.startswith(EXEC_PLAN_PREFIX):
            continue
        dt = r.date
        label = f"{dt.month}/{dt.day}({_WD_JP[dt.weekday()]})"
        mode = (getattr(st, "workable_dates_mode", "only") or "only")
        reg = workable.get(st.id, set())
        forced = reg if mode == "extra" else set()
        whitelist = reg if mode == "only" else set()

        if (st.id, dt) in dayoff and dt not in forced:
            out.append({
                "date": dt.isoformat(),
                "warning_type": "day_off_request_worked",
                "message": f"希望休の日に勤務が入っています: {st.name} {label}",
            })
            continue
        if dt in forced:
            continue
        if whitelist:
            if dt not in whitelist:
                out.append({
                    "date": dt.isoformat(),
                    "warning_type": "workable_date_violated",
                    "message": f"「出勤できる日」以外の日に勤務が入っています: {st.name} {label}",
                })
            # 出勤できる日として本人が登録した日は、曜日の設定より優先して見る
            continue
        required = _wd_set(getattr(st, "required_days", ""))
        if dt.weekday() in required:
            continue
        avail = _wd_set(st.available_days)
        fixed = _wd_set(st.fixed_days_off)
        if (avail and dt.weekday() not in avail) or dt.weekday() in fixed:
            days_txt = "".join(_WD_JP[i] for i in sorted(avail - fixed)) or "なし"
            out.append({
                "date": dt.isoformat(),
                "warning_type": "unavailable_weekday_worked",
                "message": (f"出られない曜日に勤務が入っています: {st.name} {label}"
                            f"（勤務できる曜日: {days_txt}）"),
            })
    return out


def _break_floor_warnings_for(shift_rows, staffs):
    """休憩中のフロアの人数の警告（export.break_floor_warnings を ORM の行で呼ぶ）。"""
    _ids, q_names, q_codes = _build_staff_qualification_maps()
    staff_list = [
        {"id": st.id, "name": st.name, "department": st.staff_group,
         "job_category": getattr(st, "job_category", "caregiver") or "caregiver",
         "count_as_care": bool(getattr(st, "count_as_care", False)),
         "qualifications": q_names.get(st.id, []),
         "qualification_codes": q_codes.get(st.id, [])}
        for st in staffs
    ]
    return break_floor_warnings([r.to_dict() for r in shift_rows], staff_list)


# 役員のセルに入れる「休み」。自動作成では勤務を入れないので、
#   休みだけをこのコードで記録する（ユーザー依頼 2026-08）。
EXEC_OFF_CODE = "exec_off"
# 役員の予定（例: "exec:9:00-12:00 デイ面接"）。表にはこの文字をそのまま出す。
EXEC_PLAN_PREFIX = "exec:"

# --- 個人の予定（StaffPlan）---
#   ユーザー依頼 2026-08:「スケジュールは追加機能もいれて手入力も可能にしたい。
#   例 デイ面接 9時から10時 本社10時から17時 みたいに、何個でもいれていいように」
#   勤務表（GeneratedShift）とは別枠なので、1日に何件でも並べられるし、
#   看護師など自動作成の対象になっている職員でも勤務とは別に持てる。
PLAN_MAX_PER_DAY = 20


def _normalize_plan_time(raw) -> str:
    """予定の時刻入力を "HH:MM" に揃える。空・読めない値は ""（時間の指定なし）。

    スマホの時刻ピッカーは "09:00" を送ってくるが、手打ちの "9:00" "9時" "9"
    "０９：００"（全角）でも受け取れるようにしておく。
    """
    s = unicodedata.normalize("NFKC", str(raw or "")).strip()
    if not s:
        return ""
    s = s.replace("時", ":").replace("分", "").replace(" ", "")
    m = re.match(r"^(\d{1,2}):?(\d{1,2})?$", s)
    if not m:
        return ""
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return ""
    return "{:02d}:{:02d}".format(hour, minute)


def _sync_imported_plans(staff, first_day, last_day, source, new_rows):
    """取り込んだ予定を、その月の取り込み済み(source)と見比べて差分だけ反映する。

    ユーザー依頼（2026-11-24）「予定の取込は毎回全件やらないでいい 変わったところと新規のみでいい」。
    - 同じ内容（日付・開始・終了・件名）の行はそのまま残す（触らない）
    - 同じ予定ID（日付＋UID）で内容が変わった行は書き換える（＝変更）
    - 取り込み元から消えた行だけ消す（＝削除）、新しい行だけ足す（＝新規）
    手入力など別の source の行には触らない（commit は呼び出し側）。
    new_rows: [{"date": date, "start_time", "end_time", "title", "uid"}, ...]（1日の上限は適用済み）
    戻り値: {"added", "updated", "removed", "unchanged"}
    """
    existing = StaffPlan.query.filter(
        StaffPlan.staff_id == staff.id,
        StaffPlan.date >= first_day,
        StaffPlan.date <= last_day,
        StaffPlan.source == source,
    ).all()

    def ckey(d, st, et, ti):
        return (d, st or "", et or "", ti or "")

    unmatched = {}
    for r in existing:
        unmatched.setdefault(ckey(r.date, r.start_time, r.end_time, r.title), []).append(r)

    order_by_day = {}
    pending = []
    unchanged = 0
    for row in new_rows:
        n = order_by_day.get(row["date"], 0)
        order_by_day[row["date"]] = n + 1
        k = ckey(row["date"], row["start_time"], row["end_time"], row["title"])
        lst = unmatched.get(k)
        if lst:
            r = lst.pop(0)
            if r.display_order != n:
                r.display_order = n
            unchanged += 1
        else:
            pending.append((n, row))

    leftovers = [r for lst in unmatched.values() for r in lst]
    by_uid = {}
    for r in leftovers:
        if r.external_uid:
            by_uid.setdefault((r.date, r.external_uid), []).append(r)

    added = updated = 0
    used = set()
    for n, row in pending:
        uid = (row.get("uid") or "")[:200]
        cand = by_uid.get((row["date"], uid)) if uid else None
        if cand:
            r = cand.pop(0)
            used.add(r.id)
            r.start_time = row["start_time"]
            r.end_time = row["end_time"]
            r.title = row["title"]
            r.display_order = n
            updated += 1
        else:
            db.session.add(StaffPlan(
                staff_id=staff.id, date=row["date"],
                start_time=row["start_time"], end_time=row["end_time"],
                title=row["title"], display_order=n,
                source=source, external_uid=uid,
            ))
            added += 1

    removed = 0
    for r in leftovers:
        if r.id not in used:
            db.session.delete(r)
            removed += 1
    return {"added": added, "updated": updated, "removed": removed, "unchanged": unchanged}


def _import_google_plans(staff, year, month):
    """1人ぶんのGoogleカレンダーを対象月に取り込む（commit は呼び出し側）。

    取り込み済み(source="google")と見比べて、新規・変更・削除だけ反映する
    （何度実行しても増えない）。手入力(source="manual")には触らない。
    URL未登録・取得失敗は gcal.GoogleCalendarError を投げる。
    """
    url = (getattr(staff, "google_ics_url", "") or "").strip()
    if not url:
        raise gcal.GoogleCalendarError(
            "{}さんにGoogleカレンダーのURLが登録されていません。"
            "職員の編集画面で設定してください。".format(staff.name))

    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    rows = gcal.import_month(url, first_day, last_day)

    per_day = {}
    added = 0
    skipped = 0
    keep = []
    for row in rows:
        n = per_day.get(row["date"], 0)
        if n >= PLAN_MAX_PER_DAY:
            skipped += 1          # 1日の上限を超えるぶんは入れない
            continue
        per_day[row["date"]] = n + 1
        keep.append(row)
        added += 1
    diff = _sync_imported_plans(staff, first_day, last_day, "google", keep)

    return {
        "imported": added,
        "skipped": skipped,
        "diff": diff,
        "private": sum(1 for r in rows if r["title"] == gcal.PRIVATE_TITLE),
    }


def _kiroku_connection():
    """アロハハウスアプリの (URL, 合言葉)。未設定なら URL は ""。"""
    s = ShiftSettings.query.first()
    return ((getattr(s, "kiroku_gas_url", "") or "").strip(),
            (getattr(s, "kiroku_gas_token", "") or "").strip())


def _import_kiroku_plans(staff, year, month, rows):
    """アロハハウスアプリの予定（その月の全行 rows）から1人ぶんを取り込む。

    取り込み済み(source="kiroku")と見比べて、新規・変更・削除だけ反映する（何度実行しても
    増えない）。手入力・Googleカレンダーの行には触らない（commit は呼び出し側）。
    """
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])

    per_day = {}
    keep = []
    added = 0
    skipped = 0
    for row in kiroku.plans_for_staff(rows, staff.name):
        d = datetime.strptime(row["date"], "%Y-%m-%d").date()
        if not (first_day <= d <= last_day):
            continue
        n = per_day.get(d, 0)
        if n >= PLAN_MAX_PER_DAY:
            skipped += 1
            continue
        per_day[d] = n + 1
        keep.append({"date": d, "start_time": row["start_time"], "end_time": row["end_time"],
                     "title": row["title"], "uid": row["uid"]})
        added += 1
    diff = _sync_imported_plans(staff, first_day, last_day, "kiroku", keep)
    return {"imported": added, "skipped": skipped, "diff": diff}


def _normalize_kiroku_url(raw, fallback=""):
    """設定画面のアロハハウスアプリURLを検証する（形式が違えば元の値を残す）。"""
    try:
        return kiroku.normalize_url(raw)
    except kiroku.KirokuError as e:
        flash(str(e), "error")
        return fallback


def _normalize_google_ics_url(raw, fallback=""):
    """職員フォームのGoogleカレンダーURLを検証する。

    形式が違うときは理由を画面に出し、元の値を残す（他の項目の保存は止めない）。
    """
    try:
        return gcal.normalize_ics_url(raw)
    except gcal.GoogleCalendarError as e:
        flash(str(e), "error")
        return fallback


def _plans_for_day(staff_id, d):
    """その職員のその日の予定（並び順）。"""
    rows = StaffPlan.query.filter_by(staff_id=staff_id, date=d).order_by(
        StaffPlan.display_order, StaffPlan.id).all()
    return [r.to_dict() for r in rows]


def _plans_payload(year, month):
    """月ぶんの予定を {"YYYY-MM-DD": {"職員ID": [予定, ...]}} で返す。"""
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    rows = StaffPlan.query.filter(
        StaffPlan.date >= first_day, StaffPlan.date <= last_day
    ).order_by(StaffPlan.date, StaffPlan.display_order, StaffPlan.id).all()
    out = {}
    for r in rows:
        out.setdefault(r.date.isoformat(), {}).setdefault(
            str(r.staff_id), []).append(r.to_dict())
    return out

# --- 区分(job_category) / 役割(role) の選択肢とラベル ---
JOB_CATEGORIES = [
    ("caregiver", "介護"),
    ("nurse_rehab", "看護"),
    ("driver", "ドライバー"),
    ("cooking", "調理"),
    ("executive", "役員"),
    ("office", "事務"),
]
JOB_CATEGORY_LABELS = dict(JOB_CATEGORIES)

ROLES = [
    ("", "なし"),
    ("manager", "管理者"),
    ("sekinin", "サ責"),
    ("sekinin_assist", "サ責補佐"),
    ("executive", "役員"),
]
ROLE_LABELS = dict(ROLES)

EMPLOYMENT_TYPES = ["常勤", "時短正社員", "正社員", "パート"]


def _normalize_job_category(value: str) -> str:
    """入力（コード or 日本語ラベル）→ 区分コード。既定は介護職員。"""
    v = str(value or "").strip().lower()
    if v in ("cooking", "調理", "調理スタッフ", "調理師", "cook"):
        return "cooking"
    if v in ("nurse_rehab", "看護師・リハ", "看護師", "看護", "リハ", "リハビリ", "nurse", "pt"):
        return "nurse_rehab"
    if v in ("executive", "役員", "理事"):
        # 役員は自動作成の対象外。名前だけ表に出して予定を手入力する（ユーザー依頼 2026-08）
        return "executive"
    if v in ("office", "事務", "事務員", "事務職員"):
        # 事務も役員と同じく自動作成の対象外。介護の人数にも数えない
        return "office"
    if v in ("driver", "ドライバー", "運転手", "送迎", "運転"):
        # ドライバーは送迎担当。介護の配置人数には数えない（ユーザー依頼 2026-08）
        return "driver"
    return "caregiver"


def _job_category_to_group(job_category: str) -> str:
    """区分 → solver 用の staff_group(care/cooking) に連動。"""
    return "cooking" if job_category == "cooking" else "care"


def _normalize_role(value: str) -> str:
    """入力（コード or 日本語ラベル）→ 役割コード。既定は なし("")。"""
    v = str(value or "").strip()
    table = {
        "": "", "なし": "", "none": "",
        "manager": "manager", "管理者": "manager",
        "sekinin": "sekinin", "サ責": "sekinin", "サービス提供責任者": "sekinin",
        "sekinin_assist": "sekinin_assist", "サ責補佐": "sekinin_assist",
        "executive": "executive", "役員": "executive", "理事": "executive",
    }
    return table.get(v, table.get(v.lower(), ""))


def _normalize_cooking_experience(value: str) -> str:
    """調理スタッフの経験区分（依頼文28）。入力 → "new"/"veteran"/""（未設定）。"""
    v = str(value or "").strip().lower()
    table = {
        "": "", "未設定": "", "none": "",
        "new": "new", "新人": "new", "rookie": "new",
        "veteran": "veteran", "ベテラン": "veteran", "vet": "veteran",
    }
    return table.get(v, table.get(str(value or "").strip(), ""))


def _parse_first_work_date(value: str):
    """初出勤日（依頼文36）の入力 "YYYY-MM-DD" → date。空欄/不正は None。"""
    s = str(value or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _split_multi(value: str) -> list[str]:
    """; / 、/ , / ・ など複数区切りを許容して分割する。"""
    raw = str(value or "")
    for sep in ("；", ";", "、", "・", "／", "/", "|"):
        raw = raw.replace(sep, ",")
    return [p.strip() for p in raw.split(",") if p.strip()]


def _resolve_qualification_ids(tokens: list[str]) -> tuple[list[int], list[str]]:
    """資格コードまたは日本語名称のリスト → (資格IDリスト, 未知トークン)。"""
    by_code = {q.code: q.id for q in Qualification.query.all()}
    by_name = {q.name: q.id for q in Qualification.query.all()}
    ids: list[int] = []
    unknown: list[str] = []
    for t in tokens:
        qid = by_code.get(t) or by_name.get(t)
        if qid is None:
            unknown.append(t)
        elif qid not in ids:
            ids.append(qid)
    return ids, unknown


def _counselor_qual_id():
    """資格「相談員」(counselor) のID。無ければ None。"""
    q = Qualification.query.filter_by(code="counselor").first()
    return q.id if q else None


def _staff_has_counselor(staff_id) -> bool:
    """職員が相談員資格を持つか（=相談員可）。"""
    qid = _counselor_qual_id()
    if qid is None:
        return False
    return (
        StaffQualification.query.filter_by(staff_id=staff_id, qualification_id=qid).first()
        is not None
    )


def _set_counselor(staff_id, enabled: bool) -> None:
    """相談員可チェックを既存の counselor 資格へ連動させる（付与/削除）。"""
    qid = _counselor_qual_id()
    if qid is None:
        return
    exists = StaffQualification.query.filter_by(
        staff_id=staff_id, qualification_id=qid
    ).first()
    if enabled and not exists:
        db.session.add(StaffQualification(staff_id=staff_id, qualification_id=qid))
    elif not enabled and exists:
        db.session.delete(exists)


# ---------------------------------------------------------------------------
# 勤務時間マスタ（介護看護）— 画面で足した「何時〜何時」の枠
# ---------------------------------------------------------------------------
def _operating_days_check(settings_obj):
    """設定画面に出す「この曜日で動きます」の内容。

    ユーザー依頼 2026-09:「設定で何曜日って決めたら設定どおりして」。
    営業曜日は階別のチェックから毎回計算する（operating_day_sets）ので、
    画面の内容と自動作成の動きは必ず一致する。ここではその結果を
    そのまま画面に出して、決めた曜日を目で確かめられるようにする。
    """
    if settings_obj is None:
        return None
    sets = settings_obj.operating_day_sets()
    return {
        "effective": sets,
        "external_day_service": sorted(parse_weekdays(
            getattr(settings_obj, "external_day_service_days", ""))),
    }


def _care_time_slots():
    """勤務時間マスタを並び順で取り出す（DB 未作成時は空）。"""
    try:
        return (WorkTimeSlot.query.filter_by(staff_group="care")
                .order_by(WorkTimeSlot.display_order, WorkTimeSlot.id).all())
    except Exception:  # アプリコンテキスト外・テーブル未作成
        try:
            db.session.rollback()   # 失敗したセッションを引きずらない
        except Exception:
            pass
        return []


def _care_time_slot_dicts():
    return [slot.to_dict() for slot in _care_time_slots()]


def _care_time_slot_codes():
    return {slot.code for slot in _care_time_slots()}


def _sync_care_time_slots():
    """出力モジュール側の表示ラベル・人数集計へ最新のマスタを流し込む。

    追加・時刻変更・削除をそのつど拾いたいので、リクエストごとに入れ直す
    （export.py はモジュール変数で持つため、登録しないと古い内容のまま残る）。
    """
    register_care_time_slots(_care_time_slot_dicts())


def _valid_allowed_codes(staff_group):
    """許可シフトパターンとして保存してよいコード集合。

    調理は種類マスタ(ShiftPattern staff_group='cooking')をユーザーが自由に追加できる。
    静的セットで判定すると、後から追加した種類（7:00-15:00 等）はチェックしても
    保存時に捨てられ、solver へ渡らない＝そのシフトが一生割り当たらない。
    そのためマスタの現在のコードを毎回読み直す。
    """
    base = _VALID_ALLOWED_BY_GROUP.get(staff_group, set())
    if staff_group != "cooking":
        return base
    try:
        codes = {
            p.code for p in ShiftPattern.query.filter_by(staff_group="cooking").all()
            if p.code
        }
    except Exception:  # アプリコンテキスト外・DB未作成時は静的セットで判定
        return base
    return (base | codes) - {"cook_off"}


def normalize_allowed_pattern_codes(raw_codes, staff_group):
    """フォーム入力の allowed_patterns を solver が扱うコードへ正規化する。"""
    valid_codes = _valid_allowed_codes(staff_group)
    normalized = []
    seen = set()

    for raw in raw_codes:
        code = (raw or "").strip()
        if not code:
            continue
        mapped = _PATTERN_CODE_TO_ASSIGNMENT.get(code, code)
        if mapped not in valid_codes:
            continue
        if mapped in seen:
            continue
        seen.add(mapped)
        normalized.append(mapped)

    return normalized


# ---------------------------------------------------------------------------
# DBマイグレーション: 既存テーブルに新カラムを追加
# ---------------------------------------------------------------------------
def _run_migrations(app):
    """SQLiteは db.create_all() で既存テーブルにカラム追加できないため ALTER TABLE で対応"""
    db_path = app.config["SQLALCHEMY_DATABASE_URI"].replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return  # DB未作成ならスキップ（create_all で作られる）

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    # Staff テーブル
    columns = [row[1] for row in cursor.execute("PRAGMA table_info(staff)").fetchall()]
    if "staff_group" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN staff_group VARCHAR(20) NOT NULL DEFAULT 'care'")
    if "has_phone_duty" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN has_phone_duty BOOLEAN DEFAULT 0")
    if "gender" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN gender VARCHAR(10) NOT NULL DEFAULT ''")
    if "weekend_constraint" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN weekend_constraint VARCHAR(20) NOT NULL DEFAULT ''")
    if "min_days_per_week" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN min_days_per_week INTEGER DEFAULT 0")
    if "holiday_ng" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN holiday_ng BOOLEAN DEFAULT 0")
    if "on_leave" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN on_leave BOOLEAN NOT NULL DEFAULT 0")
    if "public_holiday_count" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN public_holiday_count INTEGER NOT NULL DEFAULT 0")
    if "max_hours_per_week" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN max_hours_per_week INTEGER NOT NULL DEFAULT 0")
    if "retired" not in columns:
        # 退職（在籍していない）。履歴は残したまま対象外にする
        cursor.execute("ALTER TABLE staff ADD COLUMN retired BOOLEAN NOT NULL DEFAULT 0")
    if "retired_date" not in columns:
        # 退職月（この月まではシフト表に出す）
        cursor.execute("ALTER TABLE staff ADD COLUMN retired_date DATE")
    if "display_order" not in columns:
        # 一覧・シフト表・印刷での並び順（0=未設定。同じ値なら登録順）
        cursor.execute("ALTER TABLE staff ADD COLUMN display_order INTEGER NOT NULL DEFAULT 0")
    if "login_id" not in columns:
        # 職員ごとのログインID（空＝ログイン不可）
        cursor.execute("ALTER TABLE staff ADD COLUMN login_id VARCHAR(50) NOT NULL DEFAULT ''")
    if "login_password_hash" not in columns:
        # 職員ごとのパスワード（ハッシュ。空＝未発行＝ログイン不可）
        cursor.execute(
            "ALTER TABLE staff ADD COLUMN login_password_hash VARCHAR(255) NOT NULL DEFAULT ''"
        )
    if "login_password_set_at" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN login_password_set_at DATETIME")
    if "backup_only" not in columns:
        # 応援職員（人手が足りないときだけ入れる）
        cursor.execute("ALTER TABLE staff ADD COLUMN backup_only BOOLEAN NOT NULL DEFAULT 0")
    if "oncall_only" not in columns:
        # オンコールのみ当番（出勤シフトは割り当てない）
        cursor.execute("ALTER TABLE staff ADD COLUMN oncall_only BOOLEAN NOT NULL DEFAULT 0")
    if "required_days" not in columns:
        # 必ず出勤する曜日
        cursor.execute("ALTER TABLE staff ADD COLUMN required_days VARCHAR(50) NOT NULL DEFAULT ''")
    if "oncall_when_off_ok" not in columns:
        # 出勤していない日でもオンコールを持てる例外職員
        cursor.execute("ALTER TABLE staff ADD COLUMN oncall_when_off_ok BOOLEAN NOT NULL DEFAULT 0")
    if "workable_dates_mode" not in columns:
        # 出勤可能日の扱い: only=その日しか出勤しない / extra=通常に加えて必ず出勤
        cursor.execute(
            "ALTER TABLE staff ADD COLUMN workable_dates_mode VARCHAR(10) NOT NULL DEFAULT 'only'"
        )
    # --- v3: 区分・役割・入浴介助可・勤務時間 ---
    if "job_category" not in columns:
        cursor.execute(
            "ALTER TABLE staff ADD COLUMN job_category VARCHAR(20) NOT NULL DEFAULT 'caregiver'"
        )
        # 既存データのバックフィル（この列追加時に一度だけ実行）
        cursor.execute("UPDATE staff SET job_category='cooking' WHERE staff_group='cooking'")
        # ケアのうち看護師/PT資格保持者は「看護師・リハ」、それ以外は「介護職員」
        cursor.execute(
            """
            UPDATE staff SET job_category='nurse_rehab'
            WHERE staff_group='care' AND id IN (
                SELECT sq.staff_id FROM staff_qualification sq
                JOIN qualification q ON q.id = sq.qualification_id
                WHERE q.code IN ('nurse', 'pt')
            )
            """
        )
    if "role" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT ''")
        # 雇用形態='管理者' を 役割='manager' へ移し、雇用形態は常勤へ寄せる
        cursor.execute("UPDATE staff SET role='manager' WHERE employment_type='管理者'")
        cursor.execute("UPDATE staff SET employment_type='常勤' WHERE employment_type='管理者'")
    if "can_bath_assist" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN can_bath_assist BOOLEAN DEFAULT 0")
    if "work_start_time" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN work_start_time VARCHAR(5) NOT NULL DEFAULT ''")
    if "work_end_time" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN work_end_time VARCHAR(5) NOT NULL DEFAULT ''")
    # --- 駐車場（依頼文24）---
    if "car_commute" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN car_commute BOOLEAN DEFAULT 0")
    if "parking_slot" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN parking_slot VARCHAR(10) NOT NULL DEFAULT ''")
    # --- 調理スタッフの経験区分（依頼文28・新人/ベテラン）---
    if "cooking_experience" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN cooking_experience VARCHAR(10) NOT NULL DEFAULT ''")
    # --- 初出勤日（依頼文36・任意・NULL許容）---
    if "first_work_date" not in columns:
        cursor.execute("ALTER TABLE staff ADD COLUMN first_work_date DATE")

    # ShiftSettings テーブル
    columns = [row[1] for row in cursor.execute("PRAGMA table_info(shift_settings)").fetchall()]
    # 階別の営業曜日（0=月〜6=日）。既定は従来ハードコードされていた運用そのまま。
    if "floor3_day_service_days" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN floor3_day_service_days VARCHAR(50) NOT NULL DEFAULT '1,4,6'")
    if "floor3_visit_days" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN floor3_visit_days VARCHAR(50) NOT NULL DEFAULT '0,3'")
    if "floor2_day_service_days" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN floor2_day_service_days VARCHAR(50) NOT NULL DEFAULT '0,3,5'")
    if "floor2_visit_days" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN floor2_visit_days VARCHAR(50) NOT NULL DEFAULT '1,4'")
    if "external_day_service_days" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN external_day_service_days VARCHAR(50) NOT NULL DEFAULT '2'")
    # 以下3つは階別設定からの派生値（保存時に自動算出）
    if "visit_operating_days" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN visit_operating_days VARCHAR(50) DEFAULT '0,1,3,4'")
    if "no_day_service_days" not in columns:
        # デイは水曜のみ無し（＝外部デイの日）
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN no_day_service_days VARCHAR(50) NOT NULL DEFAULT '2'")
    if "day_service_operating_days" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN day_service_operating_days VARCHAR(50) NOT NULL DEFAULT '0,1,3,4,5,6'")
    if "closed_dates" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN closed_dates TEXT NOT NULL DEFAULT ''")
    if "sunday_like_dates" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN sunday_like_dates TEXT NOT NULL DEFAULT ''")
    if "min_cooking_staff" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN min_cooking_staff INTEGER DEFAULT 1")
    if "min_early_staff" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN min_early_staff INTEGER DEFAULT 1")
    if "min_late_staff" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN min_late_staff INTEGER DEFAULT 1")
    if "min_cooking_overlap" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN min_cooking_overlap INTEGER DEFAULT 2")
    if "breakfast_off_start" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN breakfast_off_start VARCHAR(10) NOT NULL DEFAULT ''")
    if "breakfast_off_end" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN breakfast_off_end VARCHAR(10) NOT NULL DEFAULT ''")
    if "am_preferred_gender" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN am_preferred_gender VARCHAR(10) DEFAULT ''")
    if "phone_duty_enabled" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN phone_duty_enabled BOOLEAN DEFAULT 0")
    if "phone_duty_max_consecutive" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN phone_duty_max_consecutive INTEGER DEFAULT 1")
    if "male_am_constraint_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN male_am_constraint_mode VARCHAR(10) DEFAULT 'hard'")
    # 依頼文35: 相談員ローテーション（counselor_desk_enabled / counselor_desk_count）は
    #   機能ごと削除。既存DBの当該カラムは未使用のまま残置（SQLiteのDROP COLUMN回避）。
    # 調理：新人×ベテランのペア成立回数の目標値（依頼文28）
    if "cooking_pair_target" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN cooking_pair_target INTEGER DEFAULT 0")
    # 相談員の介護業務参加モード（依頼文32・既定 off）
    if "counselor_care_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN counselor_care_mode VARCHAR(10) NOT NULL DEFAULT 'off'")
    # 依頼文40: 中介助/外介助の最低人数・連日回避モード・早遅連日回避モード
    if "min_bath_mid" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN min_bath_mid INTEGER DEFAULT 0")
    if "min_bath_out" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN min_bath_out INTEGER DEFAULT 0")
    if "bath_role_alt_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN bath_role_alt_mode VARCHAR(10) NOT NULL DEFAULT 'off'")
    if "early_late_alt_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN early_late_alt_mode VARCHAR(10) NOT NULL DEFAULT 'off'")
    # 遅番を中介助とするモード（off/soft/hard・既定hard）
    if "late_as_mid_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN late_as_mid_mode VARCHAR(10) NOT NULL DEFAULT 'hard'")
    # 公休日数の自動算出（法定労働時間ベース）
    if "auto_public_holidays" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN auto_public_holidays BOOLEAN NOT NULL DEFAULT 0")
    if "daily_work_hours" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN daily_work_hours REAL NOT NULL DEFAULT 8.0")
    # 依頼文41: 遅番×オンコール禁止モード・訪問回数の平等化モード
    if "late_oncall_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN late_oncall_mode VARCHAR(10) NOT NULL DEFAULT 'off'")
    if "visit_fairness_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN visit_fairness_mode VARCHAR(10) NOT NULL DEFAULT 'soft'")
    if "visit_fairness_max" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN visit_fairness_max INTEGER NOT NULL DEFAULT 1")
    if "nurse_early_late_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN nurse_early_late_mode VARCHAR(10) NOT NULL DEFAULT 'hard'")
    if "late_consecutive_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN late_consecutive_mode VARCHAR(10) NOT NULL DEFAULT 'soft'")
    if "late_fairness_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN late_fairness_mode VARCHAR(10) NOT NULL DEFAULT 'soft'")
    # 依頼文42-43: 早番の連日回避・早番/遅番/オンコール回数の平等化
    if "early_consecutive_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN early_consecutive_mode VARCHAR(10) NOT NULL DEFAULT 'soft'")
    if "early_fairness_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN early_fairness_mode VARCHAR(10) NOT NULL DEFAULT 'soft'")
    if "early_fairness_max" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN early_fairness_max INTEGER NOT NULL DEFAULT 1")
    if "late_fairness_max" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN late_fairness_max INTEGER NOT NULL DEFAULT 1")
    if "oncall_fairness_mode" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN oncall_fairness_mode VARCHAR(10) NOT NULL DEFAULT 'soft'")
    if "oncall_fairness_max" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN oncall_fairness_max INTEGER NOT NULL DEFAULT 1")
    if "auto_ph_include_holidays" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN auto_ph_include_holidays BOOLEAN NOT NULL DEFAULT 0")
    if "viewer_password_hash" not in columns:
        # 閲覧専用ページのパスワード（ハッシュ）
        cursor.execute(
            "ALTER TABLE shift_settings ADD COLUMN viewer_password_hash VARCHAR(255) NOT NULL DEFAULT ''"
        )
    if "office_password_hash" not in columns:
        # 事務用ページのパスワード（ハッシュ）
        cursor.execute(
            "ALTER TABLE shift_settings ADD COLUMN office_password_hash VARCHAR(255) NOT NULL DEFAULT ''"
        )
    if "exec_password_hash" not in columns:
        # 役員用ページのパスワード（ハッシュ）
        cursor.execute(
            "ALTER TABLE shift_settings ADD COLUMN exec_password_hash VARCHAR(255) NOT NULL DEFAULT ''"
        )
    if "shared_viewer_login_enabled" not in columns:
        # 共通の閲覧アカウント(staff)を使うか（既定ON＝従来どおり）
        cursor.execute(
            "ALTER TABLE shift_settings ADD COLUMN shared_viewer_login_enabled "
            "BOOLEAN NOT NULL DEFAULT 1"
        )
    if "oncall_requires_work" not in columns:
        # オンコールは出勤している職員にだけ割り当てる（既定ON）
        cursor.execute(
            "ALTER TABLE shift_settings ADD COLUMN oncall_requires_work BOOLEAN NOT NULL DEFAULT 1"
        )
    if "care_min_by_weekday" not in columns:
        # 曜日ごとの介護配置人数（最低/最大）。空=未設定（従来動作）
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN care_min_by_weekday VARCHAR(50) NOT NULL DEFAULT ''")
    if "care_max_by_weekday" not in columns:
        cursor.execute("ALTER TABLE shift_settings ADD COLUMN care_max_by_weekday VARCHAR(50) NOT NULL DEFAULT ''")

    # GeneratedShift テーブル
    columns = [row[1] for row in cursor.execute("PRAGMA table_info(generated_shift)").fetchall()]
    if "shift_pattern_code" not in columns:
        cursor.execute("ALTER TABLE generated_shift ADD COLUMN shift_pattern_code VARCHAR(30)")
    if "is_phone_duty" not in columns:
        cursor.execute("ALTER TABLE generated_shift ADD COLUMN is_phone_duty BOOLEAN DEFAULT 0")
    if "counselor_desk_slots" not in columns:
        cursor.execute("ALTER TABLE generated_shift ADD COLUMN counselor_desk_slots TEXT")
    if "visit_slot" not in columns:
        # 訪問へ出る時間帯（am/pm）。シフト本体とは別に持つ
        cursor.execute("ALTER TABLE generated_shift ADD COLUMN visit_slot VARCHAR(5)")
    if "break_start" not in columns:
        cursor.execute("ALTER TABLE generated_shift ADD COLUMN break_start VARCHAR(5)")
    if "bath_role" not in columns:
        cursor.execute("ALTER TABLE generated_shift ADD COLUMN bath_role VARCHAR(5)")
    if "meal_assist" not in columns:
        cursor.execute("ALTER TABLE generated_shift ADD COLUMN meal_assist VARCHAR(20)")
    if "break_manual" not in columns:
        cursor.execute("ALTER TABLE generated_shift ADD COLUMN break_manual BOOLEAN DEFAULT 0")

    # ShiftPattern テーブル — 新カラム追加
    tables = [row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    if "shift_pattern" in tables:
        columns = [row[1] for row in cursor.execute("PRAGMA table_info(shift_pattern)").fetchall()]
        if "period" not in columns:
            cursor.execute("ALTER TABLE shift_pattern ADD COLUMN period VARCHAR(10) DEFAULT 'full'")
        if "covers_am" not in columns:
            cursor.execute("ALTER TABLE shift_pattern ADD COLUMN covers_am BOOLEAN DEFAULT 1")
        if "covers_pm" not in columns:
            cursor.execute("ALTER TABLE shift_pattern ADD COLUMN covers_pm BOOLEAN DEFAULT 1")
        if "counts_as_cooking" not in columns:
            # 調理の充足人数（時間帯カバレッジ）に数えるか。既定は数える。
            cursor.execute(
                "ALTER TABLE shift_pattern ADD COLUMN counts_as_cooking BOOLEAN DEFAULT 1"
            )
            # 「事務」を含む調理種類は初期値を「数えない」にする（例: ⑤9-15 事務）。
            #   調理シフト表には載るが調理はしないため、昼夜の充足に数えると
            #   実際は調理0人の日を「足りている」と誤判定する。
            cursor.execute(
                "UPDATE shift_pattern SET counts_as_cooking=0 "
                "WHERE staff_group='cooking' AND label LIKE '%事務%'"
            )
        # ※ 調理シフト種類（9:00-16:00 / 6:00-12:00 / 13:00-19:00 / 6:30-14:30）は
        #   _sync_cooking_patterns() で保証する。ここで cooking_6 のような固定コードで
        #   作ると、新規DBで別の種類が同じ番号を先に取っていたときに
        #   「もう有るから」と判定してしまい、必要な種類が入らない
        #   （ユーザー指摘 2026-08:「調理のシフト 9時から16時 項目追加」の原因）。

    # 池田さん向け組み合わせ（6-12＋12-19 / 6-13＋13-19）を保証。無ければ追加。
    #   種類のコード番号は環境によってずれるので、必ず時間帯から引く。
    if "cooking_combo_rule" in tables and "shift_pattern" in tables:
        def _cook_code(_st, _et):
            cursor.execute(
                "SELECT code FROM shift_pattern WHERE staff_group='cooking' "
                "AND start_time=? AND end_time=? ORDER BY display_order LIMIT 1",
                (_st, _et),
            )
            row = cursor.fetchone()
            return row[0] if row else None

        for _name, _times in (
            ("池田朝(6-12)+夜(12-19)", (("06:00", "12:00"), ("12:00", "19:00"))),
            ("朝(6-13)+池田夜(13-19)", (("06:00", "13:00"), ("13:00", "19:00"))),
        ):
            _codes = [_cook_code(_st, _et) for _st, _et in _times]
            if any(c is None for c in _codes):
                continue      # 種類がまだ揃っていない（次回起動で入る）
            _pats = json.dumps(_codes)
            cursor.execute(
                "SELECT COUNT(*) FROM cooking_combo_rule WHERE allowed_patterns_json=?",
                (_pats,),
            )
            if cursor.fetchone()[0] == 0:
                cursor.execute(
                    "INSERT INTO cooking_combo_rule (name, allowed_patterns_json, is_active) "
                    "VALUES (?,?,1)",
                    (_name, _pats),
                )

    # GeneratedShift: day_am → day_pattern3, day_pm → day_pattern4 リネーム
    if "generated_shift" in tables:
        cursor.execute("UPDATE generated_shift SET assignment = 'day_pattern3' WHERE assignment = 'day_am'")
        cursor.execute("UPDATE generated_shift SET assignment = 'day_pattern4' WHERE assignment = 'day_pm'")
        cursor.execute("UPDATE generated_shift SET assignment = 'day_p3_visit_pm' WHERE assignment = 'day_am_visit_pm'")
        cursor.execute("UPDATE generated_shift SET assignment = 'visit_am_day_p4' WHERE assignment = 'visit_am_day_pm'")

    # NOTE: 看護師/PT制約・電話当番設定はユーザーがUIから変更可能。
    # 起動時に強制上書きしない（設定変更が再起動で元に戻るバグを防止）。

    # CRIT-4: min_staff_at_9 / min_staff_at_15 カラム追加
    if "shift_settings" in tables:
        columns = [row[1] for row in cursor.execute("PRAGMA table_info(shift_settings)").fetchall()]
        if "min_staff_at_9" not in columns:
            cursor.execute("ALTER TABLE shift_settings ADD COLUMN min_staff_at_9 INTEGER DEFAULT 4")
        if "min_staff_at_15" not in columns:
            cursor.execute("ALTER TABLE shift_settings ADD COLUMN min_staff_at_15 INTEGER DEFAULT 4")
        if "max_day_service" not in columns:
            cursor.execute("ALTER TABLE shift_settings ADD COLUMN max_day_service INTEGER DEFAULT 0")

    # Staff: Googleカレンダーの限定公開URL（ユーザー依頼 2026-08）
    columns = [row[1] for row in cursor.execute("PRAGMA table_info(staff)").fetchall()]
    if columns and "google_ics_url" not in columns:
        cursor.execute(
            "ALTER TABLE staff ADD COLUMN google_ics_url VARCHAR(500) NOT NULL DEFAULT ''"
        )
    # Staff: 看護師でも介護人数に数えるか（ユーザー依頼 2026-11）
    if columns and "count_as_care" not in columns:
        cursor.execute(
            "ALTER TABLE staff ADD COLUMN count_as_care BOOLEAN NOT NULL DEFAULT 0"
        )
    # Staff: アロハハウスアプリ（カイポケ同期）の予定を取り込むか（ユーザー依頼 2026-10）
    if columns and "kiroku_import" not in columns:
        cursor.execute(
            "ALTER TABLE staff ADD COLUMN kiroku_import BOOLEAN NOT NULL DEFAULT 0"
        )
    # ShiftSettings: アロハハウスアプリの接続先と合言葉
    columns = [
        row[1] for row in cursor.execute("PRAGMA table_info(shift_settings)").fetchall()
    ]
    if columns and "kiroku_gas_url" not in columns:
        cursor.execute(
            "ALTER TABLE shift_settings ADD COLUMN kiroku_gas_url VARCHAR(500) NOT NULL DEFAULT ''"
        )
    if columns and "kiroku_gas_token" not in columns:
        cursor.execute(
            "ALTER TABLE shift_settings ADD COLUMN kiroku_gas_token VARCHAR(200) NOT NULL DEFAULT ''"
        )

    # StaffPlan: 手入力かGoogleカレンダー取り込みかの区別（既存の行はすべて手入力）
    tables = {
        row[0] for row in cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "staff_plan" in tables:
        columns = [
            row[1] for row in cursor.execute("PRAGMA table_info(staff_plan)").fetchall()
        ]
        if "source" not in columns:
            cursor.execute(
                "ALTER TABLE staff_plan ADD COLUMN source VARCHAR(10) "
                "NOT NULL DEFAULT 'manual'"
            )
        if "external_uid" not in columns:
            cursor.execute(
                "ALTER TABLE staff_plan ADD COLUMN external_uid VARCHAR(200) "
                "NOT NULL DEFAULT ''"
            )

    # 希望（休み希望・出勤可能日）に「いつ・誰が入れたか」を持たせる。
    #   ユーザー依頼 2026-09:「登録したら登録日時も出るように」。
    #   以前から入っている行は created_at が空のまま（画面では「—」と出す）。
    for _table in ("day_off_request", "staff_workable_date"):
        if _table not in tables:
            continue
        columns = [
            row[1] for row in cursor.execute(
                "PRAGMA table_info({})".format(_table)).fetchall()
        ]
        if "created_at" not in columns:
            cursor.execute(
                "ALTER TABLE {} ADD COLUMN created_at DATETIME".format(_table))
        if "created_by" not in columns:
            cursor.execute(
                "ALTER TABLE {} ADD COLUMN created_by VARCHAR(10) "
                "NOT NULL DEFAULT 'admin'".format(_table)
            )

    # WorkTimeSlot テーブル — 中抜け勤務（2つめの時間帯）と休憩を後から足した
    if "work_time_slot" in [
        row[0] for row in cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    ]:
        columns = [
            row[1] for row in cursor.execute(
                "PRAGMA table_info(work_time_slot)").fetchall()
        ]
        if "start_time2" not in columns:
            cursor.execute("ALTER TABLE work_time_slot ADD COLUMN start_time2 VARCHAR(5)")
        if "end_time2" not in columns:
            cursor.execute("ALTER TABLE work_time_slot ADD COLUMN end_time2 VARCHAR(5)")
        if "break_minutes" not in columns:
            cursor.execute(
                "ALTER TABLE work_time_slot ADD COLUMN break_minutes INTEGER "
                "NOT NULL DEFAULT 0"
            )

    conn.commit()
    conn.close()


def _merge_qualification_records(source: Qualification, target: Qualification) -> None:
    """重複した資格レコードをtargetへ統合する。"""
    if source.id == target.id:
        return

    target_staff_ids = {
        row.staff_id
        for row in StaffQualification.query.filter_by(qualification_id=target.id).all()
    }
    for row in StaffQualification.query.filter_by(qualification_id=source.id).all():
        if row.staff_id in target_staff_ids:
            db.session.delete(row)
            continue
        row.qualification_id = target.id
        target_staff_ids.add(row.staff_id)

    for rule in PlacementRule.query.all():
        qual_ids = json.loads(rule.target_qualification_ids_json or "[]")
        replaced_ids = []
        for qual_id in qual_ids:
            resolved_id = target.id if qual_id == source.id else qual_id
            if resolved_id not in replaced_ids:
                replaced_ids.append(resolved_id)
        if replaced_ids != qual_ids:
            rule.target_qualification_ids_json = json.dumps(replaced_ids)

    db.session.delete(source)


def _normalize_qualifications() -> None:
    """旧DBの生活相談員マスタを現行の相談員マスタへ寄せる。"""
    qualifications = Qualification.query.order_by(Qualification.id).all()
    counselor_candidates = [
        q for q in qualifications
        if q.code in _COUNSELOR_QUALIFICATION_CODES
        or q.name in _COUNSELOR_QUALIFICATION_NAMES
    ]

    if not counselor_candidates:
        return

    primary = next(
        (q for q in counselor_candidates if q.code == "counselor"),
        counselor_candidates[0],
    )
    primary.code = "counselor"
    primary.name = "相談員"
    primary.display_order = 1

    for candidate in counselor_candidates:
        if candidate.id != primary.id:
            _merge_qualification_records(candidate, primary)


def _build_staff_qualification_maps() -> tuple[dict[int, list[int]], dict[int, list[str]], dict[int, list[str]]]:
    """職員ごとの資格ID・名称・コード一覧をまとめて返す。"""
    qualification_name_map = {q.id: q.name for q in Qualification.query.all()}
    qualification_code_map = {q.id: q.code for q in Qualification.query.all()}

    staff_qual_ids: dict[int, list[int]] = {}
    staff_qual_names: dict[int, list[str]] = {}
    staff_qual_codes: dict[int, list[str]] = {}
    for sq in StaffQualification.query.order_by(StaffQualification.id).all():
        staff_qual_ids.setdefault(sq.staff_id, []).append(sq.qualification_id)

        qual_name = qualification_name_map.get(sq.qualification_id)
        if qual_name:
            staff_qual_names.setdefault(sq.staff_id, []).append(qual_name)

        qual_code = qualification_code_map.get(sq.qualification_id)
        if qual_code:
            staff_qual_codes.setdefault(sq.staff_id, []).append(qual_code)

    return staff_qual_ids, staff_qual_names, staff_qual_codes


# ---------------------------------------------------------------------------
# ShiftPattern 初期データ投入
# ---------------------------------------------------------------------------
_INITIAL_PATTERNS = [
    {"code": "care_1", "staff_group": "care", "label": "① 8:30-17:30",
     "start_time": "08:30", "end_time": "17:30", "has_break": False, "break_minutes": 0,
     "display_order": 1, "period": "full", "covers_am": True, "covers_pm": True},
    {"code": "care_2", "staff_group": "care", "label": "② 9:00-16:00",
     "start_time": "09:00", "end_time": "16:00", "has_break": False, "break_minutes": 0,
     "display_order": 2, "period": "full", "covers_am": True, "covers_pm": True},
    {"code": "care_3", "staff_group": "care", "label": "③ 8:30-12:30",
     "start_time": "08:30", "end_time": "12:30", "has_break": False, "break_minutes": 0,
     "display_order": 3, "period": "am", "covers_am": True, "covers_pm": False},
    {"code": "care_4", "staff_group": "care", "label": "④ 13:30-17:30",
     "start_time": "13:30", "end_time": "17:30", "has_break": False, "break_minutes": 0,
     "display_order": 4, "period": "pm", "covers_am": False, "covers_pm": True},
    {"code": "care_5", "staff_group": "care", "label": "⑤ 早番 7:30-16:30",
     "start_time": "07:30", "end_time": "16:30", "has_break": False, "break_minutes": 0,
     "display_order": 10, "period": "full", "covers_am": True, "covers_pm": True},
    {"code": "care_6", "staff_group": "care", "label": "⑥ 遅番 9:30-18:30",
     "start_time": "09:30", "end_time": "18:30", "has_break": False, "break_minutes": 0,
     "display_order": 11, "period": "full", "covers_am": True, "covers_pm": True},
    # ユーザー依頼 2026-08:「13:30-17:30 はそのままで 12:30-16:30 を看護・介護へ追加」。
    #   ④(13:30-17:30) を1時間前倒しした午後半日枠。看護も介護も staff_group="care"
    #   なので、この1件で両方の「許可シフトパターン」欄に出る。
    {"code": "care_7", "staff_group": "care", "label": "⑦ 12:30-16:30",
     "start_time": "12:30", "end_time": "16:30", "has_break": False, "break_minutes": 0,
     "display_order": 12, "period": "pm", "covers_am": False, "covers_pm": True},
    {"code": "cooking_1", "staff_group": "cooking", "label": "(1) 6:00-8:00",
     "start_time": "06:00", "end_time": "08:00", "has_break": False, "break_minutes": 0,
     "display_order": 5, "period": "full", "covers_am": True, "covers_pm": False},
    {"code": "cooking_2", "staff_group": "cooking", "label": "(2) 8:00-13:00",
     "start_time": "08:00", "end_time": "13:00", "has_break": False, "break_minutes": 0,
     "display_order": 6, "period": "full", "covers_am": True, "covers_pm": True},
    {"code": "cooking_3", "staff_group": "cooking", "label": "(3) 12:00-19:00",
     "start_time": "12:00", "end_time": "19:00", "has_break": False, "break_minutes": 0,
     "display_order": 7, "period": "full", "covers_am": False, "covers_pm": True},
    {"code": "cooking_4", "staff_group": "cooking", "label": "(4) 6:00-13:00",
     "start_time": "06:00", "end_time": "13:00", "has_break": False, "break_minutes": 0,
     "display_order": 8, "period": "full", "covers_am": True, "covers_pm": True},
    {"code": "cooking_5", "staff_group": "cooking", "label": "(5) 9:00-15:00",
     "start_time": "09:00", "end_time": "15:00", "has_break": False, "break_minutes": 0,
     "display_order": 9, "period": "full", "covers_am": True, "covers_pm": True},
]

# ---------------------------------------------------------------------------
# Qualification 初期データ
# ---------------------------------------------------------------------------
_INITIAL_QUALIFICATIONS = [
    {"code": "counselor", "name": "相談員", "display_order": 1},
    {"code": "nurse", "name": "看護師", "display_order": 2},
    {"code": "pt", "name": "PT", "display_order": 3},
    {"code": "care_worker", "name": "介護福祉士", "display_order": 4},
    {"code": "beginner", "name": "初任者研修", "display_order": 5},
    {"code": "chef", "name": "調理師", "display_order": 6},
    {"code": "practitioner_training", "name": "実務者研修", "display_order": 7},
    {"code": "service_manager", "name": "サ責", "display_order": 8},
    {"code": "service_manager_assist", "name": "サ責補佐", "display_order": 9},
]

# ---------------------------------------------------------------------------
# PlacementRule 初期データ
# ---------------------------------------------------------------------------
_INITIAL_PLACEMENT_RULES = [
    {
        "name": "相談員 午前1名以上",
        "rule_type": "qualification_min",
        "target_qualification_ids_json": "[]",  # 初期化後にID設定
        "target_gender": "",
        "period": "am",
        "min_count": 1,
        "is_hard": True,
        "penalty_weight": 100,
        "_qual_code": "counselor",
    },
    {
        "name": "相談員 午後1名以上",
        "rule_type": "qualification_min",
        "target_qualification_ids_json": "[]",
        "target_gender": "",
        "period": "pm",
        "min_count": 1,
        "is_hard": True,
        "penalty_weight": 100,
        "_qual_code": "counselor",
    },
    # 依頼文18-A: 「看護師/PT 9-16時 1名以上」ルールは廃止。
    #   看護師の配置条件は solver 内の「その日の看護師勤務 合計2時間以上」に統一。
    {
        "name": "男性 午前1名以上",
        "rule_type": "gender_min",
        "target_qualification_ids_json": "[]",
        "target_gender": "male",
        "period": "am",
        "min_count": 1,
        "is_hard": True,
        "penalty_weight": 100,
    },
]


# ---------------------------------------------------------------------------
# CookingComboRule 初期データ
# ---------------------------------------------------------------------------
# 調理の1日の組み合わせ（次の4通りのいずれか）
#   ・①②③⑤  ・①②③  ・④③⑤  ・④③
#   （③12-19は毎日必須。朝は「①+②」か「④」。⑤9-15は任意で追加）
_COOKING_COMBOS = [
    ["cooking_1", "cooking_2", "cooking_3", "cooking_5"],  # ①②③⑤
    ["cooking_1", "cooking_2", "cooking_3"],              # ①②③
    ["cooking_4", "cooking_3", "cooking_5"],                   # ④③⑤
    ["cooking_4", "cooking_3"],                               # ④③
]

_INITIAL_COOKING_COMBO = {
    "name": "調理の日単位組み合わせ",
    "allowed_patterns_json": json.dumps(_COOKING_COMBOS),
    "is_active": True,
}


# ---------------------------------------------------------------------------
# 調理シフトパターンの整合（既存DBにも変更1〜3を反映・冪等）
# ---------------------------------------------------------------------------
# 旧調理コード → 新コード（依頼文21: cooking_* に統一）
_COOK_CODE_MIGRATE = {
    "cook_early": "cooking_1",
    "cook_morning": "cooking_2",
    "cook_late": "cooking_3",
    "cook_long": "cooking_4",
    "cook_mid": "cooking_5",
}
# 既存4組み合わせの内容→名前（A=①②③ / B=④③ / C=①②③⑤ / D=④③⑤）
_COMBO_NAME_BY_CONTENT = {
    frozenset(["cooking_1", "cooking_2", "cooking_3"]): "A",
    frozenset(["cooking_4", "cooking_3"]): "B",
    frozenset(["cooking_1", "cooking_2", "cooking_3", "cooking_5"]): "C",
    frozenset(["cooking_4", "cooking_3", "cooking_5"]): "D",
}


def _sync_cooking_patterns():
    """調理マスタの整合・移行（起動ごとに冪等実行）。依頼文21対応。
    - 調理5種類(ShiftPattern cooking_1〜5)が無ければ既定で作成（既存は上書きしない＝編集を尊重）。
    - 旧コード cook_*→cooking_* を GeneratedShift・CookingComboRule に移行。
    - 組み合わせを「1組=1行（name=A/B/C/D…＋種類コードのフラットリスト）」へ正規化。
    """
    changed = False

    # 調理5種類: 無ければ作成（既存は上書きしない）
    cook_defs = {
        "cooking_1": ("① 6:00-8:00", "06:00", "08:00", 5),
        "cooking_2": ("② 8:00-13:00", "08:00", "13:00", 6),
        "cooking_3": ("③ 12:00-19:00", "12:00", "19:00", 7),
        "cooking_4": ("④ 6:00-13:00", "06:00", "13:00", 8),
        "cooking_5": ("⑤ 9:00-15:00", "09:00", "15:00", 9),
    }
    for code, (label, start, end, order) in cook_defs.items():
        if ShiftPattern.query.filter_by(code=code).first() is None:
            db.session.add(ShiftPattern(
                code=code, staff_group="cooking", label=label,
                start_time=start, end_time=end, has_break=False, break_minutes=0,
                display_order=order, period="full", covers_am=True, covers_pm=True,
            ))
            changed = True

    # 朝食あり日の1人勤務用 6:30-14:30 を保証（旧 7:00-15:00 から時刻のみ変更）。
    #   solver は「朝食あり日=6:30-14:30 / 朝食なし日=9-16」で1人編成を切り替えるため、
    #   これがマスタに無いと朝食あり日はフォールバック不成立＝その日の調理が
    #   全員off（未配置）になる。時刻で判定するので手動追加済みなら重複しない。
    #   既に 7:00-15:00 で登録済みなら、その行の時刻を 6:30-14:30 へ寄せる
    #   （職員の許可シフトのチェックを付け直さずに済ませるため、行は作り直さない）。
    for _p in ShiftPattern.query.filter_by(
        staff_group="cooking", start_time="07:00", end_time="15:00"
    ).all():
        _p.start_time, _p.end_time = "06:30", "14:30"
        if "7:00-15:00" in (_p.label or ""):
            _p.label = _p.label.replace("7:00-15:00", "6:30-14:30")
        changed = True

    def _ensure_cook_pattern(start, end):
        """その時間帯の調理シフト種類が無ければ足す（あれば何もしない）。

        時刻で判定するので、画面から手で追加済みなら重複しない。
        番号は既存の cooking_N の続きにする（表示名も同じ番号にそろえる）。
        """
        if ShiftPattern.query.filter_by(
            staff_group="cooking", start_time=start, end_time=end
        ).first() is not None:
            return False
        max_n, max_order = 0, 0
        for p in ShiftPattern.query.filter_by(staff_group="cooking").all():
            m = re.match(r"^cooking_(\d+)$", p.code or "")
            if m:
                max_n = max(max_n, int(m.group(1)))
            max_order = max(max_order, p.display_order or 0)
        n = max_n + 1
        db.session.add(ShiftPattern(
            code="cooking_{}".format(n), staff_group="cooking",
            label="({}) {}-{}".format(n, start.lstrip("0"), end.lstrip("0")),
            start_time=start, end_time=end,
            has_break=False, break_minutes=0, display_order=max_order + 1,
            period="full", covers_am=True, covers_pm=True,
        ))
        db.session.flush()      # 続けて呼ぶときに番号を重複させない
        return True

    # 朝食あり日の1人勤務 6:30-14:30、朝食なし日の1人勤務 9:00-16:00、
    #   池田さん向けの 6:00-12:00 / 13:00-19:00。
    #   9:00-16:00 と 9:00-19:00 はユーザー依頼 2026-08:
    #   「調理のシフト 9時から16時 項目追加」「調理9時から19時も追加」。
    #   7:00-13:00 はユーザー依頼 2026-09:「調理7:00-13:00のシフト作成」。
    #   07:00-12:00 / 07:00-14:30 / 07:00-08:00 はユーザー依頼 2026-11-24:
    #   「調理は朝開始は全員7時から」（6時台開始の結果を7時開始へ読み替える先）。
    for _st, _et in (("06:30", "14:30"), ("09:00", "16:00"),
                     ("06:00", "12:00"), ("13:00", "19:00"),
                     ("09:00", "19:00"), ("07:00", "13:00"),
                     ("07:00", "12:00"), ("07:00", "14:30"), ("07:00", "08:00")):
        if _ensure_cook_pattern(_st, _et):
            changed = True

    # GeneratedShift の旧調理コードを移行
    for old, new in _COOK_CODE_MIGRATE.items():
        n = GeneratedShift.query.filter_by(assignment=old).update(
            {"assignment": new}, synchronize_session=False
        )
        if n:
            changed = True

    # 依頼文22: StaffAllowedPattern（許可シフトパターン）の旧調理コードを移行。
    #   これを変換し損ねると、調理スタッフの許可集合が現行 cooking_* と一致せず
    #   全パターン除外＝「割り当て可能パターンなし」で全日未配置になる。
    for r in StaffAllowedPattern.query.filter(
        StaffAllowedPattern.assignment_code.in_(list(_COOK_CODE_MIGRATE.keys()))
    ).all():
        new_code = _COOK_CODE_MIGRATE[r.assignment_code]
        dup = StaffAllowedPattern.query.filter_by(
            staff_id=r.staff_id, assignment_code=new_code
        ).first()
        if dup:
            db.session.delete(r)  # 既に新コードがあれば重複削除
        else:
            r.assignment_code = new_code
        changed = True

    # CookingComboRule を 1組=1行 へ正規化（旧コード移行込み）
    rules = CookingComboRule.query.order_by(CookingComboRule.id).all()
    combos = []  # 各要素 = 種類コードのフラットリスト
    for r in rules:
        try:
            pats = json.loads(r.allowed_patterns_json or "[]")
        except (ValueError, TypeError):
            pats = []
        # 旧形式(1行に複数組=リストのリスト) と 新形式(1行1組=フラットリスト) の両対応
        groups = pats if (pats and all(isinstance(p, list) for p in pats)) else ([pats] if pats else [])
        for g in groups:
            migrated = [_COOK_CODE_MIGRATE.get(c, c) for c in g if isinstance(c, str)]
            if migrated and migrated not in combos:
                combos.append(migrated)

    # 望ましい状態（1組=1行・cooking_*）と現状が一致していれば触らない（冪等）
    desired_rows = []
    used = set()
    for combo in combos:
        name = _COMBO_NAME_BY_CONTENT.get(frozenset(combo))
        if not name:
            for i in range(26):
                cand = chr(ord("A") + i)
                if cand not in used and cand not in _COMBO_NAME_BY_CONTENT.values():
                    name = cand
                    break
            name = name or f"組{len(desired_rows)+1}"
        used.add(name)
        desired_rows.append((name, combo))

    current_ok = (
        len(rules) == len(desired_rows)
        and all(
            (json.loads(r.allowed_patterns_json or "[]") == combo)
            for r, (name, combo) in zip(rules, desired_rows)
        )
    )
    if not current_ok and desired_rows:
        for r in rules:
            db.session.delete(r)
        db.session.flush()
        for name, combo in desired_rows:
            db.session.add(CookingComboRule(
                name=name, allowed_patterns_json=json.dumps(combo), is_active=True,
            ))
        changed = True

    if changed:
        db.session.commit()


# ---------------------------------------------------------------------------
# ログイン（管理者・サ責）
# ---------------------------------------------------------------------------
def _load_users():
    """ログインアカウントを構築する。
    パスワードは環境変数（Renderのシークレット等）から読み込み、
    平文では保存せずハッシュ化して保持する。
      - SHIFT_ADMIN_PASSWORD  … 管理者のパスワード
      - SHIFT_SASEKI_PASSWORD … サ責のパスワード
      - SHIFT_YAKUIN_PASSWORD … 役員のパスワード（権限は管理者と同等＝全機能）
      - SHIFT_STAFF_PASSWORD  … 閲覧専用のパスワード（職員がシフトを見るだけ）
    未設定の場合はローカル開発用に admin/saseki/yakuin/staff を仮設定
    （要・本番では必ず環境変数を設定）。
    戻り値: {username: {"hash": ..., "role": 表示名}}
    """
    admin_pw = os.environ.get("SHIFT_ADMIN_PASSWORD", "").strip()
    saseki_pw = os.environ.get("SHIFT_SASEKI_PASSWORD", "").strip()
    yakuin_pw = os.environ.get("SHIFT_YAKUIN_PASSWORD", "").strip()
    staff_pw = os.environ.get("SHIFT_STAFF_PASSWORD", "").strip()
    dev_default = not admin_pw and not saseki_pw and not yakuin_pw
    if dev_default:
        # ローカル開発フォールバック（本番では環境変数を必ず設定すること）
        admin_pw = "admin"
        saseki_pw = "saseki"
        yakuin_pw = "yakuin"
    if not staff_pw and dev_default:
        staff_pw = "staff"
    users = {}
    if admin_pw:
        users["admin"] = {"hash": generate_password_hash(admin_pw), "role": "管理者"}
    if saseki_pw:
        users["saseki"] = {"hash": generate_password_hash(saseki_pw), "role": "サ責"}
    if yakuin_pw:
        # 役員は管理者と同じ権限（ログイン済みなら全機能アクセス可）
        users["yakuin"] = {"hash": generate_password_hash(yakuin_pw), "role": "役員"}
    if staff_pw:
        # 閲覧専用（できるのはシフトを見ることだけ。生成・編集・設定は不可）
        users["staff"] = {"hash": generate_password_hash(staff_pw), "role": VIEWER_ROLE}
    return users, dev_default


# 閲覧専用ロール（このロールは下のエンドポイントだけアクセスできる）
VIEWER_ROLE = "閲覧"
VIEWER_USERNAME = "staff"
# 役員ロール（閲覧＋役員自身の予定の入力だけできる）
EXEC_VIEW_ROLE = "役員閲覧"
EXEC_USERNAME = "yakuin"
# 事務ロール（閲覧＋事務職員自身の予定の入力だけできる）
OFFICE_VIEW_ROLE = "事務閲覧"
OFFICE_USERNAME = "jimu"
# ロール → そのアカウントが予定を入れられる区分
_PLAN_EDIT_ROLES = {
    EXEC_VIEW_ROLE: ("executive",),
    OFFICE_VIEW_ROLE: ("office",),
}
_VIEWER_ENDPOINTS = {
    "view_shift",           # 閲覧専用ページ
    "api_shifts_get",       # 月のシフト取得（読み取り）
    "api_shifts_available", # シフトのある年月（読み取り）
    "logout",
    "login",
    "static",
}

# 役員・事務ロールは閲覧に加えて「自分たちの予定」の保存だけできる
_EXEC_ENDPOINTS = _VIEWER_ENDPOINTS | {
    "api_shift_cells_update", "api_staff_plans_update", "api_staff_plans_get",
    "api_staff_plans_google_import", "api_staff_plans_google_import_all",
}
# 職員ごとのアカウント（閲覧ロール）でも、自分の予定だけは入れられる。
#   実際に誰のどの内容を変えられるかは各APIの中でもう一度確かめる。
_OWN_PLAN_ENDPOINTS = {
    "api_staff_plans_update", "api_staff_plans_get", "api_shift_cells_update",
    "api_staff_plans_google_import", "api_staff_plans_google_import_all",
}


def _plan_editable_staff_ids():
    """このアカウントが予定を入れてよい職員のID集合。None なら全員。

    - 管理者／サ責／役員の本アカウント … 全員（None）
    - 役員(yakuin)・事務(jimu)の共通アカウント … その区分の職員
    - 職員ごとのアカウント … 本人だけ
    - 共通の閲覧アカウント(staff) … 誰の予定も入れられない

    ユーザー指摘 2026-08:「池田友子・池田和男・小倉シモネの個人のアカウントで
    スケジュールがブランクで入力できません」。個人アカウントは閲覧ロールなので、
    以前は自分の予定すら入れられなかった。
    """
    role = session.get("role")
    cats = _PLAN_EDIT_ROLES.get(role)
    if cats:
        return {
            st.id for st in Staff.query.all()
            if (getattr(st, "job_category", "") or "") in cats
        }
    if role == VIEWER_ROLE:
        sid = session.get("staff_id")
        return {int(sid)} if sid else set()
    return None


# -----------------------------------------------------------------------
# 希望（休み希望・出勤可能日）の提出
#   ユーザー依頼 2026-09:「シフト個人のIDから 出勤不可の日、または出勤可能な日
#   登録出来るようにして シフト作成へ連動したい。登録したら登録日時も出るように。
#   締め切り設定できるようにしたい」
#
#   入れ先は管理側の画面と同じ DayOffRequest / StaffWorkableDate なので、
#   職員が出した希望はそのままシフト自動作成に効く（別テーブルを作らない）。
#   出し方は管理画面と同じ3通り:
#     ① 休み希望              … DayOffRequest
#     ② 出勤可能日（限定）    … StaffWorkableDate + workable_dates_mode="only"
#     ③ 出勤可能日（追加・振替）… StaffWorkableDate + workable_dates_mode="extra"
# -----------------------------------------------------------------------
# 職員本人のアカウントだけが呼べるAPI（中身の staff_id は必ずセッションから取る）
_OWN_REQUEST_ENDPOINTS = {
    "api_my_requests_get", "api_my_requests_update", "api_my_requests_mode",
    "api_my_requests_submit",
}


def _my_staff_id():
    """職員ごとのアカウントでログイン中なら、その職員ID。それ以外は None。"""
    if session.get("role") != VIEWER_ROLE:
        return None
    sid = session.get("staff_id")
    return int(sid) if sid else None


def _request_deadline_at(year, month):
    """その月の希望提出の締め切り日時。設定が無ければ None（＝締め切り無し）。"""
    row = RequestDeadline.query.filter_by(year=year, month=month).first()
    return row.deadline_at if row else None


def _requests_closed(year, month):
    """その月の希望提出が締め切り済みか。

    締め切り後に止めるのは職員本人の画面だけ。管理側は今まで通りいつでも入れられる。
    """
    deadline = _request_deadline_at(year, month)
    return bool(deadline) and _now_jst() > deadline


def _submission_row(staff_id, year, month, create=False):
    """その職員・その月の提出記録。無ければ None（create=True なら作る）。"""
    row = RequestSubmission.query.filter_by(
        staff_id=staff_id, year=year, month=month).first()
    if row is None and create:
        row = RequestSubmission(staff_id=staff_id, year=year, month=month)
        db.session.add(row)
        db.session.flush()
    return row


def _mark_requests_changed(staff_id, year, month):
    """希望を足した／消したことを記録する（提出後に変えたら出し直してもらう）。

    消したときも拾えるよう、件数ではなく「最後に触った日時」で持つ。
    """
    row = _submission_row(staff_id, year, month, create=True)
    row.changed_at = _now_jst()


# ログイン不要でアクセスできるエンドポイント
# kiroku_day_shifts はアロハハウスアプリの合言葉で読む（読み取り専用・ログイン不要）2026-12
_PUBLIC_ENDPOINTS = {"login", "static", "api_kiroku_day_shifts"}

# 駐車場割り当て（依頼文24）で「出勤」とみなさない assignment
_PARKING_OFF_TOKENS = {"", "off", "cook_off"}


def _save_parking_assignments(generation_id, year, month, shifts_data):
    """生成後の駐車枠割り当てを計算して DB に保存する（commit は呼び出し側）。
    シフト生成(solver)には一切干渉しない、純粋な後処理。
    """
    slot_numbers = [
        s.slot_number
        for s in ParkingSlot.query.order_by(ParkingSlot.display_order, ParkingSlot.id).all()
    ]
    car_staff_rows = Staff.query.filter_by(car_commute=True).all()
    if not car_staff_rows:
        return  # 車通勤者がいなければ何もしない
    car_ids = {s.id for s in car_staff_rows}
    car_staff = [{"id": s.id, "parking_slot": s.parking_slot or ""} for s in car_staff_rows]

    # その日に出勤する車通勤者の集合を作る
    working_by_date = {}
    for item in shifts_data:
        sid = item["staff_id"]
        if sid not in car_ids:
            continue
        if (item.get("assignment") or "") in _PARKING_OFF_TOKENS:
            continue
        d = item["date"]
        d_iso = d if isinstance(d, str) else d.isoformat()
        working_by_date.setdefault(d_iso, set()).add(sid)

    if not slot_numbers and not working_by_date:
        return

    month_dates = [
        date(year, month, d) for d in range(1, calendar.monthrange(year, month)[1] + 1)
    ]
    assignment = assign_parking(month_dates, working_by_date, car_staff, slot_numbers)

    for d_iso, per_staff in assignment.items():
        d_obj = datetime.strptime(d_iso, "%Y-%m-%d").date()
        for sid, label in per_staff.items():
            db.session.add(ParkingAssignment(
                generation_id=generation_id,
                date=d_obj,
                staff_id=sid,
                label=label,
            ))


# ---------------------------------------------------------------------------
# アプリケーションファクトリ
# ---------------------------------------------------------------------------
def create_app():
    """Flask アプリケーションを生成して返す"""
    app = Flask(__name__)
    app.config.from_object(Config)

    # テンプレートを毎リクエストでディスクから読み直す（debug=Falseでも反映）。
    # これにより、テンプレート編集後にサーバーを再起動しなくても画面に反映される。
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True

    # 画面のJS/CSSを更新したとき、ブラウザが古いものを使い続けないように
    #   ファイルの更新時刻をURLに付ける（ユーザー依頼 2026-08:「直ってない」の原因）
    def _asset_version() -> str:
        stamp = 0
        for rel in ("js/app.js", "css/style.css"):
            try:
                stamp = max(stamp, int(os.path.getmtime(
                    os.path.join(app.static_folder, rel))))
            except OSError:
                pass
        return str(stamp)

    app.config["ASSET_VERSION"] = _asset_version()

    @app.context_processor
    def _inject_asset_version():
        return {"asset_version": app.config["ASSET_VERSION"]}

    # SQLAlchemy 初期化
    db.init_app(app)

    # Cloudflare Worker（shift-app.hinarisa5699.workers.dev）経由のアクセス対策（2026-09-29）。
    #   ユーザー回線から Render に直接つながらないため、Worker が中継している。
    #   Worker が付ける X-Shift-Public-Host が許可リストにあるときだけ、
    #   そのアドレスを request.host として扱う（CSRF の送り元チェックを正しく通すため）。
    _public_hosts = {
        h.strip() for h in os.environ.get(
            "SHIFT_PUBLIC_HOSTS", "shift-app.hinarisa5699.workers.dev").split(",")
        if h.strip()
    }
    _inner_wsgi = app.wsgi_app

    def _public_host_wsgi(environ, start_response):
        public_host = environ.get("HTTP_X_SHIFT_PUBLIC_HOST", "")
        if public_host in _public_hosts:
            environ["HTTP_HOST"] = public_host
        return _inner_wsgi(environ, start_response)

    app.wsgi_app = _public_host_wsgi

    # CSRF保護
    csrf = CSRFProtect(app)

    # --- ログイン設定 ---
    users, _dev_default = _load_users()
    app.config["USERS"] = users
    if _dev_default:
        app.logger.warning(
            "ログインがローカル既定値(admin/saseki/yakuin)で動作中です。"
            "本番では SHIFT_ADMIN_PASSWORD / SHIFT_SASEKI_PASSWORD / SHIFT_YAKUIN_PASSWORD と "
            "SECRET_KEY を必ず設定してください。"
        )

    @app.before_request
    def _sync_care_time_slots_for_request():
        """勤務時間マスタ（画面で足した時間枠）を出力・集計モジュールへ反映する。

        追加・変更・削除がそのまま Excel/PDF の表示と人数の数え方に効くよう、
        リクエストごとに入れ直す（export.py 側はモジュール変数で保持するため）。
        """
        endpoint = request.endpoint or ""
        if endpoint.startswith("static"):
            return None
        _sync_care_time_slots()
        return None

    @app.before_request
    def _require_login():
        # ログイン画面・静的ファイルは認証不要。それ以外は未ログインなら /login へ。
        endpoint = request.endpoint or ""
        if endpoint in _PUBLIC_ENDPOINTS or endpoint.startswith("static"):
            return None
        if not session.get("user"):
            # API(JSON)呼び出しには401を返し、画面遷移はログインへ
            if request.path.startswith("/api/"):
                return jsonify({"error": "ログインが必要です", "login_required": True}), 401
            return redirect(url_for("login", next=request.path))
        # 職員アカウントは毎回「今も在籍しているか」を見る。
        #   退職月を過ぎた／休職中になった人は、ログインしっぱなしの端末でも
        #   次のアクセスで自動的にログアウトされる（ユーザー依頼 2026-08:
        #   「ずっと見られちゃうのは困ります」）。
        _sid = session.get("staff_id")
        if _sid:
            _st = Staff.query.get(_sid)
            if not _staff_login_allowed(_st) or not (_st.login_password_hash or ""):
                session.clear()
                if request.path.startswith("/api/"):
                    return jsonify(
                        {"error": "ログインが必要です", "login_required": True}
                    ), 401
                flash("このアカウントは使えなくなりました。担当者にお問い合わせください。", "error")
                return redirect(url_for("login"))
        # 閲覧専用ロールは閲覧ページと読み取りAPIのみ（編集・生成・設定は一切不可）
        if session.get("role") == VIEWER_ROLE:
            # 職員ごとのアカウントは「自分の予定」と「自分の希望」の保存だけ追加で許す
            _own_plan_ok = bool(_sid) and endpoint in (
                _OWN_PLAN_ENDPOINTS | _OWN_REQUEST_ENDPOINTS)
            if not _own_plan_ok and (
                    endpoint not in _VIEWER_ENDPOINTS or request.method != "GET"):
                if request.path.startswith("/api/"):
                    return jsonify({"error": "閲覧専用アカウントでは実行できません"}), 403
                return redirect(url_for("view_shift"))
        if session.get("role") in _PLAN_EDIT_ROLES:
            # 閲覧＋「役員の予定」の保存のみ（中身のチェックは保存時に行う）
            ok = endpoint in _EXEC_ENDPOINTS and (
                request.method == "GET"
                or endpoint in ("api_shift_cells_update", "api_staff_plans_update",
                                "api_staff_plans_google_import",
                                "api_staff_plans_google_import_all")
            )
            if not ok:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "このアカウントでは実行できません"}), 403
                return redirect(url_for("view_shift"))
        return None

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("user"):
            return redirect(url_for("index"))
        if request.method == "POST":
            # IDは全角・大文字でも入れるようにする（2026-10: 「SASEKI」と大文字で
            #   入れたスタッフが saseki に一致せず入れなかった）。
            username = unicodedata.normalize(
                "NFKC", request.form.get("username") or "").strip().lower()
            password = request.form.get("password") or ""
            # 環境変数のパスワードと、条件設定画面で決めたパスワードの両方を試す。
            #   （2026-08: 環境変数が優先されて、設定画面で変えたパスワードでは
            #     入れなくなっていた）
            candidates = []
            # 共通の閲覧アカウント(staff)は設定でOFFにできる。OFFなら候補から外す
            #   （1人1アカウントに移行したあと、退職者を締め出すため）。
            _shared_ok = username != VIEWER_USERNAME or _shared_viewer_login_enabled()
            _env_user = app.config["USERS"].get(username)
            if _env_user and _shared_ok:
                candidates.append(_env_user)
            _from_settings = {
                OFFICE_USERNAME: ("office_password_hash", OFFICE_VIEW_ROLE),
                EXEC_USERNAME: ("exec_password_hash", EXEC_VIEW_ROLE),
                VIEWER_USERNAME: ("viewer_password_hash", VIEWER_ROLE),
            }.get(username)
            if _from_settings and _shared_ok:
                _col, _role = _from_settings
                _st = ShiftSettings.query.first()
                _hash = getattr(_st, _col, "") or ""
                if _hash:
                    candidates.append({"hash": _hash, "role": _role})
            user = next(
                (c for c in candidates if check_password_hash(c["hash"], password)),
                None,
            )
            # 役割アカウントで一致しなければ、職員ごとのアカウントを照合する
            login_staff = None
            if user is None:
                _lid = _normalize_login_id(username)
                if _lid and _lid.lower() not in _RESERVED_LOGIN_IDS:
                    _cand = _staff_by_login_id(_lid)
                    if (_cand is not None and (_cand.login_password_hash or "")
                            and check_password_hash(_cand.login_password_hash, password)):
                        if not _staff_login_allowed(_cand):
                            # 退職・休職中の職員はここで止める
                            flash(
                                "このアカウントは現在ご利用いただけません。"
                                "担当者にお問い合わせください。", "error")
                            return render_template("login.html")
                        login_staff = _cand
                        user = {"role": VIEWER_ROLE}
                        username = _lid
            if user:
                session["user"] = username
                session["role"] = user["role"]
                # 職員アカウントのときは本人のIDを覚えて、閲覧画面を本人から開く
                session["staff_id"] = login_staff.id if login_staff else None
                session["staff_name"] = login_staff.name if login_staff else ""
                _view_only = (user["role"] == VIEWER_ROLE
                              or user["role"] in _PLAN_EDIT_ROLES)
                default_next = (
                    url_for("view_shift") if _view_only else url_for("index")
                )
                nxt = request.args.get("next") or default_next
                if _view_only:
                    nxt = default_next
                # オープンリダイレクト防止: 内部パスのみ許可
                if not nxt.startswith("/"):
                    nxt = default_next
                return redirect(nxt)
            flash("IDまたはパスワードが正しくありません。", "error")
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        session.clear()
        flash("ログアウトしました。", "success")
        return redirect(url_for("login"))

    with app.app_context():
        # 既存テーブルのマイグレーション（カラム追加）
        _run_migrations(app)

        # テーブル作成（新テーブル含む）
        db.create_all()

        # 旧DBの資格マスタを正規化
        _normalize_qualifications()
        db.session.commit()

        # デフォルト設定レコード
        if ShiftSettings.query.first() is None:
            default_settings = ShiftSettings()
            db.session.add(default_settings)
            db.session.commit()

        # 営業曜日の控え列を階別の設定から計算し直す（ユーザー依頼 2026-09:
        #   「設定で何曜日って決めたら設定どおりして」）。
        #   古いデータには、階別を変えずに控え列だけ書き換えられたものがあり、
        #   画面の内容と自動作成の動きが食い違っていた。起動のたびに直す。
        _st = ShiftSettings.query.first()
        if _st is not None and _st.sync_derived_operating_days():
            db.session.commit()
            app.logger.info(
                "営業曜日の控えを階別の設定に合わせて直しました: "
                "デイ=%s / 訪問=%s / デイ利用者なし=%s",
                _st.day_service_operating_days, _st.visit_operating_days,
                _st.no_day_service_days,
            )

        # ShiftPattern 初期データ
        if ShiftPattern.query.count() == 0:
            for p in _INITIAL_PATTERNS:
                db.session.add(ShiftPattern(**p))
            db.session.commit()
        else:
            # 既存DBに care_3, care_4 がなければ追加
            for p in _INITIAL_PATTERNS:
                if not ShiftPattern.query.filter_by(code=p["code"]).first():
                    db.session.add(ShiftPattern(**p))
            db.session.commit()

        # Qualification 初期データ（既存DBにも新資格が追加されるよう個別チェック）
        for q in _INITIAL_QUALIFICATIONS:
            existing_qual = Qualification.query.filter_by(code=q["code"]).first()
            if existing_qual is None:
                db.session.add(Qualification(**q))
                continue

            if existing_qual.display_order != q["display_order"]:
                existing_qual.display_order = q["display_order"]
            if q["code"] == "counselor" and existing_qual.name != q["name"]:
                existing_qual.name = q["name"]
        db.session.commit()

        # PlacementRule 初期データ
        if PlacementRule.query.count() == 0:
            for rule_data in _INITIAL_PLACEMENT_RULES:
                rule_copy = {k: v for k, v in rule_data.items() if not k.startswith("_")}
                # 資格IDの解決
                if "_qual_code" in rule_data:
                    q = Qualification.query.filter_by(code=rule_data["_qual_code"]).first()
                    if q:
                        rule_copy["target_qualification_ids_json"] = json.dumps([q.id])
                elif "_qual_codes" in rule_data:
                    ids = []
                    for qc in rule_data["_qual_codes"]:
                        q = Qualification.query.filter_by(code=qc).first()
                        if q:
                            ids.append(q.id)
                    rule_copy["target_qualification_ids_json"] = json.dumps(ids)
                db.session.add(PlacementRule(**rule_copy))
            db.session.commit()

        # 依頼文18-A / 依頼文20: 看護師の配置条件は solver 側の「合計2時間以上」判定に
        #   一本化済み。看護師を対象とする人数ベースの配置ルール（qualification_min）は
        #   重複・残骸であり、しかも nurse_short(看護9:30-13:30) を数えられず誤警告
        #   「配置ルール未達: 看護師…」を出すため、無効化する。
        #   対象: 看護師資格を含む qualification_min ルール／名前が「看護師…」で始まるルール。
        #   （相談員・男性などのルールには触れない。既に無効/不在なら冪等）。
        _nurse_qual_ids = {
            q.id for q in Qualification.query.filter(Qualification.code.in_(["nurse"])).all()
        }
        for r in PlacementRule.query.filter_by(rule_type="qualification_min").all():
            if not r.is_active:
                continue
            try:
                tq = set(json.loads(r.target_qualification_ids_json or "[]"))
            except (ValueError, TypeError):
                tq = set()
            name = r.name or ""
            if (tq & _nurse_qual_ids) or name.startswith("看護師"):
                r.is_active = False
        db.session.commit()

        # 依頼文18-B: 適用時間帯を period→time_start/time_end へ移行（時刻入力化）。
        #   既存挙動を保つ初期値: 午前=09:00-13:00 / 午後=13:00-16:00 / 終日=09:00-16:00。
        #   既に時刻が入っているルールは触らない（冪等）。
        _PERIOD_TO_TIMES = {
            "am": ("09:00", "13:00"),
            "pm": ("13:00", "16:00"),
            "all": ("09:00", "16:00"),
        }
        for r in PlacementRule.query.all():
            has_start = bool((r.time_start or "").strip())
            has_end = bool((r.time_end or "").strip())
            if not has_start and not has_end:
                ts, te = _PERIOD_TO_TIMES.get(r.period or "all", ("09:00", "16:00"))
                r.time_start = ts
                r.time_end = te
        db.session.commit()

        # CookingComboRule 初期データ
        if CookingComboRule.query.count() == 0:
            db.session.add(CookingComboRule(**_INITIAL_COOKING_COMBO))
            db.session.commit()

        # 調理パターンの整合（変更1〜3を既存DBへも反映）
        _sync_cooking_patterns()

        # 駐車枠マスタ 初期データ（依頼文24）: 未登録なら 4/7/8 を投入
        if ParkingSlot.query.count() == 0:
            for i, num in enumerate(["4", "7", "8"]):
                db.session.add(ParkingSlot(slot_number=num, display_order=i))
            db.session.commit()

    # -----------------------------------------------------------------
    # W-6: セキュリティヘッダ
    # -----------------------------------------------------------------
    @app.after_request
    def add_security_headers(response):
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        # 印刷用ファイルとシフトのデータは、ブラウザや中継（Cloudflare Worker）に
        #   保存させない。保存されると直したあとでも古い内容が出ることがある（2026-12-21）。
        if request.path.startswith(("/api/export/", "/api/shifts/")):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response

    # W-8: シフト生成の排他制御
    generate_lock = threading.Lock()

    # -----------------------------------------------------------------
    # エラーハンドラー（API は JSON で返す）
    # -----------------------------------------------------------------
    @app.errorhandler(404)
    def not_found(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": "リソースが見つかりません"}), 404
        return render_template("base.html", error_title="ページが見つかりません", error_message="お探しのページは存在しないか、移動した可能性があります。メニューからお戻りください。"), 404

    @app.errorhandler(500)
    def internal_error(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": "サーバー内部エラーが発生しました"}), 500
        return render_template("base.html", error_title="エラーが発生しました", error_message="申し訳ございません。しばらく待ってから再度お試しください。問題が続く場合は開発者にご連絡ください。"), 500

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        # 依頼文34: CSRFトークンが期限切れ/不一致のとき。
        # 旧来は HTML(400 "The CSRF token has expired." 等118B) が返り、
        # クライアントが「生成に時間がかかり過ぎた」と誤表示していた。
        # API には実態に合うJSONを返し、画面遷移は再読み込みを促す。
        msg = ("セキュリティトークンの有効期限が切れたか不正です。"
               "ページを再読み込み（リロード）してから、もう一度お試しください。")
        if request.path.startswith("/api/"):
            return jsonify({"error": msg, "csrf_error": True}), 400
        flash(msg, "error")
        return redirect(request.referrer or url_for("index"))

    # -----------------------------------------------------------------
    # ページルート
    # -----------------------------------------------------------------
    @app.route("/")
    def index():
        """ダッシュボード"""
        staff_count = Staff.query.count()
        fulltime_count = Staff.query.filter(Staff.employment_type.in_(["常勤", "時短正社員", "正社員", "管理者"])).count()
        parttime_count = Staff.query.filter_by(employment_type="パート").count()
        dual_count = Staff.query.filter_by(can_visit=True).count()
        care_count = Staff.query.filter_by(staff_group="care").count()
        cooking_count = Staff.query.filter_by(staff_group="cooking").count()
        return render_template(
            "index.html",
            staff_count=staff_count,
            fulltime_count=fulltime_count,
            parttime_count=parttime_count,
            dual_count=dual_count,
            care_count=care_count,
            cooking_count=cooking_count,
        )

    @app.route("/staff")
    def staff_list():
        """職員一覧（既定では在籍中のみ。休職中・退職者は切替で表示）。

        ユーザー依頼（2026-08）:「退職した人や休職中も一覧から表示されないようにして」。
        データは残したまま、普段の一覧からは隠す。
        """
        show_inactive = request.args.get("show_inactive") == "1"
        query = Staff.query
        if not show_inactive:
            query = query.filter_by(on_leave=False, retired=False)
        staffs = _ordered_staff(query).all()
        inactive_count = Staff.query.filter(
            db.or_(Staff.on_leave == True, Staff.retired == True)  # noqa: E712
        ).count()
        return render_template(
            "staff_list.html", staff_list=staffs,
            show_inactive=show_inactive, inactive_count=inactive_count,
        )

    @app.route("/api/staff/order", methods=["POST"])
    def staff_order_update():
        """職員一覧で入力した並び順をまとめて保存する。

        ユーザー依頼 2026-08:「（食事カードと）この順番で並べて」。
        シフト表・閲覧アプリ・印刷もこの順番になる。
        """
        changed = 0
        for staff in Staff.query.all():
            raw = request.form.get("order_{}".format(staff.id))
            if raw is None:
                continue
            n = safe_int(raw, None)
            if n is None:
                continue
            n = max(0, min(999, n))
            if staff.display_order != n:
                staff.display_order = n
                changed += 1
        db.session.commit()
        flash("並び順を保存しました（{}名を変更）。".format(changed), "success")
        return redirect(url_for(
            "staff_list",
            **({"show_inactive": 1} if request.args.get("show_inactive") == "1" else {})
        ))

    # -----------------------------------------------------------------
    # 職員ごとのログイン管理（ユーザー依頼 2026-08:「パスワード1人ずつにしたら？」）
    # -----------------------------------------------------------------
    def _render_staff_logins():
        """ログイン管理画面（誰が発行済みかの一覧）を描画する。

        平文パスワードはここには出さない。発行したときのカード画面にだけ出す。
        """
        staffs = [
            st for st in _ordered_staff().all()
            if _staff_login_allowed(st)
        ]
        changed = False
        for st in staffs:
            if not (st.login_id or ""):
                st.login_id = _suggest_login_id(st.id)
                changed = True
        if changed:
            db.session.commit()
        return render_template(
            "staff_logins.html",
            staff_list=staffs,
            shared_enabled=_shared_viewer_login_enabled(),
        )

    def _render_login_cards(cards):
        """配布用のパスワードカードを描画する（印刷用）。

        平文パスワードはこの応答のHTMLにしか載せない。保存はしない。
        """
        view_url = request.host_url.rstrip("/") + url_for("view_shift")
        return render_template(
            "staff_login_cards.html",
            cards=cards,
            view_url=view_url,
            qr_uri=qr_data_uri(view_url),
        )

    @app.route("/api/staff/login-cards.pdf", methods=["POST"])
    def staff_login_cards_pdf():
        """画面に出ているパスワードカードを、ラミネート用のPDFで受け取る。

        カード寸法は食事カードのPDFと同じ 87.8 x 72.2mm（A4縦に6枚）にそろえて
        あるので、裏表を合わせてラミネートできる（ユーザー依頼 2026-08）。
        パスワードはどこにも保存していないため、画面に出ている内容をそのまま
        送り返してもらってPDFにする。
        """
        names = request.form.getlist("c_name")
        ids = request.form.getlist("c_id")
        pws = request.form.getlist("c_pw")
        cards = [
            {"name": n, "login_id": i, "password": p}
            for n, i, p in zip(names, ids, pws)
        ]
        if not cards:
            flash("PDFにするカードがありません。", "error")
            return redirect(url_for("staff_logins"))
        data = build_login_cards_pdf(
            cards, request.host_url.rstrip("/") + url_for("view_shift"))
        return send_file(
            BytesIO(data), mimetype="application/pdf", as_attachment=True,
            download_name="パスワードカード.pdf",
        )

    def _issue_password_for(staff):
        """その職員に新しいパスワードを発行し、カード1枚分の内容を返す。"""
        if not (staff.login_id or ""):
            staff.login_id = _suggest_login_id(staff.id)
        pw = _generate_login_password()
        staff.login_password_hash = generate_password_hash(pw)
        staff.login_password_set_at = _now_jst()
        return {"name": staff.name, "login_id": staff.login_id, "password": pw}

    @app.route("/staff/logins")
    def staff_logins():
        """職員ごとのログインID・パスワードの発行画面。

        パスワードはハッシュで保存するため、あとから見ることはできない。
        発行した直後の画面だけに出るので、その場で控えて本人に渡す。
        """
        return _render_staff_logins()

    @app.route("/api/staff/<int:staff_id>/login-password", methods=["POST"])
    def staff_login_password_issue(staff_id):
        """その職員のパスワードを新しく発行し、その人のカードだけを出す。

        職員を追加したとき・ログインIDを変えたときに、1枚だけ印刷して渡せる
        （ユーザー依頼 2026-08:「追加やID変更もしたらそのカードだけ印刷できるように」）。
        """
        staff = Staff.query.get_or_404(staff_id)
        card = _issue_password_for(staff)
        db.session.commit()
        flash("{} さんのパスワードを発行しました。".format(staff.name), "success")
        return _render_login_cards([card])

    @app.route("/api/staff/login-passwords/issue-all", methods=["POST"])
    def staff_login_password_issue_all():
        """まだパスワードを発行していない職員に、まとめて発行してカードを出す。"""
        issued = []
        for staff in _ordered_staff().all():
            if not _staff_login_allowed(staff):
                continue          # 休職中・退職者には発行しない
            if staff.login_password_hash:
                continue          # すでに発行済みの人はそのまま
            issued.append(_issue_password_for(staff))
        db.session.commit()
        if issued:
            flash("{}名分のパスワードを発行しました。".format(len(issued)), "success")
        else:
            flash(
                "新しく発行する人はいませんでした（全員発行済みです）。"
                "配り直すときは、その人の「カードを再発行」を押してください。", "success")
        return _render_login_cards(issued)

    @app.route("/api/staff/login-passwords/reissue-all", methods=["POST"])
    def staff_login_password_reissue_all():
        """在籍中の全員に新しいパスワードを発行し直して、全員分のカードを出す。"""
        issued = []
        for staff in _ordered_staff().all():
            if not _staff_login_allowed(staff):
                continue
            issued.append(_issue_password_for(staff))
        db.session.commit()
        flash(
            "{}名分のパスワードを作り直しました。前のパスワードは使えません。"
            .format(len(issued)), "success")
        return _render_login_cards(issued)

    @app.route("/api/staff/login-ids/renumber", methods=["POST"])
    def staff_login_ids_renumber():
        """ログインIDを並び順の番号で振り直す（S001, S002 …）。

        ユーザー依頼 2026-08:「ログインID上からS01で作り変え。
        池田友子S001 前垣茜S002」。並び順の数字をそのまま使うので、
        食事カードの staff001… と同じ番号になる（欠番もそのまま残る）。
        パスワードは変わらないので、カードを配り直す必要があるのはIDだけ。
        """
        staffs = _ordered_staff().all()
        used, changed = set(), 0
        # 並び順が未設定(0)の職員には、いちばん大きい番号の続きを振る
        next_no = max([int(st.display_order or 0) for st in staffs] or [0]) + 1
        for st in staffs:
            no = int(st.display_order or 0)
            if no <= 0:
                no = next_no
                next_no += 1
            new_id = _order_login_id(no)
            while new_id.lower() in used:      # 並び順が重複していたらずらす
                no = next_no
                next_no += 1
                new_id = _order_login_id(no)
            used.add(new_id.lower())
            if st.login_id != new_id:
                st.login_id = new_id
                changed += 1
        db.session.commit()
        flash(
            "ログインIDを振り直しました（{}名を変更）。"
            "IDが変わった職員には新しいカードをお渡しください。".format(changed),
            "success")
        return redirect(url_for("staff_logins"))

    @app.route("/api/staff/<int:staff_id>/login-password/revoke", methods=["POST"])
    def staff_login_password_revoke(staff_id):
        """その職員のログインを停止する（パスワードを無効化）。"""
        staff = Staff.query.get_or_404(staff_id)
        staff.login_password_hash = ""
        staff.login_password_set_at = None
        db.session.commit()
        flash("{} さんのログインを停止しました。".format(staff.name), "success")
        return redirect(url_for("staff_logins"))

    @app.route("/staff/new")
    def staff_new():
        """職員登録フォーム"""
        qualifications = Qualification.query.order_by(Qualification.display_order).all()
        shift_patterns = ShiftPattern.query.order_by(ShiftPattern.display_order).all()
        return render_template("staff_form.html", staff=None, qualifications=qualifications,
                               shift_patterns=shift_patterns, allowed_pattern_codes=[],
                               pattern_assignment_map=_PATTERN_CODE_TO_ASSIGNMENT,
                               job_categories=JOB_CATEGORIES, roles=ROLES,
                               employment_types=EMPLOYMENT_TYPES, has_counselor=False)

    @app.route("/staff/<int:staff_id>/edit")
    def staff_edit(staff_id):
        """職員編集フォーム"""
        staff = Staff.query.get_or_404(staff_id)
        day_offs = DayOffRequest.query.filter_by(staff_id=staff_id).order_by(DayOffRequest.date).all()
        qualifications = Qualification.query.order_by(Qualification.display_order).all()
        staff_qual_ids = [sq.qualification_id for sq in StaffQualification.query.filter_by(staff_id=staff_id).all()]
        shift_patterns = ShiftPattern.query.order_by(ShiftPattern.display_order).all()
        allowed_pattern_codes = [
            ap.assignment_code for ap in StaffAllowedPattern.query.filter_by(staff_id=staff_id).all()
        ]
        return render_template("staff_form.html", staff=staff, day_offs=day_offs,
                               qualifications=qualifications, staff_qual_ids=staff_qual_ids,
                               shift_patterns=shift_patterns, allowed_pattern_codes=allowed_pattern_codes,
                               pattern_assignment_map=_PATTERN_CODE_TO_ASSIGNMENT,
                               job_categories=JOB_CATEGORIES, roles=ROLES,
                               employment_types=EMPLOYMENT_TYPES,
                               has_counselor=_staff_has_counselor(staff_id))

    @app.route("/settings")
    def settings():
        """条件設定ページ"""
        s = ShiftSettings.query.first()
        qualifications = Qualification.query.order_by(Qualification.display_order).all()
        placement_rules = PlacementRule.query.order_by(PlacementRule.id).all()
        cooking_combo_rules = [
            r.to_dict() for r in CookingComboRule.query.order_by(CookingComboRule.id).all()
        ]
        cooking_types = [
            r.to_dict() for r in ShiftPattern.query.filter_by(staff_group="cooking")
            .order_by(ShiftPattern.display_order).all()
        ]
        return render_template("settings.html", settings=s,
                               qualifications=qualifications,
                               placement_rules=placement_rules,
                               cooking_combo_rules=cooking_combo_rules,
                               cooking_types=cooking_types,
                               care_time_slots=_care_time_slot_dicts(),
                               operating_days_check=_operating_days_check(s))

    @app.route("/calendar")
    def calendar_page():
        """シフトカレンダーページ"""
        return render_template("calendar.html")

    @app.route("/view")
    def view_shift():
        """閲覧専用ページ（職員がシフトを見るだけの画面）。

        ユーザー依頼（2026-08）:「出来上がったシフトを即時反映して閲覧するだけの
        別アプリを作ってほしい」。同じデータベースを直接読むので常に最新が出る。
        生成・編集・設定への導線は一切置かない。
        """
        today = _now_jst().date()   # サーバーの時計は世界標準時のことがある（朝9時まで前日になる）
        return render_template(
            "view.html",
            default_year=today.year,
            default_month=today.month,
            is_viewer=(session.get("role") == VIEWER_ROLE),
            # 職員アカウントでログインしたときは、その人のページを最初に開く
            my_staff_id=session.get("staff_id") or 0,
            my_staff_name=session.get("staff_name") or "",
            # この画面から「勤務」の予定（役員のセル）を入れられる区分（役員／事務）
            plan_edit_categories=(
                [] if session.get("role") == VIEWER_ROLE
                else list(_PLAN_EDIT_ROLES.get(session.get("role"), PLAN_ONLY_CATEGORIES))
            ),
            # 手入力のスケジュールを入れてよい職員ID（null なら全員）
            plan_editable_staff_ids=(
                None if _plan_editable_staff_ids() is None
                else sorted(_plan_editable_staff_ids())
            ),
        )

    # -----------------------------------------------------------------
    # API ルート — 職員 CRUD
    # -----------------------------------------------------------------
    @app.route("/api/staff", methods=["POST"])
    def staff_create():
        """職員の新規作成"""
        available_days = ",".join(request.form.getlist("available_days"))
        fixed_days_off = ",".join(request.form.getlist("fixed_days_off"))

        name = request.form.get("name", "").strip()
        if not name:
            flash("氏名は必須です。", "error")
            return redirect(url_for("staff_new"))

        job_category = _normalize_job_category(request.form.get("job_category", "caregiver"))
        staff_group = _job_category_to_group(job_category)
        is_care = staff_group == "care"

        staff = Staff(
            name=name,
            employment_type=request.form.get("employment_type", "常勤"),
            job_category=job_category,
            staff_group=staff_group,
            role=_normalize_role(request.form.get("role", "")),
            can_visit="can_visit" in request.form if is_care else False,
            has_phone_duty="has_phone_duty" in request.form if is_care else False,
            can_bath_assist="can_bath_assist" in request.form if is_care else False,
            gender=request.form.get("gender", ""),
            max_consecutive_days=safe_int(request.form.get("max_consecutive_days"), 5),
            # 週の勤務日数の上限・下限は廃止（変則勤務のため週区切りで数えない。
            #   月の公休日数と連勤上限で管理する。ユーザー依頼 2026-08）
            max_days_per_week=7,
            min_days_per_week=0,
            available_days=available_days if available_days else "0,1,2,3,4,5,6",
            available_time_slots=request.form.get("available_time_slots", "full_day") if is_care else "full_day",
            work_start_time=(request.form.get("work_start_time", "") or "").strip(),
            work_end_time=(request.form.get("work_end_time", "") or "").strip(),
            fixed_days_off=fixed_days_off,
            required_days=",".join(request.form.getlist("required_days")),
            weekend_constraint=request.form.get("weekend_constraint", ""),
            holiday_ng="holiday_ng" in request.form,
            on_leave="on_leave" in request.form,
            retired="retired" in request.form,
            retired_date=_parse_retired_month(request.form.get("retired_date", "")),
            oncall_only="oncall_only" in request.form if is_care else False,
            backup_only="backup_only" in request.form,
            oncall_when_off_ok="oncall_when_off_ok" in request.form if is_care else False,
            public_holiday_count=max(0, safe_int(request.form.get("public_holiday_count"), 0)),
            max_hours_per_week=min(60, max(0, safe_int(request.form.get("max_hours_per_week"), 0))),
            # Googleカレンダー連携（URLを入れた職員だけが取り込み対象）
            google_ics_url=_normalize_google_ics_url(
                request.form.get("google_ics_url", "")
            ),
            kiroku_import="kiroku_import" in request.form,
            count_as_care="count_as_care" in request.form,
            car_commute="car_commute" in request.form,
            parking_slot=(request.form.get("parking_slot", "") or "").strip(),
            # 調理スタッフのみ新人/ベテランを保持（それ以外は未設定）
            cooking_experience=(
                _normalize_cooking_experience(request.form.get("cooking_experience", ""))
                if staff_group == "cooking" else ""
            ),
            # 初出勤日（依頼文36・調理スタッフのみ入力欄あり）
            first_work_date=(
                _parse_first_work_date(request.form.get("first_work_date", ""))
                if staff_group == "cooking" else None
            ),
        )
        db.session.add(staff)
        db.session.flush()  # IDを取得

        # 並び順は既定でいちばん最後（0のままだと先頭に来てしまうため）
        _max_order = db.session.query(db.func.max(Staff.display_order)).scalar() or 0
        staff.display_order = int(_max_order) + 1

        # ログインID（未入力なら s+職員ID を自動で割り当てる）。
        #   パスワードは別途「発行」を押したときに作る（未発行の間はログイン不可）。
        _lid = _normalize_login_id(request.form.get("login_id", ""))
        if not _lid:
            _lid = _suggest_login_id(staff.id)
        if _lid.lower() in _RESERVED_LOGIN_IDS or _login_id_taken(_lid, staff.id):
            _lid = _suggest_login_id(staff.id)
        staff.login_id = _lid

        # 資格の紐付け（相談員は「相談員可」チェックで別途管理するため除外）
        counselor_qid = _counselor_qual_id()
        qual_ids = request.form.getlist("qualifications")
        for qid in qual_ids:
            qid_int = safe_int(qid, None)
            if qid_int is not None and qid_int != counselor_qid:
                db.session.add(StaffQualification(staff_id=staff.id, qualification_id=qid_int))
        # 相談員可 → 既存の相談員資格に連動
        _set_counselor(staff.id, "can_counsel" in request.form)

        # 許可シフトパターンの保存（チェックなし＝全パターン許可）
        allowed_codes = normalize_allowed_pattern_codes(
            request.form.getlist("allowed_patterns"), staff_group
        )
        for code in allowed_codes:
            db.session.add(StaffAllowedPattern(staff_id=staff.id, assignment_code=code))

        db.session.commit()
        flash(f"{staff.name} さんを登録しました。", "success")
        return redirect(url_for("staff_list"))

    @app.route("/api/staff/<int:staff_id>", methods=["POST"])
    def staff_update(staff_id):
        """職員の更新"""
        staff = Staff.query.get_or_404(staff_id)
        available_days = ",".join(request.form.getlist("available_days"))
        fixed_days_off = ",".join(request.form.getlist("fixed_days_off"))

        name = request.form.get("name", staff.name).strip()
        if not name:
            flash("氏名は必須です。", "error")
            return redirect(url_for("staff_edit", staff_id=staff_id))

        staff.name = name
        staff.employment_type = request.form.get("employment_type", staff.employment_type)
        staff.job_category = _normalize_job_category(
            request.form.get("job_category", staff.job_category)
        )
        staff.staff_group = _job_category_to_group(staff.job_category)
        staff.role = _normalize_role(request.form.get("role", staff.role))
        staff.gender = request.form.get("gender", "")
        staff.work_start_time = (request.form.get("work_start_time", "") or "").strip()
        staff.work_end_time = (request.form.get("work_end_time", "") or "").strip()

        # 応援（人手が足りないときだけ入れる）は区分を問わず保存する
        staff.backup_only = "backup_only" in request.form

        if staff.staff_group == "cooking":
            staff.can_visit = False
            staff.has_phone_duty = False
            staff.can_bath_assist = False
            staff.oncall_only = False
            staff.oncall_when_off_ok = False
            staff.available_time_slots = "full_day"
            # 調理スタッフのみ新人/ベテランを保持
            staff.cooking_experience = _normalize_cooking_experience(
                request.form.get("cooking_experience", "")
            )
            # 初出勤日（依頼文36）
            staff.first_work_date = _parse_first_work_date(
                request.form.get("first_work_date", "")
            )
        else:
            staff.can_visit = "can_visit" in request.form
            staff.has_phone_duty = "has_phone_duty" in request.form
            staff.can_bath_assist = "can_bath_assist" in request.form
            staff.oncall_only = "oncall_only" in request.form
            staff.oncall_when_off_ok = "oncall_when_off_ok" in request.form
            staff.available_time_slots = request.form.get(
                "available_time_slots", staff.available_time_slots
            )
            # 調理以外に変更された場合は経験区分・初出勤日をクリア
            staff.cooking_experience = ""
            staff.first_work_date = None

        staff.max_consecutive_days = safe_int(
            request.form.get("max_consecutive_days"), staff.max_consecutive_days
        )
        # 週の勤務日数の上限・下限は廃止（月の公休日数と連勤上限で管理する）
        staff.max_days_per_week = 7
        staff.min_days_per_week = 0
        staff.available_days = available_days if available_days else staff.available_days
        staff.fixed_days_off = fixed_days_off
        staff.required_days = ",".join(request.form.getlist("required_days"))
        staff.weekend_constraint = request.form.get("weekend_constraint", "")
        # Googleカレンダー連携（空欄にすれば連携解除。取り込み済みの予定は残る）
        staff.google_ics_url = _normalize_google_ics_url(
            request.form.get("google_ics_url", ""),
            fallback=(staff.google_ics_url or ""),
        )
        staff.kiroku_import = "kiroku_import" in request.form
        staff.count_as_care = "count_as_care" in request.form
        staff.holiday_ng = "holiday_ng" in request.form
        staff.on_leave = "on_leave" in request.form
        staff.retired = "retired" in request.form
        staff.retired_date = _parse_retired_month(request.form.get("retired_date", ""))
        # ログインID（他の職員や役割アカウントと重なる場合は変更しない）
        if "login_id" in request.form:
            _lid = _normalize_login_id(request.form.get("login_id", ""))
            if not _lid:
                _lid = _suggest_login_id(staff.id)
            if _lid.lower() in _RESERVED_LOGIN_IDS:
                flash("そのログインIDは使えません（admin などの予約語）。", "error")
            elif _login_id_taken(_lid, staff.id):
                flash("そのログインIDは他の職員が使っています。", "error")
            else:
                staff.login_id = _lid
        staff.public_holiday_count = max(0, safe_int(request.form.get("public_holiday_count"), 0))
        if "max_hours_per_week" in request.form:
            staff.max_hours_per_week = min(60, max(0, safe_int(
                request.form.get("max_hours_per_week"), 0)))
        # 駐車場（依頼文24）— 車通勤は care/cooking どちらも対象
        staff.car_commute = "car_commute" in request.form
        staff.parking_slot = (request.form.get("parking_slot", "") or "").strip()

        # 資格の更新（全削除→再追加。相談員は「相談員可」チェックで別途管理）
        counselor_qid = _counselor_qual_id()
        StaffQualification.query.filter_by(staff_id=staff_id).delete()
        qual_ids = request.form.getlist("qualifications")
        for qid in qual_ids:
            qid_int = safe_int(qid, None)
            if qid_int is not None and qid_int != counselor_qid:
                db.session.add(StaffQualification(staff_id=staff_id, qualification_id=qid_int))
        # 相談員可 → 既存の相談員資格に連動
        _set_counselor(staff_id, "can_counsel" in request.form)

        # 許可シフトパターンの更新（全削除→再追加。チェックなし＝全パターン許可）
        StaffAllowedPattern.query.filter_by(staff_id=staff_id).delete()
        allowed_codes = normalize_allowed_pattern_codes(
            request.form.getlist("allowed_patterns"), staff.staff_group
        )
        for code in allowed_codes:
            db.session.add(StaffAllowedPattern(staff_id=staff_id, assignment_code=code))

        db.session.commit()
        flash(f"{staff.name} さんの情報を更新しました。", "success")
        return redirect(url_for("staff_list"))

    @app.route("/api/staff/<int:staff_id>/delete", methods=["POST"])
    def staff_delete(staff_id):
        """職員の削除（関連する休み希望・生成シフトも削除）"""
        staff = Staff.query.get_or_404(staff_id)
        name = staff.name
        db.session.delete(staff)
        db.session.commit()
        flash(f"{name} さんを削除しました。", "success")
        return redirect(url_for("staff_list"))

    @app.route("/api/staff/bulk-bath-assist", methods=["POST"])
    def staff_bulk_bath_assist():
        """介護(care)職員の入浴介助可をまとめて設定/解除する。"""
        enable = request.form.get("enable", "1") == "1"
        care_staff = Staff.query.filter_by(staff_group="care").all()
        for st in care_staff:
            st.can_bath_assist = enable
        db.session.commit()
        verb = "付与" if enable else "解除"
        flash(f"介護職員 {len(care_staff)}名に入浴介助可を{verb}しました。", "success")
        return redirect(url_for("staff_list"))

    # -----------------------------------------------------------------
    # 職員CSV 一括エクスポート / インポート
    # -----------------------------------------------------------------
    @app.route("/api/staff/export-csv", methods=["GET"])
    def staff_export_csv():
        """現在の職員一覧をCSVで出力（見本CSV兼テンプレート）。"""
        _ids, qual_names, qual_codes = _build_staff_qualification_maps()
        # 出勤可能日（職員ごと）
        workable_map: dict[int, list[str]] = {}
        for w in StaffWorkableDate.query.order_by(StaffWorkableDate.date).all():
            workable_map.setdefault(w.staff_id, []).append(w.date.isoformat())
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(STAFF_CSV_COLUMNS)
        for s in _ordered_staff().all():
            has_counsel = "counselor" in qual_codes.get(s.id, [])
            # 資格列は相談員を除外（相談員は can_counsel 列で管理）
            names_excl = [n for n in qual_names.get(s.id, []) if n != "相談員"]
            writer.writerow([
                s.id,
                s.name,
                getattr(s, "job_category", "caregiver") or "caregiver",
                getattr(s, "role", "") or "",
                s.employment_type or "",
                s.gender or "",
                1 if s.can_visit else 0,
                1 if has_counsel else 0,
                1 if (getattr(s, "can_bath_assist", False) or False) else 0,
                1 if s.has_phone_duty else 0,
                1 if (getattr(s, "oncall_only", False) or False) else 0,
                1 if (getattr(s, "retired", False) or False) else 0,
                1 if (getattr(s, "holiday_ng", False) or False) else 0,
                getattr(s, "weekend_constraint", "") or "",
                getattr(s, "work_start_time", "") or "",
                getattr(s, "work_end_time", "") or "",
                s.available_time_slots or "full_day",
                s.available_days or "",
                s.fixed_days_off or "",
                s.max_consecutive_days if s.max_consecutive_days is not None else 5,
                s.max_days_per_week if s.max_days_per_week is not None else 5,
                getattr(s, "min_days_per_week", 0) or 0,
                ";".join(names_excl),
                ";".join(workable_map.get(s.id, [])),
            ])
        # Excelで文字化けしないよう UTF-8 BOM 付き
        data = "﻿" + output.getvalue()
        buf = BytesIO(data.encode("utf-8"))
        buf.seek(0)
        return send_file(
            buf,
            mimetype="text/csv; charset=utf-8",
            as_attachment=True,
            download_name="staff_template.csv",
        )

    def _apply_csv_scalars(staff, row):
        """CSV1行(dict)のスカラー項目を Staff へ反映（資格・出勤可能日は別途）。"""
        # 区分(job_category)優先。無ければ旧 staff_group 列から推定（後方互換）。
        raw_jc = row.get("job_category", "")
        if str(raw_jc).strip():
            job_category = _normalize_job_category(raw_jc)
        else:
            job_category = (
                "cooking"
                if _normalize_staff_group(row.get("staff_group", "care")) == "cooking"
                else "caregiver"
            )
        group = _job_category_to_group(job_category)
        staff.name = (row.get("name") or "").strip()
        staff.job_category = job_category
        staff.staff_group = group
        staff.role = _normalize_role(row.get("role", ""))
        # 雇用形態: 旧CSVの「管理者」は役割へ寄せる
        emp = (row.get("employment_type") or "常勤").strip() or "常勤"
        if emp == "管理者":
            if not staff.role:
                staff.role = "manager"
            emp = "常勤"
        staff.employment_type = emp
        staff.gender = (row.get("gender") or "").strip()
        staff.available_days = (row.get("available_days") or "0,1,2,3,4,5,6").strip() or "0,1,2,3,4,5,6"
        staff.fixed_days_off = (row.get("fixed_days_off") or "").strip()
        staff.max_consecutive_days = safe_int(row.get("max_consecutive_days"), 5)
        staff.max_days_per_week = safe_int(row.get("max_days_per_week"), 5)
        staff.min_days_per_week = safe_int(row.get("min_days_per_week"), 0)
        staff.weekend_constraint = (row.get("weekend_constraint") or "").strip()
        staff.holiday_ng = _csv_to_bool(row.get("holiday_ng"))
        if "retired" in row:
            staff.retired = _csv_to_bool(row.get("retired"))
        staff.work_start_time = (row.get("work_start_time") or "").strip()
        staff.work_end_time = (row.get("work_end_time") or "").strip()
        if group == "cooking":
            # 調理は職員フォームと同じく訪問・電話当番・入浴介助・時間帯を固定
            staff.can_visit = False
            staff.has_phone_duty = False
            staff.can_bath_assist = False
            staff.oncall_only = False
            staff.oncall_when_off_ok = False
            staff.available_time_slots = "full_day"
        else:
            staff.can_visit = _csv_to_bool(row.get("can_visit"))
            staff.has_phone_duty = _csv_to_bool(row.get("has_phone_duty"))
            staff.can_bath_assist = _csv_to_bool(row.get("can_bath_assist"))
            # 旧形式CSV（列なし）では既存値を維持する
            if "oncall_only" in row:
                staff.oncall_only = _csv_to_bool(row.get("oncall_only"))
            staff.available_time_slots = (row.get("available_time_slots") or "full_day").strip() or "full_day"

    def _apply_csv_qualifications(staff, row):
        """資格列を Staff.id に紐付け直す（staff は flush 済みで id を持つこと）。未知トークンを返す。
        相談員は資格列ではなく can_counsel 列で管理する。"""
        ids, unknown = _resolve_qualification_ids(_split_multi(row.get("qualifications", "")))
        counselor_qid = _counselor_qual_id()
        StaffQualification.query.filter_by(staff_id=staff.id).delete()
        for qid in ids:
            if qid == counselor_qid:
                continue  # 相談員は can_counsel 列で管理
            db.session.add(StaffQualification(staff_id=staff.id, qualification_id=qid))
        # 相談員可: can_counsel 列があればそれを、無ければ資格列に相談員が含まれていたかで判定
        if "can_counsel" in row:
            counsel = _csv_to_bool(row.get("can_counsel"))
        else:
            counsel = counselor_qid is not None and counselor_qid in ids
        _set_counselor(staff.id, counsel)
        return unknown

    def _apply_csv_workable_dates(staff, row):
        """出勤可能日列(YYYY-MM-DD をセミコロン等区切り)を反映。不正トークンのリストを返す。"""
        StaffWorkableDate.query.filter_by(staff_id=staff.id).delete()
        bad, seen = [], set()
        for tok in _split_multi(row.get("workable_dates", "")):
            try:
                d = datetime.strptime(tok, "%Y-%m-%d").date()
            except ValueError:
                bad.append(tok)
                continue
            if d in seen:
                continue
            seen.add(d)
            db.session.add(StaffWorkableDate(staff_id=staff.id, date=d))
        return bad

    def _find_merge_target(row, name, group):
        """差分取り込みの突合: ① id列が既存と一致すれば最優先。
        ② 無ければ『名前×区分(staff_group)』で突合。
        戻り値 (target_or_None, status)
          status: "id" / "name_group" / "none"（新規追加） / "ambiguous"（同名同区分が複数＝判定不能）
        ※ 池田(看護/care) と 池田(調理/cooking) は区分が異なるため別人として正しく突合される。
        """
        raw_id = (row.get("id") or "").strip()
        if raw_id:
            sid = safe_int(raw_id, None)
            if sid is not None:
                t = Staff.query.get(sid)
                if t is not None:
                    return t, "id"
        # id 未指定 or id がDBに無い → 名前×区分でフォールバック突合
        matches = Staff.query.filter_by(name=name, staff_group=group).all()
        if len(matches) == 1:
            return matches[0], "name_group"
        if len(matches) >= 2:
            return None, "ambiguous"
        return None, "none"

    @app.route("/api/debug/cooks", methods=["GET"])
    def debug_cooks():
        """調理職員の生設定を可視化（診断用・読み取り専用）。"""
        allowed = {}
        for ap in StaffAllowedPattern.query.all():
            allowed.setdefault(ap.staff_id, []).append(ap.assignment_code)
        offs = {}
        for r in DayOffRequest.query.all():
            offs.setdefault(r.staff_id, []).append(r.date.isoformat())
        out = []
        for s in _ordered_staff(Staff.query.filter_by(staff_group="cooking")).all():
            out.append({
                "id": s.id,
                "name": s.name,
                "on_leave(休職中)": bool(s.on_leave),
                "available_days(勤務可能曜日)": s.available_days or "(空)",
                "fixed_days_off(勤務不可曜日)": s.fixed_days_off or "(なし)",
                "min_days_per_week(週下限)": getattr(s, "min_days_per_week", 0),
                "max_days_per_week(週上限)": s.max_days_per_week,
                "cooking_experience(経験)": s.cooking_experience or "(未設定)",
                "allowed_patterns(許可)": allowed.get(s.id, "(制限なし=全許可)"),
                "day_off_requests(希望休)": offs.get(s.id, []),
            })
        return jsonify(out)

    @app.route("/api/staff/import-csv", methods=["POST"])
    def staff_import_csv():
        """職員一覧をCSVから一括取り込み（全置き換え / 差分）。"""
        mode = request.form.get("mode", "merge")
        file = request.files.get("file")
        if not file or not file.filename:
            flash("CSVファイルを選択してください。", "error")
            return redirect(url_for("staff_list"))

        try:
            raw = file.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                raw = file.read().decode("cp932")  # Excel(Shift_JIS)保存にも対応
            except Exception:
                flash("CSVの文字コードを読み取れませんでした（UTF-8で保存してください）。", "error")
                return redirect(url_for("staff_list"))

        reader = csv.DictReader(io.StringIO(raw))
        if not reader.fieldnames or "name" not in [h.strip() for h in reader.fieldnames]:
            flash("CSVヘッダーに『name』列がありません。見本CSVをダウンロードして列を合わせてください。", "error")
            return redirect(url_for("staff_list"))

        rows = []
        for r in reader:
            rows.append({(k or "").strip(): (v or "") for k, v in r.items()})

        added = updated = skipped = 0
        unknown_quals: set[str] = set()
        errors: list[str] = []

        try:
            if mode == "replace":
                # 全置き換え: 既存職員と、その依存データを全削除。
                # ※ Query.delete() は ORM のカスケードを発火しないため、
                #   生成シフト・休み希望・資格・許可パターン・警告を明示的に削除する。
                GeneratedShift.query.delete()
                ShiftWarning.query.delete()
                DayOffRequest.query.delete()
                StaffWorkableDate.query.delete()
                StaffQualification.query.delete()
                StaffAllowedPattern.query.delete()
                Staff.query.delete()
                db.session.flush()

            for idx, row in enumerate(rows, start=2):  # 2=ヘッダーの次の行
                name = (row.get("name") or "").strip()
                if not name:
                    skipped += 1
                    continue

                target = None
                if mode == "merge":
                    group = _normalize_staff_group(row.get("staff_group", "care"))
                    target, status = _find_merge_target(row, name, group)
                    if status == "ambiguous":
                        group_label = "調理" if group == "cooking" else "ケア"
                        errors.append(
                            f"{idx}行目: 「{name}」({group_label}) が既存に複数いるため突合できませんでした。"
                            f"スキップしました。id列で対象を指定してください。"
                        )
                        skipped += 1
                        continue

                if target is None:
                    target = Staff()
                    _apply_csv_scalars(target, row)  # name 等を先に設定してから
                    db.session.add(target)
                    db.session.flush()               # id採番（NOT NULL を満たした状態で）
                    added += 1
                else:
                    _apply_csv_scalars(target, row)
                    updated += 1
                unknown = _apply_csv_qualifications(target, row)
                unknown_quals.update(unknown)
                bad_dates = _apply_csv_workable_dates(target, row)
                if bad_dates:
                    errors.append(f"{idx}行目: 不正な日付を無視しました: {', '.join(bad_dates)}")

            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.error("CSV取り込み中にエラーが発生しました", exc_info=True)
            flash("CSV取り込み中にエラーが発生しました。内容を確認してください。", "error")
            return redirect(url_for("staff_list"))

        msg = f"CSV取り込み完了（{'全置き換え' if mode == 'replace' else '差分'}）: 追加{added}・更新{updated}・スキップ{skipped}。"
        if unknown_quals:
            msg += f" 未知の資格は無視しました: {', '.join(sorted(unknown_quals))}。"
        flash(msg, "success")
        for e in errors[:10]:
            flash(e, "error")
        return redirect(url_for("staff_list"))

    # -----------------------------------------------------------------
    # API ルート — 休み希望
    # -----------------------------------------------------------------
    @app.route("/api/staff/<int:staff_id>/dayoff", methods=["POST"])
    def api_dayoff_create(staff_id):
        """休み希望の追加"""
        Staff.query.get_or_404(staff_id)
        data = request.get_json()
        if not data or "date" not in data:
            return jsonify({"error": "date は必須です"}), 400

        try:
            req_date = datetime.strptime(data["date"], "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"error": "日付の形式が正しくありません (YYYY-MM-DD)"}), 400

        existing = DayOffRequest.query.filter_by(staff_id=staff_id, date=req_date).first()
        if existing:
            return jsonify({"error": "この日付の休み希望は既に登録されています"}), 409

        day_off = DayOffRequest(staff_id=staff_id, date=req_date,
                                created_at=_now_jst(), created_by="admin")
        db.session.add(day_off)
        db.session.commit()
        return jsonify(day_off.to_dict()), 201

    @app.route("/api/staff/<int:staff_id>/dayoff/<int:dayoff_id>", methods=["DELETE"])
    def api_dayoff_delete(staff_id, dayoff_id):
        """休み希望の削除"""
        day_off = DayOffRequest.query.filter_by(id=dayoff_id, staff_id=staff_id).first_or_404()
        db.session.delete(day_off)
        db.session.commit()
        return jsonify({"message": "削除しました"}), 200

    @app.route("/api/staff/<int:staff_id>/dayoffs", methods=["GET"])
    def api_dayoff_list(staff_id):
        """休み希望一覧"""
        Staff.query.get_or_404(staff_id)
        day_offs = (
            DayOffRequest.query.filter_by(staff_id=staff_id)
            .order_by(DayOffRequest.date)
            .all()
        )
        return jsonify([d.to_dict() for d in day_offs])

    # -----------------------------------------------------------------
    # API ルート — 出勤可能日（whitelist）
    # -----------------------------------------------------------------
    @app.route("/api/staff/<int:staff_id>/workable-date", methods=["POST"])
    def api_workable_date_create(staff_id):
        """出勤可能日の追加"""
        Staff.query.get_or_404(staff_id)
        data = request.get_json()
        if not data or "date" not in data:
            return jsonify({"error": "date は必須です"}), 400
        try:
            d = datetime.strptime(data["date"], "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"error": "日付の形式が正しくありません (YYYY-MM-DD)"}), 400

        existing = StaffWorkableDate.query.filter_by(staff_id=staff_id, date=d).first()
        if existing:
            return jsonify({"error": "この日付は既に登録されています"}), 409

        wd = StaffWorkableDate(staff_id=staff_id, date=d,
                               created_at=_now_jst(), created_by="admin")
        db.session.add(wd)
        db.session.commit()
        return jsonify(wd.to_dict()), 201

    @app.route("/api/staff/<int:staff_id>/workable-date/<int:wd_id>", methods=["DELETE"])
    def api_workable_date_delete(staff_id, wd_id):
        """出勤可能日の削除"""
        wd = StaffWorkableDate.query.filter_by(id=wd_id, staff_id=staff_id).first_or_404()
        db.session.delete(wd)
        db.session.commit()
        return jsonify({"message": "削除しました"}), 200

    @app.route("/api/staff/<int:staff_id>/workable-mode", methods=["POST"])
    def api_workable_mode_update(staff_id):
        """出勤可能日の扱いを切り替える（only=その日だけ / extra=通常に加えて出勤）。"""
        staff = Staff.query.get_or_404(staff_id)
        data = request.get_json(silent=True) or {}
        mode = (data.get("mode") or request.form.get("mode") or "").strip()
        if mode not in ("only", "extra"):
            return jsonify({"error": "mode は only / extra のいずれかです"}), 400
        staff.workable_dates_mode = mode
        db.session.commit()
        return jsonify({"staff_id": staff_id, "workable_dates_mode": mode}), 200

    @app.route("/api/staff/<int:staff_id>/workable-dates", methods=["GET"])
    def api_workable_date_list(staff_id):
        """出勤可能日一覧"""
        Staff.query.get_or_404(staff_id)
        dates = (
            StaffWorkableDate.query.filter_by(staff_id=staff_id)
            .order_by(StaffWorkableDate.date)
            .all()
        )
        return jsonify([w.to_dict() for w in dates])

    # -----------------------------------------------------------------
    # API ルート — 職員本人が出す希望（休み希望・出勤可能日）
    #   ユーザー依頼 2026-09:「シフト個人のIDから 出勤不可の日、または
    #   出勤可能な日 登録出来るようにして シフト作成へ連動したい」。
    #   保存先は管理画面と同じテーブルなので、そのままシフト作成に効く。
    # -----------------------------------------------------------------
    def _my_requests_payload(staff, year, month):
        """その職員・その月の希望をまとめて返す（画面はこれだけで描ける）。"""
        first = date(year, month, 1)
        last = date(year, month, calendar.monthrange(year, month)[1])
        offs = (
            DayOffRequest.query.filter(
                DayOffRequest.staff_id == staff.id,
                DayOffRequest.date >= first, DayOffRequest.date <= last)
            .order_by(DayOffRequest.date).all()
        )
        works = (
            StaffWorkableDate.query.filter(
                StaffWorkableDate.staff_id == staff.id,
                StaffWorkableDate.date >= first, StaffWorkableDate.date <= last)
            .order_by(StaffWorkableDate.date).all()
        )
        deadline = _request_deadline_at(year, month)
        sub = _submission_row(staff.id, year, month)
        return {
            "staff_id": staff.id,
            "staff_name": staff.name,
            "year": year,
            "month": month,
            "mode": getattr(staff, "workable_dates_mode", "only") or "only",
            "deadline": format_jst(deadline),
            "closed": _requests_closed(year, month),
            "day_offs": [d.to_dict() for d in offs],
            "workable_dates": [w.to_dict() for w in works],
            # 提出（希望が0件でも「希望なしで提出」できる）
            "submit_state": sub.state() if sub else "none",
            "submitted_at": format_jst(sub.submitted_at) if sub else "",
        }

    @app.route("/api/my-shift-requests/<int:year>/<int:month>", methods=["GET"])
    def api_my_requests_get(year, month):
        """自分のその月の希望（休み希望・出勤可能日）と締め切りを返す。"""
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400
        sid = _my_staff_id()
        if not sid:
            return jsonify({"error": "個人のアカウントでログインしてください"}), 403
        staff = Staff.query.get(sid)
        if staff is None:
            return jsonify({"error": "職員が見つかりません"}), 404
        return jsonify(_my_requests_payload(staff, year, month))

    @app.route("/api/my-shift-requests", methods=["POST"])
    def api_my_requests_update():
        """自分の希望を1日ぶん足す／消す。

        {"kind": "dayoff" | "workable", "date": "2026-10-05",
         "action": "add" | "remove"}

        締め切りを過ぎた月は、この画面からは足すことも消すこともできない
        （管理側の画面からはいつでも直せる）。
        """
        sid = _my_staff_id()
        if not sid:
            return jsonify({"error": "個人のアカウントでログインしてください"}), 403
        staff = Staff.query.get(sid)
        if staff is None:
            return jsonify({"error": "職員が見つかりません"}), 404

        data = request.get_json(silent=True) or {}
        kind = (data.get("kind") or "").strip()
        action = (data.get("action") or "add").strip()
        if kind not in ("dayoff", "workable"):
            return jsonify({"error": "kind は dayoff / workable のいずれかです"}), 400
        if action not in ("add", "remove"):
            return jsonify({"error": "action は add / remove のいずれかです"}), 400
        try:
            d = datetime.strptime(str(data.get("date")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return jsonify({"error": "日付が正しくありません"}), 400

        if _requests_closed(d.year, d.month):
            deadline = format_jst(_request_deadline_at(d.year, d.month))
            return jsonify({
                "error": "{}月分の希望は{}で締め切りました。"
                         "変更したいときは担当者にご連絡ください。".format(
                             d.month, deadline),
                "closed": True,
            }), 409

        model = DayOffRequest if kind == "dayoff" else StaffWorkableDate
        existing = model.query.filter_by(staff_id=staff.id, date=d).first()
        if action == "remove":
            if existing is not None:
                db.session.delete(existing)
                _mark_requests_changed(staff.id, d.year, d.month)
                db.session.commit()
        else:
            if existing is None:
                db.session.add(model(
                    staff_id=staff.id, date=d,
                    created_at=_now_jst(), created_by="staff",
                ))
                _mark_requests_changed(staff.id, d.year, d.month)
                db.session.commit()
        return jsonify(_my_requests_payload(staff, d.year, d.month))

    @app.route("/api/my-shift-requests/mode", methods=["POST"])
    def api_my_requests_mode():
        """自分の「出勤可能日の扱い」を切り替える（only=限定 / extra=追加・振替）。

        {"mode": "only" | "extra", "year": 2026, "month": 10}
        year/month は締め切り判定にだけ使う（扱い自体は月をまたいで共通）。
        """
        sid = _my_staff_id()
        if not sid:
            return jsonify({"error": "個人のアカウントでログインしてください"}), 403
        staff = Staff.query.get(sid)
        if staff is None:
            return jsonify({"error": "職員が見つかりません"}), 404

        data = request.get_json(silent=True) or {}
        mode = (data.get("mode") or "").strip()
        if mode not in ("only", "extra"):
            return jsonify({"error": "mode は only / extra のいずれかです"}), 400
        year = safe_int(data.get("year"), 0)
        month = safe_int(data.get("month"), 0)
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400
        if _requests_closed(year, month):
            return jsonify({
                "error": "{}月分の希望は締め切りました。".format(month),
                "closed": True,
            }), 409
        staff.workable_dates_mode = mode
        _mark_requests_changed(staff.id, year, month)
        db.session.commit()
        return jsonify(_my_requests_payload(staff, year, month))

    @app.route("/api/my-shift-requests/submit", methods=["POST"])
    def api_my_requests_submit():
        """「この内容で提出する」。希望が0件でも押せる（＝希望なしの提出）。

        {"year": 2026, "month": 10}

        ユーザー依頼 2026-09:「希望なしでも 提出ボタン作って」。
        これが無いと、事務所から見て「まだ出していない人」と
        「希望なしの人」の区別がつかない。
        """
        sid = _my_staff_id()
        if not sid:
            return jsonify({"error": "個人のアカウントでログインしてください"}), 403
        staff = Staff.query.get(sid)
        if staff is None:
            return jsonify({"error": "職員が見つかりません"}), 404

        data = request.get_json(silent=True) or {}
        year = safe_int(data.get("year"), 0)
        month = safe_int(data.get("month"), 0)
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400
        if _requests_closed(year, month):
            return jsonify({
                "error": "{}月分は締め切りました。".format(month),
                "closed": True,
            }), 409

        row = _submission_row(sid, year, month, create=True)
        row.submitted_at = _now_jst()
        db.session.commit()
        return jsonify(_my_requests_payload(staff, year, month))

    # -----------------------------------------------------------------
    # API ルート — 希望提出の締め切り（管理側）
    #   ユーザー依頼 2026-09:「締め切り設定できるようにしたい」
    # -----------------------------------------------------------------
    @app.route("/api/request-deadline/<int:year>/<int:month>", methods=["GET"])
    def api_request_deadline_get(year, month):
        """その月の締め切りと、職員ごとの提出状況を返す（管理画面用）。"""
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400
        row = RequestDeadline.query.filter_by(year=year, month=month).first()
        first = date(year, month, 1)
        last = date(year, month, calendar.monthrange(year, month)[1])

        off_map, work_map = {}, {}
        for r in DayOffRequest.query.filter(
                DayOffRequest.date >= first, DayOffRequest.date <= last).all():
            off_map.setdefault(r.staff_id, []).append(r)
        for r in StaffWorkableDate.query.filter(
                StaffWorkableDate.date >= first,
                StaffWorkableDate.date <= last).all():
            work_map.setdefault(r.staff_id, []).append(r)

        sub_map = {
            r.staff_id: r for r in RequestSubmission.query.filter_by(
                year=year, month=month).all()
        }

        rows = []
        for st in _ordered_staff().all():
            if not _is_staff_active_in_month(st, year, month):
                continue
            offs = off_map.get(st.id, [])
            works = work_map.get(st.id, [])
            stamps = [r.created_at for r in (offs + works) if r.created_at]
            sub = sub_map.get(st.id)
            rows.append({
                "staff_id": st.id,
                "name": st.name,
                "login_id": st.login_id or "",
                "day_off_count": len(offs),
                "workable_count": len(works),
                "mode": getattr(st, "workable_dates_mode", "only") or "only",
                # 本人が出したものが1件でもあれば「本人提出」
                "submitted_by_staff": any(
                    (r.created_by or "admin") == "staff" for r in (offs + works)),
                "last_submitted_at": format_jst(max(stamps)) if stamps else "",
                # 「この内容で提出する」を押したか（希望0件でも押せる）
                "submit_state": sub.state() if sub else "none",
                "submitted_at": format_jst(sub.submitted_at) if sub else "",
                # 職員本人がログインして出せる人かどうか（未提出を追うときの目印）
                "can_login": bool(st.login_id and st.login_password_hash),
            })
        return jsonify({
            "year": year, "month": month,
            "deadline": format_jst(row.deadline_at) if row else "",
            "deadline_input": (
                row.deadline_at.strftime("%Y-%m-%dT%H:%M") if row else ""),
            "closed": _requests_closed(year, month),
            "submitted_count": sum(
                1 for r in rows if r["submit_state"] != "none"),
            "staff": rows,
        })

    @app.route("/api/request-deadline/<int:year>/<int:month>", methods=["POST"])
    def api_request_deadline_set(year, month):
        """その月の締め切りを決める／消す。

        {"deadline": "2026-09-20T17:00"} … 設定
        {"deadline": ""}                 … 締め切り無しに戻す
        """
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400
        data = request.get_json(silent=True) or {}
        raw = (data.get("deadline") or "").strip()
        row = RequestDeadline.query.filter_by(year=year, month=month).first()
        if not raw:
            if row is not None:
                db.session.delete(row)
                db.session.commit()
            return jsonify({"year": year, "month": month, "deadline": "",
                            "deadline_input": "", "closed": False})
        try:
            at = datetime.strptime(raw[:16], "%Y-%m-%dT%H:%M")
        except ValueError:
            return jsonify({"error": "締め切りの日時が正しくありません"}), 400
        if row is None:
            row = RequestDeadline(year=year, month=month, deadline_at=at)
            db.session.add(row)
        else:
            row.deadline_at = at
        row.updated_at = _now_jst()
        db.session.commit()
        return jsonify({
            "year": year, "month": month,
            "deadline": format_jst(at),
            "deadline_input": at.strftime("%Y-%m-%dT%H:%M"),
            "closed": _requests_closed(year, month),
        })

    # -----------------------------------------------------------------
    # API ルート — シフト設定
    # -----------------------------------------------------------------
    @app.route("/api/settings", methods=["POST"])
    def settings_update():
        """シフト条件設定の更新"""
        s = ShiftSettings.query.first()
        if s is None:
            s = ShiftSettings()
            db.session.add(s)

        # デイの最低/最大配置人数は「曜日ごとの介護配置人数」に統合したためフォームから削除。
        #   既存値は曜日設定が空の曜日のフォールバックとしてそのまま残す。
        if "min_day_service" in request.form:
            s.min_day_service = safe_int(request.form.get("min_day_service"), 4)
        s.min_visit_am = safe_int(request.form.get("min_visit_am"), 1)
        s.min_visit_pm = safe_int(request.form.get("min_visit_pm"), 1)
        # 依頼文35: 兼務者最低人数(min_dual_assignment)は削除（フォーム保存しない）。
        s.min_early_staff = safe_int(request.form.get("min_early_staff"), 1)
        s.min_late_staff = safe_int(request.form.get("min_late_staff"), 1)
        s.closed_days = ",".join(request.form.getlist("closed_days"))
        # 休業日（日付指定・主に年末年始）。YYYY-MM-DD のみ受け付け、重複除去して昇順保存。
        _closed_dates = set()
        for _raw in request.form.getlist("closed_dates"):
            _raw = (_raw or "").strip()
            if not _raw:
                continue
            try:
                _closed_dates.add(datetime.strptime(_raw, "%Y-%m-%d").date().isoformat())
            except ValueError:
                continue  # 不正な日付は黙って捨てる（フォームは date 入力なので通常起きない）
        s.closed_dates = ",".join(sorted(_closed_dates))
        # 日曜と同じ扱いの日（日付指定）。カンマ・空白・改行区切りで受け付ける。
        _sun_like = set()
        for _raw in re.split(r"[\s,、]+", request.form.get("sunday_like_dates", "") or ""):
            if not _raw:
                continue
            try:
                _sun_like.add(datetime.strptime(_raw.replace("/", "-"), "%Y-%m-%d").date().isoformat())
            except ValueError:
                continue
        s.sunday_like_dates = ",".join(sorted(_sun_like))
        # --- 階別の営業曜日（これが設定の正）---
        def _form_dows(field):
            return sorted({
                int(x) for x in request.form.getlist(field)
                if x.strip().isdigit() and 0 <= int(x) <= 6
            })

        _f3_ds = _form_dows("floor3_day_service_days")
        _f3_v = _form_dows("floor3_visit_days")
        _f2_ds = _form_dows("floor2_day_service_days")
        _f2_v = _form_dows("floor2_visit_days")
        _ext_ds = _form_dows("external_day_service_days")
        s.floor3_day_service_days = ",".join(str(i) for i in _f3_ds)
        s.floor3_visit_days = ",".join(str(i) for i in _f3_v)
        s.floor2_day_service_days = ",".join(str(i) for i in _f2_ds)
        s.floor2_visit_days = ",".join(str(i) for i in _f2_v)
        s.external_day_service_days = ",".join(str(i) for i in _ext_ds)

        # --- 派生値（シフト自動作成が参照する）---
        #   デイ／訪問の営業曜日は 2階∪3階。外部デイは内部人員が不要なので含めない。
        #   no_day_service_days（デイ人員を緩和する曜日）はデイ営業日の裏返し。
        _ds_days = sorted(set(_f3_ds) | set(_f2_ds))
        _v_days = sorted(set(_f3_v) | set(_f2_v))
        s.day_service_operating_days = ",".join(str(i) for i in _ds_days)
        s.visit_operating_days = ",".join(str(i) for i in _v_days)
        s.no_day_service_days = ",".join(str(i) for i in range(7) if i not in _ds_days)
        # --- 曜日ごとの介護配置人数（その日出勤する介護職員の総数・看護師/PT除く）---
        #   care_min_wd_0..6 / care_max_wd_0..6。空欄はその曜日「指定なし」。
        def _form_wd_counts(prefix):
            vals = []
            any_set = False
            for wd in range(7):
                raw = (request.form.get(f"{prefix}_{wd}", "") or "").strip()
                if raw == "":
                    vals.append("")
                    continue
                n = safe_int(raw, None)
                if n is None or n < 0:
                    vals.append("")
                    continue
                any_set = True
                vals.append(str(n))
            return ",".join(vals) if any_set else ""

        s.care_min_by_weekday = _form_wd_counts("care_min_wd")
        s.care_max_by_weekday = _form_wd_counts("care_max_wd")
        s.min_cooking_staff = safe_int(request.form.get("min_cooking_staff"), 1)
        # 「調理 引き継ぎ時間帯の重複人数」は撤廃（ユーザー依頼 2026-08）
        s.min_cooking_overlap = 0
        s.breakfast_off_start = (request.form.get("breakfast_off_start", "") or "").strip()
        s.breakfast_off_end = (request.form.get("breakfast_off_end", "") or "").strip()
        s.am_preferred_gender = request.form.get("am_preferred_gender", "")
        s.phone_duty_enabled = "phone_duty_enabled" in request.form
        s.oncall_requires_work = "oncall_requires_work" in request.form
        # 共通の閲覧アカウント(staff)を使うか。OFFにすると職員ごとのログインだけになる
        #   （ユーザー依頼 2026-08:「パスワード1人ずつにしたら？」）
        #   チェックボックスは「送信されなければ OFF」なので、設定画面から来た
        #   投稿（hidden の目印つき）のときだけ書き換える。目印のない部分的な
        #   保存で、うっかり共通ログインが止まらないようにするため。
        if "shared_viewer_login_present" in request.form:
            s.shared_viewer_login_enabled = "shared_viewer_login_enabled" in request.form
        # 閲覧専用ページのパスワード（空欄＝変更なし／「解除」で無効化）
        _vp = (request.form.get("viewer_password") or "").strip()
        if "viewer_password_clear" in request.form:
            s.viewer_password_hash = ""
        elif _vp:
            s.viewer_password_hash = generate_password_hash(_vp)
        # 役員用のパスワード（空欄＝変更なし／「解除」で無効化）
        _ep = (request.form.get("exec_password") or "").strip()
        if "exec_password_clear" in request.form:
            s.exec_password_hash = ""
        elif _ep:
            s.exec_password_hash = generate_password_hash(_ep)
        # 事務用のパスワード（空欄＝変更なし／「解除」で無効化）
        _op = (request.form.get("office_password") or "").strip()
        if "office_password_clear" in request.form:
            s.office_password_hash = ""
        elif _op:
            s.office_password_hash = generate_password_hash(_op)
        s.phone_duty_max_consecutive = safe_int(request.form.get("phone_duty_max_consecutive"), 1)
        s.min_staff_at_9 = safe_int(request.form.get("min_staff_at_9"), 4)
        s.min_staff_at_15 = safe_int(request.form.get("min_staff_at_15"), 4)
        s.male_am_constraint_mode = request.form.get("male_am_constraint_mode", "hard")
        if "max_day_service" in request.form:
            s.max_day_service = safe_int(request.form.get("max_day_service"), 0)
        # 依頼文35: 相談員ローテーション(counselor_desk_enabled / counselor_desk_count)は削除。
        # 調理 新人×ベテランのペア成立回数の目標値（依頼文28・0=無効）
        s.cooking_pair_target = max(0, safe_int(request.form.get("cooking_pair_target"), 0))
        # 相談員の介護業務参加モード（依頼文32・off/soft/hard、既定off）
        _ccm = (request.form.get("counselor_care_mode", "off") or "off").strip().lower()
        s.counselor_care_mode = _ccm if _ccm in ("off", "soft", "hard") else "off"
        # 依頼文40: 中介助/外介助の最低人数・連日回避モード・早遅連日回避モード
        s.min_bath_mid = max(0, safe_int(request.form.get("min_bath_mid"), 0))
        s.min_bath_out = max(0, safe_int(request.form.get("min_bath_out"), 0))
        _bram = (request.form.get("bath_role_alt_mode", "off") or "off").strip().lower()
        s.bath_role_alt_mode = _bram if _bram in ("off", "soft", "hard") else "off"
        # 「早番/遅番 連日回避」は廃止（依頼により削除）。
        # 遅番を中介助とするモード（off/soft/hard・既定hard＝従来動作）
        _lam = (request.form.get("late_as_mid_mode", "hard") or "hard").strip().lower()
        s.late_as_mid_mode = _lam if _lam in ("off", "soft", "hard") else "hard"
        # 依頼文41-(1): 遅番×オンコール禁止モード（off/soft/hard、既定off）
        _lom = (request.form.get("late_oncall_mode", "off") or "off").strip().lower()
        s.late_oncall_mode = _lom if _lom in ("off", "soft", "hard") else "off"
        # 依頼文41-(2): 訪問回数の平等化モード（off/soft/hard、既定soft）
        _vfm = (request.form.get("visit_fairness_mode", "soft") or "soft").strip().lower()
        s.visit_fairness_mode = _vfm if _vfm in ("off", "soft", "hard") else "soft"
        s.visit_fairness_max = max(0, safe_int(request.form.get("visit_fairness_max"), 1))
        # 看護師・PT を早番/遅番に入れないか（off/hard、既定hard）
        _nel = (request.form.get("nurse_early_late_mode", "hard") or "hard").strip().lower()
        s.nurse_early_late_mode = _nel if _nel in ("off", "hard") else "hard"
        # 遅番の連日回避モード（off/soft/hard、既定soft）
        _lcm = (request.form.get("late_consecutive_mode", "soft") or "soft").strip().lower()
        s.late_consecutive_mode = _lcm if _lcm in ("off", "soft", "hard") else "soft"
        # 遅番日数の平等化モード（off/soft/hard、既定soft）
        _lfm = (request.form.get("late_fairness_mode", "soft") or "soft").strip().lower()
        s.late_fairness_mode = _lfm if _lfm in ("off", "soft", "hard") else "soft"
        # 依頼文42: 早番の連日回避モード（off/soft/hard、既定soft）
        _ecm = (request.form.get("early_consecutive_mode", "soft") or "soft").strip().lower()
        s.early_consecutive_mode = _ecm if _ecm in ("off", "soft", "hard") else "soft"
        # 依頼文43: 早番日数の平等化モード（off/soft/hard、既定soft）
        _efm = (request.form.get("early_fairness_mode", "soft") or "soft").strip().lower()
        s.early_fairness_mode = _efm if _efm in ("off", "soft", "hard") else "soft"
        # 依頼文43: 早番/遅番平等化の hard 上限 spread（max−min ≤ N、1以上）
        s.early_fairness_max = max(0, safe_int(request.form.get("early_fairness_max"), 1))
        s.late_fairness_max = max(0, safe_int(request.form.get("late_fairness_max"), 1))
        # 依頼文43: オンコール回数の平等化モード（off/soft/hard、既定soft）＋hard上限
        _ofm = (request.form.get("oncall_fairness_mode", "soft") or "soft").strip().lower()
        s.oncall_fairness_mode = _ofm if _ofm in ("off", "soft", "hard") else "soft"
        s.oncall_fairness_max = max(0, safe_int(request.form.get("oncall_fairness_max"), 1))
        # 公休日数の自動算出（法定労働時間ベース）
        s.auto_public_holidays = "auto_public_holidays" in request.form
        s.auto_ph_include_holidays = "auto_ph_include_holidays" in request.form
        try:
            _dwh = float(request.form.get("daily_work_hours", 8.0) or 8.0)
        except (TypeError, ValueError):
            _dwh = 8.0
        s.daily_work_hours = min(24.0, max(0.5, _dwh))
        # アロハハウスアプリ連携。合言葉は画面に出さないので、空欄のまま保存したら今の値を残す
        if "kiroku_gas_url" in request.form:
            s.kiroku_gas_url = _normalize_kiroku_url(
                request.form.get("kiroku_gas_url", ""),
                fallback=(s.kiroku_gas_url or ""),
            )
            _token = (request.form.get("kiroku_gas_token") or "").strip()
            if _token:
                s.kiroku_gas_token = _token[:200]
        db.session.commit()
        flash("条件設定を保存しました。", "success")
        return redirect(url_for("settings"))

    # -----------------------------------------------------------------
    # API ルート — 資格マスタ
    # -----------------------------------------------------------------
    @app.route("/api/qualifications", methods=["GET"])
    def api_qualifications_list():
        """資格一覧"""
        quals = Qualification.query.order_by(Qualification.display_order).all()
        return jsonify([q.to_dict() for q in quals])

    @app.route("/api/qualifications", methods=["POST"])
    def api_qualification_create():
        """資格追加"""
        data = request.get_json()
        if not data or not data.get("name") or not data.get("code"):
            return jsonify({"error": "code と name は必須です"}), 400
        if Qualification.query.filter_by(code=data["code"]).first():
            return jsonify({"error": "このコードは既に使用されています"}), 409
        q = Qualification(
            code=data["code"],
            name=data["name"],
            display_order=data.get("display_order", 0),
        )
        db.session.add(q)
        db.session.commit()
        return jsonify(q.to_dict()), 201

    @app.route("/api/qualifications/<int:qual_id>", methods=["DELETE"])
    def api_qualification_delete(qual_id):
        """資格削除"""
        q = Qualification.query.get_or_404(qual_id)
        db.session.delete(q)
        db.session.commit()
        return jsonify({"message": "削除しました"}), 200

    # -----------------------------------------------------------------
    # API ルート — 駐車枠マスタ（依頼文24）
    # -----------------------------------------------------------------
    @app.route("/api/parking_slots", methods=["GET"])
    def api_parking_slots_list():
        """駐車枠一覧（表示順）"""
        slots = ParkingSlot.query.order_by(ParkingSlot.display_order, ParkingSlot.id).all()
        return jsonify([s.to_dict() for s in slots])

    @app.route("/api/parking_slots", methods=["POST"])
    def api_parking_slot_create():
        """駐車枠の追加"""
        data = request.get_json(silent=True) or {}
        num = str(data.get("slot_number", "")).strip()
        if not num:
            return jsonify({"error": "枠番号は必須です"}), 400
        if ParkingSlot.query.filter_by(slot_number=num).first():
            return jsonify({"error": "この枠番号は既に登録されています"}), 409
        max_order = db.session.query(db.func.max(ParkingSlot.display_order)).scalar()
        s = ParkingSlot(slot_number=num, display_order=(max_order or 0) + 1)
        db.session.add(s)
        db.session.commit()
        return jsonify(s.to_dict()), 201

    @app.route("/api/parking_slots/<int:slot_id>", methods=["PUT"])
    def api_parking_slot_update(slot_id):
        """駐車枠の編集（番号変更）"""
        s = ParkingSlot.query.get_or_404(slot_id)
        data = request.get_json(silent=True) or {}
        num = str(data.get("slot_number", "")).strip()
        if not num:
            return jsonify({"error": "枠番号は必須です"}), 400
        dup = ParkingSlot.query.filter_by(slot_number=num).first()
        if dup and dup.id != slot_id:
            return jsonify({"error": "この枠番号は既に登録されています"}), 409
        s.slot_number = num
        db.session.commit()
        return jsonify(s.to_dict()), 200

    @app.route("/api/parking_slots/<int:slot_id>", methods=["DELETE"])
    def api_parking_slot_delete(slot_id):
        """駐車枠の削除"""
        s = ParkingSlot.query.get_or_404(slot_id)
        db.session.delete(s)
        db.session.commit()
        return jsonify({"message": "削除しました"}), 200

    # -----------------------------------------------------------------
    # API ルート — 配置ルール
    # -----------------------------------------------------------------
    @app.route("/api/placement_rules", methods=["GET"])
    def api_placement_rules_list():
        """配置ルール一覧"""
        rules = PlacementRule.query.order_by(PlacementRule.id).all()
        return jsonify([r.to_dict() for r in rules])

    @app.route("/api/placement_rules", methods=["POST"])
    def api_placement_rule_create():
        """配置ルール追加"""
        data = request.get_json()
        if not data or not data.get("name"):
            return jsonify({"error": "name は必須です"}), 400
        # 適用時間帯は時刻入力（time_start/time_end）が主。period は時刻から分類して同期。
        time_start = (data.get("time_start", "") or "").strip()
        time_end = (data.get("time_end", "") or "").strip()
        period = _period_from_time_window(time_start, time_end) or data.get("period", "all")
        rule = PlacementRule(
            name=data["name"],
            rule_type=data.get("rule_type", "qualification_min"),
            target_qualification_ids_json=json.dumps(data.get("target_qualification_ids", [])),
            target_gender=data.get("target_gender", ""),
            period=period,
            time_start=time_start,
            time_end=time_end,
            min_count=data.get("min_count", 1),
            is_hard=data.get("is_hard", True),
            penalty_weight=data.get("penalty_weight", 100),
            apply_weekdays=data.get("apply_weekdays", "0,1,2,3,4,5,6"),
            is_active=data.get("is_active", True),
        )
        db.session.add(rule)
        db.session.commit()
        return jsonify(rule.to_dict()), 201

    @app.route("/api/placement_rules/<int:rule_id>", methods=["PUT"])
    def api_placement_rule_update(rule_id):
        """配置ルール更新"""
        rule = PlacementRule.query.get_or_404(rule_id)
        data = request.get_json(silent=True)
        if not data:
            return jsonify({"error": "JSONボディが不正です"}), 400
        if data.get("name") is not None:
            rule.name = data["name"]
        if data.get("rule_type") is not None:
            rule.rule_type = data["rule_type"]
        if data.get("target_qualification_ids") is not None:
            rule.target_qualification_ids_json = json.dumps(data["target_qualification_ids"])
        if data.get("target_gender") is not None:
            rule.target_gender = data["target_gender"]
        if data.get("period") is not None:
            rule.period = data["period"]
        # 適用時間帯（時刻入力）。指定があれば time_start/end を更新し period も同期。
        if data.get("time_start") is not None:
            rule.time_start = (data["time_start"] or "").strip()
        if data.get("time_end") is not None:
            rule.time_end = (data["time_end"] or "").strip()
        if data.get("time_start") is not None or data.get("time_end") is not None:
            derived = _period_from_time_window(rule.time_start, rule.time_end)
            if derived:
                rule.period = derived
        if data.get("min_count") is not None:
            rule.min_count = data["min_count"]
        if data.get("is_hard") is not None:
            rule.is_hard = data["is_hard"]
        if data.get("penalty_weight") is not None:
            rule.penalty_weight = data["penalty_weight"]
        if data.get("is_active") is not None:
            rule.is_active = data["is_active"]
        if data.get("apply_weekdays") is not None:
            rule.apply_weekdays = data["apply_weekdays"]
        db.session.commit()
        return jsonify(rule.to_dict())

    @app.route("/api/placement_rules/<int:rule_id>", methods=["DELETE"])
    def api_placement_rule_delete(rule_id):
        """配置ルール削除"""
        rule = PlacementRule.query.get_or_404(rule_id)
        db.session.delete(rule)
        db.session.commit()
        return jsonify({"message": "削除しました"}), 200

    # -----------------------------------------------------------------
    # API ルート — 調理組み合わせルール
    # -----------------------------------------------------------------
    @app.route("/api/cooking_combo_rules", methods=["GET"])
    def api_cooking_combo_list():
        """調理組み合わせルール一覧"""
        rules = CookingComboRule.query.order_by(CookingComboRule.id).all()
        return jsonify([r.to_dict() for r in rules])

    @app.route("/api/cooking_combo_rules/<int:rule_id>", methods=["PUT"])
    def api_cooking_combo_update(rule_id):
        """調理組み合わせルール更新"""
        rule = CookingComboRule.query.get_or_404(rule_id)
        data = request.get_json(silent=True)
        if not data:
            return jsonify({"error": "JSONボディが不正です"}), 400
        if data.get("is_active") is not None:
            rule.is_active = data["is_active"]
        if data.get("allowed_patterns") is not None:
            rule.allowed_patterns_json = json.dumps(data["allowed_patterns"])
        if data.get("name") is not None:
            rule.name = data["name"]
        db.session.commit()
        return jsonify(rule.to_dict())

    @app.route("/api/cooking_combo_rules", methods=["POST"])
    def api_cooking_combo_create():
        """調理組み合わせ（1組=1行）を追加。allowed_patterns=種類コードのフラットリスト。"""
        data = request.get_json(silent=True) or {}
        patterns = data.get("allowed_patterns") or []
        if not isinstance(patterns, list) or not patterns:
            return jsonify({"error": "含める種類を1つ以上選択してください"}), 400
        rule = CookingComboRule(
            name=(data.get("name") or "").strip() or "新しい組み合わせ",
            allowed_patterns_json=json.dumps(patterns),
            is_active=data.get("is_active", True),
        )
        db.session.add(rule)
        db.session.commit()
        return jsonify(rule.to_dict()), 201

    @app.route("/api/cooking_combo_rules/<int:rule_id>", methods=["DELETE"])
    def api_cooking_combo_delete(rule_id):
        """調理組み合わせ行を削除。"""
        rule = CookingComboRule.query.get_or_404(rule_id)
        db.session.delete(rule)
        db.session.commit()
        return jsonify({"message": "削除しました"})

    # -----------------------------------------------------------------
    # API ルート — 調理シフト種類マスタ（ShiftPattern staff_group='cooking'）
    # -----------------------------------------------------------------
    @app.route("/api/cooking_types", methods=["GET"])
    def api_cooking_types_list():
        rows = (ShiftPattern.query.filter_by(staff_group="cooking")
                .order_by(ShiftPattern.display_order).all())
        return jsonify([r.to_dict() for r in rows])

    @app.route("/api/cooking_types", methods=["POST"])
    def api_cooking_type_create():
        """調理シフト種類を追加（コードは cooking_N を自動採番）。"""
        data = request.get_json(silent=True) or {}
        label = (data.get("label") or "").strip()
        start = (data.get("start_time") or "").strip()
        end = (data.get("end_time") or "").strip()
        if not label or not start or not end:
            return jsonify({"error": "名前・出勤時刻・退勤時刻は必須です"}), 400
        # 既存 cooking_N の最大Nの次を採番
        max_n = 0
        for p in ShiftPattern.query.filter_by(staff_group="cooking").all():
            m = re.match(r"^cooking_(\d+)$", p.code or "")
            if m:
                max_n = max(max_n, int(m.group(1)))
        code = f"cooking_{max_n + 1}"
        max_order = db.session.query(db.func.max(ShiftPattern.display_order)).scalar() or 0
        p = ShiftPattern(
            code=code, staff_group="cooking", label=label,
            start_time=start, end_time=end, has_break=False, break_minutes=0,
            display_order=max_order + 1, period="full", covers_am=True, covers_pm=True,
            counts_as_cooking=bool(data.get("counts_as_cooking", True)),
        )
        db.session.add(p)
        db.session.commit()
        return jsonify(p.to_dict()), 201

    @app.route("/api/cooking_types/<int:type_id>", methods=["PUT"])
    def api_cooking_type_update(type_id):
        """調理シフト種類の名前・時刻を編集（コードは不変）。"""
        p = ShiftPattern.query.get_or_404(type_id)
        if p.staff_group != "cooking":
            return jsonify({"error": "調理種類ではありません"}), 400
        data = request.get_json(silent=True) or {}
        if data.get("label") is not None:
            p.label = (data["label"] or "").strip() or p.label
        if data.get("start_time") is not None:
            p.start_time = (data["start_time"] or "").strip()
        if data.get("end_time") is not None:
            p.end_time = (data["end_time"] or "").strip()
        if data.get("counts_as_cooking") is not None:
            p.counts_as_cooking = bool(data["counts_as_cooking"])
        db.session.commit()
        return jsonify(p.to_dict())

    @app.route("/api/cooking_types/<int:type_id>", methods=["DELETE"])
    def api_cooking_type_delete(type_id):
        """調理シフト種類を削除（組み合わせで使用中なら拒否）。"""
        p = ShiftPattern.query.get_or_404(type_id)
        if p.staff_group != "cooking":
            return jsonify({"error": "調理種類ではありません"}), 400
        for r in CookingComboRule.query.all():
            try:
                pats = json.loads(r.allowed_patterns_json or "[]")
            except (ValueError, TypeError):
                pats = []
            flat = []
            for g in (pats if (pats and all(isinstance(x, list) for x in pats)) else [pats]):
                flat.extend(g if isinstance(g, list) else [g])
            if p.code in flat:
                return jsonify({"error": f"組み合わせ「{r.name}」で使用中のため削除できません"}), 409
        db.session.delete(p)
        db.session.commit()
        return jsonify({"message": "削除しました"})

    # -----------------------------------------------------------------
    # API ルート — 勤務時間マスタ（介護看護）
    #   ユーザー依頼 2026-09:「勤務時間を追加する場所を作って。時間が流動的に
    #   変わるから、介護看護 何時から何時、で入れるとシフト作成の場所に出てきて、
    #   ドラッグして変えられるようにして」。
    #   続き:「日曜日営業になった。7時半から13時、30分休憩、そのあと17時から19時まで。
    #   1人の人が担当」→ 中抜け勤務（2つめの時間帯）と休憩の分数も持てるようにした。
    # -----------------------------------------------------------------
    _TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")

    def _clean_time(raw):
        """フォームの時刻を "H:MM" 形式に整える。読めなければ None。"""
        t = (raw or "").strip()
        if not _TIME_RE.match(t):
            return None
        hh, mm = t.split(":")
        return f"{int(hh):02d}:{mm}"

    def _work_time_error(slot):
        """勤務時間の中身がおかしくないか見る。問題なければ None。"""
        if slot.start_time >= slot.end_time:
            return "終了時刻は開始時刻より後にしてください"
        if bool(slot.start_time2) != bool(slot.end_time2):
            return "中抜け後の時間は、開始と終了の両方を入れてください"
        if slot.start_time2:
            if slot.start_time2 >= slot.end_time2:
                return "中抜け後の終了時刻は、その開始時刻より後にしてください"
            if slot.start_time2 < slot.end_time:
                return "中抜け後の時間は、1つめの終了時刻より後から始めてください"
        if not (0 <= (slot.break_minutes or 0) <= 480):
            return "休憩は0〜480分の間で入れてください"
        return None

    def _apply_work_time_fields(slot, data, require_times):
        """リクエストの中身を1件へ流し込む。時刻が読めなければエラー文を返す。"""
        if require_times or data.get("label") is not None:
            slot.label = " ".join((data.get("label") or "").split())[:20]
        for field in ("start_time", "end_time"):
            if require_times or data.get(field) is not None:
                value = _clean_time(data.get(field))
                if not value:
                    return "開始時刻と終了時刻を入れてください"
                setattr(slot, field, value)
        # 中抜け後の時間。空文字で送ると「中抜けをやめる」の意味になる。
        for field in ("start_time2", "end_time2"):
            if require_times or data.get(field) is not None:
                raw = (data.get(field) or "").strip()
                if not raw:
                    setattr(slot, field, None)
                    continue
                value = _clean_time(raw)
                if not value:
                    return "中抜け後の時刻の形式が正しくありません"
                setattr(slot, field, value)
        if require_times or data.get("break_minutes") is not None:
            slot.break_minutes = max(0, safe_int(data.get("break_minutes"), 0))
        return None

    @app.route("/api/work-times", methods=["GET"])
    def api_work_times_list():
        return jsonify(_care_time_slot_dicts())

    @app.route("/api/work-times", methods=["POST"])
    def api_work_time_create():
        """勤務時間を1件追加する（名前は省略可＝時刻がそのまま札の文字になる）。"""
        data = request.get_json(silent=True) or {}
        max_order = db.session.query(
            db.func.max(WorkTimeSlot.display_order)).scalar() or 0
        slot = WorkTimeSlot(staff_group="care", display_order=max_order + 1)
        error = _apply_work_time_fields(slot, data, require_times=True)
        if error is None:
            error = _work_time_error(slot)
        if error:
            return jsonify({"error": error}), 400
        db.session.add(slot)
        db.session.commit()
        _sync_care_time_slots()
        return jsonify(slot.to_dict()), 201

    @app.route("/api/work-times/find-or-create", methods=["POST"])
    def api_work_time_find_or_create():
        """マスに打ち込んだ時間の札を返す（2026-12-23 依頼「全員入力で手直し出来るように」）。

        同じ時間・同じ休憩で名前の付いていない札があればそれを使い、無ければ作る。
        名前の付いた札（例「カイテク 8:30-12:30」）は、その人の勤務の意味が変わるので使わない。
        自動作成はこの札を使わない（職員ごとに登録したパターンだけを使う）。
        """
        data = request.get_json(silent=True) or {}
        start = _clean_time(data.get("start_time"))
        end = _clean_time(data.get("end_time"))
        if not start or not end:
            return jsonify({"error": "開始時刻と終了時刻を入れてください"}), 400
        brk = max(0, safe_int(data.get("break_minutes"), 0))
        for slot in WorkTimeSlot.query.filter_by(staff_group="care").all():
            if ((slot.label or "").strip() == "" and slot.start_time == start
                    and slot.end_time == end and not slot.start_time2
                    and (slot.break_minutes or 0) == brk):
                return jsonify(slot.to_dict())
        max_order = db.session.query(
            db.func.max(WorkTimeSlot.display_order)).scalar() or 0
        slot = WorkTimeSlot(staff_group="care", label="", start_time=start, end_time=end,
                            break_minutes=brk, display_order=max_order + 1)
        error = _work_time_error(slot)
        if error:
            return jsonify({"error": error}), 400
        db.session.add(slot)
        db.session.commit()
        _sync_care_time_slots()
        return jsonify(slot.to_dict()), 201

    @app.route("/api/work-times/<int:slot_id>", methods=["PUT"])
    def api_work_time_update(slot_id):
        """勤務時間の名前・時刻を直す（コード=wt_<id> は変わらないので既存シフトは保たれる）。"""
        slot = WorkTimeSlot.query.get_or_404(slot_id)
        data = request.get_json(silent=True) or {}
        error = _apply_work_time_fields(slot, data, require_times=False)
        if error is None:
            error = _work_time_error(slot)
        if error:
            db.session.rollback()
            return jsonify({"error": error}), 400
        db.session.commit()
        _sync_care_time_slots()
        return jsonify(slot.to_dict())

    @app.route("/api/work-times/<int:slot_id>", methods=["DELETE"])
    def api_work_time_delete(slot_id):
        """勤務時間を消す。すでにシフトへ入れてある日があるときは止める。"""
        slot = WorkTimeSlot.query.get_or_404(slot_id)
        used = GeneratedShift.query.filter_by(assignment=slot.code).count()
        if used:
            return jsonify({
                "error": f"この勤務時間はシフト表で{used}件使われているため消せません。"
                         f"先にその日のシフトを別のものへ変えてください。",
            }), 409
        db.session.delete(slot)
        db.session.commit()
        _sync_care_time_slots()
        return jsonify({"message": "削除しました"})

    # -----------------------------------------------------------------
    # API ルート — シフト生成
    # -----------------------------------------------------------------
    @app.route("/api/generate", methods=["POST"])
    def api_generate():
        """シフト生成を実行し結果を DB に保存"""
        if not generate_lock.acquire(blocking=False):
            return jsonify({"error": "シフト生成が既に実行中です。完了までお待ちください。"}), 429

        try:
            return _do_generate()
        finally:
            generate_lock.release()

    def _do_generate():
        data = request.get_json()
        if not data or "year" not in data or "month" not in data:
            return jsonify({"error": "year と month は必須です"}), 400

        try:
            year = int(data["year"])
            month = int(data["month"])
        except (TypeError, ValueError):
            return jsonify({"error": "year と month は整数で指定してください"}), 400

        if month < 1 or month > 12:
            return jsonify({"error": "month は 1〜12 で指定してください"}), 400

        if year < 2000 or year > 2100:
            return jsonify({"error": "year は 2000〜2100 の範囲で指定してください"}), 400

        # 確定済みの月は再生成（上書き）をブロック。確定解除が必要。
        if ShiftConfirmation.query.filter_by(year=year, month=month).first():
            return jsonify({
                "error": "この月は確定済みのため再生成できません。再生成するには先に「確定解除」してください。",
                "confirmed": True,
            }), 409

        # 休職中の職員は生成対象から除外（オンコールも含め一切割り当てない）。
        staffs = _active_staff_for_month(year, month)
        # 役員は自動作成の対象外（名前だけ表に出して休みを手入力する）
        staffs = [st for st in staffs
                  if not _is_plan_only_staff(st)]
        if not staffs:
            return jsonify({"error": "職員が登録されていません"}), 400

        settings_obj = ShiftSettings.query.first()
        day_off_requests = DayOffRequest.query.all()

        # 資格データの取得
        staff_qual_map, staff_qual_names, staff_qual_codes = _build_staff_qualification_maps()

        # 配置ルールの取得
        placement_rules = PlacementRule.query.filter_by(is_active=True).all()
        placement_rules_data = [r.to_dict() for r in placement_rules]

        # W-2: male_am_constraint_mode に応じて「男性 午前」ルールを動的制御
        male_am_mode = getattr(settings_obj, 'male_am_constraint_mode', 'hard') or 'hard'
        for pr in placement_rules_data:
            if pr.get("rule_type") == "gender_min" and pr.get("target_gender") == "male" and pr.get("period") == "am":
                if male_am_mode == "off":
                    pr["is_active"] = False
                elif male_am_mode == "hard":
                    pr["is_hard"] = True
                else:  # soft
                    pr["is_hard"] = False
                    pr["penalty_weight"] = max(pr.get("penalty_weight", 100), 100)

        # 調理組み合わせルールの取得
        cooking_combo_rules = CookingComboRule.query.filter_by(is_active=True).all()
        cooking_combo_data = [r.to_dict() for r in cooking_combo_rules]

        # 依頼文21: 調理シフト種類マスタ（ShiftPattern cooking）を solver へ渡す
        cooking_types_data = [
            {"code": p.code, "label": p.label,
             "start_time": p.start_time, "end_time": p.end_time,
             "counts_as_cooking": (
                 p.counts_as_cooking if p.counts_as_cooking is not None else True
             )}
            for p in ShiftPattern.query.filter_by(staff_group="cooking")
            .order_by(ShiftPattern.display_order).all()
        ]

        # 許可アサインメント制限の取得
        all_allowed = StaffAllowedPattern.query.all()
        allowed_patterns_map = {}  # {staff_id: set(assignment_codes)}
        for ap in all_allowed:
            if ap.staff_id not in allowed_patterns_map:
                allowed_patterns_map[ap.staff_id] = set()
            # 依頼文22: 旧調理コード cook_* が残っていても cooking_* に読み替える（防御）
            code = _COOK_CODE_MIGRATE.get(ap.assignment_code, ap.assignment_code)
            allowed_patterns_map[ap.staff_id].add(code)

        # 出勤可能日（whitelist）の取得: {staff_id: [YYYY-MM-DD, ...]}
        # 1日でも登録があれば、その職員は登録日のみ出勤可（solverで強制）。
        #   扱いは職員ごとの workable_dates_mode:
        #     only  … 登録日のみ出勤（従来）
        #     extra … 通常のシフトに加えて、その日は必ず出勤（振替出勤）
        _wd_mode = {
            st.id: (getattr(st, "workable_dates_mode", "only") or "only")
            for st in Staff.query.all()
        }
        workable_dates_map = {}
        forced_work_dates = []      # [(staff_id, "YYYY-MM-DD"), ...] 追加出勤日
        # 生成する月の登録分だけを見る。月を絞らないと、先月だけ出勤可能日を登録した
        #   職員が翌月は「登録日ゼロ＝1日も出勤できない」扱いになってしまう
        #   （ユーザー指摘 2026-09:「古い情報は使わないで」）。
        for w in StaffWorkableDate.query.filter(
            StaffWorkableDate.date >= date(year, month, 1),
            StaffWorkableDate.date <= date(
                year, month, calendar.monthrange(year, month)[1]),
        ).all():
            if _wd_mode.get(w.staff_id, "only") == "extra":
                forced_work_dates.append((w.staff_id, w.date.isoformat()))
            else:
                workable_dates_map.setdefault(w.staff_id, []).append(w.date.isoformat())

        # 公休日数の目標と「必ず休みになる日数」。
        #   目標  … _public_holiday_target（手入力＞自動算出。自動算出は正社員のみ）
        #   最低  … _public_holiday_min_off（休み希望・固定休・休業日で必ず休みになる日数）
        #   ソルバーの目標も警告も max(目標, 最低) を使う。画面表示・Excel出力と同じ関数。
        _dayoff_by_staff = {}
        for _dor in day_off_requests:
            _dayoff_by_staff.setdefault(_dor.staff_id, set()).add(_dor.date)

        def _effective_public_holidays(s):
            return _public_holiday_target(s, year, month, settings_obj)

        def _min_off_days(s):
            return _public_holiday_min_off(
                s, year, month, settings_obj,
                _dayoff_by_staff.get(s.id, set()),
            )

        # ORM → dict 変換（部門別に分割）
        care_dicts = []
        cook_dicts = []
        for s in staffs:
            # 「オンコールのみ当番」の職員は出勤シフトを一切割り当てない
            #   （オンコールのローテーションには通常どおり参加する）。
            if getattr(s, "oncall_only", False):
                continue
            avail_days = [int(x) for x in s.available_days.split(",") if x.strip()]
            fixed_off = [int(x) for x in s.fixed_days_off.split(",") if x.strip()] if s.fixed_days_off else []
            d = {
                "id": s.id,
                "name": s.name,
                "employment_type": s.employment_type,
                "can_visit": s.can_visit,
                "max_consecutive_days": s.max_consecutive_days,
                # 週の勤務日数の上限・下限は使わない（週区切りで数えると
                #   変則勤務に合わないため。月の公休日数と連勤上限で管理する）
                "max_days_per_week": 7,
                "min_days_per_week": 0,
                "available_days": avail_days,
                "available_time_slots": s.available_time_slots,
                "fixed_days_off": fixed_off,
                "required_days": [
                    int(x) for x in (getattr(s, "required_days", "") or "").split(",")
                    if x.strip().isdigit()
                ],
                "staff_group": s.staff_group,
                "job_category": getattr(s, "job_category", "caregiver") or "caregiver",
                "count_as_care": bool(getattr(s, "count_as_care", False)),
                # 応援（人手が足りないときだけ入れる）
                "backup_only": bool(getattr(s, "backup_only", False)),
                "gender": s.gender,
                "has_phone_duty": s.has_phone_duty,
                "can_bath_assist": getattr(s, "can_bath_assist", False) or False,
                "qualification_ids": staff_qual_map.get(s.id, []),
                "qualification_names": staff_qual_names.get(s.id, []),
                "qualification_codes": staff_qual_codes.get(s.id, []),
                "weekend_constraint": getattr(s, "weekend_constraint", "") or "",
                "holiday_ng": getattr(s, "holiday_ng", False) or False,
                "workable_dates": workable_dates_map.get(s.id, []),
                "work_start_time": getattr(s, "work_start_time", "") or "",
                "work_end_time": getattr(s, "work_end_time", "") or "",
                "cooking_experience": getattr(s, "cooking_experience", "") or "",
                "first_work_date": (
                    s.first_work_date.isoformat()
                    if getattr(s, "first_work_date", None) else None
                ),
                "public_holiday_count": _effective_public_holidays(s),
                "max_hours_per_week": int(getattr(s, "max_hours_per_week", 0) or 0),
                # 休み希望・固定休・休業日で必ず休みになる日数（公休目標の下限）
                "public_holiday_min_off": _min_off_days(s),
                # 公休日数のズレを警告するか（パート等の自動算出は目安なので出さない）
                "public_holiday_warn": _public_holiday_is_warned(s),
            }
            if s.staff_group == "cooking":
                cook_dicts.append(d)
            else:
                care_dicts.append(d)

        dayoff_dicts = [
            {"staff_id": d.staff_id, "date": d.date}
            for d in day_off_requests
        ]

        closed_days = [int(x) for x in settings_obj.closed_days.split(",") if x.strip()] if settings_obj.closed_days else []
        closed_dates = [
            x.strip() for x in (getattr(settings_obj, "closed_dates", "") or "").split(",")
            if x.strip()
        ]
        # 営業曜日は保存列ではなく階別の設定から計算する（設定どおりに動かすため）
        _op_days = settings_obj.operating_day_sets()
        visit_days = _op_days["visit"]
        no_ds_days = _op_days["no_day_service"]

        settings_dict = {
            "min_day_service": settings_obj.min_day_service,
            "min_visit_am": settings_obj.min_visit_am,
            "min_visit_pm": settings_obj.min_visit_pm,
            "min_early_staff": getattr(settings_obj, 'min_early_staff', 1) if getattr(settings_obj, 'min_early_staff', 1) is not None else 1,
            "min_late_staff": getattr(settings_obj, 'min_late_staff', 1) if getattr(settings_obj, 'min_late_staff', 1) is not None else 1,
            "closed_days": closed_days,
            "closed_dates": closed_dates,
            "sunday_like_dates": [
                x.strip() for x in (getattr(settings_obj, "sunday_like_dates", "") or "").split(",")
                if x.strip()
            ],
            "visit_operating_days": visit_days,
            "no_day_service_days": no_ds_days,
            "forced_work_dates": forced_work_dates,
            "care_min_by_weekday": _parse_wd_counts(
                getattr(settings_obj, "care_min_by_weekday", "")
            ),
            "care_max_by_weekday": _parse_wd_counts(
                getattr(settings_obj, "care_max_by_weekday", "")
            ),
            "min_cooking_staff": settings_obj.min_cooking_staff,
            "breakfast_off_start": getattr(settings_obj, 'breakfast_off_start', '') or '',
            "breakfast_off_end": getattr(settings_obj, 'breakfast_off_end', '') or '',
            "am_preferred_gender": getattr(settings_obj, 'am_preferred_gender', '') or '',
            "phone_duty_enabled": getattr(settings_obj, 'phone_duty_enabled', False) or False,
            "phone_duty_max_consecutive": getattr(settings_obj, 'phone_duty_max_consecutive', 1) or 1,
            "min_staff_at_9": getattr(settings_obj, 'min_staff_at_9', 4) or 4,
            "min_staff_at_15": getattr(settings_obj, 'min_staff_at_15', 4) or 4,
            "male_am_constraint_mode": getattr(settings_obj, 'male_am_constraint_mode', 'hard') or 'hard',
            "max_day_service": getattr(settings_obj, 'max_day_service', 0) or 0,
            "counselor_care_mode": getattr(settings_obj, 'counselor_care_mode', 'off') or 'off',
            "min_bath_mid": getattr(settings_obj, 'min_bath_mid', 0) or 0,
            "min_bath_out": getattr(settings_obj, 'min_bath_out', 0) or 0,
            "bath_role_alt_mode": getattr(settings_obj, 'bath_role_alt_mode', 'off') or 'off',
            "late_as_mid_mode": getattr(settings_obj, 'late_as_mid_mode', 'hard') or 'hard',
            "late_oncall_mode": getattr(settings_obj, 'late_oncall_mode', 'off') or 'off',
            "nurse_early_late_mode": getattr(settings_obj, 'nurse_early_late_mode', 'hard') or 'hard',
            "visit_fairness_mode": getattr(settings_obj, 'visit_fairness_mode', 'soft') or 'soft',
            "visit_fairness_max": getattr(settings_obj, 'visit_fairness_max', 1) if getattr(settings_obj, 'visit_fairness_max', 1) is not None else 1,
            "late_consecutive_mode": getattr(settings_obj, 'late_consecutive_mode', 'soft') or 'soft',
            "late_fairness_mode": getattr(settings_obj, 'late_fairness_mode', 'soft') or 'soft',
            "late_fairness_max": getattr(settings_obj, 'late_fairness_max', 1) if getattr(settings_obj, 'late_fairness_max', 1) is not None else 1,
            "early_consecutive_mode": getattr(settings_obj, 'early_consecutive_mode', 'soft') or 'soft',
            "early_fairness_mode": getattr(settings_obj, 'early_fairness_mode', 'soft') or 'soft',
            "early_fairness_max": getattr(settings_obj, 'early_fairness_max', 1) if getattr(settings_obj, 'early_fairness_max', 1) is not None else 1,
            "oncall_fairness_mode": getattr(settings_obj, 'oncall_fairness_mode', 'soft') or 'soft',
            "oncall_fairness_max": getattr(settings_obj, 'oncall_fairness_max', 1) if getattr(settings_obj, 'oncall_fairness_max', 1) is not None else 1,
            "placement_rules": placement_rules_data,
            "cooking_combo_rules": cooking_combo_data,
            "cooking_types": cooking_types_data,
            "cooking_pair_target": getattr(settings_obj, 'cooking_pair_target', 0) or 0,
        }

        # --- オンコール（電話当番）を生成前に確定 ---
        #   オンコール当番の翌日休（forced off）をソルバーへ渡すため、解く前にローテーションを決める。
        month_dates = [
            date(year, month, d)
            for d in range(1, calendar.monthrange(year, month)[1] + 1)
        ]
        oncall_items, oncall_warnings = [], []
        if settings_dict.get("phone_duty_enabled"):
            # 休み希望: {staff_id: set(isoformat)}
            dayoff_by_staff = {}
            for r in day_off_requests:
                dayoff_by_staff.setdefault(r.staff_id, set()).add(r.date.isoformat())

            oncall_eligible = []
            # 「オンコールのみ当番」の職員は電話当番チェックの有無に関わらず対象に含める
            oncall_candidates = _active_staff_for_month(
                year, month,
                Staff.query.filter(
                    db.or_(Staff.has_phone_duty == True, Staff.oncall_only == True),  # noqa: E712
                ),
            )
            # オンコールは「その日出勤している職員」に割り当てる（電話を持ち帰るため）。
            #   ユーザー依頼（2026-08）:「オンコールは出勤してる職員しか電話を
            #   持って帰れない」「日曜日は例外。オンコール担当は土曜出勤が持って帰る」。
            #   → 休業日（日曜など）の当番は、その直前の営業日に出勤する職員が持ち帰る。
            #   例外（oncall_when_off_ok / オンコールのみ当番）は休みの日でも持てる。
            _oncall_requires_work = bool(
                getattr(settings_obj, "oncall_requires_work", True)
            )
            _closed_wd = set(closed_days)
            _closed_iso = set(closed_dates)

            def _is_closed_day(dt):
                return dt.weekday() in _closed_wd or dt.isoformat() in _closed_iso

            def _prev_open_day(dt):
                """休業日の当番を持ち帰る「直前の営業日」（当月内）。無ければ None。"""
                d = dt - timedelta(days=1)
                while d >= month_dates[0]:
                    if not _is_closed_day(d):
                        return d
                    d -= timedelta(days=1)
                return None

            must_work_ids = set()
            # 休業日の当番 → 実際に出勤させる日（前営業日）。{staff_id: {当番日: 出勤日}}
            oncall_carry_day = {}
            for st in oncall_candidates:
                avail_wd = set(int(x) for x in st.available_days.split(",") if x.strip())
                fixed_wd = (set(int(x) for x in st.fixed_days_off.split(",") if x.strip())
                            if st.fixed_days_off else set())
                wk = set(workable_dates_map.get(st.id, []))
                offs = dayoff_by_staff.get(st.id, set())
                hol_ng = bool(getattr(st, "holiday_ng", False))
                exempt = (
                    bool(getattr(st, "oncall_when_off_ok", False))
                    or bool(getattr(st, "oncall_only", False))
                    # 役員は勤務枠を持たないので「出勤者限定」の対象外
                    or _is_plan_only_staff(st)
                    or not _oncall_requires_work
                )
                if not exempt:
                    must_work_ids.add(st.id)

                def _can_work(dt):
                    """その日に出勤できるか（休み希望・勤務不可曜日・出勤可能日外・祝日不可）。"""
                    iso = dt.isoformat()
                    return not (
                        dt.weekday() not in avail_wd
                        or dt.weekday() in fixed_wd
                        or (wk and iso not in wk)
                        or iso in offs
                        or (hol_ng and jpholiday.is_holiday(dt))
                    )

                # オンコールに入れない日を集約
                unavailable = set()
                for dt in month_dates:
                    iso = dt.isoformat()
                    if exempt or not _is_closed_day(dt):
                        # 例外者＝従来どおり（出勤の有無と無関係／勤務不可日のみ除外）
                        # 出勤者限定＝その日に出勤できる職員だけ
                        if not _can_work(dt):
                            unavailable.add(iso)
                        continue
                    # 休業日（日曜など）は出勤者がいない。
                    #   → 直前の営業日（土曜など）に出勤する職員が電話を持ち帰る。
                    if iso in offs or (hol_ng and jpholiday.is_holiday(dt)):
                        unavailable.add(iso)
                        continue
                    prev = _prev_open_day(dt)
                    if prev is None or not _can_work(prev):
                        unavailable.add(iso)
                    else:
                        oncall_carry_day.setdefault(st.id, {})[iso] = prev.isoformat()
                oncall_eligible.append(
                    {"id": st.id, "name": st.name, "unavailable": unavailable}
                )

            # 看護師は「翌日その人しか看護師がいない日」の前日に当番を入れない。
            #   当番の翌日は強制休みになるため、そのままだと看護師不在の日ができる。
            #   ユーザー指摘（2026-09）:「大山さんがいないときは池田さんを配置すれば
            #   すむ。看護師不在はNG」＝10/6・10/27の当番で10/7・10/28が不在になっていた。
            def _staff_can_work_on(st, dt):
                """その職員がその日に出勤できるか（勤務不可曜日・休み希望・
                出勤可能日外・祝日不可・休業日）。"""
                iso = dt.isoformat()
                if _is_closed_day(dt):
                    return False
                avail_wd = {int(x) for x in (st.available_days or "").split(",")
                            if x.strip()}
                fixed_wd = {int(x) for x in (st.fixed_days_off or "").split(",")
                            if x.strip()}
                req_wd = {int(x) for x in (getattr(st, "required_days", "") or "").split(",")
                          if x.strip().isdigit()}
                wk = set(workable_dates_map.get(st.id, []))
                if avail_wd and dt.weekday() not in avail_wd:
                    return False
                if dt.weekday() in fixed_wd and dt.weekday() not in req_wd:
                    return False
                if wk and iso not in wk:
                    return False
                if iso in dayoff_by_staff.get(st.id, set()):
                    return False
                if getattr(st, "holiday_ng", False) and jpholiday.is_holiday(dt):
                    return False
                return True

            _nurse_staff = [
                st for st in staffs
                if (set(staff_qual_codes.get(st.id, [])) & {"nurse"})
                or (set(staff_qual_names.get(st.id, [])) & {"看護師"})
            ]
            _no_ds_wd = set(no_ds_days)
            for item in oncall_eligible:
                if not any(st.id == item["id"] for st in _nurse_staff):
                    continue
                for dt in month_dates:
                    nxt = dt + timedelta(days=1)
                    if (nxt.year, nxt.month) != (year, month):
                        continue    # 翌日が翌月なら当月の強制休みにならない
                    if _is_closed_day(nxt) or nxt.weekday() in _no_ds_wd:
                        continue    # デイ非営業日は看護師の配置を求めていない
                    if any(st.id != item["id"] and _staff_can_work_on(st, nxt)
                           for st in _nurse_staff):
                        continue    # ほかに出られる看護師がいるので当番に入ってよい
                    item["unavailable"].add(dt.isoformat())

            oncall_items, oncall_warnings = assign_oncall(
                oncall_eligible,
                month_dates,
                max_consecutive=settings_dict.get("phone_duty_max_consecutive", 1),
                fairness_mode=settings_dict.get("oncall_fairness_mode", "soft"),
                fairness_max=settings_dict.get("oncall_fairness_max", 1),
            )
            # オンコール当番の翌日を強制休み（翌日が当月内のもののみ）
            last_dom = calendar.monthrange(year, month)[1]
            forced_off = []
            for it in oncall_items:
                d = it["date"]
                if d.day < last_dom:
                    forced_off.append((it["staff_id"], (d + timedelta(days=1)).isoformat()))
            settings_dict["oncall_forced_off"] = forced_off
            # オンコール当番日そのものを「勤務日」としてソルバーへ渡し、
            # 連勤上限のカウントに含める（オンコール込みで連勤上限を超えないように）。
            settings_dict["oncall_work_days"] = [
                (it["staff_id"], it["date"].isoformat()) for it in oncall_items
            ]
            # 出勤者限定の担当者は、その当番日に必ず出勤させる（電話を持ち帰るため）。
            #   休業日（日曜など）の当番は、直前の営業日（土曜など）に出勤させる。
            _must_work = []
            for it in oncall_items:
                if it["staff_id"] not in must_work_ids:
                    continue
                _iso = it["date"].isoformat()
                _target = oncall_carry_day.get(it["staff_id"], {}).get(_iso, _iso)
                _must_work.append((it["staff_id"], _target))
            settings_dict["oncall_must_work"] = _must_work

        # --- 固定職員（依頼文28）の既存シフトを読み込む ---
        #   固定職員は再生成の対象外。既存シフトをそのまま温存し、ソルバーには
        #   「埋まっている枠」としてピン留めで渡す（人数・在籍・重複の整合を保つ）。
        first_day = date(year, month, 1)
        last_day = date(year, month, calendar.monthrange(year, month)[1])
        fixed_ids = {
            f.staff_id for f in ShiftFix.query.filter_by(year=year, month=month).all()
        }
        fixed_rows = []
        locked_shifts = []
        if fixed_ids:
            fixed_rows = GeneratedShift.query.filter(
                GeneratedShift.date >= first_day,
                GeneratedShift.date <= last_day,
                GeneratedShift.staff_id.in_(fixed_ids),
            ).all()
            locked_shifts = [r.to_dict() for r in fixed_rows]

        # 今の表を出発点にする（手で直した内容から崩れにくくする）
        _hint = {}
        for _r in GeneratedShift.query.filter(
                GeneratedShift.date >= date(year, month, 1),
                GeneratedShift.date <= date(year, month, calendar.monthrange(year, month)[1])).all():
            _hint.setdefault(_r.staff_id, {})[_r.date.isoformat()] = _r.assignment
        # 実データで試すと出発点を付けないほうが良い組み合わせになったため、既定は付けない
        if not data.get("use_hint"):
            _hint = {}
        settings_dict["hint_assignments"] = _hint

        # 試しに作るときだけ、条件の重みを変えて比べられる（保存はしない）
        if data.get("dry_run") and isinstance(data.get("settings_override"), dict):
            for _k in ("public_holiday_strict", "hall_weight_mult"):
                if _k in data["settings_override"]:
                    settings_dict[_k] = data["settings_override"][_k]

        # ハウスの訪問（アロハハウスアプリ経由のカイポケ予定）を読み、
        #   自動作成で全部の訪問に間に合う担当が付くように組む（2026-12-06 ユーザー依頼）。
        house_visit_warnings = []
        settings_dict["house_visits"] = []
        _kr_url, _kr_token = _kiroku_connection()
        if _kr_url:
            try:
                _kr_rows = kiroku.fetch_month_schedules(
                    _kr_url, _kr_token, "%04d-%02d" % (year, month), timeout=20)
                settings_dict["house_visits"] = kiroku.house_care_visits(_kr_rows)
            except kiroku.KirokuError as e:
                house_visit_warnings.append({
                    "date": date(year, month, 1).isoformat(),
                    "warning_type": "house_visit_unavailable",
                    "message": "ハウスの訪問の予定が読めなかったため、訪問の担当は見ずに作りました: "
                               + str(e),
                })
        if _kr_url and not settings_dict["house_visits"] and not house_visit_warnings:
            house_visit_warnings.append({
                "date": date(year, month, 1).isoformat(),
                "warning_type": "house_visit_unavailable",
                "message": "この月のハウスの訪問の予定がまだありません（訪問の担当は見ずに作りました）。",
            })

        # ソルバー実行（ケアと調理を独立して解く）
        try:
            shifts_data, warnings_data = generate_shift(
                year, month, care_dicts, cook_dicts, dayoff_dicts, settings_dict,
                allowed_patterns=allowed_patterns_map,
                locked_shifts=locked_shifts,
            )
        except Exception as e:
            app.logger.error("シフト生成中にエラーが発生しました", exc_info=True)
            return jsonify({"error": "シフト生成中にエラーが発生しました。設定や職員データを確認してください。"}), 500
        warnings_data = list(warnings_data) + house_visit_warnings
        _apply_sunday_through_shift(shifts_data, settings_dict, staffs)

        # 試しに作るだけ（保存しない）。今の表を消さずに自動作成の結果を確かめる（2026-12-06）
        if data.get("dry_run"):
            _names = {st.id: st.name for st in staffs}
            _visits = settings_dict.get("house_visits") or []
            return jsonify({
                "dry_run": True,
                "shifts": [
                    {"date": it["date"] if isinstance(it["date"], str)
                     else it["date"].isoformat(),
                     "staff_id": it["staff_id"], "staff_name": _names.get(it["staff_id"], ""),
                     "assignment": it["assignment"], "break_start": it.get("break_start")}
                    for it in shifts_data if it.get("assignment") not in (None, "", "off")
                ],
                "warnings": [
                    {"date": w["date"] if isinstance(w["date"], str) else w["date"].isoformat(),
                     "warning_type": w.get("warning_type"), "message": w.get("message")}
                    for w in warnings_data
                ],
                "house_visits": [
                    {"date": v["date"].isoformat(), "start": v["start"], "end": v["end"],
                     "label": v.get("label", ""),
                     "staff_name": _names.get(v.get("assigned_staff_id"), "")}
                    for v in _visits
                ],
            })

        # 生成 ID を付与
        generation_id = str(uuid.uuid4())

        try:
            # 既存の同月シフトを削除（最新結果のみ保持）
            #   固定職員（依頼文28）の行は削除しない（既存シフトを温存）。
            gs_del = GeneratedShift.query.filter(
                GeneratedShift.date >= first_day,
                GeneratedShift.date <= last_day,
            )
            # 役員の予定は手入力なので、再生成でも消さない
            exec_ids = {
                st.id for st in Staff.query.all()
                if _is_plan_only_staff(st)
            }
            keep_ids = set(fixed_ids) | exec_ids
            if keep_ids:
                gs_del = gs_del.filter(~GeneratedShift.staff_id.in_(keep_ids))
            gs_del.delete(synchronize_session=False)
            ShiftWarning.query.filter(
                ShiftWarning.date >= first_day,
                ShiftWarning.date <= last_day,
            ).delete()
            OncallAssignment.query.filter(
                OncallAssignment.date >= first_day,
                OncallAssignment.date <= last_day,
            ).delete()
            ParkingAssignment.query.filter(
                ParkingAssignment.date >= first_day,
                ParkingAssignment.date <= last_day,
            ).delete()

            # シフト結果を DB に保存
            saved_shifts = []
            for item in shifts_data:
                shift_date = item["date"]
                if isinstance(shift_date, str):
                    shift_date = datetime.strptime(shift_date, "%Y-%m-%d").date()
                # ③ 相談員事務スロットをJSON文字列として保存
                desk_slots = item.get("counselor_desk_slots")
                desk_slots_json = json.dumps(desk_slots) if desk_slots else None
                shift = GeneratedShift(
                    generation_id=generation_id,
                    date=shift_date,
                    staff_id=item["staff_id"],
                    assignment=item["assignment"],
                    shift_pattern_code=item.get("shift_pattern_code"),
                    is_phone_duty=item.get("is_phone_duty", False),
                    break_start=item.get("break_start"),
                    counselor_desk_slots=desk_slots_json,
                    bath_role=item.get("bath_role"),
                    meal_assist=item.get("meal_assist"),
                    visit_slot=item.get("visit_slot"),  # 遅番＋午後訪問など
                )
                db.session.add(shift)
                saved_shifts.append(shift)

            # 警告を DB に保存
            saved_warnings = []
            for item in warnings_data:
                warn_date = item["date"]
                if isinstance(warn_date, str):
                    warn_date = datetime.strptime(warn_date, "%Y-%m-%d").date()
                warning = ShiftWarning(
                    generation_id=generation_id,
                    date=warn_date,
                    warning_type=item.get("warning_type", ""),
                    message=item.get("message", ""),
                )
                db.session.add(warning)
                saved_warnings.append(warning)

            # --- オンコール（電話当番）の保存：生成前に確定した結果を保存 ---
            #   当番者は翌日休（ソルバーへ forced_off として渡し済み）。
            for item in oncall_items:
                db.session.add(OncallAssignment(
                    generation_id=generation_id,
                    date=item["date"],
                    staff_id=item["staff_id"],
                ))
            for w in oncall_warnings:
                wd = w["date"]
                if isinstance(wd, str):
                    wd = datetime.strptime(wd, "%Y-%m-%d").date()
                warn = ShiftWarning(
                    generation_id=generation_id,
                    date=wd,
                    warning_type=w.get("warning_type", ""),
                    message=w.get("message", ""),
                )
                db.session.add(warn)
                saved_warnings.append(warn)

            # --- 固定職員（依頼文28）の既存行を新しい generation_id に付け替え ---
            #   シフト内容（assignment・入浴・食事・相談・休憩・電話当番）は一切変えず、
            #   月内の generation_id を統一するためだけに更新する。
            for r in fixed_rows:
                r.generation_id = generation_id

            # --- 駐車場の割り当て（依頼文24）：solver非干渉の後処理 ---
            #   各営業日に出勤する車通勤者へ枠を割り当て、溢れは「コイン」。
            #   固定職員も「出勤している枠」として駐車計算に含める。
            _save_parking_assignments(
                generation_id, year, month, shifts_data + locked_shifts
            )

            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.error("シフトデータの保存中にエラーが発生しました", exc_info=True)
            return jsonify({"error": "シフトデータの保存中にエラーが発生しました。"}), 500

        return jsonify(
            {
                "generation_id": generation_id,
                "status": "success",
                "year": year,
                "month": month,
                "shift_count": len(saved_shifts),
                "warning_count": len(saved_warnings),
            }
        )

    # -----------------------------------------------------------------
    # API ルート — シフト参照
    # -----------------------------------------------------------------
    @app.route("/api/shifts/<int:year>/<int:month>", methods=["GET"])
    def api_shifts_get(year, month):
        """指定月のシフトデータを JSON で返す"""
        if month < 1 or month > 12:
            return jsonify({"error": "month は 1〜12 で指定してください"}), 400
        if year < 2000 or year > 2100:
            return jsonify({"error": "year は 2000〜2100 の範囲で指定してください"}), 400

        first_day = date(year, month, 1)
        last_day = date(year, month, calendar.monthrange(year, month)[1])

        shifts = (
            GeneratedShift.query.filter(
                GeneratedShift.date >= first_day,
                GeneratedShift.date <= last_day,
            )
            .order_by(GeneratedShift.date, GeneratedShift.staff_id)
            .all()
        )

        warnings = (
            ShiftWarning.query.filter(
                ShiftWarning.date >= first_day,
                ShiftWarning.date <= last_day,
            )
            .order_by(ShiftWarning.date)
            .all()
        )

        generation_id = _month_generation_id(shifts)

        # 職員一覧（department情報付き）。休職中はカレンダー表示・印刷の対象外。
        all_staff = _active_staff_for_month(year, month)

        # 希望休の日・出られない曜日の勤務（作成後の希望休・手直し・固定の職員も対象）
        conflict_warnings = _request_conflict_warnings(year, month, shifts, all_staff)
        # 休憩中のフロアの人数（同時に休憩2人まで・フロア2人以上・午前3人以上）
        conflict_warnings += _break_floor_warnings_for(shifts, all_staff)

        # ⑧ 祝日リスト
        holidays = {}
        num_days = calendar.monthrange(year, month)[1]
        for d in range(1, num_days + 1):
            dt = date(year, month, d)
            hname = jpholiday.is_holiday_name(dt)
            if hname:
                holidays[dt.isoformat()] = hname

        # ④ 資格データ
        _staff_qual_ids, staff_qual_names, staff_qual_codes = _build_staff_qualification_maps()

        # オンコール（電話当番）: 日付→氏名
        oncall_rows = OncallAssignment.query.filter(
            OncallAssignment.date >= first_day,
            OncallAssignment.date <= last_day,
        ).all()
        oncall_map = {r.date.isoformat(): (r.staff.name if r.staff else "") for r in oncall_rows}

        # 駐車場（依頼文24）: 日付→{staff_id: ラベル("4"/"7"/"8"/"コイン")}
        parking_rows = ParkingAssignment.query.filter(
            ParkingAssignment.date >= first_day,
            ParkingAssignment.date <= last_day,
        ).all()
        parking_map = {}
        for r in parking_rows:
            parking_map.setdefault(r.date.isoformat(), {})[str(r.staff_id)] = r.label

        # 休み希望（この月）: 日付→[staff_id, ...]（シフト表に「希望休」と表示する）
        dayoff_map = {}
        for r in DayOffRequest.query.filter(
            DayOffRequest.date >= first_day, DayOffRequest.date <= last_day
        ).all():
            dayoff_map.setdefault(r.date.isoformat(), []).append(r.staff_id)

        # 確定情報（この月）
        conf = ShiftConfirmation.query.filter_by(year=year, month=month).first()

        # 固定職員（依頼文28）: この月に固定されている staff_id のリスト
        fixed_staff_ids = [
            f.staff_id for f in ShiftFix.query.filter_by(year=year, month=month).all()
        ]

        # カレンダー日付ヘッダの「デイ／訪問」表示用（0=月〜6=日）。設定画面の値を正とする。
        _st = ShiftSettings.query.first()

        def _dow_list(raw, fallback):
            # 未設定(None)なら既定値。空文字は「その曜日は無し」という明示的な指定として尊重する。
            if raw is None:
                return fallback
            vals = [x.strip() for x in raw.split(",") if x.strip().isdigit()]
            return sorted({int(v) for v in vals if 0 <= int(v) <= 6})

        operating_days = {
            # 階別（日付ヘッダの「デイ3階」「訪2階」などの表示に使う）
            "floor3_day_service": _dow_list(
                getattr(_st, "floor3_day_service_days", None), [1, 4, 6]
            ),
            "floor3_visit": _dow_list(getattr(_st, "floor3_visit_days", None), [0, 3]),
            "floor2_day_service": _dow_list(
                getattr(_st, "floor2_day_service_days", None), [0, 3, 5]
            ),
            "floor2_visit": _dow_list(getattr(_st, "floor2_visit_days", None), [1, 4]),
            "external_day_service": _dow_list(
                getattr(_st, "external_day_service_days", None), [2]
            ),
        }

        # 勤務時間マスタ（画面で足した介護看護の「何時〜何時」）
        care_time_slots = _care_time_slot_dicts()

        return jsonify(
            {
                "year": year,
                "month": month,
                "generation_id": generation_id,
                "shifts": [s.to_dict() for s in shifts],
                "warnings": [w.to_dict() for w in warnings] + conflict_warnings,
                "holidays": holidays,
                "oncall": oncall_map,
                "day_off_requests": dayoff_map,
                "parking": parking_map,
                # 手入力のスケジュール（1日に何件でも）
                "plans": _plans_payload(year, month),
                "confirmation": conf.to_dict() if conf else None,
                "fixed_staff_ids": fixed_staff_ids,
                "operating_days": operating_days,
                "staff_list": [
                    {
                        "id": st.id,
                        "name": st.name,
                        "department": st.staff_group,
                        "qualifications": staff_qual_names.get(st.id, []),
                        "qualification_codes": staff_qual_codes.get(st.id, []),
                        "job_category": getattr(st, "job_category", "caregiver") or "caregiver",
                        "count_as_care": bool(getattr(st, "count_as_care", False)),
                        "car_commute": st.car_commute or False,
                        # 訪問に出られる職員か（手直し画面で訪問NGの人を弾くため）
                        "can_visit": bool(st.can_visit),
                        # Googleカレンダー連携済みか（取り込みボタンの出し分け用）
                        "has_google_calendar": bool(
                            (getattr(st, "google_ics_url", "") or "").strip()),
                        # 画面で直接編集したときの公休チェック用
                        "public_holiday_target": _public_holiday_target(st, year, month),
                        "public_holiday_min_off": _public_holiday_min_off(
                            st, year, month),
                        "public_holiday_warn": _public_holiday_is_warned(st),
                    }
                    for st in all_staff
                ],
                # 画面編集用の凡例（ここからドラッグしてシフトを追加する）
                "palette": {
                    # 早番と訪問（午前）を分けて動かせるよう、訪問の枠は分かりやすい名前にする
                    #   末尾に「勤務時間マスタ」で足した時間枠（何時〜何時）を並べる
                    "care": [
                        {"code": code, "label": label}
                        for code, label in (
                            ("day_pattern1", ASSIGNMENT_LABELS["day_pattern1"]),
                            ("day_pattern2", ASSIGNMENT_LABELS["day_pattern2"]),
                            ("day_pattern3", ASSIGNMENT_LABELS["day_pattern3"]),
                            ("day_pattern4", ASSIGNMENT_LABELS["day_pattern4"]),
                            ("day_pattern5", ASSIGNMENT_LABELS["day_pattern5"]),
                            ("early", ASSIGNMENT_LABELS["early"]),
                            ("late", ASSIGNMENT_LABELS["late"]),
                            ("nurse_short", ASSIGNMENT_LABELS["nurse_short"]),
                            ("visit_am", "訪問(午前)のみ"),
                            ("visit_pm", "訪問(午後)のみ"),
                            ("visit_am_day_p4", "訪問(午前)＋デイ(午後)"),
                            ("day_p3_visit_pm", "デイ(午前)＋訪問(午後)"),
                            ("visit_full", "終日訪問 8:30-17:30"),
                        )
                    ] + [
                        {"code": slot["code"], "label": slot["display_label"],
                         "title": slot["detail_text"]}
                        for slot in care_time_slots
                    ],
                    "cooking": [
                        {"code": p.code, "label": p.label}
                        for p in ShiftPattern.query.filter_by(staff_group="cooking")
                        .order_by(ShiftPattern.display_order).all()
                    ],
                },
                # 手直しバーの駐車場の札（P4/P7/P8…＋コイン）。ユーザー依頼 2026-11
                "parking_slots": [
                    s.slot_number for s in ParkingSlot.query.order_by(
                        ParkingSlot.display_order, ParkingSlot.id).all()
                ],
                # 調理シフト種類マスタのラベル（画面表示で新種類を正しく表示する用）
                "cook_labels": {
                    p.code: p.label
                    for p in ShiftPattern.query.filter_by(staff_group="cooking").all()
                },
                # 勤務時間マスタのラベル（画面で足した「何時〜何時」の表示用）
                "care_labels": {
                    slot["code"]: slot["display_label"] for slot in care_time_slots
                },
                # 同じくマウスを乗せたときの説明（中抜け・休憩・実働）
                "care_details": {
                    slot["code"]: slot["detail_text"] for slot in care_time_slots
                },
                # 同じく人数集計での扱い（デイ午前/午後・訪問午前/午後）
                "care_counts": {
                    slot["code"]: slot.get("counts", {}) for slot in care_time_slots
                },
            }
        )

    # ===== アロハハウスアプリへの「職員の1日の予定（時間軸）」用の読み取り口 =====
    #   ユーザー依頼 2026-12-05:「シフトスケジュールとアロハハウスアプリをよみこんで
    #   アロハハウスアプリ予定のところから職員予定もだせたらいい」。
    #   アロハハウスアプリの画面から直接読むので、ログインの代わりに設定の
    #   「アロハハウスアプリの合言葉」（kiroku_gas_token）が合うときだけ返す。
    #   読み取りだけで、シフトには何も書かない。
    _KIROKU_ALLOWED_ORIGINS = {"https://hinarisa5699-wq.github.io"}
    # 時刻が文字に入っていない勤務の既定の時間
    _DEFAULT_TIMES = {
        "day_pattern3": ("8:30", "12:30"), "day_am": ("8:30", "12:30"),
        "day_pm": ("13:30", "17:30"),
        "visit_am": ("8:30", "12:30"), "visit_pm": ("13:30", "17:30"),
        "day_p3_visit_pm": ("8:30", "17:30"), "day_am_visit_pm": ("8:30", "17:30"),
        "visit_am_day_p4": ("8:30", "17:30"), "visit_am_day_pm": ("8:30", "17:30"),
    }
    _RANGE_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*[-〜~～]\s*(\d{1,2})(?::(\d{2}))?")

    def _text_range(text):
        m = _RANGE_RE.search(text or "")
        if not m:
            return "", ""
        h1, m1, h2, m2 = int(m.group(1)), int(m.group(2) or 0), int(m.group(3)), int(m.group(4) or 0)
        if not (0 <= h1 <= 24 and 0 <= h2 <= 24 and (h2, m2) > (h1, m1)):
            return "", ""
        return "{}:{:02d}".format(h1, m1), "{}:{:02d}".format(h2, m2)

    def _kiroku_cors(resp):
        origin = request.headers.get("Origin", "")
        if origin in _KIROKU_ALLOWED_ORIGINS:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/kiroku/day-shifts/<int:year>/<int:month>", methods=["GET"])
    def api_kiroku_day_shifts(year, month):
        import hmac
        import export as _ex
        st = ShiftSettings.query.first()
        want = (getattr(st, "kiroku_gas_token", "") or "").strip() if st else ""
        got = (request.args.get("token") or "").strip()
        if not want or not got or not hmac.compare_digest(want.encode(), got.encode()):
            return _kiroku_cors(jsonify({"ok": False, "error": "合言葉が違います"})), 403
        if not (1 <= month <= 12 and 2000 <= year <= 2100):
            return _kiroku_cors(jsonify({"ok": False, "error": "年月が正しくありません"})), 400
        first_day = date(year, month, 1)
        last_day = date(year, month, calendar.monthrange(year, month)[1])
        head = (GeneratedShift.query.filter(
            GeneratedShift.date >= first_day, GeneratedShift.date <= last_day)
            .order_by(GeneratedShift.id.desc()).first())
        conf = ShiftConfirmation.query.filter_by(year=year, month=month).first()
        days = {}
        staff_out = []
        if head is not None:
            payload = _build_export_payload(head.generation_id)
            if payload:
                shifts_data, _w, staff_list_data, _y, _m, _oc, cook_labels = payload
                _ex._register_cook_labels(cook_labels)
                dates, amap, _sm, _pd, desk_map, break_map, bath_map, _meal = _ex._build_daily_data(
                    shifts_data, staff_list_data, year, month)
                raw = {(x["date"], x["staff_id"]): x for x in shifts_data}
                for sd in staff_list_data:
                    staff_out.append({"id": sd["id"], "name": sd["name"],
                                      "department": sd.get("department") or "",
                                      "job_category": sd.get("job_category") or "",
                                      "count_as_care": bool(sd.get("count_as_care"))})
                for d in dates:
                    ds = d.isoformat()
                    for sd in staff_list_data:
                        sid = sd["id"]
                        is_cook = (sd.get("department") == "cooking")
                        if is_cook:
                            code = amap.get(ds, {}).get(sid, "")
                            text = _ex.ASSIGNMENT_LABELS.get(code, "")
                        else:
                            code, text = _ex._care_cell_text(ds, sid, amap, bath_map, desk_map, break_map)
                        if not code or code in ("off", "cook_off", "exec_off"):
                            if _ex._is_day_off_request(ds, sid):
                                days.setdefault(ds, []).append({"staff_id": sid, "off": "希望休"})
                            continue
                        start, end = _text_range(text)
                        if not start and code in _DEFAULT_TIMES:
                            start, end = _DEFAULT_TIMES[code]
                        r = raw.get((ds, sid)) or {}
                        days.setdefault(ds, []).append({
                            "staff_id": sid, "code": code, "text": text,
                            "label": (text.split("\n")[0] if text else ""),
                            "start": start, "end": end,
                            "break_start": r.get("break_start") or "",
                            "visit_slot": r.get("visit_slot") or "",
                            "group": "cooking" if is_cook else "care",
                        })
        # 手入力の予定（アロハハウスアプリから取り込んだ訪問は向こうにあるので外す）
        plans = {}
        known = {s["id"] for s in staff_out}
        for r in StaffPlan.query.filter(StaffPlan.date >= first_day, StaffPlan.date <= last_day).order_by(
                StaffPlan.date, StaffPlan.display_order, StaffPlan.id).all():
            if (r.source or "") == "kiroku":
                continue
            if r.staff_id not in known:
                _stf = db.session.get(Staff, r.staff_id)
                if _stf is None:
                    continue
                known.add(r.staff_id)
                staff_out.append({"id": r.staff_id, "name": _stf.name,
                                  "department": _stf.staff_group or "",
                                  "job_category": getattr(_stf, "job_category", "") or ""})
            plans.setdefault(r.date.isoformat(), []).append({
                "staff_id": r.staff_id, "start": r.start_time or "", "end": r.end_time or "",
                "title": r.title or ""})
        return _kiroku_cors(jsonify({
            "ok": True, "year": year, "month": month,
            "confirmed": bool(conf), "staff": staff_out, "days": days, "plans": plans,
            "fetched_at": _now_jst().strftime("%Y-%m-%d %H:%M"),
        }))

    @app.route("/api/shift-fix/<int:year>/<int:month>", methods=["GET"])
    def api_shift_fix_get(year, month):
        """その月に固定されている職員ID一覧を返す（依頼文28）。"""
        if month < 1 or month > 12 or year < 2000 or year > 2100:
            return jsonify({"error": "year/month が不正です"}), 400
        ids = [
            f.staff_id for f in ShiftFix.query.filter_by(year=year, month=month).all()
        ]
        return jsonify({"year": year, "month": month, "fixed_staff_ids": ids})

    @app.route("/api/shift-fix", methods=["POST"])
    def api_shift_fix_set():
        """職員のシフト固定 ON/OFF を切り替える（依頼文28）。
        body: {staff_id, year, month, fixed: true/false}
        fixed=true でエントリ追加（固定）、false で削除（解除）。
        """
        data = request.get_json(silent=True) or {}
        try:
            staff_id = int(data["staff_id"])
            year = int(data["year"])
            month = int(data["month"])
            fixed = bool(data["fixed"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "staff_id / year / month / fixed は必須です"}), 400

        if month < 1 or month > 12 or year < 2000 or year > 2100:
            return jsonify({"error": "year/month が不正です"}), 400

        if Staff.query.get(staff_id) is None:
            return jsonify({"error": "職員が見つかりません"}), 404

        existing = ShiftFix.query.filter_by(
            staff_id=staff_id, year=year, month=month
        ).first()

        if fixed:
            if existing is None:
                db.session.add(ShiftFix(staff_id=staff_id, year=year, month=month))
        else:
            if existing is not None:
                db.session.delete(existing)
        db.session.commit()

        return jsonify({"status": "success", "staff_id": staff_id,
                        "year": year, "month": month, "fixed": fixed})

    @app.route("/api/shifts/available", methods=["GET"])
    def api_shifts_available():
        """シフトがある年月の一覧と、最初に開くべき年月を返す。

        ユーザー指摘（2026-08）:「閲覧アプリが、いつのメンバーか分からない古い月を
        読み込んでいる」。閲覧ページが今日の月を決め打ちしていたため、まだ作成して
        いない月を開いていた。実際にシフトがある月から選ぶようにする。

        ユーザー依頼（2026-09）:「スマホアプリ　開いたら今日の自分の予定が表示する
        ようにして　現在ログインしたら１０月が表示されてしまう」。
        「一番新しい月」を開いていたため、9月に開いても翌月の10月が出ていた。
        今日の月にシフトがあれば、まずその月を開く。
        """
        rows = db.session.query(GeneratedShift.date).distinct().all()
        months = sorted({(r[0].year, r[0].month) for r in rows})
        confirmed = {
            (c.year, c.month) for c in ShiftConfirmation.query.all()
        }
        # 開く月の決め方（今日の予定がすぐ見えることを優先する）:
        #   1. 今日の月にシフトがあれば、その月
        #   2. 無ければ、これから先でいちばん近い月（来月のシフトだけある時期）
        #   3. それも無ければ、いちばん新しい月（過去しか無いとき）
        #   「今日」は日本時間で決める（2027-01-01 指摘「2027年1月なのに表示が2026.12」。
        #   サーバーの時計が世界標準時だと、日本の朝9時までは前日＝前の月になる）。
        today = _now_jst().date()
        current = (today.year, today.month)
        if current in months:
            default = current
        else:
            upcoming = [m for m in months if m > current]
            default = upcoming[0] if upcoming else (months[-1] if months else None)
        return jsonify({
            "months": [
                {"year": y, "month": m, "confirmed": (y, m) in confirmed}
                for (y, m) in months
            ],
            "default": ({"year": default[0], "month": default[1]} if default else None),
        })

    # -----------------------------------------------------------------
    # 個人のスケジュール（手入力・1日に何件でも）
    #   ユーザー依頼 2026-08:「スケジュールは追加機能もいれて手入力も可能にしたい。
    #   例 デイ面接 9時から10時 本社10時から17時 みたいに何個でも」
    # -----------------------------------------------------------------
    @app.route("/api/staff-plans/<int:year>/<int:month>", methods=["GET"])
    def api_staff_plans_get(year, month):
        """その月のスケジュールをまとめて返す。"""
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400
        return jsonify({"plans": _plans_payload(year, month)})

    @app.route("/api/staff-plans", methods=["POST"])
    def api_staff_plans_update():
        """1日ぶんのスケジュールをまとめて置き換える。

        {"staff_id": 3, "date": "2026-08-21",
         "items": [{"start": "09:00", "end": "10:00", "title": "デイ面接"},
                   {"start": "10:00", "end": "17:00", "title": "本社"}]}

        items が空なら、その日のスケジュールを全部消す。
        勤務表そのものは変えないので、確定済みの月でも入れられる。
        """
        data = request.get_json(silent=True) or {}
        staff_id = safe_int(data.get("staff_id"), 0)
        try:
            d = datetime.strptime(str(data.get("date")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return jsonify({"error": "日付が正しくありません"}), 400
        if Staff.query.get(staff_id) is None:
            return jsonify({"error": "職員が見つかりません"}), 404
        allowed = _plan_editable_staff_ids()
        if allowed is not None and staff_id not in allowed:
            return jsonify(
                {"error": "このアカウントで入れられるのは自分の予定だけです"}), 403
        items = data.get("items")
        if not isinstance(items, list):
            return jsonify({"error": "items の形式が正しくありません"}), 400
        if len(items) > PLAN_MAX_PER_DAY:
            return jsonify({
                "error": "1日に入れられる予定は{}件までです".format(PLAN_MAX_PER_DAY),
            }), 400

        rows = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            start = _normalize_plan_time(item.get("start"))
            end = _normalize_plan_time(item.get("end"))
            title = " ".join(str(item.get("title") or "").split())[:40]
            if not (title or start or end):
                continue     # 空の行は保存しない
            rows.append((start, end, title, i))

        # Googleカレンダーから取り込んだ行(source="google")は画面から編集させないので
        #   ここでは消さない（消すと取り込み直すまで戻らないため）。
        StaffPlan.query.filter_by(
            staff_id=staff_id, date=d, source="manual").delete()
        for start, end, title, i in rows:
            db.session.add(StaffPlan(
                staff_id=staff_id, date=d, start_time=start, end_time=end,
                title=title, display_order=i, source="manual",
            ))
        db.session.commit()
        saved = _plans_for_day(staff_id, d)
        return jsonify({"saved": len(saved), "items": saved})

    @app.route("/api/staff-plans/google-import", methods=["POST"])
    def api_staff_plans_google_import():
        """Googleカレンダー（限定公開URL）から対象月の予定を取り込む。

        {"staff_id": 2, "year": 2026, "month": 9}

        ユーザー依頼 2026-08:「前垣茜のみGoogleカレンダー連動して。
        ★がついてるものは私用で変換」。
        - 対象は「職員の編集画面でURLを入れた職員」だけ（名前では判定しない）。
        - その月の取り込み済み(source="google")を消してから入れ直すので、
          何度押しても増えない。手入力の予定には触らない。
        - 読み取り専用。Googleカレンダー側には何も書かない・消さない。
        """
        data = request.get_json(silent=True) or {}
        staff_id = safe_int(data.get("staff_id"), 0)
        year = safe_int(data.get("year"), 0)
        month = safe_int(data.get("month"), 0)
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400
        staff = Staff.query.get(staff_id)
        if staff is None:
            return jsonify({"error": "職員が見つかりません"}), 404
        allowed = _plan_editable_staff_ids()
        if allowed is not None and staff_id not in allowed:
            return jsonify(
                {"error": "このアカウントで取り込めるのは自分の予定だけです"}), 403

        url = (staff.google_ics_url or "").strip()
        if not url:
            return jsonify({
                "error": "{}さんにGoogleカレンダーのURLが登録されていません。"
                         "職員の編集画面で設定してください。".format(staff.name),
            }), 400

        try:
            result = _import_google_plans(staff, year, month)
        except gcal.GoogleCalendarError as e:
            return jsonify({"error": str(e)}), 400
        except Exception:
            app.logger.exception("Googleカレンダーの取り込みに失敗")
            return jsonify({"error": "取り込みに失敗しました。"}), 500
        db.session.commit()

        result["plans"] = _plans_payload(year, month)
        return jsonify(result)

    @app.route("/api/staff-plans/google-import-all", methods=["POST"])
    def api_staff_plans_google_import_all():
        """URLが登録されている職員ぶんをまとめて取り込む。

        {"year": 2026, "month": 9}

        画面側に「誰が対象か」を持たせないための入口。管理画面(/calendar)と
        閲覧ページ(/view)の両方から同じものを呼ぶ。
        対象が1人もいないときは、次に何をすればよいかを文言で返す
        （ボタンを隠すと「取り込みはどこ？」となって辿り着けないため）。
        """
        data = request.get_json(silent=True) or {}
        year = safe_int(data.get("year"), 0)
        month = safe_int(data.get("month"), 0)
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400

        allowed = _plan_editable_staff_ids()
        # アロハハウスアプリ（カイポケ同期）の予定も同じボタンで取り込む（ユーザー依頼 2026-10）
        kiroku_url, kiroku_token = _kiroku_connection()
        with_url = [
            st for st in Staff.query.order_by(Staff.display_order, Staff.id).all()
            if (getattr(st, "google_ics_url", "") or "").strip()
            or (kiroku_url and getattr(st, "kiroku_import", False))
        ]
        targets = [
            st for st in with_url if allowed is None or st.id in allowed
        ]
        if not targets:
            if with_url:
                return jsonify({
                    "error": "このアカウントでは取り込めません。"
                             "管理者アカウントか、ご本人のアカウントでログインしてください。",
                }), 403
            return jsonify({
                "error": "Googleカレンダーのアドレスを登録した職員がまだいません。"
                         "「職員」→ 対象の方の「編集」→「Googleカレンダー連携」に"
                         "非公開URL（iCal形式）を貼って保存してください。",
            }), 400

        kiroku_rows = None
        if kiroku_url and any(getattr(st, "kiroku_import", False) for st in targets):
            try:
                kiroku_rows = kiroku.fetch_month_schedules(
                    kiroku_url, kiroku_token, "{:04d}-{:02d}".format(year, month))
            except kiroku.KirokuError as e:
                return jsonify({"error": str(e)}), 400

        results = []
        for staff in targets:
            res = {"imported": 0, "skipped": 0, "private": 0, "kiroku": 0,
                   "added": 0, "updated": 0, "removed": 0}

            def _add_diff(d):
                for _k in ("added", "updated", "removed"):
                    res[_k] += (d or {}).get(_k, 0)
            try:
                if (getattr(staff, "google_ics_url", "") or "").strip():
                    g = _import_google_plans(staff, year, month)
                    _add_diff(g.pop("diff", None))
                    res.update(g)
                if kiroku_rows is not None and getattr(staff, "kiroku_import", False):
                    k = _import_kiroku_plans(staff, year, month, kiroku_rows)
                    _add_diff(k.get("diff"))
                    res["kiroku"] = k["imported"]
                    res["imported"] += k["imported"]
                    res["skipped"] += k["skipped"]
            except gcal.GoogleCalendarError as e:
                db.session.rollback()
                return jsonify({
                    "error": "{}さん: {}".format(staff.name, e),
                }), 400
            except Exception:
                db.session.rollback()
                app.logger.exception("Googleカレンダーの取り込みに失敗")
                return jsonify({
                    "error": "{}さん: 取り込みに失敗しました。".format(staff.name),
                }), 500
            res["staff_id"] = staff.id
            res["name"] = staff.name
            results.append(res)
        db.session.commit()

        return jsonify({
            "results": results,
            "imported": sum(r["imported"] for r in results),
            "private": sum(r["private"] for r in results),
            "plans": _plans_payload(year, month),
        })

    @app.route("/api/shift/cells", methods=["POST"])
    def api_shift_cells_update():
        """画面上で直接編集したシフトを保存する（1セル単位の一括反映）。

        ユーザー依頼（2026-08）:「この画面で直接1つ1つシフト変更できるようにする」。
        changes: [{"date": "YYYY-MM-DD", "staff_id": 1, "assignment": "early"}, ...]
                 assignment が "off"/"" のセルは休み（行を削除）。
        """
        data = request.get_json(silent=True) or {}
        year = safe_int(data.get("year"), 0)
        month = safe_int(data.get("month"), 0)
        changes = data.get("changes") or []
        # 駐車場の手直し: [{"date", "staff_id", "label": "4"/"コイン"/""(外す)}]
        parking_changes = data.get("parking") or []
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "年月が正しくありません"}), 400
        if not isinstance(changes, list) or not isinstance(parking_changes, list):
            return jsonify({"error": "changes の形式が正しくありません"}), 400

        _all_staff = Staff.query.all()
        exec_staff_ids = {st.id for st in _all_staff if _is_plan_only_staff(st)}
        _my_cats = _PLAN_EDIT_ROLES.get(session.get("role"))
        allowed_ids = None
        if _my_cats:
            # 役員／事務アカウントは自分の区分の予定だけ。ほかの職員のシフトは触れない
            allowed_ids = {
                st.id for st in _all_staff
                if (getattr(st, "job_category", "") or "") in _my_cats
            }
        elif session.get("role") == VIEWER_ROLE and session.get("staff_id"):
            # 職員ごとのアカウント。役員・事務の本人だけ、自分のセルに予定を入れられる
            #   （介護・看護の職員が自分の勤務を消せてしまわないよう区分で絞る）
            _me = int(session["staff_id"])
            allowed_ids = {_me} & exec_staff_ids
        if allowed_ids is not None and parking_changes:
            return jsonify({"error": "駐車場は管理者アカウントで変更してください"}), 403
        if allowed_ids is not None:
            for ch in changes:
                if safe_int(ch.get("staff_id"), None) not in allowed_ids:
                    return jsonify({
                        "error": "このアカウントで変えられるのは自分の予定だけです",
                    }), 403
                _c = (ch.get("assignment") or "").strip()
                if _c not in ("", EXEC_OFF_CODE) and not _c.startswith(EXEC_PLAN_PREFIX):
                    return jsonify({
                        "error": "このアカウントで入れられるのは予定だけです",
                    }), 403

        # 役員の予定だけの変更は、確定済みの月でも入れられる（勤務表は変わらないため）
        _only_exec_changes = all(
            safe_int(ch.get("staff_id"), None) in exec_staff_ids for ch in changes
        ) if changes else False
        if (not _only_exec_changes
                and ShiftConfirmation.query.filter_by(year=year, month=month).first()):
            return jsonify({
                "error": "この月は確定済みのため変更できません。先に「確定解除」してください。",
                "confirmed": True,
            }), 409

        first_day = date(year, month, 1)
        last_day = date(year, month, calendar.monthrange(year, month)[1])
        existing = GeneratedShift.query.filter(
            GeneratedShift.date >= first_day, GeneratedShift.date <= last_day
        ).all()
        if not existing:
            return jsonify({"error": "この月のシフトがありません。先に生成してください。"}), 400
        generation_id = _month_generation_id(existing)
        by_key = {(r.staff_id, r.date): r for r in existing}

        valid_codes = set(CARE_ASSIGNMENTS) | set(COOK_ASSIGNMENTS) | {
            p.code for p in ShiftPattern.query.filter_by(staff_group="cooking").all()
        } | _care_time_slot_codes() | {EXEC_OFF_CODE}
        staff_by_id = {s.id: s for s in Staff.query.all()}

        applied = 0
        for ch in changes:
            try:
                d = datetime.strptime(str(ch.get("date")), "%Y-%m-%d").date()
            except (TypeError, ValueError):
                continue
            if not (first_day <= d <= last_day):
                continue
            sid = safe_int(ch.get("staff_id"), None)
            st = staff_by_id.get(sid)
            if st is None:
                continue
            code = (ch.get("assignment") or "").strip()
            row = by_key.get((sid, d))

            # 休憩の時刻だけの変更（2026-11-24 依頼: ステーションの人がデイの中で休む日を表に出す）
            #   2026-12-06 依頼で介護の全員に広げた（手で直したマスにも休憩を入れる）。
            #   調理は対象外。"" で休憩を外す。
            if "break_start" in ch and "assignment" not in ch:
                if row is None or not row.assignment or _is_cook_assignment(row.assignment):
                    continue
                _b = str(ch.get("break_start") or "").strip()
                if _b and not re.fullmatch(r"\d{1,2}:\d{2}", _b):
                    continue
                if _b:
                    _h, _m = _b.split(":")
                    _b = f"{int(_h):02d}:{_m}"
                # 画面で選んだ休憩は「手で決めた」として、並べ直しで動かさない。
                #   "" (自動) を選んだら自動に戻し、ふつうの時刻から並べ直す。
                if _b:
                    row.break_start = _b
                    row.break_manual = True
                else:
                    row.break_manual = False
                    row.break_start = _default_break_for(row.assignment)
                applied += 1
                continue

            # 訪問へ出る時間帯だけの変更（シフト本体は変えない）
            #   ※ assignment が入っている変更は本体の変更として扱う。
            #     画面からは assignment="" (=休み) と visit_slot を一緒に送るため、
            #     ここで取り違えると「休みにしたのに元に戻る」ことになる（2026-08 の不具合）。
            if "visit_slot" in ch and "assignment" not in ch:
                slot = ch.get("visit_slot")
                # "none" = この日は訪問に行かない（早番の既定の訪問を外す）
                slot = slot if slot in ("am", "pm", "none") else None
                if row is None:
                    if slot in (None, "none"):
                        continue
                    # 休みの人に訪問だけを割り当てる場合は訪問のシフトを作る
                    row = GeneratedShift(
                        generation_id=generation_id, date=d, staff_id=sid,
                        assignment=("visit_am" if slot == "am" else "visit_pm"),
                        visit_slot=slot,
                    )
                    db.session.add(row)
                    by_key[(sid, d)] = row
                else:
                    row.visit_slot = slot
                applied += 1
                continue

            if code in ("", "off", "cook_off"):
                if row is not None:
                    db.session.delete(row)
                    by_key.pop((sid, d), None)
                    applied += 1
                continue
            is_exec_code = (code == EXEC_OFF_CODE or code.startswith(EXEC_PLAN_PREFIX))
            if code not in valid_codes and not is_exec_code:
                continue
            is_exec = _is_plan_only_staff(st)
            if is_exec != is_exec_code:
                # 役員は役員の予定だけ、役員以外に役員の予定は入れられない
                continue
            if is_exec_code:
                # 手入力なので長さと改行を整える
                code = " ".join(code.split()).strip()[:30]
            # 区分違いの割り当て（調理職員に介護シフト等）は受け付けない
            is_cook_code = code.startswith("cooking_") or code in COOK_ASSIGNMENTS
            if not is_exec and is_cook_code != (st.staff_group == "cooking"):
                continue
            slot = ch.get("visit_slot")
            slot = slot if slot in ("am", "pm", "none") else None
            if row is None:
                row = GeneratedShift(
                    generation_id=generation_id, date=d, staff_id=sid, assignment=code,
                    visit_slot=slot, break_start=_default_break_for(code),
                )
                db.session.add(row)
                by_key[(sid, d)] = row
            else:
                if row.assignment == code and row.visit_slot == slot:
                    continue
                row.assignment = code
                row.visit_slot = slot
                # 手動変更時は自動で付いた役割をいったん外す（実態と食い違わせない）。
                #   休憩は空にせず、そのパターンのふつうの時刻を入れ直す（2026-12-06 依頼
                #   「手で直したマスにも休憩が入るように」）。並べ直しはこのあと月全体で行う。
                row.bath_role = None
                row.break_start = _default_break_for(code)
                row.break_manual = False
                row.counselor_desk_slots = None
                row.meal_assist = None
            applied += 1

        # 駐車場の手直し（ユーザー依頼 2026-11「手直しの場所にP4/P7/P8の札がほしい」）
        valid_parking = {s.slot_number for s in ParkingSlot.query.all()} | {"コイン"}
        for pc in parking_changes:
            if not isinstance(pc, dict):
                continue
            try:
                d = datetime.strptime(str(pc.get("date")), "%Y-%m-%d").date()
            except (TypeError, ValueError):
                continue
            if not (first_day <= d <= last_day):
                continue
            sid = safe_int(pc.get("staff_id"), None)
            if sid not in staff_by_id:
                continue
            label = str(pc.get("label") or "").strip()
            if label and label not in valid_parking:
                continue
            ParkingAssignment.query.filter_by(date=d, staff_id=sid).delete()
            if label:
                db.session.add(ParkingAssignment(
                    generation_id=generation_id, date=d, staff_id=sid, label=label))
            applied += 1

        db.session.flush()

        # 休憩は2人ずつ・14時までに（2026-11-24 ユーザー依頼）。手直し後の月全体で並べ直す。
        _brk_rows = GeneratedShift.query.filter(
            GeneratedShift.date >= first_day, GeneratedShift.date <= last_day
        ).all()
        _care_nurse_ids = {s.id for s in Staff.query.filter_by(count_as_care=True).all()}
        _brk_by_day = {}
        for _r in _brk_rows:
            _brk_by_day.setdefault(_r.date, []).append(_r)
        for _rows in _brk_by_day.values():
            # 勤務時間の札（ステーションの応援など）の休憩は手で入れた時刻のまま動かさない
            _items = [{"assignment": _r.assignment, "break_start": _r.break_start,
                       "bath_role": _r.bath_role, "meal_assist": _r.meal_assist,
                       "break_manual": bool(_r.break_manual),
                       "staff_id": _r.staff_id, "_row": _r} for _r in _rows
                      if not str(_r.assignment or "").startswith("wt_")]
            if limit_simultaneous_breaks(_items, care_nurse_ids=_care_nurse_ids):
                for _it in _items:
                    if _it["_row"].break_start != _it["break_start"]:
                        _it["_row"].break_start = _it["break_start"]
        db.session.flush()

        # 変更後の内容で警告を再計算（人数不足・公休など）
        rows = GeneratedShift.query.filter(
            GeneratedShift.date >= first_day, GeneratedShift.date <= last_day
        ).all()
        shifts_data = [r.to_dict() for r in rows]
        new_warnings = recompute_warnings_from_shifts(
            shifts_data, _staff_list_for_validation(year, month),
            _settings_for_validation(), year, month,
        )
        ShiftWarning.query.filter_by(generation_id=generation_id).delete()
        for w in new_warnings:
            db.session.add(ShiftWarning(
                generation_id=generation_id, date=date.fromisoformat(w["date"]),
                warning_type=w["warning_type"], message=w["message"],
            ))
        db.session.commit()
        return jsonify({
            "applied": applied,
            "warning_count": len(new_warnings),
            "warnings": new_warnings,
        })

    @app.route("/api/oncall", methods=["POST"])
    def api_oncall_set():
        """オンコール担当を手で入れ替える（date, staff_id）。staff_id 未指定で解除。"""
        data = request.get_json(silent=True) or {}
        try:
            d = datetime.strptime(str(data.get("date")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return jsonify({"error": "日付が正しくありません"}), 400
        if ShiftConfirmation.query.filter_by(year=d.year, month=d.month).first():
            return jsonify({"error": "この月は確定済みのため変更できません。", "confirmed": True}), 409

        first_day = date(d.year, d.month, 1)
        last_day = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        gen_row = GeneratedShift.query.filter(
            GeneratedShift.date >= first_day, GeneratedShift.date <= last_day
        ).first()
        if gen_row is None:
            return jsonify({"error": "この月のシフトがありません。"}), 400
        generation_id = gen_row.generation_id

        sid = safe_int(data.get("staff_id"), None)
        existing = OncallAssignment.query.filter_by(
            generation_id=generation_id, date=d
        ).first()
        if sid is None:
            if existing is not None:
                db.session.delete(existing)
            db.session.commit()
            return jsonify({"date": d.isoformat(), "staff_id": None, "name": ""})
        st = Staff.query.get(sid)
        if st is None:
            return jsonify({"error": "職員が見つかりません"}), 400
        if existing is None:
            db.session.add(OncallAssignment(
                generation_id=generation_id, date=d, staff_id=sid,
            ))
        else:
            existing.staff_id = sid
        db.session.commit()
        return jsonify({"date": d.isoformat(), "staff_id": sid, "name": st.name})

    @app.route("/api/shifts/<int:year>/<int:month>/confirm", methods=["POST"])
    def api_shift_confirm(year, month):
        """その月のシフトを「確定」する（確定者・確定日時JSTを記録、月ごとに上書き）。"""
        if month < 1 or month > 12:
            return jsonify({"error": "month は 1〜12 で指定してください"}), 400
        first_day = date(year, month, 1)
        last_day = date(year, month, calendar.monthrange(year, month)[1])
        has_shifts = GeneratedShift.query.filter(
            GeneratedShift.date >= first_day, GeneratedShift.date <= last_day
        ).first() is not None
        if not has_shifts:
            return jsonify({"error": "この月のシフトがありません。先に生成してください。"}), 400

        conf = ShiftConfirmation.query.filter_by(year=year, month=month).first()
        if conf is None:
            conf = ShiftConfirmation(year=year, month=month)
            db.session.add(conf)
        conf.confirmed_by = session.get("user", "")
        conf.confirmed_role = session.get("role", "")
        conf.confirmed_at = _now_jst()
        db.session.commit()
        return jsonify(conf.to_dict())

    @app.route("/api/shifts/<int:year>/<int:month>/confirm", methods=["DELETE"])
    def api_shift_unconfirm(year, month):
        """その月のシフト確定を解除する（再生成できるようにする）。"""
        conf = ShiftConfirmation.query.filter_by(year=year, month=month).first()
        if conf:
            db.session.delete(conf)
            db.session.commit()
        return jsonify({"message": "確定を解除しました", "confirmation": None})

    # -----------------------------------------------------------------
    # API ルート — エクスポート
    # -----------------------------------------------------------------
    def _build_export_payload(generation_id):
        """Excel/CSV/PDF 共通: 生成IDからエクスポート用データ一式を組み立てる。
        戻り値: (shifts_data, warnings_data, staff_list_data, year, month, oncall_map)
        該当シフトが無ければ None。
        """
        # 生成IDは「どの月か」を知るためだけに使い、中身は画面と同じく
        #   その月のシフトを全部読む（2026-12-21 不具合:「画面は直っているのに印刷が古い」）。
        #   再作成で残した固定・役員の行や、手で足したマスは生成IDが違うことがあり、
        #   生成IDで絞ると印刷から抜け落ちていた。
        head = GeneratedShift.query.filter_by(generation_id=generation_id).first()
        if head is None:
            return None
        _gy, _gm = head.date.year, head.date.month
        _g_first = date(_gy, _gm, 1)
        _g_last = date(_gy, _gm, calendar.monthrange(_gy, _gm)[1])
        shifts = (
            GeneratedShift.query.filter(
                GeneratedShift.date >= _g_first, GeneratedShift.date <= _g_last,
            )
            .order_by(GeneratedShift.date, GeneratedShift.staff_id)
            .all()
        )

        # 曜日行の「デイ／訪問」注記を設定画面の営業曜日に合わせる（画面カレンダーと同じ）
        _st = ShiftSettings.query.first()

        def _dow_list(raw):
            # None（列なし／設定未作成）は既定値据え置き、空文字は「無し」の明示指定。
            if raw is None:
                return None
            return [
                int(x) for x in raw.split(",")
                if x.strip().isdigit() and 0 <= int(x) <= 6
            ]

        configure_operating_days(
            floor3_day_service_days=_dow_list(getattr(_st, "floor3_day_service_days", None)),
            floor3_visit_days=_dow_list(getattr(_st, "floor3_visit_days", None)),
            floor2_day_service_days=_dow_list(getattr(_st, "floor2_day_service_days", None)),
            floor2_visit_days=_dow_list(getattr(_st, "floor2_visit_days", None)),
            external_day_service_days=_dow_list(
                getattr(_st, "external_day_service_days", None)
            ),
        )

        year, month = _gy, _gm
        warnings = (
            ShiftWarning.query.filter(
                ShiftWarning.date >= _g_first, ShiftWarning.date <= _g_last,
            )
            .order_by(ShiftWarning.date)
            .all()
        )

        # 休職中・（その月より前に）退職した職員は印刷一覧に載せない。
        staffs = _active_staff_for_month(year, month)
        _active_ids = {st.id for st in staffs}
        on_leave_ids = {
            st.id for st in Staff.query.all() if st.id not in _active_ids
        }

        # 休み希望（この月）: 出力の休みセルを「希望休」と表示するため登録する
        _first_day = date(year, month, 1)
        _last_day = date(year, month, calendar.monthrange(year, month)[1])
        _dayoff_map = {}
        for _r in DayOffRequest.query.filter(
            DayOffRequest.date >= _first_day, DayOffRequest.date <= _last_day
        ).all():
            _dayoff_map.setdefault(_r.date.isoformat(), []).append(_r.staff_id)
        register_day_off_requests(_dayoff_map)

        # 駐車場（依頼文24）: (date, staff_id) → ラベル。各シフト項目に付与して
        #   Excel/PDF のセルに表示できるようにする（生成ロジックには非干渉）。
        parking_rows = ParkingAssignment.query.filter(
            ParkingAssignment.date >= _g_first, ParkingAssignment.date <= _g_last,
        ).all()
        parking_lookup = {(r.date.isoformat(), r.staff_id): r.label for r in parking_rows}

        shifts_data = []
        for s in shifts:
            # 休職中の職員のシフト行は出力に含めない（念のための防御。通常は生成時点で除外済み）
            if s.staff_id in on_leave_ids:
                continue
            d = {
                "date": s.date.isoformat(),
                "staff_id": s.staff_id,
                "staff_name": s.staff.name if s.staff else "",
                "assignment": s.assignment,
                "is_phone_duty": s.is_phone_duty,
                "break_start": s.break_start,
                "bath_role": s.bath_role,
                "visit_slot": s.visit_slot,
                "meal_assist": s.meal_assist,
                "parking_label": parking_lookup.get((s.date.isoformat(), s.staff_id)),
            }
            # ③ 相談員事務スロット
            if s.counselor_desk_slots:
                try:
                    d["counselor_desk_slots"] = json.loads(s.counselor_desk_slots)
                except (ValueError, TypeError):
                    pass
            shifts_data.append(d)

        warnings_data = [
            {
                "date": w.date.isoformat(),
                "warning_type": w.warning_type or "",
                "message": w.message or "",
            }
            for w in warnings
        ]
        # ④ 資格データ
        _staff_qual_ids, staff_qual_names, staff_qual_codes = _build_staff_qualification_maps()

        staff_list_data = [
            {
                "id": st.id,
                "name": st.name,
                "department": st.staff_group,
                "qualifications": staff_qual_names.get(st.id, []),
                "qualification_codes": staff_qual_codes.get(st.id, []),
                "job_category": getattr(st, "job_category", "caregiver") or "caregiver",
                "count_as_care": bool(getattr(st, "count_as_care", False)),
            }
            for st in staffs
        ]

        oncall_rows = OncallAssignment.query.filter(
            OncallAssignment.date >= _g_first, OncallAssignment.date <= _g_last,
        ).all()
        oncall_map = {r.date.isoformat(): (r.staff.name if r.staff else "") for r in oncall_rows}

        # 希望休の日・出られない曜日の勤務（画面と同じ警告を印刷にも出す）
        _active_rows = [s for s in shifts if s.staff_id not in on_leave_ids]
        warnings_data += _request_conflict_warnings(year, month, _active_rows, staffs)
        warnings_data += _break_floor_warnings_for(_active_rows, staffs)

        # 調理シフト種類マスタのラベル（新種類の Excel/CSV/PDF 表示用）
        cook_labels = {
            p.code: p.label
            for p in ShiftPattern.query.filter_by(staff_group="cooking").all()
        }

        return shifts_data, warnings_data, staff_list_data, year, month, oncall_map, cook_labels

    def _jp_export_filename(year, month, group, half, ext):
        """依頼文26: 分かりやすい日本語のダウンロード名を生成する。
        例: シフト表_2026年7月_介護看護_前半.pdf
        非ASCII名はsend_file(Werkzeug)がfilename*=UTF-8''で自動エンコードする。
        """
        group_jp = "調理" if group == "cooking" else "介護看護"
        half_jp = "後半" if half == "second" else "前半"
        return f"シフト表_{year}年{month}月_{group_jp}_{half_jp}.{ext}"

    @app.route("/api/export/<generation_id>/excel", methods=["GET"])
    def api_export_excel(generation_id):
        """Excel ダウンロード。
        group/half クエリ指定時は PDFと同じ4分割（1シート）、無指定なら従来の全月2シート。
        """
        payload = _build_export_payload(generation_id)
        if payload is None:
            return jsonify({"error": "該当するシフトデータがありません"}), 404
        shifts_data, warnings_data, staff_list_data, year, month, oncall_map, cook_labels = payload

        group = request.args.get("group")
        half = request.args.get("half")
        role = session.get("role", "")
        if group in ("care", "cooking") and half in ("first", "second"):
            # 依頼文23-A: 4分割Excel（介護看護/調理 × 前半/後半）
            buf = export_excel_group_half(
                shifts_data, warnings_data, staff_list_data, year, month,
                group=group, half=half, oncall_map=oncall_map, cook_labels=cook_labels,
            )
            filename = _jp_export_filename(year, month, group, half, "xlsx")
        else:
            buf = export_excel(
                shifts_data, warnings_data, staff_list_data, year, month,
                oncall_map=oncall_map, cook_labels=cook_labels,
            )
            filename = f"シフト{role}{_now_jst().strftime('%y%m%d')}.xlsx"

        return send_file(
            buf,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=filename,
        )

    @app.route("/api/export/<generation_id>/csv", methods=["GET"])
    def api_export_csv(generation_id):
        """CSV ファイルとしてダウンロード"""
        payload = _build_export_payload(generation_id)
        if payload is None:
            return jsonify({"error": "該当するシフトデータがありません"}), 404
        shifts_data, warnings_data, staff_list_data, year, month, oncall_map, cook_labels = payload

        csv_string = export_csv(shifts_data, warnings_data, staff_list_data, year, month, oncall_map=oncall_map, cook_labels=cook_labels)
        role = session.get("role", "")
        filename = f"シフト{role}{_now_jst().strftime('%y%m%d')}.csv"

        buf = BytesIO(csv_string.encode("utf-8"))
        buf.seek(0)

        return send_file(
            buf,
            mimetype="text/csv; charset=utf-8",
            as_attachment=True,
            download_name=filename,
        )

    @app.route("/api/export/<generation_id>/pdf", methods=["GET"])
    def api_export_pdf(generation_id):
        """PDF ファイルとしてダウンロード（4種: 介護看護/調理 × 前半/後半）。

        クエリ: ?group=care|cooking & half=first|second
        """
        group = request.args.get("group", "care")
        if group not in ("care", "cooking"):
            group = "care"
        half = request.args.get("half", "first")
        if half not in ("first", "second"):
            half = "first"

        payload = _build_export_payload(generation_id)
        if payload is None:
            return jsonify({"error": "該当するシフトデータがありません"}), 404
        shifts_data, warnings_data, staff_list_data, year, month, oncall_map, cook_labels = payload

        buf = export_pdf(
            shifts_data, warnings_data, staff_list_data, year, month,
            group=group, half=half, oncall_map=oncall_map, cook_labels=cook_labels,
        )
        # ファイル名（依頼文26）: シフト表_{年}年{月}月_{介護看護|調理}_{前半|後半}.pdf
        filename = _jp_export_filename(year, month, group, half, "pdf")

        return send_file(
            buf,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
        )

    @app.route("/api/export/<generation_id>/pdf-individual", methods=["GET"])
    def api_export_pdf_individual(generation_id):
        """職員1人ずつの月間カレンダーPDF（縦A4）。

        クエリ: ?staff_id=N を付けるとその職員1名のPDF。
        無指定なら在籍職員全員を「1人1ファイルのPDF」にしてZIPでまとめて返す。
        休職者は _build_export_payload の時点で除外されるため出力に含まれない。
        """
        payload = _build_export_payload(generation_id)
        if payload is None:
            return jsonify({"error": "該当するシフトデータがありません"}), 404
        shifts_data, warnings_data, staff_list_data, year, month, oncall_map, cook_labels = payload

        if not staff_list_data:
            return jsonify({"error": "対象の職員がいません"}), 404

        def _safe_name(nm):
            return re.sub(r'[\\/:*?"<>|]', "_", nm).replace(" ", "")

        staff_id_arg = request.args.get("staff_id")
        if staff_id_arg:
            # --- 個別1名: 単一PDF ---
            try:
                sid = int(staff_id_arg)
            except (TypeError, ValueError):
                return jsonify({"error": "staff_id が不正です"}), 400
            match = next((s for s in staff_list_data if s["id"] == sid), None)
            if match is None:
                return jsonify({"error": "対象の職員が見つかりません（休職中または存在しません）"}), 404
            buf = export_pdf_individual(
                shifts_data, staff_list_data, year, month,
                staff_ids=[sid], oncall_map=oncall_map, cook_labels=cook_labels,
            )
            filename = f"シフト表_{year}年{month:02d}月_{_safe_name(match['name'])}.pdf"
            return send_file(
                buf, mimetype="application/pdf",
                as_attachment=True, download_name=filename,
            )

        # --- 全員: 1人1ファイルのPDFを作りZIPでまとめる ---
        zip_buf = BytesIO()
        used_names = set()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for s in staff_list_data:
                pdf_buf = export_pdf_individual(
                    shifts_data, staff_list_data, year, month,
                    staff_ids=[s["id"]], oncall_map=oncall_map, cook_labels=cook_labels,
                )
                base = f"シフト表_{year}年{month:02d}月_{_safe_name(s['name'])}"
                entry = f"{base}.pdf"
                idx = 2
                while entry in used_names:  # 同名職員がいても衝突しないよう連番
                    entry = f"{base}_{idx}.pdf"
                    idx += 1
                used_names.add(entry)
                zf.writestr(entry, pdf_buf.getvalue())
        zip_buf.seek(0)
        return send_file(
            zip_buf,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"シフト表_個別_{year}年{month:02d}月.zip",
        )

    @app.route("/api/export/excel-to-pdf", methods=["POST"])
    def api_export_excel_to_pdf():
        """依頼文23-B: アップロードされた（手直し済み）Excelの内容から該当PDFを作る。
        アプリの保存データは一切使わない・変更しない。フォーム: file, group, half。
        """
        f = request.files.get("file")
        if f is None or not f.filename:
            return jsonify({"error": "Excelファイルを選択してください"}), 400
        group = request.form.get("group", "care")
        if group not in ("care", "cooking"):
            group = "care"
        half = request.form.get("half", "first")
        if half not in ("first", "second"):
            half = "first"
        try:
            file_bytes = f.read()
            buf, year, month = export_pdf_from_excel(file_bytes, group=group, half=half)
        except Exception as e:  # 形式不一致など
            return jsonify({"error": f"Excelの読み取りに失敗しました: {e}"}), 400

        # 依頼文26: アップロード由来でも同じ日本語命名（対象月はExcelから取得）
        filename = _jp_export_filename(year, month, group, half, "pdf")
        return send_file(
            buf,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
        )

    # -----------------------------------------------------------------
    # 依頼文41: 手修正Excel → 保存シフトへの反映（確認→範囲限定上書き・バックアップ）
    #   依頼文23（アップロード→PDF・データ不変）は別ルートで温存。こちらは「反映する」専用。
    # -----------------------------------------------------------------
    def _db_file_path():
        return app.config["SQLALCHEMY_DATABASE_URI"].replace("sqlite:///", "")

    def _upload_tmp_dir():
        d = os.path.join(os.path.dirname(_db_file_path()), "shift_upload_tmp")
        os.makedirs(d, exist_ok=True)
        return d

    def _group_staff_rows(group, year=None, month=None):
        # 休職中は出力（Excel/PDF/CSV）に出さないため、反映の「期待職員セット」からも除外する。
        # これを含めると休職者が出力に無いことを「ファイルに不足」と誤検知し構造不一致になる（依頼文44-c）。
        # 退職者も同様（退職月までは在籍扱いなので、対象月で判定する）。
        if year and month:
            staffs = _active_staff_for_month(year, month)
        else:
            staffs = _ordered_staff(
                Staff.query.filter_by(on_leave=False, retired=False)).all()
        if group == "cooking":
            return [s for s in staffs if s.staff_group == "cooking"]
        return [s for s in staffs if s.staff_group != "cooking"]

    def _validate_upload_structure(parsed, group):
        """ファイルの職員行が DB の当該グループ職員と一致するか検査（構造崩れ＝反映拒否）。"""
        db_staff = _group_staff_rows(group, parsed.get("year"), parsed.get("month"))
        db_names = [s.name for s in db_staff]
        file_names = parsed["staff_names"]
        seen = {}
        for n in file_names:
            seen[n] = seen.get(n, 0) + 1
        errors = []
        dups = sorted([n for n, c in seen.items() if c > 1])
        unknown = [n for n in file_names if n not in set(db_names)]
        missing = [n for n in db_names if n not in set(file_names)]
        if dups:
            errors.append("職員名の重複: " + "、".join(dups))
        if unknown:
            errors.append("アプリに存在しない職員名（氏名改変の可能性）: " + "、".join(unknown))
        if missing:
            errors.append("ファイルに不足している職員（行削除の可能性）: " + "、".join(missing))
        return errors, {s.name: s.id for s in db_staff}

    def _norm_slots(value):
        if not value:
            return None
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                return None
        if not value:
            return None
        return sorted(set(int(x) for x in value))

    def _norm_state(st):
        return (
            (st.get("assignment") or "off"),
            (st.get("bath_role") or None),
            tuple(_norm_slots(st.get("desk_slots")) or ()),
        )

    def _derive_break(stt):
        """役割から休憩開始を再導出（依頼文41・変更セルのみ。非表示項目）。"""
        if stt.get("bath_role") == "中":
            return "11:30"
        if stt.get("assignment") == "nurse_short":
            return "13:00"
        if stt.get("assignment") in ("visit_am", "visit_pm"):
            return None
        if stt.get("assignment", "").startswith("cooking_"):
            return None
        return "12:30"

    def _derive_meal(stt):
        if stt.get("bath_role") == "中":
            return "12:30-13:00"
        return None

    def _backup_db_file(year, month):
        src = _db_file_path()
        bdir = os.path.join(os.path.dirname(src), "shift_backups")
        os.makedirs(bdir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = os.path.join(bdir, f"shift_backup_{year}{month:02d}_{ts}.db")
        shutil.copy2(src, dst)
        return dst

    def _settings_for_validation():
        so = ShiftSettings.query.first()
        closed = [int(x) for x in (so.closed_days or "").split(",") if x.strip()] if so and so.closed_days else []
        cdates = [x.strip() for x in (getattr(so, "closed_dates", "") or "").split(",") if x.strip()]
        placement = [r.to_dict() for r in PlacementRule.query.filter_by(is_active=True).all()]
        # 営業曜日は階別の設定から計算する（生成時と同じ見方にそろえる）
        _op_days = so.operating_day_sets() if so else {"visit": [], "no_day_service": []}
        vdays = _op_days["visit"]
        nods = _op_days["no_day_service"]
        return {
            "closed_days": closed, "closed_dates": cdates, "visit_operating_days": vdays,
            "no_day_service_days": nods,
            "sunday_like_dates": [
                x.strip() for x in (getattr(so, "sunday_like_dates", "") or "").split(",")
                if x.strip()
            ],
            "min_day_service": getattr(so, "min_day_service", 0) or 0,
            "min_visit_am": getattr(so, "min_visit_am", 0) or 0,
            "min_visit_pm": getattr(so, "min_visit_pm", 0) or 0,
            "min_bath_mid": getattr(so, "min_bath_mid", 0) or 0,
            "min_bath_out": getattr(so, "min_bath_out", 0) or 0,
            "min_early_staff": getattr(so, "min_early_staff", 1) or 0,
            "min_late_staff": getattr(so, "min_late_staff", 1) or 0,
            # 曜日ごとの介護配置人数（警告の判定にも使う。2026-08 の依頼）
            "care_min_by_weekday": _parse_wd_counts(
                getattr(so, "care_min_by_weekday", "")),
            "care_max_by_weekday": _parse_wd_counts(
                getattr(so, "care_max_by_weekday", "")),
            "placement_rules": placement,
        }

    def _staff_list_for_validation(year=None, month=None):
        qm, qn, qc = _build_staff_qualification_maps()
        rows = (
            _active_staff_for_month(year, month) if (year and month)
            else _ordered_staff(
                Staff.query.filter_by(on_leave=False, retired=False)).all()
        )
        return [
            {"id": s.id, "name": s.name,
             "qualification_codes": qc.get(s.id, []),
             "qualifications": qn.get(s.id, []),
             "job_category": getattr(s, "job_category", "caregiver") or "caregiver",
             "count_as_care": bool(getattr(s, "count_as_care", False)),
             "public_holiday_target": _public_holiday_target(s, year, month),
             "public_holiday_min_off": _public_holiday_min_off(s, year, month),
             "public_holiday_warn": _public_holiday_is_warned(s)}
            for s in rows
        ]

    @app.route("/api/shift/upload-preview", methods=["POST"])
    def api_shift_upload_preview():
        """依頼文41-A: 手修正Excelを読み、現在の保存シフトとの差分・解釈不能セルを返す（DB不変）。"""
        f = request.files.get("file")
        if not f or not f.filename:
            return jsonify({"error": "Excelファイルを選択してください"}), 400
        group = request.form.get("group", "care")
        if group not in ("care", "cooking"):
            group = "care"
        half = request.form.get("half", "first")
        if half not in ("first", "second"):
            half = "first"
        file_bytes = f.read()
        try:
            parsed = parse_uploaded_shift_excel(file_bytes, group=group, half=half)
        except Exception as e:
            return jsonify({"error": f"Excelの読み取りに失敗しました: {e}"}), 400
        year, month = parsed["year"], parsed["month"]
        first = date(year, month, 1)
        last = date(year, month, calendar.monthrange(year, month)[1])
        if not GeneratedShift.query.filter(GeneratedShift.date >= first, GeneratedShift.date <= last).first():
            return jsonify({"error": f"{year}年{month}月の保存シフトがありません。先に生成してください。"}), 400
        errors, name_to_id = _validate_upload_structure(parsed, group)
        if errors:
            return jsonify({"error": "ファイル構造が一致しないため反映できません。", "errors": errors}), 400

        staff_ids = list(name_to_id.values())
        rows = GeneratedShift.query.filter(
            GeneratedShift.date >= first, GeneratedShift.date <= last,
            GeneratedShift.staff_id.in_(staff_ids),
        ).all()
        cur = {}
        for r in rows:
            cur[(r.staff_id, r.date.isoformat())] = {
                "assignment": r.assignment, "bath_role": r.bath_role,
                "desk_slots": _norm_slots(r.counselor_desk_slots),
            }
        iso_set = set(parsed["date_isos"])
        diffs = []
        for name, row_states in parsed["cells"].items():
            sid = name_to_id[name]
            for iso, st in row_states.items():
                if iso not in iso_set or st is None:
                    continue
                cur_state = cur.get((sid, iso), {"assignment": "off", "bath_role": None, "desk_slots": None})
                if _norm_state(cur_state) != _norm_state(st):
                    diffs.append({
                        "name": name, "date": iso,
                        "from": state_to_cell_text(cur_state["assignment"], cur_state["bath_role"], cur_state["desk_slots"]),
                        "to": state_to_cell_text(st["assignment"], st["bath_role"], st["desk_slots"]),
                    })
        token = str(uuid.uuid4())
        tmp = _upload_tmp_dir()
        with open(os.path.join(tmp, token + ".xlsx"), "wb") as fp:
            fp.write(file_bytes)
        with open(os.path.join(tmp, token + ".json"), "w", encoding="utf-8") as fp:
            json.dump({"group": group, "half": half, "year": year, "month": month}, fp)
        diffs.sort(key=lambda d: (d["date"], d["name"]))
        return jsonify({
            "token": token, "year": year, "month": month,
            "group_label": ("調理" if group == "cooking" else "介護看護"),
            "range_label": ("前半(1〜15日)" if half != "second" else "後半(16日〜月末)"),
            "diffs": diffs, "diff_count": len(diffs),
            "unparseable": parsed["unparseable"],
        })

    @app.route("/api/shift/upload-apply", methods=["POST"])
    def api_shift_upload_apply():
        """依頼文41-B/C/D: バックアップ→範囲限定で上書き→警告再計算。手修正優先（違反でも反映）。"""
        data = request.get_json(silent=True) or {}
        token = data.get("token") or request.form.get("token", "")
        if not re.match(r"^[0-9a-fA-F-]{36}$", str(token)):
            return jsonify({"error": "不正なトークンです。もう一度アップロードしてください。"}), 400
        tmp = _upload_tmp_dir()
        xlsx_path = os.path.join(tmp, token + ".xlsx")
        meta_path = os.path.join(tmp, token + ".json")
        if not (os.path.exists(xlsx_path) and os.path.exists(meta_path)):
            return jsonify({"error": "プレビュー情報が見つかりません。もう一度アップロードしてください。"}), 400
        with open(meta_path, encoding="utf-8") as fp:
            meta = json.load(fp)
        group, half = meta["group"], meta["half"]
        with open(xlsx_path, "rb") as fp:
            file_bytes = fp.read()
        try:
            parsed = parse_uploaded_shift_excel(file_bytes, group=group, half=half)
        except Exception as e:
            return jsonify({"error": f"Excelの読み取りに失敗しました: {e}"}), 400
        year, month = parsed["year"], parsed["month"]
        errors, name_to_id = _validate_upload_structure(parsed, group)
        if errors:
            return jsonify({"error": "ファイル構造が一致しないため反映できません。", "errors": errors}), 400
        first = date(year, month, 1)
        last = date(year, month, calendar.monthrange(year, month)[1])
        _month_rows = GeneratedShift.query.filter(GeneratedShift.date >= first, GeneratedShift.date <= last).all()
        if not _month_rows:
            return jsonify({"error": f"{year}年{month}月の保存シフトがありません。"}), 400
        gen_id = _month_generation_id(_month_rows)

        # --- C: 反映直前にDBファイルをバックアップ ---
        backup_path = _backup_db_file(year, month)

        # --- B: 範囲限定の書き戻し（当該グループ職員 × 当該半期の日付のみ）---
        staff_ids = list(name_to_id.values())
        rows = GeneratedShift.query.filter(
            GeneratedShift.date >= first, GeneratedShift.date <= last,
            GeneratedShift.staff_id.in_(staff_ids),
        ).all()
        row_map = {(r.staff_id, r.date.isoformat()): r for r in rows}
        iso_set = set(parsed["date_isos"])
        applied = 0
        skipped = 0
        for name, row_states in parsed["cells"].items():
            sid = name_to_id[name]
            for iso, stt in row_states.items():
                if iso not in iso_set:
                    continue
                if stt is None:
                    skipped += 1
                    continue  # 解釈不能セルは上書きしない（原値保持）
                d = date.fromisoformat(iso)
                existing = row_map.get((sid, iso))
                if stt["assignment"] == "off":
                    if existing is not None:
                        db.session.delete(existing)
                        applied += 1
                    continue
                desk_json = json.dumps(stt["desk_slots"]) if stt["desk_slots"] else None
                if existing is None:
                    db.session.add(GeneratedShift(
                        generation_id=gen_id, date=d, staff_id=sid,
                        assignment=stt["assignment"], shift_pattern_code=None,
                        is_phone_duty=False, break_start=_derive_break(stt),
                        counselor_desk_slots=desk_json, bath_role=stt["bath_role"],
                        meal_assist=_derive_meal(stt),
                    ))
                    applied += 1
                else:
                    changed = (
                        existing.assignment != stt["assignment"]
                        or (existing.bath_role or None) != (stt["bath_role"] or None)
                        or _norm_slots(existing.counselor_desk_slots) != (stt["desk_slots"] or None)
                    )
                    if changed:
                        existing.assignment = stt["assignment"]
                        existing.bath_role = stt["bath_role"]
                        existing.counselor_desk_slots = desk_json
                        existing.break_start = _derive_break(stt)
                        existing.meal_assist = _derive_meal(stt)
                        applied += 1

        db.session.flush()
        # --- D: 手修正後の全データで警告を再計算（違反でも拒否しない）---
        all_rows = GeneratedShift.query.filter(
            GeneratedShift.date >= first, GeneratedShift.date <= last
        ).all()
        shifts_data = [r.to_dict() for r in all_rows]
        new_warnings = recompute_warnings_from_shifts(
            shifts_data, _staff_list_for_validation(year, month),
            _settings_for_validation(), year, month
        )
        ShiftWarning.query.filter_by(generation_id=gen_id).delete()
        for w in new_warnings:
            db.session.add(ShiftWarning(
                generation_id=gen_id, date=date.fromisoformat(w["date"]),
                warning_type=w["warning_type"], message=w["message"],
            ))
        db.session.commit()
        try:
            os.remove(xlsx_path)
            os.remove(meta_path)
        except OSError:
            pass
        return jsonify({
            "applied": applied, "skipped_unparseable": skipped,
            "backup": backup_path, "warning_count": len(new_warnings),
            "warnings": new_warnings,
            "message": f"{applied}件のセルを反映しました。バックアップ: {backup_path}",
        })

    return app


# ---------------------------------------------------------------------------
# エントリーポイント
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import webbrowser

    app = create_app()
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    port = int(os.environ.get("PORT", 5050))
    if not debug:
        threading.Timer(1.5, webbrowser.open, args=[f"http://localhost:{port}"]).start()
    app.run(debug=debug, host="0.0.0.0", port=port)
