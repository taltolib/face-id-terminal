import os
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import settings
from app.jobs.scheduler import start_scheduler, stop_scheduler
from app.api.auth import router as auth_router
from app.api.stats import router as stats_router
from app.api.events import router as events_router
from app.api.employees import router as employees_router
from app.api.attendance import router as attendance_router
from app.api.reports import router as reports_router
from app.api.admins import router as admins_router
from app.api.chats import router as chats_router
from app.api.settings import router as settings_router
from app.api.audit import router as audit_router
from app.api.health import router as health_router
from app.api.crm import router as crm_router
from app.api.branches import router as branches_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
log = logging.getLogger("web")
# Har daqiqalik job haqida "Running job ..." yozuvlari jurnalni to'ldirmasin
logging.getLogger("apscheduler").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Davomat Web API ishga tushmoqda...")
    try:
        start_scheduler()
    except Exception as e:
        log.warning("Scheduler ishga tushirishda ogohlantirish: %s", e)
    yield
    log.info("Davomat Web API to'xtatilmoqda...")
    try:
        stop_scheduler()
    except Exception as e:
        log.warning("Scheduler to'xtatishda ogohlantirish: %s", e)


# API hujjatlari faqat ishlab chiqishda: production'da domen orqali hammaga ochiq bo'lmasin
_dev = settings.APP_ENV != "production"
app = FastAPI(
    title="Davomat Tizimi API",
    version="1.0.0",
    docs_url="/docs" if _dev else None,
    redoc_url="/redoc" if _dev else None,
    openapi_url="/openapi.json" if _dev else None,
    lifespan=lifespan
)
# CORS kerak emas: frontend shu server (bitta domen) orqali beriladi


# Xatoliklar uchun standart format: {"error": {"code": ..., "message": ...}}
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    log.exception("Global xatolik: %s", exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error": {
                "code": "INTERNAL_SERVER_ERROR",
                "message": "Serverda xatolik yuz berdi"  # tafsilot faqat logda
            }
        }
    )


# API marshrutlari
api_prefix = "/api"
app.include_router(auth_router, prefix=api_prefix)
app.include_router(stats_router, prefix=api_prefix)
app.include_router(events_router, prefix=api_prefix)
app.include_router(employees_router, prefix=api_prefix)
app.include_router(attendance_router, prefix=api_prefix)
app.include_router(reports_router, prefix=api_prefix)
app.include_router(admins_router, prefix=api_prefix)
app.include_router(chats_router, prefix=api_prefix)
app.include_router(settings_router, prefix=api_prefix)
app.include_router(audit_router, prefix=api_prefix)
app.include_router(health_router, prefix=api_prefix)
app.include_router(branches_router, prefix=api_prefix)
app.include_router(crm_router, prefix=api_prefix)


# Statik fayllar (Frontend React build: dist/)
dist_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dist")
if not os.path.exists(dist_dir):
    frontend_dist = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "frontend", "dist")
    if os.path.exists(frontend_dist):
        dist_dir = frontend_dist

if os.path.exists(dist_dir):
    dist_real = os.path.realpath(dist_dir)

    class CachedStatic(StaticFiles):
        """Fayl nomida hash bor (index-AbC123.js) — brauzer va Cloudflare uzoq keshlaydi."""
        async def get_response(self, path, scope):
            resp = await super().get_response(path, scope)
            if resp.status_code == 200:
                resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return resp

    app.mount("/assets", CachedStatic(directory=os.path.join(dist_dir, "assets")), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Topilmadi"})
        file_path = os.path.realpath(os.path.join(dist_real, full_path))
        # "../" orqali dist tashqarisidagi fayllarni o'qib bo'lmasin
        if file_path.startswith(dist_real + os.sep) and os.path.isfile(file_path):
            return FileResponse(file_path)
        return FileResponse(os.path.join(dist_real, "index.html"), headers={"Cache-Control": "no-cache"})
else:
    @app.get("/")
    def index_placeholder():
        return {"message": "Davomat Tizimi API ishlamoqda", "version": "1.0.0"}
