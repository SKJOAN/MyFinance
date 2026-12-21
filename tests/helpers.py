"""Syntetiske testdata (ikke ekte bankdata) og en falsk AI-leverandør."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from decimal import Decimal

from app.ai import AIProvider
from app.models import Account, Transaction

RULES = [
    ("lønn", "Lønn", "inntekt"),
    ("netflix", "Abonnementer", "fast"),
    ("spotify", "Abonnementer", "fast"),
    ("hbo", "Abonnementer", "fast"),
    ("fjordkraft", "Strøm", "fast"),
    ("forsikring", "Forsikring", "fast"),
    ("rema", "Dagligvarer", "variabel"),
    ("kiwi", "Dagligvarer", "variabel"),
    ("renter", "Lån og kreditt", "fast"),
    ("gebyr", "Gebyrer", "fast"),
]


class FakeAI(AIProvider):
    key, label, is_cloud = "fake", "Falsk AI", False

    def __init__(self):
        super().__init__("fake-model")
        self.calls = 0

    def list_models(self):
        return ["fake-model"]

    def complete(self, prompt, system=None, json_mode=False, **kw):
        self.calls += 1
        mapping, cats = {}, {}
        for num, name in re.findall(r'^(\d+)\. mottaker "([^"]*)"', prompt, re.M):
            for word, cat, kind in RULES:
                if word in name:
                    mapping[num] = cat
                    cats[cat] = kind
                    break
            else:
                mapping[num] = "Diverse"
                cats["Diverse"] = "variabel"
        return "Her er svaret:\n```json\n" + json.dumps({
            "kategorier": [{"navn": k, "type": v} for k, v in cats.items()],
            "mottakere": mapping,
        }, ensure_ascii=False) + "\n```"


def month_day(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, 28))


def build_household(session, months: int = 14, end: date = date(2026, 11, 30)) -> None:
    bank = Account(name="Brukskonto", account_number="11112222333")
    card = Account(name="Kredittkort", kind="kredittkort")
    session.add_all([bank, card])
    session.flush()
    n = 0

    def add(account, d, text, amount, transfer=False):
        nonlocal n
        n += 1
        session.add(Transaction(account_id=account.id, date=d, description=text, amount=Decimal(str(amount)),
                                dedupe_key=f"k{n}", is_transfer=transfer))

    y, m = end.year, end.month
    ms = []
    for _ in range(months):
        ms.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    ms.reverse()
    for i, (y, m) in enumerate(ms):
        add(bank, month_day(y, m, 20), "Lønn Arbeidsgiver AS", 42000)
        add(card, month_day(y, m, 3), "NETFLIX.COM", -179 if i >= months - 2 else -149)
        add(card, month_day(y, m, 5), "Spotify AB", -119)
        add(card, month_day(y, m, 9), "HBO Max", -99)
        add(bank, month_day(y, m, 15), "Nettgiro til: Fjordkraft AS Betal. dato: 15.%02d.%d" % (m, y),
            -(2500 if m in (12, 1, 2) else 900))
        add(bank, month_day(y, m, 1), "Gjensidige Forsikring", -950)
        add(bank, month_day(y, m, 2), "Fremtind Forsikring", -400)
        for day in (2, 6, 10, 14, 19, 23, 27):
            grocery = 900 if i >= months - 3 else 600
            add(card, month_day(y, m, day), f"VISA VARE *1234 {day:02d}.{m:02d} NOK {grocery},00 REMA 1000 SOGNDAL",
                -grocery)
        add(bank, month_day(y, m, 21), "Til:44445555666", -10000, transfer=True)
        if i % 3 == 0:
            add(card, month_day(y, m, 28), "Renter", -350)
    add(bank, end - timedelta(days=10), "Purregebyr", -70)
    add(card, end, "KIWI 505 SOGNDAL", -150)
    session.commit()
