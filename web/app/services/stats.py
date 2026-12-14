import time as _time
from datetime import date, datetime, time, timedelta
from typing import Dict, Any, Optional
from sqlalchemy import func, case
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import DailyAttendance, Employee
from app.services.branches import list_branches, branch_of, branches_filter

# 30-60 soniya xotirada kesh (bir nechta admin bir vaqtda ochsa ham baza bir marta so'raladi)
_cache: Dict[str, Any] = {}
_cache_expiry: Dict[str, float] = {}


def get_cached(key: str) -> Optional[Any]:
    if key in _cache and _time.time() < _cache_expiry.get(key, 0):
        return _cache[key]
    return None


def set_cached(key: str, value: Any, ttl: int = 45):
    if len(_cache) > 200:
        _cache.clear(); _cache_expiry.clear()
    _cache[key] = value
    _cache_expiry[key] = _time.time() + ttl


def _branch_cond(db: Session, branches: Optional[list], column=None):
    """branches: None — barcha filiallar, aks holda ro'yxatdagilar"""
    return branches_filter(db, column if column is not None else DailyAttendance.emp_no, branches)


def _key(branches: Optional[list]) -> str:
    return "*" if branches is None else "|".join(branches)


def _empty_counts(name: str) -> dict:
    return {"branch": name, "total_employees": 0, "present": 0, "on_time": 0, "late": 0,
            "absent": 0, "pending": 0, "leave": 0, "on_time_percentage": 0.0}


def _finish(c: dict) -> dict:
    c["on_time_percentage"] = round(c["on_time"] / c["present"] * 100, 1) if c["present"] else 0.0
    return c


def get_branches_overview(db: Session, target_date: Optional[date] = None,
                          allowed: Optional[list] = None) -> dict:
    """Bitta so'rov bilan: har filial va jami bo'yicha bugungi holat (allowed — admin filiallari)."""
    if target_date is None:
        target_date = datetime.now(settings.tz).date()
    cache_key = f"overview_{_key(allowed)}_{target_date}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    branches = [n for n, _ in list_branches(db) if allowed is None or n in allowed]
    per = {n: _empty_counts(n) for n in branches}
    emps = db.query(Employee.emp_no).filter(Employee.active == True).all()
    for (no,) in emps:
        b = branch_of(db, no)
        if b in per:
            per[b]["total_employees"] += 1

    rows = (
        db.query(DailyAttendance.emp_no, DailyAttendance.status)
        .join(Employee, Employee.emp_no == DailyAttendance.emp_no)
        .filter(DailyAttendance.day == target_date, Employee.active == True)
        .all()
    )
    seen = {b: 0 for b in branches}
    for no, status in rows:
        c = per.get(branch_of(db, no))
        if c is None:
            continue
        seen[c["branch"]] += 1
        if status in ("present", "late"):
            c["present"] += 1
            c["late" if status == "late" else "on_time"] += 1
        elif status == "absent":
            c["absent"] += 1
        elif status == "pending":
            c["pending"] += 1
        else:  # leave / holiday / weekend
            c["leave"] += 1
    for b in branches:
        # Aggregator hali yozmagan xodimlar — ish boshlanishini kutmoqda
        per[b]["pending"] += max(0, per[b]["total_employees"] - seen[b])

    total = _empty_counts("Barcha filiallar" if allowed is None else "Mening filiallarim")
    for c in per.values():
        for k in ("total_employees", "present", "on_time", "late", "absent", "pending", "leave"):
            total[k] += c[k]
        _finish(c)
    result = {"date": str(target_date), "total": _finish(total), "branches": [per[b] for b in branches]}
    set_cached(cache_key, result, ttl=30)
    return result


def get_overview(db: Session, target_date: Optional[date] = None, branches: Optional[list] = None) -> dict:
    data = get_branches_overview(db, target_date, branches)
    c = data["branches"][0] if branches is not None and len(branches) == 1 and data["branches"] else data["total"]
    return {"date": data["date"], **c}


def get_trend(db: Session, days: int = 30, branches: Optional[list] = None) -> list[dict]:
    cache_key = f"trend_{days}_{_key(branches)}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    today = datetime.now(settings.tz).date()
    start_date = today - timedelta(days=days - 1)
    came = DailyAttendance.first_in.isnot(None)
    q = (
        db.query(
            DailyAttendance.day,
            func.count().filter(came).label("total"),
            func.count().filter(DailyAttendance.late_minutes > 0).label("late_count"),
            func.avg(case((came, func.extract("hour", DailyAttendance.first_in) * 60
                           + func.extract("minute", DailyAttendance.first_in)), else_=None)
                     ).label("avg_arrival_minutes")
        )
        .join(Employee, Employee.emp_no == DailyAttendance.emp_no)
        .filter(DailyAttendance.day >= start_date, DailyAttendance.day <= today, Employee.active == True)
    )
    cond = _branch_cond(db, branches)
    if cond is not None:
        q = q.filter(cond)
    rows = q.group_by(DailyAttendance.day).order_by(DailyAttendance.day.asc()).all()

    trend_data = []
    for r in rows:
        total = r.total or 0
        late = r.late_count or 0
        avg_min = r.avg_arrival_minutes
        trend_data.append({
            "day": str(r.day),
            "total": total,
            "late_count": late,
            "late_percentage": round(late / total * 100, 1) if total else 0.0,
            "avg_arrival_time": f"{int(avg_min // 60):02d}:{int(avg_min % 60):02d}" if avg_min is not None else None,
        })

    set_cached(cache_key, trend_data, ttl=300)
    return trend_data


def get_ranking(db: Session, date_from: date, date_to: date, branches: Optional[list] = None) -> dict:
    cache_key = f"ranking_{date_from}_{date_to}_{_key(branches)}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    in_range = (DailyAttendance.day >= date_from) & (DailyAttendance.day <= date_to)
    cond = _branch_cond(db, branches)
    if cond is not None:
        in_range = in_range & cond

    most_late_rows = (
        db.query(
            Employee.emp_no, Employee.name, Employee.department,
            func.count().label("late_days"),
            func.sum(DailyAttendance.late_minutes).label("total_late_minutes")
        )
        .join(DailyAttendance, DailyAttendance.emp_no == Employee.emp_no)
        .filter(in_range, DailyAttendance.late_minutes > 0)
        .group_by(Employee.emp_no, Employee.name, Employee.department)
        .order_by(func.sum(DailyAttendance.late_minutes).desc())
        .limit(10)
        .all()
    )

    came = DailyAttendance.first_in.isnot(None)
    on_time = func.count().filter(came & (DailyAttendance.late_minutes == 0))
    present = func.count().filter(came)
    punctual_rows = (
        db.query(Employee.emp_no, Employee.name, Employee.department,
                 on_time.label("on_time_days"), present.label("present_days"))
        .join(DailyAttendance, DailyAttendance.emp_no == Employee.emp_no)
        .filter(in_range, Employee.active == True)
        .group_by(Employee.emp_no, Employee.name, Employee.department)
        .order_by(on_time.desc(), present.desc())
        .limit(10)
        .all()
    )

    def row(r, **extra):
        return {"emp_no": r.emp_no, "name": r.name, "department": r.department,
                "branch": branch_of(db, r.emp_no), **extra}

    result = {
        "most_late": [row(r, late_days=r.late_days or 0, total_late_minutes=int(r.total_late_minutes or 0))
                      for r in most_late_rows],
        "most_punctual": [row(r, on_time_days=r.on_time_days or 0, present_days=r.present_days or 0)
                          for r in punctual_rows],
    }
    set_cached(cache_key, result, ttl=300)
    return result


HIST_SLOTS = [
    ("07:30 gacha", time(7, 30)), ("07:30 - 08:00", time(8, 0)), ("08:00 - 08:30", time(8, 30)),
    ("08:30 - 09:00", time(9, 0)), ("09:00 - 09:30", time(9, 30)), ("09:30 - 10:00", time(10, 0)),
]


def get_arrival_histogram(db: Session, date_from: date, date_to: date, branches: Optional[list] = None) -> list[dict]:
    cache_key = f"hist_{date_from}_{date_to}_{_key(branches)}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached
    q = db.query(DailyAttendance.first_in).filter(
        DailyAttendance.day >= date_from, DailyAttendance.day <= date_to, DailyAttendance.first_in.isnot(None))
    cond = _branch_cond(db, branches)
    if cond is not None:
        q = q.filter(cond)

    counts = {name: 0 for name, _ in HIST_SLOTS}
    counts["10:00 dan keyin"] = 0
    for (first_in,) in q.all():
        t = first_in.time()
        slot = next((name for name, upper in HIST_SLOTS if t < upper), "10:00 dan keyin")
        counts[slot] += 1
    result = [{"slot": k, "count": v} for k, v in counts.items()]
    set_cached(cache_key, result, ttl=300)
    return result


def get_heatmap(db: Session, date_from: date, date_to: date, branches: Optional[list] = None) -> list[list[int]]:
    """Hafta kuni (0: Dushanba .. 6: Yakshanba) x Soat (0..23): [weekday, hour, count]"""
    cache_key = f"heat_{date_from}_{date_to}_{_key(branches)}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached
    q = (
        db.query(
            func.extract("isodow", DailyAttendance.first_in).label("dow"),   # 1=Du .. 7=Ya
            func.extract("hour", DailyAttendance.first_in).label("hour"),
            func.count().label("count")
        )
        .filter(DailyAttendance.day >= date_from, DailyAttendance.day <= date_to,
                DailyAttendance.first_in.isnot(None))
    )
    cond = _branch_cond(db, branches)
    if cond is not None:
        q = q.filter(cond)
    grid = {(int(r.dow) - 1, int(r.hour)): int(r.count) for r in q.group_by("dow", "hour").all()}
    result = [[dow, h, grid.get((dow, h), 0)] for dow in range(7) for h in range(24)]
    set_cached(cache_key, result, ttl=300)
    return result
