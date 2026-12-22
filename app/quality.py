"""Kvalitetssikring av AI-kategoriene.

1. Kontroll: AI-en ser på hver mottaker den har kategorisert på nytt, sammen med hele
   kategorilisten, og retter det som er feil. Er den usikker, flagges mottakeren slik at
   brukeren kan se på den under Kategorier.
2. Opprydding: overlappende kategorier laget av AI-en (f.eks. «Mat» og «Dagligvarer»)
   slås sammen, og feil type (fast/variabel/…) rettes.

Det brukeren har rettet selv, røres aldri.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from .ai import AIError, AIProvider
from .categorize import (
    KINDS,
    STANDARD_CATEGORIES,
    SYSTEM_PROMPT,
    Merchant,
    apply_rules,
    display_merchant,
    get_or_create_category,
    merchant_key,
    parse_json,
    rename_category,
)
from .models import AppSetting, Category, CategoryRule, Transaction

log = logging.getLogger("myfinance.ai")
BATCH_SIZE = 15


def _merchant_info(session: Session) -> dict[str, Merchant]:
    info: dict[str, Merchant] = {}
    for tx in session.scalars(select(Transaction).where(Transaction.is_transfer.is_(False))):
        key = merchant_key(tx)
        m = info.setdefault(key, Merchant(key))
        m.count += 1
        m.total += tx.amount
        text = " ".join(tx.description.split())
        if len(m.examples) < 2 and text not in m.examples:
            m.examples.append(text)
    return info


def unchecked_rules(session: Session) -> list[CategoryRule]:
    return list(session.scalars(
        select(CategoryRule).where(CategoryRule.source == "ai", CategoryRule.checked.is_(False))
    ))


def review_prompt(categories: list[Category], items: list[tuple[CategoryRule, Merchant]]) -> str:
    existing = [{"navn": c.name, "type": c.kind} for c in categories]
    lines = []
    for i, (rule, m) in enumerate(items, 1):
        direction = "inn" if rule.merchant.startswith("inn:") else "ut"
        lines.append(
            f'{i}. mottaker "{display_merchant(rule.merchant)}" | retning: {direction} | {m.count} poster | '
            f"typisk {m.typical} kr | eksempel: " + " / ".join(f'"{e}"' for e in m.examples)
            + f" | kategori nå: {rule.category.name}"
        )
    return f"""Kvalitetssikre kategoriene i et norsk husholdningsbudsjett. Vær nøyaktig: ett feil
valg gjør at budsjettet og sparetipsene blir feil.

Kategoriene som finnes:
{json.dumps(existing, ensure_ascii=False)}

For hver mottaker under: er kategorien riktig? Tenk på hva slags virksomhet mottakeren er
(dagligvarekjede, strømselskap, forsikringsselskap, bank/lån, strømmetjeneste, bensinstasjon osv.).
Foretrekk en eksisterende kategori. Foreslå en ny kategori bare hvis ingen passer.
Er du ikke sikker på hva mottakeren er (f.eks. et personnavn eller en uklar forkortelse), sett "sikker": false.

Mottakere:
{chr(10).join(lines)}

Svar med JSON på formen:
{{"mottakere": {{"1": {{"riktig": true, "sikker": true}},
                "2": {{"riktig": false, "kategori": "Strøm", "type": "fast", "sikker": true, "grunn": "Fjordkraft er et strømselskap"}}}}}}
"type" trengs bare når du foreslår en kategori som ikke finnes ("inntekt", "fast", "variabel" eller "sparing")."""


def _bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "ja", "yes", "1")
    return default


def review_batch(session: Session, provider: AIProvider, items: list[tuple[CategoryRule, Merchant]]) -> dict:
    categories = list(session.scalars(select(Category).order_by(Category.name)))
    answer = provider.complete(review_prompt(categories, items), system=SYSTEM_PROMPT, json=True)
    data = parse_json(answer)
    verdicts = data.get("mottakere") or {}
    if isinstance(verdicts, list):
        verdicts = {str(i): v for i, v in enumerate(verdicts, 1)}
    stats = {"checked": 0, "changed": 0, "uncertain": 0}
    for i, (rule, merchant) in enumerate(items, 1):
        v = verdicts.get(str(i)) if isinstance(verdicts, dict) else None
        if not isinstance(v, dict):
            continue
        correct = _bool(v.get("riktig"), True)
        sure = _bool(v.get("sikker"), True)
        suggestion = v.get("kategori") if isinstance(v.get("kategori"), str) else None
        reason = str(v.get("grunn") or "").strip()[:200]
        if suggestion and suggestion.strip().casefold() == rule.category.name.casefold():
            correct = True
        rule.checked = True
        rule.uncertain, rule.note = False, None
        old_name = rule.category.name
        if correct and sure:
            pass
        elif not correct and suggestion and sure:
            kind = str(v.get("type") or "").strip().lower()
            if kind not in KINDS:
                if rule.merchant.startswith("inn:"):
                    kind = "inntekt"
                else:
                    from .analysis import area_of

                    kind = "fast" if area_of(suggestion, "") else "variabel"
            try:
                category = get_or_create_category(session, suggestion, kind)
            except ValueError:
                continue
            log.info("Kvalitetssikring: %s %s -> %s (%s)", rule.merchant, old_name, category.name, reason)
            rule.category = category
            rule.note = f"Rettet fra «{old_name}»" + (f": {reason}" if reason else "")
            stats["changed"] += 1
        else:
            rule.uncertain = True
            if suggestion and not correct:
                rule.note = f"AI-en foreslår «{suggestion.strip()[:60]}»" + (f": {reason}" if reason else "")
            else:
                rule.note = reason or "AI-en er usikker på hva denne mottakeren er."
            stats["uncertain"] += 1
        stats["checked"] += 1
    session.commit()
    return stats


def consolidate_prompt(session: Session) -> str | None:
    cats = list(session.scalars(select(Category).order_by(Category.name)))
    if len(cats) < 2:
        return None
    merchants: dict[int, list[str]] = defaultdict(list)
    for rule in session.scalars(select(CategoryRule)):
        merchants[rule.category_id].append(display_merchant(rule.merchant))
    rows = [
        {"navn": c.name, "type": c.kind, "laget_av": "bruker" if c.created_by == "manual" else "ai",
         "mottakere": len(merchants[c.id]), "eksempler": merchants[c.id][:4]}
        for c in cats
    ]
    return f"""Her er kategoriene i et norsk husholdningsbudsjett, med eksempler på mottakere:
{json.dumps(rows, ensure_ascii=False, indent=1)}

Rydd i kategoriene:
- Finn kategorier som overlapper eller betyr det samme (f.eks. «Mat» og «Dagligvarer», «Strømmetjenester»
  og «Abonnementer»), og slå sammen den minst brukte inn i den andre. Ikke slå sammen kategorier som er
  nyttige å skille i et budsjett (f.eks. Strøm og Forsikring). Brukeren vil ha brede kategorier
  som samler mange poster, så smale kategorier skal inn i en bred.
- Kategorier laget av "bruker" skal aldri slås inn i andre, men andre kan slås inn i dem.
- Sjekk at typen stemmer: "inntekt", "fast" (faste regninger, abonnement, lån, forsikring, strøm),
  "variabel" (mat, shopping, fritid) eller "sparing".
Gjør bare endringer du er sikker på. Ingen endringer er et godt svar.

Svar med JSON på formen:
{{"slå_sammen": [{{"fra": "Mat", "til": "Dagligvarer"}}], "type": {{"Strøm": "fast"}}}}"""


def consolidate(session: Session, provider: AIProvider) -> dict:
    prompt = consolidate_prompt(session)
    if not prompt:
        return {"merged": [], "retyped": []}
    data = parse_json(provider.complete(prompt, system=SYSTEM_PROMPT, json=True))
    by_name = {c.name.casefold(): c for c in session.scalars(select(Category))}
    merged, retyped = [], []
    for item in data.get("slå_sammen") or data.get("sla_sammen") or []:
        if not isinstance(item, dict):
            continue
        src = by_name.get(str(item.get("fra") or "").strip().casefold())
        dst = by_name.get(str(item.get("til") or "").strip().casefold())
        if not src or not dst or src.id == dst.id or src.created_by != "ai":
            continue
        rename_category(session, src.id, dst.name)
        merged.append(f"{src.name} → {dst.name}")
        by_name.pop(src.name.casefold(), None)
    types = data.get("type") or {}
    if isinstance(types, dict):
        for name, kind in types.items():
            cat = by_name.get(str(name).strip().casefold())
            kind = str(kind).strip().lower()
            if cat and cat.created_by == "ai" and kind in KINDS and cat.kind != kind:
                cat.kind = kind
                retyped.append(f"{cat.name}: {KINDS[kind].lower()}")
    session.commit()
    if merged or retyped:
        log.info("Kategorier ryddet: %s %s", merged, retyped)
    return {"merged": merged, "retyped": retyped}


def quality_check(session: Session, provider: AIProvider, progress=None, batch_size: int = BATCH_SIZE) -> dict:
    """Kontrollerer alle AI-regler som ikke er kontrollert, og rydder i kategoriene."""
    info = _merchant_info(session)
    rules = [r for r in unchecked_rules(session) if r.merchant in info]
    # Mottakere uten transaksjoner (f.eks. etter sletting) trenger ingen kontroll
    for r in unchecked_rules(session):
        if r.merchant not in info:
            r.checked = True
    session.commit()
    rules.sort(key=lambda r: abs(info[r.merchant].total), reverse=True)
    total = len(rules)
    result = {"checked": 0, "changed": 0, "uncertain": 0, "errors": [], "merged": [], "retyped": []}
    for start in range(0, total, batch_size):
        batch = rules[start:start + batch_size]
        if progress:
            progress(start, total, f"Kvalitetssikrer mottaker {start + 1}–{start + len(batch)} av {total}")
        try:
            stats = review_batch(session, provider, [(r, info[r.merchant]) for r in batch])
        except AIError as exc:
            session.rollback()
            log.warning("Kvalitetssikring feilet: %s", exc)
            result["errors"].append(str(exc))
            if len(result["errors"]) >= 3 or "kontakt" in str(exc) or "tidsavbrudd" in str(exc):
                break
            continue
        for k, v in stats.items():
            result[k] += v
    if result["checked"] or result["changed"] or total == 0:
        try:
            if progress:
                progress(total, total, "Rydder i overlappende kategorier")
            result.update(consolidate(session, provider))
        except AIError as exc:
            session.rollback()
            result["errors"].append(str(exc))
    apply_rules(session)
    result["errors"] = list(dict.fromkeys(result["errors"]))[:3]
    return result


# ---------- Gjøre kategoriene generelle ----------

KEPT_KEY = "kategorier.beholdt"


def _protected_ids(session: Session) -> set[int]:
    """Kategorier brukeren har laget eller brukt i egne rettinger, røres ikke."""
    ids = {c.id for c in session.scalars(select(Category).where(Category.created_by == "manual"))}
    ids |= {r.category_id for r in session.scalars(select(CategoryRule).where(CategoryRule.source == "manual"))}
    ids |= {t.category_id for t in session.scalars(
        select(Transaction).where(Transaction.category_source == "manual", Transaction.category_id.is_not(None)))}
    return ids


def _kept(session: Session) -> set[str]:
    row = session.get(AppSetting, KEPT_KEY)
    try:
        return set(json.loads(row.value)) if row and row.value else set()
    except ValueError:
        return set()


def specific_categories(session: Session, include_kept: bool = True) -> list[Category]:
    """AI-laget kategorier som ikke er blant de brede standardkategoriene."""
    standard = {n.casefold() for n in STANDARD_CATEGORIES}
    protected = _protected_ids(session)
    kept = set() if include_kept else _kept(session)
    return [c for c in session.scalars(select(Category).where(Category.created_by == "ai").order_by(Category.name))
            if c.name.casefold() not in standard and c.id not in protected and c.name not in kept]


def generalize_prompt(cats: list[Category], merchants: dict[int, list[str]], targets: list[str]) -> str:
    rows = "\n".join(f'- "{c.name}" (eksempler: {", ".join(merchants.get(c.id, [])[:5]) or "ingen"})' for c in cats)
    target_text = "\n".join(
        f"- {name}" + (f": {STANDARD_CATEGORIES[name][1]}" if name in STANDARD_CATEGORIES else "") for name in targets
    )
    return f"""Kategoriene under er for smale. Brukeren vil ha brede kategorier som samler mange poster.
Flytt hver smal kategori inn i den brede kategorien som passer best.

Brede kategorier:
{target_text}

Smale kategorier som skal flyttes (med eksempler på mottakere):
{rows}

Regler:
- Bruk de brede kategoriene med nøyaktig samme navn.
- Bare hvis en smal kategori allerede er en bred gruppe som mangler i listen (for eksempel «Dyr»),
  kan den beholde sitt eget navn. Er du i tvil, velg den nærmeste brede kategorien eller «Annet».

Svar med JSON på formen:
{{"kategorier": {{"Rema 1000": "Dagligvarer", "Pizza": "Restaurant og takeaway"}}}}"""


def generalize(session: Session, provider: AIProvider, progress=None, only_new: bool = False,
               batch_size: int = 40) -> dict:
    """Slår sammen for smale AI-kategorier inn i brede kategorier. Brukerens egne kategorier
    og rettinger beholdes. Returnerer {"merged": [...], "kept": [...], "errors": [...]}."""
    result: dict = {"merged": [], "kept": [], "errors": []}
    # Standardkategorier AI-en har laget, skal ha riktig type
    for cat in session.scalars(select(Category).where(Category.created_by == "ai")):
        std = next((v for k, v in STANDARD_CATEGORIES.items() if k.casefold() == cat.name.casefold()), None)
        if std and cat.kind != std[0]:
            cat.kind = std[0]
    session.commit()
    cats = specific_categories(session, include_kept=not only_new)
    if not cats:
        return result
    merchants: dict[int, list[str]] = defaultdict(list)
    for rule in session.scalars(select(CategoryRule)):
        merchants[rule.category_id].append(display_merchant(rule.merchant))
    own = [c.name for c in session.scalars(select(Category).where(Category.created_by == "manual"))]
    targets = list(STANDARD_CATEGORIES) + [n for n in own if n not in STANDARD_CATEGORIES]
    kept = _kept(session)
    for start in range(0, len(cats), batch_size):
        batch = cats[start:start + batch_size]
        if progress:
            progress(start, len(cats), f"Samler smale kategorier i brede ({start + 1}–{start + len(batch)} av {len(cats)})")
        try:
            data = parse_json(provider.complete(generalize_prompt(batch, merchants, targets),
                                                system=SYSTEM_PROMPT, json=True))
        except AIError as exc:
            session.rollback()
            result["errors"].append(str(exc))
            break
        mapping = data.get("kategorier") or {}
        if not isinstance(mapping, dict):
            continue
        lookup = {str(k).strip().casefold(): v for k, v in mapping.items()}
        for cat in batch:
            target = lookup.get(cat.name.casefold())
            if not isinstance(target, str) or not target.strip():
                continue
            target = target.strip()
            if target.casefold() == cat.name.casefold():
                kept.add(cat.name)
                result["kept"].append(cat.name)
                continue
            std_name = next((n for n in STANDARD_CATEGORIES if n.casefold() == target.casefold()), None)
            own_name = next((n for n in own if n.casefold() == target.casefold()), None)
            if std_name:
                dest = get_or_create_category(session, std_name, STANDARD_CATEGORIES[std_name][0])
            elif own_name:
                dest = get_or_create_category(session, own_name)
            else:
                continue  # ukjent mål: ikke gjett
            session.flush()
            name = cat.name
            rename_category(session, cat.id, dest.name)
            result["merged"].append(f"{name} → {dest.name}")
    row = session.get(AppSetting, KEPT_KEY)
    value = json.dumps(sorted(kept), ensure_ascii=False)
    if row:
        row.value = value
    else:
        session.add(AppSetting(key=KEPT_KEY, value=value))
    session.commit()
    apply_rules(session)
    if result["merged"]:
        log.info("Kategorier gjort generelle: %s", result["merged"])
    return result
