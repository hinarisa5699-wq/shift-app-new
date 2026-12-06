"""ハウスの訪問（カイポケ予定）を、その日の出勤者で全部回せるように組む（2026-12-06 依頼）。

- 朝8:00/8:20 の訪問は早番の人が行く
- それ以外の訪問は、訪問OKの人が時間の合う勤務（午前訪問・午後訪問・早番・遅番など）で行く
- 同じ人が同じ時間に2か所へは行かない
- 担当が付かない訪問・ホールが2人を切る時間は警告に出す
- 休憩が自分の訪問に重ならない
"""
import datetime

import kiroku
from solver import generate_shift, _to_minutes

YEAR, MONTH = 2026, 8
VISIT_DAYS = [0, 1, 2, 3, 4, 5]


def _staff(staff_id, can_visit):
    return {
        "id": staff_id, "name": f"s{staff_id}", "employment_type": "常勤",
        "can_visit": can_visit, "max_consecutive_days": 5, "max_days_per_week": 5,
        "min_days_per_week": 0, "available_days": [0, 1, 2, 3, 4, 5, 6],
        "available_time_slots": "full_day", "fixed_days_off": [], "staff_group": "care",
        "gender": "female", "has_phone_duty": False,
        "qualification_ids": [], "qualification_names": [],
        "qualification_codes": ["care_worker"],
        "weekend_constraint": "", "holiday_ng": False,
    }


def _settings(visits):
    return {
        "min_day_service": 1, "min_visit_am": 0, "min_visit_pm": 0,
        "closed_days": [6], "visit_operating_days": VISIT_DAYS,
        "min_cooking_staff": 0, "min_cooking_overlap": 0, "placement_rules": [],
        "cooking_combo_rules": [], "min_staff_at_9": 1, "min_staff_at_15": 1,
        "max_day_service": 6, "min_early_staff": 1, "min_late_staff": 1,
        "house_visits": visits,
    }


def _visits():
    out = []
    for day in range(1, 32):
        dt = datetime.date(YEAR, MONTH, day)
        if dt.weekday() == 6:
            continue
        out.append({"date": dt, "start": 480, "end": 500, "label": "木藤様"})
        out.append({"date": dt, "start": 500, "end": 520, "label": "水越様"})
        out.append({"date": dt, "start": 620, "end": 660, "label": "木藤様"})
        out.append({"date": dt, "start": 630, "end": 660, "label": "合志様"})
        out.append({"date": dt, "start": 840, "end": 880, "label": "水越様"})
        out.append({"date": dt, "start": 1020, "end": 1040, "label": "水越様"})
    return out


def test_every_house_visit_gets_someone_working():
    care = [_staff(i, True) for i in range(1, 6)] + [_staff(i, False) for i in range(6, 12)]
    visits = _visits()
    shifts, warnings = generate_shift(YEAR, MONTH, care, [], [], _settings(visits))

    uncovered = [w for w in warnings if w["warning_type"] == "house_visit_uncovered"]
    assert uncovered == [], uncovered[:5]

    work = {(s["date"], s["staff_id"]): s for s in shifts}
    busy = {}
    for v in visits:
        sid = v.get("assigned_staff_id")
        assert sid is not None, v
        d = v["date"].strftime("%Y-%m-%d")
        it = work.get((d, sid))
        assert it is not None and it["assignment"] != "off", (v, it)
        if v["start"] < 510:
            assert it["assignment"] == "early", (v, it)   # 朝の訪問は早番
        for s0, e0 in busy.get((d, sid), []):
            assert not (s0 < v["end"] and v["start"] < e0), ("同じ時間に2か所", v)
        busy.setdefault((d, sid), []).append((v["start"], v["end"]))
        # 休憩が自分の訪問にかからない
        b = it.get("break_start")
        if b:
            bs = _to_minutes(b)
            assert not (bs < v["end"] and v["start"] < bs + 60), (v, it)


def test_uncovered_visit_is_warned():
    # 訪問OKの人がいないと、朝以外の訪問は担当が付かず警告に出る
    care = [_staff(i, False) for i in range(1, 10)]
    dt = datetime.date(YEAR, MONTH, 3)
    visits = [{"date": dt, "start": 630, "end": 660, "label": "合志様"}]
    _, warnings = generate_shift(YEAR, MONTH, care, [], [], _settings(visits))
    msgs = [w["message"] for w in warnings if w["warning_type"] == "house_visit_uncovered"]
    assert msgs == ["訪問の担当がいません: 10:30 合志様"], msgs


def test_house_care_visits_from_kiroku_rows():
    rows = [
        {"id": "1", "日付": "2027-01-05", "氏名": "木藤 慧", "種別": "訪介",
         "開始": "08:00", "終了": "08:20", "内容": "身体介護", "担当": "前原多恵子"},
        {"id": "2", "日付": "2027-01-05", "氏名": "山田花子", "種別": "訪看",
         "開始": "10:00", "終了": "10:30", "内容": "訪問看護", "担当": "池田友子"},
        {"id": "3", "日付": "2027-01-05", "氏名": "安藝健治", "種別": "",
         "開始": "8:30", "終了": "9:10", "内容": "訪問介護", "担当": ""},
        {"id": "4", "日付": "2027-01-05", "氏名": "合志", "種別": "デイ",
         "開始": "", "終了": "", "内容": "アロハデイ", "担当": ""},
    ]
    out = kiroku.house_care_visits(rows)
    assert [(v["start"], v["end"], v["label"]) for v in out] == [
        (480, 500, "木藤 慧様"), (510, 550, "安藝健治様")]


def test_weekly_hour_limit_is_kept():
    """週の上限時間（休憩を除く）をこえないように組む（2026-12-06 依頼「郡さんは週20時間以内」）。"""
    care = [_staff(i, True) for i in range(1, 6)] + [_staff(i, False) for i in range(6, 12)]
    limited = care[-1]
    limited["max_hours_per_week"] = 20
    limited["min_days_per_week"] = 3   # 週3日入れたがる人でも20時間に収める
    shifts, warnings = generate_shift(YEAR, MONTH, care, [], [], _settings([]))
    from solver import _WORK_MINUTES
    per_week = {}
    for it in shifts:
        if it["staff_id"] != limited["id"] or it["assignment"] in ("off", ""):
            continue
        d = datetime.date.fromisoformat(it["date"])
        wk = d.isocalendar()[1]
        per_week[wk] = per_week.get(wk, 0) + _WORK_MINUTES.get(it["assignment"], 0)
    assert per_week, "出勤が無い"
    assert max(per_week.values()) <= 20 * 60, per_week
    assert not [w for w in warnings if w["warning_type"] == "weekly_hours_over"]
