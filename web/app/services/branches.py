"""Filiallar. Ro'yxat bot tomonidan `branches` jadvaliga yoziladi (.env dagi HIKVISION_DEVICES/REMOTE).

Xodim filiali emp_no prefiksidan aniqlanadi: "U-5" -> Urgut ofis, "5" -> prefikssiz (asosiy) filial.
"""
import time
from typing import Optional

from sqlalchemy import text, false
from sqlalchemy.orm import Session

_cache = {"at": 0.0, "rows": []}   # [(name, prefix)] sort_order bo'yicha
_TTL = 60


def list_branches(db: Session) -> list[tuple[str, str]]:
    if time.time() - _cache["at"] > _TTL:
        rows = db.execute(text("SELECT name, prefix FROM branches ORDER BY sort_order, name")).all()
        _cache["rows"] = [(r[0], r[1] or "") for r in rows] or [("Asosiy", "")]
        _cache["at"] = time.time()
    return _cache["rows"]


def branch_of(db: Session, emp_no: str) -> str:
    branches = list_branches(db)
    for name, prefix in branches:
        if prefix and emp_no.startswith(prefix + "-"):
            return name
    return next((n for n, p in branches if not p), branches[0][0])


def device_no(db: Session, emp_no: str) -> str:
    """Qurilmadagi ID (prefikssiz)."""
    for name, prefix in list_branches(db):
        if prefix and emp_no.startswith(prefix + "-"):
            return emp_no[len(prefix) + 1:]
    return emp_no


def branch_filter(db: Session, column, branch: Optional[str]):
    """emp_no ustuni uchun SQL shart; branch=None bo'lsa None (filtr yo'q)."""
    if not branch:
        return None
    branches = list_branches(db)
    prefix = dict(branches).get(branch)
    if prefix is None:
        return false()   # mavjud bo'lmagan filial — bo'sh natija
    if prefix:
        return column.like(prefix + "-%")
    # Prefikssiz filial: boshqa filiallarning prefikslariga mos kelmaydiganlar
    cond = None
    for _, p in branches:
        if p:
            c = ~column.like(p + "-%")
            cond = c if cond is None else (cond & c)
    return cond if cond is not None else (column == column)


def branches_filter(db: Session, column, branches: Optional[list]):
    """Bir nechta filial bo'yicha shart (OR). None — filtr yo'q; [] — bo'sh natija."""
    if branches is None:
        return None
    conds = [branch_filter(db, column, b) for b in branches]
    if not conds:
        return false()
    cond = conds[0]
    for c in conds[1:]:
        cond = cond | c
    return cond
