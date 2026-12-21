from datetime import date
from decimal import Decimal

from app.accounts import account_usage, format_number, load_aliases, numbers_in, save_aliases
from app.importer import import_csv
from app.models import Transaction

HEADER = "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n"


def tx(description, to=None, frm=None):
    return Transaction(date=date(2026, 1, 1), description=description, amount=Decimal("-1"), to_account=to, from_account=frm)


def test_numbers_in_text_and_columns():
    assert numbers_in(tx("Til:12345678901")) == ["12345678901"]
    assert numbers_in(tx("Til: 1234 56 78901 ")) == ["12345678901"]
    assert numbers_in(tx("Fra:1234.56.78901")) == ["12345678901"]
    assert numbers_in(tx("Overføring", to="98765432109")) == ["98765432109"]
    assert numbers_in(tx("Butikk AS")) == []
    assert numbers_in(tx("Til:123")) == []


def test_format_number():
    assert format_number("12345678901") == "1234.56.78901"


def test_usage_and_aliases(session):
    csv = HEADER + (
        "02.01.2026;Til:12345678901;;;-100;;\n"
        "03.01.2026;Til: 1234 56 78901 ;;;-50;;\n"
        "04.01.2026;Butikk;;;-10;;\n"
        "05.01.2026;Fra kunde;;200;;;98765432109\n"
    )
    import_csv(session, csv.encode(), "a.csv", "Brukskonto")
    usage = {u.number: u for u in account_usage(session)}
    assert usage["12345678901"].count == 2
    assert usage["12345678901"].total == Decimal("-150")
    assert usage["98765432109"].count == 1

    save_aliases(session, {"12345678901": " Sparekonto ", "98765432109": ""})
    assert load_aliases(session) == {"12345678901": "Sparekonto"}
    save_aliases(session, {"12345678901": ""})
    assert load_aliases(session) == {}
