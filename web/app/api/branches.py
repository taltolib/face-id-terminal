from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.security import Scope, get_scope
from app.db.session import get_db
from app.services.branches import list_branches

router = APIRouter(prefix="/branches", tags=["Filiallar"])


@router.get("")
def branches_list(scope: Scope = Depends(get_scope), db: Session = Depends(get_db)):
    """Foydalanuvchi ko'ra oladigan filiallar (superadmin — hammasi)"""
    return [{"name": n, "prefix": p} for n, p in list_branches(db)
            if scope.branches is None or n in scope.branches]
