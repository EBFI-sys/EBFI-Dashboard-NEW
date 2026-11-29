"""Directory of clients: look at it, and merge duplicates into one client without losing anything.

  python -m scripts.clients list [--like BV "TUV Rheinland"]
  python -m scripts.clients remove --name "BV India" [--apply]
  python -m scripts.clients set-code --name "BV Italia" --code 36 [--apply] [--force]
  python -m scripts.clients merge --into "TUV Rheinland India" --from "TUV Rheinland" "TUV Rheinland LT" [--code 19] [--apply]

merge moves every reference (work in the Табель, requests, outgoing invoices, credit notes, anything else that points
at a client) from the listed clients to the one in --into, fills the empty fields of that client from the others, and
takes the merged ones out of the directory (they stay in the database under the name «… [объединён]»). By default it
only shows what it would do; --apply does it in one transaction and verifies the counts before saving."""
import argparse
import datetime as dt

from sqlalchemy import func, select, text

from app.db import Base, SessionLocal
from app.models import Client

FIELDS = ["legal_name", "is_indian", "wht", "gstin", "state", "invoice_template", "default_currency", "job_code", "color",
          "address", "sp_folder", "contact_name", "contact_email", "notes"]


def refs():
    """Every (table, column) that points at clients.id, found from the schema so a new table cannot be missed."""
    out = []
    for t in Base.metadata.tables.values():
        for c in t.columns:
            if any(fk.column.table.name == "clients" for fk in c.foreign_keys):
                out.append((t.name, c.name))
    return sorted(out)


def usage(db, cid):
    res = {}
    for t, c in refs():
        n = db.execute(text(f'SELECT count(*) FROM "{t}" WHERE "{c}" = :i'), {"i": cid}).scalar()
        if n:
            res[f"{t}.{c}"] = n
    return res


def show(c, u):
    flags = f"Индия={'да' if c.is_indian else 'нет'} WHT={'да' if c.wht else 'нет'}"
    print(f"  #{c.id} {c.name!r}  код={c.job_code or '—'}  шаблон={c.invoice_template or '—'}  {flags}  валюта={c.default_currency}"
          f"{'  [удалён]' if c.deleted else ''}")
    if c.legal_name or c.gstin:
        print(f"      юр. название: {c.legal_name or '—'}; GSTIN: {c.gstin or '—'}; папка: {c.sp_folder or '—'}")
    print("      используется: " + (", ".join(f"{k}={v}" for k, v in u.items()) or "нигде"))


def cmd_list(a):
    with SessionLocal() as db:
        q = select(Client).order_by(Client.job_code, Client.name)
        for c in db.scalars(q):
            if a.like and not any(s.lower() in c.name.lower() for s in a.like):
                continue
            show(c, usage(db, c.id))


def find(db, name):
    c = db.scalar(select(Client).where(func.lower(Client.name) == name.lower(), Client.deleted.is_(False)))
    if not c:
        raise SystemExit(f"Клиент «{name}» не найден в справочнике (проверьте написание: python -m scripts.clients list)")
    return c


def cmd_merge(a):
    with SessionLocal() as db:
        keep = find(db, a.into)
        srcs = [find(db, n) for n in a.src]
        if keep.id in {s.id for s in srcs}:
            raise SystemExit("Клиент в --into не может быть и в --from")
        before = {c.id: usage(db, c.id) for c in [keep] + srcs}
        print("ДО объединения:")
        for c in [keep] + srcs:
            show(c, before[c.id])
        # empty fields of the survivor come from the others
        filled = []
        for f in FIELDS:
            if f in ("is_indian", "wht", "default_currency", "notes"):
                continue
            if not getattr(keep, f):
                for s in srcs:
                    if getattr(s, f):
                        setattr(keep, f, getattr(s, f))
                        filled.append(f"{f} = {getattr(s, f)!r} (из «{s.name}»)")
                        break
        if a.code and keep.job_code != a.code:
            keep.job_code = a.code
            filled = [f for f in filled if not f.startswith("job_code")] + [f"job_code = {a.code!r}"]
        diffs = [f"{f}: «{keep.name}» = {getattr(keep, f)!r}; " + "; ".join(f"«{s.name}» = {getattr(s, f)!r}" for s in srcs)
                 for f in ("is_indian", "wht", "default_currency", "invoice_template", "job_code")
                 if any(getattr(s, f) != getattr(keep, f) for s in srcs)]
        stamp = dt.date.today().isoformat()
        note = f"Объединено {stamp}: " + "; ".join(
            f"{s.name} (шаблон {s.invoice_template or '—'}, код {s.job_code or '—'}, Индия {'да' if s.is_indian else 'нет'})" for s in srcs)
        keep.notes = (keep.notes + "\n" if keep.notes else "") + note
        moved = {}
        for s in srcs:
            for t, c in refs():
                n = db.execute(text(f'UPDATE "{t}" SET "{c}" = :to WHERE "{c}" = :frm'), {"to": keep.id, "frm": s.id}).rowcount
                if n:
                    moved[f"{t}.{c}"] = moved.get(f"{t}.{c}", 0) + n
            s.name = f"{s.name} [объединён]"[:120]
            s.deleted = True
        db.flush()
        left = {s.id: usage(db, s.id) for s in srcs}
        after = usage(db, keep.id)
        want: dict[str, int] = {}
        for c in [keep] + srcs:
            for k, v in before[c.id].items():
                want[k] = want.get(k, 0) + v
        ok = not any(left.values()) and after == want
        print("\nПеренесено ссылок:", ", ".join(f"{k}={v}" for k, v in moved.items()) or "ничего (на объединяемых клиентов ничего не ссылалось)")
        if filled:
            print("Пустые поля клиента дополнены:", "; ".join(filled))
        if diffs:
            print("Отличия между клиентами (оставлены значения «" + keep.name + "», проверьте):")
            for d in diffs:
                print("   ", d)
        print(f"Проверка: ссылок на объединённых не осталось, у «{keep.name}» ровно столько, сколько было у всех вместе —",
              "ДА" if ok else "НЕТ")
        if not ok:
            db.rollback()
            raise SystemExit("Проверка не прошла. Ничего не изменено.")
        if not a.apply:
            db.rollback()
            print("\nСухой прогон: ничего не изменено. Повторите с --apply.")
            return
        db.commit()
        print(f"\nГОТОВО: «{', '.join(s.name for s in srcs)}» объединены в «{keep.name}».")
        print("Не забудьте: шаблон счёта и флаги «Клиент из Индии» / WHT проверьте у «" + keep.name + "».")


def cmd_remove(a):
    with SessionLocal() as db:
        c = find(db, a.name)
        u = usage(db, c.id)
        show(c, u)
        if u:
            raise SystemExit("Клиент используется, убрать его нельзя. Объедините его с другим: python -m scripts.clients merge")
        c.name = f"{c.name} [удалён]"[:120]
        c.deleted = True
        if not a.apply:
            db.rollback()
            print("\nСухой прогон: ничего не изменено. Повторите с --apply.")
            return
        db.commit()
        print(f"\nГОТОВО: «{a.name}» убран из справочника.")


def cmd_setcode(a):
    with SessionLocal() as db:
        c = find(db, a.name)
        others = [o for o in db.scalars(select(Client).where(Client.job_code == a.code, Client.deleted.is_(False), Client.id != c.id))]
        print(f"«{c.name}»: код {c.job_code or '—'} -> {a.code}")
        if others:
            print("  Этот код уже у: " + ", ".join(o.name for o in others))
            if not a.force:
                raise SystemExit("Код занят. Если так и задумано (как у BV, один код на несколько клиентов), добавьте --force.")
        c.job_code = a.code
        if not a.apply:
            db.rollback()
            print("\nСухой прогон: ничего не изменено. Повторите с --apply.")
            return
        db.commit()
        print(f"\nГОТОВО. Номера работ клиента пойдут как 26.{a.code}-NN, папка на сервере создастся при первой работе.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list")
    s.add_argument("--like", nargs="*")
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("remove")
    s.add_argument("--name", required=True)
    s.add_argument("--apply", action="store_true")
    s.set_defaults(fn=cmd_remove)
    s = sub.add_parser("set-code")
    s.add_argument("--name", required=True)
    s.add_argument("--code", required=True)
    s.add_argument("--apply", action="store_true")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_setcode)
    s = sub.add_parser("merge")
    s.add_argument("--into", required=True)
    s.add_argument("--from", dest="src", nargs="+", required=True)
    s.add_argument("--code")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(fn=cmd_merge)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
