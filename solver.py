"""
solver.py -- 介護・調理シフト自動作成ソルバーエンジン
OR-Tools CP-SAT を使用した制約充足・最適化ソルバー

介護職員と調理職員を独立した2つのソルバーで処理し、結果をマージして返す。
"""

import calendar
import datetime
import json
import os
import jpholiday
from ortools.sat.python import cp_model


# ===========================================================================
# 公休日数の警告文（ソルバー・画面編集・Excel出力で同じ文言を使う）
# ===========================================================================
def public_holiday_warning(name, set_off, min_off, actual_off, warn=True):
    """公休日数の警告文を返す（目標どおりなら None）。

    設定した公休日数より「休み希望・固定休で必ず休みになる日数」が多い月は、
    そちらを実効目標にする。設定15日・希望休17日で実際22日、のようなケースを
    「差+7日の未達」と赤く出しても直しようがないため。
    （ユーザー指摘 2026-09:「竹下さんは希望休を17日出しているのになぜエラー？」）
    """
    if not warn:
        # パート等の自動算出は目安なので、シフトの目標には使うが警告は出さない
        return None
    set_off = int(set_off or 0)
    if set_off <= 0:
        return None
    min_off = int(min_off or 0)
    effective = max(set_off, min_off)
    if actual_off == effective:
        return None
    diff = actual_off - effective
    if effective > set_off:
        return (
            f"公休日数: {name} 目標{effective}日"
            f"（設定{set_off}日／休み希望・固定休で今月は最低{effective}日）"
            f" / 実際{actual_off}日（差{diff:+d}日）"
        )
    return f"公休日数: {name} 目標{set_off}日 / 実際{actual_off}日（差{diff:+d}日）"


# ===========================================================================
# 介護職員向け アサインメント定数
# ===========================================================================
CARE_ASSIGNMENTS = [
    "off",               # 休み
    "day_pattern1",      # デイ① 8:30-17:30
    "day_pattern2",      # デイ② 9:00-16:00
    "day_pattern3",      # デイ③ 8:30-12:30（午前半日）
    "day_pattern4",      # デイ④ 13:30-17:30（午後半日）
    "day_pattern5",      # デイ⑦ 12:30-16:30（午後半日・1時間前倒し）
    "visit_am",          # 訪問介護午前
    "visit_pm",          # 訪問介護午後
    "day_p3_visit_pm",   # ③デイ+PM訪問（兼務パターンA）
    "visit_am_day_p4",   # AM訪問+④デイ（兼務パターンB）
    "visit_full",        # 終日訪問 8:30-17:30（午前訪問＋午後訪問。分けられない日だけ）
    "early",             # 早番 7:30-16:30（訪問営業日=AM訪問+PMデイ／非営業日=終日デイ）
    "late",              # 遅番 9:30-18:30（終日デイ）
    "nurse_short",       # 看護師短時間 9:30-13:30（看護師のみ選択可・必須枠ではない）
]

CARE_WORKING_ASSIGNMENTS = [a for a in CARE_ASSIGNMENTS if a != "off"]

# 訪問系アサインメント（can_visit=False の職員は不可）
VISIT_ASSIGNMENTS = {"visit_am", "visit_pm", "day_p3_visit_pm", "visit_am_day_p4", "visit_full"}

# 兼務パターン
DUAL_ASSIGNMENTS = {"day_p3_visit_pm", "visit_am_day_p4"}

# 相談員のデスク役（終日相談）を載せられる「終日フロア在席」パターン（依頼文32）。
#   desk役は counselor_desk_slots=[0,1,2,3]（9-17終日）を付けるため、終日勤務の
#   day_pattern1/2 のみを desk席とする（早番/遅番/半日デイ/訪問は desk席にしない）。
_COUNSELOR_DESK_SEAT_PATTERNS = {"day_pattern1", "day_pattern2"}

# 相談員にとっての「介護業務」枠（依頼文32）。desk席(終日相談)を除く全勤務枠。
#   ＝デイ③④・早番・遅番・訪問兼務・単独訪問・看護短時間。お風呂当番(中/外)・
#   食事介助は後処理 _assign_care_roles の役割で、desk相談員は元々除外される。
#   ハード: これら＋desk席超過(2人目のday_pattern1/2)を相談員に割り当てない。
#   ソフト: 「働く相談員のうち desk役1名を超える人数」を介護参加とみなし最小化。
COUNSELOR_CARE_DUTY_ASSIGNMENTS = {
    "day_pattern3", "day_pattern4", "day_pattern5", "visit_am", "visit_pm",
    "day_p3_visit_pm", "visit_am_day_p4", "early", "late", "nurse_short",
}

# 各カテゴリに寄与するアサインメントの集合
# ※ early(早番) は訪問営業日のAMは訪問・非営業日のAMはデイと日替わりのため、
#   AM側(DAY_AM/VISIT_AM/PRESENT_AT_9/11)へは静的集合に含めず、_solve_care 内で日別に加算する。
#   late(遅番 9:30-18:30) は終日デイ扱い（9時半から在席）。
DAY_AM_ASSIGNMENTS = {"day_pattern1", "day_pattern2", "day_pattern3", "day_p3_visit_pm", "late"}
DAY_PM_ASSIGNMENTS = {"day_pattern1", "day_pattern2", "day_pattern4", "day_pattern5",
                      "visit_am_day_p4", "early", "late"}
VISIT_AM_ASSIGNMENTS = {"visit_am", "visit_am_day_p4", "visit_full"}
VISIT_PM_ASSIGNMENTS = {"visit_pm", "day_p3_visit_pm", "visit_full"}

# 9時台の在籍（事業所に物理的にいる人。訪問外出中は含まない）
#   遅番は9:30開始（ユーザー依頼 2026-08:「遅番は9時半から18時半」）。
#   人数チェックは下の PRESENT_AT_930（9時半時点）で行うため、
#   9時ちょうどには未在席の遅番もこの集合に含めてよい。
PRESENT_AT_9 = {
    "day_pattern1", "day_pattern2", "day_pattern3",
    "day_p3_visit_pm",     # AM事業所→PM訪問、9時は事業所にいる
    "late",                # 遅番 9:30開始（判定は9:30時点）
}

# 11時在籍（午前配置 + フルタイム + 午前兼務）
PRESENT_AT_11 = {
    "day_pattern1", "day_pattern2", "day_pattern3",
    "day_p3_visit_pm", "late",
}

# 13時在籍（昼食介助帯。デイ④/午後兼務は13:30開始のため含めない。
#   デイ⑦ day_pattern5 は12:30開始のため13時には在席している）
PRESENT_AT_13 = {
    "day_pattern1", "day_pattern2", "day_pattern5", "early", "late",
}

# 15時在籍（事業所に物理的にいる人。訪問外出中は含まない）
PRESENT_AT_15 = {
    "day_pattern1", "day_pattern2", "day_pattern4", "day_pattern5",
    "visit_am_day_p4",     # AM訪問→PM事業所、15時は事業所にいる
    "early", "late",       # 早番・遅番ともPMは事業所
}

# 依頼文19: 在籍判定時刻を 9時→9時30分 / 15時→14時 に変更。
# 9時30分在籍 = PRESENT_AT_9 に late(9:30開始) を加えたもの（9時ちょうどは未在席だが9:30は在籍）。
# 共有定数 PRESENT_AT_9/PRESENT_FULL_DAY 等には影響させない（別集合として定義）。
PRESENT_AT_930 = PRESENT_AT_9 | {"late"}
# 14時在籍 = 15時在籍と同じ集合（14時も15時も day_pattern1/2/4・早番・遅番・visit_am_day_p4 が在籍）。
PRESENT_AT_14 = set(PRESENT_AT_15)

# 時間帯制限: am_only の職員が取れないアサインメント（午後を含む全パターン）
AM_ONLY_FORBIDDEN = {
    "day_pattern1", "day_pattern2", "day_pattern4", "day_pattern5", "visit_pm",
    "day_p3_visit_pm", "visit_am_day_p4", "visit_full", "early", "late", "nurse_short",
}
# 時間帯制限: pm_only の職員が取れないアサインメント（午前を含む全パターン）
PM_ONLY_FORBIDDEN = {
    "day_pattern1", "day_pattern2", "day_pattern3", "visit_am",
    "visit_am_day_p4", "day_p3_visit_pm", "visit_full", "early", "late", "nurse_short",
}

# 事業所にいるアサインメント（電話当番可能 = デイ系のみ）
DAY_SERVICE_ASSIGNMENTS = {
    "day_pattern1", "day_pattern2", "day_pattern3", "day_pattern4", "day_pattern5",
}
DAY_PATTERN_ASSIGNMENTS = set(DAY_SERVICE_ASSIGNMENTS)

# 全日在籍（9時〜16時を通して事業所にいるパターン）
# 半日パターン・兼務パターンは含まない
PRESENT_FULL_DAY = PRESENT_AT_9 & PRESENT_AT_15
# = {"day_pattern1", "day_pattern2"}

# 各アサインメントの勤務時間帯（分単位 start, end）。
# 職員ごとの勤務時間(work_start_time/work_end_time)の遵守チェックに使用する。
# 兼務パターン(午前+午後)は日全体にまたがるため 8:30-17:30 を採用。
ASSIGNMENT_TIME_RANGES = {
    "day_pattern1":    (8 * 60 + 30, 17 * 60 + 30),  # 8:30-17:30
    "day_pattern2":    (9 * 60,      16 * 60),        # 9:00-16:00
    "day_pattern3":    (8 * 60 + 30, 12 * 60 + 30),   # 8:30-12:30
    "day_pattern4":    (13 * 60 + 30, 17 * 60 + 30),  # 13:30-17:30
    "day_pattern5":    (12 * 60 + 30, 16 * 60 + 30),  # 12:30-16:30
    "visit_am":        (8 * 60 + 30, 12 * 60 + 30),   # 訪問午前
    "visit_pm":        (13 * 60 + 30, 17 * 60 + 30),  # 訪問午後
    "day_p3_visit_pm": (8 * 60 + 30, 17 * 60 + 30),   # 兼務A(午前デイ→午後訪問)
    "visit_am_day_p4": (8 * 60 + 30, 17 * 60 + 30),   # 兼務B(午前訪問→午後デイ)
    "visit_full":      (8 * 60 + 30, 17 * 60 + 30),   # 終日訪問(午前訪問→午後訪問)
    "early":           (7 * 60 + 30, 16 * 60 + 30),   # 早番 7:30-16:30
    "late":            (9 * 60 + 30, 18 * 60 + 30),  # 遅番 9:30-18:30
    "nurse_short":     (9 * 60 + 30, 13 * 60 + 30),   # 看護師短時間 9:30-13:30
}

# 各アサインメントの勤務分数（end - start）。看護師の「合計勤務時間」判定に使用。
ASSIGNMENT_MINUTES = {a: (e - s) for a, (s, e) in ASSIGNMENT_TIME_RANGES.items()}

# デイ利用者がいない曜日（no_day_service_days）の介護人員下限。
#   ユーザー依頼（2026-08）:「デイサービス以外の曜日は介護人数2人いればいい」。
#   デイ午前/午後の人数下限にも、9:30/11/13/14 の在籍下限にも同じ値を使う。
#   settings["no_day_service_min_staff"] で上書き可。
_NO_DAY_SERVICE_MIN_STAFF = 2


def _normalize_wd_counts(value):
    """曜日ごとの人数設定を [int|None]×7（月=0..日=6）に正規化する。

    受け付ける形: None / "" / "3,3,,3,,2,0" / [3,3,None,...] / {0:3, 5:2}
    """
    out = [None] * 7
    if value is None or value == "":
        return out
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, str):
        items = enumerate(value.split(","))
    else:
        items = enumerate(value)
    for wd, raw in items:
        try:
            wd = int(wd)
        except (TypeError, ValueError):
            continue
        if not 0 <= wd <= 6:
            continue
        if raw is None:
            continue
        if isinstance(raw, str):
            raw = raw.strip()
            if raw == "":
                continue
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n >= 0:
            out[wd] = n
    return out

# 調理アサインメントの勤務時間帯（分単位）— 既定（①〜⑤）。
# 依頼文21: 実運用ではこれを「調理シフト種類マスタ(ShiftPattern cooking)」から
# 動的に構築する（_build_cooking_maps）。本定数は既定値／後方互換用。
COOK_ASSIGNMENT_TIME_RANGES = {
    "cooking_1": (6 * 60,  8 * 60),    # ① 6:00-8:00
    "cooking_2": (8 * 60,  13 * 60),   # ② 8:00-13:00
    "cooking_3": (12 * 60, 19 * 60),   # ③ 12:00-19:00
    "cooking_4": (6 * 60,  13 * 60),   # ④ 6:00-13:00
    "cooking_5": (9 * 60,  15 * 60),   # ⑤ 9:00-15:00
}

# 調理カバレッジの固定3区間（分）: [6:00-8:00) / [8:00-12:00) / [12:00-19:00)
_COOK_INTERVALS = [(6 * 60, 8 * 60), (8 * 60, 12 * 60), (12 * 60, 19 * 60)]

# 各区間の「充足」に必要な重なり分数。既定は2時間(120)。
#   朝[6-8)のみ60分に緩和＝6時半/7時開始でも朝食を賄えるとみなす（ユーザー依頼:
#   「朝食は6時か7時から来れば間に合う」「1人で立てられる」）。
#   既存パターン(①6-8/④6-13/⑦6-12は120以上、②⑤⑥は0)の朝判定は不変で、
#   6:30開始(6:30-8=90分)・7:00開始(60分)が新たに朝食充足になる。
_COOK_INTERVAL_MIN_OVERLAP = [60, 120, 120]


def _cook_coverage_from_ranges(time_ranges):
    """各種類の勤務時間と各区間の重なりが所定分数以上なら、その区間を充足(1)。
    朝[6-8)は60分（7:00開始でも可）、昼・夜は120分。"""
    def overlap(a, b):
        return max(0, min(a[1], b[1]) - max(a[0], b[0]))
    return {
        code: tuple(
            1 if overlap(rng, iv) >= _COOK_INTERVAL_MIN_OVERLAP[i] else 0
            for i, iv in enumerate(_COOK_INTERVALS)
        )
        for code, rng in time_ranges.items()
    }


def _hhmm_to_min(value):
    """'HH:MM' を分に変換。空欄・不正値は None を返す（制約なし扱い）。"""
    if not value or not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def _period_from_time_window(time_start, time_end):
    """配置ルールの適用時間帯(時刻)を従来の period(am/pm/all)へ分類する。
    両方空なら None（=保存済み period をそのまま使う）。
    終了≤13:00→"am" / 開始≥13:00→"pm" / それ以外→"all"。
    移行初期値（午前9:00-13:00 / 午後13:00-16:00 / 終日9:00-16:00）はそれぞれ
    am / pm / all に分類され、従来挙動を保つ。
    """
    ts = _hhmm_to_min(time_start)
    te = _hhmm_to_min(time_end)
    if ts is None and te is None:
        return None
    noon = 13 * 60  # 13:00 を午前/午後の境界とする
    if te is not None and te <= noon:
        return "am"
    if ts is not None and ts >= noon:
        return "pm"
    return "all"


_NURSE_QUAL_CODES = {"nurse"}
_NURSE_QUAL_NAMES = {"看護師"}
_NURSE_PT_QUAL_CODES = {"nurse", "pt"}
_NURSE_PT_QUAL_NAMES = {"看護師", "PT", "理学療法士"}
_COUNSELOR_QUAL_CODES = {"counselor", "social_worker"}
_COUNSELOR_QUAL_NAMES = {"相談員", "生活相談員"}


# ===========================================================================
# 調理職員向け アサインメント定数
# ===========================================================================
# 既定の働く調理アサインメント（①〜⑤）。実運用では種類マスタから動的構築。
COOK_WORKING_ASSIGNMENTS = list(COOK_ASSIGNMENT_TIME_RANGES.keys())
COOK_ASSIGNMENTS = ["cook_off"] + COOK_WORKING_ASSIGNMENTS

# 時間帯カバレッジ: 既定は時刻から導出（既存5種類と完全一致）。区間 [6-8)/[8-12)/[12-19)。
COOK_COVERAGE = _cook_coverage_from_ranges(COOK_ASSIGNMENT_TIME_RANGES)


def _bf_off_replacement_map(cook_working, cook_time_ranges, cook_coverage=None):
    """朝食なし日の読み替えマップ {元の記号: 8時開始の記号}。

    ユーザー依頼（2026-08）:「朝ごはんがない日は 6-13 の部分が 8-13 に変換される
    ようにして」。朝食を作らない日は 6:00 開始で出勤する必要がないため、
    8:00 開始・終了時刻が同じ種類があればその記号に読み替える
    （④6:00-13:00 → ②8:00-13:00）。
    終了時刻が同じ種類が無い場合は、昼まで働く 6時台開始（〜13:00以前に終わる）に
    限り 8:00 開始の種類へ寄せる（従来の ⑦6:00-12:00 → ②8:00-13:00 の挙動を維持）。
    それ以外（例 ⑨6:30-14:30）は該当する 8時開始の種類が無いためそのまま。
    """
    ranges = cook_time_ranges or {}
    coverage = cook_coverage or {}
    eight = 8 * 60
    # 8時以降に始まる種類。終了時刻ごとに「最も早く始まる種類」を代表にする。
    #   事務など「調理として数えない」種類は読み替え先にしない。
    late_start = {}         # 終了時刻 -> 記号
    for c in cook_working:
        r = ranges.get(c)
        if not r or r[0] < eight:
            continue
        if coverage and sum(coverage.get(c, (1,))) == 0:
            continue
        cur = late_start.get(r[1])
        if cur is None or ranges[cur][0] > r[0]:
            late_start[r[1]] = c
    by_start8 = {
        e: c for e, c in late_start.items() if ranges[c][0] == eight
    }
    out = {}
    if not late_start:
        return out
    for c in cook_working:
        r = ranges.get(c)
        if not r or r[0] >= eight or r[1] <= eight:
            continue        # 8時以降開始／8時までに終わる(朝専用)はそのまま
        if r[1] in late_start:
            # 終了時刻が同じ種類（④6:00-13:00 → ②8:00-13:00）
            out[c] = late_start[r[1]]
        else:
            # 終了時刻が同じ種類が無ければ、終了時刻が最も近い種類へ寄せる
            #   （⑨6:30-14:30 → 8:00-15:00 / ⑦6:00-12:00 → ②8:00-13:00）
            best_end = min(late_start, key=lambda e: (abs(e - r[1]), e))
            out[c] = late_start[best_end]
    return out


def _seven_start_replacement_map(cook_working, cook_time_ranges, cook_coverage=None):
    """7時より前に始まる調理記号 → 同じ終了時刻で7:00開始の記号 の読み替えマップ。

    ユーザー依頼（2026-11-24）:「調理は朝開始は全員7時から」。
    6:00・6:30 開始の種類で組んだ結果も、出力では 7:00 開始の種類に置き換える
    （④6:00-13:00 → 7:00-13:00、6:30-14:30 → 7:00-14:30 など）。
    朝[6-8)の調理は7:00開始でも足りる扱い（_cook_coverage_from_ranges）なので人数は変わらない。
    7:00開始で終了時刻が同じ種類が無い記号はそのまま（app 側で種類を用意する）。
    """
    ranges = cook_time_ranges or {}
    coverage = cook_coverage or {}
    seven = 7 * 60
    by_end = {}
    for c in cook_working:
        r = ranges.get(c)
        if not r or r[0] != seven:
            continue
        if coverage and sum(coverage.get(c, (1,))) == 0:
            continue
        by_end.setdefault(r[1], c)
    out = {}
    for c in cook_working:
        r = ranges.get(c)
        if r and r[0] < seven and r[1] in by_end:
            out[c] = by_end[r[1]]
    return out


# 新人×ベテランの同行に必要な「勤務時間の重なり」の下限（分）。
#   ユーザー指摘（2026-08）:「大平さんは新人なのに26日は佐藤さんと1時間しか
#   重ならないので指導できない」。1時間程度の重なりは同行とみなさない。
_ONBOARD_MIN_OVERLAP_MIN = 180


def _cook_overlap_map(cook_working, cook_time_ranges,
                      min_overlap=_ONBOARD_MIN_OVERLAP_MIN):
    """各調理記号に対し「勤務時間が十分に重なる記号」の一覧を返す。

    重なりが min_overlap 分未満（接するだけの 6:00-8:00 と 8:00-13:00 や、
    1時間しか重ならない 8:00-13:00 と 12:00-19:00 など）は同行とみなさない。
    新人×ベテランの同行判定に使う（同じ記号・同じ食事帯である必要はない）。
    """
    ranges = cook_time_ranges or {}
    out = {}
    for a in cook_working:
        a_rng = ranges.get(a)
        if not a_rng:
            out[a] = [a]
            continue
        same = []
        for b in cook_working:
            b_rng = ranges.get(b)
            if not b_rng:
                continue
            overlap = min(a_rng[1], b_rng[1]) - max(a_rng[0], b_rng[0])
            # 自分自身（同一記号）は常に同行成立とみなす
            if b == a or overlap >= min_overlap:
                same.append(b)
        out[a] = same or [a]
    return out


def _build_cooking_maps(cooking_types):
    """調理シフト種類マスタ [{code, start_time, end_time}, ...] から
    (working_codes, time_ranges{code:(start_min,end_min)}, coverage{code:tuple}) を構築。
    cooking_types が空なら既定(①〜⑤)を返す。

    counts_as_cooking=False の種類（事務など「調理シフト表には載るが調理はしない」）は
    カバレッジを (0,0,0) にし、調理の充足人数に数えない。出勤枠（組み合わせへの参加）は
    従来どおりなので、その職員のシフトは変わらず組まれる。
    """
    if not cooking_types:
        return (list(COOK_WORKING_ASSIGNMENTS),
                dict(COOK_ASSIGNMENT_TIME_RANGES),
                dict(COOK_COVERAGE))
    codes, ranges = [], {}
    non_cooking_codes = set()
    for t in cooking_types:
        code = t.get("code")
        s = _hhmm_to_min(t.get("start_time") or t.get("start"))
        e = _hhmm_to_min(t.get("end_time") or t.get("end"))
        if not code or s is None or e is None:
            continue
        codes.append(code)
        ranges[code] = (s, e)
        if not t.get("counts_as_cooking", True):
            non_cooking_codes.add(code)
    coverage = _cook_coverage_from_ranges(ranges)
    for code in non_cooking_codes:
        coverage[code] = tuple(0 for _ in _COOK_INTERVALS)
    return codes, ranges, coverage


def _staff_has_any_qualification(
    staff: dict,
    *,
    codes: set[str],
    names: set[str],
) -> bool:
    """資格コード優先で判定し、旧DBの名称差分も補完する。"""
    qual_codes = {
        code for code in staff.get("qualification_codes", [])
        if isinstance(code, str) and code
    }
    if qual_codes.intersection(codes):
        return True

    qual_names = {
        name for name in staff.get("qualification_names", [])
        if isinstance(name, str) and name
    }
    return bool(qual_names.intersection(names))


def _get_counselor_qualification_ids(placement_rules: list[dict]) -> set[int]:
    """配置ルールから相談員資格IDを特定する。"""
    counselor_qual_ids: set[int] = set()
    for rule in placement_rules:
        rule_name = rule.get("name", "")
        if "相談" in rule_name or "counselor" in rule_name.lower():
            counselor_qual_ids.update(rule.get("target_qualification_ids", []))
    return counselor_qual_ids


# ===========================================================================
# 休業日（日付指定）のパース
# ===========================================================================
def _parse_closed_dates(raw) -> set:
    """設定の closed_dates を date の集合にする。

    受け取る形は "YYYY-MM-DD" の文字列リスト（または カンマ区切り文字列）。
    主に年末年始の休業日に使う。曜日休業(closed_days)と同じく全員 off になる。
    """
    if not raw:
        return set()
    if isinstance(raw, str):
        raw = raw.split(",")
    out = set()
    for item in raw:
        if isinstance(item, datetime.date):
            out.add(item)
            continue
        try:
            out.add(datetime.datetime.strptime(str(item).strip(), "%Y-%m-%d").date())
        except (ValueError, TypeError):
            continue
    return out


# ===========================================================================
# 割り当て可能パターンが無い職員（出勤不能）の検出
# ===========================================================================
def _care_allowable_working_assignments(staff: dict, allowed_set: set) -> set:
    """介護職員が静的に割り当て可能な勤務アサインメント集合。
    can_visit / 勤務可能時間帯 / 勤務時間(開始終了) / 許可シフトパターン を
    ソルバーと同じロジックで積集合的に適用する（曜日依存の早番制約は除く近似）。
    """
    allow = set(CARE_WORKING_ASSIGNMENTS)
    if not staff.get("can_visit"):
        allow -= VISIT_ASSIGNMENTS
    ts = staff.get("available_time_slots", "full_day")
    if ts == "am_only":
        allow -= AM_ONLY_FORBIDDEN
    elif ts == "pm_only":
        allow -= PM_ONLY_FORBIDDEN
    ws = _hhmm_to_min(staff.get("work_start_time"))
    we = _hhmm_to_min(staff.get("work_end_time"))
    if ws is not None or we is not None:
        for a in list(allow):
            rng = ASSIGNMENT_TIME_RANGES.get(a)
            if rng and ((ws is not None and rng[0] < ws) or (we is not None and rng[1] > we)):
                allow.discard(a)
    if allowed_set:  # 非空＝制限あり（空集合は全許可セマンティクス）
        for a in ("day_pattern1", "day_pattern2", "day_pattern3",
                  "day_pattern4", "day_pattern5", "early", "late"):
            if a not in allowed_set:
                allow.discard(a)
        for dual, base in (("day_p3_visit_pm", "day_pattern3"),
                           ("visit_am_day_p4", "day_pattern4")):
            if base not in allowed_set:
                allow.discard(dual)
        allowed_visit = allowed_set & VISIT_ASSIGNMENTS
        if allowed_visit:
            for a in VISIT_ASSIGNMENTS:
                if a not in allowed_visit:
                    allow.discard(a)
    # デイ⑦(12:30-16:30) はチェックした職員だけの枠。
    #   「チェックなし＝全パターン許可」にも含めない（solver の割当条件と揃える）。
    if "day_pattern5" not in allowed_set:
        allow.discard("day_pattern5")
    return allow


def _cook_allowable_working_assignments(
    staff: dict, allowed_set: set, cook_time_ranges: dict = None
) -> set:
    """調理職員が静的に割り当て可能な勤務アサインメント集合。

    cook_time_ranges: 調理シフト種類マスタから構築した {code:(start,end)}。
        省略時は既定①〜⑤。⑥⑦⑧など追加種類を含む本番では必ず渡すこと
        （既定だけだと「⑥⑦⑧のみ許可」の職員を誤って出勤不能と判定するため）。
    """
    ranges = cook_time_ranges or COOK_ASSIGNMENT_TIME_RANGES
    allow = set(ranges.keys())
    ws = _hhmm_to_min(staff.get("work_start_time"))
    we = _hhmm_to_min(staff.get("work_end_time"))
    if ws is not None or we is not None:
        for a in list(allow):
            rng = ranges.get(a)
            if rng and ((ws is not None and rng[0] < ws) or (we is not None and rng[1] > we)):
                allow.discard(a)
    if allowed_set:
        allow &= set(allowed_set)
    return allow


def _has_any_available_day(staff: dict) -> bool:
    raw = staff.get("available_days", [])
    if isinstance(raw, str):
        raw = [x for x in raw.split(",") if x.strip()]
    return bool(raw)


def _stranded_reason(staff: dict, dept: str) -> str:
    parts = []
    ws = (staff.get("work_start_time") or "").strip()
    we = (staff.get("work_end_time") or "").strip()
    if ws or we:
        parts.append(f"勤務時間{ws or '?'}〜{we or '?'}")
    ts = staff.get("available_time_slots", "full_day")
    if ts == "am_only":
        parts.append("勤務可能時間帯=午前のみ")
    elif ts == "pm_only":
        parts.append("勤務可能時間帯=午後のみ")
    # 「訪問兼務不可」は介護側のみの判定。調理スタッフには適用しない（依頼文22）。
    if dept != "調理" and not staff.get("can_visit"):
        parts.append("訪問兼務不可")
    cond = "・".join(parts) if parts else "現在の設定"
    return (f"{staff.get('name', '?')}（{dept}）は設定（{cond}）により"
            f"割り当て可能なシフトパターンがありません。出勤不能になるため設定を見直してください。")


def _detect_unassignable_staff(care_staff, cook_staff, allowed_patterns, first_date,
                               cooking_types=None):
    """勤務時間・許可パターン等の積集合で割り当て可能パターンが消える職員を検出。

    cooking_types: 調理シフト種類マスタ（⑥⑦⑧など追加種類を含む）。渡さないと
        既定①〜⑤しか見ず、⑥⑦⑧のみ許可の調理職員を誤って出勤不能と判定する。
    """
    warnings = []
    _, cook_time_ranges, _ = _build_cooking_maps(cooking_types)
    for s in care_staff or []:
        if not _has_any_available_day(s):
            continue
        allowed_set = set(allowed_patterns.get(s["id"]) or [])
        if not _care_allowable_working_assignments(s, allowed_set):
            warnings.append({
                "date": first_date.isoformat(),
                "warning_type": "staff_no_assignable_pattern",
                "message": _stranded_reason(s, "介護"),
            })
    for s in cook_staff or []:
        if not _has_any_available_day(s):
            continue
        allowed_set = set(allowed_patterns.get(s["id"]) or [])
        if not _cook_allowable_working_assignments(s, allowed_set, cook_time_ranges):
            warnings.append({
                "date": first_date.isoformat(),
                "warning_type": "staff_no_assignable_pattern",
                "message": _stranded_reason(s, "調理"),
            })
    return warnings


# ===========================================================================
# メインエントリーポイント
# ===========================================================================
def generate_shift(
    year: int,
    month: int,
    care_staff: list,
    cook_staff: list,
    day_off_requests: list,
    settings: dict,
    allowed_patterns: dict = None,
    locked_shifts: list = None,
) -> tuple[list, list]:
    """
    シフトを自動生成する。

    介護職員と調理職員を独立したソルバーで処理し、結果をマージして返す。

    allowed_patterns: {staff_id: set(assignment_codes)} or None
        エントリがある職員 → そのアサインメントのみ許可
        エントリがない職員 → 全アサインメント許可

    locked_shifts: 固定職員の既存シフト dict のリスト（依頼文28）or None
        各要素は {"date": "YYYY-MM-DD", "staff_id", "assignment", + 役割列...}。
        固定職員はソルバーで既存アサインメントにピン留めし（人数・在籍・重複の計算に
        算入）、生成結果からは除外して返す（既存シフトは呼び出し側＝app.py が温存する）。
        後処理（入浴・相談・食事）も固定職員の既存役割を『使用済み』として扱い、
        残り職員に二重割当しない。
    """
    if allowed_patterns is None:
        allowed_patterns = {}
    if locked_shifts is None:
        locked_shifts = []

    # 固定職員：ピン留め用のアサインメント辞書を作る
    care_ids = {s["id"] for s in care_staff}
    cook_ids = {s["id"] for s in cook_staff}
    locked_ids = {it["staff_id"] for it in locked_shifts}
    locked_assignments = {}
    for it in locked_shifts:
        locked_assignments.setdefault(it["staff_id"], {})[it["date"]] = it["assignment"]
    locked_care_shifts = [it for it in locked_shifts if it["staff_id"] in care_ids]

    num_days = calendar.monthrange(year, month)[1]
    all_dates = [datetime.date(year, month, d) for d in range(1, num_days + 1)]

    # --- 出勤不能チェック: 制約の積集合で割り当て可能パターンが無い職員を検出 ---
    #   矛盾を握りつぶさず警告として表面化する（解は通常どおり続行）。
    unassignable_warnings = _detect_unassignable_staff(
        care_staff, cook_staff, allowed_patterns, all_dates[0],
        cooking_types=settings.get("cooking_types"),
    )

    # --- 介護ソルバー ---
    care_shifts, care_warnings = _solve_care_with_fallback(
        year, month, all_dates, care_staff, day_off_requests, settings,
        allowed_patterns=allowed_patterns,
        locked_assignments=locked_assignments,
    )
    # 固定職員は生成結果から除外（既存シフトは app.py が温存）。
    if locked_ids:
        care_shifts = [it for it in care_shifts if it["staff_id"] not in locked_ids]

    # --- 介護フロアの役割・休憩割当（後処理）---
    # お風呂当番(中2/外1)・相談員(1日1名・終日)・食事介助・固定休憩をまとめて付与。
    # 固定職員の既存役割(locked_care_shifts)は『使用済み』として数え、二重割当を防ぐ。
    care_shifts, role_warnings = _assign_care_roles(
        care_shifts, care_staff, settings, all_dates,
        locked_shifts=locked_care_shifts,
    )
    care_warnings.extend(role_warnings)
    # 休憩が自分の訪問の時間にかからないようにずらす（2026-12-06）
    care_warnings.extend(
        _move_breaks_off_house_visits(
            care_shifts, settings.get("house_visits") or [],
            names={st["id"]: st.get("name", "") for st in care_staff}))

    # --- 調理ソルバー ---
    cook_shifts, cook_warnings = _solve_cooking_with_fallback(
        year, month, all_dates, cook_staff, day_off_requests, settings,
        allowed_patterns=allowed_patterns,
        locked_assignments=locked_assignments,
    )
    if locked_ids:
        cook_shifts = [it for it in cook_shifts if it["staff_id"] not in locked_ids]

    # --- ① 調理の休憩時間（固定のみ）---
    cook_shifts = _assign_break_times(cook_shifts, all_dates)

    return (care_shifts + cook_shifts,
            care_warnings + cook_warnings + unassignable_warnings)


# ===========================================================================
# オンコール（電話当番）割り当て — 出勤と独立した後処理
# ===========================================================================
def assign_oncall(eligible_staff: list, dates: list, max_consecutive: int = 1,
                  fairness_mode: str = "soft", fairness_max: int = 1):
    """オンコール担当を1日1名、各職員の制約を守って割り当てる（決定的）。

    eligible_staff: [{"id": int, "name": str, "unavailable": set(isoformat日付)}, ...]
        unavailable … その職員がオンコールに入れない日（休み希望・勤務不可曜日・
        出勤可能日(whitelist)外・祝日(祝日不可の人) を app.py 側で集約したもの）。
    dates: [datetime.date, ...]  対象月の全日（毎日1名割り当てを試みる）
    max_consecutive: 同一人物が連続で当番に入れる最大日数
                     （既定1＝連続禁止 / 0＝制限なし）
    fairness_mode: オンコール回数の平等化（依頼文43）。
        "off"  … 回数で均さない（直近に入った日が古い順の純ローテーション）
        "soft" … 当番回数の少ない人を優先（spread最小化・既定）
        "hard" … spread（最大−最小）≤ fairness_max を厳守。上限を超えずに
                 割り当てられる担当者がいない日は無理に入れず警告（未割当）。
        ※ 平等化の基準（active）は「構造的に出勤日数が十分にある担当者」とし、
          出勤可能日が極端に少ないスポット職員は基準・spread集計から除外する
          （訪問/遅番平等化が workable_dates 職員を除外するのと同じ思想）。
    fairness_max: hard 時の spread 上限（max−min の許容値）。

    戻り値: (assignments, warnings)
        assignments: [{"date": date, "staff_id": int}, ...]
        warnings:    [{"date": str, "warning_type": str, "message": str}, ...]
    """
    fairness_mode = (fairness_mode or "soft").strip().lower()
    if fairness_mode not in ("off", "soft", "hard"):
        fairness_mode = "soft"
    try:
        fairness_max = max(0, int(fairness_max))
    except (TypeError, ValueError):
        fairness_max = 1
    assignments: list = []
    warnings: list = []

    eligible_ids = [s["id"] for s in eligible_staff]
    if not eligible_ids:
        if dates:
            warnings.append({
                "date": dates[0].isoformat(),
                "warning_type": "oncall_no_eligible",
                "message": "オンコールが有効ですが、オンコール担当者にチェックのある職員がいません。",
            })
        return assignments, warnings

    # 各担当者のオンコール不可日（休み希望・不可曜日・出勤可能日外・祝日 等）
    unavailable = {s["id"]: set(s.get("unavailable") or ()) for s in eligible_staff}

    counts = {sid: 0 for sid in eligible_ids}
    last_day = {sid: -1 for sid in eligible_ids}  # 直近に当番だった日index（公平性のタイブレーク）
    prev_staff = None
    prev_run = 0  # prev_staff が直前まで連続している日数

    # 平等化の基準集合（active）= 当月のオンコール可能日が月の半分以上ある担当者。
    #   出勤可能日が極端に少ないスポット職員を基準に含めると spread が見かけ上ふくらむため除外。
    n_days = len(dates)
    avail_count = {
        sid: sum(1 for d in dates if d.isoformat() not in unavailable[sid])
        for sid in eligible_ids
    }
    active_ids = [sid for sid in eligible_ids if avail_count[sid] >= (n_days // 2)]
    if not active_ids:
        active_ids = list(eligible_ids)

    def _sort_key(sid):
        # off=回数で均さない（純ローテーション）／ soft・hard=回数の少ない順
        if fairness_mode == "off":
            return (last_day[sid], sid)
        return (counts[sid], last_day[sid], sid)

    for i, d in enumerate(dates):
        d_iso = d.isoformat()
        # その日にオンコール可能な担当者（制約に違反しない人）
        available = [sid for sid in eligible_ids if d_iso not in unavailable[sid]]

        # 連続上限に達している直前担当者はブロック
        blocked = set()
        if max_consecutive and max_consecutive > 0 and prev_staff is not None:
            if prev_run >= max_consecutive:
                blocked.add(prev_staff)

        candidates = [sid for sid in available if sid not in blocked]
        if not candidates:
            # 連続回避だけは緩和してよい（制約=休み希望等は緩和しない）
            candidates = list(available)

        if not candidates:
            # この日は制約を守れる担当者がいない → 無理に入れず警告（連勤カウントもリセット）
            warnings.append({
                "date": d_iso,
                "warning_type": "oncall_no_available",
                "message": "この日はオンコールに入れる担当者がいません"
                           "（全員が休み希望・勤務不可曜日・出勤可能日外・祝日不可のいずれか）。",
            })
            prev_staff = None
            prev_run = 0
            continue

        # hard: spread上限を厳守。active職員の最小回数+上限 を超える割当を禁止。
        #   （スポット職員は基準外なので上限判定から除外＝coverage優先で入れてよい）
        if fairness_mode == "hard":
            base_min = min(counts[sid] for sid in active_ids)
            cap = base_min + fairness_max
            hard_cands = [c for c in candidates if (c not in active_ids) or counts[c] < cap]
            if hard_cands:
                candidates = hard_cands
            else:
                # 上限を超えずに入れられる人がいない → この日は無理に割り当てず警告
                warnings.append({
                    "date": d_iso,
                    "warning_type": "oncall_fairness_cap",
                    "message": f"オンコール回数の平等化（hard）: spread上限{fairness_max}を超えずに"
                               "割り当てられる担当者がいないため、この日は未割当にしました。",
                })
                prev_staff = None
                prev_run = 0
                continue

        chosen = min(candidates, key=_sort_key)

        assignments.append({"date": d, "staff_id": chosen})
        counts[chosen] += 1
        last_day[chosen] = i
        if chosen == prev_staff:
            prev_run += 1
        else:
            prev_staff = chosen
            prev_run = 1

    # 平等化の達成度（active職員間の spread）を情報として報告（依頼文43）。
    if fairness_mode in ("soft", "hard") and active_ids and dates:
        active_counts = [counts[sid] for sid in active_ids]
        spread = max(active_counts) - min(active_counts)
        if spread > 0:
            warnings.append({
                "date": dates[0].isoformat(),
                "warning_type": "oncall_fairness_info",
                "message": f"オンコール回数の平等化（{fairness_mode}）: "
                           f"主要担当者間の回数の差（最大−最小）={spread}回",
            })

    return assignments, warnings


# ===========================================================================
# ① 休憩時間ずらし（後処理）
# ===========================================================================
# 固定休憩時間（兼務パターン・調理通しは休憩時刻が決まっている）
_FIXED_BREAK = {
    "day_p3_visit_pm": "12:30",  # 兼務A: 12:30-13:30
    "visit_am_day_p4": "12:30",  # 兼務B: 12:30-13:30
    "visit_full":      "12:30",  # 終日訪問: 12:30-13:30
    "cooking_4":       "08:00",  # 調理通し: 8:00-9:00
}

# ずらし対象パターン（フルタイム勤務）
_STAGGER_PATTERNS = {"day_pattern1", "day_pattern2"}

# 利用可能な休憩スロット（開始時刻）
# 各スロット60分間隔で重複なし。7スロットで最大7名を個別に分散。
_BREAK_SLOTS = ["10:00", "11:00", "12:00", "13:00", "14:00", "15:00", "16:00"]

# パターン別の許可スロット（退勤時刻を超える休憩を防止）
_ALLOWED_BREAK_SLOTS = {
    "day_pattern1": _BREAK_SLOTS,                        # 8:30-17:30 → 全スロットOK
    "day_pattern2": [s for s in _BREAK_SLOTS if s < "15:00"],  # 9:00-16:00 → 14:00まで
}


def _to_minutes(hhmm: str) -> int:
    """HH:MM -> 分"""
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _break_overlaps_slot(break_start: str, slot_idx: int) -> bool:
    """休憩(1時間)が相談スロット(2時間)と重なるか。"""
    if not break_start:
        return False
    slot_windows = [
        (_to_minutes("9:00"), _to_minutes("11:00")),
        (_to_minutes("11:00"), _to_minutes("13:00")),
        (_to_minutes("13:00"), _to_minutes("15:00")),
        (_to_minutes("15:00"), _to_minutes("17:00")),
    ]
    break_start_min = _to_minutes(break_start)
    break_end_min = break_start_min + 60
    slot_start_min, slot_end_min = slot_windows[slot_idx]
    return max(break_start_min, slot_start_min) < min(break_end_min, slot_end_min)


def _assign_break_times(shifts_data, all_dates, fixed_break_by_staff=None):
    """各シフトに個人別の休憩開始時刻を割り当てる。

    - day_pattern1/day_pattern2: 7スロットにずらして割り当て（パターン別に許可スロットをフィルタ）
    - 兼務・調理通し: 固定時刻
    - 半日パターン(day_pattern3/4)・訪問のみ: 休憩なし
    """
    if fixed_break_by_staff is None:
        fixed_break_by_staff = {}

    # 日付別にグルーピング
    date_items = {}
    for item in shifts_data:
        date_items.setdefault(item["date"], []).append(item)

    # 月間の各スロット別割り当て回数（公平性用）
    # {staff_id: {slot: count}}
    staff_slot_history = {}
    day_counter = 0

    for dt in all_dates:
        d_str = dt.strftime("%Y-%m-%d")
        day_items = date_items.get(d_str, [])

        # 1. 固定休憩を割り当て
        daily_slot_usage = {slot: 0 for slot in _BREAK_SLOTS}
        for item in day_items:
            sid = item.get("staff_id")
            forced = fixed_break_by_staff.get(sid)
            if forced and item["assignment"] in _STAGGER_PATTERNS:
                item["break_start"] = forced
            elif item["assignment"] in _FIXED_BREAK:
                item["break_start"] = _FIXED_BREAK[item["assignment"]]
            if item.get("break_start") in daily_slot_usage:
                daily_slot_usage[item["break_start"]] += 1

        # 2. ずらし対象を収集
        stagger_items = [
            item for item in day_items
            if item["assignment"] in _STAGGER_PATTERNS and not item.get("break_start")
        ]
        if not stagger_items:
            continue

        all_slots = list(_BREAK_SLOTS)
        available_slots = [slot for slot in all_slots if daily_slot_usage.get(slot, 0) == 0]
        if not available_slots:
            available_slots = list(all_slots)
        n_slots = len(available_slots)

        # スロット開始位置を日ごとにローテーション
        slot_offset = day_counter % n_slots
        day_counter += 1

        # 各スロットに対して、そのスロットの割り当て回数が最少の人を選択
        assigned_indices = set()
        slot_assignment = {}  # item_idx -> slot
        ordered_slots = [
            available_slots[(slot_offset + i) % n_slots]
            for i in range(n_slots)
        ]

        for slot in ordered_slots:
            # まだ割り当てられていない人の中で、このスロットの回数が最少の人を選択
            best_idx = None
            best_count = float('inf')
            for j, item in enumerate(stagger_items):
                if j in assigned_indices:
                    continue
                # パターン別の許可スロットチェック
                allowed = _ALLOWED_BREAK_SLOTS.get(item["assignment"], _BREAK_SLOTS)
                if slot not in allowed:
                    continue
                sid = item["staff_id"]
                count = staff_slot_history.get(sid, {}).get(slot, 0)
                if count < best_count:
                    best_count = count
                    best_idx = j
            if best_idx is not None:
                assigned_indices.add(best_idx)
                slot_assignment[best_idx] = slot
                daily_slot_usage[slot] = daily_slot_usage.get(slot, 0) + 1

        # 溢れた人は、その日の重複数が最小になるスロットへ割り当て
        for j, item in enumerate(stagger_items):
            if j not in assigned_indices:
                sid = item["staff_id"]
                # パターン別の許可スロットのみから選択
                allowed = _ALLOWED_BREAK_SLOTS.get(item["assignment"], _BREAK_SLOTS)
                slot = min(
                    allowed,
                    key=lambda s: (
                        daily_slot_usage.get(s, 0),
                        staff_slot_history.get(sid, {}).get(s, 0),
                    ),
                )
                slot_assignment[j] = slot
                assigned_indices.add(j)
                daily_slot_usage[slot] = daily_slot_usage.get(slot, 0) + 1

        # 割り当てを適用 & 履歴更新
        for j, item in enumerate(stagger_items):
            slot = slot_assignment[j]
            item["break_start"] = slot
            sid = item["staff_id"]
            if sid not in staff_slot_history:
                staff_slot_history[sid] = {}
            staff_slot_history[sid][slot] = staff_slot_history[sid].get(slot, 0) + 1

    return shifts_data


# ===========================================================================
# 休憩の同時人数の上限（2026-11-24 ユーザー依頼）
#   「休憩は2人ずつ」「フロアは1人いればいい」「休憩は14時までに行くように」。
#   同じ時間に休憩に入る介護職員を2人までにし、開始は遅くとも14:00にする。
# ===========================================================================
_BREAK_MAX_AT_ONCE = 2
# 2026-11-24 追加依頼: 休憩は A=11:30 / B=12:30 / C=13:30 の3つ（13:30までに入る）
_BREAK_LATEST_START = "13:30"
_BREAK_CANDIDATES = ["12:30", "13:30", "11:30"]
BREAK_SLOT_CODES = {"11:30": "A", "12:30": "B", "13:30": "C"}


def limit_simultaneous_breaks(day_items, time_ranges=None,
                              max_at_once=_BREAK_MAX_AT_ONCE,
                              latest_start=_BREAK_LATEST_START,
                              care_nurse_ids=None):
    """1日分のシフトの休憩開始を、同時に休む人数が max_at_once 以下になるよう並べ直す。

    - 中介助(11:30)・看護短時間・兼務/訪問の固定休憩は動かさず、人数にだけ数える。
    - それ以外は今の時刻のまま入れられれば動かさない。入れられないときだけ
      12:30 → 13:30 → 11:30 → 13:00 → 12:00 → 14:00 の順に空いている時刻へ移す。
    - 勤務時間の外にはみ出す時刻、latest_start より遅い開始は使わない。
    - 食事介助(12:00-12:30)の担当者はその時間に重なる休憩にしない。
    - どこにも入れられない人は元の時刻のまま（勝手に消さない）。
    戻り値: 休憩時刻を変えた件数
    """
    ranges = time_ranges or ASSIGNMENT_TIME_RANGES
    latest = _to_minutes(latest_start)
    # 調理と、看護（食事介助12:00-13:00通し・短時間）はフロアの人数に入れない。
    #   ただし「介護人数に数える」看護師（care_nurse_ids）は数える（休憩時刻は動かさない）。
    care_nurse_ids = set(care_nurse_ids or ())
    # 早番は休憩が付いていなくても対象にする（早番も1時間休憩を取る）
    for it in day_items:
        if it.get("assignment") == "early" and not it.get("break_start"):
            it["break_start"] = "12:30"
    items = [it for it in day_items
             if it.get("break_start")
             and not str(it.get("assignment", "")).startswith("cooking")
             and (it.get("staff_id") in care_nurse_ids
                  or (it.get("assignment") != "nurse_short"
                      and it.get("meal_assist") != "12:00-13:00"))]
    if not items:
        return 0

    def fixed(it):
        if it.get("staff_id") in care_nurse_ids and it.get("meal_assist") == "12:00-13:00":
            return False   # 介護人数に数える看護師は C(13:30) にもずらせる
        return (it.get("break_manual")   # 画面で手で決めた休憩は動かさない
                or it.get("bath_role") == "中"
                or it.get("assignment") in _FIXED_BREAK
                or it.get("assignment") == "nurse_short"
                or it.get("meal_assist") == "12:00-13:00")

    placed = []   # (start_min, end_min)

    def fits(s):
        for t in range(s, s + 60, 15):
            if sum(1 for a, b in placed if a <= t < b) >= max_at_once:
                return False
        return True

    changed = 0
    for it in [i for i in items if fixed(i)]:
        s = _to_minutes(it["break_start"])
        placed.append((s, s + 60))
    # 早番は一番に休憩（2026-11-24 ユーザー依頼「早番1番で休憩」）→ 11:30 から早い順に入れる。
    # 外介助・相談員は今の時刻(12:30)を優先して残し、ほかの人をずらす
    def keep_first(i):
        if i.get("assignment") == "early":
            return 0
        return 1 if (i.get("bath_role") == "外" or i.get("counselor_desk_slots")) else 2
    movable = sorted([i for i in items if not fixed(i)],
                     key=lambda i: (keep_first(i), _to_minutes(i["break_start"])))

    def options(it):
        """その人が入れる休憩時刻（好ましい順）。"""
        orig = it["break_start"]
        span = ranges.get(it.get("assignment"), (0, 24 * 60))
        meal = it.get("meal_assist") == "12:00-12:30"
        if it.get("meal_assist") == "12:00-13:00":
            # 看護の食事介助(12:00-13:00通し)のあと。今の13:00か C(13:30)
            order = [orig, "13:30"] if orig != "13:30" else ["13:30"]
        elif it.get("assignment") == "early":
            order = ["11:30", "12:30", "13:30"]
        elif orig in BREAK_SLOT_CODES:
            order = [orig] + [c for c in _BREAK_CANDIDATES if c != orig]
        else:
            order = list(_BREAK_CANDIDATES)
        out = []
        for cand in order:
            st = _to_minutes(cand)
            if st > latest or st < span[0] or st + 60 > span[1]:
                continue
            if meal and st < 12 * 60 + 30 and st + 60 > 12 * 60:
                continue
            out.append(cand)
        return out

    opts = [options(it) for it in movable]
    weights = [3 if keep_first(it) == 0 else (2 if keep_first(it) == 1 else 1)
               for it in movable]
    # 全員が入る組み合わせを探す（入れない人の数→好みの順位の合計 が小さい順）。
    #   人数は1日数人なので総当たりで足りる。
    best = {"cost": None, "pick": None}

    def search(idx, pick, cost):
        if best["cost"] is not None and cost >= best["cost"]:
            return
        if idx == len(movable):
            best["cost"], best["pick"] = cost, list(pick)
            return
        for rank, cand in enumerate(opts[idx]):
            st = _to_minutes(cand)
            if fits(st):
                placed.append((st, st + 60))
                pick.append(cand)
                search(idx + 1, pick, cost + rank * weights[idx])
                pick.pop()
                placed.pop()
        # どこにも入れない場合は元の時刻のまま（大きな減点）
        pick.append(None)
        search(idx + 1, pick, cost + 1000)
        pick.pop()

    search(0, [], 0)
    for it, choice in zip(movable, best["pick"] or [None] * len(movable)):
        if choice and choice != it["break_start"]:
            it["break_start"] = choice
            changed += 1
    return changed


# ===========================================================================
# 介護フロアの役割・休憩割当（後処理）— 2026年改定ルール
# ===========================================================================
# フルタイムで日中フロアに在籍する介護パターン（相談員・食事介助・休憩の対象）
# 遅番(9:30-18:30)も終日フロア在席のため含める。
_FLOOR_PATTERNS = {"day_pattern1", "day_pattern2", "late"}

# お風呂当番の候補となる「昼帯にフロア在席」パターン。
# 早番(7:30-16:30)・遅番(9:30-18:30)も含める（早番は非訪問日は終日デイ、訪問日も午後はデイ）。
# 午前デイ→午後訪問(day_p3_visit_pm)も含める。入浴帯(11:30-13:00)前半は事業所デイに在席するため、
# 中介助/外介助とも他パターンと完全に同等扱いで候補にする。
_BATH_FLOOR_PATTERNS = {"day_pattern1", "day_pattern2", "early", "late", "day_p3_visit_pm"}

# 依頼文40-D: 看護師(入浴介助可)もお風呂当番候補に含める際の在席パターン。
#   看護師短時間 nurse_short(9:30-13:30) は入浴時間帯(11:30-13:00)に在席するため追加。
_BATH_INCL_NURSE_PATTERNS = _BATH_FLOOR_PATTERNS | {"nurse_short"}

# 配置人数
_BATH_MID_COUNT = 2    # 中介助（「中」表示）
_BATH_OUT_COUNT = 1    # 外介助（「外」表示）
_MEAL_CARE_COUNT = 2   # 介護職員の食事介助担当（12:00-12:30）

# 休憩時刻（すべて1時間）
_BREAK_MID = "11:30"       # 中介助 11:30-12:30
_BREAK_DEFAULT = "12:30"   # 外介助・相談員・残りの介護職員 12:30-13:30
_BREAK_NURSE = "13:00"     # 看護師・リハ 13:00-14:00（食事介助のあと）

# 食事介助の担当時間帯（表示用ラベル）
_MEAL_NURSE = "12:00-13:00"        # 看護師・リハ（通し）
_MEAL_CARE_EARLY = "12:00-12:30"   # 介護職員担当（前半）
_MEAL_MID = "12:30-13:00"          # 中介助（休憩明けに後半をカバー）

# 相談員の終日相談を表すデスクスロット（[0,1,2,3]=9-17全帯）
_COUNSELOR_FULL_DAY_SLOTS = [0, 1, 2, 3]


def _select_bath_roles(pool, need_mid, need_out, forced_mid, prev_role, mode):
    """お風呂当番の中介助/外介助を選出（依頼文40-B: 連日回避モード考慮）。

    pool: その日の候補（公平性順にソート済み・forced_mid は含まない想定）。
    prev_role: {staff_id: 前暦日の bath_role("中"/"外")}（出勤無し/役割無しは未登録＝None）。
    mode: "off"=従来どおり順番に / "soft"=前日同役割を後回し / "hard"=前日同役割を除外
          （除外すると埋まらない場合のみ戻して違反計上）。
    Returns: (mid_ids, out_ids, violations)
        violations = 連続出勤日（前暦日）で同じ役割が続いた件数。
    """
    mid, out = [], []
    used = set()
    violations = 0

    # 遅番(forced_mid)は中介助の1枠に固定（need_mid>0のときのみ）
    if forced_mid is not None and need_mid > 0:
        mid.append(forced_mid)
        used.add(forced_mid)
        if prev_role.get(forced_mid) == "中":
            violations += 1  # 遅番固定で交互にできない＝違反計上

    def pick(role, count, candidates):
        nonlocal violations
        if count <= 0:
            return []
        if mode == "hard":
            ok = [s for s in candidates if prev_role.get(s) != role]
            bad = [s for s in candidates if prev_role.get(s) == role]
            chosen = ok[:count]
            if len(chosen) < count:
                extra = bad[: count - len(chosen)]
                violations += len(extra)
                chosen += extra
            return chosen
        if mode == "soft":
            ordered = sorted(candidates, key=lambda s: 1 if prev_role.get(s) == role else 0)
            chosen = ordered[:count]
            violations += sum(1 for s in chosen if prev_role.get(s) == role)
            return chosen
        # off: 公平性順そのまま（従来動作）
        return candidates[:count]

    rem_mid = need_mid - len(mid)
    cands = [s for s in pool if s not in used]
    mid_extra = pick("中", rem_mid, cands)
    used.update(mid_extra)
    mid += mid_extra

    cands2 = [s for s in pool if s not in used]
    out_extra = pick("外", need_out, cands2)
    out += out_extra
    return mid, out, violations


def _assign_care_roles(shifts_data, care_staff, settings, all_dates, locked_shifts=None):
    """介護フロアの役割と休憩を1日単位で割り当てる。

    変更1: 相談員は1日1名のみ、終日相談/事務（counselor_desk_slots=[0,1,2,3]）。
    変更2: お風呂当番3名（中介助2=「中」/外介助1=「外」）を均等ローテで自動選出。
    変更3: 休憩は固定スキーム（中=11:30 / 外・残り介護=12:30 / 看護師・リハ=13:00）。
    変更4: 食事介助（看護師・リハ=12:00-13:00 通し、介護職員担当2名=12:00-12:30、
            中介助2名=12:30-13:00、残りは休憩明け要員でカバー）。

    locked_shifts（依頼文28）: 固定職員の既存シフト dict のリスト。これらは shifts_data に
        含まれず再割当しないが、その日の役割枠（相談員1名・入浴 中2外1・食事介助2名）を
        『使用済み』として数え、残り職員に二重割当・超過が生じないようにする。

    Returns: (shifts_data, warnings)
    """
    warnings = []
    if locked_shifts is None:
        locked_shifts = []

    # 固定職員の既存役割を日付別に集計（枠の使用済み数を差し引くため）
    locked_by_date = {}
    for it in locked_shifts:
        locked_by_date.setdefault(it["date"], []).append(it)

    # --- 職員区分の特定 ---
    nurse_pt_ids = {
        s["id"] for s in care_staff
        if _staff_has_any_qualification(
            s, codes=_NURSE_PT_QUAL_CODES, names=_NURSE_PT_QUAL_NAMES
        )
        and not s.get("count_as_care")  # 介護人数に数える看護師（2026-11）
    }
    # 相談員資格（配置ルール由来のID + 資格コード/名称の両面で判定。看護師・リハは除外）
    counselor_qual_ids = _get_counselor_qualification_ids(
        settings.get("placement_rules", [])
    )
    counselor_ids = set()
    for s in care_staff:
        if s["id"] in nurse_pt_ids:
            continue
        by_id = bool(set(s.get("qualification_ids", [])) & counselor_qual_ids)
        by_code = _staff_has_any_qualification(
            s, codes=_COUNSELOR_QUAL_CODES, names=_COUNSELOR_QUAL_NAMES
        )
        if by_id or by_code:
            counselor_ids.add(s["id"])

    # 入浴介助可の集合。誰か1人でも設定があればそれを尊重、全員未設定なら全員可（後方互換）。
    bath_capable_ids = {s["id"] for s in care_staff if s.get("can_bath_assist")}
    bath_filter_active = bool(bath_capable_ids)

    # 依頼文40-A: 中介助/外介助の最低人数（キー無し＝旧既定 中2外1。設定経由は 0=制約なし）。
    min_bath_mid = max(0, int(settings.get("min_bath_mid", _BATH_MID_COUNT) or 0))
    min_bath_out = max(0, int(settings.get("min_bath_out", _BATH_OUT_COUNT) or 0))
    # 依頼文40-B: 中介助/外介助 連日回避モード（off/soft/hard）。
    bath_alt_mode = (settings.get("bath_role_alt_mode", "off") or "off").lower()
    # 遅番を中介助とするモード（off/soft/hard・既定 hard＝従来動作）。
    #   hard: その日の遅番者を必ず中介助1枠に固定（中介/外介の交互と衝突しても固定）。
    #   soft: なるべく中介にするが、前暦日も中介だった場合は固定を見送り交互を優先。
    #   off : 遅番者を中介に固定しない（通常のフロア要員として扱う）。
    late_as_mid_mode = (settings.get("late_as_mid_mode", "hard") or "hard").lower()

    # 月内均等用カウンタ（少ない人を優先選出）
    counselor_count = {}
    bath_count = {}
    meal_count = {}
    # 依頼文40-B: 前暦日の中/外役割（連日回避の判定用）と違反件数
    prev_bath_role = {}
    bath_alt_violations = 0

    # 日付別グルーピング
    date_items = {}
    for item in shifts_data:
        date_items.setdefault(item["date"], []).append(item)

    for dt in all_dates:
        d_str = dt.strftime("%Y-%m-%d")
        day_items = date_items.get(d_str, [])
        if not day_items:
            continue

        item_by_sid = {it["staff_id"]: it for it in day_items}

        # 固定職員（依頼文28）がその日に既に占有している役割枠を集計
        locked_items_today = locked_by_date.get(d_str, [])
        locked_counselor = any(it.get("counselor_desk_slots") for it in locked_items_today)
        locked_mid = sum(1 for it in locked_items_today if it.get("bath_role") == "中")
        locked_out = sum(1 for it in locked_items_today if it.get("bath_role") == "外")
        locked_meal_care = sum(
            1 for it in locked_items_today if it.get("meal_assist") == _MEAL_CARE_EARLY
        )

        # フロア在籍の介護職員（看護師・リハを除く）と看護師・リハ
        floor_ids = [
            it["staff_id"] for it in day_items
            if it["assignment"] in _FLOOR_PATTERNS and it["staff_id"] not in nurse_pt_ids
        ]
        nurse_floor_ids = [
            it["staff_id"] for it in day_items
            if it["assignment"] in _FLOOR_PATTERNS and it["staff_id"] in nurse_pt_ids
        ]

        # --- 追加ルール: 遅番(9:30-18:30)の人は中介助として扱う（off/soft/hard） ---
        # 毎日ちょうど1名の遅番職員を、その日の中介助1名分に割り当てる。
        # （看護師・リハが遅番の場合は食事介助スキームと衝突するため対象外＝従来動作）
        #   hard: 必ず固定（従来）／soft: 前暦日も中介なら見送り（交互優先）／off: 固定しない。
        late_ids = [
            it["staff_id"] for it in day_items
            if it["assignment"] == "late" and it["staff_id"] not in nurse_pt_ids
        ]
        late_person = late_ids[0] if late_ids else None
        if late_person is None or late_as_mid_mode == "off":
            forced_mid = None
        elif late_as_mid_mode == "soft":
            forced_mid = late_person if prev_bath_role.get(late_person) != "中" else None
        else:  # hard（既定）
            forced_mid = late_person

        # --- 変更1: 相談員 1日1名（終日相談）。遅番(中介助確保)は相談員にしない ---
        # 固定職員が既に相談員枠を占有している日は、新たに相談員を立てない。
        selected_counselor = None
        working_counselors = [
            sid for sid in floor_ids
            if sid in counselor_ids and sid != forced_mid
            and not item_by_sid[sid].get("visit_slot")  # 遅番＋午後訪問は終日相談にできない
        ]
        if working_counselors and not locked_counselor:
            selected_counselor = min(
                working_counselors,
                key=lambda sid: (counselor_count.get(sid, 0), sid),
            )
            counselor_count[selected_counselor] = counselor_count.get(selected_counselor, 0) + 1
            item_by_sid[selected_counselor]["counselor_desk_slots"] = list(_COUNSELOR_FULL_DAY_SLOTS)

        # --- 変更2 / 依頼文40: お風呂当番 中介助/外介助（最低人数=設定・連日回避・看護師候補） ---
        # 候補=昼帯フロア在席(早番/遅番含む)・相談員除く・入浴介助可。
        # 依頼文40-D: 看護師(入浴介助可)も nurse_short 等で在席なら候補に含める。
        # 遅番の人(forced_mid)は中介助の1枠に固定し、残りを連日回避モードで選ぶ。
        bath_floor_ids = [
            it["staff_id"] for it in day_items
            if (it["assignment"] in _BATH_FLOOR_PATTERNS and it["staff_id"] not in nurse_pt_ids)
            or (it["staff_id"] in nurse_pt_ids and it["staff_id"] in bath_capable_ids
                and it["assignment"] in _BATH_INCL_NURSE_PATTERNS)
        ]
        bath_pool = [
            sid for sid in bath_floor_ids
            if sid != selected_counselor and sid != forced_mid
            and (not bath_filter_active or sid in bath_capable_ids)
        ]
        bath_pool.sort(key=lambda sid: (bath_count.get(sid, 0), sid))
        # 依頼文40-A: 中/外の最低人数は設定値。固定職員が占有済みの分だけ減らす（依頼文28）。
        need_mid = max(min_bath_mid - locked_mid, 0)
        need_out = max(min_bath_out - locked_out, 0)
        n_bath = need_mid + need_out

        # --- 依頼文37: お風呂当番が不足する日のみ、デスク役の相談員も配置可能者に含める ---
        # 足りている日は従来どおり追加しない（挙動を変えない）。
        pool_needed = (
            (max(need_mid - 1, 0) + need_out)
            if (forced_mid is not None and need_mid > 0)
            else n_bath
        )
        if (
            selected_counselor is not None
            and selected_counselor != forced_mid
            and selected_counselor not in bath_pool
            and selected_counselor in bath_floor_ids
            and len(bath_pool) < pool_needed
            and (not bath_filter_active or selected_counselor in bath_capable_ids)
        ):
            bath_pool.append(selected_counselor)
            bath_pool.sort(key=lambda sid: (bath_count.get(sid, 0), sid))

        # 依頼文40-B: 連日回避モードを考慮して中/外を選出（off時は従来動作）。
        mid_ids, out_ids, _vio = _select_bath_roles(
            bath_pool, need_mid, need_out, forced_mid, prev_bath_role, bath_alt_mode
        )
        bath_alt_violations += _vio
        bath_selected = mid_ids + out_ids

        # 公平性カウンタ更新（遅番固定分は均等ローテに含めない）
        for sid in bath_selected:
            if sid == forced_mid:
                continue
            bath_count[sid] = bath_count.get(sid, 0) + 1
        for sid in mid_ids:
            item_by_sid[sid]["bath_role"] = "中"
        for sid in out_ids:
            item_by_sid[sid]["bath_role"] = "外"

        # 翌暦日の連日回避判定用に当日の役割を記録（固定職員の役割も反映）。
        today_bath_role = {sid: "中" for sid in mid_ids}
        today_bath_role.update({sid: "外" for sid in out_ids})
        for it in locked_items_today:
            if it.get("bath_role"):
                today_bath_role[it["staff_id"]] = it["bath_role"]
        prev_bath_role = today_bath_role

        # 依頼文40-A: 中介助/外介助の不足を個別に警告
        mid_short = need_mid - len(mid_ids)
        out_short = need_out - len(out_ids)
        if mid_short > 0:
            warnings.append({
                "date": d_str,
                "warning_type": "bath_mid_short",
                "message": f"中介助 {mid_short}名不足（必要{need_mid}名・配置{len(mid_ids)}名）",
            })
        if out_short > 0:
            warnings.append({
                "date": d_str,
                "warning_type": "bath_out_short",
                "message": f"外介助 {out_short}名不足（必要{need_out}名・配置{len(out_ids)}名）",
            })

        # --- 変更4: 食事介助 ---
        # 看護師・リハ: 12:00-13:00 通し
        for sid in nurse_floor_ids:
            item_by_sid[sid]["meal_assist"] = _MEAL_NURSE
        # 中介助: 12:30-13:00（休憩明けに後半をカバー）
        for sid in mid_ids:
            item_by_sid[sid]["meal_assist"] = _MEAL_MID
        # 介護職員担当2名: 12:00-12:30（相談員・中介助を除く。外介助は可）
        meal_pool = [
            sid for sid in floor_ids
            if sid != selected_counselor and sid not in mid_ids
        ]
        meal_pool.sort(key=lambda sid: (meal_count.get(sid, 0), sid))
        # 固定職員が既に占有している食事介助(12:00-12:30)枠の分だけ必要数を減らす
        need_meal_care = max(_MEAL_CARE_COUNT - locked_meal_care, 0)
        for sid in meal_pool[:need_meal_care]:
            meal_count[sid] = meal_count.get(sid, 0) + 1
            item_by_sid[sid]["meal_assist"] = _MEAL_CARE_EARLY

        # --- 変更3: 休憩（固定スキーム） ---
        mid_set = set(mid_ids)
        for sid in floor_ids:
            item_by_sid[sid]["break_start"] = _BREAK_MID if sid in mid_set else _BREAK_DEFAULT
        # お風呂当番は floor_ids 外（早番など）でも必ず休憩を割り当てる。
        # 中介助=11:30-12:30、外介助=12:30-13:30。
        for sid in mid_ids:
            item_by_sid[sid]["break_start"] = _BREAK_MID
        for sid in out_ids:
            if not item_by_sid[sid].get("break_start"):
                item_by_sid[sid]["break_start"] = _BREAK_DEFAULT
        for sid in nurse_floor_ids:
            item_by_sid[sid]["break_start"] = _BREAK_NURSE

        # 兼務パターンは従来どおりの固定休憩（半日・訪問のみは休憩なし）
        for it in day_items:
            if it["assignment"] in _FIXED_BREAK and not it.get("break_start"):
                it["break_start"] = _FIXED_BREAK[it["assignment"]]
        # 休憩は2人ずつ・14時までに（2026-11-24 ユーザー依頼）
        limit_simultaneous_breaks(
            day_items,
            care_nurse_ids={s["id"] for s in care_staff if s.get("count_as_care")})

    # 依頼文40-B: 中介助/外介助 連日回避の違反（連続出勤日で同じ役割）を警告
    if bath_alt_mode in ("soft", "hard") and bath_alt_violations > 0 and all_dates:
        warnings.append({
            "date": all_dates[0].strftime("%Y-%m-%d"),
            "warning_type": "bath_role_alt_violation",
            "message": f"中介助/外介助 連日回避（{bath_alt_mode}）: 連続出勤日で同じ役割が {bath_alt_violations}回",
        })

    return shifts_data, warnings


# ===========================================================================
# 後処理: 現場在籍人数チェック用の時刻定義
# ===========================================================================
_ONSITE_CHECK_POINTS = [
    ("9:00", 540),
    ("9:30", 570),
    ("10:00", 600),
    ("10:30", 630),
    ("11:00", 660),
    ("11:30", 690),
    ("12:00", 720),
    ("12:30", 750),
    ("13:00", 780),
    ("13:30", 810),
    ("14:00", 840),
    ("14:30", 870),
    ("15:00", 900),
    ("15:30", 930),
    ("16:00", 960),
]


# ===========================================================================
# 後処理バリデーション: 現場在籍人数チェック
# ===========================================================================
def _is_onsite_at(assignment, check_min):
    """指定時刻(分)に事業所にいるか（訪問外出中は含まない）"""
    _PRESENCE = {
        "day_pattern1":    (510, 1050),   # 8:30-17:30
        "day_pattern2":    (540, 960),    # 9:00-16:00
        "day_pattern3":    (510, 750),    # 8:30-12:30
        "day_pattern4":    (810, 1050),   # 13:30-17:30
        "day_pattern5":    (750, 990),    # 12:30-16:30
        "day_p3_visit_pm": (510, 750),    # 午前のみ施設
        "visit_am_day_p4": (810, 1050),   # 午後のみ施設
    }
    rng = _PRESENCE.get(assignment)
    return rng is not None and rng[0] <= check_min < rng[1]


_COUNSELOR_SLOT_WINDOWS = [
    (540, 660), (660, 780), (780, 900), (900, 1020)  # 9-11, 11-13, 13-15, 15-17
]


def _count_effective_onsite_staff(items, check_min, nurse_pt_staff_ids):
    """指定時刻の実効現場人数を返す。"""
    count = 0
    for item in items:
        sid = item["staff_id"]
        asgn = item.get("assignment", "")
        if sid in nurse_pt_staff_ids:
            continue
        if not _is_onsite_at(asgn, check_min):
            continue
        bs = item.get("break_start", "")
        if bs:
            bs_min = _to_minutes(bs)
            if bs_min <= check_min < bs_min + 60:
                continue
        desk_slots = item.get("counselor_desk_slots", [])
        on_desk = False
        for si in desk_slots:
            sw = _COUNSELOR_SLOT_WINDOWS[si]
            if sw[0] <= check_min < sw[1]:
                on_desk = True
                break
        if on_desk:
            continue
        count += 1
    return count


def _get_daily_onsite_counts(items, nurse_pt_staff_ids):
    """日内チェックポイントごとの実効現場人数を返す。"""
    return {
        label: _count_effective_onsite_staff(items, check_min, nurse_pt_staff_ids)
        for label, check_min in _ONSITE_CHECK_POINTS
    }


def _repair_breaks_for_onsite_staffing(shifts_data, all_dates, min_required, nurse_pt_staff_ids):
    """休憩時刻を微調整し、日中の実効現場人数不足を避ける。"""
    date_items = {}
    for item in shifts_data:
        date_items.setdefault(item["date"], []).append(item)

    def _is_break_slot_valid(item, slot):
        if slot not in _ALLOWED_BREAK_SLOTS.get(item["assignment"], _BREAK_SLOTS):
            return False
        return not any(
            _break_overlaps_slot(slot, slot_idx)
            for slot_idx in item.get("counselor_desk_slots", [])
        )

    for dt in all_dates:
        d_str = dt.strftime("%Y-%m-%d")
        items = date_items.get(d_str, [])
        if not items:
            continue

        while True:
            before_counts = _get_daily_onsite_counts(items, nurse_pt_staff_ids)
            shortage_labels = [
                label for label, count in before_counts.items()
                if count < min_required
            ]
            if not shortage_labels:
                break

            target_label = min(shortage_labels, key=lambda label: before_counts[label])
            target_min = next(
                check_min for label, check_min in _ONSITE_CHECK_POINTS
                if label == target_label
            )
            used_slots = {
                item.get("break_start")
                for item in items
                if item.get("break_start") in _BREAK_SLOTS
            }

            repaired = False
            for item in items:
                current_break = item.get("break_start")
                if item.get("assignment") not in _STAGGER_PATTERNS:
                    continue
                if not current_break or current_break not in _BREAK_SLOTS:
                    continue
                if item["staff_id"] in nurse_pt_staff_ids:
                    continue
                if not _is_onsite_at(item.get("assignment", ""), target_min):
                    continue
                if any(
                    _COUNSELOR_SLOT_WINDOWS[slot_idx][0] <= target_min < _COUNSELOR_SLOT_WINDOWS[slot_idx][1]
                    for slot_idx in item.get("counselor_desk_slots", [])
                ):
                    continue

                current_break_min = _to_minutes(current_break)
                if not (current_break_min <= target_min < current_break_min + 60):
                    continue

                allowed_slots = [
                    slot for slot in _ALLOWED_BREAK_SLOTS.get(item["assignment"], _BREAK_SLOTS)
                    if slot != current_break and _is_break_slot_valid(item, slot)
                ]
                occupied_without_current = used_slots - {current_break}
                for new_slot in allowed_slots:
                    if new_slot in occupied_without_current:
                        continue

                    item["break_start"] = new_slot
                    after_counts = _get_daily_onsite_counts(items, nurse_pt_staff_ids)
                    after_shortage_labels = {
                        label for label, count in after_counts.items()
                        if count < min_required
                    }
                    if (
                        target_label not in after_shortage_labels
                        and after_shortage_labels.issubset(set(shortage_labels))
                    ):
                        used_slots.remove(current_break)
                        used_slots.add(new_slot)
                        repaired = True
                        break
                    item["break_start"] = current_break

                if repaired:
                    break

                for preferred_slot in allowed_slots:
                    donor = next(
                        (
                            other for other in items
                            if other is not item
                            and other.get("break_start") == preferred_slot
                            and other.get("assignment") in _STAGGER_PATTERNS
                        ),
                        None,
                    )
                    if donor is None:
                        continue

                    donor_current_break = donor["break_start"]
                    donor_allowed_slots = [
                        slot
                        for slot in _ALLOWED_BREAK_SLOTS.get(donor["assignment"], _BREAK_SLOTS)
                        if slot != donor_current_break and _is_break_slot_valid(donor, slot)
                    ]
                    occupied_without_pair = used_slots - {current_break, donor_current_break}
                    for donor_new_slot in donor_allowed_slots:
                        if donor_new_slot in occupied_without_pair:
                            continue

                        item["break_start"] = preferred_slot
                        donor["break_start"] = donor_new_slot
                        after_counts = _get_daily_onsite_counts(items, nurse_pt_staff_ids)
                        after_shortage_labels = {
                            label for label, count in after_counts.items()
                            if count < min_required
                        }
                        if (
                            target_label not in after_shortage_labels
                            and after_shortage_labels.issubset(set(shortage_labels))
                        ):
                            used_slots.remove(current_break)
                            used_slots.remove(donor_current_break)
                            used_slots.add(preferred_slot)
                            used_slots.add(donor_new_slot)
                            repaired = True
                            break

                        item["break_start"] = current_break
                        donor["break_start"] = donor_current_break

                    if repaired:
                        break

                if repaired:
                    break

            if not repaired:
                break

    return shifts_data


def _validate_onsite_staffing(shifts_data, all_dates, min_required, nurse_pt_staff_ids):
    """休憩・相談を除外した現場在籍人数を検証し、不足があれば警告を返す。
    1日あたり最も不足する時間帯のみを1件報告する（警告スパム防止）。
    """
    warnings = []
    date_items = {}
    for item in shifts_data:
        date_items.setdefault(item["date"], []).append(item)

    for dt in all_dates:
        d_str = dt.strftime("%Y-%m-%d")
        items = date_items.get(d_str, [])
        if not items:
            continue

        worst_count = min_required
        worst_label = ""
        for label, t_min in _ONSITE_CHECK_POINTS:
            count = _count_effective_onsite_staff(items, t_min, nurse_pt_staff_ids)
            if count < worst_count:
                worst_count = count
                worst_label = label

        if worst_count < min_required:
            shortage = min_required - worst_count
            warnings.append({
                "date": d_str,
                "warning_type": "onsite_understaffed",
                "message": f"現場人数不足: {worst_label}時点で{worst_count}名"
                           f"（必要{min_required}名、{shortage}名不足）"
                           f"※休憩中・相談中を除外",
            })

    return warnings


# ===========================================================================
# 介護職員ソルバー（フォールバック付き）
# ===========================================================================

# ===========================================================================
# ハウスの訪問（カイポケ予定）を、その日の出勤者で全部回せるようにする
#   ユーザー依頼 2026-12-06:
#   「訪問とかもちゃんと人が決まってなきゃダメ」「デイサービスに必ずホールに2人」
#   「早番遅番も訪問の時間が間に合えば、訪問の人としてやれるように」
#   「水越さんの訪問と木藤さんの訪問（朝8:00・8:20）は早番じゃないと間に合わない」
# ===========================================================================
# 訪問に出ている間はホールにいない。パターンごとにホールにいる時間（分）。
_FLOOR_WINDOWS = {
    "day_pattern1": [(510, 1050)],
    "day_pattern2": [(540, 960)],
    "day_pattern3": [(510, 750)],
    "day_pattern4": [(810, 1050)],
    "day_pattern5": [(750, 990)],
    "day_p3_visit_pm": [(510, 750)],    # 午前デイ→午後訪問
    "visit_am_day_p4": [(810, 1050)],   # 午前訪問→午後デイ
    "early": [(450, 990)],
    "late": [(570, 1110)],
}
# 訪問に行ける時間（分）。早番・遅番は時間が間に合えば訪問に出てよい。
_HOUSE_VISIT_WINDOWS = {
    "visit_am": [(510, 750)],
    "visit_pm": [(720, 1050)],
    "visit_full": [(510, 1050)],
    "visit_am_day_p4": [(510, 750)],
    "day_p3_visit_pm": [(720, 1050)],
    "early": [(450, 990)],
    "late": [(570, 1110)],
}
# パターンごとの働く時間（分・休憩を除く）。6時間をこえる勤務は休憩1時間を引く。
_WORK_MINUTES = {
    a: (e - st - 60 if e - st > 360 else e - st)
    for a, (st, e) in ASSIGNMENT_TIME_RANGES.items()
}

# デイのホールの最低人数（休憩中の1人は休憩の割り当てで別に守る）
_HALL_MIN = 2
_HALL_FROM, _HALL_TO, _HALL_STEP = 9 * 60, 16 * 60, 10
# この時刻より前に始まる訪問（朝の木藤さん8:00・水越さん8:20）は早番だけ
_EARLY_ONLY_BEFORE = 8 * 60 + 30


def _in_windows(windows, start, end):
    return any(a <= start and end <= b for a, b in windows)



def _move_breaks_off_house_visits(care_shifts, house_visits, names=None):
    """訪問の担当になった人の休憩が訪問の時間に重なるとき、重ならない時刻へずらす。

    休憩は A=11:30 / B=12:30 / C=13:30 のどれか（13:30まで）。同じ時刻に休むのは2人まで。
    ずらせないときは警告を返す（勝手に休憩を消さない）。
    """
    warnings = []
    by_key = {}
    for v in house_visits:
        sid = v.get("assigned_staff_id")
        if sid is None:
            continue
        by_key.setdefault((v["date"].strftime("%Y-%m-%d"), sid), []).append(
            (v["start"], v["end"]))
    if not by_key:
        return warnings
    by_day = {}
    for it in care_shifts:
        by_day.setdefault(it["date"], []).append(it)

    def overlaps(b, spans):
        if not b:
            return False
        st = _to_minutes(b)
        return any(st < e and s < st + 60 for s, e in spans)

    for d_str, items in by_day.items():
        for it in items:
            spans = by_key.get((d_str, it["staff_id"]))
            if not spans or not overlaps(it.get("break_start"), spans):
                continue
            rng = ASSIGNMENT_TIME_RANGES.get(it["assignment"], (0, 24 * 60))
            order = (["11:30", "12:30", "13:30"] if it["assignment"] == "early"
                     else ["12:30", "13:30", "11:30"])
            moved = False
            for cand in order:
                cs = _to_minutes(cand)
                if cs < rng[0] or cs + 60 > rng[1] or overlaps(cand, spans):
                    continue
                at_once = sum(1 for o in items if o is not it and o.get("break_start")
                              and abs(_to_minutes(o["break_start"]) - cs) < 60)
                if at_once >= _BREAK_MAX_AT_ONCE:
                    continue
                it["break_start"] = cand
                moved = True
                break
            if not moved:
                warnings.append({
                    "date": d_str,
                    "warning_type": "break_overlaps_visit",
                    "message": "{}さんの休憩が訪問の時間と重なっています。手で直してください".format(
                        (names or {}).get(it["staff_id"], "")),
                })
    return warnings

def _add_house_visit_terms(model, x, staff_ids, staff_by_id, all_dates,
                           house_visits, skip_day_indices, nurse_pt_ids,
                           no_hall_day_indices=()):
    """訪問の担当とホールの人数の変数・制約を足す。

    house_visits: [{"date": date, "start": 分, "end": 分, "label": str}]
    戻り値: (miss, hall_short, y)
      miss: {visit_index: BoolVar}  担当が決まらなかった訪問
      hall_short: {(d_idx, 分): IntVar}  ホールの不足人数
      y: {(visit_index, staff_id, assignment): BoolVar}  訪問の担当
    """
    idx_of = {dt: i for i, dt in enumerate(all_dates)}
    miss, hall_short, y = {}, {}, {}
    by_day = {}
    for vi, v in enumerate(house_visits or []):
        d = idx_of.get(v.get("date"))
        if d is None or d in skip_day_indices:
            continue
        st, en = int(v["start"]), int(v["end"])
        if en <= st:
            continue
        by_day.setdefault(d, []).append((vi, st, en))
        terms = []
        for s in staff_ids:
            info = staff_by_id[s]
            for a, wins in _HOUSE_VISIT_WINDOWS.items():
                if (s, d, a) not in x or not _in_windows(wins, st, en):
                    continue
                if st < _EARLY_ONLY_BEFORE:
                    # 朝の訪問は早番の人だけ（訪問OKでない人でも早番なら行く）
                    if a != "early":
                        continue
                elif not info.get("can_visit"):
                    continue
                var = model.new_bool_var(f"hv_v{vi}_s{s}_{a}")
                model.add_implication(var, x[s, d, a])
                y[vi, s, a] = var
                terms.append(var)
        m = model.new_bool_var(f"hv_miss_v{vi}")
        model.add(sum(terms) + m == 1)
        miss[vi] = m

    for d, items in by_day.items():
        # 同じ人が同じ時間に2か所へは行けない
        for s in staff_ids:
            for i in range(len(items)):
                for j in range(i + 1, len(items)):
                    vi, s1, e1 = items[i]
                    vj, s2, e2 = items[j]
                    if s1 < e2 and s2 < e1:
                        a_vars = [y[k] for k in y if k[0] == vi and k[1] == s]
                        b_vars = [y[k] for k in y if k[0] == vj and k[1] == s]
                        if a_vars and b_vars:
                            model.add(sum(a_vars) + sum(b_vars) <= 1)

    # デイのホールは訪問に出ている人を除いて2人（訪問の予定を読めた月だけ見る）
    if not house_visits:
        return miss, hall_short, y
    floor_staff = [s for s in staff_ids if s not in nurse_pt_ids]
    for d, dt in enumerate(all_dates):
        if d in skip_day_indices or d in no_hall_day_indices:
            continue
        visits = by_day.get(d, [])
        for t in range(_HALL_FROM, _HALL_TO, _HALL_STEP):
            present = []
            for s in floor_staff:
                for a, wins in _FLOOR_WINDOWS.items():
                    if (s, d, a) in x and any(lo <= t < hi for lo, hi in wins):
                        present.append(x[s, d, a])
            out = [y[vi, s, a] for (vi, st, en) in visits if st <= t < en
                   for s in floor_staff for a in _FLOOR_WINDOWS
                   if (vi, s, a) in y
                   and any(lo <= t < hi for lo, hi in _FLOOR_WINDOWS[a])]
            short = model.new_int_var(0, _HALL_MIN, f"hall_short_d{d}_{t}")
            model.add(sum(present) - sum(out) + short >= _HALL_MIN)
            hall_short[d, t] = short
    return miss, hall_short, y


def _solve_care_with_fallback(
    year, month, all_dates, care_staff, day_off_requests, settings,
    allowed_patterns=None, locked_assignments=None,
):
    """
    介護職員のシフトを生成する。
    1. ハード制約のみで解を試みる
    2. 不可能ならスラック変数付きで再実行
    3. それでも不可能なら全員休み + 警告
    """
    if not care_staff:
        return [], []

    # 休み希望を (staff_id, date) の集合に変換
    off_request_set = set()
    for req in day_off_requests:
        d = req["date"]
        if isinstance(d, str):
            d = datetime.date.fromisoformat(d)
        off_request_set.add((req["staff_id"], d))

    # 職員データの正規化
    staff_by_id = {}
    for s in care_staff:
        sid = s["id"]
        raw_avail = s.get("available_days", [0, 1, 2, 3, 4])
        if isinstance(raw_avail, str):
            raw_avail = [int(x) for x in raw_avail.split(",") if x.strip()]
        raw_fixed = s.get("fixed_days_off", [])
        if isinstance(raw_fixed, str):
            raw_fixed = [int(x) for x in raw_fixed.split(",") if x.strip()] if raw_fixed else []
        staff_by_id[sid] = {
            "id": sid,
            "name": s.get("name", f"Staff_{sid}"),
            "employment_type": s.get("employment_type", "常勤"),
            "can_visit": s.get("can_visit", False),
            "max_consecutive_days": s.get("max_consecutive_days", 5),
            "max_days_per_week": s.get("max_days_per_week", 5),
            "max_hours_per_week": int(s.get("max_hours_per_week", 0) or 0),
            "available_days": raw_avail,
            "available_time_slots": s.get("available_time_slots", "full_day"),
            "fixed_days_off": raw_fixed,
            "required_days": [
                int(x) for x in (s.get("required_days") or [])
                if str(x).strip().isdigit()
            ],
            "job_category": s.get("job_category", "caregiver"),
            # 応援（人手が足りないときだけ入れる）
            "backup_only": bool(s.get("backup_only", False)),
            "gender": s.get("gender", ""),
            "has_phone_duty": s.get("has_phone_duty", False),
            "qualification_ids": s.get("qualification_ids", []),
            "qualification_codes": s.get("qualification_codes", []),
            "qualification_names": s.get("qualification_names", []),
            "weekend_constraint": s.get("weekend_constraint", ""),
            "min_days_per_week": s.get("min_days_per_week", 0),
            "holiday_ng": s.get("holiday_ng", False),
            "workable_dates": set(s.get("workable_dates") or []),
            "work_start_time": s.get("work_start_time", ""),
            "work_end_time": s.get("work_end_time", ""),
            "can_bath_assist": s.get("can_bath_assist", False),
            "public_holiday_count": int(s.get("public_holiday_count", 0) or 0),
            # 休み希望・固定休で必ず休みになる日数（公休目標の下限）
            "public_holiday_min_off": int(s.get("public_holiday_min_off", 0) or 0),
            "public_holiday_warn": bool(s.get("public_holiday_warn", True)),
        }

    staff_ids = list(staff_by_id.keys())

    # 設定値
    _base_min_day = settings.get("min_day_service", 4)
    min_visit_am = settings.get("min_visit_am", 1)
    min_visit_pm = settings.get("min_visit_pm", 1)
    closed_days_set = set(settings.get("closed_days", [5, 6]))
    # 休業日（日付指定・主に年末年始）。曜日休業と同じく全員 off にする。
    closed_dates_set = _parse_closed_dates(settings.get("closed_dates"))
    visit_operating_days = settings.get("visit_operating_days", [0, 1, 3, 4])
    # デイ利用者がいない曜日（月=0..日=6）。その曜日はデイ必要人数を最小(1名)に緩和し、
    #   浮いた職員を訪問等へ回せるようにする（利用者ゼロなのに複数名要求→訪問不足の一因）。
    no_day_service_weekdays = set(settings.get("no_day_service_days", []) or [])
    # 2026-11 ユーザー依頼「31は日と同じ扱い」: 日付指定で日曜と同じ扱いにする日
    #   （デイなし・介護人数・訪問は日曜の設定で見る。職員の出勤できる曜日は実際の曜日のまま）
    sunday_like_set = _parse_closed_dates(settings.get("sunday_like_dates"))

    def _op_wd(_dt):
        return 6 if _dt in sunday_like_set else _dt.weekday()

    no_service_day_indices = {
        d_idx for d_idx, _dt in enumerate(all_dates)
        if _op_wd(_dt) in no_day_service_weekdays
    }
    # 曜日ごとの介護配置人数（その日出勤する介護職員の総数・看護師/PTは除く）。
    #   条件設定「曜日ごとの介護配置人数」で 月〜日それぞれに 最低/最大 を指定できる。
    #   未指定(None)の曜日は、デイ営業日＝人数制限なし（デイ人数の設定で従来どおり）、
    #   デイ非営業日＝ _NO_DAY_SERVICE_MIN_STAFF（2名）にフォールバックする。
    care_min_by_weekday = _normalize_wd_counts(settings.get("care_min_by_weekday"))
    care_max_by_weekday = _normalize_wd_counts(settings.get("care_max_by_weekday"))
    try:
        no_service_min_staff = max(
            0, int(settings.get("no_day_service_min_staff", _NO_DAY_SERVICE_MIN_STAFF))
        )
    except (TypeError, ValueError):
        no_service_min_staff = _NO_DAY_SERVICE_MIN_STAFF
    # 日ごとの (最低, 最大)。None は「その側の制限なし」。
    care_headcount_by_day = {}
    for _d_idx, _dt in enumerate(all_dates):
        _wd = _op_wd(_dt)
        _mn = care_min_by_weekday[_wd]
        _mx = care_max_by_weekday[_wd]
        if _mn is None and _mx is None and _d_idx in no_service_day_indices:
            # 曜日設定がない非デイ曜日は従来どおり「原則ちょうど2名」
            _mn = _mx = no_service_min_staff
        if _mn is not None and _mx is not None and _mx < _mn:
            _mx = _mn
        if _mn is not None or _mx is not None:
            care_headcount_by_day[_d_idx] = (_mn, _mx)

    am_preferred_gender = settings.get("am_preferred_gender", "")
    phone_duty_enabled = settings.get("phone_duty_enabled", False)
    phone_duty_max_consecutive = settings.get("phone_duty_max_consecutive", 1)
    min_staff_at_9 = settings.get("min_staff_at_9", 4)
    min_staff_at_15 = settings.get("min_staff_at_15", 4)
    male_am_constraint_mode = settings.get("male_am_constraint_mode", "hard")
    placement_rules = settings.get("placement_rules", [])

    # 設定した人数はそのままの意味で使う（ユーザー依頼 2026-08:
    #   「デイサービス最大3名なのに6名配置されている」）。
    #   旧実装は 休憩バッファ+1 と 早番/遅番の人数を内部で上乗せしていたため、
    #   画面で 最低2/最大3 と入れても実際は 最低3/最大6 で解いていた。
    counselor_qual_ids = _get_counselor_qualification_ids(placement_rules)
    counselor_staff_ids = [
        sid for sid in staff_ids
        if counselor_qual_ids.intersection(set(staff_by_id[sid].get("qualification_ids", [])))
    ] if counselor_qual_ids else []

    min_day_service = _base_min_day
    min_staff_at_11 = _base_min_day
    min_staff_at_13 = _base_min_day

    # 早番・遅番の配置人数（条件設定。既定 各1名）
    min_early_staff = settings.get("min_early_staff", 1)
    min_early_staff = 1 if min_early_staff is None else int(min_early_staff)
    min_late_staff = settings.get("min_late_staff", 1)
    min_late_staff = 1 if min_late_staff is None else int(min_late_staff)

    # 依頼文40-A: お風呂当番の供給確保目標（中介助+外介助の最低人数+1バッファ）。
    #   キー無し＝旧既定 中2外1。設定経由は 0=制約なし（その場合は供給目標を課さない）。
    _mbm = int(settings.get("min_bath_mid", _BATH_MID_COUNT) or 0)
    _mbo = int(settings.get("min_bath_out", _BATH_OUT_COUNT) or 0)
    bath_supply_target = (_mbm + _mbo + 1) if (_mbm + _mbo) > 0 else 0
    # 依頼文41-(1): 遅番×オンコール禁止モード（off/soft/hard、既定 off）。
    late_oncall_mode = (settings.get("late_oncall_mode", "off") or "off").lower()
    # 看護師・PT を早番/遅番に入れないか（off/hard、既定 hard＝入れない）。
    nurse_early_late_mode = (settings.get("nurse_early_late_mode", "hard") or "hard").lower()
    # 依頼文41-(2): 訪問回数の平等化モード（off/soft/hard、既定 soft）。
    visit_fairness_mode = (settings.get("visit_fairness_mode", "soft") or "soft").lower()
    # 訪問回数の平等化を hard にしたときの spread 上限（max−min ≤ N、既定 1・早番/遅番と同様）。
    try:
        visit_fairness_max = max(0, int(settings.get("visit_fairness_max", 1)))
    except (TypeError, ValueError):
        visit_fairness_max = 1
    # 遅番の連日回避モード（off/soft/hard、既定 soft）。同一職員が遅番を連日入らない。
    late_consecutive_mode = (settings.get("late_consecutive_mode", "soft") or "soft").lower()
    # 遅番日数の介護スタッフ間平等化モード（off/soft/hard、既定 soft）。
    late_fairness_mode = (settings.get("late_fairness_mode", "soft") or "soft").lower()
    # 依頼文42: 早番の連日回避モード（off/soft/hard、既定 soft）。
    early_consecutive_mode = (settings.get("early_consecutive_mode", "soft") or "soft").lower()
    # 依頼文43: 早番日数の介護スタッフ間平等化モード（off/soft/hard、既定 soft）。
    early_fairness_mode = (settings.get("early_fairness_mode", "soft") or "soft").lower()
    # 依頼文43: 早番/遅番平等化を hard にしたときの spread 上限（max−min ≤ N、既定 1）。
    try:
        early_fairness_max = max(0, int(settings.get("early_fairness_max", 1)))
    except (TypeError, ValueError):
        early_fairness_max = 1
    try:
        late_fairness_max = max(0, int(settings.get("late_fairness_max", 1)))
    except (TypeError, ValueError):
        late_fairness_max = 1

    # 相談員の介護業務参加モード（依頼文32）: "off"/"soft"/"hard"（既定 off）
    counselor_care_mode = settings.get("counselor_care_mode", "off") or "off"

    _raw_max_day = settings.get("max_day_service", 0) or 0
    if _raw_max_day > 0:
        max_day_service = _raw_max_day
    else:
        max_day_service = min_day_service
    # 上限が下限を下回らないようにだけ整合させる（上乗せはしない）。
    max_day_service = max(max_day_service, min_day_service)

    # デイ午前/午後の下限・上限、および11時/13時の在籍下限も曜日ごとの人数から決める。
    #   ユーザー依頼（2026-08）:「曜日ごとに設定できるようになったので
    #   『デイサービス 最低/最大配置人数』の欄はいらない」。
    #   曜日設定が無い曜日だけ、旧設定（min_day_service / max_day_service）を使う。
    day_service_by_day = {}   # {d_idx: (デイ下限, デイ上限 or None)}
    present_floor_by_day = {}  # {d_idx: 11時・13時の在籍下限}
    for _d_idx, _dt in enumerate(all_dates):
        _mn, _mx = care_headcount_by_day.get(_d_idx, (None, None))
        # 2026-11-20 ユーザー依頼:「日曜はデイがない。訪問1人でいい」。
        #   デイ利用者がいない日はデイ枠の下限を課さない（0名可。頭数で縛る）。
        if _mn is None:
            _floor = 0 if _d_idx in no_service_day_indices else min_day_service
        elif _d_idx in no_service_day_indices:
            # デイ利用者がいない日はデイ枠としての下限は課さない（頭数で縛る）
            _floor = 0
        else:
            _floor = _mn
        day_service_by_day[_d_idx] = (_floor, _mx)
        present_floor_by_day[_d_idx] = (
            0 if _d_idx in no_service_day_indices
            else (_mn if _mn is not None else min_staff_at_11)
        )

    # オンコール（電話当番）は出勤と独立した後処理 assign_oncall() で割り当てる。
    # モデル内の電話当番ローテーションは無効化し、対象者ゼロの警告も後処理側で出す。
    _phone_no_eligible_warning = None

    # オンコール当番の翌日休（app.py で確定したオンコールから算出して渡される）
    # 形式: [(staff_id, "YYYY-MM-DD"), ...]
    oncall_forced_off = settings.get("oncall_forced_off", []) or []

    # オンコール当番日そのもの（連勤カウントに「勤務日」として含める）
    # 形式: [(staff_id, "YYYY-MM-DD"), ...]
    oncall_work_days = settings.get("oncall_work_days", []) or []

    # 追加出勤日（振替）: [(staff_id, "YYYY-MM-DD"), ...]
    forced_work_dates = settings.get("forced_work_dates", []) or []

    # オンコール担当をその日出勤させる（電話を持ち帰るため）: [(staff_id, iso), ...]
    oncall_must_work = settings.get("oncall_must_work", []) or []

    # Phase 1: ハード制約のみ
    shifts_data, warnings_data = _solve_care(
        year, month, all_dates, staff_ids, staff_by_id,
        off_request_set, min_day_service, min_visit_am, min_visit_pm,
        closed_days_set, visit_operating_days,
        closed_dates_set=closed_dates_set,
        sunday_like_set=sunday_like_set,
        am_preferred_gender=am_preferred_gender,
        phone_duty_enabled=phone_duty_enabled,
        phone_duty_max_consecutive=phone_duty_max_consecutive,
        min_staff_at_9=min_staff_at_9,
        min_staff_at_11=min_staff_at_11,
        min_staff_at_13=min_staff_at_13,
        min_staff_at_15=min_staff_at_15,
        male_am_constraint_mode=male_am_constraint_mode,
        placement_rules=placement_rules,
        counselor_staff_ids=counselor_staff_ids,
        counselor_care_mode=counselor_care_mode,
        allowed_patterns=allowed_patterns or {},
        max_day_service=max_day_service,
        no_service_day_indices=no_service_day_indices,
        care_headcount_by_day=care_headcount_by_day,
        day_service_by_day=day_service_by_day,
        present_floor_by_day=present_floor_by_day,
        oncall_forced_off=oncall_forced_off,
        oncall_work_days=oncall_work_days,
        forced_work_dates=forced_work_dates,
        oncall_must_work=oncall_must_work,
        require_early_late=True,
        min_early_staff=min_early_staff,
        min_late_staff=min_late_staff,
        bath_supply_target=bath_supply_target,
        late_oncall_mode=late_oncall_mode,
        nurse_early_late_mode=nurse_early_late_mode,
        visit_fairness_mode=visit_fairness_mode,
        visit_fairness_max=visit_fairness_max,
        house_visits=settings.get("house_visits") or [],
        public_holiday_strict=bool(settings.get("public_holiday_strict", False)),
        hall_weight_mult=int(settings.get("hall_weight_mult", 1) or 1),
        hint_assignments=settings.get("hint_assignments") or {},
        late_consecutive_mode=late_consecutive_mode,
        late_fairness_mode=late_fairness_mode,
        early_consecutive_mode=early_consecutive_mode,
        early_fairness_mode=early_fairness_mode,
        early_fairness_max=early_fairness_max,
        late_fairness_max=late_fairness_max,
        use_slack=False,
        locked_assignments=locked_assignments or {},
    )
    if shifts_data is not None:
        if _phone_no_eligible_warning:
            warnings_data.append(_phone_no_eligible_warning)
        return shifts_data, warnings_data

    # Phase 2: スラック変数付き
    shifts_data, warnings_data = _solve_care(
        year, month, all_dates, staff_ids, staff_by_id,
        off_request_set, min_day_service, min_visit_am, min_visit_pm,
        closed_days_set, visit_operating_days,
        closed_dates_set=closed_dates_set,
        sunday_like_set=sunday_like_set,
        am_preferred_gender=am_preferred_gender,
        phone_duty_enabled=phone_duty_enabled,
        phone_duty_max_consecutive=phone_duty_max_consecutive,
        min_staff_at_9=min_staff_at_9,
        min_staff_at_11=min_staff_at_11,
        min_staff_at_13=min_staff_at_13,
        min_staff_at_15=min_staff_at_15,
        male_am_constraint_mode=male_am_constraint_mode,
        placement_rules=placement_rules,
        counselor_staff_ids=counselor_staff_ids,
        counselor_care_mode=counselor_care_mode,
        allowed_patterns=allowed_patterns or {},
        max_day_service=max_day_service,
        no_service_day_indices=no_service_day_indices,
        care_headcount_by_day=care_headcount_by_day,
        day_service_by_day=day_service_by_day,
        present_floor_by_day=present_floor_by_day,
        oncall_forced_off=oncall_forced_off,
        oncall_work_days=oncall_work_days,
        forced_work_dates=forced_work_dates,
        oncall_must_work=oncall_must_work,
        require_early_late=True,
        min_early_staff=min_early_staff,
        min_late_staff=min_late_staff,
        bath_supply_target=bath_supply_target,
        late_oncall_mode=late_oncall_mode,
        nurse_early_late_mode=nurse_early_late_mode,
        visit_fairness_mode=visit_fairness_mode,
        visit_fairness_max=visit_fairness_max,
        house_visits=settings.get("house_visits") or [],
        public_holiday_strict=bool(settings.get("public_holiday_strict", False)),
        hall_weight_mult=int(settings.get("hall_weight_mult", 1) or 1),
        hint_assignments=settings.get("hint_assignments") or {},
        late_consecutive_mode=late_consecutive_mode,
        late_fairness_mode=late_fairness_mode,
        early_consecutive_mode=early_consecutive_mode,
        early_fairness_mode=early_fairness_mode,
        early_fairness_max=early_fairness_max,
        late_fairness_max=late_fairness_max,
        use_slack=True,
        locked_assignments=locked_assignments or {},
    )
    if shifts_data is not None:
        if _phone_no_eligible_warning:
            warnings_data.append(_phone_no_eligible_warning)
        return shifts_data, warnings_data

    # Phase 2b: 看護師配置のハード化を解いて再試行（Phase 2 が無解のときだけ）
    #   看護師を必ず置くと他の条件と両立しない月でも、生成は続けられるようにする。
    shifts_data, warnings_data = _solve_care(
        year, month, all_dates, staff_ids, staff_by_id,
        off_request_set, min_day_service, min_visit_am, min_visit_pm,
        closed_days_set, visit_operating_days,
        closed_dates_set=closed_dates_set,
        sunday_like_set=sunday_like_set,
        am_preferred_gender=am_preferred_gender,
        phone_duty_enabled=phone_duty_enabled,
        phone_duty_max_consecutive=phone_duty_max_consecutive,
        min_staff_at_9=min_staff_at_9,
        min_staff_at_11=min_staff_at_11,
        min_staff_at_13=min_staff_at_13,
        min_staff_at_15=min_staff_at_15,
        male_am_constraint_mode=male_am_constraint_mode,
        placement_rules=placement_rules,
        counselor_staff_ids=counselor_staff_ids,
        counselor_care_mode=counselor_care_mode,
        allowed_patterns=allowed_patterns or {},
        max_day_service=max_day_service,
        no_service_day_indices=no_service_day_indices,
        care_headcount_by_day=care_headcount_by_day,
        day_service_by_day=day_service_by_day,
        present_floor_by_day=present_floor_by_day,
        oncall_forced_off=oncall_forced_off,
        oncall_work_days=oncall_work_days,
        forced_work_dates=forced_work_dates,
        oncall_must_work=oncall_must_work,
        require_early_late=True,
        min_early_staff=min_early_staff,
        min_late_staff=min_late_staff,
        bath_supply_target=bath_supply_target,
        late_oncall_mode=late_oncall_mode,
        nurse_early_late_mode=nurse_early_late_mode,
        visit_fairness_mode=visit_fairness_mode,
        visit_fairness_max=visit_fairness_max,
        house_visits=settings.get("house_visits") or [],
        public_holiday_strict=bool(settings.get("public_holiday_strict", False)),
        hall_weight_mult=int(settings.get("hall_weight_mult", 1) or 1),
        hint_assignments=settings.get("hint_assignments") or {},
        late_consecutive_mode=late_consecutive_mode,
        late_fairness_mode=late_fairness_mode,
        early_consecutive_mode=early_consecutive_mode,
        early_fairness_mode=early_fairness_mode,
        early_fairness_max=early_fairness_max,
        late_fairness_max=late_fairness_max,
        use_slack=True,
        nurse_hard=False,
        locked_assignments=locked_assignments or {},
    )
    if shifts_data is not None:
        if _phone_no_eligible_warning:
            warnings_data.append(_phone_no_eligible_warning)
        return shifts_data, warnings_data

    # Phase 3: 配置ルールの hard を soft に緩和して再試行
    relaxed_rules = []
    relaxed_rule_names = []
    for pr in placement_rules:
        relaxed = dict(pr)
        if relaxed.get("is_hard", False):
            relaxed["is_hard"] = False
            relaxed["penalty_weight"] = max(int(relaxed.get("penalty_weight", 100) or 100), 300)
            relaxed_rule_names.append(relaxed.get("name", ""))
        relaxed_rules.append(relaxed)

    shifts_data, warnings_data = _solve_care(
        year, month, all_dates, staff_ids, staff_by_id,
        off_request_set, min_day_service, min_visit_am, min_visit_pm,
        closed_days_set, visit_operating_days,
        closed_dates_set=closed_dates_set,
        sunday_like_set=sunday_like_set,
        am_preferred_gender=am_preferred_gender,
        phone_duty_enabled=phone_duty_enabled,
        phone_duty_max_consecutive=phone_duty_max_consecutive,
        min_staff_at_9=min_staff_at_9,
        min_staff_at_11=min_staff_at_11,
        min_staff_at_13=min_staff_at_13,
        min_staff_at_15=min_staff_at_15,
        male_am_constraint_mode=male_am_constraint_mode,
        placement_rules=relaxed_rules,
        counselor_staff_ids=counselor_staff_ids,
        counselor_care_mode=counselor_care_mode,
        allowed_patterns=allowed_patterns or {},
        max_day_service=max_day_service,
        no_service_day_indices=no_service_day_indices,
        care_headcount_by_day=care_headcount_by_day,
        day_service_by_day=day_service_by_day,
        present_floor_by_day=present_floor_by_day,
        oncall_forced_off=oncall_forced_off,
        oncall_work_days=oncall_work_days,
        forced_work_dates=forced_work_dates,
        oncall_must_work=oncall_must_work,
        require_early_late=True,
        min_early_staff=min_early_staff,
        min_late_staff=min_late_staff,
        bath_supply_target=bath_supply_target,
        late_oncall_mode=late_oncall_mode,
        nurse_early_late_mode=nurse_early_late_mode,
        visit_fairness_mode=visit_fairness_mode,
        visit_fairness_max=visit_fairness_max,
        house_visits=settings.get("house_visits") or [],
        public_holiday_strict=bool(settings.get("public_holiday_strict", False)),
        hall_weight_mult=int(settings.get("hall_weight_mult", 1) or 1),
        hint_assignments=settings.get("hint_assignments") or {},
        late_consecutive_mode=late_consecutive_mode,
        late_fairness_mode=late_fairness_mode,
        early_consecutive_mode=early_consecutive_mode,
        early_fairness_mode=early_fairness_mode,
        early_fairness_max=early_fairness_max,
        late_fairness_max=late_fairness_max,
        use_slack=True,
        nurse_hard=False,   # ここまで来たら「作れること」を優先する
        locked_assignments=locked_assignments or {},
    )
    if shifts_data is not None:
        if relaxed_rule_names:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "placement_rules_relaxed",
                "message": "一部の必須配置ルールを緩和してシフトを生成しました: "
                + ", ".join(name for name in relaxed_rule_names if name),
            })
        if _phone_no_eligible_warning:
            warnings_data.append(_phone_no_eligible_warning)
        return shifts_data, warnings_data

    # Phase 4: 完全フォールバック（全員休み）
    shifts_data = []
    warnings_data = [
        {
            "date": dt.strftime("%Y-%m-%d"),
            "warning_type": "no_solution",
            "message": "介護ソルバーが解を見つけられませんでした。制約を見直してください。",
        }
        for dt in all_dates
    ]
    if _phone_no_eligible_warning:
        warnings_data.append(_phone_no_eligible_warning)

    return shifts_data, warnings_data


# ===========================================================================
# 介護職員ソルバー本体
# ===========================================================================
def _solve_care(
    year, month, all_dates, staff_ids, staff_by_id, off_request_set,
    min_day_service, min_visit_am, min_visit_pm,
    closed_days_set, visit_operating_days,
    closed_dates_set: set = None,
    sunday_like_set: set = None,
    am_preferred_gender: str = "",
    phone_duty_enabled: bool = False,
    phone_duty_max_consecutive: int = 1,
    min_staff_at_9: int = 4,
    min_staff_at_11: int = None,
    min_staff_at_13: int = None,
    min_staff_at_15: int = 4,
    male_am_constraint_mode: str = "hard",
    placement_rules: list = None,
    counselor_staff_ids: list = None,
    counselor_care_mode: str = "off",
    allowed_patterns: dict = None,
    max_day_service: int = 0,
    no_service_day_indices: set = None,
    care_headcount_by_day: dict = None,
    day_service_by_day: dict = None,
    present_floor_by_day: dict = None,
    oncall_forced_off: list = None,
    oncall_work_days: list = None,
    forced_work_dates: list = None,
    oncall_must_work: list = None,
    require_early_late: bool = False,
    min_early_staff: int = 1,
    min_late_staff: int = 1,
    bath_supply_target: int = _BATH_MID_COUNT + _BATH_OUT_COUNT + 1,
    late_oncall_mode: str = "off",
    nurse_early_late_mode: str = "hard",
    visit_fairness_mode: str = "soft",
    visit_fairness_max: int = 1,
    late_consecutive_mode: str = "soft",
    late_fairness_mode: str = "soft",
    early_consecutive_mode: str = "soft",
    early_fairness_mode: str = "soft",
    early_fairness_max: int = 1,
    late_fairness_max: int = 1,
    use_slack: bool = False,
    locked_assignments: dict = None,
    nurse_hard: bool = True,
    house_visits: list = None,
    public_holiday_strict: bool = True,
    hall_weight_mult: int = 1,
    hint_assignments: dict = None,
):
    """
    介護職員の CP-SAT モデルを構築し解を求める。

    locked_assignments: {staff_id: {date_iso: assignment_code}} or None（依頼文28）
        固定職員。指定日のアサインメントに x をピン留めし、それ以外の日は休み(off)に
        固定する。固定職員は各種「個人制約」の対象外（=既存シフトをそのまま温存）だが、
        人数・在籍・重複などの全体制約には『埋まっている枠』として算入される。
    """
    if placement_rules is None:
        placement_rules = []
    if counselor_staff_ids is None:
        counselor_staff_ids = []
    if no_service_day_indices is None:
        no_service_day_indices = set()
    if care_headcount_by_day is None:
        care_headcount_by_day = {}
    if day_service_by_day is None:
        day_service_by_day = {}
    if present_floor_by_day is None:
        present_floor_by_day = {}
    if oncall_forced_off is None:
        oncall_forced_off = []
    if oncall_work_days is None:
        oncall_work_days = []
    if locked_assignments is None:
        locked_assignments = {}

    model = cp_model.CpModel()
    num_days = len(all_dates)
    visit_operating_set = set(visit_operating_days)

    if min_staff_at_11 is None:
        min_staff_at_11 = min_day_service
    if min_staff_at_13 is None:
        min_staff_at_13 = min_day_service

    # ==================================================================
    # 決定変数: x[s, d, a] = 1 iff 職員 s が日 d にアサインメント a
    # ==================================================================
    x = {}
    for s in staff_ids:
        for d_idx in range(num_days):
            for a in CARE_ASSIGNMENTS:
                x[s, d_idx, a] = model.new_bool_var(f"x_s{s}_d{d_idx}_{a}")

    # ==================================================================
    # 制約 0: 相互排他 -- 各職員・各日にちょうど1つのアサインメント
    # ==================================================================
    for s in staff_ids:
        for d_idx in range(num_days):
            model.add_exactly_one(x[s, d_idx, a] for a in CARE_ASSIGNMENTS)

    # ==================================================================
    # 制約: 休業日は全員 off
    #   休業曜日(closed_days_set) と 日付指定の休業日(closed_dates_set・年末年始等) の両方。
    # ==================================================================
    closed_dates_set = closed_dates_set or set()
    closed_day_indices = set()
    for d_idx, dt in enumerate(all_dates):
        if dt.weekday() in closed_days_set or dt in closed_dates_set:
            closed_day_indices.add(d_idx)
            for s in staff_ids:
                model.add(x[s, d_idx, "off"] == 1)

    non_closed_days = [d_idx for d_idx in range(num_days) if d_idx not in closed_day_indices]

    # ==================================================================
    # 訪問の営業日判定（依頼文27）
    #   訪問は「営業曜日(visit_operating_set)」の日に実施する。
    #   既定 0,1,3,4（月火木金）＝ 水・土・日は訪問なし。
    #   ※ 祝日は訪問する（依頼文27 追補: 祝日も営業曜日なら訪問あり）。
    #   早番(early)も訪問営業日のみAM訪問・それ以外は終日デイになるため、
    #   この判定を訪問関連の全制約で共通利用する。
    # ==================================================================
    visit_day_indices = {
        d_idx for d_idx, dt in enumerate(all_dates)
        if d_idx not in closed_day_indices
        and (6 if dt in (sunday_like_set or ()) else dt.weekday()) in visit_operating_set
    }

    def _is_visit_day(d_idx):
        return d_idx in visit_day_indices

    # ==================================================================
    # 固定職員のピン留め（依頼文28）
    #   locked_staff_ids: 既存シフトを温存し、生成対象外にする職員。
    #   各日 x を「既存アサインメント」または「休み(off)」に固定する。
    #   これにより人数・在籍・重複などの全体制約は固定分を『埋まっている枠』として
    #   自動的に算入する。個人制約（曜日・希望休・許可パターン・連勤・週回数など）は
    #   固定職員には課さない（free_staff_ids のみ対象）。
    # ==================================================================
    locked_staff_ids = {s for s in staff_ids if s in locked_assignments}
    free_staff_ids = [s for s in staff_ids if s not in locked_staff_ids]
    for s in locked_staff_ids:
        day_map = locked_assignments.get(s) or {}
        for d_idx, dt in enumerate(all_dates):
            a = day_map.get(dt.isoformat())
            if a in CARE_ASSIGNMENTS and a != "off":
                model.add(x[s, d_idx, a] == 1)
            else:
                # 既存シフトが無い日（=休み）は off に固定
                model.add(x[s, d_idx, "off"] == 1)

    # ==================================================================
    # ② 看護師/PT判定（デイ人数・9時/15時制約の両方で使用）
    # ==================================================================
    nurse_pt_qual_ids = set()
    for pr in placement_rules:
        pr_name = pr.get("name", "")
        if "看護" in pr_name or "nurse" in pr_name.lower() or "PT" in pr_name:
            nurse_pt_qual_ids.update(pr.get("target_qualification_ids", []))

    # 看護師・PT は資格コード/名称でも判定する（配置ルール名の "看護" 頼りだと、
    #   ルールの対象資格が未設定のときに看護師が介護人数に数えられてしまう。
    #   2026-08 本番で「看護師がデイに入った日が介護3名扱いになり上限超過警告」）。
    nurse_pt_ids = {
        s for s in staff_ids
        if _staff_has_any_qualification(
            staff_by_id[s], codes=_NURSE_PT_QUAL_CODES, names=_NURSE_PT_QUAL_NAMES
        )
        # 看護・ドライバー・役員・事務は介護の配置人数に数えない（ユーザー依頼 2026-08）
        or str(staff_by_id[s].get("job_category", "") or "") in (
            "nurse_rehab", "driver", "executive", "office")
    }
    if nurse_pt_qual_ids:
        nurse_pt_ids |= {
            s for s in staff_ids
            if nurse_pt_qual_ids.intersection(
                set(staff_by_id[s].get("qualification_ids", []))
            )
        }
    # 看護師でも「介護人数に数える」にした人は介護人数に入れる（ユーザー依頼 2026-11）
    nurse_pt_ids -= {s for s in staff_ids if staff_by_id[s].get("count_as_care")}
    non_nurse_pt_staff = [s for s in staff_ids if s not in nurse_pt_ids]

    # 看護師（資格コード"nurse"／名称"看護師"）を堅牢に特定。
    #   - 短時間枠 nurse_short(9:30-13:30) は看護師のみ割り当て可。
    #   - 毎日1名以上の看護師配置ルールで使用。
    nurse_ids = {
        s for s in staff_ids
        if _staff_has_any_qualification(
            staff_by_id[s], codes=_NURSE_QUAL_CODES, names=_NURSE_QUAL_NAMES
        )
    }

    # nurse_short は看護師以外には割り当てない（看護師の選択肢として追加するのみ）
    for s in staff_ids:
        if s not in nurse_ids:
            for d_idx in range(num_days):
                model.add(x[s, d_idx, "nurse_short"] == 0)

    # 看護師・PT は早番(early)/遅番(late)に入れない（ユーザー指定）。
    #   早番・遅番はフロア必須ロールだが、専門職は本来業務に専念させ、介護職の
    #   ローテとする。従来は看護師が遅番を独占(月13回等)する偏りが生じていた。
    #   hard=禁止(既定) / off=従来どおり許可。早番/遅番の必要数は他の介護職＋不足
    #   スラック(高ペナルティ)で満たすため、これをハード禁止にしても無解化しない
    #   （どうしても人手が無い日のみ未配置＝スラックで許容）。
    if (nurse_early_late_mode or "hard").lower() != "off":
        _specialist_ids = set(nurse_ids)
        if nurse_pt_qual_ids:
            for s in staff_ids:
                if nurse_pt_qual_ids.intersection(
                    set(staff_by_id[s].get("qualification_ids", []))
                ):
                    _specialist_ids.add(s)
        for s in _specialist_ids:
            for d_idx in range(num_days):
                model.add(x[s, d_idx, "early"] == 0)
                model.add(x[s, d_idx, "late"] == 0)

    # ==================================================================
    # 制約: 訪問非営業日（営業曜日外＋祝日）は訪問系アサインメント不可
    # ==================================================================
    #   ハウスの訪問（カイポケ予定）がある日は、営業曜日外でも訪問の役に入れてよい
    #   （2026-12-06: 水・土もハウスの訪問がある。訪問の人を作れないと早番・遅番が
    #     抜けてホールが空く）。訪問の枠の人数（min_visit）は今までどおり営業曜日だけ。
    _house_visit_days = {
        d_idx for d_idx, dt in enumerate(all_dates)
        if any(v.get("date") == dt for v in (house_visits or []))
    }
    for d_idx, dt in enumerate(all_dates):
        if d_idx in closed_day_indices:
            continue
        if not _is_visit_day(d_idx) and d_idx not in _house_visit_days:
            for s in staff_ids:
                for a in VISIT_ASSIGNMENTS:
                    model.add(x[s, d_idx, a] == 0)

    # ==================================================================
    # 制約（変更5）: 訪問は必ずデイとの兼務で組む。純粋訪問は禁止。
    #   - AM訪問は visit_am_day_p4（AM訪問8:30-12:30 → PMデイ13:30-17:30）
    #   - PM訪問は day_p3_visit_pm（AMデイ8:30-12:30 → PM訪問13:30-17:30）
    # 純粋訪問(visit_am / visit_pm)を全日禁止することで、下の「訪問AM/PMは
    # ちょうど min_visit 名」制約が自動的に兼務形のみで充足される。
    # ==================================================================
    for s in staff_ids:
        for d_idx in range(num_days):
            model.add(x[s, d_idx, "visit_am"] == 0)
            model.add(x[s, d_idx, "visit_pm"] == 0)

    # ==================================================================
    # 制約: 半日デイ（day_pattern3=デイ午前のみ / day_pattern4=デイ午後のみ）は
    #   自動では割り当てない（依頼: 介護は全員8時間勤務。半日はデフォルト不使用）。
    #   ただし半日シフト自体は「今後使う可能性あり」として残す:
    #     - 自動割当(free_staff_ids)では生成しない＝終日勤務職員に半日が付かない。
    #     - 「午前のみ勤務(am_only)」は day_pattern3、「午後のみ勤務(pm_only)」は
    #       day_pattern4 が唯一の勤務形のため、その職員には許可（締め出さない）。
    #     - 固定/手動でピン留めした半日(locked)は対象外＝尊重して消さない。
    #   （兼務パターン day_p3_visit_pm / visit_am_day_p4 は別コードのため影響しない）
    #
    #   ユーザー依頼 2026-08:「12:30-16:30 はチェックした人だけあてる」。
    #     デイ⑦(day_pattern5) は「許可シフトパターンで明示チェックした職員」だけに
    #     自動割当する。この枠だけは opt-in 専用なので、「チェックなし＝全パターン許可」
    #     の職員にも付けない（勝手に増やさない）。午後のみ勤務(pm_only)でも
    #     チェックが無ければ従来どおりデイ④になる。
    # ==================================================================
    for s in free_staff_ids:
        ts = staff_by_id[s].get("available_time_slots", "full_day")
        dp5_opted_in = "day_pattern5" in set((allowed_patterns or {}).get(s, ()) or ())
        for d_idx in range(num_days):
            if ts != "am_only":
                model.add(x[s, d_idx, "day_pattern3"] == 0)
            if ts != "pm_only":
                model.add(x[s, d_idx, "day_pattern4"] == 0)
            if not dp5_opted_in:
                model.add(x[s, d_idx, "day_pattern5"] == 0)

    # ==================================================================
    # 追加出勤日（振替）: 出勤可能日を「通常に加えて出勤」で登録した日
    #   ユーザー依頼（2026-08）:「いつもは10日出るけどこの日は休んで11日に
    #   出勤したい、という振替の要望に対応したい」。
    #   この日は必ず出勤（off にしない）。勤務可能曜日・固定休・希望休より優先する。
    #   休業日（曜日・日付指定）は全員休みのため対象外。
    # ==================================================================
    forced_work_by_staff = {}
    _date_idx_map = {dt.isoformat(): i for i, dt in enumerate(all_dates)}
    for _entry in (forced_work_dates or []):
        try:
            _sid, _diso = _entry
        except (ValueError, TypeError):
            continue
        if not isinstance(_diso, str):
            _diso = _diso.isoformat()
        _di = _date_idx_map.get(_diso)
        if _di is None or _sid not in staff_by_id or _sid in locked_staff_ids:
            continue
        if _di in closed_day_indices:
            continue
        forced_work_by_staff.setdefault(_sid, set()).add(_di)
    for _sid, _days in forced_work_by_staff.items():
        for _di in _days:
            model.add(x[_sid, _di, "off"] == 0)

    # ==================================================================
    # 制約: 必ず出勤する曜日（職員ごと）
    #   ユーザー依頼（2026-08）:「内田さんは水曜日必須」。
    #   休業日・休み希望・出勤可能日外・勤務可能曜日外の日は対象外（矛盾させない）。
    #   人員的に満たせない日はスラックで許容し警告にとどめる。
    # ==================================================================
    required_day_miss = {}
    for s_id in free_staff_ids:
        _req = set(staff_by_id[s_id].get("required_days") or [])
        if not _req:
            continue
        # 「必ず出勤する曜日」は勤務可能曜日・固定休より優先する（明示指定のため）。
        #   出勤可能日(whitelist)・休業日・休み希望・祝日不可は尊重する。
        _workable = staff_by_id[s_id].get("workable_dates") or set()
        for d_idx, dt in enumerate(all_dates):
            if dt.weekday() not in _req or d_idx in closed_day_indices:
                continue
            if _workable and dt.isoformat() not in _workable:
                continue
            if (s_id, dt) in off_request_set:
                continue   # 休み希望が優先
            if staff_by_id[s_id].get("holiday_ng") and jpholiday.is_holiday(dt):
                continue
            if use_slack:
                _rm = model.new_bool_var(f"required_day_miss_s{s_id}_d{d_idx}")
                model.add(x[s_id, d_idx, "off"] <= _rm)
                required_day_miss[(s_id, d_idx)] = _rm
            else:
                model.add(x[s_id, d_idx, "off"] == 0)

    # ==================================================================
    # 制約: オンコール担当はその日出勤する（電話を持ち帰るため）
    #   ユーザー依頼（2026-08）:「オンコールは出勤してる職員しか電話を持って帰れない」。
    #   例外者（休みでも持てる職員・オンコールのみ当番）は app.py 側で除外済み。
    #   人員的にどうしても出勤にできない日はスラックで許容し警告にとどめる。
    # ==================================================================
    oncall_work_miss = {}
    for _entry in (oncall_must_work or []):
        try:
            _sid, _diso = _entry
        except (ValueError, TypeError):
            continue
        if not isinstance(_diso, str):
            _diso = _diso.isoformat()
        _di = _date_idx_map.get(_diso)
        if _di is None or _sid not in staff_by_id or _sid in locked_staff_ids:
            continue
        if _di in closed_day_indices:
            continue
        if use_slack:
            _miss = model.new_bool_var(f"oncall_work_miss_s{_sid}_d{_di}")
            model.add(x[_sid, _di, "off"] <= _miss)
            oncall_work_miss[(_sid, _di)] = _miss
        else:
            model.add(x[_sid, _di, "off"] == 0)

    # ==================================================================
    # 制約: 勤務可能曜日の遵守
    # ==================================================================
    for s in free_staff_ids:
        info = staff_by_id[s]
        avail_weekdays = set(info["available_days"])
        _req_wd = set(info.get("required_days") or [])
        _forced = forced_work_by_staff.get(s, set())
        for d_idx, dt in enumerate(all_dates):
            if d_idx in _forced or dt.weekday() in _req_wd:
                continue
            if dt.weekday() not in avail_weekdays:
                model.add(x[s, d_idx, "off"] == 1)

    # ==================================================================
    # 制約: 出勤可能日（whitelist）の遵守
    #   出勤可能日が1日でも登録されている職員は、その登録日のみ出勤可。
    #   登録外の日は強制的に休み（早番・遅番・デイ・訪問・相談・入浴当番なども不可）。
    # ==================================================================
    for s in staff_ids:
        workable = staff_by_id[s].get("workable_dates") or set()
        if not workable:
            continue
        for d_idx, dt in enumerate(all_dates):
            if dt.isoformat() not in workable:
                model.add(x[s, d_idx, "off"] == 1)

    # ==================================================================
    # 制約: 固定休曜日の遵守
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        fixed_off = set(info["fixed_days_off"])
        _req_wd = set(info.get("required_days") or [])
        _forced = forced_work_by_staff.get(s, set())
        for d_idx, dt in enumerate(all_dates):
            if d_idx in _forced or dt.weekday() in _req_wd:
                continue
            if dt.weekday() in fixed_off:
                model.add(x[s, d_idx, "off"] == 1)

    # ==================================================================
    # 制約: 希望休の遵守
    # ==================================================================
    for s in staff_ids:
        _forced = forced_work_by_staff.get(s, set())
        for d_idx, dt in enumerate(all_dates):
            if d_idx in _forced:
                continue
            if (s, dt) in off_request_set:
                model.add(x[s, d_idx, "off"] == 1)

    # ==================================================================
    # 制約: 祝日NG（⑨）
    # ==================================================================
    for s in staff_ids:
        if staff_by_id[s].get("holiday_ng"):
            for d_idx, dt in enumerate(all_dates):
                if jpholiday.is_holiday(dt):
                    model.add(x[s, d_idx, "off"] == 1)

    # ==================================================================
    # 制約: 土日どちらかは休み（weekend_constraint == "one_off"）
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        if info.get("weekend_constraint") == "one_off":
            # 週ごとの土日ペアを探して、少なくとも一方をoffにする
            weeks = _get_week_ranges(all_dates)
            for week_indices in weeks:
                weekend_indices = [
                    d_idx for d_idx in week_indices
                    if all_dates[d_idx].weekday() in (5, 6)  # 土=5, 日=6
                ]
                if len(weekend_indices) >= 2:
                    # 土日が両方ある週: 少なくとも1日は休み
                    model.add(
                        sum(x[s, d_idx, "off"] for d_idx in weekend_indices) >= 1
                    )

    # ==================================================================
    # 制約: 勤務可能時間帯の遵守
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        ts = info["available_time_slots"]
        if ts == "am_only":
            for d_idx in range(num_days):
                for a in AM_ONLY_FORBIDDEN:
                    model.add(x[s, d_idx, a] == 0)
        elif ts == "pm_only":
            for d_idx in range(num_days):
                for a in PM_ONLY_FORBIDDEN:
                    model.add(x[s, d_idx, a] == 0)

    # ==================================================================
    # 制約: 個人の勤務時間(開始/終了)の遵守
    #   work_start_time / work_end_time が設定されている職員は、その時間帯に
    #   収まるシフトパターンのみ可（窓の外に出るパターンは不可）。
    #   どちらも空欄なら制約なし（従来どおり全パターン可）。
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        ws = _hhmm_to_min(info.get("work_start_time"))
        we = _hhmm_to_min(info.get("work_end_time"))
        if ws is None and we is None:
            continue
        for a, (a_start, a_end) in ASSIGNMENT_TIME_RANGES.items():
            if (ws is not None and a_start < ws) or (we is not None and a_end > we):
                for d_idx in range(num_days):
                    model.add(x[s, d_idx, a] == 0)

    # ==================================================================
    # 制約: 兼務不可の職員は訪問系アサインメント不可
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        if not info["can_visit"]:
            for d_idx in range(num_days):
                for a in VISIT_ASSIGNMENTS:
                    model.add(x[s, d_idx, a] == 0)

    # ==================================================================
    # 遅番＋午後訪問（ユーザー依頼 2026-10:「遅番の訪問可能な人は遅番でも訪問いれる」）
    #   訪問可(can_visit)の職員が訪問営業日に遅番(9:30-18:30)のとき、
    #   午前デイ(中介助)→13:30-17:30 午後訪問→戻って18:30まで、を選べるようにする。
    #   late_vpm[s, d]=1 なら訪問午後に数え、午後デイ・14時在籍からは外す。
    #   出力は assignment="late" のまま visit_slot="pm"（画面は「遅番」の下に訪問(午後)）。
    #   固定職員は既存シフトを温存するため対象外。
    # ==================================================================
    late_vpm = {}
    for s in free_staff_ids:
        if not staff_by_id[s]["can_visit"]:
            continue
        for d_idx in range(num_days):
            if d_idx in closed_day_indices or not _is_visit_day(d_idx):
                continue
            v = model.new_bool_var(f"late_vpm_s{s}_d{d_idx}")
            model.add(v <= x[s, d_idx, "late"])
            late_vpm[s, d_idx] = v

    def _late_vpm_sum(d_idx, sids):
        return sum(late_vpm[s, d_idx] for s in sids if (s, d_idx) in late_vpm)

    # ==================================================================
    # 早番(early): 終日デイ。訪問には自動で出ないので can_visit は不問。
    #   （ユーザー依頼 2026-08:「早番が訪問でなくてもいい」）
    # ==================================================================
    # 早番・遅番は休業日には置かない（休業日は全員 off だが明示）
    for d_idx in closed_day_indices:
        for s in staff_ids:
            model.add(x[s, d_idx, "early"] == 0)
            model.add(x[s, d_idx, "late"] == 0)

    # ==================================================================
    # 変更: オンコール当番の翌日を強制的に休み（off）にする
    #   oncall_forced_off: [(staff_id, "YYYY-MM-DD"), ...]
    # ==================================================================
    _date_to_idx = {dt: i for i, dt in enumerate(all_dates)}
    for _entry in oncall_forced_off:
        try:
            _sid, _diso = _entry
        except (ValueError, TypeError):
            continue
        _d = datetime.date.fromisoformat(_diso) if isinstance(_diso, str) else _diso
        _di = _date_to_idx.get(_d)
        # 固定職員（依頼文28）は既存シフトを温存するため、再計算したオンコールの
        # 翌日休を課さない（ピン留めと衝突するのを防ぐ）。
        if _di is not None and _sid in staff_by_id and _sid not in locked_staff_ids:
            model.add(x[_sid, _di, "off"] == 1)

    # ==================================================================
    # 制約: 許可アサインメント制限 (StaffAllowedPattern)
    # ==================================================================
    if allowed_patterns:
        for s in staff_ids:
            if s in allowed_patterns:
                allowed = set(allowed_patterns[s])
                if not allowed:
                    # 空集合＝全パターン許可（チェックなしのセマンティクス）
                    continue

                # --- ハード制約: UIで直接制御するアサインメント ---
                # デイ①〜④・早番⑤・遅番⑥は、許可集合に無ければ一律禁止。
                # 修正: 従来は早番(early)・遅番(late)がこのフィルタの対象外で、
                #       不許可にしても割り当てられてしまっていた（早番/遅番漏れ）。
                # ※ このコードに存在しないアサインメント(旧バージョンの early/late 等)は
                #   CARE_WORKING_ASSIGNMENTS ガードでスキップし、KeyError を避ける。
                for a in ("day_pattern1", "day_pattern2", "day_pattern3",
                          "day_pattern4", "day_pattern5", "early", "late",
                          "nurse_short"):
                    if a in CARE_WORKING_ASSIGNMENTS and a not in allowed:
                        for d_idx in range(num_days):
                            model.add(x[s, d_idx, a] == 0)

                # --- 兼務(派生)パターン: 訪問兼務はデイ許可で塞がない（依頼文29/30）---
                #   day_p3_visit_pm（AMデイ③+PM訪問）/ visit_am_day_p4（AM訪問+PMデイ④）は
                #   「訪問」を担う唯一の合法形（純粋訪問は別途全日禁止）。
                #   旧実装は派生元デイ③/④が許可集合に無いと兼務も一律禁止していたため、
                #   訪問可スタッフを「デイ①等のみ許可」に設定すると訪問が完全に塞がれ、
                #   訪問午前/午後が恒常的に不足していた（(B)・失敗テストが捕捉）。
                #   訪問の可否は can_visit と訪問営業日制約で既に管理されるため、
                #   ここではデイ許可制限を兼務(訪問)へ波及させない（兼務は常に許可寄り）。
                #   ※ allowed に訪問コードが明示されている場合のみ下のブロックで範囲制限。

                # --- 単独訪問(visit_am/visit_pm) ---
                # UIの許可パターンには訪問の項目が無いため、ここで一律に閉じると
                # 解が極端に出にくくなる。よって従来通り、API等で訪問コードを
                # 明示指定した場合のみ、その範囲に制限する。
                allowed_visit_assignments = allowed & VISIT_ASSIGNMENTS
                if allowed_visit_assignments:
                    for a in VISIT_ASSIGNMENTS:
                        if a not in allowed_visit_assignments:
                            for d_idx in range(num_days):
                                model.add(x[s, d_idx, a] == 0)

    # ==================================================================
    # 制約: 連勤上限
    #   オンコール（電話当番）は出勤と独立した当番だが「勤務日」として扱い、
    #   連勤日数のカウントに含める（オンコール日は休み(off)であっても休養日に
    #   数えない）。これにより 5連勤の翌日にオンコールが入って実質6連勤になる
    #   不具合を防ぐ。
    # ==================================================================
    # {staff_id: set(day_index)} … その職員がオンコール当番の日
    oncall_day_idx_by_staff = {}
    for _entry in oncall_work_days:
        try:
            _sid, _diso = _entry
        except (ValueError, TypeError):
            continue
        _d = datetime.date.fromisoformat(_diso) if isinstance(_diso, str) else _diso
        _di = _date_to_idx.get(_d)
        if _di is not None and _sid in staff_by_id:
            oncall_day_idx_by_staff.setdefault(_sid, set()).add(_di)

    for s in free_staff_ids:
        info = staff_by_id[s]
        max_con = info["max_consecutive_days"]
        window = max_con + 1
        oncall_days_s = oncall_day_idx_by_staff.get(s, set())
        for start in range(num_days - window + 1):
            # 休養日とみなせるのは「off かつ オンコール当番でない日」のみ。
            rest_terms = [
                x[s, start + k, "off"]
                for k in range(window)
                if (start + k) not in oncall_days_s
            ]
            # オンコールは連続禁止が既定のため、ウィンドウが全てオンコール日に
            # なることは無い。万一そうなった場合のみ制約を課さず素通りさせる。
            if rest_terms:
                model.add(sum(rest_terms) >= 1)

    # ==================================================================
    # 制約: 週の勤務日数上限・下限（月曜始まり）
    # ==================================================================
    min_pw_penalties = []
    min_pw_hard_penalties = []
    for s in free_staff_ids:
        info = staff_by_id[s]
        # 公休日数を指定した職員は「週の勤務日数の上下限」ではなく
        # 「月の公休日数」で管理する（両者は矛盾し得るため。連勤上限は別途維持）。
        if int(info.get("public_holiday_count", 0) or 0) > 0:
            continue
        max_pw = info["max_days_per_week"]
        min_pw = info.get("min_days_per_week", 0)
        avail_set = set(info["available_days"])
        weeks = _get_week_ranges(all_dates)
        for w_idx, week_indices in enumerate(weeks):
            working_vars = []
            for d_idx in week_indices:
                w = model.new_bool_var(f"care_work_s{s}_d{d_idx}")
                model.add(w == 1 - x[s, d_idx, "off"])
                working_vars.append(w)
            # 上限: 不完全週は日数に合わせて調整
            adj_max = min(max_pw, len(week_indices))
            model.add(sum(working_vars) <= adj_max)
            # 下限
            if min_pw > 0:
                avail_in_week = sum(
                    1 for d_idx in week_indices
                    if all_dates[d_idx].weekday() in avail_set
                )
                adj_min = min(min_pw, avail_in_week)
                if len(week_indices) < 7:
                    adj_min = min(adj_min, max(0, round(min_pw * len(week_indices) / 7)))
                if adj_min > 0:
                    deficit = model.new_int_var(0, adj_min, f"care_min_pw_deficit_s{s}_w{w_idx}")
                    model.add(sum(working_vars) + deficit >= adj_min)
                    if min_pw == max_pw:
                        # 固定日数（min==max）: 高ペナルティで強く強制
                        min_pw_hard_penalties.append(deficit)
                    else:
                        min_pw_penalties.append(deficit)

    # ==================================================================
    # スラック変数（use_slack=True のとき）
    # ==================================================================
    slack_day_am = {}
    slack_day_pm = {}
    slack_visit_am = {}
    slack_visit_pm = {}
    slack_staff_9 = {}
    slack_staff_11 = {}
    slack_staff_13 = {}
    slack_staff_15 = {}
    slack_early = {}
    slack_late = {}
    slack_nurse = {}   # 看護師0名（配置不能）の日を許容するスラック
    slack_no_ds_over = {}   # 非デイ曜日の介護人数が上限(既定2名)を超えた分
    slack_no_ds_short = {}  # 非デイ曜日の介護人数が下限(既定2名)に満たない分
    # デイ午前/午後の上限を超えた分。
    #   上限をハード制約にすると、早番・遅番・訪問といった必須配置と衝突した日が
    #   「解なし」ではなく静かに必須配置を落とす形になる（2026-09 の不具合:
    #   訪問営業日がデイ利用者なしの曜日と重なると、早番＋遅番でデイ午後の上限
    #   2名が埋まり、兼務訪問(visit_am_day_p4=AM訪問+PMデイ)を1人も置けず
    #   毎週その曜日の訪問が未配置になっていた）。頭数の上限と同じくスラックにする。
    slack_day_am_over = {}
    slack_day_pm_over = {}

    if use_slack:
        for d_idx in range(num_days):
            if require_early_late:
                slack_early[d_idx] = model.new_int_var(0, max(min_early_staff, 1), f"slack_early_{d_idx}")
                slack_late[d_idx] = model.new_int_var(0, max(min_late_staff, 1), f"slack_late_{d_idx}")
            if nurse_ids:
                slack_nurse[d_idx] = model.new_bool_var(f"slack_nurse_{d_idx}")
            slack_day_am[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_day_am_{d_idx}"
            )
            slack_day_pm[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_day_pm_{d_idx}"
            )
            slack_visit_am[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_visit_am_{d_idx}"
            )
            slack_visit_pm[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_visit_pm_{d_idx}"
            )
            slack_staff_9[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_staff_9_{d_idx}"
            )
            slack_staff_11[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_staff_11_{d_idx}"
            )
            slack_staff_13[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_staff_13_{d_idx}"
            )
            slack_staff_15[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_staff_15_{d_idx}"
            )
            slack_day_am_over[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_day_am_over_{d_idx}"
            )
            slack_day_pm_over[d_idx] = model.new_int_var(
                0, len(staff_ids), f"slack_day_pm_over_{d_idx}"
            )
            if d_idx in care_headcount_by_day:
                slack_no_ds_over[d_idx] = model.new_int_var(
                    0, len(staff_ids), f"slack_care_head_over_{d_idx}"
                )
                slack_no_ds_short[d_idx] = model.new_int_var(
                    0, len(staff_ids), f"slack_care_head_short_{d_idx}"
                )

    # ==================================================================
    # 制約: デイサービス午前・午後の最低/最大人数（休業日はスキップ）
    # ② 看護師/PTは人数カウントから除外（追加配置扱い）
    # ==================================================================
    for d_idx in range(num_days):
        if d_idx in closed_day_indices:
            continue
        day_am_count = sum(
            x[s, d_idx, a] for s in non_nurse_pt_staff for a in DAY_AM_ASSIGNMENTS
        )
        # 早番は終日デイ（訪問には自動で出ない）。ユーザー依頼 2026-08 のルール変更。
        day_am_count = day_am_count + sum(
            x[s, d_idx, "early"] for s in non_nurse_pt_staff
        )
        day_pm_count = sum(
            x[s, d_idx, a] for s in non_nurse_pt_staff for a in DAY_PM_ASSIGNMENTS
        ) - _late_vpm_sum(d_idx, non_nurse_pt_staff)  # 遅番＋午後訪問は午後デイにいない
        # デイ午前/午後の下限・上限は曜日ごとの介護人数設定から決まる。
        #   デイ利用者がいない曜日は下限1名に緩和（人数そのものは頭数の制約で縛る）。
        eff_min_day, eff_max_day = day_service_by_day.get(
            d_idx,
            (0 if d_idx in no_service_day_indices else min_day_service, max_day_service),
        )
        if use_slack:
            model.add(day_am_count + slack_day_am[d_idx] >= eff_min_day)
            model.add(day_pm_count + slack_day_pm[d_idx] >= eff_min_day)
        else:
            model.add(day_am_count >= eff_min_day)
            model.add(day_pm_count >= eff_min_day)
        # 上限制約。None＝上限なし。
        #   スラック段階では超過を許す（＝早番・遅番・訪問などの必須配置を優先し、
        #   超えた日は警告にとどめる）。ハード段階では従来どおり厳密に守る。
        if eff_max_day is not None:
            if use_slack:
                model.add(day_am_count <= eff_max_day + slack_day_am_over[d_idx])
                model.add(day_pm_count <= eff_max_day + slack_day_pm_over[d_idx])
            else:
                model.add(day_am_count <= eff_max_day)
                model.add(day_pm_count <= eff_max_day)

    # ==================================================================
    # 制約: 曜日ごとの介護配置人数（その日出勤する介護職員の総数・看護師/PT除く）
    #   ユーザー依頼（2026-08）: 「曜日ごとの介護職員配置人数が設定できるように」。
    #   ・デイ・早番・遅番・訪問・相談をすべて含めた「その日の介護の頭数」。
    #   ・曜日設定が無い非デイ曜日は従来どおり2名（_NO_DAY_SERVICE_MIN_STAFF）。
    #   ・最低に満たない／最大を超える日はスラックで許容し警告にとどめる
    #     （早番・遅番・訪問の必須配置と衝突しても生成は止めない）。
    # ==================================================================
    for d_idx, (_mn, _mx) in care_headcount_by_day.items():
        if d_idx in closed_day_indices or d_idx >= num_days:
            continue
        care_work_count = sum(
            1 - x[s, d_idx, "off"] for s in non_nurse_pt_staff
        )
        if _mx is not None:
            if use_slack:
                model.add(care_work_count <= _mx + slack_no_ds_over[d_idx])
            else:
                model.add(care_work_count <= _mx)
        if _mn is not None:
            _target = min(_mn, len(non_nurse_pt_staff))
            if use_slack:
                model.add(care_work_count + slack_no_ds_short[d_idx] >= _target)
            else:
                model.add(care_work_count >= _target)

    # ==================================================================
    # 制約: 訪問介護午前はちょうど指定人数（休業日・訪問非営業日・祝日はスキップ）
    #   早番(7:30-16:30)は訪問営業日は「AM訪問＋PMデイ」なので、その午前は
    #   訪問介護午前の担い手として数える（ユーザー確認済み・2026-07）。
    #   従来は早番のAMをデイ午前にも訪問午前にも数えていなかったため、訪問可の
    #   職員が同じ日に「早番」と「兼務B」で2名必要になり、月曜の訪問午前不足と
    #   金曜の早番未配置が交互に出ていた。
    # ==================================================================
    for d_idx, dt in enumerate(all_dates):
        if d_idx in closed_day_indices:
            continue
        if not _is_visit_day(d_idx):
            continue
        # ユーザー依頼 2026-08:「早番が訪問でなくてもいい（ルール変更）」。
        #   早番は訪問に数えず、訪問は訪問の枠で割り当てる。
        visit_am_count = sum(
            x[s, d_idx, a] for s in staff_ids for a in VISIT_AM_ASSIGNMENTS
        )
        if use_slack:
            model.add(visit_am_count + slack_visit_am[d_idx] >= min_visit_am)
        else:
            model.add(visit_am_count >= min_visit_am)
        # 上限も設定: ちょうど指定人数
        model.add(visit_am_count <= min_visit_am)

    # ==================================================================
    # 制約: 訪問介護午後はちょうど指定人数（休業日・訪問非営業日・祝日はスキップ）
    # ==================================================================
    for d_idx, dt in enumerate(all_dates):
        if d_idx in closed_day_indices:
            continue
        if not _is_visit_day(d_idx):
            continue
        visit_pm_count = sum(
            x[s, d_idx, a] for s in staff_ids for a in VISIT_PM_ASSIGNMENTS
        ) + _late_vpm_sum(d_idx, staff_ids)  # 遅番＋午後訪問
        if use_slack:
            model.add(visit_pm_count + slack_visit_pm[d_idx] >= min_visit_pm)
        else:
            model.add(visit_pm_count >= min_visit_pm)
        # 上限も設定: ちょうど指定人数
        model.add(visit_pm_count <= min_visit_pm)

    # 依頼文35: 「兼務者の最低人数（min_dual_assignment）」制約は削除。
    #   兼務（day_p3_visit_pm / visit_am_day_p4）はルール上可能なまま残すが、
    #   1日あたり最低N人という下限の縛りは課さない。

    # ==================================================================
    # 制約: 9時30分・11時・13時・14時で最低人数必須
    #   依頼文19: 在籍判定時刻を 9時→9時30分 / 15時→14時 に変更。
    # ② 看護師/PTを4名カウントから除外（nurse_pt判定は上で定義済み）
    # ==================================================================
    for d_idx in non_closed_days:
        count_9 = sum(
            x[s, d_idx, a] for s in non_nurse_pt_staff for a in PRESENT_AT_930
        )
        count_11 = sum(
            x[s, d_idx, a] for s in non_nurse_pt_staff for a in PRESENT_AT_11
        )
        # 早番は午前から事業所にいる（訪問には自動で出ない）
        _early_present_am = sum(x[s, d_idx, "early"] for s in non_nurse_pt_staff)
        count_9 = count_9 + _early_present_am
        count_11 = count_11 + _early_present_am
        count_13 = sum(
            x[s, d_idx, a] for s in non_nurse_pt_staff for a in PRESENT_AT_13
        )
        count_15 = sum(
            x[s, d_idx, a] for s in non_nurse_pt_staff for a in PRESENT_AT_14
        ) - _late_vpm_sum(d_idx, non_nurse_pt_staff)  # 遅番＋午後訪問は14時は外出中
        # 11時・13時の在籍下限は曜日ごとの介護人数から決める。
        #   デイ利用者がいない曜日は1名に緩和（浮いた人員は訪問等へ）。
        if d_idx in no_service_day_indices:
            # デイがない日は事業所の在籍下限を課さない（訪問1人で回す日がある）
            _m9 = _m11 = _m13 = _m15 = 0
        else:
            _mid = present_floor_by_day.get(d_idx, min_staff_at_11)
            _m9, _m11, _m13, _m15 = (
                min_staff_at_9, _mid, _mid, min_staff_at_15
            )
        if use_slack:
            model.add(count_9 + slack_staff_9[d_idx] >= _m9)
            model.add(count_11 + slack_staff_11[d_idx] >= _m11)
            model.add(count_13 + slack_staff_13[d_idx] >= _m13)
            model.add(count_15 + slack_staff_15[d_idx] >= _m15)
        else:
            model.add(count_9 >= _m9)
            model.add(count_11 >= _m11)
            model.add(count_13 >= _m13)
            model.add(count_15 >= _m15)

    # ==================================================================
    # 変更: 早番(early)・遅番(late) を毎営業日それぞれ1名以上、必須配置。
    #   人員不足で満たせない日はスラックで許容し、警告を出す（生成は継続）。
    #   ※ require_early_late=True（本番経路）でのみ有効。
    # ==================================================================
    if require_early_late:
        for d_idx in non_closed_days:
            early_count = sum(x[s, d_idx, "early"] for s in staff_ids)
            late_count = sum(x[s, d_idx, "late"] for s in staff_ids)
            # 2026-11-20 ユーザー依頼: デイがない日（日曜など）は早番・遅番を置かない
            #   （早番・遅番はデイの勤務帯。デイがない日は訪問だけで回す）。
            if d_idx in no_service_day_indices:
                model.add(early_count == 0)
                model.add(late_count == 0)
                continue
            # 上限: 設定人数ちょうど（超過させない）
            model.add(early_count <= min_early_staff)
            model.add(late_count <= min_late_staff)
            # 下限: 設定人数。満たせない分はスラックで許容（警告）。
            if use_slack:
                model.add(early_count + slack_early[d_idx] >= min_early_staff)
                model.add(late_count + slack_late[d_idx] >= min_late_staff)
            else:
                model.add(early_count >= min_early_staff)
                model.add(late_count >= min_late_staff)

    # 依頼文40-C「早番/遅番 連日回避」は廃止（依頼により設定ごと削除）。
    # 遅番の連日傾向は「遅番＝中介」(late_as_mid_mode) と「中介/外介 連日回避」で扱う。

    # ==================================================================
    # 追加ルール: 遅番(late) の連日回避 ＋ 介護スタッフ間の平等化
    #   ・late_consecutive_mode: 同一職員が遅番を連日（前日も遅番）入らないようにする。
    #       hard: 連続2日とも遅番を禁止（x[s,d]+x[s,d+1] <= 1）
    #       soft: 連日になった件数をペナルティ化（既定）。物理的に避けられない日は許容。
    #       off : 制約なし
    #   ・late_fairness_mode: 遅番に入れる介護スタッフ間で遅番日数の差(最大−最小)を最小化。
    #       看護師/PT は遅番=中介(late_as_mid)の対象外のため平等化プールから除外する。
    #       hard: 差を強ペナルティで最小化 / soft: ペナルティ化（既定） / off: なし
    # ==================================================================
    late_consecutive_mode = (late_consecutive_mode or "soft").lower()
    late_consec_penalties = []
    late_consec_trackers = []  # (staff_id, d_idx, viol_var)
    if late_consecutive_mode in ("soft", "hard"):
        for s in staff_ids:
            for d_idx in range(num_days - 1):
                if late_consecutive_mode == "hard":
                    model.add(x[s, d_idx, "late"] + x[s, d_idx + 1, "late"] <= 1)
                else:  # soft: v=1 のとき連日遅番（両日とも late）
                    v = model.new_bool_var(f"late_consec_s{s}_d{d_idx}")
                    model.add(x[s, d_idx, "late"] + x[s, d_idx + 1, "late"] - 1 <= v)
                    late_consec_penalties.append(v)
                    late_consec_trackers.append((s, d_idx, v))
    # 重み: 連日遅番1件を訪問平等化の最大改善より重く（num_days+1）×3。
    late_consec_weight = (num_days + 1) * 3 if late_consecutive_mode == "soft" else 0
    late_consec_penalty = (
        sum(late_consec_penalties) * late_consec_weight
        if late_consec_penalties else 0
    )

    # --- 早番(early) の連日回避（依頼文42・遅番と同方式で新規配線） ---
    #   依頼文40-Cで一度廃止された早番連日回避を、soft/hard/off トグルで再配線。
    #   soft: 連日（カレンダー連日かつ両日早番）件数をペナルティ化 / hard: 連続2日早番を禁止。
    early_consecutive_mode = (early_consecutive_mode or "soft").lower()
    early_consec_penalties = []
    early_consec_trackers = []  # (staff_id, d_idx, viol_var)
    if early_consecutive_mode in ("soft", "hard"):
        for s in staff_ids:
            for d_idx in range(num_days - 1):
                if early_consecutive_mode == "hard":
                    model.add(x[s, d_idx, "early"] + x[s, d_idx + 1, "early"] <= 1)
                else:  # soft: v=1 のとき連日早番（両日とも early）
                    v = model.new_bool_var(f"early_consec_s{s}_d{d_idx}")
                    model.add(x[s, d_idx, "early"] + x[s, d_idx + 1, "early"] - 1 <= v)
                    early_consec_penalties.append(v)
                    early_consec_trackers.append((s, d_idx, v))
    early_consec_weight = (num_days + 1) * 3 if early_consecutive_mode == "soft" else 0
    early_consec_penalty = (
        sum(early_consec_penalties) * early_consec_weight
        if early_consec_penalties else 0
    )

    # 早番/遅番/訪問 平等化ペナルティの重み係数。連日回避(×3)より優先させるため×4。
    #   実データ検証: これ以上上げても全配置を保った上での最小spreadは変わらず
    #   （＝残差は職員の勤務可能曜日・週回数による構造的な上限）、逆に週回数の下限(×5)を
    #   割り込ませないため4に留める（4<5）。SHIFT_FAIR_FACTOR で調査用に上書き可。
    _fair_factor = int(os.environ.get("SHIFT_FAIR_FACTOR", "4"))
    # --- 遅番日数の平等化（介護スタッフ間） ---
    late_fairness_mode = (late_fairness_mode or "soft").lower()
    late_fair_diff = 0
    late_fairness_penalty = 0
    # 平等化プール = 看護師/PT を除く介護職員のうち、構造的に遅番に入れる職員。
    #   （許可パターン・勤務時間帯で遅番が常に不可な職員を含めると差が見かけ上ふくらむ）
    late_capable_ids = []
    for s in staff_ids:
        if s in nurse_ids:
            continue
        if nurse_pt_qual_ids and nurse_pt_qual_ids.intersection(
            set(staff_by_id[s].get("qualification_ids", []))
        ):
            continue
        info = staff_by_id[s]
        if not _has_any_available_day(info):
            continue
        # 出勤可能日(whitelist)を登録した“スポット/希望日のみ”勤務者は、月数日しか
        # 出勤しないため遅番日数も構造的に少なく、平等化プールに入れると差(最大−最小)が
        # 見かけ上ふくらむ。訪問平等化と同様に対象から除外する。
        if info.get("workable_dates"):
            continue
        allow = _care_allowable_working_assignments(
            info, set((allowed_patterns or {}).get(s, ()) or ())
        )
        if "late" in allow:
            late_capable_ids.append(s)
    if late_fairness_mode in ("soft", "hard") and len(late_capable_ids) >= 2:
        late_day_count = {
            s: sum(x[s, d_idx, "late"] for d_idx in range(num_days))
            for s in late_capable_ids
        }
        max_late = model.new_int_var(0, num_days, "care_max_late")
        min_late = model.new_int_var(0, num_days, "care_min_late")
        for s in late_capable_ids:
            model.add(max_late >= late_day_count[s])
            model.add(min_late <= late_day_count[s])
        late_fair_diff = model.new_int_var(0, num_days, "care_late_fairness_diff")
        model.add(late_fair_diff == max_late - min_late)
        # hard: spread（最大−最小）≤ late_fairness_max を厳守（依頼文43）。
        #   soft/hard とも penalty で最小化しつつ、hard は上限を真のハード制約で課す。
        if late_fairness_mode == "hard":
            model.add(late_fair_diff <= late_fairness_max)
        # soft でも「回数の公平化」を徹底するため、連日回避(×3)より重い×4 とする。
        #   （遅番は必須ロールで“誰が入るか”の入替なので総出勤日数は増えず、重くしても
        #     人員増を招かない。週回数の下限×5 だけは崩さないよう×4 に留める。）
        late_fairness_weight = (
            (num_days + 1) * _fair_factor
        )
        late_fairness_penalty = late_fair_diff * late_fairness_weight

    # --- 早番日数の平等化（介護スタッフ間・依頼文43・遅番と同方式） ---
    early_fairness_mode = (early_fairness_mode or "soft").lower()
    early_fair_diff = 0
    early_fairness_penalty = 0
    # 平等化プール = 看護師/PT を除く介護職員のうち、構造的に早番に入れる職員。
    #   現状の早番回数の多寡では除外しない（依頼文43: 担当可能なら全員対象）。
    early_capable_ids = []
    for s in staff_ids:
        if s in nurse_ids:
            continue
        if nurse_pt_qual_ids and nurse_pt_qual_ids.intersection(
            set(staff_by_id[s].get("qualification_ids", []))
        ):
            continue
        info = staff_by_id[s]
        if not _has_any_available_day(info):
            continue
        # スポット/希望日のみ勤務者は構造的に出勤が少なく差がふくらむため除外（遅番平等化と同じ）。
        if info.get("workable_dates"):
            continue
        allow = _care_allowable_working_assignments(
            info, set((allowed_patterns or {}).get(s, ()) or ())
        )
        if "early" in allow:
            early_capable_ids.append(s)
    if early_fairness_mode in ("soft", "hard") and len(early_capable_ids) >= 2:
        early_day_count = {
            s: sum(x[s, d_idx, "early"] for d_idx in range(num_days))
            for s in early_capable_ids
        }
        max_early = model.new_int_var(0, num_days, "care_max_early")
        min_early = model.new_int_var(0, num_days, "care_min_early")
        for s in early_capable_ids:
            model.add(max_early >= early_day_count[s])
            model.add(min_early <= early_day_count[s])
        early_fair_diff = model.new_int_var(0, num_days, "care_early_fairness_diff")
        model.add(early_fair_diff == max_early - min_early)
        if early_fairness_mode == "hard":
            model.add(early_fair_diff <= early_fairness_max)
        # soft でも早番回数を徹底的に均すため連日回避(×3)より重い×4（遅番と同方針）。
        early_fairness_weight = (
            (num_days + 1) * _fair_factor
        )
        early_fairness_penalty = early_fair_diff * early_fairness_weight

    # ==================================================================
    # 依頼文41-(1): 遅番×オンコール禁止
    #   オンコール（電話当番）は出勤と独立した後処理で先に確定され、当番日が
    #   oncall_day_idx_by_staff[staff_id]={day_idx,…} として渡される。
    #   その「オンコール当番日」に同じ職員が遅番(late)に入らないようにする。
    #     hard: その日は late を絶対に割り当てない（x==0）
    #     soft: なるべく避ける（違反＝当番日に late に入った件数をペナルティ化）
    #     off : 制約なし
    #   ※モデル内は「遅番にした人をオンコールから外す」のではなく、先に決まった
    #     オンコール当番者を遅番にしない、という等価な向きで表現する。
    # ==================================================================
    late_oncall_mode = (late_oncall_mode or "off").lower()
    late_oncall_penalties = []
    late_oncall_trackers = []  # (staff_id, d_idx, viol_var)
    if late_oncall_mode in ("soft", "hard"):
        for s, day_set in oncall_day_idx_by_staff.items():
            if s not in staff_by_id:
                continue
            for d_idx in day_set:
                if late_oncall_mode == "hard":
                    model.add(x[s, d_idx, "late"] == 0)
                else:  # soft
                    v = x[s, d_idx, "late"]
                    late_oncall_penalties.append(v)
                    late_oncall_trackers.append((s, d_idx, v))
    if late_oncall_mode == "soft":
        late_oncall_weight = (num_days + 1) * 2
    else:
        late_oncall_weight = 0
    late_oncall_penalty = (
        sum(late_oncall_penalties) * late_oncall_weight
        if late_oncall_penalties else 0
    )

    # ==================================================================
    # 制約: その日の看護師の勤務時間が合計2時間(120分)以上なら看護師配置OK。
    #   依頼文18-A: 旧「9-16時に看護師/PT 1名以上」ルールを廃止し、より緩い
    #   「合計2時間以上」条件に統一。1名でも複数でも合計120分以上ならOK。
    #   合計2時間未満(0分含む)の日のみ「看護師配置不足」警告。
    #   各看護師の個別制約（休み希望・勤務不可曜日・出勤可能日・祝日NG等）は
    #   別制約で厳守済み。どうしても満たせない日はスラックで許容し報告する。
    # ==================================================================
    if nurse_ids:
        # ユーザー依頼（2026-09）:「大山さんが出られない日は池田さんを配置すればすむ。
        #   看護師不在はNG」。その日に物理的に出勤できる看護師が1人でもいる日は
        #   スラック（不在の許容）を閉じて必ず配置させる。スラックのままだと重みは
        #   高くても探索打ち切り時に不在の解が残ることがあるため、制約で押さえる。
        #   全員が休み希望・勤務不可曜日・出勤可能日外・祝日不可の日だけ不在を許す。
        _oncall_off_pairs = set()
        for _entry in oncall_forced_off:
            try:
                _sid, _diso = _entry
            except (ValueError, TypeError):
                continue
            _oncall_off_pairs.add((
                _sid,
                datetime.date.fromisoformat(_diso) if isinstance(_diso, str) else _diso,
            ))

        def _nurse_available(s, d_idx, dt):
            """その看護師をその日に出勤させられるか（ハード制約だけで判定）。"""
            info = staff_by_id[s]
            if d_idx in forced_work_by_staff.get(s, set()):
                return True
            if s in locked_staff_ids:
                # 固定職員は既存シフトを温存するので新たな配置枠としては数えない
                return False
            if (s, dt) in off_request_set:
                return False
            if (s, dt) in _oncall_off_pairs:
                return False
            _wl = info.get("workable_dates") or set()
            if _wl and dt.isoformat() not in _wl:
                return False
            _avail = set(info.get("available_days") or [])
            if _avail and dt.weekday() not in _avail:
                return False
            _req = set(info.get("required_days") or [])
            if (dt.weekday() in set(info.get("fixed_days_off") or [])
                    and dt.weekday() not in _req):
                return False
            if info.get("holiday_ng") and jpholiday.is_holiday(dt):
                return False
            return True

        for d_idx in non_closed_days:
            # デイ非営業日（訪問のみ・無サービス日）は看護師の配置を要求しない
            #   （ユーザー依頼: 看護師はデイ営業日のみ出勤でよい）。警告も出さない。
            if d_idx in no_service_day_indices:
                continue
            dt = all_dates[d_idx]
            nurse_minutes = sum(
                x[s, d_idx, a] * ASSIGNMENT_MINUTES.get(a, 0)
                for s in nurse_ids for a in CARE_WORKING_ASSIGNMENTS
            )
            _can_place = any(_nurse_available(s, d_idx, dt) for s in nurse_ids)
            if use_slack and not (nurse_hard and _can_place):
                # slack_nurse=1 で 120分ぶんを充足扱いにする（=その日は警告）
                model.add(nurse_minutes + slack_nurse[d_idx] * 120 >= 120)
            else:
                model.add(nurse_minutes >= 120)

    # 依頼文35: 「相談員ローテーション（最低2名出勤・最低2名フルタイム）」の制約は削除。
    #   相談員の制御は下記 desk役1名ハード＋介護業務参加モード（依頼文32）に一本化。

    # ==================================================================
    # 相談員 desk役1名ハード ＋ 介護業務参加モード（依頼文27→30→32）
    #   全モード共通: 各開所日に desk席(終日相談=day_pattern1/2)の相談員を
    #     ちょうど1名確保（下限1ハード／上限1は後処理 _assign_care_roles が
    #     working_counselors から1名選ぶことで担保）。相談員未配置を防ぐ。
    #     ※物理的に相談員を置けない日は use_slack 時に desk_short で吸収し
    #       infeasible にしない（解読み取り後に「相談員 未配置」警告）。
    #   モード（counselor_care_mode・設定でソフト/ハード/オフ）:
    #     hard: 相談員は介護業務（COUNSELOR_CARE_DUTY_ASSIGNMENTS＋desk席超過）に
    #           入れない。＝「働く相談員は1日1名(=desk)」のハード制約。
    #     soft: 介護業務への参加を許可しつつ「desk役1名を超える相談員の勤務」を
    #           強ペナルティで最小化。他で埋まる枠には入れず、不足日にのみ入る。
    #     off : 制限なし（依頼文30の挙動＝相談員も通常の介護要員）。
    #   ※依頼文31（相談員ハード化）は本モードの hard に統合。
    # ==================================================================
    counselor_care_mode = (counselor_care_mode or "off").lower()
    desk_short_penalties = []
    counselor_soft_penalties = []
    if counselor_staff_ids:
        for d_idx in non_closed_days:
            if d_idx in no_service_day_indices:
                # デイ利用者がいない曜日は相談員のdesk役を required にしない
                #   （ユーザー依頼 2026-08:「デイ以外の曜日は介護2人でいい」）。
                continue
            # desk席(終日相談を載せられる day_pattern1/2)に入る相談員の人数
            desk_seat_count = sum(
                x[s, d_idx, a]
                for s in counselor_staff_ids
                for a in _COUNSELOR_DESK_SEAT_PATTERNS
                if a in CARE_WORKING_ASSIGNMENTS
            )
            # 下限1（desk役を必ず1名）。use_slack時のみ未達を許容（warningで表面化）。
            if use_slack:
                desk_short = model.new_bool_var(f"counselor_desk_short_d{d_idx}")
                model.add(desk_seat_count + desk_short >= 1)
                desk_short_penalties.append(desk_short)
            else:
                model.add(desk_seat_count >= 1)

            # その日に勤務(off以外)する相談員の人数
            working_counselors = sum(
                x[s, d_idx, a]
                for s in counselor_staff_ids
                for a in CARE_WORKING_ASSIGNMENTS
            )
            if counselor_care_mode == "hard":
                # ハード: 働く相談員は1名（=desk）のみ。介護業務に一切入れない。
                model.add(working_counselors <= 1)
            elif counselor_care_mode == "soft":
                # ソフト: desk役1名を超える相談員の勤務（=介護参加）を最小化。
                extra = model.new_int_var(
                    0, len(counselor_staff_ids), f"counselor_care_extra_d{d_idx}"
                )
                model.add(extra >= working_counselors - 1)
                counselor_soft_penalties.append(extra)
            # off: 追加制約なし（依頼文30の挙動）。

    # ==================================================================
    # 制約: 配置ルール（PlacementRule テーブルから動的生成）
    # ==================================================================
    placement_soft_penalties = []
    placement_soft_trackers = []
    _add_placement_rules(
        model, x, staff_ids, staff_by_id, placement_rules,
        non_closed_days, all_dates, closed_day_indices,
        use_slack, placement_soft_penalties, placement_soft_trackers,
        no_service_day_indices=no_service_day_indices,
        late_vpm=late_vpm,
    )

    # ==================================================================
    # ソフト目標: お風呂当番の「配置可能人数」を確保（依頼文30）
    #   ソルバーは総出勤日数を最小化するため、放置すると最低人数しか配置せず、
    #   出勤可能な入浴介助可スタッフ（特に土日）が休みに回り、お風呂当番の
    #   「配置可能2名（必要3）」のような過少を招いていた（依頼文30で確定）。
    #   各開所日で「中2外1=3名」を組めるだけの入浴可フロア職員の出勤を促す。
    #   供給 = 入浴介助可かつ看護/リハ以外がフロア(_BATH_FLOOR_PATTERNS)に入る人数。
    #   目標 = 3 + 1（desk相談員に1名取られても3名残る予備）。
    #   重みは総出勤日数最小化(headcount_weight=num_days+1)を上回り、人員不足slackは
    #   下回る並びにする（不足解消を優先しつつ、ハード人員確保を侵さない）。
    #   ソフト＝出勤可能人員が物理的に足りない日は未達のまま（infeasibleにしない）。
    # ==================================================================
    bath_eligible_ids = [
        s for s in staff_ids
        if staff_by_id[s].get("can_bath_assist") and s not in nurse_ids
    ]
    bath_floor_codes = [
        a for a in ("day_pattern1", "day_pattern2", "early", "late")
        if a in CARE_WORKING_ASSIGNMENTS
    ]
    # 依頼文40-A: 供給目標は設定の中介助/外介助最低人数から算出（0=供給目標なし）。
    bath_target = bath_supply_target
    bath_short_penalties = []
    if bath_target > 0 and bath_eligible_ids and bath_floor_codes:
        for d_idx in non_closed_days:
            supply = sum(
                x[s, d_idx, a] for s in bath_eligible_ids for a in bath_floor_codes
            )
            short = model.new_int_var(0, bath_target, f"bath_short_d{d_idx}")
            model.add(short >= bath_target - supply)
            bath_short_penalties.append(short)
    bath_short_weight = (num_days + 1) * 3
    bath_short_penalty = (
        sum(bath_short_penalties) * bath_short_weight if bath_short_penalties else 0
    )

    # --- 相談員 desk役未配置ペナルティ（依頼文32・use_slack時のみ存在）---
    #   人員不足slackと同オーダーの高重みで、desk役は可能な限り必ず確保する。
    desk_short_weight = (num_days + 1) * len(staff_ids) + 1
    desk_short_penalty = (
        sum(desk_short_penalties) * desk_short_weight if desk_short_penalties else 0
    )

    # --- 相談員の介護業務参加ペナルティ（依頼文32・ソフトモードのみ）---
    #   相談員が介護に1日入る＝総出勤日数 +headcount_weight に本ペナルティが上乗せ。
    #   重みは「相談員でお風呂不足(bath_short)を埋めるのは依然得」になる上限ぎりぎり
    #   ＝ bath_short_weight − headcount_weight − 1 に設定（＝最強の最小化）。
    #   これにより、他スタッフで埋まる枠には相談員を入れず（非相談員が常に優先）、
    #   お風呂など不足してどうしても埋まらない枠に限って相談員が入る。
    #   人員不足slack(巨大)は常に上回るので、ハード人員の穴は相談員でも必ず埋める。
    #   （headcount_weight=num_days+1 はこの時点で未定義のため num_days で直接表現）
    counselor_soft_weight = max(1, bath_short_weight - (num_days + 1) - 1)
    counselor_soft_penalty = (
        sum(counselor_soft_penalties) * counselor_soft_weight
        if counselor_soft_penalties else 0
    )

    # ==================================================================
    # 目的関数
    # ==================================================================

    # --- ソフト制約: 公平性 (min-max 勤務日数) ---
    work_count = {}
    for s in staff_ids:
        work_count[s] = sum(
            x[s, d_idx, a]
            for d_idx in range(num_days)
            for a in CARE_WORKING_ASSIGNMENTS
        )

    max_work = model.new_int_var(0, num_days, "care_max_work")
    min_work = model.new_int_var(0, num_days, "care_min_work")
    for s in staff_ids:
        model.add(max_work >= work_count[s])
        model.add(min_work <= work_count[s])

    fairness_diff = model.new_int_var(0, num_days, "care_fairness_diff")
    model.add(fairness_diff == max_work - min_work)

    # --- ソフト制約: 公休日数（月の休み日数を職員ごとに指定・ちょうど==N） ---
    #   公休＝勤務以外の全日（事業所休業日・希望休・固定休・休養日）。
    #   off日数 = num_days - work_count[s]。目標 = public_holiday_count（0=指定なし）。
    #   ＝ work_count[s] を (num_days - 目標) に合わせる。過不足はソフトに最小化し、
    #   人員不足等で満たせない月は警告のみ（無解化しない）。固定職員は対象外。
    public_holiday_penalties = []
    public_holiday_trackers = []  # (staff_id, set_off, min_off, warn)
    # 1日の配置人数の枠が足りない月は、誰かが必ず目標未達になる。
    #   ユーザー依頼（2026-08）:「菊地さん正社員なのに出勤日数足りないと困る」
    #   → 常勤・正社員の不足を強く優先して埋める（パートより重い重み）。
    _FULLTIME_EMPLOYMENT = ("常勤", "正社員", "時短正社員", "管理者")
    for s in free_staff_ids:
        set_off = int(staff_by_id[s].get("public_holiday_count", 0) or 0)
        if set_off <= 0:
            continue
        # 休み希望・固定休で必ず休みになる日数が設定より多い月は、そちらを実効目標に
        #   する（届かない目標に引っ張られて他の職員の配置が歪むのを防ぐ）。
        min_off = int(staff_by_id[s].get("public_holiday_min_off", 0) or 0)
        target_off = max(set_off, min_off)
        target_work = num_days - target_off
        if target_work < 0:
            target_work = 0
        over = model.new_int_var(0, num_days, f"ph_over_s{s}")   # 働きすぎ＝公休不足
        under = model.new_int_var(0, num_days, f"ph_under_s{s}")  # 働かなすぎ＝公休過多
        model.add(work_count[s] - target_work == over - under)
        _emp = str(staff_by_id[s].get("employment_type", "") or "")
        _mult = 3 if _emp in _FULLTIME_EMPLOYMENT else 1
        public_holiday_penalties.append(over * _mult)
        public_holiday_penalties.append(under * _mult)
        public_holiday_trackers.append((
            s, set_off, min_off,
            bool(staff_by_id[s].get("public_holiday_warn", True)),
        ))
    # 重み: 週下限と同等(num_days+1)*5。人員確保スラックより十分小さく、
    #   総出勤日数最小化(headcount)は上回るので目標日数へ寄せられる。
    public_holiday_weight = (num_days + 1) * 5
    public_holiday_penalty = (
        sum(public_holiday_penalties) * public_holiday_weight
        if public_holiday_penalties else 0
    )

    # ==================================================================
    # 応援職員（backup_only）: 人手が本当に足りないときだけ入れる。
    #   ユーザー依頼 2026-08:「ヘルパーステーションヘルプは人数が本当に
    #   足りないときに入れます。公休を多くしているのに応援を入れるのはおかしい」。
    #   → 出勤1日ごとに重いペナルティ。公休のズレより高くし、
    #     人員確保のスラック（配置不足）よりは低くする＝どうしても足りない日だけ入る。
    # ==================================================================
    backup_ids = [
        s_id for s_id in staff_ids
        if staff_by_id[s_id].get("backup_only")
    ]
    backup_work_terms = [
        (1 - x[s_id, d_idx, "off"])
        for s_id in backup_ids for d_idx in range(num_days)
    ]
    backup_penalty = 0        # 重みは目的関数の直前で決める
    # 応援（ステーションの人・カイテク）は早番・遅番に入れない（2026-12-06 ユーザー依頼
    #   「ヘルパーステーションの人たちは早番と遅番はできません」「カイテクはデイのヘルプだけ」）
    for s_id in backup_ids:
        if s_id in locked_staff_ids:
            continue
        for d_idx in range(num_days):
            model.add(x[s_id, d_idx, "early"] == 0)
            model.add(x[s_id, d_idx, "late"] == 0)

    # ==================================================================
    # 依頼文41-(2): 訪問回数（日数）の平等化
    #   訪問可(can_visit)の全職員間で、訪問日数（VISIT_ASSIGNMENTS のいずれかに
    #   入った日数）の差（最大−最小）を最小化する。完全一致は不可能なため soft。
    #     soft: 差をペナルティで最小化（既定）
    #     hard: 差を強ペナルティで最小化（事実上ほぼ揃える。infeasible にはしない）
    #     off : 制約なし
    #   ※純粋訪問(visit_am/visit_pm)は別制約で全日禁止のため、実質は兼務2種
    #     (day_p3_visit_pm / visit_am_day_p4) の日数を数える。加えて、訪問営業日の
    #     早番(early)は「AM訪問＋PMデイ」で実際に訪問へ出るため、その日数も算入する
    #     （ユーザー確認済み・2026-07。除外していた頃は早番の多い職員の訪問日数が
    #     0に見え、差(最大−最小)が実態より大きく出ていた）。
    # ==================================================================
    visit_fairness_mode = (visit_fairness_mode or "soft").lower()
    visit_fair_diff = 0
    visit_fairness_penalty = 0

    # 平等化の対象は「訪問可(can_visit)かつ、実際に訪問日へ出勤しうる職員」。
    #   勤務可能曜日（fixed_days_off を除く）が訪問営業日(visit_day_indices)の曜日と
    #   1つも重ならない職員は、構造的に訪問へ入れない（例: 土日のみ勤務可だが訪問は
    #   月火木金）。こうした職員を含めると訪問日数が必ず0に固定され、差(最大−最小)が
    #   見かけ上ふくらむため、平等化の対象から除外する（依頼文41の意図＝実際に訪問する
    #   スタッフ間の平等化）。
    _visit_op_weekdays = {all_dates[di].weekday() for di in visit_day_indices}
    visit_capable_ids = []
    for s in staff_ids:
        info = staff_by_id[s]
        if not info.get("can_visit"):
            continue
        # 出勤可能日(whitelist)を登録した“スポット/希望日のみ”勤務者は除外（数日しか
        # 出勤せず訪問日数も少なく、差が見かけ上ふくらむため）。
        if info.get("workable_dates"):
            continue
        eff_weekdays = (set(info.get("available_days", []))
                        - set(info.get("fixed_days_off", []) or []))
        if eff_weekdays & _visit_op_weekdays:
            visit_capable_ids.append(s)
    if visit_fairness_mode in ("soft", "hard") and len(visit_capable_ids) >= 2:
        visit_count = {}
        for s in visit_capable_ids:
            visit_count[s] = sum(
                x[s, d_idx, a]
                for d_idx in range(num_days)
                for a in VISIT_ASSIGNMENTS
            ) + sum(late_vpm[s, d_idx] for d_idx in range(num_days) if (s, d_idx) in late_vpm)
        max_visit = model.new_int_var(0, num_days, "care_max_visit")
        min_visit = model.new_int_var(0, num_days, "care_min_visit")
        for s in visit_capable_ids:
            model.add(max_visit >= visit_count[s])
            model.add(min_visit <= visit_count[s])
        visit_fair_diff = model.new_int_var(0, num_days, "care_visit_fairness_diff")
        model.add(visit_fair_diff == max_visit - min_visit)
        # hard: 早番/遅番と同様に spread（最大−最小）≤ visit_fairness_max を真の
        #   ハード制約で課す（従来は重み2倍だけで上限が無く“徹底”できていなかった）。
        if visit_fairness_mode == "hard":
            model.add(visit_fair_diff <= visit_fairness_max)
        # soft でも訪問回数を徹底的に均すため×4（早番/遅番と同方針。訪問兼務は
        #   “誰が入るか”の入替なので総出勤日数は増えない）。
        visit_fairness_weight = (num_days + 1) * _fair_factor
        visit_fairness_penalty = visit_fair_diff * visit_fairness_weight

    # 総出勤日数（最小化対象）
    total_working_days = sum(work_count[s] for s in staff_ids)
    # 週勤務回数の下限ペナルティ（依頼文27: 週N回を厳守する）。
    #   従来は重み1で、総出勤日数の最小化(重み num_days+1)に容易に負けて
    #   「週3回の人が月1回」になっていた。下限を破るコストを総出勤日数削減の
    #   利得より十分大きく(=5倍)して、設定値を実質的に厳守する。
    #   ※ 休み希望等との衝突で物理的に満たせない週もあるため、ハード制約には
    #     せずソフト（高ペナルティ）に留め、無解化を防ぐ。
    soft_pw_weight = (num_days + 1) * 5
    total_min_pw_penalty = (
        sum(min_pw_penalties) * soft_pw_weight if min_pw_penalties else 0
    )
    day2_count = sum(
        x[s, d_idx, "day_pattern2"]
        for s in staff_ids
        for d_idx in range(num_days)
    )
    # min==maxの固定日数制約は最高ペナルティ（通常の10倍）
    hard_pw_weight = (num_days + 1) * 10
    total_min_pw_hard_penalty = (
        sum(min_pw_hard_penalties) * hard_pw_weight if min_pw_hard_penalties else 0
    )

    # 男性午前制約は PlacementRule に統一（solver直接実装を廃止）
    gender_penalty = 0

    # --- 電話当番ローテーション ---
    phone = {}
    phone_fairness = 0

    # オンコール（電話当番）は出勤と独立した後処理 assign_oncall() で割り当てるため、
    # モデル内のローテーションは常に無効化する（is_phone_duty は常に False）。
    phone_eligible = []

    if phone_eligible:
        for s in phone_eligible:
            for d_idx in range(num_days):
                phone[s, d_idx] = model.new_bool_var(f"phone_s{s}_d{d_idx}")

        for d_idx in range(num_days):
            if d_idx in closed_day_indices:
                for s in phone_eligible:
                    model.add(phone[s, d_idx] == 0)
            else:
                model.add_exactly_one(phone[s, d_idx] for s in phone_eligible)

        # 電話当番は全日勤務（半日パターン除外）で事業所にいる日のみ
        phone_eligible_assignments = {"day_pattern1", "day_pattern2"}
        for s in phone_eligible:
            for d_idx in range(num_days):
                is_at_office_fullday = sum(x[s, d_idx, a] for a in phone_eligible_assignments)
                model.add(phone[s, d_idx] <= is_at_office_fullday)

        # 連続当番制限
        if phone_duty_max_consecutive > 0:
            window = phone_duty_max_consecutive + 1
            for s in phone_eligible:
                for start in range(num_days - window + 1):
                    model.add(sum(phone[s, start + k] for k in range(window)) <= phone_duty_max_consecutive)

        # 電話当番の公平性
        phone_counts = {s: sum(phone[s, d] for d in range(num_days)) for s in phone_eligible}
        max_phone = model.new_int_var(0, num_days, "max_phone")
        min_phone = model.new_int_var(0, num_days, "min_phone")
        for s in phone_eligible:
            model.add(max_phone >= phone_counts[s])
            model.add(min_phone <= phone_counts[s])
        phone_fair_var = model.new_int_var(0, num_days, "phone_fairness")
        model.add(phone_fair_var == max_phone - min_phone)
        phone_fairness = phone_fair_var

    # --- 配置ルールのソフトペナルティ合計 ---
    placement_penalty_total = sum(placement_soft_penalties) if placement_soft_penalties else 0

    # 重み: 出勤1日削減(num_days+1) > 公平性の最大改善(num_days) を保証
    headcount_weight = num_days + 1
    # 遅番＋午後訪問・終日訪問は「ほかで訪問を分けて埋められない日」だけ使う
    #   （ユーザー依頼 2026-10:「午前午後で訪問分けられない時使う」）。
    #   出勤日数・平等化などのソフト条件より重く、人員不足1件(slack_weight)よりは軽くする。
    #   → 兼務2人で午前/午後を分けられる日はそちら、分けられない日だけ使う。
    #   遅番＋午後訪問（午前は事業所にいる）を終日訪問より優先する。
    _fallback_unit = (num_days + 1) * max(1, len(staff_ids))
    fallback_visit_penalty = (
        sum(late_vpm.values()) * (_fallback_unit // 2) if late_vpm else 0
    ) + sum(
        x[s, d_idx, "visit_full"] for s in staff_ids for d_idx in range(num_days)
    ) * _fallback_unit

    # ハウスの訪問（カイポケ予定）の担当とホール2人（2026-12-06 ユーザー依頼）。
    #   日曜・日曜扱いの日（通し1人の日）と休業日は対象外。デイが無い日はホールを見ない。
    _hv_skip = set(closed_day_indices) | {
        d_idx for d_idx, dt in enumerate(all_dates)
        if dt.weekday() == 6 or dt in (sunday_like_set or ())
    }
    hv_miss, hv_hall_short, hv_y = _add_house_visit_terms(
        model, x, staff_ids, staff_by_id, all_dates, house_visits or [],
        _hv_skip, nurse_pt_ids, no_hall_day_indices=set(no_service_day_indices),
    )
    # 週の上限時間（休憩を除く。0=指定なし）— 2026-12-06 依頼「郡さんは週20時間以内」
    weekly_hour_over = {}
    for s_id in free_staff_ids:
        limit_h = int(staff_by_id[s_id].get("max_hours_per_week", 0) or 0)
        if limit_h <= 0:
            continue
        for w_idx, week_indices in enumerate(_get_week_ranges(all_dates)):
            terms = []
            for d_idx in week_indices:
                for a, mins in _WORK_MINUTES.items():
                    if (s_id, d_idx, a) in x:
                        terms.append(x[s_id, d_idx, a] * mins)
            if not terms:
                continue
            over = model.new_int_var(0, 7 * 24 * 60, f"wk_hours_over_s{s_id}_w{w_idx}")
            model.add(sum(terms) - limit_h * 60 <= over)
            weekly_hour_over[s_id, w_idx] = (over, limit_h, week_indices)

    _hv_unit = (num_days + 1) * max(1, len(staff_ids)) * 50
    house_visit_penalty = (
        sum(hv_miss.values()) * _hv_unit * 20 if hv_miss else 0
    ) + (
        # 1時間こえるごとに訪問の担当なし1件と同じくらい重く（分単位なので÷60）
        sum(v[0] for v in weekly_hour_over.values()) * (_hv_unit * 20 // 60 + 1)
        if weekly_hour_over else 0
    ) + (sum(hv_hall_short.values()) * _hv_unit * hall_weight_mult if hv_hall_short else 0)

    if use_slack:
        # 早番/遅番の未配置スラックは別枠（other_slack には含めない）。
        #   依頼: 「早番・遅番の配置は絶対」。他のどの不足よりも優先して必ず埋める。
        all_slack_terms = []
        el_slack_terms = []
        no_ds_over_heavy_terms = []
        visit_slack_terms = []
        nurse_slack_terms = []
        for d in range(num_days):
            all_slack_terms.extend([slack_day_am[d], slack_day_pm[d]])
            # デイ上限の超過（訪問・早番・遅番を置くために膨らんだ分）
            all_slack_terms.extend([slack_day_am_over[d], slack_day_pm_over[d]])
            # 訪問スラックは別枠（下で早番/遅番の次に高い重みを付ける）
            visit_slack_terms.extend([slack_visit_am[d], slack_visit_pm[d]])
            all_slack_terms.extend([slack_staff_9[d], slack_staff_11[d], slack_staff_13[d], slack_staff_15[d]])
            if require_early_late:
                el_slack_terms.extend([slack_early[d], slack_late[d]])
            # 看護師配置はデイ営業日の必須枠として最優先で埋める（一般スラックと別枠）
            if nurse_ids and d in slack_nurse:
                nurse_slack_terms.append(slack_nurse[d])
            # 非デイ曜日の人数(原則ちょうどN名)の過不足
            if d in slack_no_ds_over:
                all_slack_terms.extend([slack_no_ds_over[d], slack_no_ds_short[d]])
                # 2026-11-20 ユーザー依頼:「日曜はデイがない。訪問1人でいい」。
                #   デイがない日の人数オーバーは一般の不足より重く避ける
                #   （オンコール担当の出勤・出勤可能日などで増える分だけ許す）。
                if d in no_service_day_indices:
                    no_ds_over_heavy_terms.append(slack_no_ds_over[d])
        max_slack_terms_per_day = (
            8
            + 2
            + 2   # デイ午前/午後の上限超過
        )
        total_slack = model.new_int_var(
            0,
            len(staff_ids) * num_days * max_slack_terms_per_day,
            "care_total_slack",
        )
        model.add(total_slack == sum(all_slack_terms))
        slack_weight = (num_days + 1) * len(staff_ids) + 1
        # 早番/遅番スラックの重み: 他の不足スラックの最大合計を厳密に上回るよう設定し、
        #   「1枠でも早番/遅番が埋まらないこと」が他のあらゆる不足より高コストになるようにする
        #   （＝物理的に可能な限り必ず配置。どうしても不可能な日のみ未配置を許容＝無解化は防ぐ）。
        max_other_slack = len(staff_ids) * num_days * max_slack_terms_per_day
        # 他不足スラックの最大合計(=slack_weight*max_other_slack)を確実に上回る重み。
        # headcount等の小さな項の余地も飲み込めるよう2倍マージンを取る。
        el_slack_weight = 2 * slack_weight * (max_other_slack + 1)
        early_late_slack_penalty = (
            sum(el_slack_terms) * el_slack_weight if el_slack_terms else 0
        )
        # 訪問(訪問日ちょうど指定人数)を「早番/遅番の次」の最優先で埋める。
        #   依頼: 早番/遅番/相談員の役割に関係なく、訪問可の職員を訪問へ割り当てる。
        #   訪問可職員はデイ/相談/早遅番に取られがちで、一般スラックと同重みだと訪問=0が
        #   居座る。訪問スラック1件が他の全（early/late以外の）不足スラック合計を上回る重み
        #   （el_slack_weight の半分）にし、訪問をデイ・相談等より優先して確保する。
        visit_slack_weight = slack_weight * (max_other_slack + 1)
        visit_slack_penalty = (
            sum(visit_slack_terms) * visit_slack_weight if visit_slack_terms else 0
        )
        # 看護師配置（デイ営業日は看護師の勤務合計2時間以上）を高優先で埋める。
        #   ユーザー依頼（2026-08）:「看護師配置はデイサービス時は必須」。
        nurse_slack_penalty = (
            sum(nurse_slack_terms) * visit_slack_weight if nurse_slack_terms else 0
        )
        # 必須出勤曜日を満たせなかった件数（一般の不足より重く扱う）
        required_day_penalty = (
            sum(required_day_miss.values()) * visit_slack_weight
            if required_day_miss else 0
        )
        # オンコール担当を出勤にできなかった件数（一般の不足より重く扱う）
        oncall_work_penalty = (
            sum(oncall_work_miss.values()) * visit_slack_weight
            if oncall_work_miss else 0
        )
        # 応援職員のペナルティ: ほかのソフト条件より重く、人員確保のスラックよりは軽い。
        #   → どうしても人が足りない日だけ入る（ユーザー依頼 2026-08）。
        _backup_weight = max(1, slack_weight // 2)
        # 公休を重くしたので、応援はそれより重くする（公休を守るために応援を呼ばない）
        if public_holiday_penalties and public_holiday_strict:
            _backup_weight = max(_backup_weight, visit_slack_weight // 2 + 1)
        backup_penalty = (
            sum(backup_work_terms) * _backup_weight if backup_work_terms else 0
        )
        # デイがない日の人数オーバー: 一般の不足スラック合計より重く、
        #   訪問・オンコール出勤・必須出勤（visit_slack_weight）よりは軽い。
        no_ds_over_penalty = (
            sum(no_ds_over_heavy_terms) * (visit_slack_weight // 2)
            if no_ds_over_heavy_terms else 0
        )
        # 公休は守る（2026-12-06 ユーザー依頼「公休は守って」）。
        #   早番・遅番・訪問枠の次に重く、ハウスの訪問の担当・ホールの人数・一般の不足より重い。
        if public_holiday_penalties and public_holiday_strict:
            public_holiday_penalty = (
                sum(public_holiday_penalties) * max(public_holiday_weight,
                                                    visit_slack_weight // 2)
            )
        model.minimize(
            no_ds_over_penalty
            + early_late_slack_penalty
            + visit_slack_penalty
            + nurse_slack_penalty
            + required_day_penalty
            + oncall_work_penalty
            + total_slack * slack_weight
            + total_working_days * headcount_weight
            + bath_short_penalty + desk_short_penalty + counselor_soft_penalty
            + fairness_diff + total_min_pw_penalty + total_min_pw_hard_penalty
            + gender_penalty + phone_fairness + placement_penalty_total
            + day2_count
            + late_oncall_penalty + visit_fairness_penalty
            + late_consec_penalty + late_fairness_penalty
            + early_consec_penalty + early_fairness_penalty
            + public_holiday_penalty
            + backup_penalty
            + fallback_visit_penalty
            + house_visit_penalty
        )
    else:
        # スラック無しの段階でも応援は最後に回す（ハード制約は必ず満たされる）
        backup_penalty = (
            sum(backup_work_terms) * ((num_days + 1) * max(1, len(staff_ids)) * 5)
            if backup_work_terms else 0
        )
        model.minimize(
            total_working_days * headcount_weight
            + bath_short_penalty + desk_short_penalty + counselor_soft_penalty
            + fairness_diff + total_min_pw_penalty + total_min_pw_hard_penalty
            + gender_penalty + phone_fairness + placement_penalty_total
            + day2_count
            + late_oncall_penalty + visit_fairness_penalty
            + late_consec_penalty + late_fairness_penalty
            + early_consec_penalty + early_fairness_penalty
            + public_holiday_penalty
            + backup_penalty
            + fallback_visit_penalty
            + house_visit_penalty
        )

    # ==================================================================
    # ソルバー実行
    # ==================================================================
    # 今の表（手で直した内容）を出発点にして探す（2026-12-06）。
    #   よい組み合わせを手で作ったあとに自動作成しても、そこから崩れにくくする。
    if hint_assignments:
        for s_id in staff_ids:
            day_map = hint_assignments.get(s_id) or hint_assignments.get(str(s_id))
            if not day_map:
                continue
            for d_idx, dt in enumerate(all_dates):
                want = day_map.get(dt.isoformat(), "off")
                if want not in CARE_ASSIGNMENTS:
                    continue
                for a in CARE_ASSIGNMENTS:
                    model.add_hint(x[s_id, d_idx, a], 1 if a == want else 0)

    solver = cp_model.CpSolver()
    # 依頼文30: 本番(Render)の弱いCPU＋gunicornタイムアウトでワーカーが落ちないよう、
    # 探索時間を短縮（45→25秒）。num_workers=8 で並列探索し短時間でも解の質を確保。
    solver.parameters.max_time_in_seconds = float(os.environ.get("SHIFT_SOLVER_MAX_SEC", "25"))
    solver.parameters.num_workers = 8
    solver.parameters.random_seed = 0

    status = solver.solve(model)
    if os.environ.get("SHIFT_SOLVER_DEBUG"):
        print(f"[solver] status={solver.status_name(status)} "
              f"obj={solver.objective_value} best_bound={solver.best_objective_bound} "
              f"time={solver.wall_time:.1f}s", flush=True)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, None

    # ==================================================================
    # 解の読み取り
    # ==================================================================
    shifts_data = []
    warnings_data = []

    for d_idx, dt in enumerate(all_dates):
        date_str = dt.strftime("%Y-%m-%d")
        for s in staff_ids:
            for a in CARE_ASSIGNMENTS:
                if solver.value(x[s, d_idx, a]) == 1:
                    if a != "off":
                        item = {
                            "date": date_str,
                            "staff_id": s,
                            "assignment": a,
                            "is_phone_duty": bool(phone_eligible and (s, d_idx) in phone and solver.value(phone[s, d_idx])),
                        }
                        if (s, d_idx) in late_vpm and solver.value(late_vpm[s, d_idx]):
                            item["visit_slot"] = "pm"  # 遅番＋午後訪問
                        shifts_data.append(item)
                    break

    # ------------------------------------------------------------------
    # 相談員 未配置の警告（相談員1日1人ルールの下限＝ソフト扱い）
    #   各開所日(non_closed_days)で勤務に入る相談員が0人なら「相談員 未配置」警告。
    #   上限1人はハード制約で別途保証済み（下限は infeasible にしないため警告のみ）。
    #   既存の人員警告（デイ人数・入浴当番等）と同じ warnings_data 系統に追加する。
    # ------------------------------------------------------------------
    if counselor_staff_ids:
        for d_idx in non_closed_days:
            if d_idx in no_service_day_indices:
                # デイ利用者がいない曜日は相談員を要求しないため警告も出さない
                continue
            counselor_on = sum(
                solver.value(x[s, d_idx, a])
                for s in counselor_staff_ids
                for a in CARE_WORKING_ASSIGNMENTS
            )
            if counselor_on == 0:
                warnings_data.append({
                    "date": all_dates[d_idx].strftime("%Y-%m-%d"),
                    "warning_type": "counselor_unassigned",
                    "message": "相談員 未配置: この日は相談員を配置できませんでした",
                })

    # ------------------------------------------------------------------
    # 警告の生成
    # ------------------------------------------------------------------
    if use_slack:
        for d_idx, dt in enumerate(all_dates):
            date_str = dt.strftime("%Y-%m-%d")

            val = solver.value(slack_day_am[d_idx])
            if val > 0:
                warnings_data.append({
                    "date": date_str,
                    "warning_type": "understaffed_day_am",
                    "message": f"デイサービス午前: {val}名不足",
                })

            val = solver.value(slack_day_pm[d_idx])
            if val > 0:
                warnings_data.append({
                    "date": date_str,
                    "warning_type": "understaffed_day_pm",
                    "message": f"デイサービス午後: {val}名不足",
                })

            if require_early_late:
                _se = solver.value(slack_early[d_idx])
                if _se > 0:
                    warnings_data.append({
                        "date": date_str,
                        "warning_type": "early_unassigned",
                        "message": f"早番(7:30-16:30): {_se}名不足（早番未配置）",
                    })
                _sl = solver.value(slack_late[d_idx])
                if _sl > 0:
                    warnings_data.append({
                        "date": date_str,
                        "warning_type": "late_unassigned",
                        "message": f"遅番(9:30-18:30): {_sl}名不足（遅番未配置）",
                    })

            # 看護師配置不足（その日の看護師勤務が合計2時間未満）の警告
            #   デイ非営業日は看護師不要なので警告しない（ユーザー依頼）。
            if (nurse_ids and d_idx not in closed_day_indices
                    and d_idx not in no_service_day_indices and d_idx in slack_nurse):
                if solver.value(slack_nurse[d_idx]) > 0:
                    warnings_data.append({
                        "date": date_str,
                        "warning_type": "understaffed_nurse",
                        "message": "看護師配置不足: この日の看護師の勤務が合計2時間未満です"
                                   "（全看護師が休み希望・勤務不可曜日・出勤可能日外・祝日不可のいずれか）。",
                    })

            # 必ず出勤する曜日を満たせなかった日
            for (_sid, _di), _rm in required_day_miss.items():
                if _di == d_idx and solver.value(_rm) > 0:
                    warnings_data.append({
                        "date": date_str,
                        "warning_type": "required_day_unmet",
                        "message": (
                            f"{staff_by_id[_sid].get('name', _sid)}: "
                            "「必ず出勤する曜日」に設定されていますが出勤にできませんでした。"
                        ),
                    })

            # オンコール担当を出勤にできなかった日
            for (_sid, _di), _miss in oncall_work_miss.items():
                if _di == d_idx and solver.value(_miss) > 0:
                    warnings_data.append({
                        "date": date_str,
                        "warning_type": "oncall_staff_not_working",
                        "message": (
                            f"オンコール担当 {staff_by_id[_sid].get('name', _sid)}: "
                            "この日を出勤にできませんでした（電話は出勤者が持ち帰る設定）。"
                        ),
                    })

            # 曜日ごとの介護配置人数（頭数）の過不足
            if d_idx in slack_no_ds_over and d_idx not in closed_day_indices:
                _mn, _mx = care_headcount_by_day.get(d_idx, (None, None))
                _over = solver.value(slack_no_ds_over[d_idx])
                if _over > 0 and _mx is not None:
                    warnings_data.append({
                        "date": date_str,
                        "warning_type": "over_staffed_care",
                        "message": (
                            f"介護{_mx + _over}名（この曜日の上限{_mx}名／{_over}名超過）。"
                            "早番・遅番・訪問などの必須配置が上限に収まりませんでした。"
                        ),
                    })
                _short = solver.value(slack_no_ds_short[d_idx])
                if _short > 0 and _mn is not None:
                    warnings_data.append({
                        "date": date_str,
                        "warning_type": "understaffed_care",
                        "message": f"介護{_short}名不足（この曜日の最低{_mn}名）",
                    })

            # デイ午前/午後が上限を超えた日（必須配置を通すために膨らんだ）
            if d_idx not in closed_day_indices:
                _, _eff_max = day_service_by_day.get(d_idx, (None, max_day_service))
                for _key, _slack in (("午前", slack_day_am_over), ("午後", slack_day_pm_over)):
                    _over = solver.value(_slack[d_idx]) if d_idx in _slack else 0
                    if _over > 0 and _eff_max is not None:
                        warnings_data.append({
                            "date": date_str,
                            "warning_type": "over_staffed_day_service",
                            "message": (
                                f"デイサービス{_key}: {_eff_max + _over}名"
                                f"（上限{_eff_max}名／{_over}名超過）。"
                                "早番・遅番・訪問などの必須配置を優先しました。"
                            ),
                        })

            val = solver.value(slack_visit_am[d_idx])
            if val > 0:
                warnings_data.append({
                    "date": date_str,
                    "warning_type": "understaffed_visit_am",
                    "message": f"訪問介護午前: {val}名不足",
                })

            val = solver.value(slack_visit_pm[d_idx])
            if val > 0:
                warnings_data.append({
                    "date": date_str,
                    "warning_type": "understaffed_visit_pm",
                    "message": f"訪問介護午後: {val}名不足",
                })

            val = solver.value(slack_staff_9[d_idx])
            if val > 0:
                warnings_data.append({
                    "date": date_str,
                    "warning_type": "understaffed_at_9",
                    "message": f"9時30分在籍人数: {val}名不足",
                })

            val = solver.value(slack_staff_11[d_idx])
            if val > 0:
                warnings_data.append({
                    "date": date_str,
                    "warning_type": "understaffed_at_11",
                    "message": f"11時在籍人数: {val}名不足",
                })

            val = solver.value(slack_staff_13[d_idx])
            if val > 0:
                warnings_data.append({
                    "date": date_str,
                    "warning_type": "understaffed_at_13",
                    "message": f"13時在籍人数: {val}名不足",
                })

            val = solver.value(slack_staff_15[d_idx])
            if val > 0:
                warnings_data.append({
                    "date": date_str,
                    "warning_type": "understaffed_at_15",
                    "message": f"14時在籍人数: {val}名不足",
                })

    # ------------------------------------------------------------------
    # ソフト配置ルール違反の警告
    # ------------------------------------------------------------------
    for miss_var, rule_name, d_idx in placement_soft_trackers:
        if solver.value(miss_var):
            date_str = all_dates[d_idx].strftime("%Y-%m-%d")
            warnings_data.append({
                "date": date_str,
                "warning_type": "placement_rule_unmet",
                "message": f"配置ルール未達: {rule_name}",
            })

    # ------------------------------------------------------------------
    # 依頼文41-(1): 遅番×オンコール（soft時の違反件数を警告）
    # ------------------------------------------------------------------
    if late_oncall_trackers:
        lo_viol = sum(1 for (_s, _d, v) in late_oncall_trackers if solver.value(v))
        if lo_viol:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "late_oncall_violation",
                "message": f"遅番×オンコール（soft）: "
                           f"オンコール当番日に遅番が入った件数 {lo_viol}件",
            })

    # ------------------------------------------------------------------
    # 依頼文41-(2): 訪問回数の平等化（最大−最小の差を報告）
    # ------------------------------------------------------------------
    #   差が0＝完全に均等化できた（達成成功）ので警告は出さない。
    #   差が残った（>0）ときだけ、残差を情報として表示する。
    if visit_fairness_mode in ("soft", "hard") and not isinstance(visit_fair_diff, int):
        vdiff = solver.value(visit_fair_diff)
        if vdiff > 0:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "visit_fairness_info",
                "message": f"訪問回数の平等化（{visit_fairness_mode}）: "
                           f"訪問可職員間の訪問日数の差（最大−最小）={vdiff}日",
            })

    # ------------------------------------------------------------------
    # 遅番の連日回避（soft時の連日件数を警告）
    # ------------------------------------------------------------------
    if late_consec_trackers:
        lc_viol = sum(1 for (_s, _d, v) in late_consec_trackers if solver.value(v))
        if lc_viol:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "late_consecutive_violation",
                "message": f"遅番の連日回避（soft）: 同一職員が遅番に連日入った件数 {lc_viol}件",
            })

    # ------------------------------------------------------------------
    # 遅番日数の平等化（最大−最小の差を報告）
    # ------------------------------------------------------------------
    if late_fairness_mode in ("soft", "hard") and not isinstance(late_fair_diff, int):
        ldiff = solver.value(late_fair_diff)
        if ldiff > 0:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "late_fairness_info",
                "message": f"遅番日数の平等化（{late_fairness_mode}）: "
                           f"介護職員間の遅番日数の差（最大−最小）={ldiff}日",
            })

    # ------------------------------------------------------------------
    # 早番の連日回避（soft時の連日件数を警告・依頼文42）
    # ------------------------------------------------------------------
    if early_consec_trackers:
        ec_viol = sum(1 for (_s, _d, v) in early_consec_trackers if solver.value(v))
        if ec_viol:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "early_consecutive_violation",
                "message": f"早番の連日回避（soft）: 同一職員が早番に連日入った件数 {ec_viol}件",
            })

    # ------------------------------------------------------------------
    # 早番日数の平等化（最大−最小の差を報告・依頼文43）
    # ------------------------------------------------------------------
    if early_fairness_mode in ("soft", "hard") and not isinstance(early_fair_diff, int):
        ediff = solver.value(early_fair_diff)
        if ediff > 0:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "early_fairness_info",
                "message": f"早番日数の平等化（{early_fairness_mode}）: "
                           f"介護職員間の早番日数の差（最大−最小）={ediff}日",
            })

    # ------------------------------------------------------------------
    # 公休日数: 目標とずれた職員を警告（実公休＝num_days−実勤務日数）
    # ------------------------------------------------------------------
    for (s, set_off, min_off, _warn) in public_holiday_trackers:
        actual_work = sum(
            solver.value(x[s, d_idx, a])
            for d_idx in range(num_days)
            for a in CARE_WORKING_ASSIGNMENTS
        )
        actual_off = num_days - actual_work
        nm = staff_by_id[s].get("name", f"Staff_{s}")
        msg = public_holiday_warning(nm, set_off, min_off, actual_off, _warn)
        if msg:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "public_holiday_unmet",
                "message": msg,
            })

    # ------------------------------------------------------------------
    # ハウスの訪問の担当・ホールの人数（2026-12-06）
    # ------------------------------------------------------------------
    _hv_list = house_visits or []
    for vi, m in hv_miss.items():
        if solver.value(m):
            v = _hv_list[vi]
            warnings_data.append({
                "date": v["date"].strftime("%Y-%m-%d"),
                "warning_type": "house_visit_uncovered",
                "message": "訪問の担当がいません: {}:{:02d} {}".format(
                    v["start"] // 60, v["start"] % 60, v.get("label", "")).strip(),
            })
    _short_by_day = {}
    for (d_idx, t), var in hv_hall_short.items():
        if solver.value(var):
            _short_by_day.setdefault(d_idx, []).append(t)
    for d_idx, ts in sorted(_short_by_day.items()):
        ts.sort()
        warnings_data.append({
            "date": all_dates[d_idx].strftime("%Y-%m-%d"),
            "warning_type": "hall_short",
            "message": "ホールが2人より少ない時間があります（訪問に出ている人を除く）: "
                       "{}:{:02d}〜{}:{:02d}".format(ts[0] // 60, ts[0] % 60,
                                                    (ts[-1] + _HALL_STEP) // 60,
                                                    (ts[-1] + _HALL_STEP) % 60),
        })
    for (s_id, w_idx), (over, limit_h, week_indices) in weekly_hour_over.items():
        mins = solver.value(over)
        if mins > 0:
            warnings_data.append({
                "date": all_dates[week_indices[0]].strftime("%Y-%m-%d"),
                "warning_type": "weekly_hours_over",
                "message": "{}さん: {}/{}からの週が{}時間をこえています（{}時間{}分）".format(
                    staff_by_id[s_id].get("name", ""),
                    all_dates[week_indices[0]].month, all_dates[week_indices[0]].day,
                    limit_h, (limit_h * 60 + mins) // 60, (limit_h * 60 + mins) % 60),
            })
    # 訪問の担当（誰がどの訪問へ行くか）を呼び出し側に渡す
    for (vi, s, a), var in hv_y.items():
        if solver.value(var):
            _hv_list[vi]["assigned_staff_id"] = s

    return shifts_data, warnings_data


# ===========================================================================
# 配置ルール制約追加（PlacementRule → CP-SAT制約）
# ===========================================================================
def _add_placement_rules(
    model, x, staff_ids, staff_by_id, placement_rules,
    non_closed_days, all_dates, closed_day_indices,
    use_slack, soft_penalties, soft_trackers=None,
    no_service_day_indices=None, late_vpm=None,
):
    """PlacementRuleテーブルのルールをCP-SAT制約に変換する。
    soft_trackers: Noneでなければ (miss_var, rule_name, d_idx) を追記する。
    no_service_day_indices: デイ利用者がいない日。相談員・看護師などの配置ルールは
        その日は要求しない（ユーザー依頼 2026-08:「デイ以外の曜日は介護2人でいい」。
        看護師配置を非デイ日に要求しないのと同じ扱い）。
    """
    if no_service_day_indices is None:
        no_service_day_indices = set()
    if late_vpm is None:
        late_vpm = {}
    for rule in placement_rules:
        if not rule.get("is_active", True):
            continue

        rule_type = rule.get("rule_type", "")
        # 依頼文18-B: 適用時間帯は time_start/time_end（時刻入力）を優先。
        #   時刻が入っていれば従来の period(am/pm/all) へ分類して挙動を不変に保つ：
        #   終了≤13:00→午前 / 開始≥13:00→午後 / それ以外→終日。
        period = _period_from_time_window(
            rule.get("time_start", ""), rule.get("time_end", "")
        ) or rule.get("period", "all")
        min_count = rule.get("min_count", 1)
        is_hard = rule.get("is_hard", True)
        penalty_weight = rule.get("penalty_weight", 100)

        # 適用曜日
        apply_weekdays_str = rule.get("apply_weekdays", "0,1,2,3,4,5,6")
        apply_weekdays = set(int(x) for x in apply_weekdays_str.split(",") if x.strip())

        # 対象職員の絞り込み
        target_staff = list(staff_ids)
        if rule_type == "qualification_min":
            target_qual_ids = set(rule.get("target_qualification_ids", []))
            if target_qual_ids:
                target_staff = [
                    s for s in staff_ids
                    if set(staff_by_id[s].get("qualification_ids", [])) & target_qual_ids
                ]
        elif rule_type == "gender_min":
            target_gender = rule.get("target_gender", "")
            if target_gender:
                target_staff = [
                    s for s in staff_ids
                    if staff_by_id[s].get("gender") == target_gender
                ]

        if not target_staff:
            continue

        # 対象アサインメント（時間帯で絞り込み）
        if period == "am":
            target_assignments = DAY_AM_ASSIGNMENTS
        elif period == "pm":
            target_assignments = DAY_PM_ASSIGNMENTS
        else:
            # "all" = 全日在籍パターン（9時〜16時を通して事業所にいる）
            # 半日パターン(day_pattern3/4)や兼務(day_p3_visit_pm等)は含まない
            target_assignments = PRESENT_FULL_DAY

        # 各日に制約を追加
        for d_idx in non_closed_days:
            dt = all_dates[d_idx]
            if dt.weekday() not in apply_weekdays:
                continue
            if d_idx in no_service_day_indices:
                # デイ利用者がいない曜日は相談員・看護師などの配置を要求しない
                continue

            count = sum(
                x[s, d_idx, a] for s in target_staff for a in target_assignments
            )
            if period == "pm":
                # 遅番＋午後訪問の人は午後デイにいない
                count = count - sum(
                    late_vpm[s, d_idx] for s in target_staff if (s, d_idx) in late_vpm
                )

            if is_hard:
                # ハード制約: use_slack関係なく常にハード
                model.add(count >= min_count)
            else:
                # ソフト制約（ペナルティ）
                miss = model.new_bool_var(f"rule_{rule.get('id', 0)}_miss_d{d_idx}")
                model.add(count >= min_count).only_enforce_if(miss.Not())
                model.add(count < min_count).only_enforce_if(miss)
                soft_penalties.append(miss * penalty_weight)
                if soft_trackers is not None:
                    soft_trackers.append((miss, rule.get("name", ""), d_idx))


# ===========================================================================
# 調理職員ソルバー（フォールバック付き）
# ===========================================================================
def _solve_cooking_with_fallback(
    year, month, all_dates, cook_staff, day_off_requests, settings,
    allowed_patterns=None, locked_assignments=None,
):
    """
    調理職員のシフトを生成する。
    1. ハード制約のみで解を試みる
    2. 不可能ならスラック変数付きで再実行
    3. それでも不可能なら全員休み + 警告
    """
    if not cook_staff:
        return [], []

    # 休み希望を (staff_id, date) の集合に変換
    off_request_set = set()
    for req in day_off_requests:
        d = req["date"]
        if isinstance(d, str):
            d = datetime.date.fromisoformat(d)
        off_request_set.add((req["staff_id"], d))

    # 職員データの正規化
    staff_by_id = {}
    for s in cook_staff:
        sid = s["id"]
        raw_avail = s.get("available_days", [0, 1, 2, 3, 4])
        if isinstance(raw_avail, str):
            raw_avail = [int(x) for x in raw_avail.split(",") if x.strip()]
        raw_fixed = s.get("fixed_days_off", [])
        if isinstance(raw_fixed, str):
            raw_fixed = [int(x) for x in raw_fixed.split(",") if x.strip()] if raw_fixed else []
        staff_by_id[sid] = {
            "id": sid,
            "name": s.get("name", f"Cook_{sid}"),
            "employment_type": s.get("employment_type", "常勤"),
            "max_consecutive_days": s.get("max_consecutive_days", 5),
            "max_days_per_week": s.get("max_days_per_week", 5),
            "max_hours_per_week": int(s.get("max_hours_per_week", 0) or 0),
            "available_days": raw_avail,
            "fixed_days_off": raw_fixed,
            "weekend_constraint": s.get("weekend_constraint", ""),
            "min_days_per_week": s.get("min_days_per_week", 0),
            "holiday_ng": s.get("holiday_ng", False),
            "workable_dates": set(s.get("workable_dates") or []),
            "work_start_time": s.get("work_start_time", ""),
            "work_end_time": s.get("work_end_time", ""),
            # 経験区分（依頼文28・新人/ベテラン）。"new"/"veteran"/""
            "experience": s.get("cooking_experience", "") or "",
            # 初出勤日（依頼文36・教育期間の起点）。"YYYY-MM-DD" or None
            "first_work_date": s.get("first_work_date") or None,
            "public_holiday_count": int(s.get("public_holiday_count", 0) or 0),
            # 休み希望・固定休で必ず休みになる日数（公休目標の下限）
            "public_holiday_min_off": int(s.get("public_holiday_min_off", 0) or 0),
            "public_holiday_warn": bool(s.get("public_holiday_warn", True)),
        }

    staff_ids = list(staff_by_id.keys())
    # 調理は「休業曜日(closed_days)」に従わない＝毎日稼働（介護・看護とは独立）。
    #   施設の休業曜日（例: 日曜）で介護デイ・看護を止めても、入所者の食事のため
    #   調理は動かす必要がある（介護スタッフ不在日は調理が昼夜の配膳下膳を担う）。
    #   ※日付指定の休業日(closed_dates・年末年始等)は介護・調理とも全員休みにする。
    #   ※調理を実際に日曜に配置するには、調理スタッフが日曜出勤可(休み設定でない)で
    #     あることが前提（曜日休・希望休・出勤可能曜日は従来どおり尊重）。
    closed_days_set = set()
    closed_dates_set = _parse_closed_dates(settings.get("closed_dates"))
    cooking_combo_rules = settings.get("cooking_combo_rules", [])
    cooking_types = settings.get("cooking_types", [])  # 調理シフト種類マスタ
    # 新人×ベテランのペア成立回数の目標値（依頼文28・0=無効）
    pair_target = int(settings.get("cooking_pair_target", 0) or 0)

    # 設定値から時間帯別最低人数を動的に構築
    # intervals: [6-8), [8-12), [13-19)
    min_cooking = settings.get("min_cooking_staff") or 1
    cook_min_staff = (min_cooking, min_cooking, min_cooking)

    # 朝食なし期間（依頼）: 開始日〜終了日の各日は朝[6:00-8:00)の調理人数を要求せず、
    #   ④6:00-13:00 の担当を ②8:00-13:00(8時開始)として扱う（出力もそのまま8-13）。
    _bo_s = (settings.get("breakfast_off_start") or "").strip()
    _bo_e = (settings.get("breakfast_off_end") or "").strip()
    no_breakfast_day_indices = set()
    if _bo_s and _bo_e:
        try:
            _s = datetime.date.fromisoformat(_bo_s)
            _e = datetime.date.fromisoformat(_bo_e)
            no_breakfast_day_indices = {
                i for i, d in enumerate(all_dates) if _s <= d <= _e
            }
        except (TypeError, ValueError):
            no_breakfast_day_indices = set()

    # 追加出勤日（振替）: [(staff_id, "YYYY-MM-DD"), ...]
    forced_work_dates = settings.get("forced_work_dates", []) or []

    # 全員が「固定中」なら動かせる余地がない。既存のシフトをそのまま返す。
    #   （2026-08: 調理職員を全員固定したまま再生成すると、実際にはシフトが
    #     残っているのに「解を見つけられません」の警告が毎日出ていた）
    _locked = locked_assignments or {}
    if staff_ids and all(sid in _locked for sid in staff_ids):
        kept = []
        for sid, day_map in _locked.items():
            for d_iso, code in (day_map or {}).items():
                if code and code != "cook_off":
                    kept.append({"date": d_iso, "staff_id": sid, "assignment": code})
        return kept, []

    # Phase 1: ハード制約のみ
    shifts_data, warnings_data = _solve_cooking(
        year, month, all_dates, staff_ids, staff_by_id,
        off_request_set, closed_days_set, cook_min_staff,
        closed_dates_set=closed_dates_set,
        cooking_combo_rules=cooking_combo_rules,
        allowed_patterns=allowed_patterns or {},
        cooking_types=cooking_types,
        use_slack=False,
        locked_assignments=locked_assignments or {},
        pair_target=pair_target,
        no_breakfast_day_indices=no_breakfast_day_indices,
        forced_work_dates=forced_work_dates,
    )
    if shifts_data is not None:
        return shifts_data, warnings_data

    # Phase 2: スラック変数付き
    shifts_data, warnings_data = _solve_cooking(
        year, month, all_dates, staff_ids, staff_by_id,
        off_request_set, closed_days_set, cook_min_staff,
        closed_dates_set=closed_dates_set,
        cooking_combo_rules=cooking_combo_rules,
        allowed_patterns=allowed_patterns or {},
        cooking_types=cooking_types,
        use_slack=True,
        locked_assignments=locked_assignments or {},
        pair_target=pair_target,
        no_breakfast_day_indices=no_breakfast_day_indices,
        forced_work_dates=forced_work_dates,
    )
    if shifts_data is not None:
        return shifts_data, warnings_data

    # Phase 3: 完全フォールバック（全員休み）
    shifts_data = []
    warnings_data = [
        {
            "date": dt.strftime("%Y-%m-%d"),
            "warning_type": "no_solution",
            "message": "調理ソルバーが解を見つけられませんでした。制約を見直してください。",
        }
        for dt in all_dates
    ]
    return shifts_data, warnings_data


# ===========================================================================
# 調理職員ソルバー本体
# ===========================================================================
def _solve_cooking(
    year, month, all_dates, staff_ids, staff_by_id, off_request_set,
    closed_days_set, cook_min_staff,
    closed_dates_set: set = None,
    cooking_combo_rules: list = None,
    allowed_patterns: dict = None,
    cooking_types: list = None,
    use_slack: bool = False,
    locked_assignments: dict = None,
    pair_target: int = 0,
    no_breakfast_day_indices: set = None,
    forced_work_dates: list = None,
):
    """
    調理職員の CP-SAT モデルを構築し解を求める。

    locked_assignments: {staff_id: {date_iso: assignment_code}} or None（依頼文28）
        固定職員。指定日のアサインメントにピン留めし、それ以外は cook_off に固定する。
        人数制約には固定分を算入し、個人制約（連勤等）の対象外とする。

    pair_target: 新人×ベテランのペア成立回数の目標値（依頼文28・0=無効）。
        「片方=新人・もう片方=ベテランが同日に勤務」を1回成立とみなし、当月の
        成立日数が目標に近づくようソフト目標を課す（未達でも infeasible にしない）。
    """
    if cooking_combo_rules is None:
        cooking_combo_rules = []
    if no_breakfast_day_indices is None:
        no_breakfast_day_indices = set()
    if locked_assignments is None:
        locked_assignments = {}

    # 依頼文21: 調理シフト種類マスタから動的に構築（空なら既定①〜⑤）。
    cook_working, cook_time_ranges, cook_coverage = _build_cooking_maps(cooking_types)
    cook_assignments = ["cook_off"] + cook_working

    model = cp_model.CpModel()
    num_days = len(all_dates)
    num_intervals = len(cook_min_staff)  # 3

    # ==================================================================
    # 決定変数: x[s, d, a] = 1 iff 調理職員 s が日 d にアサインメント a
    # ==================================================================
    x = {}
    for s in staff_ids:
        for d_idx in range(num_days):
            for a in cook_assignments:
                x[s, d_idx, a] = model.new_bool_var(f"ck_s{s}_d{d_idx}_{a}")

    # ==================================================================
    # 制約 0: 相互排他 -- 各職員・各日にちょうど1つのアサインメント
    # ==================================================================
    for s in staff_ids:
        for d_idx in range(num_days):
            model.add_exactly_one(x[s, d_idx, a] for a in cook_assignments)

    # ==================================================================
    # 制約: 休業日は全員 cook_off
    #   休業曜日(closed_days_set) と 日付指定の休業日(closed_dates_set・年末年始等) の両方。
    #   調理は曜日休業を持たない運用（毎日）だが、年末年始はここで停止する。
    # ==================================================================
    closed_dates_set = closed_dates_set or set()
    closed_day_indices = set()
    for d_idx, dt in enumerate(all_dates):
        if dt.weekday() in closed_days_set or dt in closed_dates_set:
            closed_day_indices.add(d_idx)
            for s in staff_ids:
                model.add(x[s, d_idx, "cook_off"] == 1)

    # ==================================================================
    # 土日(=5,6): 介護スタッフ不在のため調理が配膳下膳を担う（ユーザー依頼）
    #   恒久ルール = 昼12:00・夜17:30 の配膳下膳を「必須」にする（下の専用制約で
    #   17:30の実在席を保証。③12-19 は12:00も含むので昼も同時に満たす）。
    #   2026-07-25: 「土日は③12-19 のシフトが優先」の依頼により、日曜のみだった
    #   この要求を土曜にも広げた（土曜も介護は休みで配膳下膳の担い手が居ないため）。
    #   朝食の有無は曜日固有ではなく【条件設定の朝食なし期間(breakfast_off)】に従う
    #   （「今だけ朝食なし」は一時的なため。ハードコードしない）。休業日(年末年始)は除外。
    # ==================================================================
    dinner_required_indices = {
        d_idx for d_idx, dt in enumerate(all_dates)
        if dt.weekday() in (5, 6) and d_idx not in closed_day_indices
    }

    # ==================================================================
    # 固定職員のピン留め（依頼文28）
    #   既存シフトを温存し生成対象外にする。各日 x を既存アサインメント or cook_off に
    #   固定。人数制約には固定分を算入し、個人制約は free_staff_ids のみ対象とする。
    # ==================================================================
    locked_staff_ids = {s for s in staff_ids if s in locked_assignments}
    free_staff_ids = [s for s in staff_ids if s not in locked_staff_ids]
    for s in locked_staff_ids:
        day_map = locked_assignments.get(s) or {}
        for d_idx, dt in enumerate(all_dates):
            a = day_map.get(dt.isoformat())
            if a in cook_assignments and a != "cook_off":
                model.add(x[s, d_idx, a] == 1)
            else:
                model.add(x[s, d_idx, "cook_off"] == 1)

    # ==================================================================
    # 追加出勤日（振替）: 出勤可能日を「通常に加えて出勤」で登録した日は必ず出勤
    # ==================================================================
    forced_work_by_staff = {}
    _date_idx_map = {dt.isoformat(): i for i, dt in enumerate(all_dates)}
    for _entry in (forced_work_dates or []):
        try:
            _sid, _diso = _entry
        except (ValueError, TypeError):
            continue
        if not isinstance(_diso, str):
            _diso = _diso.isoformat()
        _di = _date_idx_map.get(_diso)
        if _di is None or _sid not in staff_by_id or _sid in locked_staff_ids:
            continue
        if _di in closed_day_indices:
            continue
        forced_work_by_staff.setdefault(_sid, set()).add(_di)
    for _sid, _days in forced_work_by_staff.items():
        for _di in _days:
            model.add(x[_sid, _di, "cook_off"] == 0)

    # ==================================================================
    # 制約: 勤務可能曜日の遵守
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        avail_weekdays = set(info["available_days"])
        _forced = forced_work_by_staff.get(s, set())
        for d_idx, dt in enumerate(all_dates):
            if d_idx in _forced:
                continue
            if dt.weekday() not in avail_weekdays:
                model.add(x[s, d_idx, "cook_off"] == 1)

    # ==================================================================
    # 制約: 出勤可能日（whitelist）の遵守
    #   登録がある職員は登録日のみ出勤可。登録外の日は強制的に休み。
    # ==================================================================
    for s in staff_ids:
        workable = staff_by_id[s].get("workable_dates") or set()
        if not workable:
            continue
        for d_idx, dt in enumerate(all_dates):
            if dt.isoformat() not in workable:
                model.add(x[s, d_idx, "cook_off"] == 1)

    # ==================================================================
    # 制約: 個人の勤務時間(開始/終了)の遵守（調理）
    #   work_start_time / work_end_time が設定されている職員は、その時間帯に
    #   収まる調理パターンのみ可。どちらも空欄なら制約なし。
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        ws = _hhmm_to_min(info.get("work_start_time"))
        we = _hhmm_to_min(info.get("work_end_time"))
        if ws is None and we is None:
            continue
        for a, (a_start, a_end) in cook_time_ranges.items():
            if (ws is not None and a_start < ws) or (we is not None and a_end > we):
                for d_idx in range(num_days):
                    model.add(x[s, d_idx, a] == 0)

    # ==================================================================
    # 制約: 固定休曜日の遵守
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        fixed_off = set(info["fixed_days_off"])
        _forced = forced_work_by_staff.get(s, set())
        for d_idx, dt in enumerate(all_dates):
            if d_idx in _forced:
                continue
            if dt.weekday() in fixed_off:
                model.add(x[s, d_idx, "cook_off"] == 1)

    # ==================================================================
    # 制約: 希望休の遵守
    # ==================================================================
    for s in staff_ids:
        _forced = forced_work_by_staff.get(s, set())
        for d_idx, dt in enumerate(all_dates):
            if d_idx in _forced:
                continue
            if (s, dt) in off_request_set:
                model.add(x[s, d_idx, "cook_off"] == 1)

    # ==================================================================
    # 制約: 祝日NG（⑨）
    # ==================================================================
    for s in staff_ids:
        if staff_by_id[s].get("holiday_ng"):
            for d_idx, dt in enumerate(all_dates):
                if jpholiday.is_holiday(dt):
                    model.add(x[s, d_idx, "cook_off"] == 1)

    # ==================================================================
    # 制約: 土日どちらかは休み（weekend_constraint == "one_off"）
    # ==================================================================
    for s in staff_ids:
        info = staff_by_id[s]
        if info.get("weekend_constraint") == "one_off":
            weeks = _get_week_ranges(all_dates)
            for week_indices in weeks:
                weekend_indices = [
                    d_idx for d_idx in week_indices
                    if all_dates[d_idx].weekday() in (5, 6)
                ]
                if len(weekend_indices) >= 2:
                    model.add(
                        sum(x[s, d_idx, "cook_off"] for d_idx in weekend_indices) >= 1
                    )

    # ==================================================================
    # 制約: 許可アサインメント制限 (StaffAllowedPattern)
    # ==================================================================
    if allowed_patterns:
        for s in staff_ids:
            if s in allowed_patterns:
                allowed = set(allowed_patterns[s])
                for a in cook_assignments:
                    if a != "cook_off" and a not in allowed:
                        for d_idx in range(num_days):
                            model.add(x[s, d_idx, a] == 0)

    # ==================================================================
    # 制約: 連勤上限
    # ==================================================================
    for s in free_staff_ids:
        info = staff_by_id[s]
        max_con = info["max_consecutive_days"]
        window = max_con + 1
        for start in range(num_days - window + 1):
            model.add(
                sum(x[s, start + k, "cook_off"] for k in range(window)) >= 1
            )

    # ==================================================================
    # 制約: 週の勤務日数上限・下限（月曜始まり）
    # ==================================================================
    cook_min_pw_penalties = []
    for s in free_staff_ids:
        info = staff_by_id[s]
        # 公休日数を指定した職員は週の勤務日数ではなく月の公休日数で管理する。
        if int(info.get("public_holiday_count", 0) or 0) > 0:
            continue
        max_pw = info["max_days_per_week"]
        min_pw = info.get("min_days_per_week", 0)
        avail_set = set(info["available_days"])
        weeks = _get_week_ranges(all_dates)
        for w_idx, week_indices in enumerate(weeks):
            working_vars = []
            for d_idx in week_indices:
                w = model.new_bool_var(f"cook_work_s{s}_d{d_idx}")
                model.add(w == 1 - x[s, d_idx, "cook_off"])
                working_vars.append(w)
            adj_max = min(max_pw, len(week_indices))
            model.add(sum(working_vars) <= adj_max)
            if min_pw > 0:
                avail_in_week = sum(
                    1 for d_idx in week_indices
                    if all_dates[d_idx].weekday() in avail_set
                )
                adj_min = min(min_pw, avail_in_week)
                if len(week_indices) < 7:
                    adj_min = min(adj_min, max(0, round(min_pw * len(week_indices) / 7)))
                if adj_min > 0:
                    deficit = model.new_int_var(0, adj_min, f"cook_min_pw_deficit_s{s}_w{w_idx}")
                    model.add(sum(working_vars) + deficit >= adj_min)
                    cook_min_pw_penalties.append(deficit)

    # 有効な調理組み合わせを収集。
    #   新形式: 1行=1組（allowed_patterns はコードのフラットリスト）
    #   旧形式: 1行に複数組（リストのリスト）— 両対応。
    combo_patterns = []
    for r in cooking_combo_rules:
        if not r.get("is_active", True):
            continue
        pats = r.get("allowed_patterns", [])
        groups = pats if (pats and all(isinstance(p, list) for p in pats)) else ([pats] if pats else [])
        for pat in groups:
            pat_norm = [a for a in pat if a in cook_working]
            if pat_norm and pat_norm not in combo_patterns:
                combo_patterns.append(pat_norm)
    # 調理フォールバック（依頼）: 通常の組み合わせが組めない日は全休(0)ではなく
    #   「1人」で回す特別編成を、不足時のみ発動で追加する（誰も揃わない日用）。
    #   ユーザー依頼: 1人編成の時間は【朝食状態で切替】。
    #     朝食あり日   → 6:30-14:30（朝の仕込みで6時半開始）
    #     朝食なし日   → 9:00-16:00（朝が無いので9時開始。朝食なし期間"以外"では9-16を使わない）
    #   カバレッジはどちらも(朝0/昼1/夜1)。この編成の日は朝[6-8)の下限を課さない。
    #   各日にはその日の朝食状態に合う片方だけを使用可にする（下の per-day ループで制御）。
    #   ※事務など調理に数えない種類(カバレッジ全0)は1人編成の担い手にならない。
    fb_code_bf = next((c for c in cook_working
                        if cook_time_ranges.get(c) == (6 * 60 + 30, 14 * 60 + 30)
                        and any(cook_coverage.get(c, (0, 0, 0)))), None)
    fb_code_915 = next((c for c in cook_working
                        if cook_time_ranges.get(c) == (9 * 60, 16 * 60)
                        and any(cook_coverage.get(c, (0, 0, 0)))), None)

    # 朝食あり日に「朝[6-8)を誰も賄えない編成」を選ばせない（依頼: 6-8不足の解消）。
    #   (1) 朝を賄える記号が1つも無い編成は【全て】朝食あり日ペナルティの対象にする。
    #       ＝9-16 を含む編成だけでなく、⑤9-15+⑧13-19 のような編成も対象。
    #       朝を組める職員が居る日は「朝あり編成」に寄り、居ない日だけ従来どおり落ちる。
    #   (2) そのうち 9:00-16:00 を含む編成には、9-16 を 6:30-14:30 に置き換えた
    #       代替編成を追加して優先させる（9-16は朝食なし用の時間帯で、朝食あり日は
    #       朝から入らないと朝食に間に合わない）。元の編成も残すので、6:30-14:30 を
    #       組める職員が居ない日に新たな未配置を作ることはない。
    bf_on_variant_idx = set()  # 置換版（朝食あり日のみ選択可）
    bf_on_avoid_idx = set()    # 朝[6-8)を賄えない編成（朝食あり日に選ぶとペナルティ）
    fb_combo_kind = {}  # combo_idx -> 'bf_on'(6:30-14:30・朝食あり日用) / 'bf_off'(9-16・朝食なし日用)
    for p_idx, pat in enumerate(list(combo_patterns)):
        if any(cook_coverage.get(a, (0, 0, 0))[0] for a in pat):
            continue  # 既に朝[6-8)を賄える記号がある編成はそのまま
        bf_on_avoid_idx.add(p_idx)
        if fb_code_bf is None or fb_code_915 is None or fb_code_915 not in pat:
            continue  # 置換先が無い編成はペナルティのみ（代替は作れない）
        alt = [fb_code_bf if a == fb_code_915 else a for a in pat]
        if alt in combo_patterns:
            continue
        combo_patterns.append(alt)
        if alt == [fb_code_bf]:
            # 置換の結果が「6:30-14:30 の1人だけ」なら、それは通常編成ではなく
            # 1人編成フォールバックそのもの。通常編成と同じ 0 ペナルティで置くと
            # 「2人で6-19を回す編成」より安くなり、1人勤務だらけになる（実データで発生）。
            fb_combo_kind[len(combo_patterns) - 1] = 'bf_on'
        else:
            bf_on_variant_idx.add(len(combo_patterns) - 1)

    #   「その記号だけの1人編成」は、ユーザーが組み合わせマスタに登録していても
    #   1人編成フォールバックとして扱う（＝発動ペナルティを課し、その日の朝食状態に
    #   合う方だけ使う）。登録済みだからと 0 ペナルティにすると、2人で6-19を回す
    #   編成より安くなって1人勤務だらけになる。
    # 2026-11-19 ユーザー依頼: 1人編成は朝6:30ではなく 7:00-15:00 で入る。
    #   調理シフト種類に 7:00-15:00（調理として数える）が登録されていれば、
    #   朝食の有無に関わらず1人編成はそれだけを使う（6:30-14:30・9-16 の1人編成は使わない）。
    #   未登録なら従来どおり（6:30-14:30 / 9:00-16:00）。
    fb_code_715 = next((c for c in cook_working
                        if cook_time_ranges.get(c) == (7 * 60, 15 * 60)
                        and any(cook_coverage.get(c, (0, 0, 0)))), None)
    if combo_patterns:
        if fb_code_715 is not None:
            # 置換版などで既に1人編成として登録された 6:30-14:30 等は使用不可にする
            for _idx in list(fb_combo_kind):
                fb_combo_kind[_idx] = 'disabled'
            # 組み合わせマスタに登録された 6:30-14:30 単独・9:00-16:00 単独も1人編成なので使わない
            for _old in (fb_code_bf, fb_code_915):
                if _old is not None and [_old] in combo_patterns:
                    _oi = combo_patterns.index([_old])
                    fb_combo_kind[_oi] = 'disabled'
                    bf_on_variant_idx.discard(_oi)
            _fb_singles = ((fb_code_715, 'any'),)
        else:
            _fb_singles = ((fb_code_bf, 'bf_on'), (fb_code_915, 'bf_off'))
        for _code, _kind in _fb_singles:
            if _code is None:
                continue
            _single = [_code]
            if _single in combo_patterns:
                _idx = combo_patterns.index(_single)
            else:
                combo_patterns.append(_single)
                _idx = len(combo_patterns) - 1
            fb_combo_kind[_idx] = _kind
            bf_on_variant_idx.discard(_idx)
    combo_active = bool(combo_patterns)

    # 「6:00-19:00 を賄う編成を優先」（ユーザー依頼）。
    #   夜17:30に在席する記号（既定 ③12-19 / ⑧13-19）を含まない編成は、
    #   日中しか回せない＝夕食の配膳下膳に間に合わない。組める日は必ず
    #   朝担当＋夜担当の編成を選ばせるため、夜を賄えない編成にペナルティを課す。
    #   組めない日（夜担当が全員休み等）は従来どおり選べる＝新たな未配置は作らない。
    _dinner_min_for_combo = 17 * 60 + 30
    no_dinner_combo_idx = {
        p_idx for p_idx, pat in enumerate(combo_patterns)
        if not any(
            cook_time_ranges.get(a, (0, 0))[0] <= _dinner_min_for_combo
            <= cook_time_ranges.get(a, (0, 0))[1]
            and any(cook_coverage.get(a, (0, 0, 0)))
            for a in pat
        )
    }

    # ==================================================================
    # スラック変数（use_slack=True のとき）
    # ==================================================================
    slack_interval = {}
    if use_slack:
        for d_idx in range(num_days):
            slack_interval[d_idx] = {}
            for iv in range(num_intervals):
                slack_interval[d_idx][iv] = model.new_int_var(
                    0, len(staff_ids), f"cook_slack_d{d_idx}_iv{iv}"
                )

    # ==================================================================
    # 制約: 調理の1日の編成は「4通りのいずれかに完全一致」または「全未配置」
    #   各営業日について、4パターン or none をちょうど1つ選択。
    #   - パターン選択時: 含むアサインメントは各1〜2名(>=1,<=2)、含まない物は0(==0)
    #     ＝編成する記号の集合はパターン通り（カバー構造は維持）。
    #     依頼文38: 新人オンボーディングの「同一シフト記号でのベテラン同伴」を
    #     可能にするため、1記号に最大2名（新人＋ベテラン）まで許可する。通常は
    #     extra ペナルティ（下記）で1名に保たれ、同伴が必要な日のみ2名化する。
    #     2026-07-25: 同伴相手は同一記号でなくてよい（依頼: ⑦6:00-12:00 と ④6-13 で
    #     新人×ベテランを組めるように）。編成に含まれない記号でも【同じ食事帯】なら
    #     1名だけ追加を許す。ただし新人がその帯で勤務している日に限る＝通常日の
    #     「編成＝パターンと完全一致」は崩さない。
    #   - none 選択時: その日の調理は全員 off（部分編成を一切作らない）
    #   どの4通りも組めない日は none になり、警告を出す（無言で③だけ等にしない）。
    # ==================================================================
    none_by_day = {}
    fb_by_day = {}  # 調理フォールバック(1人編成)が選択された日 → その日有効な選択変数
    bf_avoid_vars = []  # 朝食あり日に「朝[6-8)を賄えない9-16編成」を選んだ選択変数
    no_dinner_vars = []  # 夜17:30を賄えない編成を選んだ選択変数（6-19編成を優先）
    band_sub_penalties = []  # 新人同行のため同帯の別記号を追加した分（不要な追加を抑制）
    # 食事帯（=時間帯カバレッジ）。④6-13 と ⑦6-12 はどちらも(朝1/昼1/夜0)で同じ帯。
    _cook_band = {a: cook_coverage.get(a, (0, 0, 0)) for a in cook_working}
    _onboard_new_ids = [
        s for s in staff_ids if staff_by_id[s].get("experience") == "new"
    ]
    if combo_active:
        for d_idx in range(num_days):
            if d_idx in closed_day_indices:
                continue
            _bf_off_day = d_idx in no_breakfast_day_indices
            sel_vars = []
            for p_idx, pattern in enumerate(combo_patterns):
                pv = model.new_bool_var(f"cook_pat_d{d_idx}_p{p_idx}")
                sel_vars.append(pv)
                kind = fb_combo_kind.get(p_idx)
                if kind is not None:
                    # その日の朝食状態に合わない1人編成は使用不可
                    #   朝食なし日 → 6:30-14:30(bf_on)不可 / 朝食あり日 → 9-16(bf_off)不可
                    if kind == 'disabled' or (kind == 'bf_on' and _bf_off_day) or (kind == 'bf_off' and not _bf_off_day):
                        model.add(pv == 0)
                    else:
                        fb_by_day[d_idx] = pv  # 当日有効なフォールバック選択変数
                elif p_idx in bf_on_variant_idx:
                    # 9-16→6:30-14:30 置換版は朝食あり日のみ使用可
                    if _bf_off_day:
                        model.add(pv == 0)
                elif p_idx in bf_on_avoid_idx and not _bf_off_day:
                    # 朝食あり日に「朝[6-8)を賄えない編成」を選んだらペナルティ
                    bf_avoid_vars.append(pv)
                if p_idx in no_dinner_combo_idx:
                    # 夜17:30を賄えない編成（＝6-19を回せない）は避ける
                    no_dinner_vars.append(pv)
                pset = set(pattern)
                pattern_bands = {_cook_band[a] for a in pattern}
                for a in cook_working:
                    cnt = sum(x[s, d_idx, a] for s in staff_ids)
                    if a in pset:
                        model.add(cnt >= 1).only_enforce_if(pv)
                        model.add(cnt <= 2).only_enforce_if(pv)
                    elif _onboard_new_ids and _cook_band[a] in pattern_bands:
                        # 同じ食事帯の記号は、新人同行の相方として1名だけ追加を許す
                        #   （例: 編成の⑦6-12 に対して新人が④6-13）。
                        #   新人がその帯で勤務している日に限る＝通常日は完全一致のまま。
                        sub = model.new_bool_var(f"cook_band_sub_d{d_idx}_p{p_idx}_{a}")
                        model.add(cnt <= 1).only_enforce_if(pv)
                        model.add(cnt == 0).only_enforce_if([pv, sub.Not()])
                        model.add(
                            sum(x[n, d_idx, b] for n in _onboard_new_ids
                                for b in cook_working if _cook_band[b] == _cook_band[a])
                            >= 1
                        ).only_enforce_if([pv, sub])
                        band_sub_penalties.append(sub)
                    else:
                        model.add(cnt == 0).only_enforce_if(pv)
            # none: 全調理アサインメントを0に
            none_var = model.new_bool_var(f"cook_none_d{d_idx}")
            for a in cook_working:
                model.add(sum(x[s, d_idx, a] for s in staff_ids) == 0).only_enforce_if(none_var)
            sel_vars.append(none_var)
            none_by_day[d_idx] = none_var
            # ちょうど1つ（4通りのいずれか or none）を選択
            model.add_exactly_one(sel_vars)

    # ==================================================================
    # 制約: 各アサインメント（①②③④⑤）は1日2名まで（依頼文38で1→2に緩和）
    #   2名目は「同一シフト記号でのベテラン同伴」用。不要な2名化は extra_penalties
    #   （目的関数）で抑制し、通常日は実質1名に保つ。
    # ==================================================================
    extra_penalties = []  # 1記号に2人目が入った分のペナルティ（依頼文38）
    for d_idx in range(num_days):
        if d_idx in closed_day_indices:
            continue
        for a in cook_working:
            cnt = sum(x[s, d_idx, a] for s in staff_ids)
            model.add(cnt <= 2)
            extra = model.new_bool_var(f"cook_sym_extra_d{d_idx}_{a}")
            # cnt<=2 のもとで extra >= cnt-1 → 最小化で extra = (cnt==2 ? 1 : 0)
            model.add(extra >= cnt - 1)
            extra_penalties.append(extra)

    # ==================================================================
    # 制約: 時間帯カバレッジ（休業日はスキップ）
    # ==================================================================
    for d_idx in range(num_days):
        if d_idx in closed_day_indices:
            continue
        # 朝食なし日は朝[6:00-8:00)(iv==0)の必要人数を課さない
        _bf_off = d_idx in no_breakfast_day_indices
        for iv in range(num_intervals):
            need = 0 if (_bf_off and iv == 0) else cook_min_staff[iv]
            coverage_count = sum(
                x[s, d_idx, a] * cook_coverage[a][iv]
                for s in staff_ids
                for a in cook_working
            )
            if use_slack:
                cc = model.add(
                    coverage_count + slack_interval[d_idx][iv] >= need
                )
            else:
                cc = model.add(coverage_count >= need)
            # フォールバック(1人9-16)選択日は各区間の下限を課さない
            #   （朝[6-8)は不可＝昼夜のみ対応。編成制約が9-16の1名を保証する）。
            if d_idx in fb_by_day:
                cc.only_enforce_if(fb_by_day[d_idx].Not())

    # ==================================================================
    # 制約: 土日の夜17:30 配膳下膳（介護スタッフ不在・ユーザー依頼）
    #   17:30に実在席する記号（=勤務時間が17:30を含む＝既定③12:00-19:00）を
    #   最低1名。区間[12-19)の「2時間重なりで充足」判定だけでは9-16等が17:30前に
    #   退勤し夜の配膳下膳に間に合わないため、実在席を保証する専用制約を課す。
    #   ③は12:00も含むため、昼12:00の配膳下膳（在席）も同時に満たす。
    #   use_slack 時はスラックで警告に降格（担当者を組めない日を全休にしない）。
    # ==================================================================
    _DINNER_MIN = 17 * 60 + 30  # 17:30
    dinner_codes = [
        a for a in cook_working
        if cook_time_ranges[a][0] <= _DINNER_MIN <= cook_time_ranges[a][1]
        and any(cook_coverage.get(a, (0, 0, 0)))  # 事務等（調理に数えない）は除く
    ]
    sunday_dinner_slack = {}
    if dinner_codes:
        for d_idx in dinner_required_indices:
            dinner_cnt = sum(
                x[s, d_idx, a] for s in staff_ids for a in dinner_codes
            )
            if use_slack:
                sd = model.new_int_var(
                    0, len(staff_ids), f"cook_sun_dinner_slack_d{d_idx}"
                )
                model.add(dinner_cnt + sd >= 1)
                sunday_dinner_slack[d_idx] = sd
            else:
                model.add(dinner_cnt >= 1)

    # ==================================================================
    # ソフト目標: 新人×ベテランのペア成立回数（依頼文28）
    #   各営業日について「新人>=1名 かつ ベテラン>=1名 勤務」をペア成立
    #   (pair_day[d]=1) とみなす。当月の成立日数が pair_target に近づくよう、
    #   不足分(pair_deficit)を目的関数で最小化する（ソフト・未達でも止めない）。
    #   target<=0、または新人/ベテランのどちらかが居ない場合は目標を課さない。
    # ==================================================================
    new_ids = _onboard_new_ids
    vet_ids = [s for s in staff_ids if staff_by_id[s].get("experience") == "veteran"]

    # ハード制約（依頼）: 新人を1人にしない。新人が勤務する時間に、必ずベテランも
    #   勤務している状態にする。
    #   ユーザー依頼（2026-08）:「新人の出勤時間とベテランの出勤時間が現実かぶって
    #   いれば、まったく同じでなくてもいい」。
    #   → 記号一致でも食事帯一致でもなく【勤務時間が実際に重なる記号】を同行とみなす
    #     （例: 新人④6:00-13:00 × ベテラン⑤9:00-15:00 は4時間重なる＝OK。
    #       新人①6:00-8:00 × ベテラン②8:00-13:00 は接するだけで重なり0＝NG）。
    #   これにより1人フォールバック(9-16)の担当も新人には割り当たらない（＝ベテランのみ）。
    #   ベテランが1人も居ない場合は課さない（無解化防止）。新人を休みにすれば常に充足可。
    overlap_of = _cook_overlap_map(cook_working, cook_time_ranges)
    if new_ids and vet_ids:
        for d_idx in range(num_days):
            if d_idx in closed_day_indices:
                continue
            for n in new_ids:
                for a in cook_working:
                    vet_terms = [
                        x[v, d_idx, b] for v in vet_ids for b in overlap_of[a]
                    ]
                    model.add(sum(vet_terms) >= 1).only_enforce_if(x[n, d_idx, a])

    pair_target = max(0, int(pair_target or 0))
    pair_active = pair_target > 0 and bool(new_ids) and bool(vet_ids)
    pair_deficit = None
    if pair_active:
        pair_day_vars = []
        for d_idx in range(num_days):
            if d_idx in closed_day_indices:
                continue
            new_work = sum(x[s, d_idx, a] for s in new_ids for a in cook_working)
            vet_work = sum(x[s, d_idx, a] for s in vet_ids for a in cook_working)
            # 依頼文35: pair_day を完全に reify（双方向）する。
            #   旧実装は片方向（pd=1 → 新人>=1 かつ ベテラン>=1）のみで、
            #   「新人>=1 かつ ベテラン>=1 が成立しても pd=0 のまま」を許したため、
            #   目的関数が数える total_pairs が実際の成立日数と一致せず、ペア成立を
            #   増やす圧力が弱かった。pd ⇔ (新人>=1 ∧ ベテラン>=1) に厳密化する。
            has_new = model.new_bool_var(f"cook_has_new_d{d_idx}")
            has_vet = model.new_bool_var(f"cook_has_vet_d{d_idx}")
            model.add(new_work >= 1).only_enforce_if(has_new)
            model.add(new_work == 0).only_enforce_if(has_new.Not())
            model.add(vet_work >= 1).only_enforce_if(has_vet)
            model.add(vet_work == 0).only_enforce_if(has_vet.Not())
            pd = model.new_bool_var(f"cook_pair_day_d{d_idx}")
            model.add_bool_and([has_new, has_vet]).only_enforce_if(pd)
            model.add_bool_or([has_new.Not(), has_vet.Not()]).only_enforce_if(pd.Not())
            pair_day_vars.append(pd)
        if pair_day_vars:
            total_pairs = model.new_int_var(0, len(pair_day_vars), "cook_total_pairs")
            model.add(total_pairs == sum(pair_day_vars))
            pair_deficit = model.new_int_var(0, pair_target, "cook_pair_deficit")
            # deficit >= target - 成立数 → 最小化で deficit = max(0, target-成立数)
            model.add(pair_deficit >= pair_target - total_pairs)

    # ==================================================================
    # ソフト目標: 調理「新人」オンボーディング（依頼文36→38）
    #   経験区分=新人 の調理スタッフの「初出勤から連続3出勤日（=出勤3回ぶん。
    #   間に休みがあってもよい）」を教育期間とみなし、その各出勤日に経験区分=
    #   ベテランの調理スタッフが【新人と同一のシフト記号（同一時間帯）】で
    #   勤務するようにする（ソフト・依頼文38で「同一日在籍」から厳格化）。
    #   起点: first_work_date があればその日。無ければ生成対象月で最初に出勤
    #   する日（=候補日の中で最初に勤務する日）を起点とする（内生的に決まる）。
    #   同伴成立 = その日に新人が入っている記号に、ベテランの誰かも入っている。
    #     （1記号最大2名の緩和＝新人＋ベテランの2名。コンボ制約参照）
    #   同記号化でカバーが不足する日が出ても既存のカバー判定・警告に委ねる。
    #   達成不能でも infeasible にしない。ペア成立回数（依頼文28/35）とは別系統。
    #   ※単月生成のため、first_work_date が生成対象月より前の場合の「前月までに
    #     消化した出勤回数」は追跡できない。fwd が当月最終日より後なら対象外。
    # ==================================================================
    ONBOARD_DAYS = 3
    month_last = all_dates[-1] if all_dates else None
    onboarding_penalties = []
    onboarding_targets = []  # [(staff_id, [candidate_day_idx...])] 後処理の警告用
    _vet_sym_cache = {}

    def _vet_sym_var(d_idx, a):
        """その日 d に、記号 a と勤務時間が重なる記号でベテランが1人以上いるか。

        ユーザー依頼（2026-08）: 新人とベテランは同じ記号でなくてよく、
        勤務時間が実際に重なっていれば同行とみなす。
        """
        key = (d_idx, a)
        if key not in _vet_sym_cache:
            vs = model.new_bool_var(f"cook_vet_sym_d{d_idx}_{a}")
            vw = sum(
                x[v, d_idx, b] for v in vet_ids for b in overlap_of.get(a, [a])
            )
            model.add(vw >= 1).only_enforce_if(vs)
            model.add(vw == 0).only_enforce_if(vs.Not())
            _vet_sym_cache[key] = vs
        return _vet_sym_cache[key]

    for n in new_ids:
        raw_fwd = staff_by_id[n].get("first_work_date")
        fwd = None
        if raw_fwd:
            if isinstance(raw_fwd, str):
                try:
                    fwd = datetime.date.fromisoformat(raw_fwd)
                except ValueError:
                    fwd = None
            else:
                fwd = raw_fwd  # 既に date
        # 初出勤日が当月最終日より後 → 当月は教育対象外
        if fwd is not None and month_last is not None and fwd > month_last:
            continue
        cand = [
            d for d in range(num_days)
            if d not in closed_day_indices and (fwd is None or all_dates[d] >= fwd)
        ]
        if not cand:
            continue
        onboarding_targets.append((n, cand))
        # ベテラン不在ならモデル制約は付けられない（警告は後処理で 0/3 を出す）
        if not vet_ids:
            continue
        w = {d: sum(x[n, d, a] for a in cook_working) for d in cand}
        for i, d in enumerate(cand):
            # この候補日より前に新人 n が実際に勤務した回数
            prior = sum(w[cand[j]] for j in range(i))
            first3 = model.new_bool_var(f"onb_first3_s{n}_d{d}")
            model.add(prior <= ONBOARD_DAYS - 1).only_enforce_if(first3)
            model.add(prior >= ONBOARD_DAYS).only_enforce_if(first3.Not())
            wd_bool = model.new_bool_var(f"onb_w_s{n}_d{d}")
            model.add(w[d] == 1).only_enforce_if(wd_bool)
            model.add(w[d] == 0).only_enforce_if(wd_bool.Not())
            # 教育出勤日 = その日に勤務 かつ 先頭3出勤日以内
            is_edu = model.new_bool_var(f"onb_edu_s{n}_d{d}")
            model.add_bool_and([wd_bool, first3]).only_enforce_if(is_edu)
            model.add_bool_or([wd_bool.Not(), first3.Not()]).only_enforce_if(is_edu.Not())
            # 依頼文38: 同一シフト記号でのベテラン同伴。
            #   comp_a = 「新人 n が記号 a に入り、かつ同じ記号 a にベテランも入る」
            #   新人は1日に最大1記号しか勤務しないため sum(comp_a) は 0/1。
            comp_terms = []
            for a in cook_working:
                ca = model.new_bool_var(f"onb_comp_s{n}_d{d}_{a}")
                vs = _vet_sym_var(d, a)
                model.add_bool_and([x[n, d, a], vs]).only_enforce_if(ca)
                model.add_bool_or([x[n, d, a].Not(), vs.Not()]).only_enforce_if(ca.Not())
                comp_terms.append(ca)
            same_sym = model.new_bool_var(f"onb_samesym_s{n}_d{d}")
            model.add(same_sym == sum(comp_terms))  # 同記号ベテラン同伴の成否(0/1)
            # 同伴ミス = 教育出勤日 かつ 同記号ベテランなし
            miss = model.new_bool_var(f"onb_miss_s{n}_d{d}")
            model.add_bool_and([is_edu, same_sym.Not()]).only_enforce_if(miss)
            model.add_bool_or([is_edu.Not(), same_sym]).only_enforce_if(miss.Not())
            onboarding_penalties.append(miss)

    # ==================================================================
    # 目的関数
    # ==================================================================

    # --- ソフト制約: 公平性 (min-max 勤務日数) ---
    work_count = {}
    for s in staff_ids:
        work_count[s] = sum(
            x[s, d_idx, a]
            for d_idx in range(num_days)
            for a in cook_working
        )

    max_work = model.new_int_var(0, num_days, "cook_max_work")
    min_work = model.new_int_var(0, num_days, "cook_min_work")
    for s in staff_ids:
        model.add(max_work >= work_count[s])
        model.add(min_work <= work_count[s])

    fairness_diff = model.new_int_var(0, num_days, "cook_fairness_diff")
    model.add(fairness_diff == max_work - min_work)

    # --- ソフト制約: 公休日数（月の休み日数を職員ごとに指定・ちょうど==N） ---
    #   公休＝勤務以外の全日。off日数 = num_days - work_count[s]。固定職員は対象外。
    cook_ph_penalties = []
    cook_ph_trackers = []  # (staff_id, set_off, min_off, warn)
    for s in free_staff_ids:
        set_off = int(staff_by_id[s].get("public_holiday_count", 0) or 0)
        if set_off <= 0:
            continue
        # 休み希望・固定休で必ず休みになる日数のほうが多い月はそちらを実効目標にする
        min_off = int(staff_by_id[s].get("public_holiday_min_off", 0) or 0)
        target_off = max(set_off, min_off)
        target_work = max(0, num_days - target_off)
        over = model.new_int_var(0, num_days, f"cook_ph_over_s{s}")
        under = model.new_int_var(0, num_days, f"cook_ph_under_s{s}")
        model.add(work_count[s] - target_work == over - under)
        cook_ph_penalties.append(over)
        cook_ph_penalties.append(under)
        cook_ph_trackers.append((
            s, set_off, min_off,
            bool(staff_by_id[s].get("public_holiday_warn", True)),
        ))
    public_holiday_penalty = (
        sum(cook_ph_penalties) * (num_days + 1) * 5 if cook_ph_penalties else 0
    )
    # 調理フォールバック発動ペナルティ。通常編成(0) < フォールバック(40w) < 未配置(50w)
    #   の順にして「組める日は通常編成／組めない日は0ではなく1人9-16で回す」を実現。
    fb_penalty = (
        sum(fb_by_day.values()) * (num_days + 1) * 40 if fb_by_day else 0
    )
    # 朝食あり日に「朝[6-8)を賄えない編成」を選ぶペナルティ。
    #   朝を組める編成が可能な日は必ずそちらを選ばせる（公休ズレ5w×4件ぶんまで許容）。
    #   置換版(6:30-14:30)が組める日はそちらへ。どうしても朝を組めない日だけ元編成に落ちる。
    #   通常編成(0) < 朝なし編成のまま(20w) < フォールバック(40w) < 未配置(50w)。
    bf_avoid_penalty = (
        sum(bf_avoid_vars) * (num_days + 1) * 20 if bf_avoid_vars else 0
    )
    # 土日の夜17:30配膳下膳を担当できない日は最優先で避ける（none と同格 ×50）。
    #   （use_slack 時のみ slack が立つ。ハード phase では制約が直接効く。）
    sun_dinner_penalty = (
        sum(sunday_dinner_slack.values()) * (num_days + 1) * 50
        if sunday_dinner_slack else 0
    )
    # 「6:00-19:00 を賄う編成を優先」（ユーザー依頼）。夜17:30を賄えない編成を
    #   選んだ日にペナルティ。組める日は朝担当＋夜担当の2人編成に寄せる。
    #   通常編成(0) < 夜なし編成(15w) < 朝なし編成(20w) < フォールバック(40w) < 未配置(50w)。
    no_dinner_penalty = (
        sum(no_dinner_vars) * (num_days + 1) * 15 if no_dinner_vars else 0
    )

    if use_slack:
        total_slack = model.new_int_var(
            0, len(staff_ids) * num_days * num_intervals, "cook_total_slack"
        )
        all_slack_terms = []
        for d in range(num_days):
            for iv in range(num_intervals):
                all_slack_terms.append(slack_interval[d][iv])
        model.add(total_slack == sum(all_slack_terms))
        penalty_weight = num_days + 1
        cook_pw_penalty = sum(cook_min_pw_penalties) * (num_days + 1) * 10 if cook_min_pw_penalties else 0
        # 未配置(none)は最優先で避ける（4通りを組める日は必ず組む）
        none_penalty = sum(none_by_day.values()) * (num_days + 1) * 50 if none_by_day else 0
        # 新人×ベテランのペア不足（依頼文28・ソフト目標）
        pair_penalty = pair_deficit * (num_days + 1) if pair_deficit is not None else 0
        # 1記号2名化(依頼文38)の抑制ペナルティ。通常日を実質1名に保つ。
        extra_penalty = sum(extra_penalties) * (num_days + 1) * 2 if extra_penalties else 0
        # 新人同行のための同帯追加も、不要な増員を抑えるため同じ重みで抑制する
        extra_penalty = extra_penalty + (
            sum(band_sub_penalties) * (num_days + 1) * 2 if band_sub_penalties else 0
        )
        # 新人オンボーディング 同伴ミス（依頼文36→38・同一記号）。extra より強くして
        # 「同記号同伴のための2名化」が割に合うようにする（onboarding 5w > extra 2w）。
        onboarding_penalty = sum(onboarding_penalties) * (num_days + 1) * 5 if onboarding_penalties else 0
        model.minimize(total_slack * penalty_weight + fairness_diff + cook_pw_penalty + none_penalty + pair_penalty + extra_penalty + onboarding_penalty + public_holiday_penalty + fb_penalty + sun_dinner_penalty + bf_avoid_penalty + no_dinner_penalty)
    else:
        cook_pw_penalty = sum(cook_min_pw_penalties) * (num_days + 1) * 10 if cook_min_pw_penalties else 0
        none_penalty = sum(none_by_day.values()) * (num_days + 1) * 50 if none_by_day else 0
        pair_penalty = pair_deficit * (num_days + 1) if pair_deficit is not None else 0
        extra_penalty = sum(extra_penalties) * (num_days + 1) * 2 if extra_penalties else 0
        # 新人同行のための同帯追加も、不要な増員を抑えるため同じ重みで抑制する
        extra_penalty = extra_penalty + (
            sum(band_sub_penalties) * (num_days + 1) * 2 if band_sub_penalties else 0
        )
        onboarding_penalty = sum(onboarding_penalties) * (num_days + 1) * 5 if onboarding_penalties else 0
        model.minimize(fairness_diff + cook_pw_penalty + none_penalty + pair_penalty + extra_penalty + onboarding_penalty + public_holiday_penalty + fb_penalty + bf_avoid_penalty + no_dinner_penalty)

    # ==================================================================
    # ソルバー実行
    # ==================================================================
    solver = cp_model.CpSolver()
    # 依頼文30: 調理は規模が小さく早く解けるため上限を短縮（25→15秒）。
    solver.parameters.max_time_in_seconds = 15
    solver.parameters.num_workers = 8

    status = solver.solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, None

    # ==================================================================
    # 解の読み取り
    # ==================================================================
    shifts_data = []
    warnings_data = []

    _bf_off_map = _bf_off_replacement_map(cook_working, cook_time_ranges, cook_coverage)
    # 1人編成の 7:00-15:00 は朝食なし日も 7:00 開始のまま（読み替えない）
    if fb_code_715 is not None:
        _bf_off_map.pop(fb_code_715, None)
    # 朝は全員7時開始（2026-11-24 依頼）。6時台開始は7:00開始の同じ終了時刻の種類へ読み替える
    _seven_map = _seven_start_replacement_map(cook_working, cook_time_ranges, cook_coverage)
    for d_idx, dt in enumerate(all_dates):
        date_str = dt.strftime("%Y-%m-%d")
        _bf_off = d_idx in no_breakfast_day_indices
        for s in staff_ids:
            for a in cook_assignments:
                if solver.value(x[s, d_idx, a]) == 1:
                    if a != "cook_off":
                        # 朝食なし日は 6時開始 → 8時開始へ読み替え（④6-13 → ②8-13 等）
                        out_a = _bf_off_map.get(a, a) if _bf_off else a
                        out_a = _seven_map.get(out_a, out_a)
                        shifts_data.append({
                            "date": date_str,
                            "staff_id": s,
                            "assignment": out_a,
                        })
                    break

    # ------------------------------------------------------------------
    # 警告の生成
    # ------------------------------------------------------------------
    interval_labels = ["6:00-8:00", "8:00-13:00", "12:00-19:00"]
    if use_slack:
        for d_idx, dt in enumerate(all_dates):
            date_str = dt.strftime("%Y-%m-%d")
            for iv in range(num_intervals):
                val = solver.value(slack_interval[d_idx][iv])
                if val > 0:
                    warnings_data.append({
                        "date": date_str,
                        "warning_type": f"understaffed_cook_interval_{iv}",
                        "message": f"調理 {interval_labels[iv]}: {val}名不足",
                    })

    # 4通りを組めず未配置(none)になった日の警告（フェーズに依らず常に出す）
    for d_idx, dt in enumerate(all_dates):
        if d_idx in none_by_day and solver.value(none_by_day[d_idx]) > 0:
            warnings_data.append({
                "date": dt.strftime("%Y-%m-%d"),
                "warning_type": "cook_combo_unassigned",
                "message": "調理スタッフが足りず4通りの組み合わせを組めないため、この日の調理は未配置です。",
            })

    # 日曜の夜17:30配膳下膳を担当できなかった日の警告（介護不在日）。
    for d_idx in sorted(sunday_dinner_slack):
        if solver.value(sunday_dinner_slack[d_idx]) > 0:
            warnings_data.append({
                "date": all_dates[d_idx].strftime("%Y-%m-%d"),
                "warning_type": "cook_sunday_dinner_unassigned",
                "message": "土日の夜17:30の配膳下膳を担当できる調理スタッフ"
                           "（12:00-19:00勤務）を配置できません。",
            })

    # 公休日数: 目標とずれた調理職員を警告（実公休＝num_days−実勤務日数）
    for (s, set_off, min_off, _warn) in cook_ph_trackers:
        actual_work = sum(
            solver.value(x[s, d_idx, a])
            for d_idx in range(num_days)
            for a in cook_working
        )
        actual_off = num_days - actual_work
        nm = staff_by_id[s].get("name", f"Cook_{s}")
        msg = public_holiday_warning(nm, set_off, min_off, actual_off, _warn)
        if msg:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "public_holiday_unmet",
                "message": msg,
            })

    # ------------------------------------------------------------------
    # 新人×ベテランのペア成立回数（依頼文28）の実績集計と未達警告
    #   実際の解から「新人>=1名 かつ ベテラン>=1名 勤務」の日数を数える。
    #   目標(pair_target>0)に届かなければ未達警告を当月先頭日に1件出す。
    #   ※新人/ベテランのどちらかが居ない場合は achieved=0 となり未達警告となる。
    # ------------------------------------------------------------------
    if pair_target > 0:
        achieved_pairs = 0
        for d_idx in range(num_days):
            if d_idx in closed_day_indices:
                continue
            has_new = any(
                solver.value(x[s, d_idx, a]) == 1
                for s in new_ids for a in cook_working
            )
            has_vet = any(
                solver.value(x[s, d_idx, a]) == 1
                for s in vet_ids for a in cook_working
            )
            if has_new and has_vet:
                achieved_pairs += 1
        if achieved_pairs < pair_target:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "cook_pair_shortfall",
                "message": f"新人×ベテランのペア {achieved_pairs}/{pair_target}回（未達）",
            })

    # ------------------------------------------------------------------
    # 新人オンボーディング（依頼文36→38）の同伴実績と未達警告
    #   解から新人 n の「教育出勤日（候補日のうち先頭3出勤日）」を特定し、各日に
    #   【新人と同一のシフト記号】でベテランが勤務していたかを数える（依頼文38）。
    #   同一記号で同伴できなかった出勤日が1日でもあれば未達警告を出す。
    # ------------------------------------------------------------------
    for n, cand in onboarding_targets:
        name = staff_by_id[n].get("name", f"staff{n}")
        accompanied = 0
        edu_worked = 0
        for d in cand:
            if edu_worked >= ONBOARD_DAYS:
                break
            # 新人 n がその日に入っている記号
            new_syms = [a for a in cook_working if solver.value(x[n, d, a]) == 1]
            if not new_syms:
                continue
            edu_worked += 1
            # 同一記号にベテランがいるか
            same_sym_vet = any(
                solver.value(x[v, d, a]) == 1
                for a in new_syms for v in vet_ids
            )
            if same_sym_vet:
                accompanied += 1
        if edu_worked - accompanied > 0:
            warnings_data.append({
                "date": all_dates[0].strftime("%Y-%m-%d"),
                "warning_type": "cook_onboarding_shortfall",
                "message": f"新人{name}：教育期間ベテラン同伴（同一時間帯） {accompanied}/{ONBOARD_DAYS}日（未達）",
            })

    return shifts_data, warnings_data


# ===========================================================================
# ユーティリティ
# ===========================================================================
def _get_week_ranges(all_dates: list[datetime.date]) -> list[list[int]]:
    """
    月内の日付リストを「月曜~日曜」の週単位に分割し、
    各週を日付インデックスのリストとして返す。
    """
    weeks = []
    current_week = []

    for d_idx, dt in enumerate(all_dates):
        current_week.append(d_idx)
        if dt.weekday() == 6:  # 日曜で週を区切る
            weeks.append(current_week)
            current_week = []

    if current_week:
        weeks.append(current_week)

    return weeks
