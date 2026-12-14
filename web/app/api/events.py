from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from app.core.security import require_viewer, Scope, get_scope
from app.db.session import get_db
from app.db.models import Attendance, Employee
from app.services.branches import branch_of, device_no, branches_filter

router = APIRouter(prefix="/events", tags=["Jonli Hodisalar"], dependencies=[Depends(require_viewer)])


@router.get("/recent")
def get_recent_events(
    limit: int = Query(20, ge=1, le=100),
    branch: Optional[str] = None,
    scope: Scope = Depends(get_scope),
    db: Session = Depends(get_db)
):
    """Oxirgi o'tishlar lentasi (Jonli monitoring)"""
    q = (
        db.query(Attendance, Employee.name)
        .outerjoin(Employee, Employee.emp_no == Attendance.emp_no)
    )
    cond = branches_filter(db, Attendance.emp_no, scope.resolve(branch))
    if cond is not None:
        q = q.filter(cond)
    rows = q.order_by(Attendance.event_time.desc()).limit(limit).all()

    return [
        {
            "id": ev.id,
            "emp_no": ev.emp_no,
            "device_no": device_no(db, ev.emp_no or ""),
            "branch": ev.device or branch_of(db, ev.emp_no or ""),
            "employee_name": name or ev.employee_name or ev.emp_no,
            "event_type": ev.event_type,
            "event_time": ev.event_time.isoformat() if ev.event_time else None,
            "late_minutes": ev.late_minutes or 0,
            "serial_no": ev.serial_no
        }
        for ev, name in rows
    ]
