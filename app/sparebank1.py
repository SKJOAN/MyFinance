"""Parser for CSV-eksport fra Sparebank 1 (testet mot Sogn og Fjordane).

Format: semikolon-separert, UTF-8 med BOM, kolonner
    Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto
Datoer er dd.mm.yyyy, beløp bruker desimalkomma og "Ut" er negativ.
"""
from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

EXPECTED_COLUMNS = ["dato", "omtale", "rentedato", "inn", "ut", "til konto", "fra konto"]


class CsvFormatError(ValueError):
    pass


@dataclass(frozen=True)
class ParsedTransaction:
    date: date
    interest_date: date | None
    description: str
    amount: Decimal
    to_account: str | None
    from_account: str | None

    @property
    def dedupe_key(self) -> str:
        """Nøkkel som identifiserer en transaksjon på tvers av eksporter.

        Rentedato er utelatt med vilje: den er tom for ubehandlede transaksjoner
        og fylles inn senere, og skal ikke gi en ny rad ved neste import.
        """
        desc = " ".join(self.description.split()).casefold()
        raw = f"{self.date.isoformat()}|{desc}|{self.amount:.2f}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CsvFormatError("Klarte ikke å lese filen (ukjent tegnsett).")


def parse_date(value: str) -> date | None:
    value = value.strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError as exc:
        raise CsvFormatError(f"Ugyldig dato: {value!r}") from exc


def parse_amount(value: str) -> Decimal | None:
    value = value.strip().replace("\xa0", "").replace(" ", "")
    if not value:
        return None
    if "," in value:
        value = value.replace(".", "").replace(",", ".")
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise CsvFormatError(f"Ugyldig beløp: {value!r}") from exc


def parse_csv(data: bytes) -> list[ParsedTransaction]:
    text = _decode(data)
    reader = csv.reader(io.StringIO(text), delimiter=";")
    try:
        header = next(reader)
    except StopIteration:
        raise CsvFormatError("Filen er tom.")

    normalized = [h.strip().casefold() for h in header]
    if normalized[: len(EXPECTED_COLUMNS)] != EXPECTED_COLUMNS:
        raise CsvFormatError(
            "Uventede kolonner. Forventet: Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto"
        )

    result: list[ParsedTransaction] = []
    for line_no, row in enumerate(reader, start=2):
        if not row or all(not c.strip() for c in row):
            continue
        row = (row + [""] * len(EXPECTED_COLUMNS))[: len(EXPECTED_COLUMNS)]
        dato, omtale, rentedato, inn, ut, til, fra = row
        try:
            tx_date = parse_date(dato)
            if tx_date is None:
                raise CsvFormatError("Mangler dato")
            amount_in = parse_amount(inn)
            amount_out = parse_amount(ut)
        except CsvFormatError as exc:
            raise CsvFormatError(f"Linje {line_no}: {exc}") from exc

        if amount_in is not None and amount_out is not None:
            amount = amount_in - abs(amount_out)
        elif amount_in is not None:
            amount = amount_in
        elif amount_out is not None:
            amount = -abs(amount_out)
        else:
            raise CsvFormatError(f"Linje {line_no}: mangler beløp")

        result.append(
            ParsedTransaction(
                date=tx_date,
                interest_date=parse_date(rentedato),
                description=omtale.strip(),
                amount=amount,
                to_account=til.strip() or None,
                from_account=fra.strip() or None,
            )
        )
    return result
