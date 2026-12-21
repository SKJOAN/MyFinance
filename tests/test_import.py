from sqlalchemy import func, select

from app.importer import import_csv
from app.models import Transaction

HEADER = "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n"


def count(session):
    return session.scalar(select(func.count()).select_from(Transaction))


def test_import_keeps_identical_rows_in_same_file(session, sample_csv):
    res = import_csv(session, sample_csv, "a.csv", "Brukskonto")
    assert (res.total, res.inserted, res.skipped) == (8, 8, 0)
    assert count(session) == 8


def test_reimport_skips_everything(session, sample_csv):
    import_csv(session, sample_csv, "a.csv", "Brukskonto")
    res = import_csv(session, sample_csv, "a.csv", "Brukskonto")
    assert (res.inserted, res.skipped) == (0, 8)
    assert count(session) == 8


def test_overlapping_export_adds_only_new(session):
    first = HEADER + "02.01.2026;Butikk;;;-50;;\n01.01.2026;Butikk;01.01.2026;;-50;;\n"
    # Ny eksport: rentedato er nå fylt inn, og to nye rader har kommet til,
    # deriblant en tredje lik rad samme dag.
    second = HEADER + (
        "03.01.2026;Lønn;03.01.2026;1000;;;\n"
        "02.01.2026;Butikk;02.01.2026;;-50;;\n"
        "02.01.2026;Butikk;02.01.2026;;-50;;\n"
        "01.01.2026;Butikk;01.01.2026;;-50;;\n"
    )
    import_csv(session, first.encode(), "1.csv", "Brukskonto")
    res = import_csv(session, second.encode(), "2.csv", "Brukskonto")
    assert (res.inserted, res.skipped) == (2, 2)
    assert count(session) == 4


def test_same_rows_in_different_accounts(session, sample_csv):
    import_csv(session, sample_csv, "a.csv", "Brukskonto")
    res = import_csv(session, sample_csv, "a.csv", "Felleskonto")
    assert res.inserted == 8
