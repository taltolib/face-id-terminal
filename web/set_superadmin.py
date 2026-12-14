"""Superadmin hisobini yaratish va standart admin/admin123 parolini almashtirish.

Ishga tushirish (web papkasidan):  ../../venv/bin/python set_superadmin.py
Yangi parollar faqat ekranga chiqariladi — saqlab qo'ying.
"""
import secrets

from sqlalchemy import text

from app.core.security import get_password_hash
from app.db.session import SessionLocal
from app.db.models import Admin, ConfigVersion
from app.services.audit import log_audit

SUPERADMIN_TG_ID = 5793962593

db = SessionLocal()
sp, ap = secrets.token_urlsafe(10), secrets.token_urlsafe(10)

sa = db.get(Admin, SUPERADMIN_TG_ID) or Admin(tg_id=SUPERADMIN_TG_ID)
sa.name = sa.name or "Superadmin"
sa.role, sa.username, sa.password_hash = "superadmin", "superadmin", get_password_hash(sp)
db.merge(sa)

# README dagi admin/admin123 internetga ochiq panelda ishlamasin
a = db.get(Admin, 1)
if a:
    a.password_hash = get_password_hash(ap)

# tg_id=1 haqiqiy Telegram akkaunt emas (web login hisobi) — bot unga xabar yubormasin
db.execute(text("""INSERT INTO notify_prefs (chat_id, on_in, on_out, on_report) VALUES ('1', false, false, false)
                   ON CONFLICT (chat_id) DO UPDATE SET on_in = false, on_out = false, on_report = false"""))
db.query(ConfigVersion).filter(ConfigVersion.id == 1).update({ConfigVersion.version: ConfigVersion.version + 1})
db.commit()
log_audit(db, SUPERADMIN_TG_ID, "ADMIN_PASSWORD_RESET", "1,superadmin", {"by": "set_superadmin.py"})

print("Superadmin  -> login: superadmin   parol:", sp)
if a:
    print("Admin       -> login: admin        parol:", ap)
