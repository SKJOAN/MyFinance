from datetime import date

from app import analysis, categorize
from tests.helpers import FakeAI, build_household


def prepared(session, months=14):
    build_household(session, months=months)
    categorize.categorize_all(session, FakeAI())
    return analysis.load(session)


def test_transfers_are_excluded(session):
    data = prepared(session)
    assert all("Til:4444" not in r.description for r in data.rows)


def test_monthly_chart_and_stats(session):
    data = prepared(session)
    chart = analysis.monthly_chart(data)
    assert len(chart["months"]) == 12 and chart["months"][-1] == "2026-11"
    names = [s["name"] for s in chart["series"]]
    assert "Dagligvarer" in names and "Lønn" not in names
    assert all(v == 42000 for v in chart["income"])
    stats = analysis.category_stats(data)
    groceries = next(s for s in stats if s.name == "Dagligvarer")
    assert groceries.recent > groceries.earlier and groceries.change > 0.25


def test_recurring_detects_subscriptions_and_price_rise(session):
    data = prepared(session)
    rec = {r.name: r for r in analysis.recurring(data)}
    assert {"netflix.com", "spotify ab", "hbo max", "fjordkraft as", "gjensidige forsikring"} <= set(rec)
    assert "rema 1000 sogndal" not in rec
    netflix = rec["netflix.com"]
    assert netflix.period == "måned" and netflix.active and netflix.area == "abonnement"
    assert netflix.price_change and round(netflix.price_change, 2) == 0.2
    assert rec["fjordkraft as"].area == "strøm"
    assert rec["renter"].period == "kvartal"


def test_tips_cover_key_areas(session):
    data = prepared(session)
    rec = analysis.recurring(data)
    tips = analysis.tips(data, rec, analysis.category_stats(data))
    titles = " | ".join(t.title for t in tips)
    areas = {t.area for t in tips}
    assert {"strøm", "forsikring", "abonnement", "lån"} <= areas
    assert "Netflix.com har blitt 20% dyrere" in titles
    assert "strømme- og medietjenester" in titles
    assert "Renter på kredittkort" in titles
    assert "Dagligvarer har økt" in titles
    insurance = next(t for t in tips if t.area == "forsikring")
    assert insurance.level == "warn" and "samlerabatt" in insurance.text
    assert tips[0].level == "warn"


def test_budget_proposal_and_save(session):
    data = prepared(session)
    b = analysis.budget_proposal(session, data)
    lines = {line.name: line for line in b["lines"]}
    assert b["income"] == 42000
    # Strøm (fast) fordeles over året og rundes opp
    assert lines["Strøm"].proposal == 1300
    assert lines["Dagligvarer"].proposal < lines["Dagligvarer"].average
    analysis.save_budget(session, {lines["Strøm"].id: "1 500", lines["Dagligvarer"].id: ""})
    b = analysis.budget_proposal(session, analysis.load(session))
    lines = {line.name: line for line in b["lines"]}
    assert lines["Strøm"].budget == 1500 and lines["Dagligvarer"].budget is None
    assert b["has_budget"]


def test_last_full_month_logic(session):
    build_household(session, months=3, end=date(2026, 12, 10))
    data = analysis.load(session)
    assert data.last_full == "2026-11"


def test_area_detection():
    assert analysis.area_of("Strømmetjenester", "netflix") == "abonnement"
    assert analysis.area_of("Strøm", "fjordkraft") == "strøm"
    assert analysis.area_of(None, "tibber") == "strøm"
    assert analysis.area_of("Dagligvarer", "kraft foods") is None


def test_simple_markdown_is_safe():
    out = analysis.simple_markdown("## Tittel\n- **fet** <script>\nTekst")
    assert "<h3>Tittel</h3>" in out and "<strong>fet</strong>" in out and "&lt;script&gt;" in out


def test_pages_render(session, run_jobs, monkeypatch):
    from app import main
    from tests.test_web import make_client

    prepared(session)
    client = make_client(session)
    r = client.get("/analyse")
    assert r.status_code == 200
    assert 'id="catMonthChart"' in r.text and 'id="catChart"' in r.text
    assert "Faste utgifter og abonnementer" in r.text and "Netflix.com" in r.text
    r = client.get("/budsjett")
    assert r.status_code == 200 and "Bruk forslaget som budsjett" in r.text
    client.post("/budsjett/forslag")
    r = client.get("/budsjett")
    assert 'id="budgetChart"' in r.text
    # AI-vurdering
    client.post("/innstillinger", data={"provider": "ollama", "model": "qwen", "ollama_url": "http://x"})

    class Advisor(FakeAI):
        def complete(self, prompt, system=None, **k):
            assert "Strøm" in prompt and "netflix.com" in prompt
            return "## Vurdering\n- Bytt strømavtale"

    monkeypatch.setattr(main, "build_provider", lambda config, *a, **k: Advisor())
    client.post("/analyse/ai")
    r = client.get("/analyse")
    assert "<h3>Vurdering</h3>" in r.text and "Bytt strømavtale" in r.text


def test_empty_pages(session):
    from tests.test_web import make_client

    client = make_client(session)
    assert client.get("/analyse").status_code == 200
    assert client.get("/budsjett").status_code == 200
    assert client.get("/kategorier").status_code == 200
