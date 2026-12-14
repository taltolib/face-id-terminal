from datetime import date, datetime, timedelta
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import Scope, get_scope
from app.db.session import get_db
from app.services.stats import (
    get_overview, get_branches_overview, get_trend, get_ranking, get_arrival_histogram, get_heatmap
)

# Superadmin — barcha filiallar, admin/ko'ruvchi — faqat biriktirilgan filiallar
router = APIRouter(prefix="/stats", tags=["Statistika"])


def _range(date_from: Optional[date], date_to: Optional[date]):
    today = datetime.now(settings.tz).date()
    return date_from or (today - timedelta(days=30)), date_to or today


@router.get("/overview")
def overview_endpoint(day: Optional[date] = None, branch: Optional[str] = None,
                      scope: Scope = Depends(get_scope), db: Session = Depends(get_db)):
    """Bugungi yoki berilgan kundagi KPI ko'rsatkichlari (filial bo'yicha yoki jami)"""
    return get_overview(db, day, scope.resolve(branch))


@router.get("/branches")
def branches_overview_endpoint(day: Optional[date] = None, scope: Scope = Depends(get_scope),
                               db: Session = Depends(get_db)):
    """Dashboard: ko'rish mumkin bo'lgan filiallar bo'yicha bugungi holat bitta so'rovda"""
    return get_branches_overview(db, day, scope.branches)


@router.get("/charts")
def charts_endpoint(
    branch: Optional[str] = None,
    days: int = Query(30, ge=7, le=90),
    scope: Scope = Depends(get_scope),
    db: Session = Depends(get_db)
):
    """Dashboard grafiklari bitta so'rovda (trend, reyting, gistogramma, issiqlik xaritasi)"""
    branches = scope.resolve(branch)
    d_from, d_to = _range(None, None)
    return {
        "trend": get_trend(db, days, branches),
        "ranking": get_ranking(db, d_from, d_to, branches),
        "histogram": get_arrival_histogram(db, d_from, d_to, branches),
        "heatmap": get_heatmap(db, d_from, d_to, branches),
    }


@router.get("/trend")
def trend_endpoint(days: int = Query(30, ge=7, le=90), branch: Optional[str] = None,
                   scope: Scope = Depends(get_scope), db: Session = Depends(get_db)):
    return get_trend(db, days, scope.resolve(branch))


@router.get("/ranking")
def ranking_endpoint(date_from: Optional[date] = Query(None, alias="from"),
                     date_to: Optional[date] = Query(None, alias="to"),
                     branch: Optional[str] = None, scope: Scope = Depends(get_scope),
                     db: Session = Depends(get_db)):
    return get_ranking(db, *_range(date_from, date_to), scope.resolve(branch))


@router.get("/arrival-hist")
def arrival_hist_endpoint(date_from: Optional[date] = Query(None, alias="from"),
                          date_to: Optional[date] = Query(None, alias="to"),
                          branch: Optional[str] = None, scope: Scope = Depends(get_scope),
                          db: Session = Depends(get_db)):
    return get_arrival_histogram(db, *_range(date_from, date_to), scope.resolve(branch))


@router.get("/heatmap")
def heatmap_endpoint(date_from: Optional[date] = Query(None, alias="from"),
                     date_to: Optional[date] = Query(None, alias="to"),
                     branch: Optional[str] = None, scope: Scope = Depends(get_scope),
                     db: Session = Depends(get_db)):
    return get_heatmap(db, *_range(date_from, date_to), scope.resolve(branch))
