from sqlalchemy import select

from app.db import get_session
from app.duplicates import find_duplicates, similar_text
from app.importer import import_csv
from app.main import app
from app.models import Account, Transaction
from fastapi.testclient import TestClient

H = "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n"
FIRST = (H + "10.03.2026;*4321 09.03 NOK 89.00 REMA 1000 SENTRUM;;;-89;;\n"
         "11.03.2026;Kaffe;11.03.2026;;-45;;\n11.03.2026;Kaffe;11.03.2026;;-45;;\n"
         "12.03.2026;Lønn;12.03.2026;30000;;;\n05.03.2026;Strøm;05.03.2026;;-900;;\n"
         "06.03.2026;Tog;06.03.2026;;-50;;\n").encode()
# Ny eksport: kjøpet er bokført med ny dato og tekst, resten er likt, pluss én ny post
SECOND = (H + "11.03.2026;REMA 1000 SENTRUM;11.03.2026;;-89;;\n"
          "11.03.2026;Kaffe;11.03.2026;;-45;;\n11.03.2026;Kaffe;11.03.2026;;-45;;\n"
          "12.03.2026;Lønn;12.03.2026;30000;;;\n05.03.2026;Strøm;05.03.2026;;-900;;\n"
          "06.03.2026;Tog;06.03.2026;;-50;;\n14.03.2026;Kino;14.03.2026;;-150;;\n").encode()


def client(session):
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def test_similar_text():
    assert similar_text("*4321 09.03 NOK 89.00 REMA 1000 SENTRUM", "REMA 1000 SENTRUM")
    assert not similar_text("REMA 1000", "KIWI 310")


def test_same_file_twice_keeps_identical_purchases(session):
    import_csv(session, FIRST, "a.csv")
    r = import_csv(session, FIRST, "a.csv")
    assert r.inserted == 0
    # De to like kaffekjøpene i samme fil er ekte og beholdes
    assert session.query(Transaction).filter_by(description="Kaffe").count() == 2
    assert find_duplicates(session) == []


def test_reimport_to_wrong_account_is_redirected(session):
    first = import_csv(session, FIRST, "a.csv")
    other = Account(name="Sparekonto")
    session.add(other)
    session.commit()
    r = import_csv(session, FIRST, "a.csv", target=str(other.id))
    assert r.inserted == 0 and r.account_name == first.account_name and r.redirected_from == "Sparekonto"
    r = import_csv(session, FIRST, "a.csv", target="ny")
    assert r.inserted == 0 and not r.new_account
    assert session.query(Transaction).count() == 6


def test_changed_post_is_flagged_and_stays_deleted(session):
    c = client(session)
    import_csv(session, FIRST, "a.csv")
    r = c.post("/import", files=[("files", ("b.csv", SECOND, "text/csv"))])
    assert "1 mulige duplikater" in r.text
    pairs = find_duplicates(session)
    assert len(pairs) == 1
    # Den bokførte versjonen beholdes
    assert pairs[0].keep.description == "REMA 1000 SENTRUM"
    page = c.get("/duplikater").text
    assert "*4321 09.03" in page
    c.post("/duplikater/slett", data={"slett": pairs[0].extra.id})
    assert session.query(Transaction).filter_by(amount=-89).count() == 1
    # Samme gamle fil på nytt skal ikke hente den slettede posten tilbake
    r = import_csv(session, FIRST, "a.csv")
    assert r.inserted == 0
    assert find_duplicates(session) == []


def test_keep_both_hides_pair(session):
    c = client(session)
    import_csv(session, FIRST, "a.csv")
    import_csv(session, SECOND, "b.csv")
    p = find_duplicates(session)[0]
    c.post("/duplikater/behold", data={"a": p.keep.id, "b": p.extra.id})
    assert find_duplicates(session) == []
    assert session.query(Transaction).filter_by(amount=-89).count() == 2


def test_delete_all_suggested(session):
    c = client(session)
    import_csv(session, FIRST, "a.csv")
    import_csv(session, SECOND, "b.csv")
    r = c.post("/duplikater/slett-alle", follow_redirects=True)
    assert "1 duplikater slettet" in r.text
    assert session.scalar(select(Transaction).where(Transaction.amount == -89)).description == "REMA 1000 SENTRUM"
