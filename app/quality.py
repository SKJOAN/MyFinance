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
    SYSTEM_PROMPT,
    Merchant,
    apply_rules,
    display_merchant,
    get_or_create_category,
    merchant_key,
    parse_json,
    rename_category,
)
from .models import Category, CategoryRule, Transaction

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
  nyttige å skille i et budsjett (f.eks. Strøm og Forsikring).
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
