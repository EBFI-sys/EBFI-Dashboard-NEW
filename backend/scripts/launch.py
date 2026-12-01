"""Pilot launch (1 December 2026): wipe the test work data, load the final November and the first December
from the Табель workbook, line the OneDrive job folders up with it.

Every command is a dry run until --apply is added, and every dry run prints what it would do.

    # 1. what is in the workbooks, what would be loaded, what does not fit (writes launch-report.xlsx, runs in a rolled-back transaction)
    docker compose exec api python -m scripts.launch load --nov /data/import/november.xlsx --dec /data/import/december.xlsx
    # 2. wipe the test data (reference lists, users, settings and number queues stay)
    docker compose exec api python -m scripts.launch reset --invoice-last 296 --credit-last 12 [--apply]
    # 3. load
    docker compose exec api python -m scripts.launch load --nov … --dec … --apply
    # 4. OneDrive: job folders against the loaded Табель (report; --apply creates the missing and links the existing,
    #    --rename also renames the ones whose name differs from the standard «№ Фамилии Страна Даты»)
    docker compose exec api python -m scripts.launch folders [--apply] [--rename]

Decisions that are not in the workbook go into import/decisions.json (see DECISIONS below).
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
from collections import Counter, defaultdict
from decimal import Decimal

import openpyxl
from sqlalchemy import select, text

from app import calc, clock, files, sharepoint
from app.config import settings as cfg
from app.dates import format_dates, parse_dates
from app.db import Base, SessionLocal, engine
from app.directory import clean_country, clean_vendor, remember_country, remember_final_client, remember_vendor, same_vendor
from app.migrate import upgrade
from app.models import (AuditLog, Client, FxRate, Inspector, Job, JobLine, Setting, User, Vendor)
from scripts.import_xlsx import CLIENT_FIX, COUNTRY_FIX, MANUAL_MERGE, OWNER, norm, num, split_people
from scripts.names import same_person, tokens

DECISIONS = """{
  "fx":       {"2026-11": {"USD": 94, "EUR": 110}, "2026-12": {"USD": 94, "EUR": 110}},   // rates to store; omitted = leave as is
  "fix":      {"nov:36": {"overtime_inspector": 20}, "nov:42": {"currency": "USD"}},      // row fixes: sheet:Excel row → fields
  "skip":     ["dec:13", "dec:22", "dec:28"],                                              // rows not loaded
  "number":   {"dec:4": "26.21-242", "dec:9": "NEW"},                                      // job number for a row without one
  "inspector": {"Name as in the sheet": "Name in the directory"},
  "client":   {"Name as in the sheet": "Name in the directory"},
  "unit":     {"nov:42": "lump"}
}"""
SHEETS = {"nov": ("Ноябрь 2026", "2026-11"), "dec": ("Декабрь 2026", "2026-12")}
COLS = dict(client=0, contact=1, job=2, client_job=3, vendor=4, country=5, inspector=6, owner=7, dates=8, qty=9, status=10,
            cur=11, rate=12, cost=13, ot_client=14, ot_insp=15, invoice=17, income=19, gross=20, net=22, fx=24)
HEAD = {2: "Job number", 6: "Inspector Name", 7: "Чья", 8: "Date", 9: "Total", 12: "Manday Rate", 13: "Мы платим"}
CUR = {1: "USD", 2: "EUR"}
STATUS = {"Сдан": "Завершен", "В работе": "В работе", "Пауза": "Пауза"}
LUMP_CLIENTS = {"PANDA", "TUV AT"}  # one visit / one vessel = one fixed sum
KEEP_TABLES = {"users", "countries", "vendors", "final_clients", "payment_methods", "clients", "inspectors", "fx_rates", "settings"}
WIPE_TABLES = ["audit_log", "inspector_invoice_jobs", "tds_register", "credit_notes", "job_lines", "inspector_invoices",
               "sales_invoices", "requests", "jobs", "month_closes"]
NUM = re.compile(r"^(\d{2})\.(\d{2})-(\d{1,4})$")


def key(s: str) -> str:
    return re.sub(r"[\s._-]+", "", (s or "").lower())


# ------------------------------------------------------------------------------------------- reading the workbooks
def read_rows(path: str, tag: str) -> list[dict]:
    sheet, month = SHEETS[tag]
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    if sheet not in wb.sheetnames:
        raise SystemExit(f"{path}: нет вкладки «{sheet}» (есть: {', '.join(wb.sheetnames)})")
    rows = wb[sheet].iter_rows(values_only=True)
    head = [norm(h) for h in next(rows)]
    for i, h in HEAD.items():
        if i >= len(head) or head[i] != h:
            raise SystemExit(f"{path}: колонка {i + 1} называется «{head[i] if i < len(head) else ''}», ожидалась «{h}» — таблица изменилась")
    out = []
    for n, r in enumerate(rows, start=2):
        r = list(r) + [None] * 30
        d = {k: r[i] for k, i in COLS.items()}
        if not norm(d["client"]) and not norm(d["job"]):
            continue
        if isinstance(d["dates"], (dt.datetime, dt.date)):
            d["dates"] = d["dates"].strftime("%d.%m.%Y")
        d.update(tag=tag, row=n, ref=f"{tag}:{n}", month=month)
        out.append(d)
    return out


# ------------------------------------------------------------------------------------------- planning
class Plan:
    def __init__(self, db, rows: list[dict], dec: dict):
        self.db, self.dec, self.rows = db, dec, rows
        self.clients = {c.name: c for c in db.scalars(select(Client).where(Client.deleted.is_(False)))}
        self.cl_key = {key(n): n for n in self.clients}
        self.insp = {i.name: i for i in db.scalars(select(Inspector).where(Inspector.deleted.is_(False)))}
        self.insp_tok = {n: tokens(n) for n in self.insp}
        self.new_clients: dict[str, str | None] = {}   # name → job code
        self.new_insp: dict[str, dict] = {}
        self.issues: list[tuple[str, str, str]] = []   # (ref, job, text)
        self.notes: list[tuple[str, str, str]] = []    # (ref, job, text) — what was decided automatically
        self.jobs: dict[str, dict] = {}
        self.seq: dict[tuple[str, str], int] = {}
        self.assigned: list[tuple[str, str]] = []
        self.skipped: list[str] = []
        self.fx_seen: dict[str, Counter] = {}
        self.fx_rows: list[tuple] = []
        self._build()
        for ref, jn, cur, f in self.fx_rows:  # a row whose rate is not the month's usual rate for its currency
            usual = self.fx_seen[cur].most_common(1)[0][0]
            if f != usual:
                other = next((c for c, cnt in self.fx_seen.items() if c != cur and cnt.most_common(1)[0][0] == f), None)
                self.issues.append((ref, jn, f"валюта {cur}, но в таблице курс {f:g} вместо обычного {usual:g}" + (f" (это курс {other})" if other else "")))

    # --- names
    def client(self, raw) -> str:
        n = norm(raw)
        n = self.dec.get("client", {}).get(n) or CLIENT_FIX.get(n, n)
        return self.clients.get(n) and n or self.cl_key.get(key(n)) or n

    def inspector(self, raw) -> tuple[str | None, str | None]:
        """(directory name, note). Several people in one cell: the first one, the cell text in the note."""
        people = split_people(norm(raw))
        if not people:
            return None, None
        first, note = people[0], (norm(raw) if len(people) > 1 else None)
        first = self.dec.get("inspector", {}).get(first) or MANUAL_MERGE.get(first, first)
        if first in self.insp:
            return first, note
        low = {n.lower(): n for n in self.insp}
        if first.lower() in low:
            return low[first.lower()], note
        t = tokens(first)
        for n, tk in self.insp_tok.items():
            if same_person(t, tk):
                return n, note
        nice = first.replace("_", " ")
        nice = nice.title() if nice.isupper() or nice.islower() else nice
        if nice in self.insp:
            return nice, note
        self.new_insp.setdefault(nice, {"country": None, "n": 0})["n"] += 1
        return nice, note

    # --- numbers
    def base_seq(self, yy: str, code: str) -> int:
        if (yy, code) not in self.seq:
            s = self.db.get(Setting, f"jobseq:{yy}:{code}")
            best = int(s.value) if s and s.value.isdigit() else 0
            for r in self.rows:
                m = NUM.match(r["_job"] or "")
                if m and m[1] == yy and m[2] == code:
                    best = max(best, int(m[3]))
            self.seq[(yy, code)] = max(best, files.server_max(yy, code))
        return self.seq[(yy, code)]

    def _build(self):
        dec = self.dec
        rows = [r for r in self.rows if r["ref"] not in set(dec.get("skip", []))]
        self.skipped = [r["ref"] for r in self.rows if r["ref"] in set(dec.get("skip", []))]
        self.rows = rows
        for r in rows:
            for k, v in dec.get("fix", {}).get(r["ref"], {}).items():
                r["_fix_" + k] = v
            r["_job"] = norm(r["job"]).replace("–", "-").rstrip(",").strip()
        by_client_code: dict[str, str] = {}
        for r in rows:  # client codes seen in job numbers
            m = NUM.match(r["_job"])
            if m:
                by_client_code.setdefault(self.client(r["client"]), m[2])
        # continuation of an earlier job: same client, vendor and inspector, no number in the sheet
        known: dict[tuple, str] = {}
        for r in sorted(rows, key=lambda x: (x["tag"] != "nov", x["row"])):
            r["_client"] = self.client(r["client"])
            r["_insp"], r["_insp_note"] = self.inspector(r["inspector"])
            r["_vendor"] = clean_vendor(norm(r["vendor"]))
            k = (r["_client"], key(re.sub(r"\b(co|ltd|gmbh|srl|spa|sas|llc|inc)\b", "", r["_vendor"].lower())), r["_insp"])
            if r["_job"]:
                known.setdefault(k, r["_job"])
        for r in rows:
            c = r["_client"]
            if c not in self.clients and c not in self.new_clients:
                self.new_clients[c] = by_client_code.get(c)
            ref, want = r["ref"], dec.get("number", {}).get(r["ref"])
            if want and want != "NEW":
                r["_job"] = want
            elif not r["_job"] and want != "NEW":
                k = (c, key(re.sub(r"\b(co|ltd|gmbh|srl|spa|sas|llc|inc)\b", "", r["_vendor"].lower())), r["_insp"])
                if r["_insp"] and r["_vendor"] and k in known:
                    r["_job"] = known[k]
                    self.notes.append((ref, r["_job"], f"нет номера в таблице — продолжение работы {known[k]} (тот же клиент, объект и инспектор)"))
        for r in rows:  # still no number: the next one in the client's queue
            if r["_job"]:
                if not NUM.match(r["_job"]):
                    self.issues.append((r["ref"], r["_job"], "номер не в формате ГГ.КК-ННН"))
                continue
            client = self.clients.get(r["_client"])
            code = (client.job_code if client else None) or self.new_clients.get(r["_client"])
            if not code:
                self.issues.append((r["ref"], "", f"нет номера работы, и у клиента {r['_client']} нет кода КК"))
                r["_job"] = f"БН-{r['ref']}"
                continue
            yy, code = f"{clock.today():%y}", code.zfill(2)
            base = self.base_seq(yy, code)
            self.seq[(yy, code)] = base + 1
            r["_job"] = f"{yy}.{code}-{base + 1:0{max(2, len(str(base)))}d}"  # same width as the queue's last number
            self.assigned.append((r["ref"], r["_job"]))
            self.notes.append((r["ref"], r["_job"], "нет номера в таблице — присвоен следующий номер из очереди клиента"))
        # jobs, assignments and lines
        for r in rows:
            self._line(r)
        for j in self.jobs.values():
            ls = [l for g in j["grps"] for l in g["lines"]]
            last = max(ls, key=lambda l: (l["month"], l["row"]))
            j["status"] = last["status"]
            vendors = list(dict.fromkeys(l["vendor"] for l in ls if l["vendor"]))
            j["vendor"] = "; ".join(vendors)[:300] or None
            for l in ls:  # several sites on one job: each inspector's line keeps its own site (invoices print it per line)
                l["line_vendor"] = l["vendor"] if len(vendors) > 1 else None
            if len(vendors) > 1:
                self.notes.append((ls[0]["ref"], j["number"], f"одна работа на нескольких объектах ({'; '.join(vendors)[:120]}) — у каждой строки инспектора свой «Объект»"))
            j["client_job"] = "; ".join(dict.fromkeys(l["client_job"] for l in ls if l["client_job"]))[:120] or None
            j["contact"] = next((l["contact"] for l in ls if l["contact"]), None)
            j["owner"] = next((l["owner"] for l in ls if l["owner"]), None)
            j["country"] = next((l["country"] for l in ls if l["country"]), None)

    def _line(self, r: dict):
        ref, jn = r["ref"], r["_job"]
        cur = r.get("_fix_currency") or CUR.get(int(num(r["cur"]) or 0))
        rate, cost = num(r["rate"]), num(r["cost"])
        if "_fix_client_rate" in r:
            rate = Decimal(str(r["_fix_client_rate"]))
        dates = norm(r.get("_fix_dates") or r["dates"])
        ds = parse_dates(dates, r["month"]) if dates else []
        if not dates:
            self.issues.append((ref, jn, "нет дат — работа без дат в ERP не бывает: укажите дату в decisions.json (fix → dates)"))
        elif not ds:
            self.issues.append((ref, jn, f"даты не распознаны: {dates}"))
        elif any(d.strftime("%Y-%m") != r["month"] for d in ds):
            self.issues.append((ref, jn, "в строке даты другого месяца"))
        if not cur:
            self.issues.append((ref, jn, "нет валюты (колонка $1/€2) — принята USD"))
            cur = "USD"
        if not rate:
            self.issues.append((ref, jn, "нет ставки клиента"))
        qty = num(r["qty"])
        unit = self.dec.get("unit", {}).get(ref)
        if not unit:
            if Decimal(0) < rate < Decimal(50):
                unit = "hour" if r["_client"] == "Qualcon" else "ton"
            elif r["_client"] in LUMP_CLIENTS or (qty == 1 and len(ds) >= 10):
                unit = "lump"
            else:
                unit = "day"
        if unit == "day" and not qty and ds:
            qty = Decimal(len(ds))
            self.notes.append((ref, jn, f"количество пустое — взято по числу дат ({len(ds)})"))
        if unit == "day" and ds and qty != len(ds) and rate:
            self.issues.append((ref, jn, f"количество {qty} не равно числу дат {len(ds)}"))
        ot_i = num(r["ot_insp"]) + Decimal(str(r.get("_fix_overtime_inspector", 0)))
        if not cost and not ot_i and rate:
            self.issues.append((ref, jn, "нет ставки инспектору — загружено как есть, работа будет красной до заполнения менеджером"))
        if not r["_insp"]:
            self.issues.append((ref, jn, "не указан инспектор — загружено как есть, работа будет красной до заполнения"))
        owner = OWNER.get(norm(r["owner"]))
        if not owner:
            self.issues.append((ref, jn, f"«Чья» не распознано: {norm(r['owner']) or 'пусто'}"))
        status = STATUS.get(norm(r["status"]))
        if not status:
            self.issues.append((ref, jn, f"статус «{norm(r['status'])}» — принят «В работе»"))
            status = "В работе"
        job = self.jobs.setdefault(jn, {"number": jn, "client": r["_client"], "grps": [], "first": r["ref"]})
        if job["client"] != r["_client"]:
            self.issues.append((ref, jn, f"номер уже занят клиентом {job['client']}"))
        multi = len({key(x["_vendor"]) for x in self.rows if x["_job"] == jn and x["_vendor"]}) > 1
        sig = (r["_insp"], rate, cost, cur, key(r["_vendor"]) if multi else None)  # several objects on one job: one group per object
        grp = next((g for g in job["grps"] if g["sig"] == sig and all(l["month"] != r["month"] for l in g["lines"])), None)
        if grp is None:
            grp = {"n": len(job["grps"]) + 1, "sig": sig, "lines": []}
            job["grps"].append(grp)
        grp["lines"].append(dict(
            ref=ref, row=r["row"], month=r["month"], inspector=r["_insp"], dates=dates or None, qty=qty, unit=unit, cur=cur,
            rate=rate, cost=cost, ot_c=num(r["ot_client"]), ot_i=ot_i, no_sub=False,  # an empty inspector rate is loaded as it is: the job shows red until a manager fills it in
            status=status, vendor=r["_vendor"], client_job=norm(r["client_job"]), contact=norm(r["contact"])[:120],
            owner=owner, country=clean_country(r["country"]) or norm(r["country"]).strip(" ."),
            note=r["_insp_note"] if r["_insp_note"] else (None if r["_insp"] else "Инспектор в таблице не указан"),
            sheet=dict(income=num(r["income"]), gross=num(r["gross"]), net=num(r["net"]), fx=num(r["fx"]))))
        fxs = num(r["fx"])
        if fxs:
            self.fx_seen.setdefault(cur, Counter())[fxs] += 1
            self.fx_rows.append((ref, jn, cur, fxs))
        for n, d in self.new_insp.items():
            if r["_insp"] == n and not d["country"]:
                d["country"] = clean_country(r["country"])
                d["currency"], d["rate"] = cur, cost or None


# ------------------------------------------------------------------------------------------- writing the plan
def apply_plan(db, p: Plan, fx: dict) -> dict:
    st = Counter()
    users = {u.initials: u for u in db.scalars(select(User))}
    for name, code in p.new_clients.items():
        c = Client(name=name, job_code=code, default_currency="USD")
        db.add(c)
        p.clients[name] = c
        st["clients_new"] += 1
    ins = dict(p.insp)
    for name, d in p.new_insp.items():
        i = Inspector(name=name, country=d.get("country"), currency=d.get("currency"), rate=d.get("rate"))
        db.add(i)
        ins[name] = i
        st["inspectors_new"] += 1
    db.flush()
    for month, rates in fx.items():
        for cur, rate in rates.items():
            row = db.scalar(select(FxRate).where(FxRate.month == month, FxRate.currency == cur))
            if row:
                row.rate = Decimal(str(rate))
            else:
                db.add(FxRate(month=month, currency=cur, rate=Decimal(str(rate))))
            st["fx_rates"] += 1
    for (yy, code), v in p.seq.items():
        row = db.get(Setting, f"jobseq:{yy}:{code}") or Setting(key=f"jobseq:{yy}:{code}", value="0")
        row.value = str(max(v, int(row.value) if row.value.isdigit() else 0))
        db.add(row)
    for j in p.jobs.values():  # queues also move up to the numbers the sheet already has
        m = NUM.match(j["number"])
        if m:
            row = db.get(Setting, f"jobseq:{m[1]}:{m[2]}") or Setting(key=f"jobseq:{m[1]}:{m[2]}", value="0")
            row.value = str(max(int(m[3]), int(row.value) if row.value.isdigit() else 0))
            db.add(row)
    for j in sorted(p.jobs.values(), key=lambda x: x["number"]):
        owner = users.get(j["owner"] or "")
        job = Job(job_number=j["number"], client_id=p.clients[j["client"]].id, client_contact=j["contact"],
                  client_job_number=j["client_job"], vendor=j["vendor"], country=j["country"] or None,
                  owner_id=owner.id if owner else None, status=j["status"])
        db.add(job)
        db.flush()
        remember_vendor(db, j["vendor"], j["country"])
        remember_country(db, j["country"])
        for g in j["grps"]:
            for l in g["lines"]:
                db.add(JobLine(job_id=job.id, month=l["month"], grp=g["n"], inspector_id=ins[l["inspector"]].id if l["inspector"] else None,
                               dates_text=(l["dates"] or "")[:300] or None, quantity=l["qty"], unit=l["unit"], currency=l["cur"],
                               client_rate=l["rate"], inspector_rate=l["cost"], overtime_client=l["ot_c"], overtime_inspector=l["ot_i"],
                               no_subcontractor=l["no_sub"], vendor=(l.get("line_vendor") or None) and l["line_vendor"][:300], notes=l["note"]))
                st["lines"] += 1
        st["jobs"] += 1
    db.flush()
    return dict(st)


def totals(db, p: Plan) -> dict:
    """What the ERP itself computes for the loaded lines, by month — the figures to set against the sheet."""
    ctx = calc.Context(db)
    nums = {j["number"] for j in p.jobs.values()}
    out = defaultdict(lambda: defaultdict(float))
    for job in db.scalars(select(Job).where(Job.job_number.in_(nums))):
        for l in job.lines:
            c = calc.compute_line(l, job, ctx)
            o = out[l.month]
            for k_in, k_out in (("base_inr", "Выручка (база, ₹)"), ("cash_in_inr", "Приход на р/с (₹)"), ("admin_inr", "Админка (₹)"),
                                ("cost_inr", "Подряд (₹)"), ("net_inr", "Чистая прибыль (₹)")):
                o[k_out] += c.get(k_in) or 0
            o["Человеко-дней"] += c["man_days"]
            o["Строк"] += 1
    return {m: dict(v) for m, v in sorted(out.items())}


def compare(db, p: Plan) -> list[list]:
    """Row by row: what the ERP computes against what the sheet shows (net profit and cash in). Also checks, per client,
    that the Indian / WHT flags in the directory agree with the way the sheet taxed that client's rows."""
    ctx = calc.Context(db)
    for cur, cnt in p.fx_seen.items():  # the check is made at the rates the sheet used, not at the ERP's own
        for m in {l.month for l in db.scalars(select(JobLine))}:
            ctx.rates[(m, cur)] = Decimal(str(cnt.most_common(1)[0][0]))
    where = {}
    for j in p.jobs.values():
        for g in j["grps"]:
            for l in g["lines"]:
                where[(j["number"], g["n"], l["month"])] = l
    out, ratio = [], defaultdict(list)
    for job in db.scalars(select(Job).where(Job.job_number.in_({j["number"] for j in p.jobs.values()}))):
        for ln in job.lines:
            l = where.get((job.job_number, ln.grp, ln.month))
            c = calc.compute_line(ln, job, ctx)
            if not l or c["net_inr"] is None:
                continue
            s = l["sheet"]
            if s["net"] or s["income"]:
                base = float(Decimal(ln.quantity) * Decimal(ln.client_rate) + Decimal(ln.overtime_client)) * float(s["fx"] or c["fx"])
                if base and s["income"]:
                    ratio[job.client.name].append(round(float(s["income"]) / base, 2))
            if abs(c["net_inr"] - float(s["net"])) > 1:  # net profit is what must agree; cash in depends on the tax flags
                out.append([l["ref"], job.job_number, job.client.name, ln.currency, c["net_inr"], float(s["net"]),
                            round(c["net_inr"] - float(s["net"]), 2), c["cash_in_inr"], float(s["income"]),
                            round(c["cash_in_inr"] - float(s["income"]), 2)])
    for name, rs in ratio.items():
        top = Counter(rs).most_common(1)[0][0]
        cl = p.clients.get(name)
        sheet_indian, sheet_wht = abs(top - 1.08) < 0.01, abs(top - 0.95) < 0.01
        if cl and (bool(cl.is_indian) != sheet_indian or bool(cl.wht) != sheet_wht):
            p.issues.append(("", name, "таблица считает приход ×" + f"{top} ({'GST и TDS' if sheet_indian else 'удержание WHT 5%' if sheet_wht else 'без налогов'}), а в справочнике "
                             f"«Клиент из Индии» = {'да' if cl.is_indian else 'нет'}, WHT = {'да' if cl.wht else 'нет'}: приход в ERP будет другим (на прибыль не влияет). "
                             "Если клиент — индийская компания, отметьте его в Справочниках"))
    return out


# ------------------------------------------------------------------------------------------- report
def write_report(path: str, p: Plan, tot: dict, sheet_tot: dict, stats: dict, diffs: list):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Итог"
    ws.append(["Месяц", "Показатель", "ERP (посчитано по загруженным строкам)", "Таблица (итог вкладки)", "Разница"])
    for m, v in tot.items():
        s = sheet_tot.get(m, {})
        for k, x in v.items():
            sv = s.get(k)
            ws.append([m, k, round(x, 2), sv, round(x - sv, 2) if sv is not None else None])
    ws.append([])
    ws.append(["", "Чистая прибыль: разница ERP и таблицы при ОДИНАКОВЫХ курсах (только строки из листа «Расхождения по строкам»)", round(sum(r[6] for r in diffs), 2)])
    ws.append(["", "Строка «ERP» выше посчитана по курсам, которые сейчас стоят в ERP, поэтому с таблицей (её курсы 94 и 110) она может отличаться"])
    for k, v in stats.items():
        ws.append(["", k, v])
    w2 = wb.create_sheet("Проблемы")
    w2.append(["Строка", "Работа", "Что не так"])
    for r in p.issues:
        w2.append(list(r))
    w3 = wb.create_sheet("Решения по умолчанию")
    w3.append(["Строка", "Работа", "Что сделано"])
    for r in p.notes:
        w3.append(list(r))
    w4 = wb.create_sheet("Работы")
    w4.append(["Работа", "Клиент", "Статус", "Объект(ы)", "Назначение", "Инспектор", "Месяц", "Даты", "Кол-во", "Ед.", "Вал.", "Ставка клиента",
               "Ставка инспектора", "Строка в таблице"])
    for j in sorted(p.jobs.values(), key=lambda x: x["number"]):
        for g in j["grps"]:
            for l in g["lines"]:
                w4.append([j["number"], j["client"], j["status"], j["vendor"], g["n"], l["inspector"], l["month"], l["dates"],
                           float(l["qty"]), l["unit"], l["cur"], float(l["rate"]), float(l["cost"]), l["ref"]])
    w6 = wb.create_sheet("Расхождения по строкам")
    w6.append(["Строка", "Работа", "Клиент", "Вал.", "Чистая ERP", "Чистая таблица", "Разница", "Приход ERP", "Приход таблица", "Разница"])
    for r in diffs:
        w6.append(r)
    w5 = wb.create_sheet("Новые в справочнике")
    w5.append(["Тип", "Название", "Код КК / страна"])
    for n, code in p.new_clients.items():
        w5.append(["Клиент", n, code])
    for n, d in p.new_insp.items():
        w5.append(["Инспектор", n, d.get("country")])
    for sh in wb:
        for col in sh.columns:
            sh.column_dimensions[col[0].column_letter].width = min(60, max(10, max(len(str(c.value or "")) for c in col) + 2))
    wb.save(path)


def sheet_totals(rows: list[dict]) -> dict:
    """The sheet's own figures summed over the loaded rows (the «Итого» block of the sheets is broken: #REF!)."""
    out: dict = defaultdict(lambda: defaultdict(float))
    for r in rows:
        out[r["month"]]["Приход на р/с (₹)"] += float(num(r["income"]))
        out[r["month"]]["Чистая прибыль (₹)"] += float(num(r["net"]))
    return {m: dict(v) for m, v in out.items()}


# ------------------------------------------------------------------------------------------- commands
def cmd_load(a):
    rows = []
    for tag, path in (("nov", a.nov), ("dec", a.dec)):
        if path:
            rows += read_rows(path, tag)
    if not rows:
        raise SystemExit("Укажите --nov и/или --dec")
    dec = json.loads(re.sub(r"//[^\n]*", "", open(a.decisions).read())) if a.decisions and os.path.exists(a.decisions) else {}
    upgrade(engine)
    with SessionLocal() as db:
        p = Plan(db, rows, dec)
        floors = {}
        for path in a.queue_from or []:  # numbers already used in other sheets (December): the queues must not give them out again
            for x in openpyxl.load_workbook(path, data_only=True, read_only=True).worksheets:
                for row in x.iter_rows(values_only=True):
                    m = NUM.match(norm(row[2]).rstrip(",")) if len(row) > 2 else None
                    if m:
                        floors[(m[1], m[2])] = max(floors.get((m[1], m[2]), 0), int(m[3]))
        for k, v in floors.items():
            p.seq[k] = max(p.seq.get(k, 0), v)
        sheet_tot = sheet_totals(p.rows)
        before = db.scalar(text("select count(*) from jobs"))
        if a.apply and before:
            raise SystemExit("В базе ещё есть работы. Сначала команда reset --apply (нужна чистая база, иначе номера задвоятся).")
        try:
            if before:  # dry run on a base that still holds the test data: wipe inside the transaction, rolled back below
                db.execute(text("TRUNCATE " + ", ".join(WIPE_TABLES) + " RESTART IDENTITY"))
            stats = apply_plan(db, p, dec.get("fx", {}))
            stats["Работ в базе до загрузки (reset их сотрёт)"] = before
            tot = totals(db, p)
            diffs = compare(db, p)
            if a.apply:
                db.add(AuditLog(table_name="launch", action="insert", changes={"load": stats, "rows": len(rows)}))
                db.commit()
            else:
                db.rollback()
        except Exception:
            db.rollback()
            raise
    write_report(a.out, p, tot, sheet_tot, stats, diffs)
    print(("ЗАГРУЖЕНО" if a.apply else "ПРОБНЫЙ ПРОГОН (ничего не записано)"), f"— отчёт: {a.out}")
    print(f"  строк в таблицах: {len(rows)}, пропущено по решению: {len(p.skipped)}, работ: {stats['jobs']}, строк работ: {stats['lines']}")
    print(f"  новых клиентов: {stats.get('clients_new', 0)} {list(p.new_clients)}; новых инспекторов: {stats.get('inspectors_new', 0)}")
    print(f"  присвоено номеров: {len(p.assigned)} {p.assigned}")
    print(f"  расхождений ERP с таблицей по строкам: {len(diffs)}")
    for r in diffs[:15]:
        print("   ", *r[:3], f"чистая ERP {r[4]:,.2f} / таблица {r[5]:,.2f}; приход ERP {r[7]:,.2f} / таблица {r[8]:,.2f}", sep=" | ")
    print(f"  проблем: {len(p.issues)}")
    for r in p.issues:
        print("   ", *r, sep=" | ")
    for m, v in tot.items():
        s = sheet_tot.get(m, {})
        print(f"  {m}: ERP приход {v['Приход на р/с (₹)']:,.2f} (таблица {s.get('Приход на р/с (₹)', 0):,.2f}); "
              f"чистая {v['Чистая прибыль (₹)']:,.2f} (таблица {s.get('Чистая прибыль (₹)', 0):,.2f}); дней {v['Человеко-дней']:g}")
    if sharepoint.enabled() and a.upload:
        try:
            g = sharepoint.graph()
            folder = g.path_folder("Launch")
            res = g.upload(folder["id"], os.path.basename(a.out), open(a.out, "rb").read(), None, conflict="replace")
            print("  отчёт в OneDrive:", res.get("webUrl"))
        except Exception as e:  # noqa: BLE001
            print("  отчёт в OneDrive не загружен:", e)


def cmd_reset(a):
    upgrade(engine)
    present = set(Base.metadata.tables)
    expected = set(WIPE_TABLES) | KEEP_TABLES
    if present - expected or (set(WIPE_TABLES) - present):
        raise SystemExit(f"Список таблиц в скрипте не совпадает с базой: лишние {sorted(present - expected)}, нет {sorted(set(WIPE_TABLES) - present)}")
    with SessionLocal() as db:
        counts = {t: db.scalar(text(f"select count(*) from {t}")) for t in sorted(present)}
        print("Сейчас в базе:")
        for t in sorted(present):
            print(f"  {'СТЁРТО' if t in WIPE_TABLES else 'остаётся':8} {t}: {counts[t]}")
        for k in ("sales_invoice_last", "credit_note_last"):
            row = db.get(Setting, k)
            print(f"  настройка {k}: сейчас «{row.value if row else ''}»")
        if not a.apply:
            print("\nПробный запуск: ничего не изменено. Для очистки добавьте --apply (после резервной копии).")
            return
        db.execute(text("TRUNCATE " + ", ".join(WIPE_TABLES) + " RESTART IDENTITY"))
        for k, v in (("sales_invoice_last", a.invoice_last), ("credit_note_last", a.credit_last)):
            if v is not None:
                db.merge(Setting(key=k, value=str(v)))
        db.add(AuditLog(table_name="launch", action="delete", changes={"reset": {t: counts[t] for t in WIPE_TABLES}}))
        after = {t: db.scalar(text(f"select count(*) from {t}")) for t in sorted(present)}
        bad = [t for t in KEEP_TABLES - {"settings"} if after[t] != counts[t]]
        if bad or any(after[t] for t in WIPE_TABLES if t != "audit_log"):
            db.rollback()
            raise SystemExit(f"Проверка после очистки не прошла ({bad}) — всё отменено, база не тронута")
        db.commit()
    print("\nОчищено. Справочники, пользователи, настройки и очереди номеров на месте.")


def cmd_folders(a):
    if not sharepoint.enabled():
        raise SystemExit("Нет настроек Microsoft 365 (.env)")
    g = sharepoint.graph()
    rows, summary = [], Counter()
    with SessionLocal() as db:
        jobs = [j for j in db.scalars(select(Job).where(Job.deleted.is_(False))) if NUM.match(j.job_number or "")]
        wanted = {j.job_number: j for j in jobs}
        cache: dict[tuple, list] = {}

        def client_folder(j):
            yy, code = NUM.match(j.job_number).group(1, 2)
            if (yy, code) not in cache:
                year = g.item(f"{cfg.ms_root}/Server 20{yy}")
                cf = [c for c in (g.children(year["id"]) if year else []) if "folder" in c and (c["name"] == f"{yy}.{code}" or c["name"].startswith(f"{yy}.{code} "))]
                cache[(yy, code)] = (cf[0] if cf else None, g.children(cf[0]["id"]) if cf else [])
            return cache[(yy, code)]
        for j in sorted(jobs, key=lambda x: x.job_number):
            cf, kids = client_folder(j)
            hit = [c for c in kids if "folder" in c and re.match(rf"^{re.escape(j.job_number)}(?!\d)", c["name"])]
            std = files.job_folder_name(j, db)
            if len(hit) > 1:
                state = "несколько папок"
            elif not hit:
                state = "нет папки клиента" if not cf else "нет папки работы"
            elif hit[0]["name"] == std:
                state = "совпадает"
            else:
                state = "название отличается"
            summary[state] += 1
            rows.append([j.job_number, state, "; ".join(h["name"] for h in hit), std])
            if a.apply and len(hit) > 1 and cf:
                # several old folders (one per month of a monthly job): a new folder for this month, linked to the job
                item = next((h for h in hit if h["name"] == std), None) or g.folder(cf["id"], std)
                for sub in sharepoint.JOB_SUBFOLDERS:
                    g.folder(item["id"], sub)
                j.sp_folder_id, j.sp_folder_url, j.sp_error = item["id"], item.get("webUrl"), None
                summary["создана новая папка (несколько старых)"] += 1
            if a.apply and state in ("нет папки клиента", "нет папки работы", "название отличается", "совпадает") and len(hit) <= 1:
                if state == "название отличается" and a.rename and j.job_number not in (a.skip or []):
                    g.update(hit[0]["id"], name=std)
                    j.sp_folder_id = None  # re-linked below under its new name
                files.ensure_job_folder(db, j)
                if j.sp_error:
                    summary["ошибка"] += 1
        extra = []
        low = {}
        for n in wanted:
            m = NUM.match(n)
            low[(m[1], m[2])] = min(low.get((m[1], m[2]), 9999), int(m[3]))
        for (yy, code), (cf, kids) in cache.items():
            for c in kids:
                m = NUM.match(c["name"].split(" ")[0]) if "folder" in c else None
                if m and c["name"].split(" ")[0] not in wanted and int(m[3]) >= low.get((yy, code), 9999):
                    extra.append([c["name"].split(" ")[0], "есть в OneDrive, нет в табеле", c["name"], ""])
        db.commit()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Папки и табель"
    ws.append(["Работа", "Состояние", "Папка в OneDrive сейчас", "Название по табелю"])
    for r in rows + extra:
        ws.append(r)
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = 60 if col[0].column_letter in "CD" else 24
    wb.save(a.out)
    print(("ПРИМЕНЕНО" if a.apply else "СВЕРКА (ничего не изменено)"), "—", a.out)
    for k, v in summary.items():
        print(f"  {k}: {v}")
    print(f"  есть в OneDrive, нет в табеле (номера не ниже первого в табеле): {len(extra)}")
    try:
        folder = g.path_folder("Launch")
        print("  в OneDrive:", g.upload(folder["id"], os.path.basename(a.out), open(a.out, "rb").read(), None, conflict="replace").get("webUrl"))
    except Exception as e:  # noqa: BLE001
        print("  не загружено в OneDrive:", e)


def cmd_clean(a):
    """Remove from OneDrive what the ERP itself wrote during the tests: files and folders created by the app's own
    identity (people's files are never touched). Folders Templates and Launch, and the containers Server 20YY, the two
    invoice registers and _Cancelled, stay. OneDrive keeps deleted items in its recycle bin for 93 days."""
    if not sharepoint.enabled():
        raise SystemExit("Нет настроек Microsoft 365 (.env)")
    g = sharepoint.graph()
    app_id = (cfg.ms_client_id or "").lower()
    who: Counter = Counter()

    def by_app(it) -> bool:
        cb = it.get("createdBy") or {}
        app = (cb.get("application") or {})
        who[("приложение: " + str(app.get("displayName") or app.get("id"))) if app else ("человек: " + str((cb.get("user") or {}).get("displayName")))] += 1
        return str(app.get("id", "")).lower() == app_id or (a.app_name and a.app_name.lower() in str(app.get("displayName", "")).lower())

    kept = []

    def walk(it, path):
        """(items to delete, whether something here has to stay)"""
        here = f"{path}/{it['name']}"
        if "folder" not in it:
            if by_app(it):
                return [(it, here)], False
            kept.append(here)
            return [], True
        dele, stay = [], False
        for c in g.children(it["id"]):
            d, st = walk(c, here)
            dele += d
            stay = stay or st
        if by_app(it) and not stay:
            return [(it, here)], False  # the whole folder goes, not its files one by one
        return dele, True

    root = g.item(cfg.ms_root)
    if not root:
        raise SystemExit(f"Папка {cfg.ms_root} не найдена")
    boxes = {"Incoming Invoice Register", "Outgoing Invoice Register", sharepoint.CANCELLED}
    todo, untouched = [], []
    jobs_ = []
    for top in g.children(root["id"]):
        n = top["name"]
        if "folder" in top and (n in boxes or re.fullmatch(r"Server 20\d\d", n)):
            for c in g.children(top["id"]):
                jobs_.append((c, f"{cfg.ms_root}/{n}"))
        else:
            untouched.append(n)
    print(f"Папок первого уровня для обхода: {len(jobs_)} (идёт обход, это занимает несколько минут)", flush=True)
    from concurrent.futures import ThreadPoolExecutor
    done = 0
    with ThreadPoolExecutor(4) as ex:
        for d, _ in ex.map(lambda t: walk(*t), jobs_):
            todo += d
            done += 1
            if done % 20 == 0 or done == len(jobs_):
                print(f"  обработано {done} из {len(jobs_)}", flush=True)
    print("Кто создал найденные элементы:", dict(who))
    print(f"К удалению (создано приложением ERP): {len(todo)}; остаётся, потому что создано людьми или лежит рядом с их файлами: {len(kept)}")
    print("Не затрагивается вообще:", ", ".join(untouched) or "—")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Удалить"
    ws.append(["Путь", "Тип", "Создано", "Размер, байт"])
    for it, path in todo:
        ws.append([path, "папка" if "folder" in it else "файл", it.get("createdDateTime"), it.get("size")])
    w2 = wb.create_sheet("Остаётся (создано людьми)")
    w2.append(["Путь"])
    for k in kept:
        w2.append([k])
    ws.column_dimensions["A"].width = 120
    wb.save(a.out)
    print("Список:", a.out)
    for it, path in todo[:25]:
        print("  ", "папка" if "folder" in it else "файл ", path)
    if not a.apply:
        print("\nСухой прогон: ничего не удалено. Проверьте список и повторите с --apply --expect", len(todo))
        return
    if a.expect != len(todo):
        raise SystemExit(f"Список изменился: сейчас {len(todo)}, вы подтвердили {a.expect}. Ничего не удалено — посмотрите список заново.")
    for it, path in todo:
        g.call("DELETE", f"/drives/{g.drive()}/items/{it['id']}")
    print(f"Удалено: {len(todo)} (в корзине OneDrive, восстановить можно 93 дня)")


def cmd_audit(a):
    """The Google workbook as it is now against what the ERP holds right now (after the managers' edits): which jobs differ
    and why the net profit differs — FX, WHT, EUR rows, edited data, jobs that are on one side only. Reads only."""
    rows = read_rows(a.nov, "nov")
    month = rows[0]["month"]
    with SessionLocal() as db:
        p = Plan(db, rows, {})
        ctx = calc.Context(db)
        actual_rates = dict(ctx.rates)
        sheet_rate = {cur: Decimal(str(cnt.most_common(1)[0][0])) for cur, cnt in p.fx_seen.items()}
        names = {i.id: i.name for i in db.scalars(select(Inspector))}

        def run(job, lines, rates):
            ctx.rates.clear()
            ctx.rates.update(actual_rates)
            for cur, r in rates.items():
                ctx.rates[(month, cur)] = Decimal(str(r))
            t = dict(base=0.0, net=0.0, cash=0.0, wht=0.0, md=0.0)
            for ln in lines:
                c = calc.compute_line(ln, job, ctx)
                t["base"] += c.get("base_inr") or 0
                t["net"] += c.get("net_inr") or 0
                t["cash"] += c.get("cash_in_inr") or 0
                t["wht"] += c.get("wht_inr") or 0
                t["md"] += c["man_days"]
            ctx.rates.clear()
            ctx.rates.update(actual_rates)
            return t

        S = {}
        for jn, j in p.jobs.items():
            ls = [l for g in j["grps"] for l in g["lines"] if l["month"] == month]
            if ls:
                fx = next((float(l["sheet"]["fx"]) for l in ls if l["sheet"]["fx"]), None)
                S[jn] = dict(client=j["client"], net=sum(float(l["sheet"]["net"]) for l in ls), income=sum(float(l["sheet"]["income"]) for l in ls),
                             amount=sum(float(l["qty"] * l["rate"] + l["ot_c"]) for l in ls), cost=sum(float(l["qty"] * l["cost"] + l["ot_i"]) for l in ls),
                             cur={l["cur"] for l in ls}, insp={l["inspector"] or "—" for l in ls}, status={l["status"] for l in ls}, fx=fx,
                             dates={d for l in ls if l["dates"] for d in parse_dates(l["dates"], month)})
        jobs = {j.job_number: j for j in db.scalars(select(Job).where(Job.deleted.is_(False)))}
        D, other_months = {}, defaultdict(list)
        for jn, job in jobs.items():
            ls = [l for l in job.lines if not l.deleted and l.month == month]
            if ls:
                D[jn] = dict(job=job, lines=ls)
            other_months[jn] = [l for l in job.lines if not l.deleted and l.month != month]
        res, changed, only_s, only_d = [], [], [], []
        tot = Counter()
        sheet_base = 0.0
        for jn, sj in sorted(S.items()):
            sheet_base += sj["amount"] * (sj["fx"] or float(sheet_rate.get(next(iter(sj["cur"])), 1)))
            if jn not in D:
                only_s.append([jn, sj["client"], sj["net"], "в ERP работы нет (или нет строк за месяц)"])
                tot["Работы, которых нет в ERP (минус их прибыль по таблице)"] -= sj["net"]
                continue
            job, ls = D[jn]["job"], D[jn]["lines"]
            curs = {x for l in ls for x in (l.currency, l.inspector_currency or l.currency)}
            row_fx = {c: (sj["fx"] if sj["fx"] else sheet_rate.get(c, 1)) for c in curs}
            n_row, n_sh, n_act = run(job, ls, row_fx), run(job, ls, sheet_rate), run(job, ls, {})
            wht = -n_row["wht"]
            other = n_row["net"] - sj["net"] - wht
            eur = n_sh["net"] - n_row["net"]
            fxd = n_act["net"] - n_sh["net"]
            dts = {d for l in ls for d in parse_dates(l.dates_text, l.month)}
            diffs = []
            amount = sum(float(Decimal(l.quantity or 0) * Decimal(l.client_rate or 0) + Decimal(l.overtime_client or 0)) for l in ls)
            cost = sum(float(Decimal(l.quantity or 0) * Decimal(l.inspector_rate or 0) + Decimal(l.overtime_inspector or 0)) for l in ls)
            if abs(amount - sj["amount"]) > 0.005:
                diffs.append(f"сумма клиенту: таблица {sj['amount']:,.2f} / ERP {amount:,.2f}")
            if abs(cost - sj["cost"]) > 0.005:
                diffs.append(f"подряд: таблица {sj['cost']:,.2f} / ERP {cost:,.2f}")
            if dts != sj["dates"]:
                diffs.append(f"даты: таблица {format_dates(sorted(sj['dates'])) or '—'} / ERP {format_dates(sorted(dts)) or '—'}")
            if {l.currency for l in ls} != sj["cur"]:
                diffs.append(f"валюта: таблица {sorted(sj['cur'])} / ERP {sorted({l.currency for l in ls})}")
            if {names.get(l.inspector_id, "—") for l in ls} != sj["insp"]:
                diffs.append(f"инспектор: таблица {sorted(sj['insp'])} / ERP {sorted({names.get(l.inspector_id, '—') for l in ls})}")
            if diffs:
                changed.append([jn, sj["client"], "; ".join(diffs), round(n_act["net"] - sj["net"], 2)])
            res.append([jn, sj["client"], round(sj["net"], 2), round(n_act["net"], 2), round(n_act["net"] - sj["net"], 2), round(other, 2), round(wht, 2),
                        round(eur, 2), round(fxd, 2), "; ".join(diffs)])
            tot["Прибыль по таблице (работы, которые есть и там и там)"] += sj["net"]
            tot["Правки данных и прочее (суммы, даты, подряд, РКО)"] += other
            tot["Удержание WHT 5% (Катар, Оман): таблица его не вычитает"] += wht
            tot["EUR-строки: в таблице стоял курс USD, в ERP курс EUR"] += eur
            tot["Разница курсов месяца (курс в ERP и курс в таблице)"] += fxd
        for jn, dj in sorted(D.items()):
            if jn not in S:
                n_act = run(dj["job"], dj["lines"], {})
                only_d.append([jn, dj["job"].client.name, round(n_act["net"], 2), "в таблице работы нет"])
                tot["Работы только в ERP (их прибыль в ERP)"] += n_act["net"]
        allD = Counter()
        for jn, dj in D.items():
            t = run(dj["job"], dj["lines"], {})
            for k, v in t.items():
                allD[k] += v
        sheet_net = sum(x["net"] for x in S.values())
        sheet_income = sum(x["income"] for x in S.values())
        usd = float(actual_rates.get((month, "USD"), 0)) or None
        dec_t = Counter()
        for jn, ls in other_months.items():
            if ls:
                ctx.rates.clear()
                ctx.rates.update(actual_rates)
                for ln in ls:
                    c = calc.compute_line(ln, jobs[jn], ctx)
                    dec_t["lines"] += 1
                    dec_t["base"] += c.get("base_inr") or 0
                    dec_t["net"] += c.get("net_inr") or 0
                    dec_t["md"] += c["man_days"]
                    dec_t[ln.month] += 1
    erp_net = allD["net"]
    wf = [["Прибыль по таблице, всего (в ₹, по курсам таблицы)", round(sheet_net, 2)]]
    keys = ["Правки данных и прочее (суммы, даты, подряд, РКО)", "Удержание WHT 5% (Катар, Оман): таблица его не вычитает",
            "EUR-строки: в таблице стоял курс USD, в ERP курс EUR", "Разница курсов месяца (курс в ERP и курс в таблице)",
            "Работы, которых нет в ERP (минус их прибыль по таблице)", "Работы только в ERP (их прибыль в ERP)"]
    for k in keys:
        wf.append([k, round(tot[k], 2)])
    wf.append(["= Прибыль в ERP за месяц (по курсам ERP)", round(erp_net, 2)])
    check = sheet_net + sum(tot[k] for k in keys)
    print(f"СВЕРКА ТАБЛИЦЫ И ERP за {month} (ничего не изменено)")
    print(f"  Таблица: выручка (база) {sheet_base:,.0f} ₹, приход на р/с {sheet_income:,.0f} ₹, чистая прибыль {sheet_net:,.0f} ₹; курсы таблицы: "
          + ", ".join(f"{c} {r}" for c, r in sheet_rate.items()))
    print(f"  ERP:     выручка (база) {allD['base']:,.0f} ₹, приход на р/с {allD['cash']:,.0f} ₹, чистая прибыль {erp_net:,.0f} ₹, дней {allD['md']:g}; курсы ERP: "
          + ", ".join(f"{c} {actual_rates.get((month, c))}" for c in sheet_rate))
    if usd:
        print(f"  В долларах по курсу ERP ({usd}): выручка ${allD['base'] / usd:,.0f}, чистая прибыль ${erp_net / usd:,.0f}")
    print("  Из чего складывается разница по чистой прибыли:")
    for k, v in wf:
        print(f"    {v:>16,.0f}  {k}")
    print(f"    (проверка суммы: {check:,.0f} против {erp_net:,.0f}: {'сходится' if abs(check - erp_net) < 1 else 'НЕ СХОДИТСЯ'})")
    if dec_t:
        months = ", ".join(f"{m}: {n}" for m, n in dec_t.items() if re.match(r"\d{4}-\d\d$", m))
        print(f"  В ERP есть строки других месяцев ({months}): выручка {dec_t['base']:,.0f} ₹, чистая {dec_t['net']:,.0f} ₹, дней {dec_t['md']:g}. "
              "В плитках дашборда с периодом «Все» они прибавляются к ноябрю.")
    print(f"  Работ только в таблице: {len(only_s)}; только в ERP: {len(only_d)}; с изменёнными данными: {len(changed)}")
    for r in only_s:
        print("   только в таблице |", *r, sep=" ")
    for r in only_d:
        print("   только в ERP     |", *r, sep=" ")
    for r in changed:
        print("   изменено         |", *r, sep=" ")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Итог"
    ws.append(["Из чего складывается разница по чистой прибыли, ₹", ""])
    for r in wf:
        ws.append(r)
    ws.append([])
    ws.append(["Таблица: выручка (база)", round(sheet_base, 2)])
    ws.append(["Таблица: приход на р/с", round(sheet_income, 2)])
    ws.append(["ERP: выручка (база)", round(allD["base"], 2)])
    ws.append(["ERP: приход на р/с", round(allD["cash"], 2)])
    w2 = wb.create_sheet("По работам")
    w2.append(["Работа", "Клиент", "Чистая таблица", "Чистая ERP", "Разница", "Правки и прочее", "WHT", "EUR-курс", "Курсы месяца", "Что изменено в данных"])
    for r in res:
        w2.append(r)
    for title, data in (("Только в таблице", only_s), ("Только в ERP", only_d), ("Изменено в данных", changed)):
        w = wb.create_sheet(title)
        w.append(["Работа", "Клиент", "Прибыль / что изменено", "Прибыль / разница"])
        for r in data:
            w.append(r)
    for sh in wb:
        for col in sh.columns:
            sh.column_dimensions[col[0].column_letter].width = min(70, max(10, max(len(str(c.value or "")) for c in col) + 2))
    wb.save(a.out)
    print("  подробно:", a.out)
    if sharepoint.enabled():
        try:
            g = sharepoint.graph()
            folder = g.path_folder("Launch")
            print("  в OneDrive:", g.upload(folder["id"], os.path.basename(a.out), open(a.out, "rb").read(), None, conflict="replace").get("webUrl"))
        except Exception as e:  # noqa: BLE001
            print("  не загружено в OneDrive:", e)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("load")
    s.add_argument("--nov")
    s.add_argument("--dec")
    s.add_argument("--decisions", default="/data/import/decisions.json")
    s.add_argument("--queue-from", nargs="*", help="книги (например декабрь), чьи номера работ очередь не должна выдавать повторно")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--out", default="/tmp/launch-report.xlsx")
    s.add_argument("--upload", action="store_true", default=True)
    s.set_defaults(fn=cmd_load)
    s = sub.add_parser("reset")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--invoice-last", type=int)
    s.add_argument("--credit-last", type=int)
    s.set_defaults(fn=cmd_reset)
    s = sub.add_parser("folders")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--rename", action="store_true")
    s.add_argument("--skip", nargs="*", help="номера работ, чьи папки при --rename оставить с прежним названием (они только привяжутся)")
    s.add_argument("--out", default="/tmp/launch-folders.xlsx")
    s.set_defaults(fn=cmd_folders)
    s = sub.add_parser("audit")
    s.add_argument("--nov", required=True)
    s.add_argument("--out", default="/tmp/audit-nov.xlsx")
    s.set_defaults(fn=cmd_audit)
    s = sub.add_parser("clean-onedrive")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--expect", type=int, help="сколько элементов вы видели в сухом прогоне; без совпадения удаление не начнётся")
    s.add_argument("--app-name", help="имя приложения ERP в Microsoft 365, если по id опознать не удалось")
    s.add_argument("--out", default="/tmp/launch-onedrive-clean.xlsx")
    s.set_defaults(fn=cmd_clean)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
