"""アロハハウスアプリ用「職員の1日の予定（時間軸）」の読み取り口。

ユーザー依頼 2026-12-05:「シフト自動作成くんよみこむ更新ボタンおして
よみこんだら時間軸が作成されてほしい　印刷もカイテクも休憩あれば入ってる感じで」
"""
import datetime
import importlib
import uuid


def _load_app(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIFT_APP_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("SHIFT_ADMIN_PASSWORD", "testpass")
    import config as config_module
    import app as app_module
    importlib.reload(config_module)
    app_module = importlib.reload(app_module)
    flask_app = app_module.create_app()
    flask_app.config["WTF_CSRF_ENABLED"] = False
    return app_module, flask_app


def _setup(flask_app):
    from models import db, Staff, ShiftSettings, GeneratedShift, StaffPlan
    with flask_app.app_context():
        s = ShiftSettings.query.first()
        if s is None:
            s = ShiftSettings()
            db.session.add(s)
        s.kiroku_gas_token = "secret"
        ids = {}
        for name, grp in (("俣野陽子", "care"), ("カイテク", "care"), ("池田奈穂子", "cooking"), ("前原多恵子", "care")):
            st = Staff(name=name, employment_type="常勤", staff_group=grp, can_visit=True,
                       max_consecutive_days=5, available_days="0,1,2,3,4,5,6")
            db.session.add(st)
            db.session.flush()
            ids[name] = st.id
        gid = str(uuid.uuid4())
        d = datetime.date(2026, 12, 4)
        db.session.add(GeneratedShift(generation_id=gid, date=d, staff_id=ids["俣野陽子"],
                                      assignment="early", break_start="11:30", visit_slot="am"))
        db.session.add(GeneratedShift(generation_id=gid, date=d, staff_id=ids["カイテク"],
                                      assignment="day_pattern3", break_start=None))
        db.session.add(GeneratedShift(generation_id=gid, date=d, staff_id=ids["池田奈穂子"],
                                      assignment="cooking_3"))
        db.session.add(GeneratedShift(generation_id=gid, date=d, staff_id=ids["前原多恵子"],
                                      assignment="off"))
        db.session.add(StaffPlan(staff_id=ids["前原多恵子"], date=d, start_time="10:00",
                                 end_time="15:30", title="本社 実績"))
        db.session.add(StaffPlan(staff_id=ids["俣野陽子"], date=d, start_time="09:00",
                                 end_time="09:30", title="訪問 木藤様", source="kiroku"))
        db.session.commit()
        return ids


def test_needs_token(tmp_path, monkeypatch):
    _, flask_app = _load_app(tmp_path, monkeypatch)
    _setup(flask_app)
    c = flask_app.test_client()
    assert c.get("/api/kiroku/day-shifts/2026/12").status_code == 403
    assert c.get("/api/kiroku/day-shifts/2026/12?token=wrong").status_code == 403


def test_returns_times_breaks_and_plans(tmp_path, monkeypatch):
    _, flask_app = _load_app(tmp_path, monkeypatch)
    ids = _setup(flask_app)
    c = flask_app.test_client()
    r = c.get("/api/kiroku/day-shifts/2026/12?token=secret",
              headers={"Origin": "https://hinarisa5699-wq.github.io"})
    assert r.status_code == 200
    assert r.headers.get("Access-Control-Allow-Origin") == "https://hinarisa5699-wq.github.io"
    j = r.get_json()
    assert j["ok"]
    day = {x["staff_id"]: x for x in j["days"]["2026-12-04"]}
    m = day[ids["俣野陽子"]]
    assert (m["start"], m["end"], m["break_start"], m["visit_slot"]) == ("7:30", "16:30", "11:30", "am")
    assert "休憩A" in m["text"]
    k = day[ids["カイテク"]]
    assert (k["start"], k["end"]) == ("8:30", "12:30")
    assert day[ids["池田奈穂子"]]["group"] == "cooking"
    assert day[ids["池田奈穂子"]]["start"] == "12:00"
    assert ids["前原多恵子"] not in day or "off" in day[ids["前原多恵子"]]
    plans = j["plans"]["2026-12-04"]
    assert [p["title"] for p in plans] == ["本社 実績"]   # アロハハウスアプリ由来は外す
