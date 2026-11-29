import datetime as dt

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..calc import DEFAULTS, Context, get_setting, snapshot_month
from ..db import get_db
from ..models import (Client, Country, FinalClient, FxRate, Inspector, Job, JobLine, MonthClose, PaymentMethod, Request, SalesInvoice,
                      Setting, User, Vendor)
from ..security import decrypt, encrypt, need
from .crud import make_crud, to_dict

r = APIRouter()

r.include_router(make_crud(Country, "/countries", order_by=Country.name, search=["name"]))
r.include_router(make_crud(Vendor, "/vendors", order_by=Vendor.name, search=["name", "country"]))
r.include_router(make_crud(PaymentMethod, "/payment-methods", order_by=PaymentMethod.name))
r.include_router(make_crud(FinalClient, "/final-clients", order_by=FinalClient.name, search=["name"], delete_right="delete_work"))


def _client_in_use(o: Client, db: Session):
    """A client can be removed from the directory only when nothing refers to it."""
    used = []
    for model, what in ((Job, "работ в Табеле"), (Request, "заявок"), (SalesInvoice, "исходящих счетов")):
        n = len(db.scalars(select(model.id).where(model.client_id == o.id, model.deleted.is_(False))).all())
        if n:
            used.append(f"{n} {what}")
    if used:
        raise HTTPException(400, f"Клиент {o.name} используется: {', '.join(used)}. Удалите или перенесите их, потом клиента.")


r.include_router(make_crud(Client, "/clients", order_by=Client.name, search=["name", "legal_name", "gstin"],
                           delete_right="delete_work", before_delete=_client_in_use))
r.include_router(make_crud(FxRate, "/fx-rates", order_by=[FxRate.month.desc(), FxRate.currency],
                           write_right="settings"))


def _insp_ser(o: Inspector, db):
    d = to_dict(o, {"bank_details_enc"})
    d["bank_details"] = decrypt(o.bank_details_enc)
    return d


def _insp_save(o: Inspector, data: dict, db, user, created):
    if "bank_details" in data:
        o.bank_details_enc = encrypt(data["bank_details"])


r.include_router(make_crud(Inspector, "/inspectors", order_by=Inspector.name, search=["name", "country", "specialization"],
                           serialize=_insp_ser, before_save=_insp_save))


# ---------------------------------------------------------------- settings and month close
@r.get("/settings")
def get_settings(db: Session = Depends(get_db), _=Depends(need("read"))):
    return {k: get_setting(db, k) for k in DEFAULTS}


@r.put("/settings")
def put_settings(data: dict, db: Session = Depends(get_db), _=Depends(need("settings"))):
    for k, v in data.items():
        if k not in DEFAULTS:
            continue
        row = db.get(Setting, k) or Setting(key=k, value=str(v))
        row.value = str(v)
        db.add(row)
    db.commit()
    return {k: get_setting(db, k) for k in DEFAULTS}


@r.get("/months")
def months(db: Session = Depends(get_db), _=Depends(need("read"))):
    names = {u.id: u.initials for u in db.scalars(select(User))}
    return [{"month": m.month, "closed_at": m.closed_at.isoformat(), "closed_by": names.get(m.closed_by)}
            for m in db.scalars(select(MonthClose).order_by(MonthClose.month.desc()))]


def _precheck(db: Session, month: str) -> dict:
    """What the administrator looks at before confirming the closing of a month."""
    ctx = Context(db)
    lines = [l for l in db.scalars(select(JobLine).where(JobLine.month == month, JobLine.deleted.is_(False)))
             if not l.job.deleted]
    items = []
    cur = sorted({l.currency for l in lines if l.currency != "INR"} | {(l.inspector_currency or l.currency) for l in lines if (l.inspector_currency or l.currency) != "INR"})
    missing = [c for c in cur if (month, c) not in ctx.rates]
    items.append({"key": "fx", "ok": not missing, "text": ("Курсы месяца внесены: " + ", ".join(f"{c} {ctx.rates[(month, c)]:.4f}" for c in cur)) if not missing
                  else "Нет курса за месяц: " + ", ".join(missing) + " (посчитано по курсу прошлого месяца) — «Справочники → Курсы»"})
    clients = sorted({l.job.client.name for l in lines if not l.job.client.is_indian and not l.job.client.wht})
    items.append({"key": "indian", "ok": None, "text": "Клиенты без отметки «Клиент из Индии» (GST и TDS для них не считаются): " + (", ".join(clients) or "нет") +
                  " — проверьте, что это верно"})
    bad = sorted({l.job.job_number for l in lines if not l.inspector_id or not l.client_rate or
                  (not l.no_subcontractor and not l.inspector_rate and not l.overtime_inspector)})
    items.append({"key": "complete", "ok": not bad, "text": "Все работы месяца заполнены полностью" if not bad else f"Не заполнены ({len(bad)}): " + ", ".join(bad[:12]) + (" …" if len(bad) > 12 else "")})
    open_ = sorted({l.job.job_number for l in lines if l.job.status != "Завершен"})
    items.append({"key": "open", "ok": None, "text": f"Работ «В работе» или «Пауза»: {len(open_)}" + (" — " + ", ".join(open_[:10]) + (" …" if len(open_) > 10 else "") if open_ else "")})
    req = db.get(Setting, f"closereq:{month}")
    who = None
    if req:
        uid = req.value.split("|")[0]
        u = db.get(User, int(uid)) if uid.isdigit() else None
        who = {"by": u.initials if u else None, "at": req.value.split("|")[1] if "|" in req.value else None}
    return {"month": month, "lines": len(lines), "items": items, "requested": who, "closed": bool(db.get(MonthClose, month))}


@r.get("/months/{month}/precheck")
def precheck(month: str, db: Session = Depends(get_db), _=Depends(need("close_month"))):
    return _precheck(db, month)


@r.post("/months/{month}/close-request")
def close_request(month: str, db: Session = Depends(get_db), user: User = Depends(need("close_month"))):
    """The accountant says the month is ready; the administrator confirms the closing."""
    if db.get(MonthClose, month):
        raise HTTPException(400, "Месяц уже закрыт")
    row = db.get(Setting, f"closereq:{month}") or Setting(key=f"closereq:{month}", value="")
    row.value = f"{user.id}|{dt.datetime.now(dt.timezone.utc).isoformat(timespec='minutes')}"
    db.add(row)
    db.commit()
    return _precheck(db, month)


@r.post("/months/{month}/close")
def close_month(month: str, db: Session = Depends(get_db), user: User = Depends(need("users"))):  # administrator only
    if db.get(MonthClose, month):
        raise HTTPException(400, "Месяц уже закрыт")
    ctx = Context(db)
    try:
        n = snapshot_month(db, month, ctx)
    except ValueError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    db.add(MonthClose(month=month, closed_by=user.id))
    req = db.get(Setting, f"closereq:{month}")
    if req:
        db.delete(req)
    db.commit()
    return {"month": month, "lines_frozen": n}


@r.post("/months/{month}/reopen")
def reopen_month(month: str, db: Session = Depends(get_db), _=Depends(need("users"))):
    m = db.get(MonthClose, month)
    if not m:
        raise HTTPException(404, "Месяц не закрыт")
    db.delete(m)
    db.commit()
    return {"ok": True}
