"""Flytting og sletting av importerte data, og backup/gjenoppretting av databasen."""
from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from .importer import _new_account
from .models import (
    Account,
    AccountAlias,
    AppSetting,
    Budget,
    DeletedDuplicate,
    Category,
    CategoryRule,
    ImportBatch,
    Transaction,
    TransferRule,
)

BACKUP_FORMAT = "myfinance-backup"
BACKUP_VERSION = 1
# API-nøkler tas ikke med i backup-filen
SECRET_SETTINGS = ("ai.anthropic_api_key", "ai.openai_api_key", "ai.gemini_api_key")


# ---------- Flytte og slette ----------

def move_batch(session: Session, batch_id: int, target: str) -> tuple[Account, int, int]:
    """Flytter alle transaksjoner fra en import til en annen konto.

    target er id til en konto eller "ny". Transaksjoner som allerede finnes på
    målkontoen er duplikater og fjernes. Returnerer (konto, flyttet, fjernet).
    """
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        raise ValueError("Fant ikke importen.")
    if target == "ny":
        account = _new_account(session)
    else:
        account = session.get(Account, int(target)) if target.isdigit() else None
        if account is None:
            raise ValueError("Fant ikke kontoen.")
    if account.id == batch.account_id:
        return account, 0, 0

    existing = set(
        session.execute(
            select(Transaction.dedupe_key, Transaction.occurrence).where(Transaction.account_id == account.id)
        ).all()
    )
    moved = removed = 0
    for tx in session.scalars(select(Transaction).where(Transaction.import_batch_id == batch.id)):
        if (tx.dedupe_key, tx.occurrence) in existing:
            session.delete(tx)
            removed += 1
        else:
            tx.account_id = account.id
            moved += 1
    old_account_id = batch.account_id
    batch.account_id = account.id
    session.flush()
    _delete_account_if_empty(session, old_account_id)
    session.commit()
    return account, moved, removed


def delete_batch(session: Session, batch_id: int) -> int:
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        raise ValueError("Fant ikke importen.")
    count = session.execute(delete(Transaction).where(Transaction.import_batch_id == batch_id)).rowcount
    account_id = batch.account_id
    session.delete(batch)
    session.flush()
    _delete_account_if_empty(session, account_id)
    session.commit()
    return count or 0


def delete_account(session: Session, account_id: int) -> int:
    account = session.get(Account, account_id)
    if account is None:
        raise ValueError("Fant ikke kontoen.")
    count = session.execute(delete(Transaction).where(Transaction.account_id == account_id)).rowcount
    session.execute(delete(ImportBatch).where(ImportBatch.account_id == account_id))
    session.execute(delete(DeletedDuplicate).where(DeletedDuplicate.account_id == account_id))
    session.delete(account)
    session.commit()
    return count or 0


def delete_all(session: Session, include_settings: bool = False) -> None:
    session.execute(delete(Transaction))
    session.execute(delete(DeletedDuplicate))
    session.execute(delete(ImportBatch))
    session.execute(delete(Account))
    session.execute(delete(AccountAlias))
    session.execute(delete(TransferRule))
    session.execute(update(Transaction).values(category_id=None))
    session.execute(delete(CategoryRule))
    session.execute(delete(Budget))
    session.execute(update(Category).values(parent_id=None))
    session.execute(delete(Category))
    if include_settings:
        session.execute(delete(AppSetting))
    session.commit()


def _delete_account_if_empty(session: Session, account_id: int) -> None:
    """En konto uten transaksjoner og importer fjernes, så det ikke blir liggende tomme kontoer."""
    has_tx = session.scalar(select(func.count()).select_from(Transaction).where(Transaction.account_id == account_id))
    has_batch = session.scalar(
        select(func.count()).select_from(ImportBatch).where(ImportBatch.account_id == account_id)
    )
    if not has_tx and not has_batch:
        account = session.get(Account, account_id)
        if account:
            session.execute(delete(DeletedDuplicate).where(DeletedDuplicate.account_id == account_id))
            session.delete(account)


# ---------- Eksport ----------

def _jsonable(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _rows(session: Session, model) -> list[dict]:
    cols = [c.key for c in model.__table__.columns]
    return [{c: _jsonable(getattr(obj, c)) for c in cols} for obj in session.scalars(select(model))]


def export_backup(session: Session) -> dict:
    settings = [s for s in _rows(session, AppSetting) if s["key"] not in SECRET_SETTINGS]
    return {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "accounts": _rows(session, Account),
        "account_aliases": _rows(session, AccountAlias),
        "categories": _rows(session, Category),
        "category_rules": _rows(session, CategoryRule),
        "budgets": _rows(session, Budget),
        "import_batches": _rows(session, ImportBatch),
        "transactions": _rows(session, Transaction),
        "transfer_rules": _rows(session, TransferRule),
        "app_settings": settings,
    }


def export_transactions_csv(session: Session) -> str:
    aliases = {a.account_number: a.name for a in session.scalars(select(AccountAlias))}
    from .accounts import numbers_in

    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["Dato", "Konto", "Omtale", "Beløp", "Rentedato", "Til konto", "Fra konto", "Kontonavn", "Kategori", "Overføring mellom egne kontoer"])
    rows = session.scalars(select(Transaction).order_by(Transaction.date, Transaction.id))
    for tx in rows:
        names = ", ".join(aliases[n] for n in numbers_in(tx) if n in aliases)
        writer.writerow([
            tx.date.strftime("%d.%m.%Y"),
            tx.account.name,
            tx.description,
            f"{tx.amount:.2f}".replace(".", ","),
            tx.interest_date.strftime("%d.%m.%Y") if tx.interest_date else "",
            tx.to_account or "",
            tx.from_account or "",
            names,
            tx.category.name if tx.category else "",
            "ja" if tx.is_transfer else "",
        ])
    # BOM slik at Excel leser æøå riktig
    return "\ufeff" + out.getvalue()


# ---------- Gjenoppretting ----------

def _date(v):
    return date.fromisoformat(v) if v else None


def _datetime(v):
    return datetime.fromisoformat(v) if v else None


def _ts(row: dict, key: str) -> dict:
    """Tidsstempel fra backupen, eller ingenting slik at databasen setter nå-tid."""
    return {key: _datetime(row[key])} if row.get(key) else {}


def restore_backup(session: Session, raw: bytes) -> dict[str, int]:
    """Erstatter alle data med innholdet i en backup-fil. API-nøkler beholdes."""
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Filen er ikke en gyldig backup (JSON).") from exc
    if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT:
        raise ValueError("Filen er ikke en MyFinance-backup.")
    if data.get("version", 0) > BACKUP_VERSION:
        raise ValueError("Backupen er laget av en nyere versjon av appen.")

    delete_all(session)
    # Nye id-er tildeles, og koblingene mellom tabellene oversettes
    account_ids: dict[int, int] = {}
    for row in data.get("accounts", []):
        acc = Account(
            name=row["name"],
            account_number=row.get("account_number"),
            kind=row.get("kind") or "bank",
            **_ts(row, "created_at"),
        )
        session.add(acc)
        session.flush()
        account_ids[row["id"]] = acc.id

    for row in data.get("account_aliases", []):
        session.add(AccountAlias(account_number=row["account_number"], name=row["name"]))

    category_ids: dict[int, int] = {}
    categories = data.get("categories", [])
    for row in categories:
        cat = Category(name=row["name"], created_by=row.get("created_by") or "manual",
                       kind=row.get("kind") or "variabel", **_ts(row, "created_at"))
        session.add(cat)
        session.flush()
        category_ids[row["id"]] = cat.id
    for row in categories:
        if row.get("parent_id") in category_ids:
            session.get(Category, category_ids[row["id"]]).parent_id = category_ids[row["parent_id"]]

    for row in data.get("category_rules", []):
        if row.get("category_id") in category_ids:
            session.add(CategoryRule(merchant=row["merchant"], category_id=category_ids[row["category_id"]],
                                     source=row.get("source") or "ai", checked=bool(row.get("checked")),
                                     uncertain=bool(row.get("uncertain")), note=row.get("note")))
    for row in data.get("budgets", []):
        if row.get("category_id") in category_ids:
            session.add(Budget(category_id=category_ids[row["category_id"]], amount=Decimal(row["amount"])))

    batch_ids: dict[int, int] = {}
    for row in data.get("import_batches", []):
        batch = ImportBatch(
            account_id=account_ids[row["account_id"]],
            filename=row["filename"],
            **_ts(row, "imported_at"),
            rows_total=row.get("rows_total", 0),
            rows_inserted=row.get("rows_inserted", 0),
            rows_skipped=row.get("rows_skipped", 0),
        )
        session.add(batch)
        session.flush()
        batch_ids[row["id"]] = batch.id

    count = 0
    for row in data.get("transactions", []):
        session.add(Transaction(
            account_id=account_ids[row["account_id"]],
            import_batch_id=batch_ids.get(row.get("import_batch_id")),
            date=_date(row["date"]),
            interest_date=_date(row.get("interest_date")),
            description=row["description"],
            amount=Decimal(row["amount"]),
            to_account=row.get("to_account"),
            from_account=row.get("from_account"),
            dedupe_key=row["dedupe_key"],
            occurrence=row.get("occurrence", 1),
            category_id=category_ids.get(row.get("category_id")),
            category_source=row.get("category_source"),
            **_ts(row, "created_at"),
        ))
        count += 1

    for row in data.get("transfer_rules", []):
        session.add(TransferRule(kind=row["kind"], value=row["value"]))

    for row in data.get("app_settings", []):
        if row["key"] in SECRET_SETTINGS:
            continue
        existing = session.get(AppSetting, row["key"])
        if existing:
            existing.value = row["value"]
        else:
            session.add(AppSetting(key=row["key"], value=row["value"]))

    session.commit()
    return {"accounts": len(account_ids), "transactions": count}
