"""AI-kategorisering av transaksjoner.

Transaksjonene grupperes på mottaker (normalisert omtale og retning inn/ut).
Hver mottaker vurderes av AI-en én gang, og svaret lagres som en CategoryRule.
Nye transaksjoner fra samme mottaker får kategori fra regelen uten å spørre AI-en.

AI-en lager kategoriene selv. Brukeren kan rette kategorien til en mottaker eller
én enkelt transaksjon, og slike rettelser overskrives aldri av AI-en.
"""
from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .ai import AIError, AIProvider
from .models import Budget, Category, CategoryRule, Transaction

log = logging.getLogger("myfinance.ai")

KINDS = {
    "inntekt": "Inntekt",
    "fast": "Fast utgift",
    "variabel": "Variabel utgift",
    "sparing": "Sparing",
}
BATCH_SIZE = 20

# Brede kategorier AI-en skal bruke. Mange poster samles under hver, slik at budsjettet
# blir oversiktlig. Strøm, forsikring, lån og abonnementer er egne fordi appen sjekker
# om man betaler for mye på disse områdene.
STANDARD_CATEGORIES: dict[str, tuple[str, str]] = {
    "Dagligvarer": ("variabel", "matbutikker som Rema, Kiwi, Coop, Meny, Bunnpris"),
    "Restaurant og takeaway": ("variabel", "restaurant, kafé, gatekjøkken, Foodora, Wolt, bar"),
    "Butikk og netthandel": ("variabel", "varehus, elektronikk, interiør, nettbutikker, Clas Ohlson, Jula, Amazon"),
    "Klær og sko": ("variabel", "klesbutikker, sko, sport og mote"),
    "Transport": ("variabel", "kollektiv, taxi, bompenger, parkering, ferje"),
    "Bil": ("variabel", "drivstoff, lading, verksted, dekk, bilvask"),
    "Bolig": ("fast", "husleie, felleskostnader, kommunale avgifter, vedlikehold, byggevarer"),
    "Strøm": ("fast", "strømselskap og nettleie"),
    "Forsikring": ("fast", "alle forsikringer"),
    "Lån og kreditt": ("fast", "boliglån, billån, forbrukslån, kredittkort, renter"),
    "Abonnementer": ("fast", "strømmetjenester, apper, aviser, treningssenter, medlemskap"),
    "Mobil og internett": ("fast", "mobilabonnement, bredbånd, TV-pakke"),
    "Helse": ("variabel", "apotek, lege, tannlege, optiker, frisør og velvære"),
    "Barn": ("variabel", "barnehage, SFO, aktiviteter og utstyr til barn"),
    "Fritid og hobby": ("variabel", "kino, konserter, sport, hobby, bøker, spill"),
    "Reise": ("variabel", "fly, hotell, ferie, valuta"),
    "Gaver og veldedighet": ("variabel", "gaver, innsamlinger, Vipps-gaver"),
    "Gebyrer": ("variabel", "bankgebyr, purring, fakturagebyr"),
    "Annet": ("variabel", "det som ikke passer noe annet sted"),
    "Lønn": ("inntekt", "lønn og feriepenger"),
    "Andre inntekter": ("inntekt", "NAV, refusjoner, salg, Vipps fra andre, renteinntekter"),
    "Sparing": ("sparing", "fond, aksjer, sparekonto i andre banker"),
}

# Ord og mønstre i Sparebank 1-omtaler som ikke sier noe om mottakeren
_NOISE = [
    r"\*\d{3,}",                          # kortnummer *1234
    r"\b\d{1,2}\.\d{1,2}(\.\d{2,4})?\b",  # datoer 15.11 / 15.11.2026
    r"\b(nok|eur|usd|sek|dkk|gbp)\s*[\d.,]+",
    r"\bkurs:?\s*[\d.,]+",
    r"\bbetal\.?\s*dato:?.*$",
    r"\b(ref|kid|faktura)\.?\s*(nr\.?)?:?\s*\d+",
    r"\d{5,}",                            # lange nummer (referanser, kontonummer)
]
_PREFIXES = (
    "visa vare", "visa varekjøp", "varekjøp", "visa", "kortkjøp", "nettgiro til:", "nettgiro til",
    "nettgiro fra:", "nettgiro fra", "nettgiro", "avtalegiro til:", "avtalegiro", "efaktura til:", "efaktura",
    "giro", "betaling", "straksbetaling", "overføring til:", "overføring fra:", "til:", "fra:",
)


def merchant_name(description: str) -> str:
    """Mottakeren i en omtale, uten kortnummer, datoer, valuta og referanser."""
    text = " ".join((description or "").split()).casefold()
    for pattern in _NOISE:
        text = re.sub(pattern, " ", text)
    text = " ".join(text.replace(":", ": ").split())
    changed = True
    while changed:
        changed = False
        for prefix in _PREFIXES:
            if text.startswith(prefix + " ") or text == prefix:
                text = text[len(prefix):].strip(" :-")
                changed = True
    text = re.sub(r"[^\wæøå&+\-. ]", " ", text)
    text = " ".join(text.split())[:60]
    return text or " ".join((description or "").split()).casefold()[:60] or "ukjent"


def merchant_key(tx: Transaction) -> str:
    direction = "inn" if tx.amount > 0 else "ut"
    return f"{direction}:{merchant_name(tx.description)}"


def display_merchant(key: str) -> str:
    return key.split(":", 1)[1] if ":" in key else key


# ---------- Regler ----------

def apply_rules(session: Session) -> int:
    """Gir kategori til alle transaksjoner som har en mottakerregel. Returnerer antall endret.

    Transaksjoner brukeren har rettet enkeltvis (category_source="manual") røres ikke.
    Overføringer mellom egne kontoer får ingen kategori.
    """
    rules = {r.merchant: r for r in session.scalars(select(CategoryRule))}
    changed = 0
    for tx in session.scalars(select(Transaction)):
        if tx.category_source == "manual":
            continue
        if tx.is_transfer:
            new_id, new_source = None, None
        else:
            rule = rules.get(merchant_key(tx))
            new_id = rule.category_id if rule else None
            new_source = (("ai" if rule.source == "ai" else "regel") if rule else None)
        if tx.category_id != new_id or tx.category_source != new_source:
            tx.category_id, tx.category_source = new_id, new_source
            changed += 1
    session.commit()
    return changed


def get_or_create_category(session: Session, name: str, kind: str | None = None, created_by: str = "ai") -> Category:
    name = " ".join(name.split())[:100].strip(" .")
    if not name:
        raise ValueError("Kategorien må ha et navn.")
    name = name[0].upper() + name[1:]
    existing = next(
        (c for c in session.scalars(select(Category)) if c.name.casefold() == name.casefold()), None
    )
    if existing:
        return existing
    cat = Category(name=name, kind=kind if kind in KINDS else "variabel", created_by=created_by)
    session.add(cat)
    session.flush()
    return cat


def set_rule(session: Session, key: str, category: Category, source: str) -> None:
    rule = session.get(CategoryRule, key)
    manual = source == "manual"
    if rule is None:
        session.add(CategoryRule(merchant=key, category_id=category.id, source=source, checked=manual))
    elif manual or rule.source != "manual":
        rule.category_id, rule.source = category.id, source
        # Ny kategori fra AI-en må kontrolleres på nytt. Brukerens valg regnes som kontrollert.
        rule.checked, rule.uncertain, rule.note = manual, False, None


def set_transaction_category(session: Session, tx: Transaction, category: Category | None, scope: str = "alle") -> int:
    """Brukeren retter kategori. scope="alle" gjelder alle poster fra samme mottaker,
    "en" bare denne transaksjonen. Returnerer antall transaksjoner som fikk ny kategori."""
    if scope == "en":
        tx.category_id = category.id if category else None
        tx.category_source = "manual"
        session.commit()
        return 1
    key = merchant_key(tx)
    if category is None:
        rule = session.get(CategoryRule, key)
        if rule:
            session.delete(rule)
    else:
        set_rule(session, key, category, "manual")
    # En samlet retting overstyrer også tidligere enkeltrettinger for samme mottaker
    tx.category_source = None
    session.flush()
    before = {t.id: t.category_id for t in session.scalars(select(Transaction))}
    apply_rules(session)
    after = {t.id: t.category_id for t in session.scalars(select(Transaction))}
    return sum(1 for i in after if after[i] != before.get(i)) or 1


def delete_category(session: Session, category_id: int) -> None:
    cat = session.get(Category, category_id)
    if cat is None:
        raise ValueError("Fant ikke kategorien.")
    session.execute(update(Transaction).where(Transaction.category_id == category_id)
                    .values(category_id=None, category_source=None))
    for rule in session.scalars(select(CategoryRule).where(CategoryRule.category_id == category_id)):
        session.delete(rule)
    budget = session.get(Budget, category_id)
    if budget:
        session.delete(budget)
    session.execute(update(Category).where(Category.parent_id == category_id).values(parent_id=None))
    session.delete(cat)
    session.commit()


def rename_category(session: Session, category_id: int, name: str, kind: str | None = None) -> str:
    """Endrer navn og type. Får kategorien navnet til en annen kategori, slås de sammen."""
    cat = session.get(Category, category_id)
    if cat is None:
        raise ValueError("Fant ikke kategorien.")
    name = " ".join(name.split())[:100]
    if not name:
        raise ValueError("Kategorien må ha et navn.")
    other = next((c for c in session.scalars(select(Category))
                  if c.id != cat.id and c.name.casefold() == name.casefold()), None)
    if other:
        session.execute(update(Transaction).where(Transaction.category_id == cat.id).values(category_id=other.id))
        session.execute(update(CategoryRule).where(CategoryRule.category_id == cat.id).values(category_id=other.id))
        budget = session.get(Budget, cat.id)
        if budget:
            if session.get(Budget, other.id) is None:
                session.add(Budget(category_id=other.id, amount=budget.amount))
            session.delete(budget)
        session.flush()
        session.delete(cat)
        session.commit()
        return f"«{cat.name}» er slått sammen med «{other.name}»."
    cat.name = name
    if kind in KINDS:
        cat.kind = kind
    cat.created_by = "manual"
    session.commit()
    return "Kategorien er lagret."


def reset_ai(session: Session) -> int:
    """Fjerner alle kategorier satt av AI-en (rettinger gjort av brukeren beholdes)."""
    rules = list(session.scalars(select(CategoryRule).where(CategoryRule.source == "ai")))
    for rule in rules:
        session.delete(rule)
    session.flush()
    apply_rules(session)
    # Kategorier som ikke lenger brukes, og som AI-en har laget, fjernes
    used = {r.category_id for r in session.scalars(select(CategoryRule))}
    used |= {t.category_id for t in session.scalars(select(Transaction).where(Transaction.category_id.is_not(None)))}
    used |= {b.category_id for b in session.scalars(select(Budget))}
    for cat in session.scalars(select(Category).where(Category.created_by == "ai")):
        if cat.id not in used:
            session.delete(cat)
    session.commit()
    return len(rules)


# ---------- AI ----------

@dataclass
class Merchant:
    key: str
    examples: list[str] = field(default_factory=list)
    count: int = 0
    total: Decimal = Decimal(0)

    @property
    def typical(self) -> Decimal:
        return (self.total / self.count).quantize(Decimal(1)) if self.count else Decimal(0)


def pending_merchants(session: Session) -> list[Merchant]:
    """Mottakere uten regel, største beløp først."""
    rules = {r.merchant for r in session.scalars(select(CategoryRule))}
    merchants: dict[str, Merchant] = {}
    q = select(Transaction).where(Transaction.is_transfer.is_(False), Transaction.category_source.is_distinct_from("manual"))
    for tx in session.scalars(q):
        key = merchant_key(tx)
        if key in rules:
            continue
        m = merchants.setdefault(key, Merchant(key))
        m.count += 1
        m.total += tx.amount
        text = " ".join(tx.description.split())
        if len(m.examples) < 2 and text not in m.examples:
            m.examples.append(text)
    return sorted(merchants.values(), key=lambda m: abs(m.total), reverse=True)


SYSTEM_PROMPT = (
    "Du er en norsk privatøkonomi-assistent som sorterer banktransaksjoner i kategorier. "
    "Du svarer alltid bare med gyldig JSON, uten forklaring."
)


def build_prompt(categories: list[Category], batch: list[Merchant]) -> str:
    existing = [{"navn": c.name, "type": c.kind} for c in categories]
    lines = []
    for i, m in enumerate(batch, 1):
        direction = "inn" if m.key.startswith("inn:") else "ut"
        lines.append(
            f'{i}. mottaker "{display_merchant(m.key)}" | retning: {direction} | {m.count} poster | '
            f"typisk {m.typical} kr | eksempel: " + " / ".join(f'"{e}"' for e in m.examples)
        )
    standard = "\n".join(f"- {name} ({kind}): {hint}" for name, (kind, hint) in STANDARD_CATEGORIES.items())
    own = [c for c in categories if c.created_by == "manual" and c.name not in STANDARD_CATEGORIES]
    own_text = "\n".join(f"- {c.name} ({c.kind})" for c in own) or "ingen"
    return f"""Sorter mottakerne under i kategorier for et husholdningsbudsjett i Norge.

Kategoriene skal være brede, slik at mange poster samles i hver kategori. Bruk disse:
{standard}

Kategorier brukeren har laget selv (bruk dem når de passer):
{own_text}

Regler:
- Bruk alltid en av kategoriene over, med nøyaktig samme navn. Lag aldri en kategori som er
  oppkalt etter en butikk, et firma eller en person, og aldri smale kategorier som «Kaffe» eller «Pizza».
- Bare hvis en bred gruppe virkelig mangler (for eksempel «Dyr»), kan du lage én ny bred kategori.
  Er du i tvil, bruk «Annet».
- Penger inn er nesten alltid «Lønn» eller «Andre inntekter».
- type er én av: "inntekt", "fast", "variabel" eller "sparing".

Mottakere:
{chr(10).join(lines)}

Svar med JSON på formen:
{{"kategorier": [{{"navn": "Dagligvarer", "type": "variabel"}}], "mottakere": {{"1": "Dagligvarer", "2": "Restaurant og takeaway"}}}}
der "kategorier" lister kategoriene du bruker, og "mottakere" gir kategorien til hver mottaker etter nummer."""


def parse_json(text: str) -> dict:
    """Henter ut JSON-objektet fra et svar, også om modellen har lagt tekst eller ``` rundt."""
    raw = text or ""
    # Modeller som «tenker høyt» (f.eks. qwen3, deepseek-r1) legger tankene i <think>
    text = re.sub(r"<think>.*?(</think>|$)", "", raw, flags=re.S | re.I).strip()
    snippet = " ".join(raw.split())[:200] or "(tomt svar)"
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise AIError(f"AI-svaret var ikke JSON. Svaret begynte slik: {snippet}")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise AIError(f"AI-svaret var ikke gyldig JSON ({exc}). Svaret begynte slik: {snippet}") from exc
    if not isinstance(data, dict):
        raise AIError("AI-svaret var ikke et JSON-objekt.")
    return data


def categorize_batch(session: Session, provider: AIProvider, batch: list[Merchant]) -> int:
    """Spør AI-en om én bunke mottakere og lagrer reglene. Returnerer antall mottakere med kategori."""
    categories = list(session.scalars(select(Category).order_by(Category.name)))
    prompt = build_prompt(categories, batch)
    try:
        answer = provider.complete(prompt, system=SYSTEM_PROMPT, json=True)
    except AIError as exc:
        # Noen modeller støtter ikke JSON-modus. Prøv da én gang uten.
        if "HTTP 400" not in str(exc):
            raise
        log.warning("JSON-modus avvist (%s), prøver uten", exc)
        answer = provider.complete(prompt, system=SYSTEM_PROMPT)
    data = parse_json(answer)
    kinds = {}
    for c in data.get("kategorier") or []:
        if isinstance(c, dict) and isinstance(c.get("navn"), str):
            kinds[c["navn"].strip().casefold()] = str(c.get("type") or "").strip().lower()
    mapping = data.get("mottakere") or {}
    if isinstance(mapping, list):  # noen modeller svarer med liste i samme rekkefølge
        mapping = {str(i): v for i, v in enumerate(mapping, 1)}
    done = 0
    for i, merchant in enumerate(batch, 1):
        name = mapping.get(str(i)) if isinstance(mapping, dict) else None
        if isinstance(name, dict):
            name = name.get("kategori") or name.get("navn")
        if not isinstance(name, str) or not name.strip():
            continue
        std = next((v for k, v in STANDARD_CATEGORIES.items() if k.casefold() == name.strip().casefold()), None)
        kind = std[0] if std else kinds.get(name.strip().casefold())
        if kind not in KINDS:
            kind = "inntekt" if merchant.key.startswith("inn:") else "variabel"
        try:
            category = get_or_create_category(session, name, kind)
        except ValueError:
            continue
        set_rule(session, merchant.key, category, "ai")
        done += 1
    session.commit()
    return done


Progress = Callable[[int, int, str], None]


def categorize_all(session: Session, provider: AIProvider, progress: Progress | None = None,
                   batch_size: int = BATCH_SIZE) -> dict:
    """Kategoriserer alle mottakere uten regel. Fortsetter med neste bunke om én feiler."""
    apply_rules(session)
    merchants = pending_merchants(session)
    total = len(merchants)
    done, failed, errors = 0, 0, []
    queue = [merchants[i:i + batch_size] for i in range(0, total, batch_size)]
    handled = 0
    # Feil som ikke blir bedre av å prøve igjen
    fatal = ("kontakt", "API-nøkkel", "Ingen modell", "HTTP 400", "HTTP 401", "HTTP 403", "HTTP 404", "HTTP 429")
    while queue:
        batch = queue.pop(0)
        if progress:
            progress(handled, total, f"Spør AI-en om mottaker {handled + 1}–{handled + len(batch)} av {total}")
        try:
            done += categorize_batch(session, provider, batch)
            handled += len(batch)
        except AIError as exc:
            session.rollback()
            msg = str(exc)
            log.warning("AI-kategorisering feilet for %d mottakere: %s", len(batch), msg)
            too_slow = "tidsavbrudd" in msg and len(batch) <= 5
            if too_slow or any(word in msg for word in fatal):
                errors.append(msg)
                failed += len(batch) + sum(len(b) for b in queue)
                break
            if len(batch) > 4:
                # For lange svar, tidsavbrudd eller rotete JSON: prøv igjen med mindre bunker
                half = len(batch) // 2
                queue[:0] = [batch[:half], batch[half:]]
                if progress:
                    progress(handled, total, "Svaret feilet, prøver igjen med færre mottakere om gangen")
                continue
            errors.append(msg)
            failed += len(batch)
            handled += len(batch)
            if not done and len(errors) >= 3:
                failed += sum(len(b) for b in queue)
                break
        apply_rules(session)
    if progress:
        progress(total, total, "Ferdig")
    if errors:
        log.warning("AI-kategorisering: %d av %d mottakere fikk kategori. Feil: %s", done, total, errors[0])
    return {"merchants": total, "done": done, "failed": failed, "errors": list(dict.fromkeys(errors))[:3]}


def summary(session: Session) -> dict:
    total = 0
    categorized = 0
    for tx in session.scalars(select(Transaction).where(Transaction.is_transfer.is_(False))):
        total += 1
        categorized += tx.category_id is not None
    return {"total": total, "categorized": categorized, "pending": total - categorized}


def category_usage(session: Session) -> dict[int, dict]:
    usage: dict[int, dict] = defaultdict(lambda: {"count": 0, "sum": Decimal(0), "merchants": 0})
    for tx in session.scalars(select(Transaction).where(Transaction.category_id.is_not(None),
                                                       Transaction.is_transfer.is_(False))):
        usage[tx.category_id]["count"] += 1
        usage[tx.category_id]["sum"] += tx.amount
    for rule in session.scalars(select(CategoryRule)):
        usage[rule.category_id]["merchants"] += 1
    return usage
