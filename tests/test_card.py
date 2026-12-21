from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from app.db import get_session
from app.identify import mark_transfers
from app.importer import import_csv
from app.main import app
from app.models import Account, Transaction
from app.sparebank1 import FORMAT_CARD, parse_file
from fastapi.testclient import TestClient

CARD = (Path(__file__).parent / "fixtures" / "kredittkort_eksempel.csv").read_bytes()
BANK = (
    "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n"
    "20.03.2026;Kredittbanken - del av SpareBank 1;;;-1500;;\n"
    "02.03.2026;Kredittbanken ASA;;;-800;;\n"
    "05.03.2026;Overføring fra kredittkort til konto;;2000;;;\n"
    "10.03.2026;Lønn;;30000;;;\n"
).encode()


def test_parse_card_format():
    fmt, rows = parse_file(CARD)
    assert fmt == FORMAT_CARD
    assert len(rows) == 7
    first = rows[0]
    assert first.description == "Innbetaling" and first.amount == Decimal("1500.00")
    assert rows[1].amount == Decimal("-412.50")
    assert rows[1].date.isoformat() == "2026-03-18" and rows[1].interest_date.isoformat() == "2026-03-19"


def test_card_import_gets_own_account_and_dedupes(session):
    r1 = import_csv(session, BANK, "bank.csv")
    r2 = import_csv(session, CARD, "kort.csv")
    assert r2.new_account and r2.account_name == "Kredittkort" and r2.file_format == FORMAT_CARD
    card = session.scalar(select(Account).where(Account.name == "Kredittkort"))
    assert card.is_card and r1.account_name != "Kredittkort"
    # Ny import av samme kortfil havner på samme konto, uten duplikater (to like Netflix-kjøp beholdes)
    r3 = import_csv(session, CARD, "kort.csv")
    assert r3.inserted == 0 and r3.account_name == "Kredittkort"
    assert session.query(Transaction).filter_by(account_id=card.id).count() == 7


def test_card_payments_are_transfers_not_income(session):
    import_csv(session, BANK, "bank.csv")
    import_csv(session, CARD, "kort.csv")
    mark_transfers(session)
    rows = {(t.description, t.amount): t.is_transfer for t in session.scalars(select(Transaction))}
    # Innbetalinger på kortet og betalingene fra banken er overføringer
    assert rows[("Innbetaling", Decimal("1500.00"))]
    assert rows[("Innbetaling", Decimal("800.00"))]
    assert rows[("Kredittbanken - del av SpareBank 1", Decimal("-1500.00"))]
    assert rows[("Kredittbanken ASA", Decimal("-800.00"))]  # bokført 2 dager etter kjøpsdato
    assert rows[("Overføring fra kredittkort til konto", Decimal("2000.00"))]
    # Kjøp, renter og lønn er ekte inn/ut
    assert not rows[("REMA 1000 SENTRUM, OSLO, NOR", Decimal("-412.50"))]
    assert not rows[("Renter", Decimal("-12.30"))]
    assert not rows[("Lønn", Decimal("30000.00"))]


def test_card_import_via_web_and_accounts_page(session):
    app.dependency_overrides[get_session] = lambda: session
    c = TestClient(app)
    r = c.post("/import", files=[("files", ("kort.csv", CARD, "text/csv"))])
    assert r.status_code == 200 and "kredittkort" in r.text
    page = c.get("/kontonumre").text
    assert "Kredittkort" in page and 'name="nummer_' not in page
    # Lagring av kontoer fungerer med kortkonto
    card = session.scalar(select(Account))
    r = c.post("/kontonumre", data={f"konto_{card.id}": "Mastercard"})
    assert r.status_code == 200
    assert session.get(Account, card.id).name == "Mastercard"
