from datetime import date, datetime, time
from typing import Optional
from decimal import Decimal
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.security import (require_viewer, require_admin, get_current_user_payload, Scope, get_scope,
                               require_super_scope)
from app.db.session import get_db
from datetime import timedelta
from app.db.models import DailyAttendance, Employee, AttendanceAdjustment, CalendarDay
from app.services.aggregator import rebuild, get_general_settings
from app.services.audit import log_audit
from app.services.branches import branch_of, device_no, branches_filter

router = APIRouter(prefix="/attendance", tags=["Davomat"])


STATUSES = {"present", "late", "absent", "leave", "weekend", "holiday"}


class AdjustmentRequest(BaseModel):
    status_override: Optional[str] = None  # present | late | absent | leave | weekend | holiday
    new_first_in: Optional[str] = None    # HH:MM
    reason: Optional[str] = None
    fine_amount: Optional[Decimal] = Decimal(0)
    # Ta'til / sababli: shu sanagacha har bir ish kuniga (dam olish kunlari o'tkaziladi)
    day_to: Optional[date] = None


class RebuildRequest(BaseModel):
    day_from: date
    day_to: date


@router.get("", dependencies=[Depends(require_viewer)])
def list_attendance(
    date_from: Optional[date] = Query(None, alias="from"),
    date_to: Optional[date] = Query(None, alias="to"),
    emp_no: Optional[str] = None,
    search: Optional[str] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    branch: Optional[str] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    scope: Scope = Depends(get_scope),
    db: Session = Depends(get_db)
):
    query = (
        db.query(
            DailyAttendance,
            Employee.name.label("employee_name"),
            Employee.department.label("department"),
            Employee.work_start.label("work_start"),
            Employee.work_end.label("work_end"),
            AttendanceAdjustment.status_override,
            AttendanceAdjustment.reason.label("adj_reason"),
            AttendanceAdjustment.fine_amount.label("adj_fine")
        )
        .join(Employee, Employee.emp_no == DailyAttendance.emp_no)
        .outerjoin(
            AttendanceAdjustment,
            (AttendanceAdjustment.emp_no == DailyAttendance.emp_no) & (AttendanceAdjustment.day == DailyAttendance.day)
        )
    )

    if date_from:
        query = query.filter(DailyAttendance.day >= date_from)
    if date_to:
        query = query.filter(DailyAttendance.day <= date_to)
    if emp_no:
        query = query.filter(DailyAttendance.emp_no == emp_no)
    if search:
        # Ism bo'yicha yoki qurilma ID si bo'yicha (filial prefiksi bilan ham, siz ham: "15" -> "15", "U-15")
        sq = search.strip()
        query = query.filter(or_(Employee.name.ilike(f"%{sq}%"), DailyAttendance.emp_no == sq,
                                 DailyAttendance.emp_no.like(f"%-{sq}")))
    if status_filter:
        query = query.filter(DailyAttendance.status == status_filter)
    cond = branches_filter(db, DailyAttendance.emp_no, scope.resolve(branch))
    if cond is not None:
        query = query.filter(cond)

    total = query.count()
    rows = (
        query.order_by(
            DailyAttendance.day.desc(),
            func.coalesce(DailyAttendance.last_out, DailyAttendance.first_in).desc().nullslast(),
            Employee.name.asc()
        )
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    items = []
    for daily, emp_name, dept, w_start, w_end, override, reason, fine in rows:
        items.append({
            "emp_no": daily.emp_no,
            "device_no": device_no(db, daily.emp_no),
            "branch": branch_of(db, daily.emp_no),
            "employee_name": emp_name,
            "department": dept,
            "day": str(daily.day),
            "first_in": daily.first_in.strftime("%H:%M:%S") if daily.first_in else None,
            "last_out": daily.last_out.strftime("%H:%M:%S") if daily.last_out else None,
            "auto_out": daily.auto_out,
            "work_start": f"{w_start:%H:%M}",
            "work_end": f"{w_end:%H:%M}",
            "late_minutes": daily.late_minutes,
            "worked_minutes": daily.worked_minutes,
            "events_count": daily.events_count,
            "status": daily.status,
            "has_adjustment": override is not None or reason is not None or fine is not None,
            "adjustment_reason": reason,
            "fine_amount": float(fine) if fine else 0.0
        })

    return {
        "total": total,
        "page": page,
        "limit": limit,
        "items": items
    }


@router.put("/{emp_no}/{day}/adjustment", dependencies=[Depends(require_viewer)])
def update_adjustment(
    emp_no: str,
    day: date,
    data: AdjustmentRequest,
    user_payload: dict = Depends(get_current_user_payload),
    scope: Scope = Depends(get_scope),
    db: Session = Depends(get_db)
):
    emp = db.query(Employee).filter(Employee.emp_no == emp_no).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Xodim topilmadi")
    scope.check_branch(branch_of(db, emp_no))
    if data.status_override and data.status_override not in STATUSES:
        raise HTTPException(status_code=400, detail="Noto'g'ri holat")

    adj = (
        db.query(AttendanceAdjustment)
        .filter(AttendanceAdjustment.emp_no == emp_no, AttendanceAdjustment.day == day)
        .first()
    )

    parsed_time = None
    if data.new_first_in:
        try:
            parts = data.new_first_in.strip().replace(".", ":").split(":")
            parsed_time = time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
        except (ValueError, IndexError):
            raise HTTPException(status_code=400, detail="Vaqt noto'g'ri. Masalan: 08:30")

    actor_id = int(user_payload.get("sub", 0))

    # Bir necha kun: faqat «Ta'tilda / Sababli» uchun, birinchi kundan tashqari dam olish kunlari o'tkaziladi
    days = [day]
    if data.day_to and data.day_to > day and data.status_override == "leave":
        if (data.day_to - day).days > 92:
            raise HTTPException(status_code=400, detail="Bir yo'la ko'pi bilan 3 oy kiritiladi")
        weekend_days = set(get_general_settings(db).get("weekend_days", [6]))
        cal = {c.day: c.is_workday for c in db.query(CalendarDay)
               .filter(CalendarDay.day > day, CalendarDay.day <= data.day_to).all()}
        d = day + timedelta(days=1)
        while d <= data.day_to:
            if cal.get(d, d.weekday() not in weekend_days):
                days.append(d)
            d += timedelta(days=1)

    for d in days:
        row = adj if d == day else (
            db.query(AttendanceAdjustment)
            .filter(AttendanceAdjustment.emp_no == emp_no, AttendanceAdjustment.day == d)
            .first()
        )
        if not row:
            db.add(AttendanceAdjustment(
                emp_no=emp_no,
                day=d,
                status_override=data.status_override,
                new_first_in=parsed_time if d == day else None,
                reason=data.reason,
                fine_amount=(data.fine_amount or Decimal(0)) if d == day else Decimal(0),
                created_by=actor_id
            ))
        else:
            row.status_override = data.status_override
            if d == day:
                row.new_first_in = parsed_time
                row.fine_amount = data.fine_amount or Decimal(0)
            row.reason = data.reason
            row.created_by = actor_id
            row.created_at = func.now()

    db.commit()

    # Shu kun(lar)ni darhol qayta hisoblash
    rebuild(db, day, days[-1])

    log_audit(db, actor_id, "ATTENDANCE_ADJUSTMENT", f"{emp_no}:{day}", {**data.model_dump(mode="json"), "days": len(days)})

    msg = "Tuzatish saqlandi va hisob-kitob yangilandi"
    if len(days) > 1:
        msg = f"{len(days)} ish kuniga saqlandi va hisob-kitob yangilandi"
    return {"status": "success", "message": msg, "days": len(days)}


@router.post("/rebuild", dependencies=[Depends(require_super_scope)])
def trigger_rebuild(
    data: RebuildRequest,
    user_payload: dict = Depends(get_current_user_payload),
    db: Session = Depends(get_db)
):
    """Admin tomonidan qo'lda aggregatorni ishga tushirish"""
    if (data.day_to - data.day_from).days > 366:
        raise HTTPException(status_code=400, detail="Muddati 366 kundan oshmasligi kerak")

    res = rebuild(db, data.day_from, data.day_to)
    actor_id = int(user_payload.get("sub", 0))
    log_audit(db, actor_id, "AGGREGATOR_REBUILD", f"{data.day_from}_{data.day_to}", res)
    return res
