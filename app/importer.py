"""Importerer parsede transaksjoner til databasen med duplikatsjekk."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import Account, ImportBatch, Transaction
from .sparebank1 import parse_csv


@dataclass
class ImportResult:
    batch_id: int
    total: int
    inserted: int
    skipped: int
    filename: str = ""
    account_name: str = ""
    new_account: bool = False


def get_or_create_account(session: Session, name: str) -> Account:
    name = name.strip()
    account = session.scalar(select(Account).where(Account.name == name))
    if account is None:
        account = Account(name=name)
        session.add(account)
        session.flush()
    return account


def _new_account(session: Session) -> Account:
    """Lager en ny konto med et midlertidig navn. Navnet endres etterpå under Kontoer."""
    names = set(session.scalars(select(Account.name)))
    if settings.default_account not in names:
        name = settings.default_account
    else:
        n = 2
        while f"Konto {n}" in names:
            n += 1
        name = f"Konto {n}"
    account = Account(name=name)
    session.add(account)
    session.flush()
    return account


def match_account(session: Session, keys: list[tuple[str, int]]) -> Account | None:
    """Finner kontoen som har flest av filens transaksjoner fra før.

    Sparebank 1-eksporten inneholder ikke kontonummeret, så en fil kjennes igjen
    på at den overlapper med transaksjoner som allerede er importert.
    """
    if not keys:
        return None
    wanted = {k for k, _ in keys}
    counts: Counter[int] = Counter()
    rows = session.execute(select(Transaction.account_id, Transaction.dedupe_key, Transaction.occurrence))
    key_set = set(keys)
    for account_id, key, occ in rows:
        if key in wanted and (key, occ) in key_set:
            counts[account_id] += 1
    if not counts:
        return None
    return session.get(Account, counts.most_common(1)[0][0])


def choose_account(session: Session, keys: list[tuple[str, int]], target: str) -> tuple[Account, bool]:
    """target: "auto", "ny" eller id til en eksisterende konto. Returnerer (konto, ny_konto)."""
    if target == "ny":
        return _new_account(session), True
    if target.isdigit():
        account = session.get(Account, int(target))
        if account:
            return account, False
    # Automatisk: kontoen fila overlapper med. Uten overlapp er det trolig en
    # annen konto, så den får en egen konto som kan navngis eller flyttes etterpå.
    matched = match_account(session, keys)
    if matched:
        return matched, False
    return _new_account(session), True


def _keys(parsed) -> list[tuple[str, int]]:
    seen: Counter[str] = Counter()
    out = []
    for tx in parsed:
        seen[tx.dedupe_key] += 1
        out.append((tx.dedupe_key, seen[tx.dedupe_key]))
    return out


def import_csv(
    session: Session, data: bytes, filename: str, account_name: str | None = None, target: str = "auto"
) -> ImportResult:
    parsed = parse_csv(data)
    if account_name:
        account, is_new = get_or_create_account(session, account_name), False
    else:
        account, is_new = choose_account(session, _keys(parsed), target)

    existing = set(
        session.execute(
            select(Transaction.dedupe_key, Transaction.occurrence).where(
                Transaction.account_id == account.id
            )
        ).all()
    )

    batch = ImportBatch(account_id=account.id, filename=filename[:255], rows_total=len(parsed))
    session.add(batch)
    session.flush()

    seen: Counter[str] = Counter()
    inserted = 0
    for tx in parsed:
        key = tx.dedupe_key
        seen[key] += 1
        occurrence = seen[key]
        if (key, occurrence) in existing:
            continue
        session.add(
            Transaction(
                account_id=account.id,
                import_batch_id=batch.id,
                date=tx.date,
                interest_date=tx.interest_date,
                description=tx.description[:500],
                amount=tx.amount,
                to_account=tx.to_account,
                from_account=tx.from_account,
                dedupe_key=key,
                occurrence=occurrence,
            )
        )
        inserted += 1

    batch.rows_inserted = inserted
    batch.rows_skipped = len(parsed) - inserted
    session.commit()
    return ImportResult(
        batch.id, len(parsed), inserted, batch.rows_skipped, filename, account.name, is_new
    )
