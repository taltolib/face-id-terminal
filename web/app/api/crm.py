from datetime import datetime
from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import require_viewer, require_admin, Scope, get_scope
from app.db.session import get_db
from app.services import crm_sync
from app.services.branches import branch_of

router = APIRouter(prefix="/crm", tags=["CRM"])


@router.get("/status", dependencies=[Depends(require_viewer)])
def crm_status(scope: Scope = Depends(get_scope), db: Session = Depends(get_db)):
    """Bugungi CRM ga yuborish holati (filial ruxsatiga qarab)."""
    today = datetime.now(settings.tz).date()
    rows = db.execute(text("""
        SELECT e.emp_no, e.name, e.crm_user_id, d.first_in,
               c.status, c.sent_arrival, c.attempts, c.last_error, c.updated_at
        FROM employees e
        LEFT JOIN daily_attendance d ON d.emp_no = e.emp_no AND d.day = :d
        LEFT JOIN crm_checkins c ON c.emp_no = e.emp_no AND c.day = :d
        WHERE e.active ORDER BY e.name
    """), {"d": today}).all()
    allowed = None if scope.is_super else set(scope.branches or [])
    items, linked, unlinked = [], 0, 0
    for r in rows:
        br = branch_of(db, r.emp_no)
        if allowed is not None and br not in allowed:
            continue
        if r.crm_user_id:
            linked += 1
        else:
            unlinked += 1
        items.append({
            "emp_no": r.emp_no, "name": r.name, "branch": br, "crm_user_id": r.crm_user_id,
            "first_in": r.first_in.isoformat() if r.first_in else None,
            "status": r.status, "sent_arrival": r.sent_arrival.isoformat() if r.sent_arrival else None,
            "attempts": r.attempts, "error": r.last_error,
        })
    st = crm_sync.state
    return {"enabled": crm_sync.enabled(), "day": today.isoformat(),
            "error": st["last_error"],
            "paused_until": st["paused_until"].isoformat() if st["paused_until"] else None,
            "last_run": st["last_run"].isoformat() if st["last_run"] else None,
            "linked": linked, "unlinked": unlinked, "items": items}


@router.post("/retry/{emp_no}", dependencies=[Depends(require_admin)])
def crm_retry(emp_no: str, scope: Scope = Depends(get_scope), db: Session = Depends(get_db)):
    scope.check_branch(branch_of(db, emp_no))
    crm_sync.retry_now(db, emp_no, datetime.now(settings.tz).date())
    return {"ok": True}
