from datetime import date
from decimal import Decimal

import pytest

from app.sparebank1 import CsvFormatError, parse_amount, parse_csv


def test_parse_sample(sample_csv):
    rows = parse_csv(sample_csv)
    assert len(rows) == 8
    first = rows[0]
    assert first.date == date(2026, 12, 3)
    assert first.interest_date is None
    assert first.amount == Decimal("-84")
    assert rows[1].amount == Decimal("-873.92")
    assert rows[2].amount == Decimal("35000")
    assert rows[5].description == "STRØM NORGE AS"
    assert rows[5].amount == Decimal("-1299.50")
    assert rows[6].to_account == "12345678901"
    assert rows[7].amount == Decimal("1701.94")


@pytest.mark.parametrize(
    "raw,expected",
    [("-10627,33", "-10627.33"), ("1.234,5", "1234.5"), ("99,5", "99.5"), ("2000", "2000"), ("", None)],
)
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == (Decimal(expected) if expected else None)


def test_positive_out_is_negated():
    data = "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n01.01.2026;X;;;100;;\n".encode()
    assert parse_csv(data)[0].amount == Decimal("-100")


def test_cp1252_fallback():
    data = "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n01.01.2026;Kjøp;;;-1;;\n".encode("cp1252")
    assert parse_csv(data)[0].description == "Kjøp"


def test_wrong_header():
    with pytest.raises(CsvFormatError):
        parse_csv(b"a;b;c\n1;2;3\n")


def test_bad_date_reports_line():
    data = b"Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n2026-01-01;X;;;-1;;\n"
    with pytest.raises(CsvFormatError, match="Linje 2"):
        parse_csv(data)


def test_dedupe_key_ignores_interest_date_and_whitespace():
    a = parse_csv(b"Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n01.01.2026;Butikk  AS;;;-1;;\n")[0]
    b = parse_csv(b"Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n01.01.2026;butikk as;02.01.2026;;-1,00;;\n")[0]
    assert a.dedupe_key == b.dedupe_key
