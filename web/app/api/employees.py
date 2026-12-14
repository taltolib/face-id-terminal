import calendar
from datetime import time, date, datetime
from typing import Optional
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import require_viewer, require_admin, get_current_user_payload, Scope, get_scope
from app.db.session import get_db
from app.db.models import Employee, ConfigVersion, DailyAttendance, AttendanceAdjustment, Attendance
from app.services.audit import log_audit
from app.services.branches import branch_of, device_no, branches_filter

# Yangi xodim faqat Telegram bot orqali qo'shiladi (qurilma ID si va filial shu yerda aniqlanadi).
# Web panelda mavjud xodimlarni tahrirlash mumkin, qo'shish amali yo'q.
router = APIRouter(prefix="/employees", tags=["Xodimlar"])


class EmployeeUpdate(BaseModel):
    name: Optional[str] = None
    work_start: Optional[str] = None
    work_end: Optional[str] = None
    department: Optional[str] = None
    job_title: Optional[str] = None
    active: Optional[bool] = None
    crm_user_id: Optional[int] = None  # null yuborilsa CRM bog'lanishi o'chadi


def parse_time_str(t_str: str) -> time:
    parts = t_str.strip().replace(".", ":").split(":")
    return time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)


def bump_version(db: Session):
    ver = db.query(ConfigVersion).filter(ConfigVersion.id == 1).first()
    if ver:
        ver.version += 1
    else:
        db.add(ConfigVersion(id=1, version=2))
    db.commit()


@router.get("", dependencies=[Depends(require_viewer)])
def list_employees(
    search: Optional[str] = None,
    department: Optional[str] = None,
    active: Optional[bool] = None,
    branch: Optional[str] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    scope: Scope = Depends(get_scope),
    db: Session = Depends(get_db)
):
    query = db.query(Employee)
    if search:
        s = f"%{search}%"
        query = query.filter(or_(Employee.name.ilike(s), Employee.emp_no.ilike(s)))
    if department:
        query = query.filter(Employee.department == department)
    if active is not None:
        query = query.filter(Employee.active == active)
    cond = branches_filter(db, Employee.emp_no, scope.resolve(branch))
    if cond is not None:
        query = query.filter(cond)

    total = query.count()
    items = (
        query.order_by(Employee.name.asc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    today = datetime.now(settings.tz).date()
    crm_today = {r[0]: {"status": r[1], "error": r[2]} for r in db.execute(text(
        "SELECT emp_no, status, last_error FROM crm_checkins WHERE day = :d AND emp_no = ANY(:e)"),
        {"d": today, "e": [e.emp_no for e in items]})}

    return {
        "total": total,
        "page": page,
        "limit": limit,
        "items": [
            {
                "emp_no": e.emp_no,
                "device_no": device_no(db, e.emp_no),
                "branch": branch_of(db, e.emp_no),
                "name": e.name,
                "work_start": f"{e.work_start:%H:%M}",
                "work_end": f"{e.work_end:%H:%M}",
                "active": e.active,
                "department": e.department,
                "job_title": e.job_title,
                "crm_user_id": e.crm_user_id,
                "crm_today": crm_today.get(e.emp_no),
                "updated_at": e.updated_at.isoformat() if e.updated_at else None
            }
            for e in items
        ]
    }


@router.get("/{emp_no}", dependencies=[Depends(require_viewer)])
def get_employee(emp_no: str, scope: Scope = Depends(get_scope), db: Session = Depends(get_db)):
    emp = db.query(Employee).filter(Employee.emp_no == emp_no).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Xodim topilmadi")
    scope.check_branch(branch_of(db, emp_no))

    return {
        "emp_no": emp.emp_no,
        "device_no": device_no(db, emp.emp_no),
        "branch": branch_of(db, emp.emp_no),
        "name": emp.name,
        "work_start": f"{emp.work_start:%H:%M}",
        "work_end": f"{emp.work_end:%H:%M}",
        "active": emp.active,
        "department": emp.department,
        "job_title": emp.job_title,
        "crm_user_id": emp.crm_user_id,
        "updated_at": emp.updated_at.isoformat() if emp.updated_at else None
    }


@router.patch("/{emp_no}", dependencies=[Depends(require_admin)])
def update_employee(
    emp_no: str,
    data: EmployeeUpdate,
    user_payload: dict = Depends(get_current_user_payload),
    scope: Scope = Depends(get_scope),
    db: Session = Depends(get_db)
):
    emp = db.query(Employee).filter(Employee.emp_no == emp_no).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Xodim topilmadi")
    scope.check_branch(branch_of(db, emp_no))

    if data.name is not None:
        emp.name = data.name
    if data.work_start is not None:
        emp.work_start = parse_time_str(data.work_start)
    if data.work_end is not None:
        emp.work_end = parse_time_str(data.work_end)
    if data.department is not None:
        emp.department = data.department
    if data.job_title is not None:
        emp.job_title = data.job_title
    if data.active is not None:
        emp.active = data.active
    if "crm_user_id" in data.model_fields_set:
        if data.crm_user_id is not None and data.crm_user_id <= 0:
            raise HTTPException(status_code=400, detail="CRM ID musbat son bo'lishi kerak")
        if data.crm_user_id is not None:
            taken = db.query(Employee).filter(Employee.crm_user_id == data.crm_user_id,
                                              Employee.emp_no != emp_no).first()
            if taken:
                raise HTTPException(status_code=400,
                                    detail=f"Bu CRM ID allaqachon {taken.name} ga biriktirilgan")
        emp.crm_user_id = data.crm_user_id

    emp.updated_at = func.now()
    db.commit()

    bump_version(db)
    actor_id = int(user_payload.get("sub", 0))
    log_audit(db, actor_id, "EMPLOYEE_UPDATE", emp_no, data.model_dump(exclude_unset=True))

    return {"status": "success", "message": "Xodim ma'lumotlari yangilandi"}


@router.get("/{emp_no}/calendar", dependencies=[Depends(require_viewer)])
def get_employee_calendar(
    emp_no: str,
    month: str = Query(..., description="Format: YYYY-MM"),
    scope: Scope = Depends(get_scope),
    db: Session = Depends(get_db)
):
    """Xodimning oylik kalendar davomati"""
    emp = db.query(Employee).filter(Employee.emp_no == emp_no).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Xodim topilmadi")
    scope.check_branch(branch_of(db, emp_no))

    try:
        year_str, month_str = month.split("-")
        year = int(year_str)
        month_int = int(month_str)
    except Exception:
        raise HTTPException(status_code=400, detail="Noto'g'ri oy formati. Masalan: 2026-10")

    num_days = calendar.monthrange(year, month_int)[1]
    start_date = date(year, month_int, 1)
    end_date = date(year, month_int, num_days)

    records = (
        db.query(DailyAttendance)
        .filter(
            DailyAttendance.emp_no == emp_no,
            DailyAttendance.day >= start_date,
            DailyAttendance.day <= end_date
        )
        .all()
    )
    record_map = {r.day: r for r in records}
    today = datetime.now(settings.tz).date()

    days_result = []
    for d in range(1, num_days + 1):
        cur_d = date(year, month_int, d)
        rec = record_map.get(cur_d)
        days_result.append({
            "day": str(cur_d),
            "weekday": cur_d.weekday(),
            "first_in": rec.first_in.strftime("%H:%M") if (rec and rec.first_in) else None,
            "last_out": rec.last_out.strftime("%H:%M") if (rec and rec.last_out) else None,
            "late_minutes": rec.late_minutes if rec else 0,
            "worked_minutes": rec.worked_minutes if rec else None,
            "status": rec.status if rec else ("absent" if cur_d < today else None)
        })

    return {
        "emp_no": emp.emp_no,
        "name": emp.name,
        "month": month,
        "days": days_result
    }
