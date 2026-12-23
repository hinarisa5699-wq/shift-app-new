"""
models.py — SQLAlchemy データベースモデル定義
介護シフト自動作成アプリ
"""

from datetime import datetime
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


def format_jst(value):
    """登録日時を画面用の文字列にする（例: "2026/09/13 14:05"）。空なら ""。

    保存しているのは JST の wall-clock（app.py の _now_jst）なので、
    ここでは時差の計算はしない。
    """
    if not value:
        return ""
    return value.strftime("%Y/%m/%d %H:%M")


def parse_weekdays(raw):
    """"0,3,5" のような曜日文字列を {0, 3, 5} にする。読めない値は捨てる。"""
    return {
        int(x) for x in str(raw or "").split(",")
        if x.strip().isdigit() and 0 <= int(x) <= 6
    }


class Staff(db.Model):
    """職員マスタ"""
    __tablename__ = "staff"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(100), nullable=False)  # 氏名
    employment_type = db.Column(
        db.String(20), default="常勤"
    )  # "常勤", "時短正社員", "パート", "管理者"
    can_visit = db.Column(
        db.Boolean, default=False
    )  # True=デイ+訪問兼務可, False=デイのみ
    max_consecutive_days = db.Column(db.Integer, default=5)  # 連勤上限
    max_days_per_week = db.Column(db.Integer, default=5)  # 週勤務日数上限
    min_days_per_week = db.Column(db.Integer, default=0)  # 週勤務日数下限（0=制約なし）
    available_days = db.Column(
        db.String(50), default="0,1,2,3,4,5,6"
    )  # 勤務可能曜日 (0=月〜6=日, カンマ区切り)
    available_time_slots = db.Column(
        db.String(20), default="full_day"
    )  # "full_day", "am_only", "pm_only"
    fixed_days_off = db.Column(
        db.String(50), default=""
    )  # 固定休曜日 (カンマ区切り)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    staff_group = db.Column(
        db.String(20), default="care", nullable=False
    )  # "care" = ケアスタッフ, "cooking" = 調理スタッフ
    has_phone_duty = db.Column(
        db.Boolean, default=False
    )  # True = 電話当番対象者（★マーク表示）
    gender = db.Column(db.String(10), default="", nullable=False)
    # "" = 未設定, "male" = 男性, "female" = 女性
    weekend_constraint = db.Column(db.String(20), default="", nullable=False)
    # "" = 制約なし, "one_off" = 土日どちらかは休み（毎週）
    holiday_ng = db.Column(db.Boolean, default=False)
    # True = 祝日は出勤不可
    on_leave = db.Column(db.Boolean, default=False, nullable=False)
    # True = 休職中（シフト生成・オンコールの対象外。一覧には残しバッジ表示）
    required_days = db.Column(db.String(50), default="", nullable=False)
    # 必ず出勤する曜日 (0=月〜6=日, カンマ区切り)。休業日・休み希望の日は除く。
    #   ユーザー依頼 2026-08:「内田さんは水曜日必須」
    oncall_when_off_ok = db.Column(db.Boolean, default=False, nullable=False)
    # True = 出勤していない日でもオンコール（電話当番）を持てる（例外扱い）。
    #   既定は「出勤している職員しか電話を持ち帰れない」（ユーザー依頼 2026-08）。
    workable_dates_mode = db.Column(db.String(10), default="only", nullable=False)
    # 出勤可能日(StaffWorkableDate)の扱い（ユーザー依頼 2026-08）
    #   "only"  = 登録した日しか出勤しない（従来動作・スポット勤務者向け）
    #   "extra" = 通常のシフト作成に加えて、登録した日は必ず出勤する（振替出勤向け）
    retired = db.Column(db.Boolean, default=False, nullable=False)
    retired_date = db.Column(db.Date, nullable=True)
    # 退職月（その月までのシフトには表示し、翌月から対象外にする）。
    #   空欄のまま retired=True なら、その時点から一切表示しない。
    #   ユーザー依頼 2026-08:「退職月を入れて、退職前は見れるように」。
    # True = 退職（在籍していない）。シフト生成・オンコール・閲覧画面・印刷の対象外。
    #   過去のシフト履歴は残すため、職員データ自体は削除しない
    #   （ユーザー依頼 2026-08:「シフト閲覧にやめた人がいっぱい出る」）。
    display_order = db.Column(db.Integer, default=0, nullable=False)
    # 一覧・シフト表・印刷での並び順（小さいほど上）。同じ値なら登録順(id)。
    #   ユーザー依頼 2026-08:「（食事カードと）この順番で並べて」。

    # --- 職員ごとのログイン（ユーザー依頼 2026-08:「パスワード1人ずつにしたら？」）---
    login_id = db.Column(db.String(50), default="", nullable=False)
    # 閲覧アプリのログインID。空＝この職員はログインできない。
    #   共通パスワードだと退職者を締め出せないため、1人1アカウントにした。
    login_password_hash = db.Column(db.String(255), default="", nullable=False)
    # パスワード（ハッシュ）。空＝未発行＝ログイン不可。
    login_password_set_at = db.Column(db.DateTime, nullable=True)
    # パスワードを発行した日時（管理画面に「発行済み/未発行」を出すため）。

    backup_only = db.Column(db.Boolean, default=False, nullable=False)
    # True = 応援（人手が本当に足りないときだけ入れる）。
    #   ユーザー依頼 2026-08:「ヘルパーステーションヘルプは人数本当に足りないときに入れます」。
    oncall_only = db.Column(db.Boolean, default=False, nullable=False)
    # True = オンコール（電話当番）のみ担当。出勤シフトは一切割り当てない
    # （ユーザー依頼 2026-08: 「前垣茜はオンコールのみ当番」）。
    public_holiday_count = db.Column(db.Integer, default=0, nullable=False)
    # 月の公休日数（=勤務以外の日数の目標。0=指定なし＝制約なし）。ソフトで==Nを目指す。
    max_hours_per_week = db.Column(db.Integer, default=0, nullable=False)
    # 週の上限時間（休憩を除いた働く時間。0=指定なし）。2026-12-06 依頼「郡さんは週20時間以内」。
    google_ics_url = db.Column(db.String(500), default="", nullable=False)
    # Googleカレンダーの限定公開URL（iCal形式）。空＝連携なし。
    #   ユーザー依頼 2026-08:「前垣茜のみGoogleカレンダー連動して」。
    #   名前で判定せず「URLを入れた職員だけ」を取り込み対象にする（読み取り専用）。
    kiroku_import = db.Column(db.Boolean, default=False, nullable=False)
    count_as_care = db.Column(db.Boolean, default=False, nullable=False)
    # True = 看護師でも介護の配置人数（デイ人数・介護人数）に数える
    #   （ユーザー依頼 2026-11:「大山さんいれて」）。看護師としての配置はそのまま。
    # True = アロハハウスアプリ（カイポケから同期した予定）の「担当」にこの職員の
    #   フルネームがある予定を、スケジュール欄に取り込む（ユーザー依頼 2026-10: 池田友子）。

    # --- 追加カラム (v3) ---
    job_category = db.Column(db.String(20), default="caregiver", nullable=False)
    # 区分: "cooking" = 調理, "nurse_rehab" = 看護師・リハ, "caregiver" = 介護職員
    # ※ staff_group(care/cooking) は job_category から自動連動する（調理→cooking, それ以外→care）
    role = db.Column(db.String(20), default="", nullable=False)
    # 役割: "" = なし, "manager" = 管理者, "sekinin" = サ責, "sekinin_assist" = サ責補佐,
    #       "executive" = 役員
    can_bath_assist = db.Column(db.Boolean, default=False)
    # True = 入浴介助可
    work_start_time = db.Column(db.String(5), default="", nullable=False)  # "HH:MM" 空欄可
    work_end_time = db.Column(db.String(5), default="", nullable=False)    # "HH:MM" 空欄可

    # --- 駐車場（依頼文24）---
    car_commute = db.Column(db.Boolean, default=False)  # True = 車通勤（駐車枠が必要）
    parking_slot = db.Column(db.String(10), default="", nullable=False)
    # 固定枠番号（例 "4"/"7"/"8"）。空欄ならローテーション扱い。

    # --- 調理スタッフの経験区分（依頼文28・新人/ベテラン）---
    cooking_experience = db.Column(db.String(10), default="", nullable=False)
    # "" = 未設定, "new" = 新人, "veteran" = ベテラン
    # 調理スタッフのみ意味を持つ。新人×ベテランのペア成立回数（ソフト目標）に使用。

    # --- 初出勤日（依頼文36・任意）---
    first_work_date = db.Column(db.Date, nullable=True)
    # 調理「新人」の教育期間（初出勤から連続3出勤日はベテラン同伴）の起点。
    # 未設定(None)の場合は生成対象月で最初に出勤する日を起点とみなす。

    # リレーション
    day_off_requests = db.relationship(
        "DayOffRequest", backref="staff", lazy=True, cascade="all, delete-orphan"
    )
    workable_dates = db.relationship(
        "StaffWorkableDate", backref="staff", lazy=True, cascade="all, delete-orphan"
    )
    oncall_assignments = db.relationship(
        "OncallAssignment", backref="staff", lazy=True, cascade="all, delete-orphan"
    )
    generated_shifts = db.relationship(
        "GeneratedShift", backref="staff", lazy=True, cascade="all, delete-orphan"
    )
    qualifications = db.relationship(
        "StaffQualification", backref="staff", lazy=True, cascade="all, delete-orphan"
    )
    allowed_patterns = db.relationship(
        "StaffAllowedPattern", backref="staff", lazy=True, cascade="all, delete-orphan"
    )
    plans = db.relationship(
        "StaffPlan", backref="staff", lazy=True, cascade="all, delete-orphan"
    )
    request_submissions = db.relationship(
        "RequestSubmission", backref="staff", lazy=True, cascade="all, delete-orphan"
    )

    def to_dict(self):
        """辞書形式に変換"""
        return {
            "id": self.id,
            "name": self.name,
            "employment_type": self.employment_type,
            "can_visit": self.can_visit,
            "max_consecutive_days": self.max_consecutive_days,
            "max_days_per_week": self.max_days_per_week,
            "min_days_per_week": self.min_days_per_week or 0,
            "available_days": self.available_days,
            "available_time_slots": self.available_time_slots,
            "fixed_days_off": self.fixed_days_off,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "staff_group": self.staff_group,
            "has_phone_duty": self.has_phone_duty,
            "gender": self.gender,
            "weekend_constraint": self.weekend_constraint or "",
            "holiday_ng": self.holiday_ng or False,
            "on_leave": self.on_leave or False,
            "retired": self.retired or False,
            "retired_date": self.retired_date.isoformat() if self.retired_date else None,
            "oncall_only": self.oncall_only or False,
            "backup_only": self.backup_only or False,
            "workable_dates_mode": self.workable_dates_mode or "only",
            "oncall_when_off_ok": self.oncall_when_off_ok or False,
            "required_days": self.required_days or "",
            "public_holiday_count": self.public_holiday_count or 0,
            "max_hours_per_week": getattr(self, "max_hours_per_week", 0) or 0,
            "job_category": self.job_category or "caregiver",
            "count_as_care": bool(getattr(self, "count_as_care", False)),
            "role": self.role or "",
            "can_bath_assist": self.can_bath_assist or False,
            "work_start_time": self.work_start_time or "",
            "work_end_time": self.work_end_time or "",
            "car_commute": self.car_commute or False,
            "parking_slot": self.parking_slot or "",
            "cooking_experience": self.cooking_experience or "",
            "first_work_date": self.first_work_date.isoformat() if self.first_work_date else None,
        }


class DayOffRequest(db.Model):
    """休み希望"""
    __tablename__ = "day_off_request"

    id = db.Column(db.Integer, primary_key=True)
    staff_id = db.Column(
        db.Integer, db.ForeignKey("staff.id"), nullable=False
    )
    date = db.Column(db.Date, nullable=False)  # 休み希望日
    # いつ登録したか（JST wall-clock）。ユーザー依頼 2026-09:「登録したら登録日時も出るように」。
    #   以前から入っている行は空（画面では「—」と出す）。
    created_at = db.Column(db.DateTime, nullable=True)
    # 誰が入れたか: "staff"=職員本人が自分のログインから / "admin"=管理側の画面から
    created_by = db.Column(db.String(10), nullable=False, default="admin")

    def to_dict(self):
        """辞書形式に変換"""
        return {
            "id": self.id,
            "staff_id": self.staff_id,
            "date": self.date.isoformat(),
            "created_at": format_jst(self.created_at),
            "created_by": self.created_by or "admin",
        }


class StaffWorkableDate(db.Model):
    """出勤可能日（whitelist）
    エントリがある職員 → 指定された日付のみ出勤可（それ以外は休み）。
    エントリが無い職員 → 制約なし（従来通り全日出勤可能）。
    シフト生成では Staff.workable_dates_mode に従って適用する
    （only=登録日のみ出勤 / extra=通常のシフトに加えて必ず出勤）。
    """
    __tablename__ = "staff_workable_date"

    id = db.Column(db.Integer, primary_key=True)
    staff_id = db.Column(
        db.Integer, db.ForeignKey("staff.id"), nullable=False
    )
    date = db.Column(db.Date, nullable=False)  # 出勤可能日
    # いつ登録したか（JST wall-clock）。以前から入っている行は空。
    created_at = db.Column(db.DateTime, nullable=True)
    # 誰が入れたか: "staff"=職員本人 / "admin"=管理側
    created_by = db.Column(db.String(10), nullable=False, default="admin")

    __table_args__ = (
        db.UniqueConstraint("staff_id", "date", name="uq_staff_workable_date"),
    )

    def to_dict(self):
        """辞書形式に変換"""
        return {
            "id": self.id,
            "staff_id": self.staff_id,
            "date": self.date.isoformat(),
            "created_at": format_jst(self.created_at),
            "created_by": self.created_by or "admin",
        }


class OncallAssignment(db.Model):
    """オンコール（電話当番）割り当て
    1日1名。出勤の有無と独立して割り当てる（休みの担当者も対象）。
    生成IDごとに保持し、同月再生成で置き換える。
    """
    __tablename__ = "oncall_assignment"

    id = db.Column(db.Integer, primary_key=True)
    generation_id = db.Column(db.String(36), nullable=False)
    date = db.Column(db.Date, nullable=False)
    staff_id = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False)

    __table_args__ = (
        db.UniqueConstraint("generation_id", "date", name="uq_oncall_gen_date"),
    )

    def to_dict(self):
        """辞書形式に変換"""
        return {
            "id": self.id,
            "generation_id": self.generation_id,
            "date": self.date.isoformat(),
            "staff_id": self.staff_id,
            "staff_name": self.staff.name if self.staff else None,
        }


class ParkingSlot(db.Model):
    """駐車枠マスタ（依頼文24）
    車通勤者に割り当てる枠番号の一覧（初期値 4/7/8）。後から編集できる。
    """
    __tablename__ = "parking_slot"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    slot_number = db.Column(db.String(10), unique=True, nullable=False)  # "4"/"7"/"8"
    display_order = db.Column(db.Integer, default=0)

    def to_dict(self):
        return {
            "id": self.id,
            "slot_number": self.slot_number,
            "display_order": self.display_order or 0,
        }


class ParkingAssignment(db.Model):
    """駐車枠の割り当て（依頼文24）
    生成後に営業日ごと自動で振る。シフト生成(solver)とは独立。
    label は枠番号 or "コイン"（溢れ先）。生成IDごとに保持し同月再生成で置き換える。
    """
    __tablename__ = "parking_assignment"

    id = db.Column(db.Integer, primary_key=True)
    generation_id = db.Column(db.String(36), nullable=False)
    date = db.Column(db.Date, nullable=False)
    staff_id = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False)
    label = db.Column(db.String(20), nullable=False)  # "4"/"7"/"8" または "コイン"

    __table_args__ = (
        db.UniqueConstraint("generation_id", "date", "staff_id", name="uq_parking_gen_date_staff"),
    )

    staff = db.relationship("Staff")

    def to_dict(self):
        return {
            "id": self.id,
            "generation_id": self.generation_id,
            "date": self.date.isoformat(),
            "staff_id": self.staff_id,
            "label": self.label,
        }


class ShiftConfirmation(db.Model):
    """シフトの確定記録（月ごと）。同じ月で再確定したら上書き。"""
    __tablename__ = "shift_confirmation"

    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    confirmed_by = db.Column(db.String(50), default="")    # ログインユーザー名
    confirmed_role = db.Column(db.String(20), default="")  # 役割（管理者/サ責/役員）
    confirmed_at = db.Column(db.DateTime, nullable=False)  # 確定日時（JST wall-clock）

    __table_args__ = (
        db.UniqueConstraint("year", "month", name="uq_shift_confirmation_ym"),
    )

    def to_dict(self):
        return {
            "year": self.year,
            "month": self.month,
            "confirmed_by": self.confirmed_by or "",
            "confirmed_role": self.confirmed_role or "",
            "confirmed_at": self.confirmed_at.strftime("%Y/%m/%d %H:%M") if self.confirmed_at else None,
        }


class ShiftFix(db.Model):
    """職員ごとのシフト固定（依頼文28）
    エントリがある (staff_id, year, month) は「固定」＝再生成の対象外。
    既存シフトをそのまま残し、ソルバーの生成対象から除外する。
    解除はエントリ削除で行う。
    """
    __tablename__ = "shift_fix"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    staff_id = db.Column(
        db.Integer, db.ForeignKey("staff.id", ondelete="CASCADE"), nullable=False
    )
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("staff_id", "year", "month", name="uq_shift_fix_staff_ym"),
    )

    def to_dict(self):
        return {
            "id": self.id,
            "staff_id": self.staff_id,
            "year": self.year,
            "month": self.month,
        }


class ShiftSettings(db.Model):
    """シフト条件設定"""
    __tablename__ = "shift_settings"

    id = db.Column(db.Integer, primary_key=True)
    min_day_service = db.Column(db.Integer, default=4)  # デイサービス最低人数
    max_day_service = db.Column(db.Integer, default=0)  # デイサービス最大人数（0=min_day_serviceと同じ）
    min_visit_am = db.Column(db.Integer, default=1)  # 訪問午前最低人数
    min_visit_pm = db.Column(db.Integer, default=1)  # 訪問午後最低人数
    min_dual_assignment = db.Column(
        db.Integer, default=0
    )  # 兼務者最低人数/日
    min_early_staff = db.Column(db.Integer, default=1)  # 早番(7:30-16:30)の配置人数/日
    min_late_staff = db.Column(db.Integer, default=1)   # 遅番(9:30-18:30)の配置人数/日
    closed_days = db.Column(
        db.String(50), default=""
    )  # 休業曜日 (0=月〜6=日, カンマ区切り)
    closed_dates = db.Column(
        db.Text, default="", nullable=False
    )  # 休業日（日付指定・YYYY-MM-DD のカンマ区切り）。主に年末年始用。
    sunday_like_dates = db.Column(
        db.Text, default="", nullable=False
    )  # 日曜と同じ扱いの日（日付指定・YYYY-MM-DD のカンマ区切り）。例: 12/31。
    # closed_days（曜日）と同じ扱いで、その日は介護・調理とも全員 off になる。

    # --- 階別の営業曜日 (0=月〜6=日, カンマ区切り) ---
    #   これが設定の「正」。下の day_service_operating_days / visit_operating_days /
    #   no_day_service_days は保存時にここから自動算出される派生値。
    floor3_day_service_days = db.Column(
        db.String(50), default="1,4,6", nullable=False
    )  # 3階のデイ曜日（既定: 火・金・日）
    floor3_visit_days = db.Column(
        db.String(50), default="0,3", nullable=False
    )  # 3階の訪問曜日（既定: 月・木）
    floor2_day_service_days = db.Column(
        db.String(50), default="0,3,5", nullable=False
    )  # 2階のデイ曜日（既定: 月・木・土）
    floor2_visit_days = db.Column(
        db.String(50), default="1,4", nullable=False
    )  # 2階の訪問曜日（既定: 火・金）
    external_day_service_days = db.Column(
        db.String(50), default="2", nullable=False
    )  # 外部デイの曜日（既定: 水）。内部人員は不要。

    # 下の3列は階別から計算した値の控え（表示・旧コード互換）。
    #   読むときは必ず operating_day_sets() を使うこと。列を直接読むと、
    #   階別を変えずに列だけ書き換えられた古いデータでズレる
    #   （2026-09: 設定では訪問=火金なのに実際は火木に入り続けた原因）。
    visit_operating_days = db.Column(
        db.String(50), default="0,1,3,4"
    )  # 訪問介護の営業曜日（派生値: 2階∪3階の訪問曜日）
    day_service_operating_days = db.Column(
        db.String(50), default="0,1,3,4,5,6", nullable=False
    )  # デイの営業曜日（派生値: 2階∪3階のデイ曜日）
    no_day_service_days = db.Column(
        db.String(50), default="2", nullable=False
    )  # デイ利用者がいない曜日。day_service_operating_days の裏返しとして自動保存される
    # この曜日はデイ人員を1名に緩和。外部デイのみの日もここに入る。
    # --- 曜日ごとの介護配置人数（その日出勤する介護職員の総数・看護師/PTは除く）---
    #   "月,火,水,木,金,土,日" の順にカンマ区切りで7個。空欄("")＝その曜日は指定なし。
    #   例 "3,3,3,3,3,2,0" ／ 未設定(空文字)なら従来動作（デイ営業日=デイ人数設定、
    #   デイ非営業日=2名）にフォールバックする。
    viewer_password_hash = db.Column(db.String(255), default="", nullable=False)
    # 役員用（閲覧＋自分の予定の入力だけできる）パスワード
    exec_password_hash = db.Column(db.String(255), default="", nullable=False)
    # 事務用（閲覧＋自分の予定の入力だけできる）パスワード
    office_password_hash = db.Column(db.String(255), default="", nullable=False)
    # 閲覧専用ページ(/view)のパスワード（ハッシュ化して保存。空＝閲覧アカウント無効）
    #   ユーザー依頼 2026-08: Renderの環境変数を触らずに画面から設定できるように。
    shared_viewer_login_enabled = db.Column(db.Boolean, default=True, nullable=False)
    # False = 共通の閲覧アカウント(staff)でのログインを止める。
    #   1人1アカウント（Staff.login_id）に切り替えたあとOFFにすると、
    #   共通パスワードを知っている退職者が入れなくなる（ユーザー依頼 2026-08）。
    oncall_requires_work = db.Column(db.Boolean, default=True, nullable=False)
    # True = オンコールはその日出勤している職員にだけ割り当てる（電話を持ち帰るため）。
    #   職員側の oncall_when_off_ok にチェックがある人は例外として休みでも持てる。

    care_min_by_weekday = db.Column(db.String(50), default="", nullable=False)
    care_max_by_weekday = db.Column(db.String(50), default="", nullable=False)

    min_cooking_staff = db.Column(
        db.Integer, default=1
    )  # 調理スタッフ最低配置人数/日
    min_cooking_overlap = db.Column(
        db.Integer, default=2
    )  # 引き継ぎ時間帯の重複人数 (12:00-13:00)
    # 朝食なし期間（この期間は朝[6-8]の調理を要求せず ④6-13 を ②8-13 表示に）。"YYYY-MM-DD" 空=無効
    breakfast_off_start = db.Column(db.String(10), default="", nullable=False)
    breakfast_off_end = db.Column(db.String(10), default="", nullable=False)
    am_preferred_gender = db.Column(db.String(10), default="")
    phone_duty_enabled = db.Column(db.Boolean, default=True)
    phone_duty_max_consecutive = db.Column(db.Integer, default=1)

    # 9時・15時の事業所最低在籍人数
    min_staff_at_9 = db.Column(db.Integer, default=4)
    min_staff_at_15 = db.Column(db.Integer, default=4)

    # --- 新規カラム (v2) ---
    male_am_constraint_mode = db.Column(
        db.String(10), default="hard"
    )  # "hard" / "soft" / "off"

    # 依頼文35: 相談員ローテーション(counselor_desk_enabled / counselor_desk_count)は
    #   機能ごと削除。相談員の制御は counselor_care_mode（依頼文32）に一本化。

    # 相談員の介護業務参加モード（依頼文32）: "off"/"soft"/"hard"
    counselor_care_mode = db.Column(db.String(10), default="off", nullable=False)
    # "off"=制限なし(依頼文30の挙動) / "soft"=不足日のみ介護参加(強ペナルティ最小化) /
    # "hard"=相談員は介護業務に一切入らない（相談員業務のみ）。既定は off。

    # 調理：新人×ベテランのペア成立回数の目標値（依頼文28・ソフト目標）
    cooking_pair_target = db.Column(db.Integer, default=0)
    # 当月に「片方=新人・もう片方=ベテラン」の調理日を何回作りたいか。
    # 0 = 無効（ペア目標を課さない）。期間ではなく回数で指定する。

    # 依頼文40: お風呂当番 中介助/外介助の最低人数（0=制約なし＝その役割を割り当てない）
    min_bath_mid = db.Column(db.Integer, default=0)   # 中介助 最低人数/日
    min_bath_out = db.Column(db.Integer, default=0)   # 外介助 最低人数/日
    # 依頼文40: 中介助/外介助 連日回避（交互）モード "off"/"soft"/"hard"（既定 off）
    bath_role_alt_mode = db.Column(db.String(10), default="off", nullable=False)
    # 依頼文40: 早番/遅番 連日回避モード（廃止・列はダミーで残置）
    early_late_alt_mode = db.Column(db.String(10), default="off", nullable=False)
    # 遅番を中介助とするモード "off"/"soft"/"hard"（既定 hard＝従来動作）
    late_as_mid_mode = db.Column(db.String(10), default="hard", nullable=False)
    # 依頼文41-(1): 遅番×オンコール禁止モード "off"/"soft"/"hard"（既定 off）
    late_oncall_mode = db.Column(db.String(10), default="off", nullable=False)
    # 看護師・PT を早番/遅番に入れないか "off"/"hard"（既定 hard＝入れない＝介護職ローテ）
    nurse_early_late_mode = db.Column(db.String(10), default="hard", nullable=False)
    # 依頼文41-(2): 訪問回数の平等化モード "off"/"soft"/"hard"（既定 soft）
    visit_fairness_mode = db.Column(db.String(10), default="soft", nullable=False)
    # 訪問回数の平等化を hard にしたときの spread 上限（max−min ≤ この値）。既定 1。
    visit_fairness_max = db.Column(db.Integer, default=1, nullable=False)
    # 遅番の連日回避モード "off"/"soft"/"hard"（既定 soft＝同一職員が遅番を連日入らない）
    late_consecutive_mode = db.Column(db.String(10), default="soft", nullable=False)
    # 遅番日数の介護スタッフ間平等化モード "off"/"soft"/"hard"（既定 soft）
    late_fairness_mode = db.Column(db.String(10), default="soft", nullable=False)
    # 依頼文42: 早番の連日回避モード "off"/"soft"/"hard"（既定 soft＝同一職員が早番を連日入らない）
    early_consecutive_mode = db.Column(db.String(10), default="soft", nullable=False)
    # 依頼文43: 早番日数の介護スタッフ間平等化モード "off"/"soft"/"hard"（既定 soft）
    early_fairness_mode = db.Column(db.String(10), default="soft", nullable=False)
    # 依頼文43: 早番/遅番平等化を hard にしたときの spread 上限（max−min ≤ この値）。既定 1。
    early_fairness_max = db.Column(db.Integer, default=1, nullable=False)
    late_fairness_max = db.Column(db.Integer, default=1, nullable=False)
    # 依頼文43: オンコール回数の平等化モード "off"/"soft"/"hard"（既定 soft）＋hard時のspread上限。
    oncall_fairness_mode = db.Column(db.String(10), default="soft", nullable=False)
    oncall_fairness_max = db.Column(db.Integer, default=1, nullable=False)
    # 公休日数を法定労働時間ベースで自動算出するか（既定 off）。
    #   ON時、生成する月について各職員の公休日数を次式で自動反映（手入力より優先）:
    #     週所定労働時間 = min(週の勤務日数上限 × 1日の所定労働時間, 40)
    #     所定労働日数(上限) = floor(週所定労働時間 × 暦日数 ÷ 7 ÷ 1日の所定労働時間)
    #     公休数 = 暦日数 − 所定労働日数
    #   ※祝日は労働日扱い（公休に数えない）。
    auto_public_holidays = db.Column(db.Boolean, default=False, nullable=False)
    # 公休自動算出で「祝日も公休に含める」か（既定 False＝祝日は出勤日）
    auto_ph_include_holidays = db.Column(db.Boolean, default=False, nullable=False)
    # 1日の所定労働時間（時間）。公休自動算出に使用。既定 8.0。
    daily_work_hours = db.Column(db.Float, default=8.0, nullable=False)
    # アロハハウスアプリ（入居者記録・GAS）の接続先と合言葉。空＝連携なし。
    #   ユーザー依頼 2026-10:「カイポケから池田友子の予定を、アロハハウスアプリから
    #   シフトへも同期」。リポジトリが公開なので、コードには書かずここに持つ。
    kiroku_gas_url = db.Column(db.String(500), default="", nullable=False)
    kiroku_gas_token = db.Column(db.String(200), default="", nullable=False)

    def operating_day_sets(self):
        """営業曜日を階別の設定から計算する（これが唯一の正）。

        ユーザー依頼 2026-09:「設定で何曜日って決めたら設定どおりして」。
        以前は計算結果を列に保存して、そちらを自動作成が読んでいたため、
        階別を変えずに列だけ書き換わった古いデータだと
        「画面では火・金なのに実際は火・木」という食い違いが起きていた。
        保存列は見ず、毎回ここで計算する。

        戻り値: {"day_service": [...], "visit": [...], "no_day_service": [...]}
                いずれも 0=月〜6=日 の昇順リスト。
        """
        day_service = (parse_weekdays(self.floor3_day_service_days)
                       | parse_weekdays(self.floor2_day_service_days))
        visit = (parse_weekdays(self.floor3_visit_days)
                 | parse_weekdays(self.floor2_visit_days))
        return {
            "day_service": sorted(day_service),
            "visit": sorted(visit),
            # デイ営業日の裏返し（外部デイだけの日もここに入る）
            "no_day_service": [i for i in range(7) if i not in day_service],
        }

    def sync_derived_operating_days(self):
        """控えの3列を階別から計算し直して書き戻す。変わったら True。"""
        sets = self.operating_day_sets()
        new_values = {
            "day_service_operating_days": ",".join(str(i) for i in sets["day_service"]),
            "visit_operating_days": ",".join(str(i) for i in sets["visit"]),
            "no_day_service_days": ",".join(str(i) for i in sets["no_day_service"]),
        }
        changed = False
        for field, value in new_values.items():
            if (getattr(self, field) or "") != value:
                setattr(self, field, value)
                changed = True
        return changed

    def to_dict(self):
        """辞書形式に変換"""
        return {
            "id": self.id,
            "min_day_service": self.min_day_service,
            "min_visit_am": self.min_visit_am,
            "min_visit_pm": self.min_visit_pm,
            "min_dual_assignment": self.min_dual_assignment,
            "min_early_staff": self.min_early_staff if self.min_early_staff is not None else 1,
            "min_late_staff": self.min_late_staff if self.min_late_staff is not None else 1,
            "closed_days": self.closed_days,
            "closed_dates": self.closed_dates or "",
            "sunday_like_dates": getattr(self, "sunday_like_dates", "") or "",
            "floor3_day_service_days": self.floor3_day_service_days or "",
            "floor3_visit_days": self.floor3_visit_days or "",
            "floor2_day_service_days": self.floor2_day_service_days or "",
            "floor2_visit_days": self.floor2_visit_days or "",
            "external_day_service_days": self.external_day_service_days or "",
            # 階別から計算した値を返す（保存列の古い値に引きずられないように）
            "visit_operating_days": ",".join(
                str(i) for i in self.operating_day_sets()["visit"]),
            "day_service_operating_days": ",".join(
                str(i) for i in self.operating_day_sets()["day_service"]),
            "no_day_service_days": ",".join(
                str(i) for i in self.operating_day_sets()["no_day_service"]),
            "oncall_requires_work": (
                self.oncall_requires_work if self.oncall_requires_work is not None else True
            ),
            "care_min_by_weekday": self.care_min_by_weekday or "",
            "care_max_by_weekday": self.care_max_by_weekday or "",
            "min_cooking_staff": self.min_cooking_staff,
            "min_cooking_overlap": self.min_cooking_overlap,
            "breakfast_off_start": self.breakfast_off_start or "",
            "breakfast_off_end": self.breakfast_off_end or "",
            "am_preferred_gender": self.am_preferred_gender,
            "phone_duty_enabled": self.phone_duty_enabled,
            "phone_duty_max_consecutive": self.phone_duty_max_consecutive,
            "min_staff_at_9": self.min_staff_at_9 if self.min_staff_at_9 is not None else 4,
            "min_staff_at_15": self.min_staff_at_15 if self.min_staff_at_15 is not None else 4,
            "male_am_constraint_mode": self.male_am_constraint_mode or "hard",
            "max_day_service": self.max_day_service or 0,
            "counselor_care_mode": self.counselor_care_mode or "off",
            "cooking_pair_target": self.cooking_pair_target or 0,
            "min_bath_mid": self.min_bath_mid if self.min_bath_mid is not None else 0,
            "min_bath_out": self.min_bath_out if self.min_bath_out is not None else 0,
            "bath_role_alt_mode": self.bath_role_alt_mode or "off",
            "late_as_mid_mode": self.late_as_mid_mode or "hard",
            "late_oncall_mode": self.late_oncall_mode or "off",
            "nurse_early_late_mode": self.nurse_early_late_mode or "hard",
            "visit_fairness_mode": self.visit_fairness_mode or "soft",
            "visit_fairness_max": self.visit_fairness_max if self.visit_fairness_max is not None else 1,
            "late_consecutive_mode": self.late_consecutive_mode or "soft",
            "late_fairness_mode": self.late_fairness_mode or "soft",
            "early_consecutive_mode": self.early_consecutive_mode or "soft",
            "early_fairness_mode": self.early_fairness_mode or "soft",
            "early_fairness_max": self.early_fairness_max if self.early_fairness_max is not None else 1,
            "late_fairness_max": self.late_fairness_max if self.late_fairness_max is not None else 1,
            "oncall_fairness_mode": self.oncall_fairness_mode or "soft",
            "oncall_fairness_max": self.oncall_fairness_max if self.oncall_fairness_max is not None else 1,
            "auto_public_holidays": self.auto_public_holidays or False,
            "auto_ph_include_holidays": self.auto_ph_include_holidays or False,
            "daily_work_hours": self.daily_work_hours if self.daily_work_hours is not None else 8.0,
        }


class GeneratedShift(db.Model):
    """生成シフト結果"""
    __tablename__ = "generated_shift"

    id = db.Column(db.Integer, primary_key=True)
    generation_id = db.Column(
        db.String(36), nullable=False
    )  # UUID — 1回の生成で共通のID
    date = db.Column(db.Date, nullable=False)
    staff_id = db.Column(
        db.Integer, db.ForeignKey("staff.id"), nullable=False
    )
    assignment = db.Column(
        db.String(30), nullable=False
    )  # "day_pattern1", "day_pattern3", "cook_early" 等
    shift_pattern_code = db.Column(
        db.String(30), nullable=True
    )  # シフトパターンコード
    is_phone_duty = db.Column(db.Boolean, default=False)
    break_start = db.Column(db.String(5), nullable=True)  # ① 休憩開始時刻 e.g. "12:00"
    counselor_desk_slots = db.Column(db.Text, nullable=True)  # ③ JSON: [0,2] = 事務スロットインデックス（[0,1,2,3]=終日相談）
    visit_slot = db.Column(db.String(5), nullable=True)
    # 訪問へ出る時間帯: "am" / "pm" / None。シフト（デイ等）はそのままで
    #   「その日の午前は訪問へ出る」と表示・集計するために持つ
    #   （ユーザー依頼 2026-08:「元の表示の下へ訪問(午前)を付けたい」）。
    bath_role = db.Column(db.String(5), nullable=True)  # お風呂当番: "中" / "外" / None
    meal_assist = db.Column(db.String(20), nullable=True)  # 食事介助の担当時間帯 e.g. "12:00-13:00" / None
    # 休憩の時刻を画面で手で決めたか（2026-12-22 依頼「早番の休憩を変えられるように」）。
    #   True のあいだは、保存のたびの並べ直しで動かさない。勤務を変えたら False に戻す。
    break_manual = db.Column(db.Boolean, default=False)

    def to_dict(self):
        """辞書形式に変換"""
        import json as _json
        desk_slots = None
        if self.counselor_desk_slots:
            try:
                desk_slots = _json.loads(self.counselor_desk_slots)
            except (ValueError, TypeError):
                pass
        return {
            "id": self.id,
            "generation_id": self.generation_id,
            "date": self.date.isoformat(),
            "staff_id": self.staff_id,
            "assignment": self.assignment,
            "shift_pattern_code": self.shift_pattern_code,
            "is_phone_duty": self.is_phone_duty,
            "break_start": self.break_start,
            "staff_name": self.staff.name if self.staff else None,
            "counselor_desk_slots": desk_slots,
            "visit_slot": self.visit_slot,
            "bath_role": self.bath_role,
            "meal_assist": self.meal_assist,
            "break_manual": bool(self.break_manual),
        }


class ShiftPattern(db.Model):
    """シフトパターン定義"""
    __tablename__ = "shift_pattern"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    code = db.Column(db.String(30), unique=True, nullable=False)
    staff_group = db.Column(db.String(20), nullable=False)  # "care" or "cooking"
    label = db.Column(db.String(50), nullable=False)
    start_time = db.Column(db.String(5), nullable=False)
    end_time = db.Column(db.String(5), nullable=False)
    has_break = db.Column(db.Boolean, default=False)
    break_minutes = db.Column(db.Integer, default=0)
    display_order = db.Column(db.Integer, default=0)
    period = db.Column(db.String(10), default="full")  # "full" / "am" / "pm"
    covers_am = db.Column(db.Boolean, default=True)
    covers_pm = db.Column(db.Boolean, default=True)
    # 調理種類のみ: 調理の充足人数（時間帯カバレッジ）に数えるか。
    #   事務など「調理シフト表には載るが調理はしない」種類は False にする。
    counts_as_cooking = db.Column(db.Boolean, default=True)

    def to_dict(self):
        """辞書形式に変換"""
        return {
            "id": self.id,
            "code": self.code,
            "staff_group": self.staff_group,
            "label": self.label,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "has_break": self.has_break,
            "break_minutes": self.break_minutes,
            "display_order": self.display_order,
            "period": self.period or "full",
            "covers_am": self.covers_am if self.covers_am is not None else True,
            "covers_pm": self.covers_pm if self.covers_pm is not None else True,
            "counts_as_cooking": (
                self.counts_as_cooking if self.counts_as_cooking is not None else True
            ),
        }


class ShiftWarning(db.Model):
    """警告"""
    __tablename__ = "shift_warning"

    id = db.Column(db.Integer, primary_key=True)
    generation_id = db.Column(db.String(36), nullable=False)
    date = db.Column(db.Date, nullable=False)
    warning_type = db.Column(
        db.String(50)
    )  # "understaffed", "no_solution" 等
    message = db.Column(db.String(500))

    def to_dict(self):
        """辞書形式に変換"""
        return {
            "id": self.id,
            "generation_id": self.generation_id,
            "date": self.date.isoformat(),
            "warning_type": self.warning_type,
            "message": self.message,
        }


# ===========================================================================
# 新規テーブル (v2)
# ===========================================================================

class Qualification(db.Model):
    """資格マスタ"""
    __tablename__ = "qualification"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    code = db.Column(db.String(30), unique=True, nullable=False)
    name = db.Column(db.String(50), nullable=False)
    display_order = db.Column(db.Integer, default=0)

    staff_qualifications = db.relationship(
        "StaffQualification", backref="qualification", lazy=True, cascade="all, delete-orphan"
    )

    def to_dict(self):
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "display_order": self.display_order,
        }


class StaffQualification(db.Model):
    """職員×資格 多対多"""
    __tablename__ = "staff_qualification"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    staff_id = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False)
    qualification_id = db.Column(db.Integer, db.ForeignKey("qualification.id"), nullable=False)

    __table_args__ = (
        db.UniqueConstraint("staff_id", "qualification_id", name="uq_staff_qual"),
    )

    def to_dict(self):
        return {
            "id": self.id,
            "staff_id": self.staff_id,
            "qualification_id": self.qualification_id,
        }


class PlacementRule(db.Model):
    """配置ルール（汎用）"""
    __tablename__ = "placement_rule"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(100), nullable=False)
    rule_type = db.Column(
        db.String(30), nullable=False
    )  # "qualification_min" / "gender_min" / "headcount_min"
    target_qualification_ids_json = db.Column(
        db.Text, default="[]"
    )  # JSON: [1, 2] — いずれかの資格を持つ職員が対象
    target_gender = db.Column(
        db.String(10), default=""
    )  # "male" / "female" / ""
    period = db.Column(
        db.String(10), default="all"
    )  # "am" / "pm" / "all"
    time_start = db.Column(db.String(5), default="")  # "09:00" など（将来用）
    time_end = db.Column(db.String(5), default="")  # "16:00" など（将来用）
    min_count = db.Column(db.Integer, default=1)
    is_hard = db.Column(db.Boolean, default=True)
    penalty_weight = db.Column(db.Integer, default=100)
    apply_weekdays = db.Column(
        db.String(50), default="0,1,2,3,4,5,6"
    )  # 適用曜日
    is_active = db.Column(db.Boolean, default=True)

    def to_dict(self):
        import json
        return {
            "id": self.id,
            "name": self.name,
            "rule_type": self.rule_type,
            "target_qualification_ids": json.loads(self.target_qualification_ids_json or "[]"),
            "target_gender": self.target_gender or "",
            "period": self.period or "all",
            "time_start": self.time_start or "",
            "time_end": self.time_end or "",
            "min_count": self.min_count,
            "is_hard": self.is_hard,
            "penalty_weight": self.penalty_weight,
            "apply_weekdays": self.apply_weekdays or "0,1,2,3,4,5,6",
            "is_active": self.is_active,
        }


class StaffAllowedPattern(db.Model):
    """職員ごとの許可アサインメント制限
    エントリがある職員 → そのアサインメントのみ許可（off/cook_off は常に許可）
    エントリがない職員 → 全アサインメント許可（後方互換）
    """
    __tablename__ = "staff_allowed_pattern"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    staff_id = db.Column(db.Integer, db.ForeignKey("staff.id", ondelete="CASCADE"), nullable=False)
    assignment_code = db.Column(db.String(30), nullable=False)

    __table_args__ = (
        db.UniqueConstraint("staff_id", "assignment_code", name="uq_staff_allowed_pattern"),
    )

    def to_dict(self):
        return {
            "id": self.id,
            "staff_id": self.staff_id,
            "assignment_code": self.assignment_code,
        }


class CookingComboRule(db.Model):
    """調理の日単位組み合わせルール"""
    __tablename__ = "cooking_combo_rule"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(100), nullable=False)
    allowed_patterns_json = db.Column(
        db.Text, nullable=False
    )  # JSON: [["cook_early","cook_morning","cook_late"],["cook_late","cook_long"]]
    is_active = db.Column(db.Boolean, default=True)

    def to_dict(self):
        import json
        return {
            "id": self.id,
            "name": self.name,
            "allowed_patterns": json.loads(self.allowed_patterns_json or "[]"),
            "is_active": self.is_active,
        }


class StaffPlan(db.Model):
    """職員一人ひとりの予定（手入力）。

    自動作成の勤務（GeneratedShift）とは別枠で持つ。1日に何件でも入れられるので、
    「9:00-10:00 デイ面接」「10:00-17:00 本社」のように並べて登録できる。
    ユーザー依頼 2026-08:「スケジュールは手入力も可能に。何個でもいれていいように」。

    勤務表そのものは変えないため、確定済みの月でも入れられる。
    """
    __tablename__ = "staff_plan"

    id = db.Column(db.Integer, primary_key=True)
    staff_id = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False)
    date = db.Column(db.Date, nullable=False)
    # "09:00" 形式。空文字は「時間の指定なし」（終日の予定）
    start_time = db.Column(db.String(5), nullable=False, default="")
    end_time = db.Column(db.String(5), nullable=False, default="")
    title = db.Column(db.String(40), nullable=False, default="")
    # 同じ日の並び順（画面で入れた順）
    display_order = db.Column(db.Integer, nullable=False, default=0)
    # "manual" = 画面で手入力したもの / "google" = Googleカレンダーから取り込んだもの。
    #   取り込みは「その月の google 行を消して入れ直す」ので、手入力の行は消えない。
    source = db.Column(db.String(10), nullable=False, default="manual")
    # 取り込み元の予定ID（Googleカレンダーの UID）。手入力は空。
    external_uid = db.Column(db.String(200), nullable=False, default="")

    __table_args__ = (
        db.Index("ix_staff_plan_staff_date", "staff_id", "date"),
    )

    def is_from_google(self):
        """Googleカレンダーから取り込んだ予定か（画面では編集させない）。"""
        return self.source == "google"
    # source="kiroku" はアロハハウスアプリ（カイポケ同期）から取り込んだ予定。
    #   google と同じく画面では編集させず、取り込みのたびに月ごと入れ直す。

    @staticmethod
    def _hm(value):
        """"09:00" → "9:00"（先頭の0を落として見やすくする）"""
        s = (value or "").strip()
        if len(s) == 5 and s[0] == "0":
            return s[1:]
        return s

    def label(self):
        """画面や表に出す1行（例: "9:00-10:00 デイ面接"）。"""
        start = self._hm(self.start_time)
        end = self._hm(self.end_time)
        if start and end:
            span = "{}-{}".format(start, end)
        elif start:
            span = "{}〜".format(start)
        elif end:
            span = "〜{}".format(end)
        else:
            span = ""
        title = (self.title or "").strip()
        return " ".join(x for x in (span, title) if x)

    def to_dict(self):
        return {
            "id": self.id,
            "staff_id": self.staff_id,
            "date": self.date.isoformat(),
            "start_time": self.start_time or "",
            "end_time": self.end_time or "",
            "title": self.title or "",
            "label": self.label(),
            "source": self.source or "manual",
        }


class RequestDeadline(db.Model):
    """希望（休み希望・出勤可能日）の提出締め切り。対象の月ごとに1行。

    ユーザー依頼 2026-09:「締め切り設定できるようにしたい」。
    締め切りを過ぎると職員本人の画面からは追加・削除ができなくなる
    （管理側の画面からは今まで通りいつでも入れられる）。
    行が無い月＝締め切りなし＝いつでも出せる。
    """
    __tablename__ = "request_deadline"

    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False)    # 希望を出す対象の年
    month = db.Column(db.Integer, nullable=False)   # 希望を出す対象の月
    # 締め切り日時（JST wall-clock）。この時刻を過ぎたら締め切り。
    deadline_at = db.Column(db.DateTime, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.UniqueConstraint("year", "month", name="uq_request_deadline_ym"),
    )

    def to_dict(self):
        return {
            "year": self.year,
            "month": self.month,
            "deadline_at": format_jst(self.deadline_at),
            # <input type="datetime-local"> にそのまま入れられる形
            "deadline_input": (
                self.deadline_at.strftime("%Y-%m-%dT%H:%M") if self.deadline_at else ""
            ),
        }


class RequestSubmission(db.Model):
    """希望の「提出」（職員が「この内容で出します」と押した記録）。職員×月で1行。

    ユーザー依頼 2026-09:「希望なしでも 提出ボタン作って」。
    休み希望が0件の人も押せる。これが無いと事務所から見て
    「まだ出していない人」と「希望なしの人」の区別がつかない。

    submitted_at … 提出を押した日時（空＝まだ提出していない）
    changed_at   … 最後に希望を足した／消した日時。
                   submitted_at より後なら「提出後に変えた」＝出し直しが要る。
                   消したときも記録できるよう、件数ではなくここで持つ。
    """
    __tablename__ = "request_submission"

    id = db.Column(db.Integer, primary_key=True)
    staff_id = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    submitted_at = db.Column(db.DateTime, nullable=True)
    changed_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.UniqueConstraint("staff_id", "year", "month",
                            name="uq_request_submission_staff_ym"),
    )

    def needs_resubmit(self):
        """提出したあとに希望を変えたか（＝もう一度出してほしい状態）。"""
        if not self.submitted_at:
            return False
        return bool(self.changed_at) and self.changed_at > self.submitted_at

    def state(self):
        """"none"=未提出 / "submitted"=提出済み / "changed"=提出後に変更"""
        if not self.submitted_at:
            return "none"
        return "changed" if self.needs_resubmit() else "submitted"

    def to_dict(self):
        return {
            "state": self.state(),
            "submitted_at": format_jst(self.submitted_at),
            "changed_at": format_jst(self.changed_at),
        }


def _hhmm_display(value):
    """保存用の「07:30」を画面向けの「7:30」にする（既存のラベル表記に合わせる）。"""
    text = str(value or "")
    return text[1:] if text.startswith("0") else text


def _hhmm_to_minutes(value):
    """「9:30」「09:30」→ 570（分）。読めない値は None。"""
    try:
        hh, mm = str(value or "").split(":")
        return int(hh) * 60 + int(mm)
    except (ValueError, TypeError):
        return None


class WorkTimeSlot(db.Model):
    """勤務時間マスタ（介護看護）。

    ユーザー依頼 2026-09:「勤務時間を追加する場所を作って。時間が流動的に変わるから、
    介護看護 何時から何時、で入れるとシフト作成の場所に出てきて、ドラッグして
    変えられるようにして」。

    ユーザー依頼 2026-09（続き）:「日曜日営業になった。7時半から13時、30分休憩、
    そのあと17時から19時まで。1人の人が担当」。
    → 1日の中でいったん抜ける「中抜け勤務」と休憩時間も持てるようにした。
      2つめの時間帯（start_time2/end_time2）は無ければ従来どおりの通し勤務。

    自動作成（solver）が使う固定パターン（早番・デイ①…）とは別物で、
    ここに登録した時間は「シフトの手直し」パレットの札として出てくる。
    シフトには assignment = "wt_<id>" として保存する。
    """
    __tablename__ = "work_time_slot"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    staff_group = db.Column(db.String(20), default="care", nullable=False)
    label = db.Column(db.String(30), default="", nullable=False)  # 空なら時刻から作る
    start_time = db.Column(db.String(5), nullable=False)  # "09:00"
    end_time = db.Column(db.String(5), nullable=False)    # "15:00"
    # 中抜け勤務の2つめの時間帯（例: 午前 7:30-13:00 のあと 17:00-19:00）。
    #   使わないときは両方 None。片方だけ入ることはない（保存時に検査する）。
    start_time2 = db.Column(db.String(5), nullable=True)
    end_time2 = db.Column(db.String(5), nullable=True)
    break_minutes = db.Column(db.Integer, default=0, nullable=False)  # 休憩（分）
    display_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # 午前／午後どちらに在籍するとみなすかの境目（12:30）。
    #   既存の午前枠 8:30-12:30 ／ 午後枠 13:30-17:30 の間を取った値。
    NOON_MINUTES = 12 * 60 + 30

    @property
    def code(self):
        """シフトに保存するアサインメントコード。"""
        return f"wt_{self.id}"

    @property
    def blocks(self):
        """勤務している時間帯の一覧 [(開始, 終了), ...]。中抜けなら2つ。"""
        out = [(self.start_time, self.end_time)]
        if self.start_time2 and self.end_time2:
            out.append((self.start_time2, self.end_time2))
        return out

    @property
    def is_split(self):
        """中抜け勤務か（1日に2回に分かれているか）。"""
        return len(self.blocks) > 1

    @property
    def time_text(self):
        """時刻の表記。中抜けは「7:30-13:00/17:00-19:00」のように / でつなぐ。"""
        return "/".join(
            f"{_hhmm_display(a)}-{_hhmm_display(b)}" for a, b in self.blocks)

    @property
    def display_label(self):
        """画面・帳票に出す文字。名前を付けていなければ時刻そのもの。"""
        name = (self.label or "").strip()
        return f"{name} {self.time_text}" if name else self.time_text

    @property
    def work_minutes(self):
        """実働の分数（勤務時間の合計から休憩を引いたもの）。読めなければ None。"""
        total = 0
        for start, end in self.blocks:
            s_min, e_min = _hhmm_to_minutes(start), _hhmm_to_minutes(end)
            if s_min is None or e_min is None:
                return None
            total += e_min - s_min
        return max(0, total - (self.break_minutes or 0))

    @property
    def detail_text(self):
        """一覧やマウスを乗せたときに出す説明（中抜け・休憩・実働をそえる）。"""
        base = " ＋ ".join(
            f"{_hhmm_display(a)}〜{_hhmm_display(b)}" for a, b in self.blocks)
        notes = []
        if self.is_split:
            notes.append("中抜け")
        if self.break_minutes:
            notes.append(f"休憩{self.break_minutes}分")
        minutes = self.work_minutes
        if minutes:
            hours, mins = divmod(minutes, 60)
            notes.append(
                "実働"
                + (f"{hours}時間" if hours else "")
                + (f"{mins}分" if mins or not hours else "")
            )
        return f"{base}（{'・'.join(notes)}）" if notes else base

    @property
    def covers_am(self):
        """午前の人数に数えるか（12:30 より前から居る時間帯があるか）。"""
        starts = [_hhmm_to_minutes(start) for start, _end in self.blocks]
        return any(m is not None and m < self.NOON_MINUTES for m in starts)

    @property
    def covers_pm(self):
        """午後の人数に数えるか（12:30 より後まで居る時間帯があるか）。"""
        ends = [_hhmm_to_minutes(end) for _start, end in self.blocks]
        return any(m is not None and m > self.NOON_MINUTES for m in ends)

    def _block_kinds(self):
        """時間帯ごとに「デイ」「訪問」のどちらの人数に数えるかを決める。

        ユーザー依頼 2026-11:「デイ応援の札もデイの人数に数えて」
        「ステーションの人のハウスの訪問は、時間と訪問という札を付けて」。
          - 名前に「訪問」が入り「デイ」が入らない札 … 訪問として数える
          - 「訪問8:00-8:40/デイ応援13:30-15:30」のように / で分けた札は、
            1つめの時間帯を前半の名前、2つめを後半の名前で判断する
          - 名前に「送迎」「ドライバー」が入り「デイ」が入らない札 … どちらにも数えない
          - それ以外（名前に「訪問」が無い札）… 従来どおりデイとして数える
        戻り値: [(開始, 終了, "day" または "visit"), ...]
        """
        name = (self.label or "").split("（")[0]
        parts = name.split("/")
        out = []
        for i, (start, end) in enumerate(self.blocks):
            part = parts[i] if len(self.blocks) > 1 and i < len(parts) else name
            if "訪問" in part and "デイ" not in part:
                kind = "visit"
            elif ("送迎" in part or "ドライバー" in part) and "デイ" not in part:
                # 送迎ドライバーだけの札はデイ・訪問の人数に数えない（2026-11 依頼: 藤田さん送迎）
                kind = "drive"
            else:
                kind = "day"
            out.append((start, end, kind))
        return out

    def _covers(self, kind, half):
        res = False
        for start, end, k in self._block_kinds():
            if k != kind:
                continue
            if half == "am":
                m = _hhmm_to_minutes(start)
                res = res or (m is not None and m < self.NOON_MINUTES)
            else:
                m = _hhmm_to_minutes(end)
                res = res or (m is not None and m > self.NOON_MINUTES)
        return res

    @property
    def counts(self):
        """人数集計での扱い（デイ午前/午後・訪問午前/午後）。"""
        return {
            "day_am": self._covers("day", "am"),
            "day_pm": self._covers("day", "pm"),
            "visit_am": self._covers("visit", "am"),
            "visit_pm": self._covers("visit", "pm"),
        }

    def to_dict(self):
        return {
            "id": self.id,
            "code": self.code,
            "staff_group": self.staff_group,
            "label": self.label or "",
            "start_time": self.start_time,
            "end_time": self.end_time,
            "start_time2": self.start_time2 or "",
            "end_time2": self.end_time2 or "",
            "break_minutes": self.break_minutes or 0,
            "is_split": self.is_split,
            "time_text": self.time_text,
            "display_label": self.display_label,
            "detail_text": self.detail_text,
            "work_minutes": self.work_minutes,
            "display_order": self.display_order or 0,
            "covers_am": self.covers_am,
            "covers_pm": self.covers_pm,
            "counts": self.counts,
        }
