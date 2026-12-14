# RUN.md — face-id-terminal (Davomat tizimi)

## Loyiha
Hikvision Face ID terminali hodisalarini qabul qilib, davomatni PostgreSQL da yig'adigan tizim: Telegram bot + webhook (Flask), Web API (FastAPI + Alembic + APScheduler) va React/Vite dashboard.

## Talablar
- Python 3.12+ (VM da 3.14 bilan tekshirildi), `python3-venv`
- PostgreSQL 15+ (sinovda 17/18)
- Node.js 22 + npm (frontend yig'ish uchun)
- Telegram bot tokeni (sinov uchun beriladi), ixtiyoriy: Hikvision terminal

## Sozlash
```bash
cp telegram_bot/env.example telegram_bot/.env
cp web/.env.web.example web/.env.web
```
Web API avval `telegram_bot/.env`, keyin `web/.env.web` ni o'qiydi. Maxfiy qiymatlarni Git ga qo'shmang.

| O'zgaruvchi | Fayl | Nima uchun | Qayerdan |
|---|---|---|---|
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASS` | ikkalasi | PostgreSQL ulanishi | o'zingiz yaratgan rol/baza |
| `SECRET_KEY` | web | JWT imzosi — **albatta o'zgartiring** | `python3 -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `WEB_HOST`, `WEB_PORT` | web | Web API manzili (sukut 8090) | ajratilgan port diapazoni |
| `TELEGRAM_BOT_TOKEN` | ikkalasi | Telegram bot | @BotFather / tashkilotchilar |
| `TELEGRAM_CHAT_ID`, `ADMIN_IDS` | bot | guruh va superadminlar | Telegram |
| `PORT` | bot | webhook tinglovchi porti (sukut 8080, README da 8095) | port diapazoni |
| `HIKVISION_*` | bot | terminal(lar) manzili va paroli | terminal sozlamalari |
| `CRM_ATT_*` | web | 21CRM davomat integratsiyasi (ixtiyoriy) | CRM administratori |

Baza:
```sql
CREATE ROLE face_id LOGIN PASSWORD '<parol>';
CREATE DATABASE face_id_terminal OWNER face_id;
```

## Ishga tushirish
```bash
python3 -m venv .venv
.venv/bin/pip install -r web/requirements.txt -r telegram_bot/requirements.txt
.venv/bin/python apply_schema.py                  # 1) asosiy jadvallar (schema.sql)
(cd web && ../.venv/bin/alembic upgrade head)     # 2) migratsiyalar — albatta schema.sql dan KEYIN
(cd frontend && npm ci && npm run build)          # 3) dashboard -> web/dist
(cd web && ../.venv/bin/python set_superadmin.py) # web panel hisobi
# 4) Web API (dashboard ham shu yerda):
(cd web && ../.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port $WEB_PORT)
# 5) Telegram bot + Hikvision webhook (alohida terminalda):
(cd telegram_bot && ../.venv/bin/python main.py)
```

## Tekshirish
```bash
curl http://127.0.0.1:$WEB_PORT/api/health
# {"status":"healthy","database":"connected","scheduler":"running"}
```
Brauzerda `http://127.0.0.1:$WEB_PORT/` — dashboard. Bot: Telegram da `/start`.

## To'xtatish
`Ctrl+C` / `kill <pid>` (API va bot). Tozalash: `rm -rf .venv frontend/node_modules web/dist`; bazani o'chirish: `DROP DATABASE face_id_terminal`.

## Ma'lum muammolar
- **`No module named 'psycopg'`**: SQLAlchemy 2.1 `postgresql://` uchun psycopg v3 ni tanlaydi, requirements da psycopg2 bor. Tuzatildi: `postgresql+psycopg2://`.
- **`relation "employees" does not exist`** Alembic da: migratsiya 001 mavjud jadvallarni kengaytiradi — avval `apply_schema.py`.
- **Xavfsizlik**: `web/app/core/config.py` da `SECRET_KEY` va DB paroli sukut qiymat sifatida kodda yozilgan — `.env` topilmasa JWT ma'lum kalit bilan imzolanadi. Production da sukutni olib tashlash tavsiya etiladi.
- Loyihada avtomatik testlar yo'q; CI da smoke test (schema + migratsiya + `/api/health`).
