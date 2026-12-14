import os
import io
import secrets
import re
import json
import html
import queue
import base64
import asyncio
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo

import requests
import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from requests.auth import HTTPDigestAuth
from flask import Flask, request
from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from telegram import (Update, InlineKeyboardButton, InlineKeyboardMarkup,
                      ReplyKeyboardMarkup, WebAppInfo, MenuButtonWebApp)
from telegram.error import BadRequest
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          MessageHandler, ChatMemberHandler, filters, ContextTypes)

load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
for _n in ("httpx", "httpcore", "urllib3", "werkzeug", "waitress", "apscheduler"):
    logging.getLogger(_n).setLevel(logging.WARNING)
log = logging.getLogger("davomat")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024

# ===================== SOZLAMALAR =====================
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
# Bir nechta chat bo'lsa vergul bilan: 12345,-100987
TG_CHAT_IDS = [x.strip() for x in os.getenv("TELEGRAM_CHAT_ID", "").split(",") if x.strip()]
HIK_IP = os.getenv("HIKVISION_IP")
WEB_URL = os.getenv("WEB_PANEL_URL", "https://davomat.asr21call-ai.uz").rstrip("/")
HIK_USER = os.getenv("HIKVISION_USER")
HIK_PASS = os.getenv("HIKVISION_PASSWORD")
PORT = int(os.getenv("PORT", "8080"))
# HR portal: «🗂 Davomatni boshqarish» shu orqali ishlaydi (portal shu serverda, faqat 127.0.0.1)
PORTAL_API_URL = os.getenv("PORTAL_API_URL", "http://127.0.0.1:3101").rstrip("/")
PORTAL_BOT_TOKEN = os.getenv("PORTAL_BOT_TOKEN", "")


def parse_devices(s: str):
    """HIKVISION_DEVICES=192.0.2.151=Samarqand,192.0.2.30=Urgut ofis:U
    ':U' — filial prefiksi: Urgutdagi 5-ID bazada "U-5" bo'ladi, Samarqanddagi 5-ID esa "5"."""
    devices, prefixes = {}, {}
    for part in s.split(","):
        ip, _, rest = part.strip().partition("=")
        if not ip.strip():
            continue
        name, _, prefix = rest.partition(":")
        name = name.strip() or ip.strip()
        devices[ip.strip()] = name
        prefixes.setdefault(name, prefix.strip())
    return devices, prefixes


# Qurilmalar: IP -> filial nomi. Login/parol hammasi uchun bir xil (HIKVISION_USER/PASSWORD)
DEVICES, BRANCH_PREFIX = parse_devices(os.getenv("HIKVISION_DEVICES", ""))
if HIK_IP and HIK_IP not in DEVICES:
    DEVICES[HIK_IP] = "Samarqand"
    BRANCH_PREFIX.setdefault("Samarqand", "")
# Boshqa tarmoqdagi filiallar domen orqali yuboradi: http://<domen>/hik/<kalit>
# HIKVISION_REMOTE=kalit1=Kattaqo'rg'on:K,kalit2=Bulung'ur:B  (kalit — maxfiy, tasodifiy satr)
REMOTE, _remote_prefix = parse_devices(os.getenv("HIKVISION_REMOTE", ""))
for _b, _p in _remote_prefix.items():
    BRANCH_PREFIX.setdefault(_b, _p)
BRANCHES = list(BRANCH_PREFIX) or ["Samarqand"]
# Xodimlar faqat Hikvision qurilmasida qo'shiladi. Ro'yxatda yo'q odam qurilmadan o'tsa — qurilmadagi
# ismi bilan bazaga yoziladi. "*" (standart) — barcha filiallar
AUTO_ADD_BRANCHES = {x.strip() for x in os.getenv("AUTO_ADD_BRANCHES", "*").split(",") if x.strip()}


def auto_add(branch: str) -> bool:
    return "*" in AUTO_ADD_BRANCHES or branch in AUTO_ADD_BRANCHES
# Prefikssiz ID lar (web'dan qo'shilganlar ham) shu filialga tegishli
DEFAULT_BRANCH = next((b for b in BRANCHES if not BRANCH_PREFIX.get(b)), BRANCHES[0])


def emp_key(branch: str, dev_no: str) -> str:
    """Qurilmadagi ID -> bazadagi emp_no."""
    p = BRANCH_PREFIX.get(branch, "")
    return f"{p}-{dev_no}" if p else dev_no


def branch_of(key: str) -> str:
    for b, p in BRANCH_PREFIX.items():
        if p and key.startswith(p + "-"):
            return b
    return DEFAULT_BRANCH


def dev_no_of(key: str) -> str:
    p = BRANCH_PREFIX.get(branch_of(key), "")
    return key[len(p) + 1:] if p else key


def resolve_alias(key: str) -> str:
    """Qurilmadan kelgan raqam boshqa xodimning qo'shimcha Face ID si bo'lsa — asosiy raqami.
    Har safar bazadan o'qiladi: HR portalda qo'shilgani ham darhol ishlaydi."""
    try:
        with db() as c, c.cursor() as cur:
            cur.execute("SELECT emp_no FROM employee_aliases WHERE alias_emp_no=%s", (key,))
            row = cur.fetchone()
        return row[0] if row else key
    except Exception as e:
        log.warning("employee_aliases o'qilmadi: %s", e)
        with LOCK:
            return ALIAS.get(key, {}).get("emp_no", key)


def aliases_of(key: str) -> list:
    with LOCK:
        return sorted(({"alias": a, **v} for a, v in ALIAS.items() if v["emp_no"] == key), key=lambda x: x["branch"])


def work_branch(key: str) -> str:
    """Xodim hozir ishlayotgan filial: vaqtincha biriktirilgan bo'lsa — o'sha (oxirgisi), aks holda asosiy.
    Hisobotlar, ro'yxatlar va filial adminlariga xabarlar shunga qaraydi."""
    with LOCK:
        al = [v for v in ALIAS.values() if v["emp_no"] == key]
    return al[-1]["branch"] if al else branch_of(key)


def key_branches(key: str) -> set:
    """Xodim ko'rinadigan filiallar: asosiy filiali + vaqtinchalik biriktirilganlari."""
    return {branch_of(key)} | {a["branch"] for a in aliases_of(key)}

TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Tashkent"))
GRACE_MINUTES = int(os.getenv("GRACE_MINUTES", "0"))          # kechikish uchun imtiyoz
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "180"))      # eski yozuvlar o'chiriladi
WEEKEND_DAYS = {int(x) for x in os.getenv("WEEKEND_DAYS", "6").split(",") if x.strip()}  # 6 = yakshanba
SUPER_ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}


def parse_hhmm(s: str):
    s = s.strip().replace(".", ":")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{1,2}))?", s)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if h > 23 or mi > 59:
        return None
    return time(h, mi)


DEFAULT_START = parse_hhmm(os.getenv("DEFAULT_START", "09:00")) or time(9, 0)
DEFAULT_END = parse_hhmm(os.getenv("DEFAULT_END", "18:00")) or time(18, 0)

WEEKDAYS = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]


def now_local() -> datetime:
    return datetime.now(TZ).replace(tzinfo=None)


def esc(s) -> str:
    return html.escape(str(s))


def fmt_min(m) -> str:
    m = int(m or 0)
    return f"{m} daq" if m < 60 else f"{m // 60} soat {m % 60} daq"


# ===================== BAZA (connection pool) =====================
_pool = None
_pool_lock = threading.Lock()


def get_pool():
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadedConnectionPool(
                1, 3,
                host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT", "5432"), database=os.getenv("DB_NAME"),
                user=os.getenv("DB_USER"), password=os.getenv("DB_PASS"),
            )
        return _pool


@contextmanager
def db():
    p = get_pool()
    conn = p.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        p.putconn(conn)


def init_db():
    with db() as c, c.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS attendance (
                id SERIAL PRIMARY KEY,
                employee_name TEXT,
                event_type TEXT,
                event_time TIMESTAMP,
                late_minutes INT DEFAULT 0
            )""")
        cur.execute("ALTER TABLE attendance ADD COLUMN IF NOT EXISTS emp_no TEXT")
        cur.execute("ALTER TABLE attendance ADD COLUMN IF NOT EXISTS serial_no BIGINT")
        cur.execute("ALTER TABLE attendance ADD COLUMN IF NOT EXISTS device TEXT")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_att_dev_serial ON attendance(device, serial_no)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_att_time ON attendance(event_time)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_att_emp_time ON attendance(emp_no, event_time)")
        # Qo'shimcha Face ID: boshqa filial qurilmasidagi raqam (P-57) asosiy xodimga (emp_no) yoziladi.
        # HR portal ham shu jadvalni yuritadi (bot portal API orqali qo'shadi/olib tashlaydi).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS employee_aliases (
                alias_emp_no TEXT PRIMARY KEY,
                emp_no TEXT NOT NULL REFERENCES employees(emp_no) ON DELETE CASCADE,
                branch TEXT NOT NULL,
                dev_no TEXT NOT NULL,
                created_by TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CHECK (alias_emp_no <> emp_no)
            )""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS employees (
                emp_no TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                work_start TIME NOT NULL,
                active BOOLEAN NOT NULL DEFAULT TRUE
            )""")
        cur.execute("ALTER TABLE employees ADD COLUMN IF NOT EXISTS work_end TIME NOT NULL DEFAULT '18:00'")
        cur.execute("ALTER TABLE employees ADD COLUMN IF NOT EXISTS department TEXT")
        cur.execute("ALTER TABLE employees ADD COLUMN IF NOT EXISTS job_title TEXT")
        cur.execute("ALTER TABLE employees ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now()")
        cur.execute("CREATE TABLE IF NOT EXISTS admins (tg_id BIGINT PRIMARY KEY, name TEXT)")
        cur.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'admin'")
        cur.execute("CREATE TABLE IF NOT EXISTS chats (chat_id BIGINT PRIMARY KEY, title TEXT)")
        # Har bir chat (admin shaxsiy chati yoki guruh) uchun qaysi xabarlar borishi
        cur.execute("""
            CREATE TABLE IF NOT EXISTS notify_prefs (
                chat_id TEXT PRIMARY KEY,
                on_in BOOLEAN NOT NULL DEFAULT TRUE,
                on_out BOOLEAN NOT NULL DEFAULT TRUE,
                on_report BOOLEAN NOT NULL DEFAULT TRUE
            )""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS config_version (
                id INT PRIMARY KEY DEFAULT 1 CHECK (id=1),
                version BIGINT NOT NULL DEFAULT 1
            )""")
        cur.execute("INSERT INTO config_version (id, version) VALUES (1, 1) ON CONFLICT DO NOTHING")
        # Filiallar ro'yxati .env da; web panel ham shu jadvaldan o'qiydi
        cur.execute("""
            CREATE TABLE IF NOT EXISTS branches (
                name TEXT PRIMARY KEY,
                prefix TEXT NOT NULL DEFAULT '',
                sort_order INT NOT NULL DEFAULT 0
            )""")
        for i, b in enumerate(BRANCHES):
            cur.execute("""INSERT INTO branches (name, prefix, sort_order) VALUES (%s,%s,%s)
                           ON CONFLICT (name) DO UPDATE SET prefix=EXCLUDED.prefix, sort_order=EXCLUDED.sort_order""",
                        (b, BRANCH_PREFIX.get(b, ""), i))
        cur.execute("DELETE FROM branches WHERE NOT (name = ANY(%s))", (BRANCHES,))
        # Qurilma soati va server vaqti farqi (filial bo'yicha), qayta ishga tushganda ham saqlanadi
        cur.execute("""
            CREATE TABLE IF NOT EXISTS device_clock (
                branch TEXT PRIMARY KEY,
                skew_seconds INTEGER NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""")
        # Botdan web panelga parolsiz kirish uchun bir martalik havolalar (5 daqiqa)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS web_login_tokens (
                token TEXT PRIMARY KEY,
                tg_id BIGINT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL
            )""")
        # Adminga biriktirilgan filiallar (superadmin belgilaydi). Superadmin hammasini ko'radi.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS admin_branches (
                tg_id BIGINT NOT NULL REFERENCES admins(tg_id) ON DELETE CASCADE,
                branch TEXT NOT NULL REFERENCES branches(name) ON DELETE CASCADE ON UPDATE CASCADE,
                PRIMARY KEY (tg_id, branch)
            )""")


# ===================== KESH (DB ga ortiqcha so'rov bormasligi uchun) =====================
EMP = {}        # emp_no -> {"name", "start", "active", "branch"}
ALIAS = {}      # qo'shimcha raqam (P-57) -> {"emp_no", "branch", "dev_no"}
ADMINS = {}     # tg_id -> {"name", "role": superadmin|admin|viewer, "branches": set}
CHATS = {}      # chat_id -> title
PREFS = {}      # str(chat_id) -> {"in", "out", "report"}; yo'q bo'lsa hammasi yoqilgan
PREF_KINDS = {"in": "Keldi xabarlari", "out": "Ketdi xabarlari", "report": "Ish boshlanishi hisoboti"}
_last_config_version = 0
LOCK = threading.Lock()



def bump_config_version(cur):
    cur.execute("""
        INSERT INTO config_version (id, version) VALUES (1, 1)
        ON CONFLICT (id) DO UPDATE SET version = config_version.version + 1
    """)


def _fetch_config(cur):
    cur.execute("SELECT emp_no, name, work_start, active, work_end FROM employees")
    emps = {r[0]: {"name": r[1], "start": r[2], "active": r[3], "end": r[4], "branch": branch_of(r[0])}
            for r in cur.fetchall()}
    cur.execute("""SELECT a.tg_id, COALESCE(a.name,''), a.role,
                          COALESCE(array_agg(ab.branch) FILTER (WHERE ab.branch IS NOT NULL), '{}')
                   FROM admins a LEFT JOIN admin_branches ab ON ab.tg_id = a.tg_id
                   GROUP BY a.tg_id, a.name, a.role""")
    admins = {r[0]: {"name": r[1], "role": r[2], "branches": set(r[3])} for r in cur.fetchall()}
    cur.execute("SELECT chat_id, COALESCE(title,'') FROM chats")
    chats = {r[0]: r[1] for r in cur.fetchall()}
    cur.execute("SELECT chat_id, on_in, on_out, on_report FROM notify_prefs")
    prefs = {r[0]: {"in": r[1], "out": r[2], "report": r[3]} for r in cur.fetchall()}
    try:
        cur.execute("SELECT alias_emp_no, emp_no, branch, dev_no FROM employee_aliases ORDER BY created_at")
        aliases = {r[0]: {"emp_no": r[1], "branch": r[2], "dev_no": r[3]} for r in cur.fetchall()}
    except Exception:
        cur.connection.rollback()
        aliases = {}
    for v in aliases.values():      # created_at bo'yicha tartiblangan: oxirgisi ustun
        if v["emp_no"] in emps:
            emps[v["emp_no"]]["branch"] = v["branch"]
    with LOCK:
        EMP.clear(); EMP.update(emps)
        ALIAS.clear(); ALIAS.update(aliases)
        ADMINS.clear(); ADMINS.update(admins)
        CHATS.clear(); CHATS.update(chats)
        PREFS.clear(); PREFS.update(prefs)


def load_caches():
    global _last_config_version
    with db() as c, c.cursor() as cur:
        _fetch_config(cur)
        cur.execute("SELECT version FROM config_version WHERE id=1")
        ver_row = cur.fetchone()
        if ver_row:
            _last_config_version = ver_row[0]


def check_config_version():
    """Web yoki boshqa joydan o'zgargan xodimlar/adminlarni 30 soniyada yangilash"""
    global _last_config_version
    try:
        with db() as c, c.cursor() as cur:
            cur.execute("SELECT version FROM config_version WHERE id=1")
            ver_row = cur.fetchone()
            if ver_row and ver_row[0] != _last_config_version:
                log.info("Config versiyasi o'zgardi (%s -> %s), keshlar yangilanmoqda...",
                         _last_config_version, ver_row[0])
                _last_config_version = ver_row[0]
                _fetch_config(cur)
    except Exception as e:
        log.warning("Config versiya tekshirishda xatolik: %s", e)


def is_admin(uid: int) -> bool:
    return uid in SUPER_ADMINS or uid in ADMINS


def is_super(uid: int) -> bool:
    with LOCK:
        return uid in SUPER_ADMINS or ADMINS.get(uid, {}).get("role") == "superadmin"


def can_edit(uid: int) -> bool:
    """viewer — faqat ko'radi"""
    with LOCK:
        return uid in SUPER_ADMINS or ADMINS.get(uid, {}).get("role") in ("superadmin", "admin")


def allowed_branches(uid: int) -> list:
    """Superadmin — barcha filiallar, admin — faqat biriktirilganlari (BRANCHES tartibida)."""
    if is_super(uid):
        return list(BRANCHES)
    with LOCK:
        mine = ADMINS.get(uid, {}).get("branches", set())
    return [b for b in BRANCHES if b in mine]


def can_see(uid: int, branch: str) -> bool:
    return branch in allowed_branches(uid)


def all_admin_ids() -> list:
    with LOCK:
        return sorted(SUPER_ADMINS | set(ADMINS))


def admins_for_branch(branch: str) -> list:
    """Shu filial xabarlarini oladigan adminlar: superadminlar + filial biriktirilganlar."""
    return [a for a in all_admin_ids() if can_see(a, branch)]


# ---- xodimlar ----
def upsert_employee(emp_no, name, start: time):
    with db() as c, c.cursor() as cur:
        cur.execute("""
            INSERT INTO employees (emp_no, name, work_start, work_end, active) VALUES (%s,%s,%s,%s,TRUE)
            ON CONFLICT (emp_no) DO UPDATE
            SET name = EXCLUDED.name, work_start = EXCLUDED.work_start, work_end = EXCLUDED.work_end, active = TRUE
        """, (emp_no, name, start, DEFAULT_END))
        # Versiya o'zgarishi bilan web aggregator oldingi o'tishlarini ham kunlik jadvalga yig'adi
        bump_config_version(cur)
    wb = work_branch(emp_no)   # LOCK ichida chaqirilmaydi (u ham LOCK oladi)
    with LOCK:
        EMP[emp_no] = {"name": name, "start": start, "end": DEFAULT_END, "active": True, "branch": wb}


def set_work_start(emp_no, start: time):
    with db() as c, c.cursor() as cur:
        cur.execute("UPDATE employees SET work_start=%s WHERE emp_no=%s", (start, emp_no))
        bump_config_version(cur)
    with LOCK:
        if emp_no in EMP:
            EMP[emp_no]["start"] = start


def set_work_end(emp_no, end: time):
    with db() as c, c.cursor() as cur:
        cur.execute("UPDATE employees SET work_end=%s WHERE emp_no=%s", (end, emp_no))
        bump_config_version(cur)
    with LOCK:
        if emp_no in EMP:
            EMP[emp_no]["end"] = end


def set_active(emp_no, active: bool):
    with db() as c, c.cursor() as cur:
        cur.execute("UPDATE employees SET active=%s WHERE emp_no=%s", (active, emp_no))
        bump_config_version(cur)
    with LOCK:
        if emp_no in EMP:
            EMP[emp_no]["active"] = active


# ---- adminlar / chatlar ----
def add_admin(tg_id: int, name: str):
    with db() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO admins (tg_id, name) VALUES (%s,%s)
                       ON CONFLICT (tg_id) DO UPDATE SET name=EXCLUDED.name""", (tg_id, name))
        bump_config_version(cur)
    with LOCK:
        ADMINS.setdefault(tg_id, {"name": name, "role": "admin", "branches": set()})


def remove_admin(tg_id: int):
    with db() as c, c.cursor() as cur:
        cur.execute("DELETE FROM admins WHERE tg_id=%s", (tg_id,))
        bump_config_version(cur)
    with LOCK:
        ADMINS.pop(tg_id, None)


def toggle_admin_branch(tg_id: int, branch: str):
    with LOCK:
        has = branch in ADMINS.get(tg_id, {}).get("branches", set())
    with db() as c, c.cursor() as cur:
        if has:
            cur.execute("DELETE FROM admin_branches WHERE tg_id=%s AND branch=%s", (tg_id, branch))
        else:
            cur.execute("INSERT INTO admin_branches (tg_id, branch) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                        (tg_id, branch))
        bump_config_version(cur)
    with LOCK:
        if tg_id in ADMINS:
            (ADMINS[tg_id]["branches"].discard if has else ADMINS[tg_id]["branches"].add)(branch)


ROLE_NAMES = {"superadmin": "Superadmin", "admin": "Admin", "viewer": "Ko'ruvchi"}


def create_web_login(tg_id: int) -> str:
    """Web panelga brauzerda kirish uchun bir martalik, 5 daqiqalik havola."""
    token = secrets.token_urlsafe(24)
    with db() as c, c.cursor() as cur:
        cur.execute("DELETE FROM web_login_tokens WHERE expires_at < now() OR tg_id = %s", (tg_id,))
        cur.execute("INSERT INTO web_login_tokens (token, tg_id, expires_at) VALUES (%s, %s, now() + interval '5 minutes')",
                    (token, tg_id))
    return f"{WEB_URL}/#login={token}"


def set_admin_role(tg_id: int, role: str):
    with db() as c, c.cursor() as cur:
        cur.execute("UPDATE admins SET role=%s WHERE tg_id=%s", (role, tg_id))
        bump_config_version(cur)
    with LOCK:
        if tg_id in ADMINS:
            ADMINS[tg_id]["role"] = role


def list_admins():
    with db() as c, c.cursor() as cur:
        # tg_id=1 — web panel login hisobi, Telegram akkaunt emas
        cur.execute("SELECT tg_id, COALESCE(name,'') FROM admins WHERE tg_id > 1000 ORDER BY tg_id")
        return cur.fetchall()


def add_chat(chat_id, title):
    with db() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO chats (chat_id, title) VALUES (%s,%s)
                       ON CONFLICT (chat_id) DO UPDATE SET title=EXCLUDED.title""", (chat_id, title))
        bump_config_version(cur)
    with LOCK:
        CHATS[chat_id] = title


def remove_chat(chat_id):
    with db() as c, c.cursor() as cur:
        cur.execute("DELETE FROM chats WHERE chat_id=%s", (chat_id,))
        bump_config_version(cur)
    with LOCK:
        CHATS.pop(chat_id, None)


# ---- bildirishnoma sozlamalari ----
def get_prefs(chat_id) -> dict:
    with LOCK:
        return dict(PREFS.get(str(chat_id), {"in": True, "out": True, "report": True}))


def toggle_pref(chat_id, kind: str) -> dict:
    p = get_prefs(chat_id)
    p[kind] = not p[kind]
    with db() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO notify_prefs (chat_id, on_in, on_out, on_report) VALUES (%s,%s,%s,%s)
                       ON CONFLICT (chat_id) DO UPDATE SET on_in=EXCLUDED.on_in, on_out=EXCLUDED.on_out,
                       on_report=EXCLUDED.on_report""", (str(chat_id), p["in"], p["out"], p["report"]))
        bump_config_version(cur)
    with LOCK:
        PREFS[str(chat_id)] = p
    return p


def cleanup_old():
    cutoff = now_local() - timedelta(days=RETENTION_DAYS)
    with db() as c, c.cursor() as cur:
        # daily_attendance jadvali bo'lsa, yig'ilgan kunlargacha bo'lgan sanani tekshiramiz
        try:
            cur.execute("SELECT to_regclass('daily_attendance')")
            reg = cur.fetchone()
            if reg and reg[0]:
                cur.execute("SELECT MAX(day) FROM daily_attendance")
                max_agg = cur.fetchone()
                if max_agg and max_agg[0]:
                    max_dt = datetime.combine(max_agg[0], time.min)
                    if max_dt < cutoff:
                        cutoff = max_dt
        except Exception as e:
            log.warning("cleanup_old check daily_attendance: %s", e)
        cur.execute("DELETE FROM attendance WHERE event_time < %s", (cutoff,))
        log.info("Eski yozuvlar o'chirildi: %s", cur.rowcount)


def save_event(emp_no, name, etype, t: datetime, late, serial_no=None, device=None):
    with db() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO attendance (emp_no, employee_name, event_type, event_time, late_minutes,
                                               serial_no, device)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""", (emp_no, name, etype, t, late, serial_no, device))
    # daily_attendance ni faqat web aggregator yozadi (tuzatishlar, taqvim hisobga olinadi)


def event_exists(device, serial_no) -> bool:
    """Qurilma qayta ulanganda saqlangan eventlarni qayta yuboradi — takrorini bazaga yozmaymiz."""
    if serial_no is None:
        return False
    with db() as c, c.cursor() as cur:
        cur.execute("SELECT 1 FROM attendance WHERE device=%s AND serial_no=%s LIMIT 1", (device, serial_no))
        return cur.fetchone() is not None


_ci = {"day": None, "ids": set()}
_ci_lock = threading.Lock()


def has_checkin_today(emp_no, d: date) -> bool:
    """Kunda bitta marta DB dan o'qiladi, qolgan tekshiruvlar xotiradan."""
    with _ci_lock:
        if _ci["day"] != d:
            s0 = datetime.combine(d, time.min)
            with db() as c, c.cursor() as cur:
                cur.execute("""SELECT DISTINCT emp_no FROM attendance WHERE event_type='checkIn'
                               AND event_time >= %s AND event_time < %s""", (s0, s0 + timedelta(days=1)))
                _ci["ids"] = {r[0] for r in cur.fetchall()}
            _ci["day"] = d
        return emp_no in _ci["ids"]


def mark_checkin(emp_no, d: date):
    with _ci_lock:
        if _ci["day"] == d:
            _ci["ids"].add(emp_no)


def calc_late(t: datetime, start: time) -> int:
    base = datetime.combine(t.date(), start)
    if t <= base + timedelta(minutes=GRACE_MINUTES):
        return 0
    return max(1, int((t - base).total_seconds() // 60))


# ===================== TELEGRAMGA RASM YUBORISH (navbat) =====================
SEND_Q = queue.Queue(maxsize=50)
UNKNOWN_SEEN = {}  # emp_no -> {"branch", "no", "name"}: ro'yxatda yo'q, qurilmadan kelgan ID lar
_last_event = {}   # (emp_no, type) -> datetime  (takroriy signalni filtrlash)


def tg_targets(kind: str, branch: str):
    """kind: "in" / "out" — chat, guruhlar va adminlar; har biri o'z sozlamasiga ko'ra.
    "admin" — faqat adminlarning shaxsiy chati (yangi ID haqida xabar).
    Adminlarga faqat o'zlariga biriktirilgan filial xabarlari boradi."""
    with LOCK:
        groups = [str(g) for g in CHATS]
    admins = [str(a) for a in admins_for_branch(branch)]
    if kind == "admin":
        return admins
    targets = list(dict.fromkeys(TG_CHAT_IDS + groups + admins))
    if not targets:
        log.warning("Xabar yuboradigan chat yo'q: TELEGRAM_CHAT_ID yoki ADMIN_IDS ni to'ldiring")
    return [t for t in targets if get_prefs(t)[kind]]


def tg_worker():
    """Bitta fon oqimi navbatdan oladi: server ustiga thread'lar to'planmaydi.
    Rasm faqat bir marta yuklanadi, qolgan chatlarga file_id orqali yuboriladi."""
    session = requests.Session()
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto"
    msg_url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    while True:
        caption, img, kind, markup, branch = SEND_Q.get()
        try:
            file_id = None
            for chat in tg_targets(kind, branch):
                try:
                    data = {"chat_id": chat, "caption": caption, "parse_mode": "HTML"}
                    if markup:
                        data["reply_markup"] = json.dumps(markup.to_dict())
                    if img is None:
                        data["text"] = data.pop("caption")
                        r = session.post(msg_url, data=data, timeout=15)
                    elif file_id:
                        data["photo"] = file_id
                        r = session.post(url, data=data, timeout=15)
                    else:
                        r = session.post(url, data=data, files={"photo": ("face.jpg", img)}, timeout=25)
                    j = r.json()
                    if j.get("ok"):
                        log.debug("  -> Telegramga yuborildi: %s", chat)
                        if img is not None and not file_id:
                            file_id = j["result"]["photo"][-1]["file_id"]
                    else:
                        log.warning("Telegram xato (%s): %s", chat, j.get("description"))
                except Exception as e:
                    log.warning("Yuborishda xato (%s): %s", chat, e)
        finally:
            SEND_Q.task_done()


def enqueue_photo(caption, img, kind, branch, markup=None):
    try:
        SEND_Q.put_nowait((caption, img, kind, markup, branch))
    except queue.Full:
        log.warning("Navbat to'lgan, xabar tashlab yuborildi")


# ---- Qurilma soati: server vaqtiga tenglash ----
# Har bir eventda farq = server vaqti - qurilma vaqti. Jonli event deyarli darhol keladi, keyinroq
# yuborilgan (oflayn) eventlarda farq kattaroq bo'ladi — shuning uchun eng kichik farq soat xatosi deb olinadi.
CLOCK_MIN_FIX = 60            # 1 daqiqadan kichik farq tuzatilmaydi
CLOCK_WINDOW = timedelta(hours=6)
_clock_obs = {}               # filial -> [(server vaqti, farq soniya)]
CLOCK_SKEW = {}               # filial -> tuzatish (soniya), device_clock jadvalida saqlanadi
_clock_noticed = {}           # filial -> xabar qilingan tuzatish (daqiqa)


def load_clock_skew():
    with db() as c, c.cursor() as cur:
        cur.execute("SELECT branch, skew_seconds FROM device_clock")
        CLOCK_SKEW.update({b: int(v) for b, v in cur.fetchall()})
    _clock_noticed.update({b: round(v / 60) for b, v in CLOCK_SKEW.items()})


def _save_skew(place, skew):
    try:
        with db() as c, c.cursor() as cur:
            cur.execute("""INSERT INTO device_clock (branch, skew_seconds, updated_at) VALUES (%s,%s,now())
                           ON CONFLICT (branch) DO UPDATE SET skew_seconds=EXCLUDED.skew_seconds,
                           updated_at=now()""", (place, skew))
    except Exception as e:
        log.warning("Soat farqini saqlab bo'lmadi: %s", e)


def device_clock_fix(place: str, t: datetime) -> datetime:
    """Qurilma vaqtini server (Toshkent) vaqtiga keltiradi."""
    now = now_local()
    diff = (now - t).total_seconds()
    obs = [(at, d) for at, d in _clock_obs.get(place, []) if now - at < CLOCK_WINDOW][-30:]
    obs.append((now, diff))
    _clock_obs[place] = obs
    old = CLOCK_SKEW.get(place)
    new = old
    lowest = min(d for _, d in obs)
    if old is None:
        if len(obs) >= 2 or diff <= 600:   # birinchi kuzatuv eski (oflayn) event bo'lishi mumkin
            new = lowest
    elif lowest < old:                      # jonli event farqni kichraytiradi
        new = lowest
    # Qurilma soati orqaga surilsa: ketma-ket 3 ta, kamida 2 daqiqa oralig'ida kelgan, bir-biriga yaqin farq
    last = obs[-3:]
    if len(last) == 3 and (last[-1][0] - last[0][0]).total_seconds() >= 120 and \
            max(d for _, d in last) - min(d for _, d in last) < 120:
        c = min(d for _, d in last)
        if new is None or abs(c - new) >= 30:
            new = c
            _clock_obs[place] = last
    if new is not None and new != old:
        CLOCK_SKEW[place] = int(new)
        if old is None or abs(new - old) >= 30:
            _save_skew(place, int(new))
    skew = CLOCK_SKEW.get(place, 0)
    if abs(skew) < CLOCK_MIN_FIX:
        return t
    mins = round(skew / 60)
    if _clock_noticed.get(place) != mins:
        _clock_noticed[place] = mins
        log.warning("%s qurilmasi soati %s daqiqa %s — server vaqtiga tenglanadi",
                    place, abs(mins), "orqada" if mins > 0 else "oldinda")
        enqueue_photo(
            f"🕒 <b>{esc(place)}</b> qurilmasining soati server vaqtidan <b>{abs(mins) // 60} soat "
            f"{abs(mins) % 60} daqiqa {'orqada' if mins > 0 else 'oldinda'}</b>.\n"
            "Endi bu filial eventlari avtomatik server vaqtiga tenglanadi — hisobot va xabarlarda "
            "to'g'ri vaqt chiqadi.", None, "admin", place)
    return t + timedelta(seconds=skew)


# ===================== QURILMALAR (ISAPI) =====================
DEVICE_TZ = "CST-5:00:00"   # Hikvision yozuvi: (GMT+05:00) Toshkent


def isapi(ip, method, path, **kw):
    r = requests.request(method, f"http://{ip}{path}", auth=HTTPDigestAuth(HIK_USER, HIK_PASS), timeout=10, **kw)
    r.raise_for_status()
    return r


def sync_device_time(ip) -> str:
    """Qurilma soatini server vaqtiga (Toshkent) tenglash. Barcha qurilmalar bitta vaqtda ishlaydi."""
    xml = isapi(ip, "GET", "/ISAPI/System/time").text
    m = re.search(r"<localTime>([^<]+)</localTime>", xml)
    z = re.search(r"<timeZone>([^<]+)</timeZone>", xml)
    dev_t = datetime.fromisoformat(m.group(1)) if m else None
    if dev_t and dev_t.tzinfo:
        dev_t = dev_t.astimezone(TZ).replace(tzinfo=None)
    diff = abs((now_local() - dev_t).total_seconds()) if dev_t else None
    if diff is not None and diff < 30 and z and z.group(1) == DEVICE_TZ:
        return "to'g'ri"
    now_s = datetime.now(TZ).replace(microsecond=0).isoformat()
    body = re.sub(r"<timeMode>[^<]*</timeMode>", "<timeMode>manual</timeMode>", xml)
    body = re.sub(r"<localTime>[^<]*</localTime>", f"<localTime>{now_s}</localTime>", body)
    body = re.sub(r"<timeZone>[^<]*</timeZone>", f"<timeZone>{DEVICE_TZ}</timeZone>", body)
    isapi(ip, "PUT", "/ISAPI/System/time", data=body.encode(), headers={"Content-Type": "application/xml"})
    return f"tuzatildi (farq {int(diff or 0)} s)"


def fetch_device_users(ip) -> dict:
    """Qurilmadagi barcha xodimlar: {ID: ism}"""
    users, pos = {}, 0
    while True:
        j = isapi(ip, "POST", "/ISAPI/AccessControl/UserInfo/Search?format=json", json={
            "UserInfoSearchCond": {"searchID": "davomat", "searchResultPosition": pos, "maxResults": 30}
        }).json().get("UserInfoSearch", {})
        for u in j.get("UserInfo") or []:
            no = str(u.get("employeeNo") or "").strip()
            if no:
                users[no] = (u.get("name") or "").strip()
        n = int(j.get("numOfMatches") or 0)
        pos += n
        if j.get("responseStatusStrg") != "MORE" or n == 0 or pos > 5000:
            return users


def sync_device_users(ip, place) -> list:
    """Qurilmada bor, bazada hech qachon bo'lmagan xodimlarni qo'shadi (o'chirilganlar tiklanmaydi,
    web/botda tahrirlangan ism ustiga yozilmaydi)."""
    added = []
    for no, name in fetch_device_users(ip).items():
        key = emp_key(place, no)
        with LOCK:
            known = key in EMP or key in ALIAS
        # Boshqa filial xodimining qo'shimcha Face ID si — alohida xodim emas
        if not known and resolve_alias(key) == key:
            upsert_employee(key, name or f"Xodim {no}", DEFAULT_START)
            added.append((no, name or f"Xodim {no}"))
    return added


def sync_devices() -> list:
    """Lokal tarmoqdagi qurilmalar: vaqt + xodimlar. Domen orqali ulanganlarga server ulana olmaydi."""
    report = []
    for ip, place in DEVICES.items():
        try:
            tstat = sync_device_time(ip)
        except Exception as e:
            tstat = f"xato: {type(e).__name__}"
            log.warning("Qurilma %s vaqti: %s", ip, str(e)[-160:])
        try:
            added = sync_device_users(ip, place)
            ustat = f"{len(added)} ta yangi xodim" if added else "yangi xodim yo'q"
        except Exception as e:
            added, ustat = [], f"xato: {type(e).__name__}"
        log.info("Qurilma %s (%s): vaqt %s, %s", place, ip, tstat, ustat)
        report.append((place, ip, tstat, ustat))
        if added:
            lines = "\n".join(f"• {esc(n)} (ID {esc(no)})" for no, n in added[:40])
            more = f"\n… jami {len(added)}" if len(added) > 40 else ""
            enqueue_photo(f"🆕 <b>{esc(place)}</b> qurilmasidan yangi xodimlar qo'shildi "
                          f"(ish boshlanishi {DEFAULT_START:%H:%M}):\n{lines}{more}", None, "admin", place)
    return report


# ===================== HIKVISION WEBHOOK =====================
def event_device_ip(data) -> str:
    """Qurilma o'z IP sini eventda yuboradi; NAT orqasidagi filialda remote_addr router IP si bo'ladi."""
    ip = str(data.get("ipAddress") or "").strip()
    if ip in DEVICES:
        return ip
    if request.remote_addr in DEVICES:
        return request.remote_addr
    return ip or request.remote_addr or ""


def extract_image(inner, data, dev_ip):
    if request.files:
        for key in request.files:
            f = request.files[key]
            if f.filename:
                return f.read()
    b64 = inner.get("facePicBinaryData") or data.get("facePicBinaryData")
    if b64:
        try:
            return base64.b64decode(b64)
        except Exception:
            pass
    pic_url = inner.get("pictureURL") or data.get("pictureURL")
    if pic_url and not dev_ip:
        log.debug("  -> masofadagi qurilma rasmni URL bilan yubordi, olib bo'lmaydi: %s", pic_url[:80])
    elif pic_url:
        if pic_url.startswith("/"):
            pic_url = f"http://{dev_ip}{pic_url}"
        try:
            r = requests.get(pic_url, auth=HTTPDigestAuth(HIK_USER, HIK_PASS), timeout=5)
            if r.status_code == 200:
                return r.content
        except Exception:
            pass
    return None


def _trunc(o, n=120):
    if isinstance(o, dict):
        return {k: _trunc(v, n) for k, v in o.items()}
    if isinstance(o, list):
        return [_trunc(v, n) for v in o[:10]]
    if isinstance(o, str) and len(o) > n:
        return o[:n] + f"...({len(o)} belgi)"
    return o


# ---- Qurilmalar holati (diagnostika): oxirgi so'rov, oxirgi o'tish ----
DEV_STATE = {}   # filial -> {"seen", "kinds": {tur: soni}, "pass", "nostatus"}


def note_request(place, kind):
    st = DEV_STATE.setdefault(place, {"seen": None, "kinds": {}, "pass": None, "nostatus": None})
    now = now_local()
    if st["seen"] is None or now - st["seen"] > timedelta(hours=1):
        log.info("📡 %s qurilmasidan so'rov keldi (%s) — ulanish ishlayapti", place, kind)
    st["seen"] = now
    st["kinds"][kind] = st["kinds"].get(kind, 0) + 1


def request_place(remote_branch):
    if remote_branch:
        return remote_branch
    ip = request.remote_addr
    return DEVICES.get(ip) or f"noma'lum ({ip})"


@app.route("/hik/<token>", methods=["POST"])
def hikvision_remote(token):
    """Domen (Cloudflare Tunnel) orqali boshqa tarmoqdagi filial qurilmasi."""
    if token not in REMOTE:
        log.warning("Noto'g'ri kalit bilan so'rov: /hik/%s...", token[:4])
        return "Not found", 404
    return hikvision_listener(remote_branch=REMOTE[token])


@app.route("/", methods=["POST"])
def hikvision_listener(remote_branch=None):
    event_data = request.form.get("AccessControllerEvent")
    place0 = request_place(remote_branch)
    if not event_data:
        note_request(place0, "bo'sh/heartbeat")
        body = request.get_data(cache=True, as_text=False)[:600]
        log.debug("DIQQAT: AccessControllerEvent maydoni yo'q. content_type=%s form_keys=%s files=%s body=%r",
                 request.content_type, list(request.form.keys()), list(request.files.keys()), body)
        return "OK", 200
    # Eshik ochildi/yopildi kabi eventlarni JSON ochmasdan tashlaymiz
    if "attendanceStatus" not in event_data and '"label"' not in event_data:
        if '"employeeNoString"' in event_data:
            # Xodim tanildi, lekin Keldim/Ketdim holati yo'q — qurilmada "Attendance status" sozlanmagan
            note_request(place0, "holatsiz o'tish")
            st = DEV_STATE[place0]
            if st["nostatus"] != now_local().date():
                st["nostatus"] = now_local().date()
                log.warning("%s: xodim o'tdi, lekin Keldim/Ketdim holati yo'q — event hisobga olinmadi", place0)
                enqueue_photo(
                    f"⚠️ <b>{esc(place0)}</b> qurilmasidan xodim o'tdi, lekin <b>Keldim/Ketdim</b> holati "
                    "kelmadi, shuning uchun hisobga olinmadi.\nQurilmada: <b>Attendance → Attendance Mode / "
                    "Attendance Status</b> ni yoqing (Keldim = Check In, Ketdim = Check Out).",
                    None, "admin", place0 if place0 in BRANCHES else None)
        else:
            note_request(place0, "boshqa event")
        return "OK", 200
    note_request(place0, "o'tish")
    try:
        data = json.loads(event_data)
        if data.get("eventType") == "heartBeat":
            return "OK", 200
        inner = data.get("AccessControllerEvent", {}) or {}
        if os.getenv("DEBUG_EVENTS", "0") == "1":
            log.info("RAW: %s", json.dumps(_trunc(data), ensure_ascii=False))

        emp_no = str(inner.get("employeeNoString") or "").strip()
        dev_name = inner.get("name")
        # Masofadagi filialning lokal IP si bizga ochiq emas (rasm faqat so'rov ichidan olinadi)
        dev_ip = None if remote_branch else event_device_ip(data)
        log.debug("EVENT: dev=%s id=%r name=%r status=%r label=%r time=%r files=%s",
                 remote_branch or dev_ip, emp_no, dev_name, inner.get("attendanceStatus"), inner.get("label"),
                 data.get("dateTime"), list(request.files.keys()))
        if not remote_branch and dev_ip not in DEVICES:
            # Noma'lum qurilma ID lari boshqa filial xodimlari bilan aralashib ketmasin
            log.warning("Noma'lum qurilma %s — HIKVISION_DEVICES ga qo'shing", dev_ip)
            return "OK", 200
        place = remote_branch or DEVICES[dev_ip]
        if not emp_no and not dev_name:
            log.debug("  -> tashlandi: xodim tanilmagan (ID va ism yo'q)")
            return "OK", 200
        dev_no = emp_no or dev_name
        emp_no = emp_key(place, dev_no)
        # Vaqtincha shu filialda ishlayotgan boshqa filial xodimi: asosiy raqamiga yoziladi
        emp_no = resolve_alias(emp_no)

        # Vaqt (server vaqt mintaqasidan qat'i nazar Toshkent vaqtiga keltiriladi)
        try:
            t = datetime.fromisoformat(data.get("dateTime", ""))
            if t.tzinfo:
                t = t.astimezone(TZ).replace(tzinfo=None)
            t = device_clock_fix(place, t)
        except Exception:
            t = now_local()

        attendance = inner.get("attendanceStatus")
        label = inner.get("label")
        if attendance == "checkIn" or label == "Keldim":
            etype = "checkIn"
        elif attendance == "checkOut" or label == "Ketdim":
            etype = "checkOut"
        else:
            log.debug("  -> tashlandi: Keldim/Ketdim emas (status/label mos kelmadi)")
            return "OK", 200

        # Faqat admin ro'yxatga qo'shgan, faol xodimlar
        with LOCK:
            info = EMP.get(emp_no)
        if not info and auto_add(place):
            # Hech qachon ro'yxatda bo'lmagan (o'chirilgan emas) — qurilmadagi ism bilan qo'shamiz
            dev_name = (dev_name or "").strip() or f"Xodim {dev_no}"
            upsert_employee(emp_no, dev_name, DEFAULT_START)
            UNKNOWN_SEEN.pop(emp_no, None)
            with LOCK:
                info = EMP.get(emp_no)
            log.info("🆕 Avtomatik qo'shildi: %s | %s (ID %s)", place, dev_name, dev_no)
            enqueue_photo(
                f"🆕 <b>{esc(place)}</b>: yangi xodim avtomatik qo'shildi\n"
                f"👤 {esc(dev_name)}\n🆔 ID: {esc(dev_no)}\n⏰ Ish boshlanishi: {DEFAULT_START:%H:%M}",
                None, "admin", place, ikb([[("⏰ Vaqtni o'zgartirish", f"wt:{emp_no}")]]))
        elif info and not info["active"] and auto_add(place) and dev_name and \
                " ".join(dev_name.split()).casefold() != " ".join(info["name"].split()).casefold():
            # O'chirilgan xodimning ID si qurilmada boshqa odamga berilgan — yangi xodim sifatida tiklaymiz
            old_name = info["name"]
            dev_name = dev_name.strip()
            upsert_employee(emp_no, dev_name, DEFAULT_START)
            with LOCK:
                info = EMP.get(emp_no)
            log.info("🆕 ID qayta ishlatildi: %s | %s -> %s (ID %s)", place, old_name, dev_name, dev_no)
            enqueue_photo(
                f"🆕 <b>{esc(place)}</b>: yangi xodim avtomatik qo'shildi\n"
                f"👤 {esc(dev_name)}\n🆔 ID: {esc(dev_no)} (avval o'chirilgan {esc(old_name)} ning ID si)\n"
                f"⏰ Ish boshlanishi: {DEFAULT_START:%H:%M}",
                None, "admin", place, ikb([[("⏰ Vaqtni o'zgartirish", f"wt:{emp_no}")]]))
        if not info or not info["active"]:
            log.debug("  -> tashlandi: ro'yxatda yo'q yoki nofaol (ID %s)", emp_no)
            if not info:
                if emp_no not in UNKNOWN_SEEN and now_local() - t < timedelta(minutes=10):
                    enqueue_photo(
                        f"🆕 <b>{esc(place)}</b> qurilmasidan ro'yxatda yo'q xodim o'tdi:\n"
                        f"🆔 ID: {esc(dev_no)}\n👤 Qurilmadagi ismi: {esc(dev_name or '—')}\n"
                        "Bu filialda avtomatik qo'shish o'chirilgan (AUTO_ADD_BRANCHES).",
                        None, "admin", place)
                UNKNOWN_SEEN[emp_no] = {"branch": place, "no": dev_no, "name": dev_name or ""}
                if len(UNKNOWN_SEEN) > 50:
                    UNKNOWN_SEEN.pop(next(iter(UNKNOWN_SEEN)))
            return "OK", 200
        name = info["name"]

        # Rasm bo'lmasa hech narsa qilinmaydi (avvalgi mantiq saqlandi)
        image = extract_image(inner, data, dev_ip)
        if not image:
            log.debug("  -> tashlandi: rasm topilmadi")
            return "OK", 200

        # Takroriy signal (30 soniya ichida)
        key = (emp_no, etype)
        prev = _last_event.get(key)
        if prev and abs((t - prev).total_seconds()) < 30:
            log.debug("  -> tashlandi: 30 soniya ichida takror")
            return "OK", 200
        if len(_last_event) > 500:
            _last_event.clear()
        _last_event[key] = t

        serial_no = inner.get("serialNo")
        try:
            serial_no = int(serial_no) if serial_no is not None else None
        except Exception:
            serial_no = None
        if event_exists(place, serial_no):
            log.debug("  -> tashlandi: bazada bor (serialNo %s)", serial_no)
            return "OK", 200

        late = 0
        if etype == "checkIn":
            if has_checkin_today(emp_no, t.date()):
                status = "Qayta o'tish 🔁"
            else:
                late = calc_late(t, info["start"])
                status = "Kech keldi ⚠️" if late > 0 else "Vaqtida keldi ✅"
        else:
            status = "Ketdi 🚶‍♂️"

        try:
            save_event(emp_no, name, etype, t, late, serial_no=serial_no, device=place)
        except Exception as e:
            log.error("Bazaga yozishda xato: %s", e)

        caption = (f"🚪 {status}\n👤 Ism-familiya: {esc(name)}\n"
                   f"📅 Sana: {t:%d.%m.%Y}\n🕐 Vaqt: {t:%H:%M:%S}")
        if len(BRANCHES) > 1:
            caption += f"\n🏢 Filial: {esc(place)}"
        if etype == "checkIn":
            caption += f"\n⏰ Ish boshlanishi: {info['start']:%H:%M}"
        if late > 0:
            caption += f"\n⚠️ Kechikish: {fmt_min(late)}"
        if etype == "checkIn":
            mark_checkin(emp_no, t.date())
        log.info("✔ %s | %s | %s | %s | kechikish=%s", place, name, etype, f"{t:%d.%m %H:%M:%S}", late)
        DEV_STATE.setdefault(place, {"seen": None, "kinds": {}, "pass": None, "nostatus": None})["pass"] = \
            (now_local(), name, etype)
        # Qurilma oflayn paytdagi eski eventlarni keyin yuboradi — ular faqat bazaga yoziladi
        if now_local() - t > timedelta(minutes=10):
            log.info("  -> eski event, Telegramga yuborilmadi")
            return "OK", 200
        # Xabar xodimning ish filialiga (vaqtincha biriktirilgan bo'lsa — o'sha filial adminlari/guruhiga)
        enqueue_photo(caption, image, "in" if etype == "checkIn" else "out", work_branch(emp_no))
    except Exception as e:
        log.exception("Webhook xatosi: %s", e)
    return "OK", 200


# ===================== HISOBOTLAR =====================
def emp_name(key, fallback=None) -> str:
    with LOCK:
        v = EMP.get(key)
    return v["name"] if v else (fallback or f"ID {dev_no_of(key)}")


def branch_header(branch) -> str:
    return f"\n🏢 <b>{esc(branch)}</b>\n" if len(BRANCHES) > 1 else ""


NO_BRANCH_MSG = "⛔ Sizga hali filial biriktirilmagan. Superadmin'ga murojaat qiling."


def today_text(uid: int) -> str:
    branches = allowed_branches(uid)
    if not branches:
        return NO_BRANCH_MSG
    d = now_local().date()
    s = datetime.combine(d, time.min)
    with db() as c, c.cursor() as cur:
        cur.execute("""
            SELECT emp_no, MAX(employee_name),
                   MIN(event_time) FILTER (WHERE event_type='checkIn'),
                   MAX(event_time) FILTER (WHERE event_type='checkOut'),
                   COALESCE(MAX(late_minutes),0)
            FROM attendance WHERE event_time >= %s AND event_time < %s
            GROUP BY emp_no ORDER BY 3 NULLS LAST""", (s, s + timedelta(days=1)))
        rows = cur.fetchall()
        excused = excused_on(cur, d)
        manual = manual_in_on(cur, d)
        adj = adjustments_on(cur, d)
    msg = f"📅 <b>Bugungi hisobot ({d:%d.%m.%Y})</b>\n"
    for branch in branches:
        b_rows = [r for r in rows if work_branch(r[0]) == branch]
        seen = {r[0] for r in b_rows}
        with LOCK:
            extra = [(k, v["name"]) for k, v in EMP.items()
                     if v["active"] and v["branch"] == branch and k in manual and k not in seen]
        msg += branch_header(branch)
        if not b_rows and not extra:
            msg += "Bugun hali hech kim o'tmadi.\n"
        came = set()
        for emp_no, name, cin, cout, _stored_late in b_rows:
            came.add(emp_no)
            line = f"👤 {esc(emp_name(emp_no, name))}: "
            t_in, late, fixed = effective_in(emp_no, d, cin, adj)
            if t_in:
                line += f"{'⚠️' if late > 0 else '✅'} {t_in:%H:%M}"
                if late > 0:
                    line += f" (+{fmt_min(late)})"
                if fixed:
                    line += " ✍️"
            if cout:
                line += f"  🚶 {cout:%H:%M}"
            msg += line + "\n"
        for k, name in sorted(extra, key=lambda x: x[1]):
            came.add(k)
            t_in, late, _ = effective_in(k, d, None, adj)
            msg += (f"👤 {esc(name)}: {'⚠️' if late > 0 else '✅'} {t_in:%H:%M}"
                    + (f" (+{fmt_min(late)})" if late > 0 else "") + " ✍️ (qo'lda kiritildi)\n")
        with LOCK:
            absent = [v["name"] for k, v in EMP.items()
                      if v["active"] and v["branch"] == branch and k not in came and k not in excused]
            exc = [(v["name"], excused[k]) for k, v in EMP.items()
                   if v["active"] and v["branch"] == branch and k not in came and k in excused]
        if absent and (b_rows or extra):
            msg += "❌ <b>Hali kelmaganlar:</b> " + ", ".join(esc(n) for n in sorted(absent)) + "\n"
        if exc:
            msg += excused_line(exc) + "\n"
    return msg


def excused_on(cur, d: date) -> dict:
    """Web'da (yoki HR portalda) shu kun "Sababli" deb belgilanganlar: emp_no -> izoh."""
    cur.execute("SELECT to_regclass('attendance_adjustments')")
    if not cur.fetchone()[0]:
        return {}
    cur.execute("SELECT emp_no, coalesce(reason, '') FROM attendance_adjustments "
                "WHERE day=%s AND status_override='leave'", (d,))
    out = {}
    for emp_no, reason in cur.fetchall():
        r = reason.split("; Qo'lda kiritildi")[0].strip()
        if r.startswith("Qo'lda kiritildi"):
            r = ""
        # HR portal izohi "Sababli kelmadi: ..." ko'rinishida keladi; sarlavhani olib tashlaymiz.
        for head in ("Sababli kelmadi:", "Sababli kelmadi"):
            if r.startswith(head):
                r = r[len(head):].strip()
                break
        out[emp_no] = r
    return out


def adjustments_on(cur, d: date) -> dict:
    """Shu kungi tuzatishlar: emp_no -> (status_override, new_first_in)."""
    cur.execute("SELECT to_regclass('attendance_adjustments')")
    if not cur.fetchone()[0]:
        return {}
    cur.execute("SELECT emp_no, status_override, new_first_in FROM attendance_adjustments WHERE day=%s", (d,))
    return {r[0]: (r[1], r[2]) for r in cur.fetchall()}


def effective_in(emp_no: str, d: date, cin, adj: dict):
    """(kelgan vaqt, kechikish daqiqasi, qo'lda tuzatilganmi): tuzatish va hozirgi ish vaqti bo'yicha."""
    status, new_in = adj.get(emp_no, (None, None))
    manual = new_in is not None
    t_in = datetime.combine(d, new_in) if manual else cin
    if t_in is None:
        return None, 0, False
    with LOCK:
        start = EMP.get(emp_no, {}).get("start") or DEFAULT_START
    late = 0 if status in ("present", "leave", "weekend", "holiday") else calc_late(t_in, start)
    return t_in, late, manual


def manual_in_on(cur, d: date) -> dict:
    """Qo'lda kiritilgan kelish vaqti (HR portal yoki «Davomatni boshqarish»): emp_no -> time."""
    cur.execute("SELECT to_regclass('attendance_adjustments')")
    if not cur.fetchone()[0]:
        return {}
    cur.execute("SELECT emp_no, new_first_in FROM attendance_adjustments "
                "WHERE day=%s AND new_first_in IS NOT NULL", (d,))
    return {r[0]: r[1] for r in cur.fetchall()}


def excused_line(names_notes) -> str:
    """🟢 Sababli kelmaganlar: Ism Familiya — izoh, ..."""
    parts = [esc(n) + (f" — {esc(r)}" if r else "") for n, r in sorted(names_notes)]
    return "🟢 <b>Sababli kelmaganlar:</b> " + ", ".join(parts)


def is_workday(d: date) -> bool:
    """Web'dagi taqvim (calendar_days) bo'lsa o'sha, bo'lmasa WEEKEND_DAYS."""
    with db() as c, c.cursor() as cur:
        cur.execute("SELECT to_regclass('calendar_days')")
        if cur.fetchone()[0]:
            cur.execute("SELECT is_workday FROM calendar_days WHERE day=%s", (d,))
            r = cur.fetchone()
            if r:
                return r[0]
    return d.weekday() not in WEEKEND_DAYS


def start_report_text(start: time, d: date, branch: str):
    """Filialning ish boshlanish vaqti `start` bo'lgan xodimlaridan kim kelgan / kim kechikayotgani."""
    with LOCK:
        group = {k: v["name"] for k, v in EMP.items()
                 if v["active"] and v["start"] == start and v["branch"] == branch}
    if not group:
        return None
    s0 = datetime.combine(d, time.min)
    with db() as c, c.cursor() as cur:
        cur.execute("""SELECT emp_no, MIN(event_time) FROM attendance
                       WHERE event_type='checkIn' AND event_time >= %s AND event_time < %s
                         AND emp_no = ANY(%s)
                       GROUP BY emp_no""", (s0, s0 + timedelta(days=1), list(group)))
        came = {r[0]: r[1] for r in cur.fetchall()}
        for k, t_in in manual_in_on(cur, d).items():
            if k in group and k not in came:
                came[k] = datetime.combine(d, t_in)
        on_leave = set()
        cur.execute("SELECT to_regclass('daily_attendance')")
        if cur.fetchone()[0]:
            cur.execute("""SELECT emp_no FROM daily_attendance
                           WHERE day=%s AND status IN ('leave','holiday') AND emp_no = ANY(%s)""",
                        (d, list(group)))
            on_leave = {r[0] for r in cur.fetchall()} - set(came)
        excused = {k: r for k, r in excused_on(cur, d).items() if k in group and k not in came}
    on_leave |= set(excused)
    missing = sorted(group[k] for k in group if k not in came and k not in on_leave)
    where = f"🏢 {esc(branch)} — " if len(BRANCHES) > 1 else ""
    msg = (f"⏰ <b>{where}Ish vaqti boshlandi — {start:%H:%M}</b> ({d:%d.%m.%Y})\n\n"
           f"✅ Kelganlar: {len(came)} / {len(group) - len(on_leave)}\n")
    if missing:
        msg += f"\n❌ <b>Hali kelmagan (kechikayotgan) — {len(missing)}:</b>\n"
        msg += "\n".join(f"• {esc(n)}" for n in missing)
    else:
        msg += "\n🎉 Hamma vaqtida keldi."
    if excused:
        msg += "\n\n" + excused_line((group[k], r) for k, r in excused.items())
    return msg


def weekly_text(uid: int) -> str:
    branches = allowed_branches(uid)
    if not branches:
        return NO_BRANCH_MSG
    end = now_local()
    start = datetime.combine((end - timedelta(days=6)).date(), time.min)
    with db() as c, c.cursor() as cur:
        cur.execute("""
            SELECT emp_no, MAX(employee_name),
                   COUNT(DISTINCT event_time::date),
                   COUNT(DISTINCT event_time::date) FILTER (WHERE late_minutes > 0),
                   COALESCE(SUM(late_minutes),0)
            FROM attendance WHERE event_type='checkIn' AND event_time >= %s
            GROUP BY emp_no ORDER BY 5 DESC""", (start,))
        rows = cur.fetchall()
    msg = "📊 <b>Haftalik hisobot (oxirgi 7 kun)</b>\n"
    for branch in branches:
        b_rows = [r for r in rows if work_branch(r[0]) == branch]
        msg += branch_header(branch)
        if not b_rows:
            msg += "Ma'lumot yo'q.\n"
        for emp_no, name, days, late_days, late_sum in b_rows:
            msg += (f"👤 {esc(emp_name(emp_no, name))}: {days} kun keldi, {late_days} kun kech qoldi, "
                    f"jami {fmt_min(late_sum)}\n")
    return msg


DAILY_SQL = """
    SELECT emp_no, MAX(employee_name), event_time::date,
           MIN(event_time) FILTER (WHERE event_type='checkIn'),
           MAX(event_time) FILTER (WHERE event_type='checkOut'),
           COALESCE(MAX(late_minutes),0)
    FROM attendance WHERE event_time >= %s AND event_time < %s {flt}
    GROUP BY emp_no, event_time::date ORDER BY emp_no, 3"""


def hm(m) -> str:
    """Daqiqa -> "soat:daqiqa" (masalan 65 -> "1:05")"""
    m = int(m or 0)
    return f"{m // 60}:{m % 60:02d}"


def day_out(d: date, cin, cout, end: time, today: date):
    """Ishdan ketgan vaqt va avtomatikmi. "Ketdim" bosilmagan bo'lsa — kun tugagach belgilangan ketish vaqti."""
    if cin and cout and cout > cin:
        return cout, False
    if cin and d < today:
        end_dt = datetime.combine(d, end)
        if end_dt > cin:
            return end_dt, True
    return (cout if not cin else None), False


def early(out, auto, end: time) -> str:
    """Belgilangan ketish vaqtidan oldin ketgan vaqt (soat:daq)."""
    if not out:
        return ""
    if auto:
        return hm(0)
    return hm(max(0, int((datetime.combine(out.date(), end) - out).total_seconds() // 60)))


def out_str(out, auto) -> str:
    return (f"{out:%H:%M}" + (" (avto)" if auto else "")) if out else ""


def worked(cin, cout) -> str:
    if cin and cout and cout > cin:
        m = int((cout - cin).total_seconds() // 60)
        return f"{m // 60}:{m % 60:02d}"
    return ""


LATE_FILL = PatternFill("solid", fgColor="FCE4D6")
ABSENT_FILL = PatternFill("solid", fgColor="F8CBAD")


def style_sheet(ws):
    # Holat ustuni bo'yicha qatorni bo'yash: kech qolgan — och, kelmagan — to'q
    hdr = [c.value for c in ws[1]]
    if "Holat" in hdr:
        hi = hdr.index("Holat")
        for row in ws.iter_rows(min_row=2):
            v = row[hi].value if len(row) > hi else None
            fill = LATE_FILL if v == "Kech keldi" else ABSENT_FILL if v == "Kelmadi" else None
            if fill:
                for c in row:
                    c.fill = fill
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="305496")
        c.alignment = Alignment(horizontal="center")
    for col in ws.columns:
        w = max(len(str(c.value or "")) for c in col) + 2
        ws.column_dimensions[col[0].column_letter].width = min(max(w, 10), 40)
    ws.freeze_panes = "A2"


def workdays(start: date, end: date):
    today = now_local().date()
    d = start
    while d <= min(end, today):
        if d.weekday() not in WEEKEND_DAYS:
            yield d
        d += timedelta(days=1)


def build_excel(start: date, end: date, emp_no=None, branch=None, branches=None):
    """emp_no — bitta xodim; branch — bitta filial; ikkalasi ham None — barcha filiallar."""
    s = datetime.combine(start, time.min)
    e = datetime.combine(end, time.min) + timedelta(days=1)
    with db() as c, c.cursor() as cur:
        if emp_no:
            cur.execute(DAILY_SQL.format(flt="AND emp_no = %s"), (s, e, emp_no))
        else:
            cur.execute(DAILY_SQL.format(flt=""), (s, e))
        rows = cur.fetchall()
        events = []
        if emp_no:
            cur.execute("""SELECT event_time, event_type, late_minutes FROM attendance
                           WHERE emp_no=%s AND event_time >= %s AND event_time < %s
                           ORDER BY event_time""", (emp_no, s, e))
            events = cur.fetchall()

    wb = Workbook()
    ws = wb.active
    period = f"{start:%d.%m.%Y}-{end:%d.%m.%Y}"

    if emp_no:
        with LOCK:
            info = EMP.get(emp_no, {"name": emp_no, "start": DEFAULT_START, "end": DEFAULT_END})
        by_day = {r[2]: r for r in rows}
        ws.title = "Hisobot"
        st0, en0 = f"{info['start']:%H:%M}", f"{info['end']:%H:%M}"
        ws.append(["Sana", "Hafta kuni", "Ishga kelish vaqti", "Ishga kelgan vaqti", "Kechikkan vaqti (soat:daq)",
                   "Ishdan ketish vaqti", "Ishdan ketgan vaqti", "Erta ketgan vaqti (soat:daq)",
                   "Ishlagan vaqti (soat:daq)", "Holat"])
        came = late_days = late_sum = absent = 0
        today = now_local().date()
        d = start
        while d <= end:
            r = by_day.get(d)
            wd = WEEKDAYS[d.weekday()]
            if r and r[3]:
                came += 1
                late = r[5]
                if late > 0:
                    late_days += 1
                    late_sum += late
                out, auto = day_out(d, r[3], r[4], info["end"], today)
                ws.append([f"{d:%d.%m.%Y}", wd, st0, f"{r[3]:%H:%M}", hm(late), en0, out_str(out, auto),
                           early(out, auto, info["end"]), worked(r[3], out),
                           "Kech keldi" if late > 0 else "Vaqtida"])
            elif d.weekday() in WEEKEND_DAYS:
                ws.append([f"{d:%d.%m.%Y}", wd, "", "", "", "", "", "", "", "Dam olish"])
            elif d == today and now_local().time() < info["start"]:
                ws.append([f"{d:%d.%m.%Y}", wd, st0, "—", "", en0, "", "", "", "Kutilmoqda"])
            elif d <= today:
                absent += 1
                ws.append([f"{d:%d.%m.%Y}", wd, st0, "—", "", en0, "", "", "", "Kelmadi"])
            d += timedelta(days=1)
        ws.append([])
        ws.append(["JAMI", "", "", f"Keldi: {came} kun", hm(late_sum), f"Kelmadi: {absent} kun", "", "", "",
                   f"Kechikkan: {late_days} kun"])
        ws.append([f"Xodim: {info['name']} ({work_branch(emp_no)}, ID {dev_no_of(emp_no)}), "
                   f"ish vaqti: {info['start']:%H:%M}-{info['end']:%H:%M}"])
        ws2 = wb.create_sheet("Barcha o'tishlar")
        ws2.append(["Vaqt", "Turi", "Kechikkan vaqti (soat:daq)"])
        names = {"checkIn": "Keldi", "checkOut": "Ketdi"}
        for t, typ, late in events:
            ws2.append([f"{t:%d.%m.%Y %H:%M:%S}", names.get(typ, typ), hm(late) if typ == "checkIn" else ""])
        style_sheet(ws2)
        style_sheet(ws)
        fname = f"hisobot_{re.sub(r'[^A-Za-z0-9_-]', '_', info['name'])}_{period}.xlsx"
    else:
        # branches — admin ko'ra oladigan filiallar ("barchasi" uning filiallari)
        scope = [branch] if branch else (branches or BRANCHES)
        rows = [r for r in rows if work_branch(r[0]) in scope]
        # Bir nechta filial bitta faylda bo'lsa — har qatorda filial ustuni
        bcol = branch is None and len(scope) > 1
        pre = (lambda no: [work_branch(no)]) if bcol else (lambda no: [])
        ws.title = "Umumiy"
        ws.append((["Filial"] if bcol else []) + ["Xodim", "ID", "Ishga kelish vaqti", "Ishdan ketish vaqti", "Kelgan kunlar",
                   "Kelmagan kunlar", "Kechikkan kunlar", "Jami kechikish (soat:daq)",
                   "O'rtacha kechikish (soat:daq)"])
        det = wb.create_sheet("Kunlik")
        det.append((["Filial"] if bcol else []) +
                   ["Xodim", "ID", "Sana", "Hafta kuni", "Ishga kelish vaqti", "Ishga kelgan vaqti",
                    "Kechikkan vaqti (soat:daq)", "Ishdan ketish vaqti", "Ishdan ketgan vaqti",
                    "Erta ketgan vaqti (soat:daq)", "Ishlagan vaqti (soat:daq)", "Holat"])
        with LOCK:
            starts = {no: v["start"] for no, v in EMP.items()}
            ends = {no: v["end"] for no, v in EMP.items()}
            active = {no: v["name"] for no, v in EMP.items() if v["active"] and v["branch"] in scope}
        stats, by_key = {}, {}
        for no, name, d, cin, cout, late in rows:
            by_key[(no, d)] = (emp_name(no, name), cin, cout, late)
            st = stats.setdefault(no, {"name": emp_name(no, name), "came": 0, "late_days": 0, "late_sum": 0, "absent": 0})
            if cin:
                st["came"] += 1
                if late > 0:
                    st["late_days"] += 1
                    st["late_sum"] += late
        for no, name in active.items():
            stats.setdefault(no, {"name": name, "came": 0, "late_days": 0, "late_sum": 0, "absent": 0})
        order = {b: i for i, b in enumerate(BRANCHES)}
        emp_order = sorted(stats, key=lambda no: (order.get(work_branch(no), 0), stats[no]["name"]))
        wdays = set(workdays(start, end))
        # Kunlik: har xodim uchun har kun — kelgan, kech qolgan, kelmagan (faol xodimlar, ish kunlari)
        for no in emp_order:
            st0 = f"{starts.get(no, DEFAULT_START):%H:%M}"
            end0 = ends.get(no, DEFAULT_END)
            en0 = f"{end0:%H:%M}"
            today = now_local().date()
            d = start
            while d <= end:
                r = by_key.get((no, d))
                base = pre(no) + [stats[no]["name"], dev_no_of(no), f"{d:%d.%m.%Y}", WEEKDAYS[d.weekday()], st0]
                if r and r[1]:
                    _, cin, cout, late = r
                    out, auto = day_out(d, cin, cout, end0, today)
                    det.append(base + [f"{cin:%H:%M}", hm(late), en0, out_str(out, auto), early(out, auto, end0),
                                       worked(cin, out), "Kech keldi" if late > 0 else "Vaqtida"])
                elif r:   # faqat chiqish qayd etilgan
                    det.append(base + ["—", "", en0, f"{r[2]:%H:%M}" if r[2] else "", "", "", "Kelish qayd etilmagan"])
                elif d in wdays and no in active:
                    # Bugun ish vaqti hali boshlanmagan bo'lsa — kelmagan hisoblanmaydi
                    waiting = d == today and now_local().time() < starts.get(no, DEFAULT_START)
                    stats[no]["absent"] += 0 if waiting else 1
                    det.append(base + ["—", "", en0, "", "", "", "Kutilmoqda" if waiting else "Kelmadi"])
                d += timedelta(days=1)
        for no in emp_order:
            st = stats[no]
            avg = round(st["late_sum"] / st["late_days"]) if st["late_days"] else 0
            ws.append(pre(no) + [st["name"], dev_no_of(no), f"{starts.get(no, DEFAULT_START):%H:%M}",
                                 f"{ends.get(no, DEFAULT_END):%H:%M}", st["came"],
                                 st["absent"], st["late_days"], hm(st["late_sum"]), hm(avg)])
        style_sheet(ws)
        style_sheet(det)
        tag = re.sub(r"[^A-Za-z0-9_-]", "_", branch) if branch else "barcha"
        fname = f"hisobot_{tag}_{period}.xlsx"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf, fname


# ===================== TELEGRAM BOT =====================
B_TODAY, B_WEEK, B_EXCEL = "📅 Bugungi hisobot", "📊 Haftalik hisobot", "📥 Excel hisobot"
B_EMPS, B_ADD_EMP, B_ADMIN = "👥 Xodimlar", "➕ Xodim qo'shish", "⚙️ Admin panel"
B_NOTIFY, B_WEB = "🔔 Bildirishnomalar", "🌐 Web panel"
B_MANAGE = "🗂 Davomatni boshqarish"
MENU_BUTTONS = {B_TODAY, B_WEEK, B_EXCEL, B_EMPS, B_ADD_EMP, B_ADMIN, B_NOTIFY, B_WEB, B_MANAGE}
HIK_ONLY_MSG = ("ℹ️ Xodimlar faqat Hikvision qurilmasi (yoki iVMS-4200) orqali qo'shiladi. Qurilmaga "
                "qo'shilgan xodim bazaga avtomatik yoziladi; bot va web'da uni tahrirlash mumkin.")
XL_SEM = asyncio.Semaphore(1)   # bir vaqtda faqat bitta Excel tayyorlanadi


def main_kb(uid: int):
    """Rolga qarab menyu: «Admin panel» faqat superadminga. Xodim qo'shish — faqat Hikvision orqali."""
    rows = [[B_TODAY, B_WEEK], [B_EXCEL, B_EMPS]]
    row = [B_MANAGE] if is_admin(uid) else []
    if is_super(uid):
        row.append(B_ADMIN)
    if row:
        rows.append(row)
    rows.append([B_NOTIFY, B_WEB])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def web_kb(uid: int):
    """Telegram ichida (Mini App — parolsiz) yoki brauzerda (bir martalik havola) ochish."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📱 Telegram ichida ochish", web_app=WebAppInfo(url=WEB_URL))],
        [InlineKeyboardButton("🌐 Brauzerda ochish (5 daqiqa amal qiladi)", url=create_web_login(uid))],
    ])


def ikb(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in r] for r in rows])


async def reply_long(msg, text, **kw):
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 3800:
            await msg.reply_text(chunk, parse_mode="HTML", **kw)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await msg.reply_text(chunk, parse_mode="HTML", **kw)


def role_line(uid: int) -> str:
    if is_super(uid):
        return "👑 Rol: Superadmin (barcha filiallar)"
    with LOCK:
        role = ADMINS.get(uid, {}).get("role", "admin")
    b = allowed_branches(uid)
    return f"👤 Rol: {ROLE_NAMES.get(role, role)}\n🏢 Filiallar: {', '.join(b) if b else 'biriktirilmagan'}"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text(
            f"⛔ Sizda ruxsat yo'q.\nSizning Telegram ID: {uid}\nShu ID ni admin'ga yuboring.")
        return
    context.user_data.clear()
    await update.message.reply_text(f"Xush kelibsiz!\n{role_line(uid)}\n\nKerakli bo'limni tanlang:",
                                    reply_markup=main_kb(uid))
    try:   # chat pastidagi «Menu» o'rnida ham web panel ochiladi
        await context.bot.set_chat_menu_button(update.effective_chat.id,
                                               MenuButtonWebApp("Web panel", WebAppInfo(url=WEB_URL)))
    except Exception as e:
        log.debug("Menu tugmasi o'rnatilmadi: %s", e)


def period_range(p: str):
    today = now_local().date()
    if p == "1":
        return today, today
    if p == "7":
        return today - timedelta(days=6), today
    if p == "30":
        return today - timedelta(days=29), today
    if p == "m0":
        return today.replace(day=1), today
    if p == "m1":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    return None


def period_kb(scope):
    return ikb([
        [("Bugun", f"per:{scope}:1"), ("7 kun", f"per:{scope}:7")],
        [("30 kun", f"per:{scope}:30"), ("Shu oy", f"per:{scope}:m0")],
        [("O'tgan oy", f"per:{scope}:m1"), ("📝 Sana kiritish", f"per:{scope}:c")],
    ])


def parse_dates(text):
    found = re.findall(r"\d{1,4}[./-]\d{1,2}[./-]\d{1,4}", text)
    out = []
    for f in found[:2]:
        for fmt in ("%d.%m.%Y", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%Y.%m.%d"):
            try:
                out.append(datetime.strptime(f, fmt).date())
                break
            except ValueError:
                continue
    if len(out) == 1:
        out.append(out[0])
    if len(out) != 2:
        return None
    return (out[0], out[1]) if out[0] <= out[1] else (out[1], out[0])


async def send_excel(context, chat_id, scope, start_d, end_d):
    """scope: "all" — admin ko'radigan barcha filiallar, "@<n>" — n-filial, aks holda xodim emp_no si.
    Shaxsiy chatda chat_id = admin tg_id."""
    if (end_d - start_d).days > 366:
        await context.bot.send_message(chat_id, "❌ Muddat 1 yildan oshmasligi kerak.")
        return
    mine = allowed_branches(chat_id)
    emp_no = branch = None
    if scope.startswith("@"):
        branch = branch_by_idx(scope[1:])
    elif scope != "all":
        emp_no = scope
    if not mine or (branch and branch not in mine) or (emp_no and not (key_branches(emp_no) & set(mine))):
        await context.bot.send_message(chat_id, "⛔ Bu filial ma'lumotlari sizga ochiq emas.")
        return
    async with XL_SEM:
        buf, fname = await asyncio.to_thread(build_excel, start_d, end_d, emp_no, branch, mine)
    await context.bot.send_document(chat_id, document=buf, filename=fname,
                                    caption=f"📥 {start_d:%d.%m.%Y} — {end_d:%d.%m.%Y}")


def notify_view(uid: int, chat_id: str):
    """Bildirishnoma sozlamalari: o'zi uchun yoki (superadmin) guruh uchun."""
    p = get_prefs(chat_id)
    kinds = ["in", "out", "report"] if chat_id == str(uid) else ["in", "out"]
    rows = [[(f"{'✅' if p[k] else '🚫'} {PREF_KINDS[k]}", f"nt:{chat_id}:{k}")] for k in kinds]
    if chat_id == str(uid):
        mine = allowed_branches(uid)
        title = ("🔔 <b>Sizga keladigan xabarlar</b>\n"
                 f"Filiallar: {esc(', '.join(mine)) if mine else 'biriktirilmagan'}\n(bosib yoqing / o'chiring)")
        if is_super(uid):   # guruhlar barcha filial xabarlarini oladi — ularni faqat superadmin boshqaradi
            with LOCK:
                groups = sorted(CHATS.items(), key=lambda x: x[1])
            extra = [str(c) for c in TG_CHAT_IDS if c != str(uid)]
            for gid, gt in groups:
                rows.append([(f"👥 {gt or gid}", f"nv:{gid}")])
            for c in extra:
                if c not in {str(g) for g, _ in groups}:
                    rows.append([(f"💬 {c}", f"nv:{c}")])
    else:
        with LOCK:
            gt = CHATS.get(int(chat_id)) if chat_id.lstrip("-").isdigit() else None
        title = f"👥 <b>{esc(gt or chat_id)}</b> guruhiga keladigan xabarlar"
        rows.append([("⬅️ Orqaga", f"nv:{uid}")])
    return title, ikb(rows)


def can_edit_prefs(uid: int, chat_id: str) -> bool:
    if chat_id == str(uid):
        return True
    if not is_super(uid):
        return False
    if chat_id in TG_CHAT_IDS:
        return True
    with LOCK:
        return chat_id.lstrip("-").isdigit() and int(chat_id) in CHATS


def branch_by_idx(i: str):
    return BRANCHES[int(i)] if i.isdigit() and int(i) < len(BRANCHES) else DEFAULT_BRANCH


def branch_kb(cb: str, uid: int):
    """Admin ko'ra oladigan filiallar tugmalari: callback_data = "<cb>:<filial raqami>"."""
    return ikb([[(f"🏢 {b}", f"{cb}:{BRANCHES.index(b)}")] for b in allowed_branches(uid)])


def employee_list(branch: str, cb: str, with_time=True):
    """Filial xodimlari tugmalari; (matn, klaviatura) yoki xodim yo'q bo'lsa (matn, None)."""
    with LOCK:
        moved = {v["emp_no"] for v in ALIAS.values()}
        guests = {k for k in moved if branch_of(k) == branch}   # asosiy filiali shu, vaqtincha boshqa joyda
        items = sorted(((k, v) for k, v in EMP.items() if v["active"] and (v["branch"] == branch or k in guests)),
                       key=lambda x: x[1]["name"])
    where = f"🏢 {branch}\n" if len(BRANCHES) > 1 else ""
    if not items:
        return where + "Hozircha xodimlar yo'q.", None
    rows, row = [], []
    for k, v in items[:60]:
        name = ("🔀 " if k in moved else "") + v["name"]
        row.append((f"{name} • {v['start']:%H:%M}" if with_time else name, f"{cb}:{k}"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    extra = f"\n(Dastlabki 60 tasi ko'rsatildi, jami {len(items)})" if len(items) > 60 else ""
    if any(k in moved for k, _ in items):
        extra += "\n🔀 — vaqtincha boshqa filialda ishlayotgan xodim"
    return where + "👥 Xodimni tanlang:" + extra, ikb(rows)


def admin_card(tg_id: int):
    """Superadmin uchun: admin roli va biriktirilgan filiallari (bosib yoqiladi/o'chiriladi)."""
    with LOCK:
        a = dict(ADMINS.get(tg_id, {}))
    if not a:
        return "Topilmadi.", None
    env_super = tg_id in SUPER_ADMINS
    role = "superadmin" if env_super else a["role"]
    t = (f"👤 <b>{esc(a['name'] or tg_id)}</b>\n🆔 {tg_id}\n🎖 Rol: {ROLE_NAMES.get(role, role)}"
         + (" (.env, o'zgarmaydi)" if env_super else ""))
    rows = []
    if role == "superadmin":
        t += "\n🏢 Barcha filiallar"
    else:
        t += "\n\n🏢 Filiallar (bosib biriktiring / olib tashlang):"
        for i, b in enumerate(BRANCHES):
            rows.append([(f"{'✅' if b in a['branches'] else '▫️'} {b}", f"abr:{tg_id}:{i}")])
    if not env_super:
        rows.append([(f"🎖 {ROLE_NAMES[r]}" + (" ✓" if r == role else ""), f"arole:{tg_id}:{r}")
                     for r in ("admin", "viewer", "superadmin")])
        rows.append([("🗑 Adminni o'chirish", f"rma:{tg_id}")])
    rows.append([("⬅️ Adminlar", "adm_list")])
    return t, ikb(rows)


def admins_list_view():
    with LOCK:
        items = sorted(ADMINS.items(), key=lambda x: (x[1]["role"] != "superadmin", x[1]["name"] or ""))
    rows = []
    for tg_id, a in items:
        if tg_id <= 1000:   # web panel login hisobi
            continue
        if a["role"] == "superadmin" or tg_id in SUPER_ADMINS:
            info = "barcha"
        else:
            info = ", ".join(b for b in BRANCHES if b in a["branches"]) or "filial yo'q"
        rows.append([(f"{a['name'] or tg_id} • {ROLE_NAMES.get(a['role'], a['role'])} • {info}"[:60],
                      f"adm:{tg_id}")])
    rows.append([("➕ Admin qo'shish", "adm_add")])
    t = "👮 <b>Adminlar</b>\nAdminni tanlab, rol va filiallarini belgilang."
    if SUPER_ADMINS:
        t += "\n🔒 .env dagi superadminlar: " + ", ".join(map(str, sorted(SUPER_ADMINS)))
    return t, ikb(rows)


def emp_card(no: str, uid: int, mine: list):
    """«👥 Xodimlar» dagi xodim kartasi: (matn, klaviatura); ko'rish mumkin bo'lmasa (xabar, None)."""
    with LOCK:
        v = EMP.get(no)
    seen = bool(key_branches(no) & set(mine))
    if not v or not seen:
        return "Topilmadi.", None
    home = branch_of(no) in mine
    where = f"🏢 Filial: {esc(v['branch'])}\n" if len(BRANCHES) > 1 else ""
    als = aliases_of(no)
    temp = "".join(f"🔀 Vaqtincha: {esc(a['branch'])} (qurilmadagi ID {esc(a['dev_no'])})\n" for a in als)
    edit = can_edit(uid) and home
    rows = [[("⏰ Kelish vaqti", f"wt:{no}"), ("🏁 Ketish vaqti", f"we:{no}")]] if edit else []
    rows.append([("📥 Excel", f"xlp:{no}")] + ([("🗑 O'chirish", f"del:{no}")] if edit else []))
    if edit and len(BRANCHES) > 1:
        rows.append([("🔀 Boshqa filialga biriktirish", f"alb:{no}")])
        for a in als:
            rows.append([(f"❌ {a['branch']} biriktirishini bekor qilish", f"alx:{no}:{a['alias']}")])
    t = (f"👤 <b>{esc(v['name'])}</b>\n{where}{temp}🆔 ID: {esc(dev_no_of(no))}\n⏰ Ishga kelish: {v['start']:%H:%M}\n"
         f"🏁 Ishdan ketish: {v['end']:%H:%M}")
    return t, ikb(rows)


# ---- «🗂 Davomatni boshqarish»: HR portal orqali (portalda ham, bu yerda ham bir xil ko'rinadi) ----
class PortalError(Exception):
    pass


def portal(method: str, path: str, params=None, body=None) -> dict:
    if not PORTAL_BOT_TOKEN:
        raise PortalError("HR portal bilan bog'lanish sozlanmagan (PORTAL_BOT_TOKEN).")
    try:
        r = requests.request(method, PORTAL_API_URL + path, params=params, json=body, timeout=15,
                             headers={"x-bot-token": PORTAL_BOT_TOKEN})
    except requests.RequestException:
        raise PortalError("HR portalga ulanib bo'lmadi. Birozdan keyin qayta urinib ko'ring.")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        raise PortalError(data.get("error") or f"HR portal xatosi ({r.status_code}).")
    return data


def actor_of(user) -> str:
    with LOCK:
        name = ADMINS.get(user.id, {}).get("name")
    return (name or user.full_name or str(user.id))[:100]


DM_KIND = {"excused": "🟢 Sababli kelmadi", "leave": "🏖 Ta'tilda", "note": "📝 Izoh"}


def dm_card(key: str):
    """Xodimning bugungi kuni: Face ID, qo'lda kiritilgan vaqt, belgi; va amallar."""
    d = now_local().date()
    data = portal("GET", "/api/davomat-bot/day", params={"empNo": key, "date": d.isoformat()})
    lines = [f"🗂 <b>{esc(data['employee']['name'])}</b>", f"📅 {d:%d.%m.%Y}"]
    if data.get("firstScan"):
        lines.append(f"✅ Face ID: {data['firstScan']}" + (f" — {data['lastScan']}" if data.get("lastScan") != data["firstScan"] else ""))
    else:
        lines.append("❌ Face ID'dan o'tmagan")
    for m in data.get("manual") or []:
        lines.append(f"✍️ Qo'lda: {m['time']}" + (f" — {esc(m['note'])}" if m.get("note") else ""))
    n = data.get("note")
    if n:
        lines.append(f"{DM_KIND.get(n['kind'], n['kind'])}" + (f": {esc(n['note'])}" if n.get("note") else "")
                     + (" (tasdiqlangan ariza)" if n.get("leaveRequest") else ""))
    rows = [[("⏰ Kelgan vaqtini kiritish", f"dmt:{key}")],
            [("🟢 Sababli kelmadi", f"dme:{key}"), ("🏖 Ta'tilga chiqarish", f"dml:{key}")]]
    if n:
        rows.append([("↩️ Belgini olib tashlash", f"dmx:{key}")])
    if data.get("manual"):
        rows.append([("🗑 Qo'lda kiritilgan vaqtni o'chirish", f"dmy:{key}")])
    rows.append([("⬅️ Xodimlar", f"dmb:{BRANCHES.index(work_branch(key))}")])
    return "\n".join(lines), ikb(rows)


def parse_until(text: str):
    """«30.11.2026 Mehnat ta'tili» yoki «30.11 ...» -> (date, izoh); yil yozilmasa — eng yaqin kelgusi."""
    m = re.match(r"\s*(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?\s*(.*)$", text, re.S)
    if not m:
        return None
    today = now_local().date()
    y = int(m.group(3)) if m.group(3) else today.year
    if y < 100:
        y += 2000
    try:
        d = date(y, int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None
    if not m.group(3) and d < today:
        d = date(y + 1, d.month, d.day)
    return d, m.group(4).strip()


async def dm_show(target, key: str, prefix: str = "", edit: bool = False):
    try:
        t, kb = await asyncio.to_thread(dm_card, key)
    except PortalError as e:
        t, kb = f"⚠️ {esc(str(e))}", ikb([[("⬅️ Xodimlar", f"dmb:{BRANCHES.index(work_branch(key))}")]])
    t = (prefix + "\n\n" + t) if prefix else t
    if edit:
        try:
            await target.edit_message_text(t, parse_mode="HTML", reply_markup=kb)
        except BadRequest:
            pass
    else:
        await target.reply_text(t, parse_mode="HTML", reply_markup=kb)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text(f"⛔ Ruxsat yo'q. Sizning ID: {uid}")
        return
    text = (update.message.text or "").strip()
    ud = context.user_data
    msg = update.message
    mine = allowed_branches(uid)

    if text in MENU_BUTTONS:
        ud.pop("state", None)
        if text in (B_EXCEL, B_EMPS, B_ADD_EMP) and not mine:
            await msg.reply_text(NO_BRANCH_MSG)
            return
        if text == B_TODAY:
            await reply_long(msg, await asyncio.to_thread(today_text, uid))
        elif text == B_WEEK:
            t = await asyncio.to_thread(weekly_text, uid)
            await msg.reply_text(t, parse_mode="HTML", reply_markup=ikb([[("🔄 Yangilash", "refresh_weekly")]]))
        elif text == B_EXCEL:
            rows = [[(f"🏢 {b}", f"xlb:{BRANCHES.index(b)}")] for b in mine] if len(mine) > 1 else []
            label = "🏢 Barcha filiallarim" if len(mine) > 1 else f"👥 {mine[0]}: barcha xodimlar"
            rows.append([(label, "xl_all"), ("👤 Bitta xodim", "xl_one")])
            await msg.reply_text("📥 Qaysi hisobot kerak?", reply_markup=ikb(rows))
        elif text == B_EMPS:
            if len(mine) > 1:
                await msg.reply_text("🏢 Filialni tanlang:", reply_markup=branch_kb("empb", uid))
            else:
                t, kb = employee_list(mine[0], "emp")
                await msg.reply_text(t, reply_markup=kb)
        elif text == B_ADD_EMP:   # eski klaviatura qolgan foydalanuvchilar uchun
            await msg.reply_text(HIK_ONLY_MSG, reply_markup=main_kb(uid))
        elif text == B_ADMIN:
            if not is_super(uid):
                await msg.reply_text("⛔ Admin panel faqat superadmin uchun.")
                return
            t, kb = admins_list_view()
            await msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
        elif text == B_MANAGE:
            if not mine:
                await msg.reply_text(NO_BRANCH_MSG)
                return
            if len(mine) > 1:
                await msg.reply_text("🗂 <b>Davomatni boshqarish</b>\n🏢 Filialni tanlang:", parse_mode="HTML",
                                     reply_markup=branch_kb("dmb", uid))
            else:
                t, kb = employee_list(mine[0], "dm", with_time=False)
                await msg.reply_text("🗂 Davomatni boshqarish\n" + t, reply_markup=kb)
        elif text == B_NOTIFY:
            title, kb = notify_view(uid, str(uid))
            await msg.reply_text(title, parse_mode="HTML", reply_markup=kb)
        elif text == B_WEB:
            kb = await asyncio.to_thread(web_kb, uid)
            await msg.reply_text(
                "🌐 <b>Davomat web paneli</b>\nGrafiklar, jadval, tahrirlash — botdagi rolingiz va "
                f"filiallaringiz bilan, parolsiz.\n{role_line(uid)}", parse_mode="HTML", reply_markup=kb)
        return

    state = ud.get("state")
    if state == "set_time":
        emp_no = ud.pop("emp_no", None)
        ud.pop("state", None)
        if not emp_no or not can_edit(uid) or branch_of(emp_no) not in mine:
            await msg.reply_text("⛔ Ruxsat yo'q.")
            return
        t = parse_hhmm(text)
        if not t:
            ud["state"], ud["emp_no"] = "set_time", emp_no
            await msg.reply_text("❌ Vaqt noto'g'ri. Masalan: 8 yoki 8:30")
            return
        await asyncio.to_thread(set_work_start, emp_no, t)
        await msg.reply_text(f"✅ Ish boshlanish vaqti {t:%H:%M} qilib belgilandi.")
    elif state == "set_end":
        emp_no = ud.pop("emp_no", None)
        ud.pop("state", None)
        if not emp_no or not can_edit(uid) or branch_of(emp_no) not in mine:
            await msg.reply_text("⛔ Ruxsat yo'q.")
            return
        t = parse_hhmm(text)
        if not t:
            ud["state"], ud["emp_no"] = "set_end", emp_no
            await msg.reply_text("❌ Vaqt noto'g'ri. Masalan: 18 yoki 17:30")
            return
        await asyncio.to_thread(set_work_end, emp_no, t)
        await msg.reply_text(f"✅ Ishdan ketish vaqti {t:%H:%M} qilib belgilandi.")
    elif state in ("dm_time", "dm_exc", "dm_leave"):
        key = ud.get("dm_key")
        if not key or not (key_branches(key) & set(mine)):
            ud.pop("state", None)
            await msg.reply_text("⛔ Ruxsat yo'q.")
            return
        today = now_local().date()
        try:
            if state == "dm_time":
                parts = text.split(None, 1)
                t_in = parse_hhmm(parts[0]) if parts else None
                note = parts[1].strip() if len(parts) > 1 else ""
                if not t_in or len(note) < 3:
                    await msg.reply_text("❌ Vaqt va sababini yozing. Masalan:\n<code>9:05 Karta ishlamadi</code>", parse_mode="HTML")
                    return
                await asyncio.to_thread(portal, "POST", "/api/davomat-bot/manual", body={
                    "empNo": key, "date": today.isoformat(), "time": f"{t_in:%H:%M}", "note": note, "actor": actor_of(update.effective_user)})
                done = f"✅ Kelgan vaqti {t_in:%H:%M} deb kiritildi."
            elif state == "dm_exc":
                await asyncio.to_thread(portal, "PUT", "/api/davomat-bot/note", body={
                    "empNo": key, "date": today.isoformat(), "kind": "excused", "note": "" if text == "-" else text,
                    "actor": actor_of(update.effective_user)})
                done = "✅ Bugun «Sababli kelmaganlar» ro'yxatiga qo'shildi."
            else:
                parsed = parse_until(text)
                if not parsed or parsed[0] < today:
                    await msg.reply_text("❌ Qaysi kungacha ekanini yozing. Masalan:\n<code>30.11.2026 Mehnat ta'tili</code>", parse_mode="HTML")
                    return
                until, note = parsed
                r = await asyncio.to_thread(portal, "PUT", "/api/davomat-bot/note", body={
                    "empNo": key, "date": today.isoformat(), "dateTo": until.isoformat(), "kind": "leave", "note": note,
                    "actor": actor_of(update.effective_user)})
                done = f"✅ {until:%d.%m.%Y} gacha ta'tilga chiqarildi ({r.get('days', 1)} ish kuni)."
        except PortalError as e:
            await msg.reply_text(f"⚠️ {esc(str(e))}", parse_mode="HTML")
            return
        ud.pop("state", None)
        ud.pop("dm_key", None)
        await dm_show(msg, key, done)
    elif state == "alias_no":
        key, branch = ud.get("al_key"), ud.get("al_branch")
        if not key or not branch or not can_edit(uid) or branch_of(key) not in mine:
            ud.pop("state", None)
            await msg.reply_text("⛔ Ruxsat yo'q.")
            return
        dev = text.strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", dev):
            await msg.reply_text("❌ Qurilmadagi raqamni yuboring (faqat raqam yoki lotin harflari). Masalan: <code>57</code>",
                                 parse_mode="HTML")
            return
        ud.pop("state", None)
        try:
            await asyncio.to_thread(portal, "POST", "/api/davomat-bot/alias", body={
                "empNo": key, "branch": branch, "deviceNo": dev, "actor": actor_of(update.effective_user)})
        except PortalError as e:
            s = str(e)
            if "birlashtirishni tasdiqlang" in s:
                ud["al_merge"] = {"key": key, "branch": branch, "dev": dev}
                await msg.reply_text(f"⚠️ {esc(s)}", parse_mode="HTML", reply_markup=ikb([
                    [("✅ Ha, shu xodimning o'zi — birlashtirish", f"alm:{key}")],
                    [("❌ Yo'q", f"emp:{key}")]]))
            else:
                await msg.reply_text(f"⚠️ {esc(s)}", parse_mode="HTML")
            return
        await asyncio.to_thread(load_caches)
        t, kb = emp_card(key, uid, mine)
        await msg.reply_text(
            f"✅ Biriktirildi: {esc(branch)} qurilmasidagi {esc(dev)}-raqam endi shu xodimga yoziladi.\n\n" + t,
            parse_mode="HTML", reply_markup=kb)
    elif state == "add_admin":
        if not is_super(uid):
            ud.pop("state", None)
            return
        parts = [p.strip() for p in text.split("|")]
        if not parts[0].isdigit() or int(parts[0]) <= 1000:
            await msg.reply_text("❌ Faqat raqamli Telegram ID yuboring. Masalan: 123456789 | Ism")
            return
        new_id = int(parts[0])
        await asyncio.to_thread(add_admin, new_id, parts[1] if len(parts) > 1 else "")
        ud.pop("state", None)
        t, kb = admin_card(new_id)
        await msg.reply_text("✅ Admin qo'shildi. Endi unga filial(lar) biriktiring:\n\n" + t,
                             parse_mode="HTML", reply_markup=kb)
    elif state == "xl_range":
        rng = parse_dates(text)
        if not rng:
            await msg.reply_text("❌ Sana noto'g'ri. Masalan: 01.10.2026 - 22.10.2026")
            return
        scope = ud.pop("xl_scope", "all")
        ud.pop("state", None)
        await msg.reply_text("⏳ Hisobot tayyorlanmoqda...")
        await send_excel(context, msg.chat_id, scope, *rng)
    else:
        await msg.reply_text("Menyudan tanlang 👇", reply_markup=main_kb(uid))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not is_admin(uid):
        await q.answer("Ruxsat yo'q", show_alert=True)
        return
    await q.answer()
    data, ud = q.data, context.user_data
    chat_id = q.message.chat_id
    mine = allowed_branches(uid)

    async def deny(text="⛔ Bu ma'lumot sizga ochiq emas."):
        await q.edit_message_text(text)

    def key_ok(key: str) -> bool:
        return branch_of(key) in mine

    def key_seen(key: str) -> bool:
        """Asosiy filiali yoki vaqtincha biriktirilgan filiali admini."""
        return bool(key_branches(key) & set(mine))

    if data == "refresh_weekly":
        t = await asyncio.to_thread(weekly_text, uid)
        try:
            await q.edit_message_text(t + f"\n🕐 {now_local():%H:%M:%S}", parse_mode="HTML",
                                      reply_markup=ikb([[("🔄 Yangilash", "refresh_weekly")]]))
        except BadRequest:
            pass

    # ---- Excel ----
    elif data == "xl_all":
        what = "barcha filiallaringiz" if len(mine) > 1 else (mine[0] if mine else "")
        await q.edit_message_text(f"📅 Muddatni tanlang ({what}):", reply_markup=period_kb("all"))
    elif data.startswith("xlb:"):
        b = branch_by_idx(data[4:])
        if b not in mine:
            return await deny()
        await q.edit_message_text(f"📅 Muddatni tanlang ({b}):",
                                  reply_markup=period_kb(f"@{BRANCHES.index(b)}"))
    elif data == "xl_one":
        if len(mine) > 1:
            await q.edit_message_text("🏢 Filialni tanlang:", reply_markup=branch_kb("xlo", uid))
            return
        if not mine:
            return await deny(NO_BRANCH_MSG)
        t, kb = employee_list(mine[0], "xlp", with_time=False)
        await q.edit_message_text(t, reply_markup=kb)
    elif data.startswith("xlo:"):
        b = branch_by_idx(data[4:])
        if b not in mine:
            return await deny()
        t, kb = employee_list(b, "xlp", with_time=False)
        await q.edit_message_text(t, reply_markup=kb)
    elif data.startswith("xlp:"):
        if not key_seen(data[4:]):
            return await deny()
        await q.edit_message_text("📅 Muddatni tanlang:", reply_markup=period_kb(data[4:]))
    elif data.startswith("per:"):
        _, scope, p = data.split(":", 2)
        if p == "c":
            ud["state"], ud["xl_scope"] = "xl_range", scope
            await q.edit_message_text("📝 Sanalarni yuboring. Masalan:\n01.10.2026 - 22.10.2026")
            return
        rng = period_range(p)
        await q.edit_message_text("⏳ Hisobot tayyorlanmoqda...")
        await send_excel(context, chat_id, scope, *rng)

    # ---- Xodimlar ----
    elif data.startswith("empb:"):
        b = branch_by_idx(data[5:])
        if b not in mine:
            return await deny()
        t, kb = employee_list(b, "emp")
        await q.edit_message_text(t, reply_markup=kb)
    elif data.startswith(("addb:", "addu:")):
        await q.edit_message_text(HIK_ONLY_MSG)
    elif data.startswith("emp:"):
        no = data[4:]
        t, kb = emp_card(no, uid, mine)
        if kb is None:
            return await deny(t)
        await q.edit_message_text(t, parse_mode="HTML", reply_markup=kb)

    # ---- 🔀 Boshqa filialga biriktirish (qo'shimcha Face ID, HR portal orqali) ----
    elif data.startswith("alb:"):
        no = data[4:]
        if not key_ok(no) or not can_edit(uid):
            return await deny()
        rows = [[(f"🏢 {b}", f"ali:{no}:{i}")] for i, b in enumerate(BRANCHES) if b != branch_of(no)]
        rows.append([("⬅️ Orqaga", f"emp:{no}")])
        await q.edit_message_text(
            f"🔀 <b>{esc(emp_name(no))}</b>\nQaysi filialda vaqtincha ishlaydi? O'sha filial qurilmasidan o'tganlari "
            "ham shu xodimga yoziladi.", parse_mode="HTML", reply_markup=ikb(rows))
    elif data.startswith("ali:"):
        no, _, i = data[4:].rpartition(":")
        if not key_ok(no) or not can_edit(uid):
            return await deny()
        b = branch_by_idx(i)
        ud["state"], ud["al_key"], ud["al_branch"] = "alias_no", no, b
        await q.edit_message_text(
            f"🔀 <b>{esc(emp_name(no))}</b> → 🏢 <b>{esc(b)}</b>\n\n"
            f"1) Xodimning yuzini <b>{esc(b)}</b> qurilmasiga qo'shing (Hikvision / iVMS-4200).\n"
            "2) Qurilmada unga berilgan raqamni (Person ID) shu yerga yuboring, masalan: <code>57</code>",
            parse_mode="HTML")
    elif data.startswith("alm:"):
        no = data[4:]
        pend = ud.pop("al_merge", None)
        if not pend or pend["key"] != no or not key_ok(no) or not can_edit(uid):
            return await deny()
        try:
            await asyncio.to_thread(portal, "POST", "/api/davomat-bot/alias", body={
                "empNo": no, "branch": pend["branch"], "deviceNo": pend["dev"], "merge": True,
                "actor": actor_of(q.from_user)})
            await asyncio.to_thread(load_caches)
            done = f"✅ Birlashtirildi: {pend['branch']} qurilmasidagi {pend['dev']}-raqam endi shu xodimniki."
        except PortalError as e:
            done = f"⚠️ {esc(str(e))}"
        t, kb = emp_card(no, uid, mine)
        await q.edit_message_text(done + "\n\n" + t, parse_mode="HTML", reply_markup=kb)
    elif data.startswith("alx:"):
        no, _, alias = data[4:].partition(":")
        if not key_ok(no) or not can_edit(uid):
            return await deny()
        try:
            await asyncio.to_thread(portal, "DELETE", "/api/davomat-bot/alias", body={
                "empNo": no, "alias": alias, "actor": actor_of(q.from_user)})
            await asyncio.to_thread(load_caches)
            done = "↩️ Biriktirish bekor qilindi. O'tgan kunlar saqlanib qoldi."
        except PortalError as e:
            done = f"⚠️ {esc(str(e))}"
        t, kb = emp_card(no, uid, mine)
        await q.edit_message_text(done + "\n\n" + t, parse_mode="HTML", reply_markup=kb)
    elif data.startswith("wt:"):
        if not key_ok(data[3:]) or not can_edit(uid):
            return await deny()
        ud["state"], ud["emp_no"] = "set_time", data[3:]
        await q.edit_message_text("⏰ Yangi ish boshlanish vaqtini yuboring (masalan: 8 yoki 8:30):")
    elif data.startswith("we:"):
        if not key_ok(data[3:]) or not can_edit(uid):
            return await deny()
        ud["state"], ud["emp_no"] = "set_end", data[3:]
        await q.edit_message_text("🏁 Yangi ishdan ketish vaqtini yuboring (masalan: 18 yoki 17:30):")
    elif data.startswith("del:"):
        if not key_ok(data[4:]) or not can_edit(uid):
            return await deny()
        await asyncio.to_thread(set_active, data[4:], False)
        await q.edit_message_text("🗑 Xodim o'chirildi (hisobotlarda va xabarlarda ko'rinmaydi).")

    # ---- Davomatni boshqarish ----
    elif data.startswith("dmb:"):
        b = branch_by_idx(data[4:])
        if b not in mine:
            return await deny()
        t, kb = employee_list(b, "dm", with_time=False)
        await q.edit_message_text("🗂 Davomatni boshqarish\n" + t, reply_markup=kb)
    elif data.startswith("dm:"):
        if not key_seen(data[3:]):
            return await deny()
        ud.pop("state", None)
        await dm_show(q, data[3:], edit=True)
    elif data.startswith(("dmt:", "dme:", "dml:")):
        key = data[4:]
        if not key_seen(key):
            return await deny()
        state = {"dmt": "dm_time", "dme": "dm_exc", "dml": "dm_leave"}[data[:3]]
        ud["state"], ud["dm_key"] = state, key
        prompt = {
            "dm_time": "⏰ Bugun kelgan vaqtini va sababini yozing:\n<code>9:05 Karta ishlamadi</code>",
            "dm_exc": "🟢 Bugun sababli kelmadi. Sababini yozing (masalan: <code>Shifokorda</code>), sababsiz bo'lsa <code>-</code>:",
            "dm_leave": "🏖 Bugundan qaysi kungacha ta'tilda? Sana va izoh:\n<code>30.11.2026 Mehnat ta'tili</code>\n(dam olish kunlari hisoblanmaydi)",
        }[state]
        with LOCK:
            name = EMP.get(key, {}).get("name", key)
        await q.edit_message_text(f"👤 <b>{esc(name)}</b>\n{prompt}", parse_mode="HTML")
    elif data.startswith(("dmx:", "dmy:")):
        key = data[4:]
        if not key_seen(key):
            return await deny()
        path = "/api/davomat-bot/note" if data.startswith("dmx:") else "/api/davomat-bot/manual"
        try:
            await asyncio.to_thread(portal, "DELETE", path, body={
                "empNo": key, "date": now_local().date().isoformat(), "actor": actor_of(q.from_user)})
            done = "↩️ Belgi olib tashlandi." if data.startswith("dmx:") else "🗑 Qo'lda kiritilgan vaqt o'chirildi."
        except PortalError as e:
            done = f"⚠️ {esc(str(e))}"
        await dm_show(q, key, done, edit=True)

    # ---- Adminlar (faqat superadmin) ----
    elif data.startswith(("adm", "abr:", "arole:", "rma:")) and not is_super(uid):
        await deny("⛔ Faqat superadmin uchun.")
    elif data == "adm_add":
        ud["state"] = "add_admin"
        await q.edit_message_text(
            "Yangi adminning Telegram ID sini yuboring:\n<code>123456789 | Ism</code>\n\n"
            "ID ni bilish uchun u botga /start yozsa, bot ID sini ko'rsatadi.", parse_mode="HTML")
    elif data == "adm_list":
        t, kb = admins_list_view()
        await q.edit_message_text(t, parse_mode="HTML", reply_markup=kb)
    elif data.startswith("adm:"):
        t, kb = admin_card(int(data[4:]))
        await q.edit_message_text(t, parse_mode="HTML", reply_markup=kb)
    elif data.startswith("abr:"):
        _, tid, i = data.split(":")
        await asyncio.to_thread(toggle_admin_branch, int(tid), branch_by_idx(i))
        t, kb = admin_card(int(tid))
        await q.edit_message_text(t, parse_mode="HTML", reply_markup=kb)
    elif data.startswith("arole:"):
        _, tid, role = data.split(":")
        if role in ROLE_NAMES and int(tid) not in SUPER_ADMINS:
            await asyncio.to_thread(set_admin_role, int(tid), role)
        t, kb = admin_card(int(tid))
        try:
            await q.edit_message_text(t, parse_mode="HTML", reply_markup=kb)
        except BadRequest:
            pass
    elif data.startswith("rma:"):
        tid = int(data[4:])
        if tid in SUPER_ADMINS or tid == uid:
            return await deny("⛔ Bu adminni o'chirib bo'lmaydi.")
        await asyncio.to_thread(remove_admin, tid)
        t, kb = admins_list_view()
        await q.edit_message_text("✅ Admin o'chirildi.\n\n" + t, parse_mode="HTML", reply_markup=kb)

    # ---- Bildirishnomalar ----
    elif data.startswith(("nv:", "nt:")):
        parts = data.split(":")
        target = parts[1]
        if not can_edit_prefs(uid, target):
            await q.edit_message_text("⛔ Bu chat sozlamasini o'zgartira olmaysiz.")
            return
        if data.startswith("nt:") and parts[2] in PREF_KINDS:
            await asyncio.to_thread(toggle_pref, target, parts[2])
        title, kb = notify_view(uid, target)
        try:
            await q.edit_message_text(title, parse_mode="HTML", reply_markup=kb)
        except BadRequest:
            pass


async def device_sync_job(context: ContextTypes.DEFAULT_TYPE):
    await asyncio.to_thread(sync_devices)


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/sinx — superadmin: qurilmalar vaqti va xodimlarini hozir sinxronlash"""
    if not is_super(update.effective_user.id):
        return
    await update.message.reply_text("⏳ Qurilmalar tekshirilmoqda...")
    rep = await asyncio.to_thread(sync_devices)
    t = "🔄 <b>Qurilmalar sinxronlandi</b>\n"
    for place, ip, tstat, ustat in rep:
        t += f"\n🏢 <b>{esc(place)}</b> ({esc(ip)})\n   🕒 Vaqt: {esc(tstat)}\n   👥 {esc(ustat)}\n"
    remote = sorted(set(REMOTE.values()))
    if remote:
        t += ("\n🌐 " + ", ".join(esc(b) for b in remote) + " — domen orqali ulangan, server ularga ulana "
              "olmaydi: vaqtni qurilmaning o'zida sozlang (GMT+05:00 Tashkent + NTP). Xodimlari birinchi "
              "o'tishda avtomatik qo'shiladi.")
    await update.message.reply_text(t, parse_mode="HTML")


def device_status_text() -> str:
    """/holat: har bir filial qurilmasi bot bilan bog'lanyaptimi"""
    def ago(at):
        m = int((now_local() - at).total_seconds() // 60)
        return f"{m} daqiqa oldin" if m < 120 else f"{m // 60} soat oldin"
    with db() as c, c.cursor() as cur:
        cur.execute("""SELECT device, max(event_time), count(*) FILTER (WHERE event_time::date = current_date)
                       FROM attendance GROUP BY device""")
        last_db = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        cur.execute("SELECT emp_no, count(*) FILTER (WHERE active) FROM employees GROUP BY 1")
        emps = {}
        for no, n in cur.fetchall():
            emps[work_branch(no)] = emps.get(work_branch(no), 0) + n
    t = f"📡 <b>Qurilmalar holati</b> (bot ishga tushgandan beri, {now_local():%H:%M})\n"
    for b in BRANCHES + sorted(k for k in DEV_STATE if k not in BRANCHES):
        st = DEV_STATE.get(b)
        kind = "domen orqali" if b in REMOTE.values() else "lokal tarmoq"
        t += f"\n🏢 <b>{esc(b)}</b> ({kind}) — {emps.get(b, 0)} xodim\n"
        if not st or not st["seen"]:
            t += "   ❌ Bot ishga tushgandan beri qurilmadan birorta so'rov kelmadi\n"
        else:
            kinds = ", ".join(f"{k}: {v}" for k, v in st["kinds"].items())
            t += f"   ✅ Oxirgi so'rov: {ago(st['seen'])} ({esc(kinds)})\n"
        if st and st["pass"]:
            at, name, et = st["pass"]
            t += f"   👤 Oxirgi o'tish: {esc(name)}, {'keldi' if et == 'checkIn' else 'ketdi'}, {ago(at)}\n"
        if b in last_db:
            t += f"   💾 Bazada oxirgi yozuv: {last_db[b][0]:%d.%m %H:%M}, bugun {last_db[b][1]} ta\n"
        else:
            t += "   💾 Bazada hali yozuv yo'q\n"
        if b in CLOCK_SKEW and abs(CLOCK_SKEW[b]) >= CLOCK_MIN_FIX:
            t += f"   🕒 Soat farqi {CLOCK_SKEW[b] // 60:+d} daqiqa (avtomatik tuzatiladi)\n"
    return t


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_super(update.effective_user.id):
        return
    await update.message.reply_text(await asyncio.to_thread(device_status_text), parse_mode="HTML")


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not UNKNOWN_SEEN:
        await update.message.reply_text("Ro'yxatda yo'q yangi ID kelmagan.\n\n" + HIK_ONLY_MSG)
        return
    t = "🆕 Qurilmadan kelgan, lekin ro'yxatda yo'q ID lar:\n"
    for branch in allowed_branches(update.effective_user.id):
        items = [u for u in UNKNOWN_SEEN.values() if u["branch"] == branch]
        if items:
            t += branch_header(branch) or "\n"
            t += "\n".join(f"<code>{esc(u['no'])} | {esc(u['name'] or 'Ism')}</code>" for u in items) + "\n"
    t += "\n" + HIK_ONLY_MSG
    await reply_long(update.message, t)


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bot guruhga qo'shilsa — kelganlar rasmi shu guruhga ham boradi.
    Faqat admin qo'shgan guruhlar qabul qilinadi."""
    cm = update.my_chat_member
    chat = cm.chat
    if chat.type not in ("group", "supergroup"):
        return
    status = cm.new_chat_member.status
    if status in ("member", "administrator"):
        if not is_super(cm.from_user.id):   # guruh barcha filial xabarlarini oladi
            await context.bot.leave_chat(chat.id)
            return
        await asyncio.to_thread(add_chat, chat.id, chat.title)
        await context.bot.send_message(chat.id, "✅ Bot ulandi. Xodimlar davomati shu guruhga yuboriladi.")
    elif status in ("left", "kicked"):
        await asyncio.to_thread(remove_chat, chat.id)


async def check_config_job(context: ContextTypes.DEFAULT_TYPE):
    await asyncio.to_thread(check_config_version)


_report_sent = {"day": None, "starts": set()}


async def start_report_job(context: ContextTypes.DEFAULT_TYPE):
    """Har daqiqada: kimningdir ish vaqti (+imtiyoz) hozir boshlangan bo'lsa adminlarga hisobot."""
    now = now_local()
    d = now.date()
    if _report_sent["day"] != d:
        _report_sent["day"], _report_sent["starts"] = d, set()
    with LOCK:
        starts = {v["start"] for v in EMP.values() if v["active"]}
    due = []
    for st in starts:
        at = datetime.combine(d, st) + timedelta(minutes=GRACE_MINUTES)
        # 10 daqiqalik oyna: bot qayta ishga tushsa ham kechikib yuboradi, lekin kech kunduzi emas
        if st not in _report_sent["starts"] and at <= now < at + timedelta(minutes=10):
            due.append(st)
    if not due:
        return
    _report_sent["starts"].update(due)
    if not await asyncio.to_thread(is_workday, d):
        return
    for st in sorted(due):
        for branch in BRANCHES:
            text = await asyncio.to_thread(start_report_text, st, d, branch)
            if not text:
                continue
            for a in admins_for_branch(branch):
                if not get_prefs(a)["report"]:
                    continue
                try:
                    await context.bot.send_message(a, text, parse_mode="HTML")
                except Exception as e:
                    log.warning("Hisobot yuborilmadi (%s): %s", a, e)


async def cleanup_job(context: ContextTypes.DEFAULT_TYPE):
    await asyncio.to_thread(cleanup_old)


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("Bot xatosi: %s", context.error)


# ===================== ISHGA TUSHIRISH =====================
def run_flask():
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=PORT, threads=2)
    except ImportError:
        app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    init_db()
    load_caches()
    load_clock_skew()
    threading.Thread(target=tg_worker, daemon=True).start()
    threading.Thread(target=run_flask, daemon=True).start()

    application = Application.builder().token(TG_TOKEN).build()
    private = filters.ChatType.PRIVATE
    application.add_handler(CommandHandler("start", start, filters=private))
    application.add_handler(CommandHandler("yangi", cmd_new, filters=private))
    application.add_handler(CommandHandler("sinx", cmd_sync, filters=private))
    application.add_handler(CommandHandler("holat", cmd_status, filters=private))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & private, on_text))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    application.add_error_handler(on_error)
    if application.job_queue:
        application.job_queue.run_daily(cleanup_job, time=time(3, 0, tzinfo=TZ))
        application.job_queue.run_repeating(check_config_job, interval=60, first=15)
        application.job_queue.run_repeating(start_report_job, interval=60, first=20)
        # Qurilma soati va xodimlar ro'yxati — har 3 soatda (ishga tushganda ham)
        application.job_queue.run_repeating(device_sync_job, interval=3 * 3600, first=30)

    log.info("🤖 Bot va server ishga tushdi...")
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
