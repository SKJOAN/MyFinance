from sqlalchemy import select

from app.db import get_session
from app.main import app
from app.models import Account, ImportBatch, Transaction
from fastapi.testclient import TestClient

H = "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n"
# Tre kontoer med overføringer mellom seg
A = (H + "01.01.2026;Til:22222222222;;;-100;;\n05.01.2026;Til:22222222222;;;-200;;\n"
     "02.01.2026;Til:33333333333;;;-50;;\n10.01.2026;Til: 3333 33 33333;;;-60;;\n"
     "03.01.2026;Pia;;70;;;\n12.01.2026;Pia;;80;;;\n04.01.2026;Butikk;;;-99;;\n").encode()
B = (H + "01.01.2026;Anders;;100;;;\n05.01.2026;Anders;;200;;;\n06.01.2026;Kafe;;;-45;;\n").encode()
C = (H + "02.01.2026;Anders;;50;;;\n10.01.2026;Anders;;60;;;\n"
     "03.01.2026;Til:11111111111;;;-70;;\n12.01.2026;Til:11111111111;;;-80;;\n").encode()


def client(session):
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def numbers(session):
    return {a.account_number: a.name for a in session.scalars(select(Account))}


def test_bulk_import_identifies_account_numbers(session):
    c = client(session)
    r = c.post("/import", files=[("files", (n, d, "text/csv")) for n, d in (("a.csv", A), ("b.csv", B), ("c.csv", C))])
    assert "Kjent igjen" in r.text
    nums = numbers(session)
    assert set(nums) == {"11111111111", "22222222222", "33333333333"}
    # Automatiske navn erstattes med kontonummeret
    assert nums["22222222222"] == "2222.22.22222"


def test_names_from_aliases_and_own_transfer_tag(session):
    c = client(session)
    c.post("/import", files=[("files", ("a.csv", A, "text/csv"))])
    c.post("/kontonumre", data={"navn_22222222222": "Sparekonto"})
    c.post("/import", files=[("files", (n, d, "text/csv")) for n, d in (("b.csv", B), ("c.csv", C))])
    assert numbers(session)["22222222222"] == "Sparekonto"
    r = c.get("/transaksjoner")
    assert "⇄ Sparekonto" in r.text


def test_distribute_batches_from_one_account(session):
    c = client(session)
    for name, data in (("a.csv", A), ("b.csv", B), ("c.csv", C)):
        c.post("/import", data={"target_0": "1"} if name != "a.csv" else {}, files=[("files", (name, data, "text/csv"))])
    # Alt havnet på én konto
    assert len(numbers(session)) == 1
    r = c.get("/import")
    assert "antatt" in r.text
    r = c.post("/import/fordel")
    assert "Kontoer funnet" in r.text
    nums = numbers(session)
    assert {"22222222222", "33333333333"} <= set(nums)
    b = session.scalar(select(ImportBatch).where(ImportBatch.filename == "b.csv"))
    assert session.get(Account, b.account_id).account_number == "22222222222"
    # Alle transaksjonene i b.csv følger med til kontoen
    assert all(t.account_id == b.account_id for t in session.scalars(select(Transaction).where(Transaction.import_batch_id == b.id)))


def test_set_account_number_manually(session):
    c = client(session)
    c.post("/import", files=[("files", ("b.csv", B, "text/csv"))])
    acc = session.scalar(select(Account))
    r = c.post("/kontonumre", data={f"konto_{acc.id}": "Spare", f"nummer_{acc.id}": "2222.22.22222"})
    assert r.status_code == 200
    assert session.get(Account, acc.id).account_number == "22222222222"
    r = c.post("/kontonumre", data={f"konto_{acc.id}": "Spare", f"nummer_{acc.id}": "123"})
    assert "ikke et gyldig kontonummer" in r.text


def test_distribute_keeps_user_name_on_largest(session):
    c = client(session)
    c.post("/import", files=[("files", ("a.csv", A, "text/csv"))])
    acc = session.scalar(select(Account))
    c.post("/kontonumre", data={f"konto_{acc.id}": "Regningskonto"})
    for name, data in (("b.csv", B), ("c.csv", C)):
        c.post("/import", data={"target_0": str(acc.id)}, files=[("files", (name, data, "text/csv"))])
    c.post("/import/fordel")
    nums = numbers(session)
    assert nums["11111111111"] == "Regningskonto"
    assert set(nums) == {"11111111111", "22222222222", "33333333333"}


def test_transfers_between_own_accounts_are_not_income(session):
    c = client(session)
    c.post("/import", files=[("files", (n, d, "text/csv")) for n, d in (("a.csv", A), ("b.csv", B), ("c.csv", C))])
    transfers = session.scalars(select(Transaction).where(Transaction.is_transfer.is_(True))).all()
    # 6 overføringer, begge sider merket
    assert len(transfers) == 12
    assert sum(t.amount for t in transfers) == 0
    normal = session.scalars(select(Transaction).where(Transaction.is_transfer.is_(False))).all()
    assert sorted(t.description for t in normal) == ["Butikk", "Kafe"]

    r = c.get("/")
    # Graf og tabell viser bare ekte inn/ut: ingen inntekter, utgifter 99 + 45
    assert '"inn": 0.0' in r.text
    assert "12 poster" in r.text
    r = c.get("/transaksjoner?overforinger=skjul")
    assert "2 transaksjoner" in r.text and "-144,00" in r.text
    r = c.get("/transaksjoner?overforinger=bare")
    assert "12 transaksjoner" in r.text


def test_transfer_to_unknown_external_account_is_expense(session):
    c = client(session)
    c.post("/import", files=[("files", ("a.csv", A, "text/csv"))])
    # Bare én konto importert: ingen motpost, så ingenting regnes som overføring
    assert not session.scalars(select(Transaction).where(Transaction.is_transfer.is_(True))).all()


def test_rule_marks_household_transfers_and_counterpart(session):
    c = client(session)
    bill = (H + "01.02.2026;Pia Hansen;;20000;;;\n02.02.2026;Strøm AS;;;-1500;;\n03.02.2026;Til:44444444444;;;-5000;;\n").encode()
    pia = (H + "01.02.2026;Overføring regning;;;-20000;;\n15.01.2026;Lønn Firma AS;;40000;;;\n").encode()
    c.post("/import", files=[("files", ("bill.csv", bill, "text/csv")), ("files", ("pia.csv", pia, "text/csv"))])
    r = c.get("/")
    assert "Pia Hansen" in r.text and "Er overføring" in r.text
    r = c.post("/overforingsregler", data={"kind": "tekst", "value": "pia hansen"})
    assert "regnes nå som overføring" in r.text
    marked = {t.description for t in session.scalars(select(Transaction).where(Transaction.is_transfer.is_(True)))}
    # Begge sider av overføringen er merket
    assert marked == {"Pia Hansen", "Overføring regning"}
    # Sparekonto som ikke er importert
    c.post("/overforingsregler", data={"kind": "konto", "value": "4444.44.44444", "tilbake": "/kontonumre"})
    marked = {t.description for t in session.scalars(select(Transaction).where(Transaction.is_transfer.is_(True)))}
    assert "Til:44444444444" in marked
    r = c.get("/kontonumre")
    assert "Omtale «pia hansen»" in r.text and "4444.44.44444" in r.text
    # Backup tar med reglene
    backup = c.get("/data/backup.json").json()
    assert len(backup["transfer_rules"]) == 2
