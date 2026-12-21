"""Finner mulige duplikater som den eksakte gjenkjenningen ved import ikke fanger.

Importen hopper over poster med samme dato, tekst og beløp på samme konto. Banken
kan likevel endre en post mellom to eksporter, for eksempel når et kortkjøp går fra
reservert til bokført og får ny dato eller litt annen tekst. Da blir det to nesten
like poster. Her finner vi slike par, så brukeren kan slette den ene.

Et par er en mulig duplikat når postene
- ligger på samme konto og kommer fra forskjellige importer,
- har nøyaktig samme beløp,
- har datoer med høyst DATE_WINDOW dagers avstand, og
- har lik eller nesten lik tekst.
To like poster i samme fil er ekte (f.eks. to kaffe samme dag) og flagges aldri.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import AppSetting, DeletedDuplicate, ImportBatch, Transaction

DATE_WINDOW = 3
IGNORED_KEY = "duplikater.ignorert"


@dataclass
class DuplicatePair:
    keep: Transaction  # den som beholdes: bokført (har rentedato), ellers den sist importerte
    extra: Transaction  # den som foreslås slettet

    @property
    def key(self) -> str:
        return pair_key(self.keep.id, self.extra.id)


def pair_key(a: int, b: int) -> str:
    lo, hi = sorted((a, b))
    return f"{lo}-{hi}"


def _words(text: str) -> set[str]:
    """Ordene i teksten uten tall og tegn, f.eks. '*4321 12.03 REMA 1000' -> {'rema'}."""
    return {w for w in re.findall(r"[a-zæøå]+", (text or "").casefold()) if len(w) > 1}


def similar_text(a: str, b: str) -> bool:
    if " ".join(a.split()).casefold() == " ".join(b.split()).casefold():
        return True
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return False
    common = len(wa & wb)
    return common / min(len(wa), len(wb)) >= 0.6


def load_ignored(session: Session) -> set[str]:
    row = session.get(AppSetting, IGNORED_KEY)
    if row is None or not row.value:
        return set()
    try:
        return set(json.loads(row.value))
    except ValueError:
        return set()


def ignore_pair(session: Session, a: int, b: int) -> None:
    ignored = load_ignored(session)
    ignored.add(pair_key(a, b))
    row = session.get(AppSetting, IGNORED_KEY)
    if row is None:
        row = AppSetting(key=IGNORED_KEY)
        session.add(row)
    row.value = json.dumps(sorted(ignored))
    session.commit()


def _choose(a: Transaction, b: Transaction) -> tuple[Transaction, Transaction]:
    """Beholder den bokførte versjonen (med rentedato), ellers den sist importerte."""
    if (a.interest_date is None) != (b.interest_date is None):
        return (a, b) if a.interest_date is not None else (b, a)
    return (a, b) if a.id > b.id else (b, a)


def find_duplicates(session: Session, batch_ids: set[int] | None = None) -> list[DuplicatePair]:
    """Mulige duplikater. Med batch_ids: bare par der minst én post kom fra de importene."""
    ignored = load_ignored(session)
    groups: dict[tuple, list[Transaction]] = defaultdict(list)
    for tx in session.scalars(select(Transaction).order_by(Transaction.id)):
        groups[(tx.account_id, tx.amount)].append(tx)

    pairs: list[DuplicatePair] = []
    used: set[int] = set()
    for txs in groups.values():
        if len(txs) < 2:
            continue
        txs.sort(key=lambda t: t.date)
        for i, a in enumerate(txs):
            if a.id in used:
                continue
            for b in txs[i + 1:]:
                if (b.date - a.date).days > DATE_WINDOW:
                    break
                if b.id in used or a.import_batch_id == b.import_batch_id:
                    continue
                if batch_ids is not None and a.import_batch_id not in batch_ids and b.import_batch_id not in batch_ids:
                    continue
                if pair_key(a.id, b.id) in ignored or not similar_text(a.description, b.description):
                    continue
                keep, extra = _choose(a, b)
                pairs.append(DuplicatePair(keep, extra))
                used.update({a.id, b.id})
                break
    pairs.sort(key=lambda p: p.keep.date, reverse=True)
    return pairs


@dataclass
class OverlappingBatch:
    batch: ImportBatch
    other_account_id: int
    other_account_name: str
    hits: int


def overlapping_batches(session: Session) -> list[OverlappingBatch]:
    """Importer der mange poster finnes helt like på en annen konto.

    Det skjer når samme fil er importert til to kontoer. Løsningen er å flytte
    importen til den andre kontoen: da fjernes postene som finnes der fra før.
    """
    from .models import Account

    where: dict[tuple[str, int], set[int]] = defaultdict(set)
    rows = list(session.execute(
        select(Transaction.import_batch_id, Transaction.account_id, Transaction.dedupe_key, Transaction.occurrence)
    ))
    for _batch, account_id, key, occ in rows:
        where[(key, occ)].add(account_id)
    hits: dict[int, defaultdict] = defaultdict(lambda: defaultdict(int))
    sizes: dict[int, int] = defaultdict(int)
    for batch_id, account_id, key, occ in rows:
        if batch_id is None:
            continue
        sizes[batch_id] += 1
        for other in where[(key, occ)] - {account_id}:
            hits[batch_id][other] += 1
    result = []
    seen_pairs: set[tuple[int, int]] = set()
    # Nyeste import først: det er den som er dobbelt, ikke originalen
    for batch_id in sorted(hits, reverse=True):
        other, count = max(hits[batch_id].items(), key=lambda kv: kv[1])
        if not (count >= min(5, sizes[batch_id]) or count >= 0.3 * sizes[batch_id]):
            continue
        batch = session.get(ImportBatch, batch_id)
        account = session.get(Account, other)
        if not batch or not account or (other, batch.account_id) in seen_pairs:
            continue
        seen_pairs.add((batch.account_id, other))
        result.append(OverlappingBatch(batch, other, account.name, count))
    return result


def delete_transaction(session: Session, tx_id: int) -> bool:
    """Sletter en duplikat og husker den, så den ikke kommer tilbake ved neste import."""
    tx = session.get(Transaction, tx_id)
    if tx is None:
        return False
    batch = session.get(ImportBatch, tx.import_batch_id) if tx.import_batch_id else None
    exists = session.scalar(
        select(DeletedDuplicate.id).where(
            DeletedDuplicate.account_id == tx.account_id,
            DeletedDuplicate.dedupe_key == tx.dedupe_key,
            DeletedDuplicate.occurrence == tx.occurrence,
        )
    )
    if exists is None:
        session.add(DeletedDuplicate(account_id=tx.account_id, dedupe_key=tx.dedupe_key, occurrence=tx.occurrence))
    session.delete(tx)
    if batch is not None and batch.rows_inserted:
        batch.rows_inserted -= 1
    session.commit()
    return True
