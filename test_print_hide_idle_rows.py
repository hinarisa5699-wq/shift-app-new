"""前半・後半の印刷（Excel・PDF）で、その期間に何も入っていない職員の行を出さないテスト。

ユーザー依頼 2026-12-23:
  「印刷用（エクセル・PDF）で、その表の期間に1日も入っていない職員の行を出さないでほしい。見づらい」
  ・前半・後半それぞれで判定する
  ・「希望休」だけが入っている行は残す → 2026-12-27「行にない人は印刷に乗らないようにして」で、希望休だけの行も出さないに変更
  ・画面の表示は今のまま
"""
import io
import uuid
from datetime import date

from openpyxl import load_workbook

from test_generate_endpoint import _make_app, _login

YEAR, MONTH = 2027, 1


def _setup(tmp_path, monkeypatch):
    flask_app = _make_app(tmp_path, monkeypatch)
    from models import db, Staff, GeneratedShift, DayOffRequest

    with flask_app.app_context():
        Staff.query.delete()
        work = Staff(name="前半だけ勤務", job_category="caregiver", staff_group="care")
        offreq = Staff(name="後半希望休だけ", job_category="caregiver", staff_group="care")
        idle = Staff(name="ずっと空き", job_category="caregiver", staff_group="care")
        db.session.add_all([work, offreq, idle])
        db.session.flush()
        gid = str(uuid.uuid4())
        db.session.add(GeneratedShift(generation_id=gid, date=date(YEAR, MONTH, 5),
                                      staff_id=work.id, assignment="day_pattern1"))
        db.session.add(DayOffRequest(staff_id=offreq.id, date=date(YEAR, MONTH, 20)))
        db.session.commit()
    client = flask_app.test_client()
    _login(client, "admin", "testpass")
    return client, gid


def _visible_names(xlsx_bytes):
    ws = load_workbook(io.BytesIO(xlsx_bytes)).active
    shown, hidden = [], []
    for r in range(1, ws.max_row + 1):
        v = ws.cell(row=r, column=1).value
        if v in ("前半だけ勤務", "後半希望休だけ", "ずっと空き"):
            (hidden if ws.row_dimensions[r].hidden else shown).append(v)
    return shown, hidden


def _pdf_text(pdf_bytes):
    import fitz
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    return "".join(p.get_text() for p in doc).replace("\n", "")


def test_half_excel_hides_idle_rows(tmp_path, monkeypatch):
    client, gid = _setup(tmp_path, monkeypatch)
    res = client.get(f"/api/export/{gid}/excel?group=care&half=first")
    shown, hidden = _visible_names(res.data)
    assert shown == ["前半だけ勤務"]
    assert sorted(hidden) == ["ずっと空き", "後半希望休だけ"]

    res = client.get(f"/api/export/{gid}/excel?group=care&half=second")
    shown, hidden = _visible_names(res.data)
    assert shown == []   # 希望休だけの行も出さない（2026-12-27）
    assert sorted(hidden) == ["ずっと空き", "前半だけ勤務", "後半希望休だけ"]


def test_half_pdf_hides_idle_rows(tmp_path, monkeypatch):
    client, gid = _setup(tmp_path, monkeypatch)
    text = _pdf_text(client.get(f"/api/export/{gid}/pdf?group=care&half=first").data)
    assert "前半だけ勤務" in text
    assert "ずっと空き" not in text and "後半希望休だけ" not in text

    text = _pdf_text(client.get(f"/api/export/{gid}/pdf?group=care&half=second").data)
    assert "後半希望休だけ" not in text   # 希望休だけの行も出さない（2026-12-27）
    assert "ずっと空き" not in text and "前半だけ勤務" not in text


def test_hidden_rows_still_upload(tmp_path, monkeypatch):
    """行は消さずに隠すだけなので、そのExcelを取り込み直しても受け付ける。"""
    client, gid = _setup(tmp_path, monkeypatch)
    xlsx = client.get(f"/api/export/{gid}/excel?group=care&half=first").data
    from export import parse_uploaded_shift_excel
    parsed = parse_uploaded_shift_excel(xlsx, group="care", half="first")
    assert sorted(parsed["staff_names"]) == ["ずっと空き", "前半だけ勤務", "後半希望休だけ"]


def test_full_month_excel_keeps_all_rows(tmp_path, monkeypatch):
    """1か月全部のExcelは今までどおり全員の行を出す。"""
    client, gid = _setup(tmp_path, monkeypatch)
    wb = load_workbook(io.BytesIO(client.get(f"/api/export/{gid}/excel").data))
    ws = wb["介護スタッフ"] if "介護スタッフ" in wb.sheetnames else wb.worksheets[0]
    hidden = [ws.cell(row=r, column=1).value for r in range(1, ws.max_row + 1)
              if ws.row_dimensions[r].hidden]
    assert hidden == []
