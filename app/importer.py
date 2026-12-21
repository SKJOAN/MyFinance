"""Importerer parsede transaksjoner til databasen med duplikatsjekk."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import Account, DeletedDuplicate, ImportBatch, Transaction
from .sparebank1 import FORMAT_CARD, parse_file


@dataclass
class ImportResult:
    batch_id: int
    total: int
    inserted: int
    skipped: int
    filename: str = ""
    account_name: str = ""
    new_account: bool = False
    file_format: str = "konto"
    redirected_from: str = ""  # kontoen brukeren valgte, hvis fila allerede lå på en annen konto


def get_or_create_account(session: Session, name: str) -> Account:
    name = name.strip()
    account = session.scalar(select(Account).where(Account.name == name))
    if account is None:
        account = Account(name=name)
        session.add(account)
        session.flush()
    return account


def _new_account(session: Session, kind: str = "bank") -> Account:
    """Lager en ny konto med et midlertidig navn. Navnet endres etterpå under Kontoer."""
    names = set(session.scalars(select(Account.name)))
    first, other = (
        ("Kredittkort", "Kredittkort {n}") if kind == "kredittkort" else (settings.default_account, "Konto {n}")
    )
    if first not in names:
        name = first
    else:
        n = 2
        while other.format(n=n) in names:
            n += 1
        name = other.format(n=n)
    account = Account(name=name, kind=kind)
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


def home_account(session: Session, keys: list[tuple[str, int]]) -> Account | None:
    """Kontoen der en tydelig del av fila allerede finnes (minst 5 poster eller 30 %)."""
    if not keys:
        return None
    key_set = set(keys)
    counts: Counter[int] = Counter()
    for account_id, key, occ in session.execute(
        select(Transaction.account_id, Transaction.dedupe_key, Transaction.occurrence)
    ):
        if (key, occ) in key_set:
            counts[account_id] += 1
    if not counts:
        return None
    account_id, hits = counts.most_common(1)[0]
    if hits >= min(5, len(keys)) or hits >= 0.3 * len(keys):
        return session.get(Account, account_id)
    return None


def choose_account(
    session: Session, keys: list[tuple[str, int]], target: str, kind: str = "bank"
) -> tuple[Account, bool]:
    """target: "auto", "ny" eller id til en eksisterende konto. Returnerer (konto, ny_konto)."""
    if target != "auto":
        # Finnes fila allerede på en konto, er det en ny import av samme konto.
        # Den legges der uansett valg, ellers blir alt dobbelt på en annen konto.
        home = home_account(session, keys)
        if home is not None and str(home.id) != target:
            return home, False
    if target == "ny":
        return _new_account(session, kind), True
    if target.isdigit():
        account = session.get(Account, int(target))
        if account:
            return account, False
    # Automatisk: kontoen fila overlapper med. Uten overlapp er det trolig en
    # annen konto, så den får en egen konto som kan navngis eller flyttes etterpå.
    matched = match_account(session, keys)
    if matched:
        return matched, False
    if kind == "kredittkort":
        # Én kredittkortkonto er det vanlige: bruk den hvis den finnes
        cards = list(session.scalars(select(Account).where(Account.kind == "kredittkort")))
        if len(cards) == 1:
            return cards[0], False
    return _new_account(session, kind), True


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
    file_format, parsed = parse_file(data)
    kind = "kredittkort" if file_format == FORMAT_CARD else "bank"
    if account_name:
        account, is_new = get_or_create_account(session, account_name), False
    else:
        account, is_new = choose_account(session, _keys(parsed), target, kind)
    redirected_from = ""
    if target not in ("auto", "ny") and str(account.id) != target:
        chosen = session.get(Account, int(target)) if target.isdigit() else None
        redirected_from = chosen.name if chosen else ""
    elif target == "ny" and not is_new:
        redirected_from = "Ny konto"
    if kind == "kredittkort" and not account.is_card:
        # Kortfil lagt på en konto uten transaksjoner fra før: kontoen er kortet
        has_tx = session.scalar(select(Transaction.id).where(Transaction.account_id == account.id).limit(1))
        if has_tx is None:
            account.kind = "kredittkort"

    existing = set(
        session.execute(
            select(Transaction.dedupe_key, Transaction.occurrence).where(
                Transaction.account_id == account.id
            )
        ).all()
    )
    # Poster brukeren har slettet som duplikat skal ikke komme tilbake
    existing |= set(
        session.execute(
            select(DeletedDuplicate.dedupe_key, DeletedDuplicate.occurrence).where(
                DeletedDuplicate.account_id == account.id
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
        batch.id, len(parsed), inserted, batch.rows_skipped, filename, account.name, is_new, file_format,
        redirected_from,
    )
