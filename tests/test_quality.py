import json
import re
from datetime import datetime

from sqlalchemy import select

from app import categorize, nightly, quality
from app.models import Category, CategoryRule, Transaction
from tests.helpers import FakeAI, build_household


class Reviewer(FakeAI):
    """Kategoriserer strøm feil første gang, og retter det i kvalitetssikringen."""

    def complete(self, prompt, system=None, **k):
        self.calls += 1
        if "Kvalitetssikre" in prompt:
            verdicts = {}
            for num, name in re.findall(r'^(\d+)\. mottaker "([^"]*)"', prompt, re.M):
                if "fjordkraft" in name:
                    verdicts[num] = {"riktig": False, "kategori": "Strøm", "sikker": True, "grunn": "strømselskap"}
                elif "hbo" in name:
                    verdicts[num] = {"riktig": True, "sikker": False, "grunn": "Kan være film eller TV"}
                else:
                    verdicts[num] = {"riktig": True, "sikker": True}
            return json.dumps({"mottakere": verdicts})
        if "Rydd i kategoriene" in prompt:
            return json.dumps({"slå_sammen": [{"fra": "Andre utgifter", "til": "Dagligvarer"},
                                             {"fra": "Mine ting", "til": "Dagligvarer"}],
                               "type": {"Gebyrer": "variabel"}})
        if "Gi en kort og konkret vurdering" in prompt:
            return "## Vurdering\n- Alt ser fint ut"
        answer = super().complete(prompt, system, **k)
        return answer.replace('"Strøm"', '"Andre utgifter"')


def test_quality_check_fixes_flags_and_merges(session):
    build_household(session, months=3)
    ai = Reviewer()
    categorize.categorize_all(session, ai)
    assert session.get(CategoryRule, "ut:fjordkraft as").category.name == "Andre utgifter"
    # Brukerens egen kategori røres ikke
    mine = categorize.get_or_create_category(session, "Mine ting", created_by="manual")
    spotify = session.scalar(select(Transaction).where(Transaction.description == "Spotify AB"))
    categorize.set_transaction_category(session, spotify, mine)

    result = quality.quality_check(session, ai)
    assert result["changed"] == 1 and result["uncertain"] == 1 and not result["errors"]
    power = session.get(CategoryRule, "ut:fjordkraft as")
    assert power.category.name == "Strøm" and power.checked and "Rettet fra" in power.note
    tx = session.scalar(select(Transaction).where(Transaction.description.contains("Fjordkraft")))
    assert tx.category.name == "Strøm"
    hbo = session.get(CategoryRule, "ut:hbo max")
    assert hbo.uncertain and "film" in hbo.note
    assert session.get(CategoryRule, "ut:spotify ab").category_id == mine.id
    assert "Andre utgifter → Dagligvarer" in result["merged"]
    assert session.scalar(select(Category).where(Category.name == "Mine ting")) is not None
    assert session.scalar(select(Category).where(Category.name == "Gebyrer")).kind == "variabel"
    assert quality.unchecked_rules(session) == []


def test_nightly_runs_only_what_is_needed(session):
    from app.ai import AIConfig, save_ai_config

    build_household(session, months=3)
    ai = Reviewer()
    progress = lambda *a: None  # noqa: E731
    r = nightly.run(session, progress, lambda s: ai)
    assert r["steps"] == ["Hoppet over: ingen AI-modell valgt."]
    save_ai_config(session, AIConfig(provider="ollama", model="qwen", ollama_url="http://x"))
    r = nightly.run(session, progress, lambda s: ai)
    assert r["steps"][0].startswith("Kategoriserte") and r["steps"][1].startswith("Kvalitetssikret")
    assert r["steps"][2] == "Laget ny AI-vurdering." and not r["errors"]
    calls = ai.calls
    r = nightly.run(session, progress, lambda s: ai)
    assert ai.calls == calls  # ingenting nytt, ingen AI-kall
    assert "Ingen nye mottakere" in r["steps"][0] and "allerede" in r["steps"][1] and "fra før" in r["steps"][2]
    assert nightly.settings(session)["result"]["steps"] == r["steps"]


def test_nightly_schedule(session):
    tz = nightly.TZ
    assert nightly.settings(session)["enabled"] and nightly.settings(session)["time"] == "23:00"
    assert not nightly.is_due(session, datetime(2026, 12, 21, 22, 59, tzinfo=tz))
    assert nightly.is_due(session, datetime(2026, 12, 21, 23, 0, tzinfo=tz))
    nightly._set(session, nightly.KEYS["last_date"], "2026-12-21")
    assert not nightly.is_due(session, datetime(2026, 12, 21, 23, 30, tzinfo=tz))
    assert nightly.is_due(session, datetime(2026, 12, 22, 23, 30, tzinfo=tz))
    assert nightly.save_settings(session, False, "21:15") is None
    assert not nightly.is_due(session, datetime(2026, 12, 22, 23, 30, tzinfo=tz))
    assert nightly.save_settings(session, True, "25:00")


def test_nightly_web(session, run_jobs, monkeypatch):
    from app import main
    from tests.test_web import make_client

    build_household(session, months=3)
    ai = Reviewer()
    monkeypatch.setattr(main, "build_provider", lambda config, *a, **k: ai)
    client = make_client(session)
    client.post("/innstillinger", data={"provider": "ollama", "model": "qwen", "ollama_url": "http://x"})
    r = client.post("/innstillinger/natt", data={"aktiv": "1", "tid": "22:30"})
    assert "Kveldsjobben er lagret" in r.text and 'value="22:30"' in r.text
    r = client.post("/natt/kjor")
    assert "Siste kjøring" in r.text and "Laget ny AI-vurdering" in r.text
    r = client.get("/kategorier?usikre=1")
    assert "Usikker" in r.text and "hbo max" in r.text and "rema" not in r.text
    r = client.post("/kategorier/regel/ok", data={"mottaker": "ut:hbo max"})
    assert "er godkjent" in r.text
    assert session.get(CategoryRule, "ut:hbo max").source == "manual"
    assert "Vurdering" in client.get("/analyse").text
    assert client.get("/api/natt/status").json()["time"] == "22:30"


def test_new_category_from_review_gets_sensible_type(session):
    build_household(session, months=3)
    ai = Reviewer()
    categorize.categorize_all(session, ai)
    quality.quality_check(session, ai)
    assert session.scalar(select(Category).where(Category.name == "Strøm")).kind == "fast"
