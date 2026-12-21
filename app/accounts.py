"""Kontonumre som forekommer i transaksjonene, og navn brukeren har gitt dem.

Sparebank 1 skriver overføringer som "Til:37063344355" eller "Til: 3706 26 47192"
i omtalen. Kolonnene "Til konto" og "Fra konto" brukes også når de er fylt ut.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Account, AccountAlias, Transaction

_IN_TEXT = re.compile(r"\b(?:til|fra)\s*:?\s*((?:\d[\s.]?){10}\d)\b", re.IGNORECASE)


def normalize(number: str | None) -> str | None:
    digits = re.sub(r"\D", "", number or "")
    return digits if len(digits) == 11 else None


def format_number(number: str) -> str:
    return f"{number[:4]}.{number[4:6]}.{number[6:]}" if len(number) == 11 else number


def numbers_in(tx: Transaction) -> list[str]:
    found: list[str] = []
    for raw in (tx.to_account, tx.from_account, *(m.group(1) for m in _IN_TEXT.finditer(tx.description or ""))):
        n = normalize(raw)
        if n and n not in found:
            found.append(n)
    return found


def load_aliases(session: Session) -> dict[str, str]:
    return {a.account_number: a.name for a in session.scalars(select(AccountAlias))}


@dataclass
class AccountUsage:
    number: str
    name: str = ""
    count: int = 0
    total: Decimal = Decimal(0)
    last_date: date | None = None
    examples: list[str] = field(default_factory=list)

    @property
    def formatted(self) -> str:
        return format_number(self.number)


def account_usage(session: Session) -> list[AccountUsage]:
    aliases = load_aliases(session)
    usage: dict[str, AccountUsage] = {}
    rows = session.scalars(
        select(Transaction).where(
            (Transaction.to_account.is_not(None))
            | (Transaction.from_account.is_not(None))
            | Transaction.description.ilike("%til%")
            | Transaction.description.ilike("%fra%")
        )
    )
    for tx in rows:
        for n in numbers_in(tx):
            u = usage.setdefault(n, AccountUsage(n, aliases.get(n, "")))
            u.count += 1
            u.total += tx.amount
            if u.last_date is None or tx.date > u.last_date:
                u.last_date = tx.date
    # Navngitte kontoer som ikke (lenger) finnes i transaksjonene vises også
    for n, name in aliases.items():
        usage.setdefault(n, AccountUsage(n, name))
    return sorted(usage.values(), key=lambda u: (bool(u.name), -u.count))


def save_aliases(session: Session, names: dict[str, str]) -> None:
    existing = {a.account_number: a for a in session.scalars(select(AccountAlias))}
    for raw, name in names.items():
        number = normalize(raw)
        if not number:
            continue
        name = name.strip()[:100]
        if name:
            if number in existing:
                existing[number].name = name
            else:
                session.add(AccountAlias(account_number=number, name=name))
        elif number in existing:
            session.delete(existing[number])
    session.commit()


def numbers_matching_name(session: Session, q: str) -> list[str]:
    return list(
        session.scalars(select(AccountAlias.account_number).where(AccountAlias.name.ilike(f"%{q}%")))
    )


def description_variants(number: str) -> list[str]:
    """Skrivemåter et kontonummer kan ha i omtalen, for søk i databasen."""
    return [number, f"{number[:4]} {number[4:6]} {number[6:]}", format_number(number)]


def rename_accounts(session: Session, names: dict[int, str]) -> str | None:
    """Gir importerte kontoer nye navn. Returnerer en feilmelding ved ugyldige navn."""
    wanted: dict[int, str] = {}
    for account_id, name in names.items():
        name = name.strip()[:100]
        if not name:
            return "En konto må ha et navn."
        wanted[account_id] = name
    if len({n.casefold() for n in wanted.values()}) != len(wanted):
        return "To kontoer kan ikke ha samme navn."
    accounts = {a.id: a for a in session.scalars(select(Account))}
    others = {a.name.casefold() for i, a in accounts.items() if i not in wanted}
    if any(n.casefold() in others for n in wanted.values()):
        return "Navnet er allerede brukt på en annen konto."
    # To steg, så to kontoer kan bytte navn uten å kollidere på unik-indeksen
    for account_id in wanted:
        if account_id in accounts:
            accounts[account_id].name = f"__tmp_{account_id}"
    session.flush()
    for account_id, name in wanted.items():
        if account_id in accounts:
            accounts[account_id].name = name
    session.flush()
    return None
