"""Analyse av forbruk: per kategori over tid, faste utgifter og abonnementer,
budsjettforslag, sparetips og varsler om at man betaler for mye.

Overføringer mellom egne kontoer er alltid holdt utenfor.
"""
from __future__ import annotations

import html
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import mean, median

from sqlalchemy import select
from sqlalchemy.orm import Session

from .categorize import KINDS, display_merchant, merchant_key
from .models import Account, Budget, Category, Transaction

OTHER = "Andre"
UNCATEGORIZED = "Ukategorisert"
MAX_SERIES = 8

# Områder appen sjekker spesielt. Kategorinavn sjekkes først, deretter mottaker.
AREAS = {
    "abonnement": {
        "label": "Abonnementer",
        "category": [r"abonnement", r"strømmetj", r"streaming", r"medlemskap", r"mobil", r"internett", r"\btv\b"],
        "merchant": [r"netflix", r"spotify", r"\bhbo", r"\bmax\b", r"viaplay", r"disney", r"tv ?2 play", r"apple\.com",
                     r"itunes", r"youtube", r"amazon prime", r"prime video", r"storytel", r"bookbeat", r"nextory",
                     r"audible", r"dropbox", r"icloud", r"microsoft", r"adobe", r"openai", r"chatgpt", r"patreon",
                     r"strava", r"\bsats\b", r"elixia", r"evo fitness", r"telia", r"telenor", r"\bice\b", r"talkmore",
                     r"onecall", r"mycall", r"chilimobil", r"altibox", r"riks ?tv", r"allente", r"canal digital",
                     r"google \*", r"google one", r"playstation", r"xbox", r"nintendo"],
    },
    "strøm": {
        "label": "Strøm",
        "category": [r"strøm(?!metj)", r"energi", r"\bkraft", r"nettleie", r"elektrisitet"],
        "merchant": [r"kraft", r"energi", r"fjordkraft", r"tibber", r"elvia", r"hafslund", r"fortum", r"\blyse\b",
                     r"norgesenergi", r"eviny", r"tensio", r"\bbkk\b", r"glitre", r"motkraft", r"nettleie", r"\bagva\b",
                     r"strøm(?!metj)"],
    },
    "forsikring": {
        "label": "Forsikring",
        "category": [r"forsikring"],
        "merchant": [r"forsikring", r"gjensidige", r"fremtind", r"\btryg\b", r"\bif skade", r"storebrand", r"frende",
                     r"codan", r"\bknif\b", r"protector", r"\bnemi\b", r"enter forsikring"],
    },
    "lån": {
        "label": "Lån og kreditt",
        "category": [r"\blån", r"kreditt", r"gjeld", r"avdrag"],
        "merchant": [r"\blån\b", r"kreditt", r"santander", r"bank norwegian", r"komplett bank", r"resurs", r"ikano",
                     r"klarna", r"\bsvea\b", r"nordax", r"instabank", r"morrow", r"re:?member", r"avdrag", r"termin"],
    },
}
STREAMING = [r"netflix", r"spotify", r"\bhbo", r"\bmax\b", r"viaplay", r"disney", r"tv ?2 play", r"youtube",
             r"amazon prime", r"prime video", r"storytel", r"bookbeat", r"nextory", r"audible", r"riks ?tv",
             r"allente", r"canal digital", r"apple\.com"]
INTEREST = re.compile(r"\b(debet)?renter?\b|forsinkelsesrente|rentekostnad", re.IGNORECASE)
FEES = re.compile(r"gebyr|årsavgift|fakturaavgift|papirfaktura|termingebyr", re.IGNORECASE)
COLLECTION = re.compile(r"inkasso|purring|lindorff|intrum|kredinor|sergel|lowell|conecto|alektum", re.IGNORECASE)


def area_of(category_name: str | None, merchant: str) -> str | None:
    name = (category_name or "").casefold()
    for key, spec in AREAS.items():
        if any(re.search(p, name) for p in spec["category"]):
            return key
    if name and not any(w in name for w in ("ukategoris", "annet", "andre", "diverse")):
        # Kategorien sier noe annet (f.eks. Dagligvarer): ikke gjett ut fra mottaker
        return None
    merchant = merchant.casefold()
    for key, spec in AREAS.items():
        if any(re.search(p, merchant) for p in spec["merchant"]):
            return key
    return None


def ym(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def month_range(month: str) -> tuple[date, date]:
    y, m = map(int, month.split("-"))
    first = date(y, m, 1)
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def months_back(last: str, n: int) -> list[str]:
    y, m = map(int, last.split("-"))
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return list(reversed(out))


def round_to(value: float, step: int | None = None, up: bool = False) -> int:
    """Runder til hele hundrelapper (tiere for små beløp)."""
    if value <= 0:
        return 0
    step = step or (10 if value < 500 else 100)
    return int((math.ceil if up else round)(value / step) * step) or step


def pretty(name: str) -> str:
    """«spotify ab» -> «Spotify AB», «netflix.com» -> «Netflix.com»."""
    words = []
    for w in (name or "").split():
        words.append(w.upper() if w in ("as", "asa", "ab", "ans", "da", "sa") else w[:1].upper() + w[1:])
    return " ".join(words)


@dataclass
class Row:
    id: int
    date: date
    amount: float
    description: str
    merchant: str
    category_id: int | None
    category: str
    kind: str          # inntekt / fast / variabel / sparing
    is_card: bool

    @property
    def is_income(self) -> bool:
        if self.category_id is None:
            return self.amount > 0
        return self.kind == "inntekt"

    @property
    def spend(self) -> float:
        """Utgift som positivt tall (refusjoner trekkes fra)."""
        return -self.amount


@dataclass
class Data:
    rows: list[Row]
    categories: dict[int, Category]
    first: date | None
    last: date | None
    last_full: str | None = None

    def expenses(self) -> list[Row]:
        return [r for r in self.rows if not r.is_income]

    def income(self) -> list[Row]:
        return [r for r in self.rows if r.is_income]


def load(session: Session) -> Data:
    categories = {c.id: c for c in session.scalars(select(Category))}
    cards = {a.id for a in session.scalars(select(Account)) if a.is_card}
    rows = []
    for tx in session.scalars(select(Transaction).where(Transaction.is_transfer.is_(False)).order_by(Transaction.date)):
        cat = categories.get(tx.category_id) if tx.category_id else None
        rows.append(Row(
            id=tx.id, date=tx.date, amount=float(tx.amount), description=tx.description,
            merchant=merchant_key(tx), category_id=cat.id if cat else None,
            category=cat.name if cat else UNCATEGORIZED, kind=cat.kind if cat else "",
            is_card=tx.account_id in cards,
        ))
    data = Data(rows, categories, rows[0].date if rows else None, rows[-1].date if rows else None)
    if data.last:
        # Siste hele måned: inneværende måned regnes som hel fra den 28.
        data.last_full = ym(data.last) if data.last.day >= 28 else ym(data.last.replace(day=1) - timedelta(days=1))
        if data.first and data.last_full < ym(data.first):
            data.last_full = ym(data.last)
    return data


def available_months(data: Data, n: int) -> list[str]:
    if not data.last_full:
        return []
    return [m for m in months_back(data.last_full, n) if m >= ym(data.first)]


def spend_by_category_month(data: Data, months: list[str]) -> dict[tuple, dict[str, float]]:
    """(kategori-id, navn) -> måned -> utgift."""
    wanted = set(months)
    out: dict[tuple, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in data.expenses():
        m = ym(r.date)
        if m in wanted:
            out[(r.category_id, r.category)][m] += r.spend
    return out


def income_by_month(data: Data, months: list[str]) -> dict[str, float]:
    wanted = set(months)
    out: dict[str, float] = defaultdict(float)
    for r in data.income():
        m = ym(r.date)
        if m in wanted:
            out[m] += r.amount
    return out


# ---------- Forbruk per kategori over tid ----------

def monthly_chart(data: Data, n: int = 12) -> dict:
    months = available_months(data, n)
    by_cat = spend_by_category_month(data, months)
    ranked = sorted(by_cat.items(), key=lambda kv: sum(kv[1].values()), reverse=True)
    ranked = [kv for kv in ranked if sum(kv[1].values()) > 0]
    shown = ranked[:MAX_SERIES] if len(ranked) <= MAX_SERIES else ranked[:MAX_SERIES - 1]
    rest = ranked[len(shown):]
    series = [
        {"id": cid if cid is not None else "ingen", "name": name,
         "values": [round(vals.get(m, 0), 2) for m in months]}
        for (cid, name), vals in shown
    ]
    if rest:
        series.append({"id": None, "name": OTHER, "other": [name for (_, name), _ in rest],
                       "values": [round(sum(v.get(m, 0) for _, v in rest), 2) for m in months]})
    income = income_by_month(data, months)
    return {"months": months, "series": series, "income": [round(income.get(m, 0), 2) for m in months]}


@dataclass
class CategoryStat:
    id: int | None
    name: str
    kind: str
    total: float
    monthly: float
    recent: float      # snitt siste 3 måneder
    earlier: float     # snitt månedene før det
    count: int
    values: list[float] = field(default_factory=list)

    @property
    def change(self) -> float | None:
        if self.earlier <= 0:
            return None
        return (self.recent - self.earlier) / self.earlier


def category_stats(data: Data, n: int = 12) -> list[CategoryStat]:
    months = available_months(data, n)
    if not months:
        return []
    by_cat = spend_by_category_month(data, months)
    counts: dict = defaultdict(int)
    wanted = set(months)
    for r in data.expenses():
        if ym(r.date) in wanted:
            counts[r.category_id] += 1
    stats = []
    for (cid, name), vals in by_cat.items():
        values = [vals.get(m, 0.0) for m in months]
        total = sum(values)
        if total <= 0:
            continue
        recent = values[-3:]
        earlier = values[:-3]
        cat = data.categories.get(cid) if cid else None
        stats.append(CategoryStat(
            id=cid, name=name, kind=cat.kind if cat else "", total=total, monthly=total / len(months),
            recent=mean(recent), earlier=mean(earlier) if earlier else 0.0, count=counts[cid], values=values,
        ))
    return sorted(stats, key=lambda s: s.total, reverse=True)


# ---------- Faste utgifter og abonnementer ----------

PERIODS = [  # (navn, dager, min, maks)
    ("måned", 30.4, 25, 36),
    ("annenhver måned", 61, 52, 70),
    ("kvartal", 91, 80, 102),
    ("halvår", 182, 165, 200),
    ("år", 365, 330, 400),
]


@dataclass
class Recurring:
    merchant: str
    name: str
    category_id: int | None
    category: str
    area: str | None
    period: str
    period_days: float
    last_date: date
    last_amount: float
    typical: float
    count: int
    active: bool
    yearly: float
    price_change: float | None = None     # andel, f.eks. 0.12 = 12 % dyrere
    previous_amount: float | None = None
    example: str = ""

    @property
    def monthly(self) -> float:
        return self.yearly / 12


def _spread(values: list[float]) -> float:
    med = median(values)
    if med <= 0:
        return 1.0
    return median([abs(v - med) for v in values]) / med


def recurring(data: Data, lookback_days: int = 550) -> list[Recurring]:
    if not data.last:
        return []
    since = data.last - timedelta(days=lookback_days)
    groups: dict[str, list[Row]] = defaultdict(list)
    for r in data.expenses():
        if r.date >= since and r.amount < 0:
            groups[r.merchant].append(r)
    found = []
    for key, rows in groups.items():
        # Flere trekk samme dag slås sammen
        by_day: dict[date, float] = defaultdict(float)
        for r in rows:
            by_day[r.date] += r.spend
        days = sorted(by_day)
        if len(days) < 2:
            continue
        gaps = [(b - a).days for a, b in zip(days, days[1:])]
        gap = median(gaps)
        period = next((p for p in PERIODS if p[2] <= gap <= p[3]), None)
        if period is None:
            continue
        name, period_days = period[0], period[1]
        if len(days) < (2 if period_days >= 180 else 3):
            continue
        regular = sum(1 for g in gaps if abs(g - period_days) <= period_days * 0.35) / len(gaps)
        if regular < 0.7:
            continue
        amounts = [by_day[d] for d in days]
        cat_row = rows[-1]
        area = area_of(cat_row.category if cat_row.category_id else None, display_merchant(key))
        stable = _spread(amounts) <= 0.2
        # Strøm og andre regninger varierer med årstiden, men er likevel faste
        if not stable and not (area in ("strøm", "lån", "forsikring") or cat_row.kind == "fast"):
            continue
        if not stable and _spread(amounts) > 0.8:
            continue
        recent = amounts[-3:]
        typical = median(recent)
        last_date = days[-1]
        active = (data.last - last_date).days <= period_days * 1.6 + 5
        if stable:
            yearly = typical * 365 / period_days
        else:
            year_amounts = [by_day[d] for d in days if d > data.last - timedelta(days=365)]
            yearly = sum(year_amounts) * 365 / max(min(365, (data.last - days[0]).days + period_days), period_days)
        rec = Recurring(
            merchant=key, name=display_merchant(key), category_id=cat_row.category_id, category=cat_row.category,
            area=area, period=name, period_days=period_days, last_date=last_date, last_amount=amounts[-1],
            typical=typical, count=len(days), active=active, yearly=yearly, example=cat_row.description,
        )
        earlier = amounts[:-1]
        if stable and len(earlier) >= 2:
            before = median(earlier[: max(1, len(earlier) - 1)])
            if before > 0 and amounts[-1] - before >= 10 and (amounts[-1] - before) / before >= 0.08:
                rec.price_change = (amounts[-1] - before) / before
                rec.previous_amount = before
        found.append(rec)
    return sorted(found, key=lambda r: (not r.active, -r.yearly))


# ---------- Budsjettforslag ----------

@dataclass
class BudgetLine:
    id: int | None
    name: str
    kind: str
    average: float
    proposal: int
    budget: float | None
    spent_now: float
    basis: str


def budget_proposal(session: Session, data: Data, n: int = 6) -> dict:
    months = available_months(data, n)
    year = available_months(data, 12)
    saved = {b.category_id: float(b.amount) for b in session.scalars(select(Budget))}
    if not months:
        return {"months": [], "lines": [], "income": 0, "current": None}
    by_cat = spend_by_category_month(data, year)
    current = ym(data.last)
    spent_now: dict = defaultdict(float)
    for r in data.expenses():
        if ym(r.date) == current:
            spent_now[r.category_id] += r.spend
    lines = []
    seen = set()
    for (cid, name), vals in by_cat.items():
        values6 = [vals.get(m, 0.0) for m in months]
        values12 = [vals.get(m, 0.0) for m in year]
        if sum(values12) <= 0:
            continue
        cat = data.categories.get(cid) if cid else None
        kind = cat.kind if cat else ""
        avg6 = mean(values6)
        if kind == "fast":
            proposal = round_to(mean(values12), up=True)
            basis = f"snitt per måned siste {len(year)} måneder, rundet opp (fordeler årlige og sesongvariable regninger)"
        elif kind == "sparing":
            proposal = round_to(avg6)
            basis = f"snitt siste {len(months)} måneder"
        else:
            proposal = round_to(min(avg6, median(values6)) * 0.95)
            basis = f"5 % under vanlig nivå (median/snitt siste {len(months)} måneder)"
        lines.append(BudgetLine(cid, name, kind, avg6, proposal, saved.get(cid) if cid else None,
                                spent_now.get(cid, 0.0), basis))
        seen.add(cid)
    # Budsjetterte kategorier uten forbruk vises også
    for cid, amount in saved.items():
        if cid not in seen and cid in data.categories:
            cat = data.categories[cid]
            lines.append(BudgetLine(cid, cat.name, cat.kind, 0.0, 0, amount, spent_now.get(cid, 0.0), "ingen utgifter"))
    order = {"fast": 0, "variabel": 1, "": 2, "sparing": 3}
    lines.sort(key=lambda line: (order.get(line.kind, 2), -line.proposal))
    income = income_by_month(data, months)
    income_avg = mean([income.get(m, 0.0) for m in months])
    total_proposal = sum(line.proposal for line in lines if line.kind != "sparing")
    saving_lines = sum(line.proposal for line in lines if line.kind == "sparing")
    return {
        "months": months,
        "lines": lines,
        "income": income_avg,
        "total_proposal": total_proposal,
        "saving_lines": saving_lines,
        "surplus": income_avg - total_proposal - saving_lines,
        "spent_avg": sum(line.average for line in lines),
        "current": current,
        "current_partial": data.last.day < 28,
        "has_budget": bool(saved),
        "total_budget": sum(saved.values()),
        "total_spent_now": sum(spent_now.values()),
    }


def save_budget(session: Session, amounts: dict[int, str]) -> None:
    for cid, raw in amounts.items():
        raw = (raw or "").replace(" ", "").replace("\u00a0", "").replace(",", ".")
        existing = session.get(Budget, cid)
        if not raw:
            if existing:
                session.delete(existing)
            continue
        try:
            value = round(float(raw), 2)
        except ValueError:
            continue
        if session.get(Category, cid) is None:
            continue
        if existing:
            existing.amount = value
        else:
            session.add(Budget(category_id=cid, amount=value))
    session.commit()


# ---------- Sparetips og varsler ----------

@dataclass
class Tip:
    level: str          # "warn" eller "info"
    area: str
    title: str
    text: str
    yearly: float | None = None
    link: str | None = None
    link_text: str | None = None
    details: list[str] = field(default_factory=list)


def nok(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def area_costs(data: Data, area: str, since: date, until: date) -> dict[str, float]:
    out: dict[str, float] = defaultdict(float)
    for r in data.expenses():
        if since <= r.date <= until and area_of(r.category if r.category_id else None, display_merchant(r.merchant)) == area:
            out[display_merchant(r.merchant)] += r.spend
    return out


def tips(data: Data, recurrings: list[Recurring], stats: list[CategoryStat]) -> list[Tip]:
    if not data.last:
        return []
    out: list[Tip] = []
    year_start = data.last - timedelta(days=365)
    prev_start = year_start - timedelta(days=365)
    covers_two_years = data.first and data.first <= prev_start + timedelta(days=30)

    # Prisøkninger på faste trekk
    for r in recurrings:
        if r.active and r.price_change:
            out.append(Tip(
                "warn", r.area or "fast", f"{pretty(r.name)} har blitt {r.price_change:.0%} dyrere",
                f"Siste trekk var {nok(r.last_amount)} kr, mot {nok(r.previous_amount)} kr før. "
                f"Det er omtrent {nok((r.last_amount - r.previous_amount) * 365 / r.period_days)} kr mer i året. "
                "Sjekk om prisen kan forhandles, eller om det finnes et billigere alternativ.",
                yearly=(r.last_amount - r.previous_amount) * 365 / r.period_days,
                link=f"/transaksjoner?q={r.name}", link_text="Se trekkene",
            ))

    # Abonnementer
    subs = [r for r in recurrings if r.active and (r.area == "abonnement" or (r.area is None and r.typical < 500
                                                                             and r.period == "måned"))]
    if subs:
        total = sum(r.yearly for r in subs)
        out.append(Tip(
            "info", "abonnement", f"{len(subs)} abonnementer og små faste trekk koster {nok(total)} kr i året",
            "Gå gjennom listen og si opp det dere ikke bruker. Mange strømmetjenester kan settes på pause "
            "og startes igjen når det kommer noe dere vil se.",
            yearly=total, link="/analyse#faste", link_text="Se listen",
            details=[f"{pretty(r.name)}: {nok(r.monthly)} kr/mnd" for r in sorted(subs, key=lambda r: -r.yearly)[:8]],
        ))
        by_cat: dict[str, list[Recurring]] = defaultdict(list)
        for r in subs:
            if r.area == "abonnement":
                by_cat[r.category].append(r)
        for cat, items in by_cat.items():
            streaming = [r for r in items if any(re.search(p, r.name) for p in STREAMING)]
            if len(streaming) >= 3:
                out.append(Tip(
                    "warn", "abonnement", f"{len(streaming)} strømme- og medietjenester samtidig",
                    "Dere betaler for " + ", ".join(pretty(r.name) for r in streaming) +
                    f" (til sammen {nok(sum(r.yearly for r in streaming))} kr i året). "
                    "Å ha én eller to om gangen og bytte ved behov sparer ofte flere tusen kroner i året.",
                    yearly=sum(r.yearly for r in sorted(streaming, key=lambda r: r.yearly)[:-2]),
                ))

    # Strøm
    power = area_costs(data, "strøm", year_start, data.last)
    if power:
        total = sum(power.values())
        text = f"Dere har betalt {nok(total)} kr for strøm og nettleie siste 12 måneder ({nok(total / 12)} kr i snitt per måned)."
        level = "info"
        if covers_two_years:
            before = sum(area_costs(data, "strøm", prev_start, year_start).values())
            if before > 0:
                change = (total - before) / before
                text += f" Det er {abs(change):.0%} {'mer' if change > 0 else 'mindre'} enn året før."
                if change > 0.15:
                    level = "warn"
        suppliers = [m for m in power if not re.search(r"nettleie|elvia|tensio|glitre|\bagva\b", m)]
        if len(suppliers) >= 2:
            text += f" Det er trekk fra {len(suppliers)} ulike strømselskaper ({', '.join(pretty(s) for s in suppliers[:4])}). Sjekk at dere ikke betaler for to avtaler."
            level = "warn"
        text += (" Spotprisavtale med lavt påslag og lavt fastbeløp er som regel billigst. "
                 "Sammenlign avtalen deres på Strømpris.no.")
        out.append(Tip(level, "strøm", "Strøm", text, link="https://www.strompris.no/",
                       link_text="Strømpris.no (Forbrukerrådet)",
                       details=[f"{pretty(m)}: {nok(v)} kr" for m, v in sorted(power.items(), key=lambda kv: -kv[1])[:6]]))

    # Forsikring
    insurance = area_costs(data, "forsikring", year_start, data.last)
    if insurance:
        total = sum(insurance.values())
        text = f"Dere har betalt {nok(total)} kr for forsikringer siste 12 måneder."
        level = "info"
        companies = list(insurance)
        if len(companies) >= 2:
            text += (f" Forsikringene er fordelt på {len(companies)} mottakere ({', '.join(pretty(c) for c in companies[:4])}). "
                     "Å samle dem hos ett selskap gir ofte samlerabatt.")
            level = "warn"
        if covers_two_years:
            before = sum(area_costs(data, "forsikring", prev_start, year_start).values())
            if before > 0 and (total - before) / before > 0.1:
                text += f" Det er {(total - before) / before:.0%} mer enn året før."
                level = "warn"
        text += " Be om tilbud fra et par andre selskaper hvert år, og sjekk at dere ikke er dobbelt forsikret."
        out.append(Tip(level, "forsikring", "Forsikring", text, link="https://www.finansportalen.no/forsikring/",
                       link_text="Finansportalen.no",
                       details=[f"{pretty(m)}: {nok(v)} kr" for m, v in sorted(insurance.items(), key=lambda kv: -kv[1])[:6]]))

    # Lån, kreditt, renter og gebyrer
    interest = card_interest = fees = collection = 0.0
    fee_rows: dict[str, float] = defaultdict(float)
    for r in data.expenses():
        if r.date < year_start or r.amount >= 0:
            continue
        if COLLECTION.search(r.description):
            collection += r.spend
            fee_rows[r.description.strip()] += r.spend
        elif FEES.search(r.description):
            fees += r.spend
            fee_rows[r.description.strip()] += r.spend
        elif INTEREST.search(r.description):
            if r.is_card:
                card_interest += r.spend
            else:
                interest += r.spend
    loans = area_costs(data, "lån", year_start, data.last)
    if card_interest > 0:
        out.append(Tip(
            "warn", "lån", f"Renter på kredittkort: {nok(card_interest)} kr siste 12 måneder",
            "Kredittkortrente er blant den dyreste gjelden som finnes (ofte over 20 % effektiv rente). "
            "Betal hele saldoen hver måned, eller flytt gjelden til et billigere lån.",
            yearly=card_interest, link="/transaksjoner?q=renter", link_text="Se rentene",
        ))
    if collection > 0:
        out.append(Tip(
            "warn", "gebyr", f"Purringer og inkasso: {nok(collection)} kr siste 12 måneder",
            "Purre- og inkassogebyrer er rene ekstrakostnader. Bruk AvtaleGiro eller eFaktura med automatisk betaling.",
            yearly=collection,
        ))
    if fees > 0:
        out.append(Tip(
            "info" if fees < 1000 else "warn", "gebyr", f"Gebyrer: {nok(fees)} kr siste 12 måneder",
            "Mange gebyrer kan unngås, for eksempel papirfaktura, termingebyr og årsavgift på kort dere ikke bruker.",
            yearly=fees, details=[f"{d}: {nok(v)} kr" for d, v in sorted(fee_rows.items(), key=lambda kv: -kv[1])[:6]],
        ))
    if loans or interest > 0:
        total = sum(loans.values())
        text = ""
        if total:
            text += f"Dere har betalt {nok(total)} kr til lån og kreditt siste 12 måneder. "
        if interest > 0:
            text += f"Renter belastet kontoene: {nok(interest)} kr. "
        text += ("Sammenlign renten på boliglånet og andre lån med andre banker. Selv 0,3 prosentpoeng lavere rente "
                 "på et boliglån på 3 millioner er omtrent 9 000 kr i året. Har dere forbrukslån eller "
                 "delbetaling, er det lurt å betale ned disse først.")
        out.append(Tip("info", "lån", "Lån og kreditt", text, link="https://www.finansportalen.no/bank/boliglan/",
                       link_text="Sammenlign boliglån",
                       details=[f"{pretty(m)}: {nok(v)} kr" for m, v in sorted(loans.items(), key=lambda kv: -kv[1])[:6]]))

    # Kategorier som har økt
    for s in stats:
        change = s.change
        if s.id is None or change is None or s.kind == "sparing":
            continue
        if change > 0.25 and s.recent - s.earlier > 500:
            out.append(Tip(
                "warn", "økning", f"{s.name} har økt med {change:.0%}",
                f"Siste 3 måneder har dere brukt {nok(s.recent)} kr i snitt per måned på {s.name.lower()}, "
                f"mot {nok(s.earlier)} kr før. Det tilsvarer {nok((s.recent - s.earlier) * 12)} kr i året.",
                yearly=(s.recent - s.earlier) * 12, link=f"/transaksjoner?kategori={s.id}&overforinger=skjul",
                link_text="Se transaksjonene",
            ))

    # Bruker mer enn man tjener
    months = available_months(data, 6)
    if months:
        inc = income_by_month(data, months)
        spend = spend_by_category_month(data, months)
        total_in = sum(inc.values())
        total_out = sum(sum(v.values()) for v in spend.values())
        if total_in > 0 and total_out > total_in:
            out.append(Tip(
                "warn", "balanse", "Dere bruker mer enn dere tjener",
                f"Siste {len(months)} måneder har utgiftene vært {nok((total_out - total_in) / len(months))} kr "
                "høyere enn inntektene per måned. Se budsjettforslaget for hvor det er lettest å kutte.",
                link="/budsjett", link_text="Til budsjettet",
            ))

    order = {"warn": 0, "info": 1}
    return sorted(out, key=lambda t: (order.get(t.level, 2), -(t.yearly or 0)))


# ---------- AI-analyse ----------

def ai_prompt(data: Data, stats: list[CategoryStat], recurrings: list[Recurring], tip_list: list[Tip],
              budget: dict) -> str:
    months = available_months(data, 12)
    lines = [f"Periode: {months[0]} til {months[-1]} ({len(months)} hele måneder)." if months else ""]
    lines.append(f"Snitt inntekt per måned (siste 6 mnd): {nok(budget.get('income', 0))} kr.")
    lines.append("\nForbruk per kategori (snitt per måned siste 12 mnd, snitt siste 3 mnd, type):")
    for s in stats[:30]:
        lines.append(f"- {s.name}: {nok(s.monthly)} kr/mnd (siste 3 mnd {nok(s.recent)}), {KINDS.get(s.kind, 'ukjent')}")
    lines.append("\nFaste trekk og abonnementer (aktive):")
    for r in [r for r in recurrings if r.active][:40]:
        lines.append(f"- {r.name} ({r.category}): {nok(r.typical)} kr per {r.period}, ca. {nok(r.yearly)} kr/år"
                     + (f", {r.price_change:.0%} dyrere enn før" if r.price_change else ""))
    lines.append("\nFunn appen allerede har gjort:")
    for t in tip_list[:15]:
        lines.append(f"- {t.title}")
    return (
        "Her er et sammendrag av økonomien til en norsk husstand, laget fra bankutskrifter. "
        "Overføringer mellom egne kontoer er holdt utenfor.\n\n" + "\n".join(lines) + "\n\n"
        "Gi en kort og konkret vurdering på norsk:\n"
        "1. Betaler husstanden mer enn vanlig i Norge for strøm, forsikring, abonnementer, mobil/internett, "
        "bil og lån/kreditt? Sammenlign med typiske nivåer for en norsk husstand, og si tydelig at det er anslag.\n"
        "2. De 5 viktigste sparetipsene, med anslått besparelse i kroner per år.\n"
        "3. En kort kommentar til budsjettet og hvor mye det er realistisk å spare per måned.\n"
        "Bruk korte avsnitt, overskrifter som starter med ## og punktlister som starter med -. "
        "Ikke finn på tall som ikke står i sammendraget, og skriv anslag som anslag."
    )


def simple_markdown(text: str) -> str:
    """Gjør enkel markdown (overskrifter, punktlister, fet skrift) om til trygg HTML."""
    out, in_list = [], False
    for raw in (text or "").splitlines():
        line = html.escape(raw.strip())
        line = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
        is_item = re.match(r"^([-*•]|\d+[.)])\s+", line)
        if is_item and not in_list:
            out.append("<ul>")
            in_list = True
        elif not is_item and in_list:
            out.append("</ul>")
            in_list = False
        if not line:
            continue
        if line.startswith("#"):
            out.append(f"<h3>{line.lstrip('#').strip()}</h3>")
        elif is_item:
            out.append(f"<li>{line[is_item.end():]}</li>")
        else:
            out.append(f"<p>{line}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)
