"""Finner hvilket kontonummer en import eller konto tilhører.

Sparebank 1-eksporten inneholder ikke kontonummeret den er hentet fra. Men en
overføring mellom egne kontoer står i begge filene: som «Til:<nr>» med minus i
fila den går fra, og som et like stort pluss samme dag i fila den går til.
Når en fil har mange slike innbetalinger som matcher «Til:<nr>» i andre filer,
er den fila konto <nr>.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .accounts import format_number, load_aliases, normalize, numbers_in
from .config import settings
from .models import Account, ImportBatch, Transaction, TransferRule

MIN_VOTES = 2
DATE_SLACK = 1  # dager forskjell som godtas mellom fra- og til-føring
CARD_SLACK = 4  # innbetaling til kort kan bokføres noen dager etter at den trekkes fra kontoen
CARD_PAYMENT_TEXTS = ("innbetaling",)
FROM_CARD_TEXTS = ("overføring fra kredittkort",)


@dataclass
class Guess:
    number: str | None
    votes: int
    runner_up: int

    @property
    def confident(self) -> bool:
        return bool(self.number) and self.votes >= MIN_VOTES and self.votes >= 2 * self.runner_up


def _votes(session: Session, key) -> dict[int, Counter]:
    """Stemmer per gruppe (konto eller import) på hvilket kontonummer den er."""
    txs = list(session.scalars(select(Transaction)))
    by_amount_date: dict[tuple, list[Transaction]] = defaultdict(list)
    for tx in txs:
        by_amount_date[(tx.amount, tx.date)].append(tx)

    votes: dict[int, Counter] = defaultdict(Counter)
    for tx in txs:
        numbers = numbers_in(tx)
        if not numbers:
            continue
        own_group = key(tx)
        matched_groups = set()
        for delta in range(-DATE_SLACK, DATE_SLACK + 1):
            for other in by_amount_date.get((-tx.amount, tx.date + timedelta(days=delta)), []):
                group = key(other)
                if group != own_group and group is not None:
                    matched_groups.add(group)
        for group in matched_groups:
            for n in numbers:
                votes[group][n] += 1
    return votes


def _guess(counter: Counter, exclude: set[str] = frozenset()) -> Guess:
    ranked = [(n, c) for n, c in counter.most_common() if n not in exclude]
    if not ranked:
        return Guess(None, 0, 0)
    return Guess(ranked[0][0], ranked[0][1], ranked[1][1] if len(ranked) > 1 else 0)


def _card_ids(session: Session) -> set[int]:
    return set(session.scalars(select(Account.id).where(Account.kind == "kredittkort")))


def guess_for_batches(session: Session) -> dict[int, Guess]:
    cards = _card_ids(session)
    votes = _votes(session, lambda tx: None if tx.account_id in cards else tx.import_batch_id)
    return {batch_id: _guess(c) for batch_id, c in votes.items()}


def guess_for_accounts(session: Session) -> dict[int, Guess]:
    taken = {a.account_number: a.id for a in session.scalars(select(Account)) if a.account_number}
    cards = _card_ids(session)
    votes = _votes(session, lambda tx: None if tx.account_id in cards else tx.account_id)
    result = {}
    for account_id, counter in votes.items():
        exclude = {n for n, owner in taken.items() if owner != account_id}
        result[account_id] = _guess(counter, exclude)
    return result


def top_numbers(session: Session, batch_id: int, limit: int = 3) -> list[tuple[str, int]]:
    """Kontonumrene som går igjen mest i en import."""
    counter: Counter = Counter()
    for tx in session.scalars(select(Transaction).where(Transaction.import_batch_id == batch_id)):
        counter.update(numbers_in(tx))
    return counter.most_common(limit)


def _is_auto_name(name: str) -> bool:
    return name == settings.default_account or bool(re.fullmatch(r"Konto \d+", name))


def display_name(session: Session, number: str) -> str:
    return load_aliases(session).get(number) or format_number(number)


def _unique_name(session: Session, wanted: str, account_id: int | None = None) -> str:
    names = {a.name for a in session.scalars(select(Account)) if a.id != account_id}
    name, n = wanted, 2
    while name in names:
        name, n = f"{wanted} ({n})", n + 1
    return name


def set_account_number(session: Session, account: Account, number: str | None) -> None:
    """Setter kontonummer og gir kontoen et lesbart navn hvis den har et automatisk navn."""
    account.account_number = number
    if number and _is_auto_name(account.name):
        account.name = _unique_name(session, display_name(session, number), account.id)


def account_for_number(session: Session, number: str) -> Account:
    account = session.scalar(select(Account).where(Account.account_number == number))
    if account is None:
        account = Account(name=_unique_name(session, display_name(session, number)), account_number=number)
        session.add(account)
        session.flush()
    return account


def assign_account_numbers(session: Session) -> list[str]:
    """Gir kontoer uten kontonummer et nummer når det er tydelig nok. Returnerer endringer."""
    changes = []
    for account_id, guess in guess_for_accounts(session).items():
        account = session.get(Account, account_id)
        if account is None or account.account_number or not guess.confident:
            continue
        set_account_number(session, account, guess.number)
        changes.append(f"{account.name} er konto {format_number(guess.number)}")
    session.commit()
    return changes


def distribute_batches(session: Session) -> list[str]:
    """Flytter hver import til kontoen for kontonummeret den er gjenkjent som."""
    from .datamgmt import move_batch

    changes = []
    guesses = guess_for_batches(session)
    # Største import først: kontoen den ligger på beholder navnet sitt og får nummeret
    batches = sorted(
        (b for b in session.scalars(select(ImportBatch)) if b.id in guesses and guesses[b.id].confident),
        key=lambda b: -b.rows_inserted,
    )
    for batch in batches:
        guess = guesses[batch.id]
        current = session.get(Account, batch.account_id)
        if current.account_number == guess.number:
            continue
        owner = session.scalar(select(Account).where(Account.account_number == guess.number))
        if current.account_number is None and owner is None:
            set_account_number(session, current, guess.number)
            session.commit()
            changes.append(f"{current.name} er konto {format_number(guess.number)}")
            continue
        batch_id = batch.id
        target = account_for_number(session, guess.number)
        session.commit()
        account, moved, removed = move_batch(session, batch_id, str(target.id))
        changes.append(f"{batch.filename} → {account.name} ({moved} transaksjoner)")
    changes += assign_account_numbers(session)
    return changes


def own_numbers(session: Session) -> dict[str, str]:
    """Kontonummer -> kontonavn for egne kontoer."""
    return {a.account_number: a.name for a in session.scalars(select(Account)) if a.account_number}


def validate_number(session: Session, account_id: int, raw: str) -> tuple[str | None, str | None]:
    """Returnerer (nummer, feilmelding) for et kontonummer brukeren har skrevet inn."""
    if not raw.strip():
        return None, None
    number = normalize(raw)
    if not number:
        return None, f"«{raw}» er ikke et gyldig kontonummer (11 siffer)."
    other = session.scalar(select(Account).where(Account.account_number == number, Account.id != account_id))
    if other:
        return None, f"Kontonummer {format_number(number)} er allerede satt på {other.name}."
    return number, None


def mark_transfers(session: Session) -> int:
    """Merker overføringer mellom egne kontoer, på begge sider. Returnerer antall merket.

    En transaksjon er en overføring når
    - den nevner kontonummeret til en av dine andre kontoer («Til:<nr>»), eller
    - den nevner et kontonummer og et like stort motsatt beløp finnes på en annen av
      dine kontoer innen én dag, og den kontoen har det nummeret eller ikke noe nummer ennå.
    Motposten (innbetalingen på den andre kontoen) merkes også.
    """
    accounts = {a.id: a for a in session.scalars(select(Account))}
    own = {a.account_number: a.id for a in accounts.values() if a.account_number}
    rules = list(session.scalars(select(TransferRule)))
    text_rules = {normalize_text(r.value) for r in rules if r.kind == "tekst"}
    number_rules = {r.value for r in rules if r.kind == "konto"}
    txs = list(session.scalars(select(Transaction)))
    by_amount_date: dict[tuple, list[Transaction]] = defaultdict(list)
    for tx in txs:
        by_amount_date[(tx.amount, tx.date)].append(tx)

    transfer_ids: set[int] = set()

    def mark_counterpart(tx: Transaction, allowed, slack: int = DATE_SLACK) -> bool:
        for delta in sorted(range(-slack, slack + 1), key=abs):
            candidates = [
                o for o in by_amount_date.get((-tx.amount, tx.date + timedelta(days=delta)), [])
                if o.account_id != tx.account_id and o.id not in transfer_ids and allowed(o)
            ]
            if candidates:
                transfer_ids.update({tx.id, candidates[0].id})
                return True
        return False

    # Kredittkort: innbetalinger til kortet er overføringer (kjøpene er utgiftene).
    # Betalingen fra en bankkonto er samme overføring og merkes også.
    for tx in txs:
        account = accounts[tx.account_id]
        text = normalize_text(tx.description)
        if account.is_card and tx.amount > 0 and text.startswith(CARD_PAYMENT_TEXTS):
            transfer_ids.add(tx.id)
            for day in (tx.date, tx.interest_date):
                if day is None:
                    continue
                probe = Transaction(id=tx.id, account_id=tx.account_id, amount=tx.amount, date=day)
                if mark_counterpart(probe, lambda o: not accounts[o.account_id].is_card, CARD_SLACK):
                    break
        elif not account.is_card and text.startswith(FROM_CARD_TEXTS):
            # Penger flyttet fra kortet til kontoen er lån på kortet, ikke inntekt
            transfer_ids.add(tx.id)
            mark_counterpart(tx, lambda o: accounts[o.account_id].is_card, CARD_SLACK)

    # Regler satt av brukeren
    for tx in txs:
        numbers = numbers_in(tx)
        if normalize_text(tx.description) in text_rules or any(n in number_rules for n in numbers):
            transfer_ids.add(tx.id)
            # Motposten på en annen egen konto er samme overføring
            mark_counterpart(tx, lambda o: True)

    for tx in txs:
        numbers = [n for n in numbers_in(tx) if n != accounts[tx.account_id].account_number]
        if not numbers:
            continue
        own_target = next((own[n] for n in numbers if n in own), None)
        if own_target is not None:
            transfer_ids.add(tx.id)
        # Finn motposten på en annen egen konto
        mark_counterpart(
            tx,
            lambda o: o.account_id == own_target
            or (own_target is None and accounts[o.account_id].account_number is None),
        )

    for tx in txs:
        tx.is_transfer = tx.id in transfer_ids
    session.commit()
    return len(transfer_ids)


def normalize_text(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def add_rule(session: Session, kind: str, value: str) -> None:
    value = value.strip()
    if kind == "konto":
        value = normalize(value) or ""
    if kind not in ("tekst", "konto") or not value:
        raise ValueError("Ugyldig regel.")
    exists = session.scalar(select(TransferRule).where(TransferRule.kind == kind, TransferRule.value == value))
    if not exists:
        session.add(TransferRule(kind=kind, value=value[:500]))
        session.commit()


def remove_rule(session: Session, rule_id: int) -> None:
    rule = session.get(TransferRule, rule_id)
    if rule:
        session.delete(rule)
        session.commit()


def top_counterparties(session: Session, since, direction: str, limit: int = 12) -> list[dict]:
    """Største poster inn eller ut (uten overføringer), gruppert på omtale."""
    groups: dict[str, dict] = {}
    q = select(Transaction).where(Transaction.is_transfer.is_(False), Transaction.date >= since)
    q = q.where(Transaction.amount > 0) if direction == "inn" else q.where(Transaction.amount < 0)
    for tx in session.scalars(q):
        key = normalize_text(tx.description)
        g = groups.setdefault(key, {"description": tx.description.strip(), "sum": 0, "count": 0,
                                    "numbers": numbers_in(tx)})
        g["sum"] += tx.amount
        g["count"] += 1
    ranked = sorted(groups.values(), key=lambda g: abs(g["sum"]), reverse=True)
    return ranked[:limit]
