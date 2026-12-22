import json
import re

from sqlalchemy import select

from app import categorize, nightly, quality
from app.models import Category, CategoryRule, Transaction
from tests.helpers import FakeAI, build_household

MAP = {"Rema 1000": "Dagligvarer", "Netflix": "Abonnementer", "Spotify": "Abonnementer",
       "Fjordkraft": "Strøm", "Dyr": "Dyr", "Gjensidige": "Forsikring", "Ukjent mål": "Noe rart"}


class Specific(FakeAI):
    """Lager én kategori per mottaker (for smalt), og samler dem når den blir bedt om det."""

    def complete(self, prompt, system=None, **k):
        self.calls += 1
        if "Kategoriene under er for smale" in prompt:
            names = re.findall(r'^- "([^"]+)"', prompt, re.M)
            return json.dumps({"kategorier": {n: MAP.get(n, "Annet") for n in names}})
        return super().complete(prompt, system, **k)


def specific_setup(session):
    build_household(session, months=2)
    ai = Specific()
    categorize.categorize_all(session, ai)
    # Gjør kategoriene smale, slik AI-en gjorde før
    for rule in session.scalars(select(CategoryRule)):
        name = {"ut:rema 1000 sogndal": "Rema 1000", "ut:netflix.com": "Netflix", "ut:spotify ab": "Spotify",
                "ut:fjordkraft as": "Fjordkraft", "ut:gjensidige forsikring": "Gjensidige"}.get(rule.merchant)
        if name:
            rule.category = categorize.get_or_create_category(session, name, "variabel", created_by="ai")
    categorize.get_or_create_category(session, "Dyr", "variabel", created_by="ai")
    session.commit()
    categorize.apply_rules(session)
    return ai


def test_generalize_merges_specific_categories(session):
    ai = specific_setup(session)
    # Brukerens retting: Spotify i en AI-kategori røres ikke
    spotify = session.scalar(select(Transaction).where(Transaction.description == "Spotify AB"))
    categorize.set_transaction_category(session, spotify, session.scalar(select(Category).where(Category.name == "Spotify")))
    names_before = {c.name for c in quality.specific_categories(session)}
    assert {"Rema 1000", "Netflix", "Fjordkraft", "Dyr"} <= names_before and "Spotify" not in names_before

    result = quality.generalize(session, ai)
    assert "Rema 1000 → Dagligvarer" in result["merged"] and "Fjordkraft → Strøm" in result["merged"]
    assert result["kept"] == ["Dyr"]
    names = {c.name for c in session.scalars(select(Category))}
    assert not {"Rema 1000", "Netflix", "Fjordkraft", "Gjensidige"} & names
    assert {"Spotify", "Dyr", "Dagligvarer", "Strøm"} <= names
    rema = session.scalar(select(Transaction).where(Transaction.description.contains("REMA")))
    assert rema.category.name == "Dagligvarer"
    assert session.scalar(select(Category).where(Category.name == "Strøm")).kind == "fast"
    assert spotify.category.name == "Spotify"
    # Kveldsjobben spør ikke på nytt om kategorier som er beholdt
    assert quality.specific_categories(session, include_kept=False) == []


def test_nightly_generalizes(session):
    from app.ai import AIConfig, save_ai_config

    ai = specific_setup(session)
    save_ai_config(session, AIConfig(provider="ollama", model="qwen", ollama_url="http://x"))
    r = nightly.run(session, lambda *a: None, lambda s: ai)
    assert any(step.startswith("Samlet") for step in r["steps"])
    assert session.scalar(select(Category).where(Category.name == "Rema 1000")) is None


def test_prompt_lists_broad_categories(session):
    prompt = categorize.build_prompt([], [categorize.Merchant("ut:peppes pizza", ["PEPPES PIZZA"], 3)])
    assert "Restaurant og takeaway" in prompt and "Klær og sko" in prompt and "Butikk og netthandel" in prompt
    assert "aldri en kategori som er" in prompt


def test_web_generalize(session, run_jobs, monkeypatch):
    from app import main
    from tests.test_web import make_client

    ai = specific_setup(session)
    monkeypatch.setattr(main, "build_provider", lambda config, *a, **k: ai)
    client = make_client(session)
    client.post("/innstillinger", data={"provider": "ollama", "model": "qwen", "ollama_url": "http://x"})
    assert "Gjør kategoriene generelle (" in client.get("/kategorier").text
    r = client.post("/kategorier/generelle")
    assert "Samlet" in r.text and "Rema 1000 → Dagligvarer" in r.text
