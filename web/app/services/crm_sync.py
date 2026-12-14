"""Davomat -> CRM (21crm) integratsiyasi.

Har daqiqada bugungi daily_attendance.first_in (Face ID dagi birinchi kirish)
CRM ga yuboriladi: /accounts/attandance/check-in/ {user, arrived_at}.
Kechikish va jarimani CRM o'zi hisoblaydi. Birinchi kirish keyin o'zgarsa
(qo'lda tuzatish, kechikib kelgan hodisa) /set-arrival/ bilan to'g'rilanadi.
Xodim CRM ga employees.crm_user_id orqali bog'lanadi; ID siz xodim yuborilmaydi.
Holat crm_checkins jadvalida: xato bo'lsa kutish oralig'i oshib boradi.
"""
import logging
from datetime import datetime, timedelta

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings

logger = logging.getLogger("crm_sync")

MAX_ATTEMPTS = 8
LOOKBACK_DAYS = 31          # tuzatish/sababli kechikish shu muddatgacha CRM ga yetkaziladi
FORBIDDEN_PAUSE_MIN = 10    # hisobga yozish ruxsati yo'q (403) — butun sinxron to'xtab turadi
_token = {"access": None, "at": 0.0}
TOKEN_TTL = 60 * 50
# Umumiy holat (web'da ko'rsatish uchun)
state = {"paused_until": None, "last_error": None, "last_run": None}


class Forbidden(Exception):
    pass


def enabled() -> bool:
    return bool(settings.CRM_ATT_BASE_URL and settings.CRM_ATT_USERNAME and settings.CRM_ATT_PASSWORD)


def _base() -> str:
    return settings.CRM_ATT_BASE_URL.rstrip("/")


def _get_token(force: bool = False) -> str:
    now = datetime.now().timestamp()
    if not force and _token["access"] and now - _token["at"] < TOKEN_TTL:
        return _token["access"]
    r = requests.post(f"{_base()}/accounts/token/",
                      json={"username": settings.CRM_ATT_USERNAME, "password": settings.CRM_ATT_PASSWORD},
                      timeout=15)
    r.raise_for_status()
    _token["access"], _token["at"] = r.json()["access"], now
    return _token["access"]


def _call(method: str, path: str, payload: dict) -> requests.Response:
    for attempt in (0, 1):
        r = requests.request(method, f"{_base()}{path}", json=payload, timeout=15,
                             headers={"Authorization": f"Bearer {_get_token(force=attempt == 1)}"})
        if r.status_code != 401:
            break
    if r.status_code == 403:
        raise Forbidden(f"HTTP 403: {r.text[:200]}")
    return r


def _minute(t: datetime) -> datetime:
    return t.replace(second=0, microsecond=0)


def _plan(row, now: datetime):
    """Nima qilish kerak: None | ('checkin', payload) | ('set', payload)."""
    first_in, uid = row.first_in, row.crm_user_id
    if row.status is None:
        return "checkin"
    if row.status == "error":
        if (row.attempts or 0) >= MAX_ATTEMPTS or (row.next_try and row.next_try > now):
            return None
        return "set" if row.crm_id and row.sent_user == uid else "checkin"
    # status == ok
    if row.sent_user != uid:
        return "checkin"
    if _minute(first_in) != _minute(row.sent_arrival):
        return "set" if row.crm_id else "checkin"
    return None


def sync(db: Session, now: datetime) -> dict:
    """Bugungi kelishlar + oxirgi LOOKBACK_DAYS kundagi tuzatishlar va sababli kechikishlar."""
    if state["paused_until"] and state["paused_until"] > now:
        return {"paused": True}
    state["last_run"] = now
    try:
        st = sync_day(db, now.date(), now)
        st["excused"] = sync_excuses(db, now)
    except Forbidden as e:
        state["paused_until"] = now + timedelta(minutes=FORBIDDEN_PAUSE_MIN)
        state["last_error"] = ("CRM hisobiga yozish ruxsati yo'q (admin yoki director guruhiga "
                               f"qo'shilishi kerak). {e}")
        logger.warning("CRM: %s", state["last_error"])
        return {"forbidden": True}
    state["paused_until"] = None
    state["last_error"] = None
    return st


def sync_day(db: Session, day, now: datetime) -> dict:
    """day kuni uchun yangi kelishlar; o'tgan kunlar uchun faqat avval yuborilganlar tuzatiladi."""
    rows = db.execute(text("""
        SELECT d.emp_no, d.day, d.first_in, e.crm_user_id,
               c.status, c.sent_arrival, c.sent_user, c.crm_id, c.attempts, c.next_try
        FROM daily_attendance d
        JOIN employees e ON e.emp_no = d.emp_no
        LEFT JOIN crm_checkins c ON c.emp_no = d.emp_no AND c.day = d.day
        WHERE d.day BETWEEN :since AND :day AND d.first_in IS NOT NULL
          AND e.active AND e.crm_user_id IS NOT NULL
          AND (d.day = :day OR c.crm_id IS NOT NULL)
        ORDER BY d.day, d.emp_no
    """), {"day": day, "since": day - timedelta(days=LOOKBACK_DAYS)}).all()
    stats = {"sent": 0, "errors": 0}
    for row in rows:
        action = _plan(row, now)
        if not action:
            continue
        arrived = row.first_in
        try:
            if action == "set":
                r = _call("POST", f"/accounts/attandance/{row.crm_id}/set-arrival/",
                          {"arrived_at": f"{arrived:%H:%M}"})
            else:
                r = _call("POST", "/accounts/attandance/check-in/",
                          {"user": row.crm_user_id, "arrived_at": arrived.isoformat(timespec="seconds")})
            ok = 200 <= r.status_code < 300
            err = None if ok else f"HTTP {r.status_code}: {r.text[:300]}"
            crm_id = row.crm_id if action == "set" else None
            if ok and action == "checkin":
                try:
                    body = r.json()
                    crm_id = body.get("id") if isinstance(body, dict) else None
                except ValueError:
                    pass
        except Forbidden:
            raise
        except Exception as e:  # tarmoq, token va h.k.
            ok, err, crm_id = False, f"{type(e).__name__}: {str(e)[:300]}", row.crm_id
        attempts = 0 if ok else (row.attempts or 0) + 1
        next_try = None if ok else now + timedelta(minutes=min(2 ** attempts, 60))
        db.execute(text("""
            INSERT INTO crm_checkins (emp_no, day, status, sent_arrival, sent_user, crm_id,
                                      attempts, next_try, last_error, updated_at)
            VALUES (:emp, :day, :st, :arr, :uid, :cid, :att, :nt, :err, now())
            ON CONFLICT (emp_no, day) DO UPDATE SET
                status = EXCLUDED.status,
                sent_arrival = CASE WHEN EXCLUDED.status = 'ok' THEN EXCLUDED.sent_arrival
                                    ELSE crm_checkins.sent_arrival END,
                sent_user = CASE WHEN EXCLUDED.status = 'ok' THEN EXCLUDED.sent_user
                                 ELSE crm_checkins.sent_user END,
                crm_id = COALESCE(EXCLUDED.crm_id, crm_checkins.crm_id),
                attempts = EXCLUDED.attempts, next_try = EXCLUDED.next_try,
                last_error = EXCLUDED.last_error, updated_at = now()
        """), {"emp": row.emp_no, "day": row.day, "st": "ok" if ok else "error",
               "arr": arrived if ok else None, "uid": row.crm_user_id if ok else None,
               "cid": crm_id, "att": attempts, "nt": next_try, "err": err})
        db.commit()
        stats["sent" if ok else "errors"] += 1
        if not ok:
            logger.warning("CRM check-in xatosi %s: %s", row.emp_no, err)
    return stats


def sync_excuses(db: Session, now: datetime) -> int:
    """Web'da 'Vaqtida keldi' yoki 'Sababli' deb sabab bilan tuzatilgan kunlar -> CRM excuse."""
    rows = db.execute(text("""
        SELECT c.emp_no, c.day, c.crm_id, a.reason
        FROM crm_checkins c
        JOIN attendance_adjustments a ON a.emp_no = c.emp_no AND a.day = c.day
        WHERE c.status = 'ok' AND c.crm_id IS NOT NULL AND c.day >= :since
          AND a.status_override IN ('present', 'leave')
          AND btrim(coalesce(a.reason, '')) <> ''
          AND c.excused_reason IS DISTINCT FROM a.reason
          AND c.excuse_attempts < :max
    """), {"since": now.date() - timedelta(days=LOOKBACK_DAYS), "max": MAX_ATTEMPTS}).all()
    done = 0
    for row in rows:
        try:
            r = _call("POST", f"/accounts/attandance/{row.crm_id}/excuse/", {"reason": row.reason.strip()})
            ok = 200 <= r.status_code < 300
            err = None if ok else f"HTTP {r.status_code}: {r.text[:300]}"
        except Forbidden:
            raise
        except Exception as e:
            ok, err = False, f"{type(e).__name__}: {str(e)[:300]}"
        if ok:
            db.execute(text("UPDATE crm_checkins SET excused_reason = :r, excuse_error = NULL, "
                            "excuse_attempts = 0, updated_at = now() WHERE emp_no = :e AND day = :d"),
                       {"r": row.reason, "e": row.emp_no, "d": row.day})
            done += 1
        else:
            db.execute(text("UPDATE crm_checkins SET excuse_error = :err, excuse_attempts = excuse_attempts + 1, "
                            "updated_at = now() WHERE emp_no = :e AND day = :d"),
                       {"err": err, "e": row.emp_no, "d": row.day})
            logger.warning("CRM excuse xatosi %s %s: %s", row.emp_no, row.day, err)
        db.commit()
    return done


def retry_now(db: Session, emp_no: str, day) -> None:
    """Qo'lda qayta urinish: hisoblagichni nolga tushiradi, keyingi daqiqada yuboriladi."""
    db.execute(text("UPDATE crm_checkins SET attempts = 0, next_try = NULL, excuse_attempts = 0 "
                    "WHERE emp_no = :e AND day = :d"), {"e": emp_no, "d": day})
    db.commit()
