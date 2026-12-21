"""Importerer parsede transaksjoner til databasen med duplikatsjekk."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Account, ImportBatch, Transaction
from .sparebank1 import parse_csv


@dataclass
class ImportResult:
    batch_id: int
    total: int
    inserted: int
    skipped: int


def get_or_create_account(session: Session, name: str) -> Account:
    name = name.strip()
    account = session.scalar(select(Account).where(Account.name == name))
    if account is None:
        account = Account(name=name)
        session.add(account)
        session.flush()
    return account


def import_csv(session: Session, data: bytes, filename: str, account_name: str) -> ImportResult:
    parsed = parse_csv(data)
    account = get_or_create_account(session, account_name)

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
    return ImportResult(batch.id, len(parsed), inserted, batch.rows_skipped)
