"""Web pages and role-protected API routes for the PresenDex prototype."""

import csv
import logging
import os
import re
import secrets
import threading
from datetime import date, datetime, time, timezone
from io import BytesIO, StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import qrcode

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, inspect, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from .database import Base, SessionLocal, engine, get_db
from .models import Account, AttendanceRecord, AttendanceSchedule, SchoolClass, SchoolSettings, Student
from .schemas import (
    AdminSetupRequest,
    AttendanceScheduleUpdateRequest,
    AttendanceUpdateRequest,
    ClassCreateRequest,
    ClassUpdateRequest,
    LoginRequest,
    PasswordChangeRequest,
    StudentCheckInRequest,
    StudentCreateRequest,
    StudentUpdateRequest,
    SchoolSettingsUpdateRequest,
    TeacherCreateRequest,
)
from .security import (
    DUMMY_PASSWORD_HASH,
    get_active_account,
    get_current_account,
    hash_password,
    require_admin,
    verify_password,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_ROOT = PROJECT_ROOT / "web"
APP_ENV = os.environ.get("PRESENDEX_ENV", "development").lower()
SESSION_SECRET = os.environ.get("PRESENDEX_SESSION_SECRET")
SCHOOL_TIMEZONE = ZoneInfo(os.environ.get("PRESENDEX_TIMEZONE", "Asia/Kolkata"))
attendance_worker_stop = threading.Event()
logger = logging.getLogger(__name__)

if APP_ENV == "production" and not SESSION_SECRET:
    raise RuntimeError("PRESENDEX_SESSION_SECRET must be set before production startup.")
if not SESSION_SECRET:
    SESSION_SECRET = "local-only-" + secrets.token_urlsafe(32)


app = FastAPI(
    title="PresenDex",
    description="School attendance prototype with admin and class-teacher access.",
    version="0.2.0",
)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie="presendex_session",
    max_age=8 * 60 * 60,
    same_site="lax",
    https_only=APP_ENV == "production",
)
app.mount("/assets", StaticFiles(directory=WEB_ROOT / "assets"), name="assets")


@app.on_event("startup")
def create_database_tables() -> None:
    """Create missing prototype tables when the local app starts."""
    Base.metadata.create_all(bind=engine)
    student_columns = {column['name'] for column in inspect(engine).get_columns('students')}
    if 'gender_category' not in student_columns:
        with engine.begin() as connection:
            connection.execute(text('ALTER TABLE students ADD COLUMN gender_category VARCHAR(20)'))
    attendance_worker_stop.clear()
    threading.Thread(target=attendance_worker, daemon=True, name="presendex-attendance-cutoff").start()


def apply_daily_absences(now: datetime | None = None) -> int:
    """Mark active students absent after the configured school day ends."""
    local_now = now.astimezone(SCHOOL_TIMEZONE) if now else datetime.now(SCHOOL_TIMEZONE)
    db = SessionLocal()
    try:
        settings = db.get(SchoolSettings, 1)
        if settings is None or settings.school_end_time is None or local_now.time().replace(tzinfo=None) < settings.school_end_time:
            return 0
        admin_id = db.scalar(select(Account.id).where(Account.role == "admin", Account.is_active.is_(True)).order_by(Account.id))
        if admin_id is None:
            return 0
        existing_ids = select(AttendanceRecord.student_id).where(AttendanceRecord.attendance_date == local_now.date())
        unmarked_students = db.scalars(
            select(Student).where(Student.is_active.is_(True), ~Student.id.in_(existing_ids))
        ).all()
        for student in unmarked_students:
            db.add(AttendanceRecord(
                student_id=student.id,
                attendance_date=local_now.date(),
                status="absent",
                marked_by_id=admin_id,
            ))
        db.commit()
        return len(unmarked_students)
    finally:
        db.close()


def attendance_worker() -> None:
    while not attendance_worker_stop.is_set():
        try:
            apply_daily_absences()
        except Exception:
            logger.exception("Automatic attendance cutoff failed")
        attendance_worker_stop.wait(15)


@app.on_event("shutdown")
def stop_attendance_worker() -> None:
    attendance_worker_stop.set()


def account_summary(account: Account) -> dict[str, object]:
    return {
        "id": account.id,
        "username": account.username,
        "full_name": account.full_name,
        "role": account.role,
        "must_change_password": account.must_change_password,
    }


def class_summary(school_class: SchoolClass) -> dict[str, object]:
    return {
        "id": school_class.id,
        "name": school_class.name,
        "class_teacher_id": school_class.class_teacher_id,
        "class_teacher_name": school_class.class_teacher.full_name if school_class.class_teacher else None,
    }


def student_summary(student: Student) -> dict[str, object]:
    return {
        "id": student.id,
        "student_code": student.student_code,
        "full_name": student.full_name,
        "gender_category": student.gender_category,
        "class_id": student.class_id,
        "is_active": student.is_active,
    }


def get_accessible_class(db: Session, account: Account, class_id: int) -> SchoolClass:
    school_class = db.get(SchoolClass, class_id)
    if school_class is None:
        raise HTTPException(status_code=404, detail="Class not found.")
    if account.role == "teacher" and school_class.class_teacher_id != account.id:
        raise HTTPException(status_code=403, detail="You can only manage your assigned classes.")
    return school_class




def resolve_start_time(db: Session, class_id: int, on_date: date) -> AttendanceSchedule | None:
    """Resolve the most specific schedule: date, weekday, then default; class overrides school."""
    weekday = on_date.weekday()
    rules = db.scalars(
        select(AttendanceSchedule).where(
            or_(AttendanceSchedule.class_id.is_(None), AttendanceSchedule.class_id == class_id)
        )
    ).all()

    def priority(rule: AttendanceSchedule) -> int:
        if rule.specific_date == on_date:
            return 60 if rule.class_id == class_id else 50
        if rule.specific_date is not None:
            return -1
        if rule.weekday == weekday:
            return 40 if rule.class_id == class_id else 30
        if rule.weekday is not None:
            return -1
        return 20 if rule.class_id == class_id else 10

    matching = [rule for rule in rules if priority(rule) >= 0]
    return max(matching, key=priority) if matching else None


def schedule_summary(rule: AttendanceSchedule) -> dict[str, object]:
    return {
        "id": rule.id,
        "class_id": rule.class_id,
        "weekday": rule.weekday,
        "specific_date": rule.specific_date.isoformat() if rule.specific_date else None,
        "start_time": rule.start_time.strftime("%H:%M"),
    }


def csv_value(value: object) -> object:
    """Prefix spreadsheet formula-like text before writing a CSV cell."""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


@app.get("/", include_in_schema=False)
def home_page() -> FileResponse:
    return FileResponse(WEB_ROOT / "index.html")


@app.get("/login", include_in_schema=False)
def login_page() -> FileResponse:
    return FileResponse(WEB_ROOT / "login.html")


@app.get("/setup", include_in_schema=False)
def setup_page() -> FileResponse:
    return FileResponse(WEB_ROOT / "setup.html")


@app.get("/dashboard", include_in_schema=False)
def dashboard_page() -> FileResponse:
    return FileResponse(WEB_ROOT / "dashboard.html")


@app.get("/logo.png", include_in_schema=True)
def logo() -> FileResponse:
    return FileResponse(PROJECT_ROOT / "logo.png", media_type="image/png")

@app.get("/icon.png", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(PROJECT_ROOT / "icon.png", media_type="image/png")


@app.get("/logo.svg", include_in_schema=False)
def logo_svg() -> FileResponse:
    return FileResponse(PROJECT_ROOT / "logo.svg", media_type="image/svg+xml")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "PresenDex"}


@app.get("/api/setup/status")
def setup_status(db: Session = Depends(get_db)) -> dict[str, bool]:
    admin_exists = db.scalar(select(func.count(Account.id)).where(Account.role == "admin")) > 0
    return {"setup_required": not admin_exists}


@app.post("/api/setup/admin", status_code=201)
def create_first_admin(
    payload: AdminSetupRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, object]:
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "testclient"}:
        raise HTTPException(status_code=403, detail="Initial admin setup must be done on this computer.")
    if db.scalar(select(func.count(Account.id)).where(Account.role == "admin")) > 0:
        raise HTTPException(status_code=409, detail="The first admin account has already been created.")

    account = Account(
        username=payload.username.strip().lower(),
        full_name=payload.full_name.strip(),
        password_hash=hash_password(payload.password),
        role="admin",
    )
    db.add(account)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="That username is already in use.") from exc
    db.refresh(account)
    request.session["account_id"] = account.id
    return account_summary(account)


@app.post("/api/login")
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)) -> dict[str, object]:
    username = payload.username.strip().lower()
    account = db.scalar(select(Account).where(Account.username == username, Account.is_active.is_(True)))
    password_hash = account.password_hash if account else DUMMY_PASSWORD_HASH
    password_ok = verify_password(payload.password, password_hash)
    if account is None or not password_ok:
        raise HTTPException(status_code=401, detail="Username or password is incorrect.")

    request.session.clear()
    request.session["account_id"] = account.id
    return account_summary(account)


@app.post("/api/logout", status_code=204)
def logout(request: Request) -> Response:
    request.session.clear()
    return Response(status_code=204)


@app.get("/api/me")
def who_am_i(account: Account = Depends(get_current_account)) -> dict[str, object]:
    return account_summary(account)


@app.put("/api/me/password", status_code=204)
def change_password(
    payload: PasswordChangeRequest,
    account: Account = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> Response:
    if not verify_password(payload.current_password, account.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    account.password_hash = hash_password(payload.new_password)
    account.must_change_password = False
    db.commit()
    return Response(status_code=204)


@app.get("/api/teachers")
def list_teachers(
    _: Account = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    teachers = db.scalars(select(Account).where(Account.role == "teacher", Account.is_active.is_(True)).order_by(Account.full_name)).all()
    return [account_summary(teacher) for teacher in teachers]


@app.get("/api/school-settings")
def get_school_settings(
    _: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> dict[str, str | None]:
    settings = db.get(SchoolSettings, 1)
    return {
        "school_end_time": settings.school_end_time.strftime("%H:%M") if settings and settings.school_end_time else None,
        "timezone": str(SCHOOL_TIMEZONE),
    }


@app.put("/api/school-settings")
def update_school_settings(
    payload: SchoolSettingsUpdateRequest,
    _: Account = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, str | None]:
    settings = db.get(SchoolSettings, 1)
    if settings is None:
        settings = SchoolSettings(id=1, school_end_time=payload.school_end_time)
        db.add(settings)
    else:
        settings.school_end_time = payload.school_end_time
    db.commit()
    apply_daily_absences()
    return {
        "school_end_time": settings.school_end_time.strftime("%H:%M") if settings.school_end_time else None,
        "timezone": str(SCHOOL_TIMEZONE),
    }


@app.post("/api/teachers", status_code=201)
def create_teacher(
    payload: TeacherCreateRequest,
    _: Account = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    teacher = Account(
        username=payload.username.strip().lower(),
        full_name=payload.full_name.strip(),
        password_hash=hash_password(payload.temporary_password),
        role="teacher",
        must_change_password=True,
    )
    db.add(teacher)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="That username is already in use.") from exc
    db.refresh(teacher)
    return account_summary(teacher)


@app.get("/api/classes")
def list_classes(
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    query = select(SchoolClass).order_by(SchoolClass.name)
    if account.role == "teacher":
        query = query.where(SchoolClass.class_teacher_id == account.id)
    return [class_summary(school_class) for school_class in db.scalars(query).all()]


@app.post("/api/classes", status_code=201)
def create_class(
    payload: ClassCreateRequest,
    _: Account = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    teacher = None
    if payload.class_teacher_id is not None:
        teacher = db.get(Account, payload.class_teacher_id)
        if teacher is None or teacher.role != "teacher" or not teacher.is_active:
            raise HTTPException(status_code=400, detail="Choose an active teacher account.")

    school_class = SchoolClass(name=payload.name.strip(), class_teacher=teacher)
    db.add(school_class)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="A class with that name already exists.") from exc
    db.refresh(school_class)
    return class_summary(school_class)


@app.patch("/api/classes/{class_id}")
def update_class(
    class_id: int,
    payload: ClassUpdateRequest,
    _: Account = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    school_class = db.get(SchoolClass, class_id)
    if school_class is None:
        raise HTTPException(status_code=404, detail="Class not found.")

    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is not None:
        school_class.name = changes["name"].strip()
    if "class_teacher_id" in changes:
        teacher_id = changes["class_teacher_id"]
        teacher = db.get(Account, teacher_id) if teacher_id is not None else None
        if teacher_id is not None and (teacher is None or teacher.role != "teacher" or not teacher.is_active):
            raise HTTPException(status_code=400, detail="Choose an active teacher account.")
        school_class.class_teacher = teacher

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="A class with that name already exists.") from exc
    db.refresh(school_class)
    return class_summary(school_class)


@app.get("/api/classes/{class_id}/students")
def list_students(
    class_id: int,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    get_accessible_class(db, account, class_id)
    students = db.scalars(select(Student).where(Student.class_id == class_id).order_by(Student.full_name)).all()
    return [student_summary(student) for student in students]


@app.get("/api/students/{student_id}/qr.png", include_in_schema=False)
def student_qr_code(
    student_id: int,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> Response:
    student = db.get(Student, student_id)
    if student is None or not student.is_active:
        raise HTTPException(status_code=404, detail="Active student not found.")
    get_accessible_class(db, account, student.class_id)

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(student.student_code)
    qr.make(fit=True)
    image = qr.make_image(fill_color="#163b40", back_color="white")
    output = BytesIO()
    image.save(output, format="PNG")
    return Response(
        content=output.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "private, no-store"},
    )


@app.post("/api/classes/{class_id}/students", status_code=201)
def create_student(
    class_id: int,
    payload: StudentCreateRequest,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    get_accessible_class(db, account, class_id)
    student = Student(
        student_code=secrets.token_hex(6).upper(),
        full_name=payload.full_name.strip(),
        gender_category=payload.gender_category,
        class_id=class_id,
    )
    db.add(student)
    db.commit()
    db.refresh(student)
    return student_summary(student)


@app.patch("/api/students/{student_id}")
def update_student(
    student_id: int,
    payload: StudentUpdateRequest,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    student = db.get(Student, student_id)
    if student is None:
        raise HTTPException(status_code=404, detail="Student not found.")
    get_accessible_class(db, account, student.class_id)

    changes = payload.model_dump(exclude_unset=True)
    if "full_name" in changes and changes["full_name"] is not None:
        student.full_name = changes["full_name"].strip()
    if "gender_category" in changes and changes["gender_category"] is not None:
        student.gender_category = changes["gender_category"]
    if "is_active" in changes and changes["is_active"] is not None:
        student.is_active = changes["is_active"]
    db.commit()
    db.refresh(student)
    return student_summary(student)




@app.get("/api/classes/{class_id}/schedules")
def list_schedules(
    class_id: int,
    for_date: date | None = None,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    get_accessible_class(db, account, class_id)
    rules = db.scalars(
        select(AttendanceSchedule)
        .where(or_(AttendanceSchedule.class_id.is_(None), AttendanceSchedule.class_id == class_id))
        .order_by(AttendanceSchedule.class_id, AttendanceSchedule.weekday, AttendanceSchedule.specific_date)
    ).all()
    selected_date = for_date or date.today()
    effective = resolve_start_time(db, class_id, selected_date)
    return {
        "rules": [schedule_summary(rule) for rule in rules],
        "effective": {
            "start_time": effective.start_time.strftime("%H:%M"),
            "class_id": effective.class_id,
            "weekday": effective.weekday,
            "specific_date": effective.specific_date.isoformat() if effective.specific_date else None,
        } if effective else None,
    }


@app.put("/api/schedules")
def update_schedule(
    payload: AttendanceScheduleUpdateRequest,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    if account.role == "teacher":
        if payload.class_id is None:
            raise HTTPException(status_code=403, detail="Teachers can only change their own class schedule.")
        get_accessible_class(db, account, payload.class_id)
    elif payload.class_id is not None and db.get(SchoolClass, payload.class_id) is None:
        raise HTTPException(status_code=404, detail="Class not found.")

    filters = [
        AttendanceSchedule.class_id.is_(None) if payload.class_id is None else AttendanceSchedule.class_id == payload.class_id,
        AttendanceSchedule.weekday.is_(None) if payload.weekday is None else AttendanceSchedule.weekday == payload.weekday,
        AttendanceSchedule.specific_date.is_(None) if payload.specific_date is None else AttendanceSchedule.specific_date == payload.specific_date,
    ]
    rule = db.scalar(select(AttendanceSchedule).where(*filters))
    if payload.start_time is None:
        if rule is not None:
            db.delete(rule)
            db.commit()
        return {"deleted": rule is not None}

    if rule is None:
        rule = AttendanceSchedule(
            class_id=payload.class_id,
            weekday=payload.weekday,
            specific_date=payload.specific_date,
            start_time=payload.start_time,
            updated_by_id=account.id,
        )
        db.add(rule)
    else:
        rule.start_time = payload.start_time
        rule.updated_by_id = account.id
    db.commit()
    db.refresh(rule)
    return schedule_summary(rule)


@app.delete("/api/schedules/{schedule_id}", status_code=204)
def delete_schedule(
    schedule_id: int,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> Response:
    rule = db.get(AttendanceSchedule, schedule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Schedule rule not found.")
    if account.role == "teacher":
        if rule.class_id is None:
            raise HTTPException(status_code=403, detail="Teachers cannot change the school-wide schedule.")
        get_accessible_class(db, account, rule.class_id)
    db.delete(rule)
    db.commit()
    return Response(status_code=204)




@app.get("/api/classes/{class_id}/attendance/dates")
def attendance_dates(
    class_id: int,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> list[str]:
    get_accessible_class(db, account, class_id)
    dates = db.scalars(
        select(AttendanceRecord.attendance_date)
        .join(Student, Student.id == AttendanceRecord.student_id)
        .where(Student.class_id == class_id)
        .distinct()
        .order_by(AttendanceRecord.attendance_date.desc())
    ).all()
    return [marked_date.isoformat() for marked_date in dates]


@app.get("/api/classes/{class_id}/attendance/summary")
def attendance_summary(
    class_id: int,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    get_accessible_class(db, account, class_id)
    students = db.scalars(
        select(Student).where(Student.class_id == class_id, Student.is_active.is_(True)).order_by(Student.full_name)
    ).all()
    totals: dict[int, dict[str, int]] = {
        student.id: {"present": 0, "late": 0, "absent": 0, "excused": 0}
        for student in students
    }
    records = db.execute(
        select(AttendanceRecord.student_id, AttendanceRecord.status)
        .join(Student, Student.id == AttendanceRecord.student_id)
        .where(Student.class_id == class_id, Student.is_active.is_(True))
    ).all()
    for student_id, status in records:
        totals[student_id][status] += 1

    result = []
    for student in students:
        counts = totals[student.id]
        days_recorded = sum(counts.values())
        attended = counts["present"] + counts["late"]
        result.append({
            "student_id": student.id,
            "full_name": student.full_name,
            "student_code": student.student_code,
            **counts,
            "days_recorded": days_recorded,
            "attendance_rate": round(attended * 100 / days_recorded, 1) if days_recorded else None,
        })
    return result


@app.get("/api/classes/{class_id}/attendance")
def attendance_for_day(
    class_id: int,
    attendance_date: date | None = None,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    get_accessible_class(db, account, class_id)
    school_now = datetime.now(SCHOOL_TIMEZONE)
    selected_date = attendance_date or school_now.date()
    if selected_date == school_now.date():
        apply_daily_absences(school_now)
    query = (
        select(Student, AttendanceRecord)
        .outerjoin(
            AttendanceRecord,
            (AttendanceRecord.student_id == Student.id)
            & (AttendanceRecord.attendance_date == selected_date),
        )
        .where(Student.class_id == class_id, Student.is_active.is_(True))
        .order_by(Student.full_name)
    )
    rows = db.execute(query).all()
    return [
        {
            "student_id": student.id,
            "student_code": student.student_code,
            "full_name": student.full_name,
            "gender_category": student.gender_category,
            "status": record.status if record else "unmarked",
            "checked_in_at": record.checked_in_at.isoformat() if record and record.checked_in_at else None,
        }
        for student, record in rows
    ]


@app.put("/api/classes/{class_id}/attendance/{student_id}")
def mark_attendance(
    class_id: int,
    student_id: int,
    payload: AttendanceUpdateRequest,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    get_accessible_class(db, account, class_id)
    student = db.get(Student, student_id)
    if student is None or student.class_id != class_id:
        raise HTTPException(status_code=404, detail="Student not found in this class.")

    record = db.scalar(
        select(AttendanceRecord).where(
            AttendanceRecord.student_id == student_id,
            AttendanceRecord.attendance_date == payload.attendance_date,
        )
    )
    if record is None:
        record = AttendanceRecord(
            student_id=student_id,
            attendance_date=payload.attendance_date,
            status=payload.status,
            checked_in_at=datetime.now(timezone.utc) if payload.status in {"present", "late"} and payload.attendance_date == date.today() else None,
            marked_by_id=account.id,
        )
        db.add(record)
    else:
        record.status = payload.status
        record.marked_by_id = account.id
        if payload.status in {"absent", "excused"}:
            record.checked_in_at = None
        elif record.checked_in_at is None and payload.attendance_date == date.today():
            record.checked_in_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(record)
    return {
        "student_id": student_id,
        "attendance_date": record.attendance_date.isoformat(),
        "status": record.status,
        "checked_in_at": record.checked_in_at.isoformat() if record.checked_in_at else None,
    }




@app.post("/api/classes/{class_id}/check-in")
def check_in_student(
    class_id: int,
    payload: StudentCheckInRequest,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    get_accessible_class(db, account, class_id)
    student = db.scalar(
        select(Student).where(
            Student.student_code == payload.student_code,
            Student.class_id == class_id,
            Student.is_active.is_(True),
        )
    )
    if student is None:
        raise HTTPException(status_code=404, detail="Active student code not found in this class.")

    school_now = datetime.now().astimezone()
    today = school_now.date()
    record = db.scalar(
        select(AttendanceRecord).where(
            AttendanceRecord.student_id == student.id,
            AttendanceRecord.attendance_date == today,
        )
    )
    if record is not None:
        return {
            "student_id": student.id,
            "full_name": student.full_name,
            "status": record.status,
            "already_recorded": True,
        }

    start_rule = resolve_start_time(db, class_id, today)
    status = "late" if start_rule and school_now.time().replace(tzinfo=None) > start_rule.start_time else "present"
    record = AttendanceRecord(
        student_id=student.id,
        attendance_date=today,
        status=status,
        checked_in_at=datetime.now(timezone.utc),
        marked_by_id=account.id,
    )
    db.add(record)
    db.commit()
    return {
        "student_id": student.id,
        "full_name": student.full_name,
        "status": status,
        "already_recorded": False,
    }


@app.get("/api/classes/{class_id}/attendance.csv")
def download_attendance_csv(
    class_id: int,
    attendance_date: date | None = None,
    account: Account = Depends(get_active_account),
    db: Session = Depends(get_db),
) -> Response:
    school_class = get_accessible_class(db, account, class_id)
    selected_date = attendance_date or date.today()
    query = (
        select(Student, AttendanceRecord)
        .outerjoin(
            AttendanceRecord,
            (AttendanceRecord.student_id == Student.id)
            & (AttendanceRecord.attendance_date == selected_date),
        )
        .where(Student.class_id == class_id)
        .order_by(Student.full_name)
    )

    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["class", "student_code", "student_name", "attendance_date", "status", "checked_in_at_utc"])
    for student, record in db.execute(query).all():
        report_status = record.status if record else "unmarked"
        if report_status in {"late", "excused"}:
            report_status = "present"
        writer.writerow(
            [
                csv_value(school_class.name),
                csv_value(student.student_code),
                csv_value(student.full_name),
                selected_date.isoformat(),
                report_status,
                record.checked_in_at.isoformat() if record and record.checked_in_at else "",
            ]
        )

    class_slug = re.sub(r"[^a-z0-9-]+", "-", school_class.name.lower()).strip("-") or "class"
    filename = f"presendex-{class_slug}-{selected_date.isoformat()}.csv"
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
