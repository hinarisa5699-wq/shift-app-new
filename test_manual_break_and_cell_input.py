"""早番の休憩を変えられる・休憩中のフロアの人数の警告・マスに時間を打ち込む のテスト。

ユーザー依頼:
  2026-12-22「早番の休憩が11:30に固定されているのを、変えられるようにしてほしい」
    ・休憩は 11:30 / 12:30 / 13:30。同時に休憩は2人まで。
    ・休憩中もフロアに2人以上、午前は3人以上（破るなら警告）。
    ・初期値は今までどおり11:30。印刷にも変えた時間が出る。
  2026-12-23「シフトの手直しのタブの量がおおくてさがせない　全員入力で手直し出来るように
              自動作成は登録したもので考える」
"""
import io
import uuid
from datetime import date

from openpyxl import load_workbook

from solver import limit_simultaneous_breaks
from test_generate_endpoint import _make_app, _login

YEAR, MONTH = 2027, 1
D = date(YEAR, MONTH, 5)   # 火曜


def test_manual_break_not_moved_by_rearrange():
    items = [{"assignment": "early", "break_start": "13:30", "break_manual": True},
             {"assignment": "late", "break_start": "12:30"},
             {"assignment": "day_pattern1", "break_start": "12:30"}]
    limit_simultaneous_breaks(items)
    assert items[0]["break_start"] == "13:30"


def test_early_default_still_1130():
    items = [{"assignment": "early", "break_start": "12:30"},
             {"assignment": "late", "break_start": "12:30"}]
    limit_simultaneous_breaks(items)
    assert items[0]["break_start"] == "11:30"


def _setup(tmp_path, monkeypatch, n_day=3):
    flask_app = _make_app(tmp_path, monkeypatch)
    from models import db, Staff, GeneratedShift
    ids = {}
    with flask_app.app_context():
        Staff.query.delete()
        names = ["早番さん"] + [f"デイ{i}さん" for i in range(1, n_day + 1)]
        for nm in names:
            st = Staff(name=nm, job_category="caregiver", staff_group="care")
            db.session.add(st)
            db.session.flush()
            ids[nm] = st.id
        gid = str(uuid.uuid4())
        db.session.add(GeneratedShift(generation_id=gid, date=D, staff_id=ids["早番さん"],
                                      assignment="early", break_start="11:30"))
        for i in range(1, n_day + 1):
            db.session.add(GeneratedShift(generation_id=gid, date=D, staff_id=ids[f"デイ{i}さん"],
                                          assignment="day_pattern1", break_start="12:30"))
        db.session.commit()
    client = flask_app.test_client()
    _login(client, "admin", "testpass")
    return flask_app, client, ids, gid


def _save(client, changes):
    res = client.post("/api/shift/cells", json={"year": YEAR, "month": MONTH, "changes": changes})
    assert res.status_code == 200, res.get_json()


def _row(client, sid):
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    return next(x for x in j["shifts"] if x["staff_id"] == sid and x["date"] == D.isoformat())


def test_set_early_break_kept_after_other_saves(tmp_path, monkeypatch):
    _app, client, ids, _gid = _setup(tmp_path, monkeypatch, n_day=4)
    eid = ids["早番さん"]
    _save(client, [{"date": D.isoformat(), "staff_id": eid, "break_start": "13:30"}])
    r = _row(client, eid)
    assert r["break_start"] == "13:30" and r["break_manual"] is True
    # ほかの人を直して保存しても、手で決めた休憩は動かない
    _save(client, [{"date": D.isoformat(), "staff_id": ids["デイ1さん"], "assignment": "late"}])
    assert _row(client, eid)["break_start"] == "13:30"
    # 「自動」に戻すと、早番はまた11:30
    _save(client, [{"date": D.isoformat(), "staff_id": eid, "break_start": ""}])
    r = _row(client, eid)
    assert r["break_manual"] is False and r["break_start"] == "11:30"


def test_changing_shift_resets_manual_break(tmp_path, monkeypatch):
    _app, client, ids, _gid = _setup(tmp_path, monkeypatch)
    eid = ids["早番さん"]
    _save(client, [{"date": D.isoformat(), "staff_id": eid, "break_start": "13:30"}])
    _save(client, [{"date": D.isoformat(), "staff_id": eid, "assignment": "day_pattern1"}])
    assert _row(client, eid)["break_manual"] is False


def test_break_shows_in_print(tmp_path, monkeypatch):
    _app, client, ids, gid = _setup(tmp_path, monkeypatch, n_day=4)
    _save(client, [{"date": D.isoformat(), "staff_id": ids["早番さん"], "break_start": "13:30"}])
    ws = load_workbook(io.BytesIO(
        client.get(f"/api/export/{gid}/excel?group=care&half=first").data)).active
    row = next(r for r in range(1, ws.max_row + 1) if ws.cell(row=r, column=1).value == "早番さん")
    texts = [str(ws.cell(row=row, column=c).value or "") for c in range(2, ws.max_column + 1)]
    assert any("C" in t and "早番" in t for t in texts), texts


def test_floor_short_warning(tmp_path, monkeypatch):
    """4人のうち2人が11:30から休憩 → 午前（12:00より前）のフロアが2人で、3人に足りない。"""
    _app, client, ids, _gid = _setup(tmp_path, monkeypatch, n_day=3)
    _save(client, [{"date": D.isoformat(), "staff_id": ids["デイ1さん"], "break_start": "11:30"}])
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    msgs = [w["message"] for w in j["warnings"] if w["date"] == D.isoformat()]
    assert any("休憩中のフロアの人数が足りません" in m and "11:30" in m for m in msgs), msgs


def test_too_many_on_break_warning(tmp_path, monkeypatch):
    _app, client, ids, _gid = _setup(tmp_path, monkeypatch, n_day=5)
    _save(client, [{"date": D.isoformat(), "staff_id": ids[f"デイ{i}さん"], "break_start": "13:30"}
                   for i in (1, 2, 3)])
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    msgs = [w["message"] for w in j["warnings"] if w["date"] == D.isoformat()]
    assert any("休憩が同時に3人" in m for m in msgs), msgs


def test_no_floor_warning_when_enough(tmp_path, monkeypatch):
    _app, client, ids, _gid = _setup(tmp_path, monkeypatch, n_day=5)
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    # 早番1人(11:30)・デイ5人(12:30)→ 並べ直す前の保存データでも、11:30はフロア5人
    msgs = [w["message"] for w in j["warnings"]
            if w["date"] == D.isoformat() and "フロア" in w["message"] and "11:30" in w["message"]]
    assert msgs == []


def test_find_or_create_time_slot(tmp_path, monkeypatch):
    flask_app, client, ids, _gid = _setup(tmp_path, monkeypatch)
    from models import db, WorkTimeSlot
    with flask_app.app_context():
        db.session.add(WorkTimeSlot(staff_group="care", label="カイテク",
                                    start_time="08:30", end_time="12:30"))
        db.session.commit()
    r1 = client.post("/api/work-times/find-or-create",
                     json={"start_time": "8:30", "end_time": "12:30", "break_minutes": 0})
    assert r1.status_code == 201
    s1 = r1.get_json()
    assert s1["label"] == ""          # 名前付きの「カイテク」は使わない
    r2 = client.post("/api/work-times/find-or-create",
                     json={"start_time": "08:30", "end_time": "12:30", "break_minutes": 0})
    assert r2.status_code == 200 and r2.get_json()["code"] == s1["code"]   # 2回目は同じ札
    bad = client.post("/api/work-times/find-or-create",
                      json={"start_time": "12:30", "end_time": "8:30"})
    assert bad.status_code == 400
    # 打ち込んだ札をマスに入れられる
    _save(client, [{"date": D.isoformat(), "staff_id": ids["デイ1さん"], "assignment": s1["code"]}])
    assert _row(client, ids["デイ1さん"])["assignment"] == s1["code"]
