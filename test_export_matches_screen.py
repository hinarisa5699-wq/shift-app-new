"""印刷用（Excel/CSV/PDF）が画面と同じ内容になるか・希望休/勤務曜日の警告のテスト。

ユーザー指摘 2026-12-21:
  ①「シフトの内容は画面上では直っているのに、印刷用（エクセル・PDF）は古い内容のまま」
     → 印刷用は生成IDで絞っていたため、同じ月に生成IDの違う行（再作成で残した
       固定・役員の行、手で足したマス）が抜け落ちていた。
  ②「希望休や通常の勤務曜日が反映されていない」
     （手倉森さんの勤務曜日 月火金土、俣野さんの 1/1〜1/3 休み希望）
     → 作成後の希望休・手直し・固定の職員はチェックされず、警告も出なかった。
"""
import uuid
from datetime import date

from test_generate_endpoint import _make_app, _login

YEAR, MONTH = 2027, 1


def _seed(flask_app):
    from models import db, Staff, GeneratedShift, DayOffRequest

    with flask_app.app_context():
        Staff.query.delete()
        a = Staff(name="職員あ", job_category="caregiver", staff_group="care")
        # 勤務できる曜日は 月・火・金・土（0,1,4,5）
        b = Staff(name="職員い", job_category="caregiver", staff_group="care",
                  available_days="0,1,4,5")
        db.session.add_all([a, b])
        db.session.flush()
        old, new = str(uuid.uuid4()), str(uuid.uuid4())
        # 同じ月に生成IDの違う行が混ざっている
        db.session.add(GeneratedShift(generation_id=old, date=date(YEAR, MONTH, 1),
                                      staff_id=a.id, assignment="day_pattern1"))
        db.session.add(GeneratedShift(generation_id=new, date=date(YEAR, MONTH, 4),
                                      staff_id=b.id, assignment="day_pattern1"))
        # 1/6(水) は 職員い の出られない曜日
        db.session.add(GeneratedShift(generation_id=new, date=date(YEAR, MONTH, 6),
                                      staff_id=b.id, assignment="day_pattern1"))
        # 1/1 は 職員あ の休み希望（作成後に登録された想定）
        db.session.add(DayOffRequest(staff_id=a.id, date=date(YEAR, MONTH, 1)))
        db.session.commit()
        return {"a": a.id, "b": b.id, "old": old, "new": new}


def _client(tmp_path, monkeypatch):
    flask_app = _make_app(tmp_path, monkeypatch)
    ids = _seed(flask_app)
    client = flask_app.test_client()
    _login(client, "admin", "testpass")
    return flask_app, client, ids


def test_export_includes_rows_of_other_generation(tmp_path, monkeypatch):
    _app, client, ids = _client(tmp_path, monkeypatch)
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    assert len(j["shifts"]) == 3
    # どちらの生成IDでダウンロードしても、画面と同じ3件が載る
    for gid in (ids["old"], ids["new"], j["generation_id"]):
        csv = client.get(f"/api/export/{gid}/csv").get_data(as_text=True)
        line_a = next(l for l in csv.splitlines() if l.startswith("職員あ,"))
        line_b = next(l for l in csv.splitlines() if l.startswith("職員い,"))
        assert line_a.rstrip().endswith(",1"), line_a
        assert line_b.rstrip().endswith(",2"), line_b


def test_screen_uses_newest_generation_id(tmp_path, monkeypatch):
    _app, client, ids = _client(tmp_path, monkeypatch)
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    assert j["generation_id"] == ids["new"]


def test_export_is_not_cached(tmp_path, monkeypatch):
    _app, client, ids = _client(tmp_path, monkeypatch)
    for url in (f"/api/export/{ids['new']}/csv", f"/api/export/{ids['new']}/excel",
                f"/api/shifts/{YEAR}/{MONTH}"):
        res = client.get(url)
        assert res.status_code == 200
        assert "no-store" in res.headers.get("Cache-Control", "")


def test_conflict_warnings_on_screen_and_export(tmp_path, monkeypatch):
    _app, client, ids = _client(tmp_path, monkeypatch)
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    msgs = [w["message"] for w in j["warnings"]]
    assert any("希望休の日に勤務" in m and "職員あ" in m and "1/1" in m for m in msgs), msgs
    assert any("出られない曜日" in m and "職員い" in m and "1/6" in m for m in msgs), msgs
    # 1/4(月) は勤務できる曜日なので警告しない
    assert not any("職員い" in m and "1/4" in m for m in msgs), msgs

    # 全月のエクセルの「警告一覧」シートにも出る
    import io
    from openpyxl import load_workbook
    res = client.get(f"/api/export/{ids['new']}/excel")
    wb = load_workbook(io.BytesIO(res.data))
    assert "警告一覧" in wb.sheetnames
    texts = [str(c.value) for row in wb["警告一覧"].iter_rows() for c in row if c.value]
    assert any("希望休の日に勤務" in t for t in texts), texts
    assert any("出られない曜日" in t for t in texts), texts


def test_fixed_staff_also_checked(tmp_path, monkeypatch):
    """「固定」にした職員も警告の対象。"""
    flask_app, client, ids = _client(tmp_path, monkeypatch)
    from models import db, ShiftFix
    with flask_app.app_context():
        db.session.add(ShiftFix(staff_id=ids["b"], year=YEAR, month=MONTH))
        db.session.commit()
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    assert any("出られない曜日" in w["message"] and "職員い" in w["message"]
               for w in j["warnings"])


def test_extra_workable_date_not_warned(tmp_path, monkeypatch):
    """振替出勤（追加）で登録した日は、曜日が違っても警告しない。"""
    flask_app, client, ids = _client(tmp_path, monkeypatch)
    from models import db, Staff, StaffWorkableDate
    with flask_app.app_context():
        st = db.session.get(Staff, ids["b"])
        st.workable_dates_mode = "extra"
        db.session.add(StaffWorkableDate(staff_id=ids["b"], date=date(YEAR, MONTH, 6)))
        db.session.commit()
    j = client.get(f"/api/shifts/{YEAR}/{MONTH}").get_json()
    assert not any("職員い" in w["message"] and "1/6" in w["message"]
                   for w in j["warnings"])
