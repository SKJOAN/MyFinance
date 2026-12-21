from sqlalchemy import func, select

from app.db import get_session
from app.main import app
from app.models import Account, AccountAlias, ImportBatch, Transaction
from fastapi.testclient import TestClient

HEADER = "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n"
A = (HEADER + "01.01.2026;Butikk;;;-10;;\n02.01.2026;Til:12345678901;;;-50;;\n").encode()
B = (HEADER + "01.01.2026;Strøm;;;-500;;\n").encode()


def client(session):
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def count(session, model, *where):
    return session.scalar(select(func.count()).select_from(model).where(*where))


def upload(c, *files, **data):
    return c.post("/import", data=data, files=[("files", (n, d, "text/csv")) for n, d in files])


def test_files_without_overlap_get_own_account(session):
    c = client(session)
    r = upload(c, ("a.csv", A), ("b.csv", B))
    assert "a.csv: 2 nye, 0 fantes fra før → Brukskonto" in r.text
    assert "b.csv: 1 nye, 0 fantes fra før → Konto 2" in r.text


def test_move_batch_and_cleanup_empty_account(session):
    c = client(session)
    upload(c, ("a.csv", A), ("b.csv", B))
    b_batch = session.scalar(select(ImportBatch).where(ImportBatch.filename == "b.csv"))
    brukskonto = session.scalar(select(Account).where(Account.name == "Brukskonto"))
    r = c.post(f"/import/{b_batch.id}/flytt", data={"konto": str(brukskonto.id)})
    assert "Flyttet 1 transaksjoner til Brukskonto" in r.text
    assert count(session, Transaction, Transaction.account_id == brukskonto.id) == 3
    # Konto 2 ble tom og er fjernet
    assert count(session, Account) == 1


def test_move_batch_removes_duplicates(session):
    c = client(session)
    upload(c, ("a.csv", A))
    # Ny import av samme fil til en ny konto havner nå på riktig konto. Lag derfor
    # en kopi på en annen konto direkte, slik eldre versjoner av appen kunne gjøre.
    first = session.scalar(select(Account).where(Account.name == "Brukskonto"))
    other = Account(name="Konto 2")
    session.add(other)
    session.flush()
    copy = ImportBatch(account_id=other.id, filename="a-kopi.csv", rows_total=2, rows_inserted=2)
    session.add(copy)
    session.flush()
    for tx in session.scalars(select(Transaction).where(Transaction.account_id == first.id)).all():
        session.add(Transaction(account_id=other.id, import_batch_id=copy.id, date=tx.date,
                                description=tx.description, amount=tx.amount,
                                dedupe_key=tx.dedupe_key, occurrence=tx.occurrence))
    session.commit()
    page = c.get("/duplikater").text
    assert "Samme fil på flere kontoer" in page and "a-kopi.csv" in page
    assert page.count("Flytt til ") == 1
    r = c.post(f"/import/{copy.id}/flytt", data={"konto": str(first.id)})
    assert "2 fantes der fra før" in r.text
    assert count(session, Transaction) == 2


def test_delete_batch_and_account(session):
    c = client(session)
    upload(c, ("a.csv", A), ("b.csv", B))
    batch = session.scalar(select(ImportBatch).where(ImportBatch.filename == "a.csv"))
    r = c.post(f"/import/{batch.id}/slett")
    assert "Importen er slettet (2 transaksjoner)" in r.text
    other = session.scalar(select(Account).where(Account.name == "Konto 2"))
    r = c.post(f"/kontoer/{other.id}/slett")
    assert "Kontoen er slettet (1 transaksjoner)" in r.text
    assert count(session, Transaction) == 0 and count(session, Account) == 0


def test_backup_restore_roundtrip(session):
    c = client(session)
    upload(c, ("a.csv", A), ("b.csv", B))
    c.post("/kontonumre", data={"navn_12345678901": "Sparekonto"})
    c.post("/innstillinger", data={"provider": "anthropic", "model": "m", "anthropic_api_key": "sk-hemmelig-1234"})
    backup = c.get("/data/backup.json")
    assert backup.status_code == 200
    assert "sk-hemmelig" not in backup.text

    r = c.post("/data/slett-alt", data={"bekreft": "slett"})
    assert "er slettet" in r.text
    assert count(session, Transaction) == 0

    r = c.post("/data/gjenopprett", files={"fil": ("b.json", backup.content, "application/json")})
    assert "Gjenopprettet 3 transaksjoner på 2 kontoer" in r.text
    assert count(session, AccountAlias) == 1
    # API-nøkkelen ble beholdt, og ny import kjenner igjen kontoen
    from app.ai import load_ai_config

    assert load_ai_config(session).anthropic_api_key == "sk-hemmelig-1234"
    r = upload(c, ("a.csv", A))
    assert "0 nye, 2 fantes fra før → Brukskonto" in r.text


def test_delete_all_requires_confirmation(session):
    c = client(session)
    upload(c, ("a.csv", A))
    r = c.post("/data/slett-alt", data={"bekreft": "ja"})
    assert "Skriv SLETT" in r.text
    assert count(session, Transaction) == 2


def test_restore_rejects_bad_file(session):
    c = client(session)
    r = c.post("/data/gjenopprett", files={"fil": ("x.json", b"{}", "application/json")})
    assert "ikke en MyFinance-backup" in r.text


def test_csv_export(session):
    c = client(session)
    upload(c, ("a.csv", A))
    r = c.get("/data/transaksjoner.csv")
    assert r.text.startswith("\ufeffDato;Konto;Omtale")
    assert "01.01.2026;Brukskonto;Butikk;-10,00" in r.text
