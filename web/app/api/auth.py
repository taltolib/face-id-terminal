import hashlib
import hmac
import secrets
import json
import time
from typing import Optional
from urllib.parse import parse_qsl
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, status, Response, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import (
    verify_password, create_access_token, verify_telegram_data,
    get_current_user_payload, Scope, get_scope
)
from app.db.session import get_db
from app.db.models import Admin
from app.services.audit import log_audit

router = APIRouter(prefix="/auth", tags=["Autentifikatsiya"])


class LoginRequest(BaseModel):
    username: str
    password: str


class TelegramAuthRequest(BaseModel):
    id: int
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    username: Optional[str] = None
    photo_url: Optional[str] = None
    auth_date: int
    hash: str


@router.post("/login")
def login_with_password(
    req: LoginRequest,
    response: Response,
    db: Session = Depends(get_db)
):
    admin = db.query(Admin).filter(Admin.username == req.username).first()
    if not admin or not admin.password_hash:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Foydalanuvchi nomi yoki parol noto'g'ri"
        )

    if not verify_password(req.password, admin.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Foydalanuvchi nomi yoki parol noto'g'ri"
        )

    payload = {
        "sub": str(admin.tg_id),
        "username": admin.username,
        "name": admin.name or admin.username,
        "role": admin.role
    }
    token = create_access_token(payload)

    # HttpOnly Cookie o'rnatish
    response.set_cookie(
        key="davomat_session",
        value=token,
        httponly=True,
        secure=settings.APP_ENV == "production",
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    )

    log_audit(db, admin.tg_id, "AUTH_LOGIN", "Web Login", {"username": req.username})

    return {
        "status": "success",
        "token": token,
        "user": payload
    }


@router.post("/telegram")
def login_with_telegram(
    req: TelegramAuthRequest,
    response: Response,
    db: Session = Depends(get_db)
):
    if not settings.TELEGRAM_BOT_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Telegram bot token sozlanmagan"
        )

    data_dict = req.model_dump()
    if not verify_telegram_data(data_dict, settings.TELEGRAM_BOT_TOKEN):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Telegram ma'lumotlari haqiqiy emas yoki muddati tugagan"
        )

    admin = db.query(Admin).filter(Admin.tg_id == req.id).first()
    if not admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Siz tizim adminlari ro'yxatida emassiz"
        )

    payload = {
        "sub": str(admin.tg_id),
        "username": admin.username or req.username or "",
        "name": admin.name or f"{req.first_name or ''} {req.last_name or ''}".strip(),
        "role": admin.role
    }
    token = create_access_token(payload)

    response.set_cookie(
        key="davomat_session",
        value=token,
        httponly=True,
        secure=settings.APP_ENV == "production",
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    )

    log_audit(db, admin.tg_id, "AUTH_TELEGRAM", "Telegram Login", {"tg_id": req.id})

    return {
        "status": "success",
        "token": token,
        "user": payload
    }


class WebAppAuthRequest(BaseModel):
    init_data: str


class LinkAuthRequest(BaseModel):
    token: str


def _start_session(response: Response, db: Session, tg_id: int, fallback_name: str, action: str) -> dict:
    """Bot adminiga (yoki .env superadminiga) sessiya. Rol va filiallar har so'rovda bazadan olinadi."""
    admin = db.query(Admin).filter(Admin.tg_id == tg_id).first()
    if not admin and tg_id not in settings.super_admin_ids:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"Telegram ID {tg_id} tizim adminlari ro'yxatida yo'q")
    role = "superadmin" if tg_id in settings.super_admin_ids else admin.role
    payload = {
        "sub": str(tg_id),
        "username": (admin.username if admin else None) or "",
        "name": (admin.name if admin else None) or fallback_name or str(tg_id),
        "role": role,
    }
    token = create_access_token(payload)
    response.set_cookie(
        key="davomat_session", value=token, httponly=True,
        secure=settings.APP_ENV == "production", samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    )
    log_audit(db, tg_id, action, "Web Login", None)
    return {"status": "success", "user": payload}


def verify_webapp_init_data(init_data: str, bot_token: str, max_age: int = 86400) -> Optional[dict]:
    """Telegram Mini App initData imzosini tekshiradi (core.telegram.org/bots/webapps)."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = pairs.pop("hash", None)
    if not received or not bot_token:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), received):
        return None
    if time.time() - int(pairs.get("auth_date", 0)) > max_age:
        return None
    try:
        return json.loads(pairs.get("user", "{}"))
    except ValueError:
        return None


@router.post("/webapp")
def login_with_webapp(req: WebAppAuthRequest, response: Response, db: Session = Depends(get_db)):
    """Botdagi «Web panel» tugmasi (Telegram ichida): parolsiz kirish"""
    user = verify_webapp_init_data(req.init_data, settings.TELEGRAM_BOT_TOKEN)
    if not user or not user.get("id"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Telegram ma'lumotlari yaroqsiz")
    name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
    return _start_session(response, db, int(user["id"]), name, "AUTH_WEBAPP")


@router.post("/browser-link")
def browser_link(req: WebAppAuthRequest, db: Session = Depends(get_db)):
    """Kompyuterdagi Telegram'dan: panelni tashqi brauzerda ochish uchun bir martalik (2 daqiqalik) kalit"""
    user = verify_webapp_init_data(req.init_data, settings.TELEGRAM_BOT_TOKEN)
    if not user or not user.get("id"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Telegram ma'lumotlari yaroqsiz")
    tg_id = int(user["id"])
    if tg_id not in settings.super_admin_ids and not db.query(Admin).filter(Admin.tg_id == tg_id).first():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"Telegram ID {tg_id} tizim adminlari ro'yxatida yo'q")
    token = secrets.token_urlsafe(24)
    db.execute(text("DELETE FROM web_login_tokens WHERE expires_at < now() OR tg_id = :id"), {"id": tg_id})
    db.execute(text("""INSERT INTO web_login_tokens (token, tg_id, expires_at)
                       VALUES (:t, :id, now() + interval '2 minutes')"""), {"t": token, "id": tg_id})
    db.commit()
    return {"token": token}


@router.post("/link")
def login_with_link(req: LinkAuthRequest, response: Response, db: Session = Depends(get_db)):
    """Bot bergan bir martalik (5 daqiqalik) havola orqali brauzerda kirish"""
    row = db.execute(text("""DELETE FROM web_login_tokens WHERE token = :t AND expires_at > now()
                             RETURNING tg_id"""), {"t": req.token}).first()
    db.execute(text("DELETE FROM web_login_tokens WHERE expires_at <= now()"))
    db.commit()
    if not row:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Havola eskirgan yoki ishlatilgan. Botdan yangisini oling.")
    return _start_session(response, db, int(row[0]), "", "AUTH_BOT_LINK")


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(key="davomat_session")
    return {"status": "success", "message": "Tizimdan chiqildi"}


@router.get("/me")
def get_me(user_payload: dict = Depends(get_current_user_payload), scope: Scope = Depends(get_scope)):
    return {
        "id": user_payload.get("sub"),
        "username": user_payload.get("username"),
        "name": user_payload.get("name"),
        "role": scope.role,            # bazadagi joriy rol
        "branches": scope.branches,    # null — barcha filiallar (superadmin)
    }
