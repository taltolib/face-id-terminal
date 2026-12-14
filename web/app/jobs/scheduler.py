import logging
from datetime import datetime, date, timedelta
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from sqlalchemy import text

from app.core.config import settings
from app.db.session import SessionLocal
from app.db.models import DailyAttendance, Attendance
from app.services.aggregator import rebuild
from app.services import crm_sync

logger = logging.getLogger("scheduler")
scheduler = BackgroundScheduler(timezone=settings.tz)


_last = {"fp": None, "ver": None}


def _fingerprint(db, now):
    """Bitta yengil so'rov: yangi event, sozlama/xodim o'zgarishi, ish boshlanish vaqtlari."""
    row = db.execute(text("""
        SELECT (SELECT max(id) FROM attendance),
               (SELECT version FROM config_version WHERE id = 1),
               (SELECT count(DISTINCT work_start) FROM employees WHERE active AND work_start <= :t)
    """), {"t": now.time()}).one()
    return (now.date(), row[0], row[2]), row[1]


def job_rebuild_today():
    """Har daqiqada tekshiradi, lekin faqat biror narsa o'zgargandagina qayta hisoblaydi.
    Xodim qo'shilsa/tahrirlansa (config_version) — oxirgi 31 kun (oldingi o'tishlari ham tushadi)."""
    db = SessionLocal()
    try:
        now = datetime.now(settings.tz).replace(tzinfo=None)
        fp, ver = _fingerprint(db, now)
        today = now.date()
        if _last["ver"] is not None and ver != _last["ver"]:
            rebuild(db, today - timedelta(days=31), today)
        elif fp != _last["fp"]:
            rebuild(db, today, today)
        _last["fp"], _last["ver"] = fp, ver
    except Exception as e:
        logger.error("job_rebuild_today xatosi: %s", e)
    finally:
        db.close()


def job_rebuild_recent():
    """Har kecha 00:30 da oxirgi 7 kunni to'liq qayta hisoblash"""
    db = SessionLocal()
    try:
        today = datetime.now(settings.tz).date()
        date_from = today - timedelta(days=7)
        logger.info("Scheduler: Oxirgi 7 kunni qayta yig'ish: %s - %s", date_from, today)
        rebuild(db, date_from, today)
    except Exception as e:
        logger.error("job_rebuild_recent xatosi: %s", e)
    finally:
        db.close()


def job_crm_sync():
    """Bugungi birinchi kirishlarni CRM ga yuborish (sozlanmagan bo'lsa hech narsa qilmaydi)."""
    if not crm_sync.enabled():
        return
    db = SessionLocal()
    try:
        now = datetime.now(settings.tz).replace(tzinfo=None)
        crm_sync.sync(db, now)
    except Exception as e:
        logger.error("job_crm_sync xatosi: %s", e)
    finally:
        db.close()


def initial_sync_if_needed():
    """Agar daily_attendance bo'sh bo'lsa, mavjud barcha tarixni yig'ish"""
    db = SessionLocal()
    try:
        count = db.query(DailyAttendance).count()
        if count == 0:
            logger.info("daily_attendance bo'sh. Tarixni boshlang'ich yig'ish boshlandi...")
            first_event = db.query(Attendance).order_by(Attendance.event_time.asc()).first()
            if first_event and first_event.event_time:
                date_from = first_event.event_time.date()
                today = datetime.now(settings.tz).date()
                rebuild(db, date_from, today)
            else:
                today = datetime.now(settings.tz).date()
                rebuild(db, today, today)
    except Exception as e:
        logger.error("Boshlang'ich sinxronizatsiyada xatolik: %s", e)
    finally:
        db.close()


def start_scheduler():
    if not scheduler.running:
        # Har daqiqada o'zgarish bormi tekshiriladi (o'zgarish bo'lmasa bazaga yozilmaydi)
        scheduler.add_job(
            job_rebuild_today,
            IntervalTrigger(minutes=1),
            id="job_rebuild_today",
            replace_existing=True
        )
        # CRM ga davomat yuborish (har daqiqada, faqat bugun)
        scheduler.add_job(
            job_crm_sync,
            IntervalTrigger(minutes=1),
            id="job_crm_sync",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        # Har kecha 00:30 da oxirgi 7 kun
        scheduler.add_job(
            job_rebuild_recent,
            CronTrigger(hour=0, minute=30, timezone=settings.tz),
            id="job_rebuild_recent",
            replace_existing=True
        )
        scheduler.start()
        logger.info("APScheduler muvaffaqiyatli ishga tushdi.")
        # Boshlang'ich yig'ish
        initial_sync_if_needed()


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("APScheduler to'xtatildi.")
